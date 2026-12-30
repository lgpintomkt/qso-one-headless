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
    if report["screen"] == "microphone_complete" and report["actions"] == ["finish_mic_test"]:
        return "finish", None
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
    start = [n for n in buttons if discovery.label(n) in ("start", "start test", "test microphone", "start microphone test")]
    if len(start) == 1 and set(labels) <= {discovery.label(start[0]), "continue without a microphone"}:
        return "start", start[0]
    if not labels or labels == ["continue without a microphone"]:
        return "testing", None
    return "unknown", None


async def tap(node):
    x, y = android.target(node)
    await android.verify_focus()
    await android.shell(f"input tap {x} {y}", 3)


async def read_wizard(progress):
    # Retry only a read. Each inspection verifies foreground before and after.
    for attempt in range(3):
        try:
            return await discovery.inspect_screen()
        except discovery.MissingHierarchy:
            progress["missingReads"] = progress.get("missingReads", 0) + 1
            if attempt == 2:
                raise
            await asyncio.sleep(.2)


async def finish(lease):
    # Recheck the wizard after audio drains and share the onboarding replay guard.
    lease.mic_progress["phase"] = "verifying_finish"
    report = await read_wizard(lease.mic_progress)
    result = await discovery.apply_step(report, "finish_mic_test", lease.attempted_steps)
    return "finish_requested" if result else "unknown"


async def initial_mode(progress):
    # The headless client arrives much earlier than a manual recording.
    # Only re-read an unsettled wizard. Never repeat an input or replay a POST.
    for attempt in range(4):
        report = await read_wizard(progress)
        state, button = mode(report)
        if state != "unknown":
            return state, button
        if report["application"] != "qso_one" or report["screen"] not in (
                "microphone_setup", "microphone_complete"):
            raise web.HTTPConflict(text="Microphone screen changed")
        controls = report.get("controls", ())
        if any(n.get("password") == "true" or n["class"] == "EditText" for n in controls):
            raise web.HTTPConflict(text="Microphone screen changed")
        progress["checks"] = attempt + 1
        if attempt < 3:
            await asyncio.sleep(1)
    raise web.HTTPConflict(text="Unrecognized microphone controls")


async def play(lease, clip):
    voice = lease.voice
    progress = lease.mic_progress = {"phase": "checking", "frames": 0}
    if lease.attempted_steps.intersection({"mic_playback", "start_mic_test"}):
        raise web.HTTPConflict(text="Test already attempted")
    state, button = await initial_mode(progress)
    if state == "advanced":
        return {"result": "advanced", "frames": 0}
    if state == "finish":
        return {"result": await finish(lease), "frames": 0}
    if not voice.ready or voice.worker.current is not voice or not voice.worker.online():
        raise web.HTTPConflict(text="Audio bridge unavailable")
    lease.attempted_steps.add("mic_playback")
    if state == "continue":
        await tap(button)
        return {"result": "continue_requested", "frames": 0}
    await android.verify_focus()
    clock = asyncio.get_running_loop()
    check = trigger = probe = None
    monitoring = os.getenv("HEADLESS_MIC_PROBE") == "1"
    can_start = state == "testing"
    progress["initial"] = state
    progress["starts"] = 0
    progress["listeningSeen"] = False
    confirming = None
    started_at = 0
    baseline = dict(getattr(voice, "levels", {}))

    def measure():
        levels = getattr(voice, "levels", {})
        for key in ("mic", "scheduled", "tx", "sourceEnergy"):
            if key in levels:
                if key == "sourceEnergy" and key not in baseline:
                    baseline[key] = levels[key]
                progress[key] = max(0, levels[key] - baseline.get(key, 0))
        progress["peak"] = max(progress.get("peak", 0), levels.get("micPeak", 0))

    progress["phase"] = "warming" if button is not None else "playing"
    sent = 0
    due = clock.time()
    next_check = 25
    try:
        # Play a second pass only while the same setup screen persists.
        for offset in range(0, len(clip) * 2, 320):
            index = offset % len(clip)
            if (lease.stop.is_set() or voice.lost.is_set() or voice.worker.current is not voice
                    or not voice.worker.online() or lease.deadline <= clock.time()):
                raise web.HTTPConflict(text="Station unavailable")
            # Feed the verified setup screen before starting its short listening
            # window. Keep feeding packets during the ADB focus check and tap.
            if button is not None and sent >= 15 and not trigger:
                trigger = asyncio.create_task(tap(button))
            if trigger and trigger.done():
                trigger.result()
                progress["starts"] += 1
                started_at = sent
                next_check = max(next_check, sent + 10)
                trigger = button = None
                progress["phase"] = "playing"
            if check and check.done():
                state, button = mode(check.result())
                check = None
                if state == "testing":
                    progress["listeningSeen"] = True
                    confirming = None
                elif state == "retry" and can_start:
                    # An automatically opened window expired before our first tap.
                    can_start = False
                    progress["phase"] = "warming"
                elif (state == "retry" and progress["starts"] == 1
                      and progress["listeningSeen"] and sent - started_at >= 250
                      and sent <= 1200 and progress.get("scheduled", 0) >= 250
                      and progress.get("signalFrames", 0) >= 100):
                    # Confirm the failure on two reads with the same enabled
                    # target. Keep the stream warm, with at least 32 s left.
                    point = android.target(button)
                    if confirming is None:
                        confirming = point
                        button = None
                        progress["phase"] = "confirming_retry"
                    elif confirming != point:
                        break
                    else:
                        progress["retryAtFrame"] = sent
                        progress["phase"] = "warming"
                else:
                    break
            if check is None and button is None and trigger is None and sent >= next_check:
                # A warm pipe can outpace the meter. Limit snapshots to one
                # per ten packets while keeping the 40 ms audio cadence.
                next_check = sent + 10
                check = asyncio.create_task(read_wizard(progress))
            if monitoring and sent % 100 == 50 and (probe is None or probe.done()):
                if probe:
                    probe.result()
                probe = asyncio.create_task(android.sample_setup(progress))
            packet = bytes(clip[index:index + 320])
            async with asyncio.timeout(.5):
                await voice.owner.send_bytes(packet)
            if any(23 <= sample <= 233 for sample in packet):
                progress["signalFrames"] = progress.get("signalFrames", 0) + 1
            sent += 1
            progress["frames"] = sent
            measure()
            due = max(due + .04, clock.time())
            await asyncio.sleep(due - clock.time())
        else:
            state = "testing"
    finally:
        if probe:
            probe.cancel()
            await asyncio.gather(probe, return_exceptions=True)
        if trigger:
            trigger.cancel()
            await asyncio.gather(trigger, return_exceptions=True)
        if check:
            check.cancel()
            await asyncio.gather(check, return_exceptions=True)
        # Allow scheduled playout to drain before unlocking input.
        await asyncio.sleep(.85)
        measure()
    if state in ("continue", "testing"):
        progress["phase"] = "verifying_continue"
        state, button = mode(await read_wizard(progress))
        if state == "continue":
            await tap(button)
            state = "continue_requested"
    if state == "finish":
        state = await finish(lease)
    return {"result": state, "frames": sent}
