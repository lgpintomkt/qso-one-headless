"""One volatile Relay recording, exclusively for QSO One's setup wizard."""
import asyncio
import os

from aiohttp import web
import android
import discovery

SIZE = 320 * 25 * 40


async def recording(request):
    if (request.content_type != "application/octet-stream" or request.content_length != SIZE
            or request.headers.get("Content-Encoding")):
        raise web.HTTPBadRequest(text="Expected 40 seconds of Relay audio")
    async with asyncio.timeout(10):
        clip = bytearray(await request.content.readexactly(SIZE))
    if not any(23 <= sample <= 233 for sample in clip):
        clip.clear()
        raise web.HTTPBadRequest(text="Microphone input too quiet")
    return clip


def enabled():
    return os.getenv("HEADLESS_MICROPHONE") == "1"


def mode(report):
    if report["application"] != "qso_one":
        return "unknown", None
    if report["screen"] == "initial_network_picker":
        return "advanced", None
    if report["screen"] != "microphone_setup":
        return "unknown", None
    controls = report["controls"]
    buttons = [n for n in controls if n["class"] == "Button"]
    labels = [discovery.label(n) for n in buttons]
    if any(n.get("password") == "true" or n["class"] == "EditText" for n in controls):
        return "unknown", None
    # QSO One fills the meter twice. Never interpret a meter, silence,
    # disabled Continue or the separate skip action as completion.
    if labels.count("continue") == 1 and set(labels) <= {"continue", "continue without a microphone"}:
        button = buttons[labels.index("continue")]
        if button.get("enabled") == button.get("clickable") == "true":
            return "continue", button
        return "testing", None
    if sorted(s or "" for s in labels) == ["continue without a microphone", "try again"]:
        return "retry", buttons[labels.index("try again")]
    start = [n for n in buttons if discovery.label(n) in ("start test", "test microphone", "start microphone test")]
    if len(start) == 1 and set(labels) <= {discovery.label(start[0]), "continue without a microphone"}:
        return "start", start[0]
    if not labels or labels == ["continue without a microphone"]:
        return "testing", None
    return "unknown", None


async def tap(node):
    x, y = android.target(node)
    await android.verify_focus()
    await android.shell(f"input tap {x} {y}", 3)


async def play(lease, clip):
    voice = lease.voice
    if "mic_playback" in lease.attempted_steps:
        raise web.HTTPConflict(text="Test already attempted")
    state, button = mode(await discovery.inspect_screen())
    if state not in ("start", "retry", "testing", "continue"):
        raise web.HTTPConflict(text="No matching microphone test")
    if not voice.ready or voice.worker.current is not voice or not voice.worker.online():
        raise web.HTTPConflict(text="Audio bridge unavailable")
    lease.attempted_steps.add("mic_playback")
    if button is not None:
        await tap(button)
    if state == "continue":
        return {"result": "continue_requested", "frames": 0}
    await android.verify_focus()
    clock = asyncio.get_running_loop()
    check = None
    sent = 0
    due = clock.time()
    try:
        # Play a second pass only while the same setup screen persists.
        for offset in range(0, len(clip) * 2, 320):
            index = offset % len(clip)
            if (lease.stop.is_set() or voice.lost.is_set() or voice.worker.current is not voice
                    or not voice.worker.online() or lease.deadline <= clock.time()):
                raise web.HTTPConflict(text="Station unavailable")
            if check and check.done():
                state, button = mode(check.result())
                check = None
                if state != "testing":
                    break
            if check is None and sent >= 25:
                check = asyncio.create_task(discovery.inspect_screen())
            async with asyncio.timeout(.5):
                await voice.owner.send_bytes(bytes(clip[index:index + 320]))
            sent += 1
            due = max(due + .04, clock.time())
            await asyncio.sleep(due - clock.time())
        else:
            state = "testing"
    finally:
        if check:
            check.cancel()
            await asyncio.gather(check, return_exceptions=True)
        # Allow scheduled playout to drain before unlocking input.
        await asyncio.sleep(.35)
    if state in ("continue", "testing"):
        state, button = mode(await discovery.inspect_screen())
        if state == "continue":
            await tap(button)
            state = "continue_requested"
    return {"result": state, "frames": sent}
