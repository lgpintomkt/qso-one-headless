"""Private Cuttlefish signaling and Android input adapted from HAMNET Relay."""
import asyncio as a
import os
import re

from aiohttp import ClientError, ClientSession, TCPConnector, WSMsgType

import android
from android import Problem

DEVICE = os.getenv("CVD_ID", "cvd_1-1-1")
CVD = "https://127.0.0.1:1443"


async def polled(http, ws):
    async with http.post(
        CVD + "/polled_connections", json={"device_id": DEVICE}, raise_for_status=True
    ) as resp:
        cid = (await resp.json(content_type=None))["connection_id"]
    if not re.fullmatch(r"[\w.-]+", cid):
        raise Problem("Invalid device connection.")
    route = CVD + "/polled_connections/" + cid

    async def send(payload):
        async with http.post(
            route + "/:forward", json={"payload": payload}, raise_for_status=True
        ):
            pass

    async def read():
        offset = 0
        while True:
            async with http.get(
                route + f"/messages?start={offset}", raise_for_status=True
            ) as r:
                messages = await r.json(content_type=None)
            for msg in messages:
                await ws.send_json({"signal": msg["payload"]})
                offset += 1
            await a.sleep(0.2)

    return send, read


async def connect_cvd(http, ws):
    try:
        peer = await http.ws_connect(CVD + f"/devices/{DEVICE}/connect", heartbeat=20)
        info = await peer.receive_json(timeout=5)
        if "device_info" not in info:
            await peer.close()
            return await polled(http, ws)
    except (ClientError, TimeoutError, TypeError):
        return await polled(http, ws)

    async def read():
        async for msg in peer:
            if msg.type != WSMsgType.TEXT:
                break
            obj = msg.json()
            if "payload" in obj:
                await ws.send_json({"signal": obj["payload"]})
            elif "error" in obj:
                break
        raise Problem("Android signaling stopped.")

    return peer.send_json, read


async def race(*jobs):
    tasks = [a.create_task(c) for c in jobs]
    try:
        done, _ = await a.wait(tasks, return_when=a.FIRST_COMPLETED)
        for t in done:
            t.result()
    finally:
        for t in tasks:
            t.cancel()
        await a.gather(*tasks, return_exceptions=True)


DPAD = {
    name: "input dpad keyevent KEYCODE_DPAD_" + name
    for name in ("UP", "DOWN", "LEFT", "RIGHT", "CENTER")
}


DPAD.update(
    {
        "NEXT": "input keyevent KEYCODE_TAB",
        "PREV": "input keycombination KEYCODE_SHIFT_LEFT KEYCODE_TAB",
        "ENTER": "input keyevent KEYCODE_ENTER",
        "BACK": "input keyevent KEYCODE_BACK",
    }
)


async def command_ok(command):
    # Legacy adb shell merges output into a single stream. Check the exit status
    # instead of treating harmless output as failure.
    out = await android.shell(command + " && echo RELAY_INPUT_OK", 3)
    return out.strip().endswith("RELAY_INPUT_OK")


class GuestTouch:
    def __init__(self):
        self.size = None
        self.last = None

    async def swipe(self, data):
        if self.last:
            return False
        start = await self.position(data.get("u"), data.get("v"))
        end = await self.position(data.get("endU"), data.get("endV"))
        if not start or not end:
            return False
        return await command_ok(
            f"input touchscreen swipe {start[0]} {start[1]} {end[0]} {end[1]} 220"
        )

    async def position(self, u, v):
        if not all(type(n) is int and 0 <= n <= 65535 for n in (u, v)):
            return None
        if not self.size:
            sizes = re.findall(
                r"(?:Physical|Override) size: (\d+)x(\d+)",
                await android.shell("wm size", 3),
            )
            if not sizes:
                return None
            self.size = tuple(map(int, sizes[-1]))
        w, h = self.size
        return u * w // 65536, v * h // 65536

    async def perform(self, data):
        action = data.get("action")
        if action not in ("tap", "down", "move", "up", "cancel"):
            return False
        if action in ("up", "cancel"):
            if not self.last:
                return False
            x, y = self.last
        else:
            if (action == "move") != bool(self.last):
                return False
            point = await self.position(data.get("u"), data.get("v"))
            if not point:
                return False
            x, y = point
        if action == "tap":
            return await command_ok(f"input touchscreen tap {x} {y}")
        if action in ("down", "move"):
            self.last = x, y
        ok = await command_ok(f"input touchscreen motionevent {action.upper()} {x} {y}")
        if action in ("up", "cancel") or not ok:
            self.last = None
        return ok

    async def release(self):
        if self.last:
            try:
                await self.perform({"action": "cancel"})
            except (TimeoutError, OSError, Problem, a.IncompleteReadError):
                pass


async def navigate(key):
    # Only these fixed navigation commands can reach ADB.
    if isinstance(key, str) and key in DPAD:
        return await command_ok(DPAD[key])
    return False


# Physical and mobile keyboard input.
DISPLAY_KEYS = {
    "Backspace": "KEYCODE_DEL", "Delete": "KEYCODE_FORWARD_DEL",
    "Enter": "KEYCODE_ENTER", "Tab": "KEYCODE_TAB", "Escape": "KEYCODE_ESCAPE",
    "Home": "KEYCODE_MOVE_HOME", "End": "KEYCODE_MOVE_END",
    **{"Arrow" + d.title(): "KEYCODE_DPAD_" + d for d in ("UP", "DOWN", "LEFT", "RIGHT")},
}


async def display_keyboard(data):
    key, text = data.get("key"), data.get("text")
    try:
        if isinstance(key, str) and text is None:
            if key == "Previous":
                return await navigate("PREV")
            if key == "SelectAll":
                return await command_ok("input keycombination KEYCODE_CTRL_LEFT KEYCODE_A")
            if key in DISPLAY_KEYS:
                return await command_ok("input keyevent " + DISPLAY_KEYS[key])
        if key is None and isinstance(text, str) and re.fullmatch(r"[ -~]{1,128}", text):
            # Android input text treats %s as a space. Keep literal %s in separate
            # arguments. Only octal digits from the browser reach the shell.
            parts = re.split(r"(?<=%)(?=s)", text)
            if len(parts) > 8:
                return False
            for part in parts:
                encoded = "".join("\\%03o" % ord(ch) for ch in part)
                if not await command_ok("input text \"$(printf '" + encoded + "')\""):
                    return False
            return True
    except (TimeoutError, OSError, Problem, a.IncompleteReadError):
        pass
    return False


async def media(ws):
    """Relay direct WebRTC signaling to the guest on private loopback."""
    async with ClientSession(connector=TCPConnector(ssl=False), trust_env=False) as http:
        send, read = await connect_cvd(http, ws)
        await ws.send_json({"ready": True})

        async def receive():
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    return
                data = msg.json()
                kind = data["type"]
                if kind in ("offer", "answer"):
                    await send({"type": kind, "sdp": data["sdp"]})
                elif kind == "ice-candidate":
                    await send({"type": kind, "candidate": data["candidate"]})
                elif kind == "request-offer":
                    await send({"type": kind, "ice_servers": []})
                else:
                    return

        await race(receive(), read())


async def control(ws, stream=None, profile=None, *, touch=None, guard=None):
    """Frame requests never block the pointer watchdog."""
    touch = touch or GuestTouch()
    guard = guard or a.Lock()
    requested = a.Event()
    clock = a.get_running_loop()

    current = stream
    idle_wait, active_time = {"fast": (0.25, 2.5), "turbo": (0.15, 3.0)}.get(current.display if current else None, (0.45, 1.5))
    activity = a.Event()
    active_until = 0

    async def frames():
        previous = None
        earliest = 0
        while True:
            await requested.wait()
            requested.clear()
            await a.sleep(max(0, earliest - clock.time()))
            if (profile and current and current.worker.current is current and current.video
                    and clock.time() >= current.retry and clock.time() >= active_until):
                # A new command wakes idle polling without bypassing the RF budget.
                activity.clear()
                try:
                    await a.wait_for(activity.wait(), idle_wait)
                except TimeoutError:
                    pass
            start = clock.time()
            frame = await current.pull(profile) if profile and current else None
            fast = frame is not None
            if not fast:
                frame = await android.screen_png()
            digest = frame
            interval = 1.0
            if fast:
                interval = max(1 / profile[2], len(frame) / profile[3] if digest != previous else 0)
            earliest = start + interval
            if current:
                stats = current.stats
                stats.update(source="jpeg" if fast else "png",
                             captureMs=round((clock.time() - start) * 1000))
                stats["samples"] += 1
                if digest != previous:
                    stats["frames"] += 1
                    stats["bytes"] += len(frame)
            if digest == previous:
                await ws.send_json({"unchanged": True})
            else:
                await ws.send_bytes(frame)
                previous = digest

    async def commands():
        nonlocal active_until
        deadline = 0
        while True:
            remaining = deadline - clock.time() if touch.last else None
            if remaining is not None and remaining <= 0:
                return
            msg = await ws.receive(timeout=remaining)
            if msg.type != WSMsgType.TEXT:
                return
            data = msg.json()
            kind = data["type"]
            if kind == "frame":
                requested.set()
                continue
            if guard.locked():
                await ws.send_json({"inputRejected": "automation_busy"})
                continue
            async with guard:
                if kind == "hold":
                    if touch.last:
                        deadline = clock.time() + 4
                elif kind == "visibility":
                    if data.get("hidden") is True:
                        await touch.release()
                elif kind == "pointer":
                    if data["action"] == "swipe":
                        ok = await touch.swipe(data)
                    else:
                        ok = await touch.perform(data)
                    if not ok:
                        return
                    if touch.last:
                        deadline = clock.time() + 4
                    await ws.send_json({"pointerOK": True})
                elif kind == "keyboard" and not touch.last:
                    await ws.send_json({"keyboardOK": await display_keyboard(data)})
                elif kind == "dpad" and not touch.last:
                    await ws.send_json({"padOK": await navigate(data.get("key"))})
                elif kind == "back" and not touch.last:
                    await android.shell("input keyevent KEYCODE_BACK", 3)
                else:
                    return
                if kind in ("pointer", "keyboard", "back", "dpad"):
                    active_until = clock.time() + active_time
                    activity.set()

    try:
        await ws.send_json({"ready": True, "pointer": True, "dpad": True})
        await race(commands(), frames())
    finally:
        await touch.release()
