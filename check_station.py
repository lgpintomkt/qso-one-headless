"""Receive-only checks against a running QSO One Headless instance."""
import argparse
import asyncio
import json
import os
import sys
import time
from urllib.parse import urlsplit

from aiohttp import ClientResponseError, ClientSession, ClientTimeout

from client import station


class CheckFailure(Exception):
    pass


def require(ok, message):
    if not ok:
        raise CheckFailure(message)


async def overview(base, token):
    async with ClientSession(timeout=ClientTimeout(total=10)) as http:
        async with http.get(base + "/v1/station", headers={"Authorization": "Bearer " + token},
                            allow_redirects=False) as response:
            response.raise_for_status()
            require(response.status == 200, "Unexpected station response")
            return await response.json()


async def display(session):
    async with session.channel("control") as ws:
        require((await ws.receive_json(timeout=10)).get("ready"), "Control unavailable")
        await ws.send_json({"type": "frame"})
        frame = await ws.receive_bytes(timeout=20)
        if frame.startswith(b"\x89PNG\r\n\x1a\n") and frame.endswith(b"IEND\xaeB`\x82"):
            return "png"
        require(frame.startswith(b"\xff\xd8\xff") and frame.endswith(b"\xff\xd9"),
                "Invalid display frame")
        return "jpeg"


async def listen(session, result, profile):
    async with session.channel("audio") as ws:
        require(await ws.receive_str(timeout=55) == "ready", "Audio negotiation failed")
        nonzero = False
        for _ in range(10):
            packet = await ws.receive_bytes(timeout=5)
            require(len(packet) == 640, "Invalid PCM packet")
            nonzero |= any(packet)
        result.update(audio_packets=10, nonzero_samples=nonzero)
        # Both sockets own the same lease. Finish sampling before closing either.
        if profile != "off":
            result["frame"] = await display(session)


async def check(base, token, mode, profile):
    base = base.rstrip("/")
    target = urlsplit(base)
    require(target.hostname and not target.username and not target.password
            and not target.query and not target.fragment
            and (target.scheme == "https" or (target.scheme == "http" and
                 target.hostname in ("localhost", "127.0.0.1", "::1"))),
            "Use HTTPS or loopback HTTP")
    info = await overview(base, token)
    result = {k: info[k] for k in ("version", "manager_socket", "bridge_online", "busy")}
    require(info["manager_socket"], "Guest manager socket missing")
    if mode == "health":
        return result
    require(not info["busy"], "Station occupied")
    audio = mode in ("audio", "full")
    if mode == "audio":
        profile = "off"
    if audio or profile != "png":
        require(info["bridge_online"], "Media worker offline")
    options = {"display": profile}
    if audio:
        options["audio"] = "pcm_s16le"
    before = time.monotonic()
    async with station(base, token, **options) as session:
        ready = await session.ready()
        result["notifications"] = ready.get("notifications", "unknown")
        result["startup_seconds"] = round(time.monotonic() - before, 2)
        for attempt in range(3):
            async with session.http.get(session.url + "/state?diagnose=1", timeout=20,
                                        raise_for_status=False) as response:
                if response.status == 200:
                    result["screen"] = (await response.json())["screen"]
                    break
                if response.status not in (503, 504):
                    response.raise_for_status()
                    raise CheckFailure("Unexpected state response")
                detail = await response.json()
                reason = detail.get("error")
                if reason == "permission_prompt":
                    kind = detail.get("permission")
                    if kind not in ("notifications", "microphone", "nearby_devices", "location", "camera"):
                        kind = "unknown"
                    result.setdefault("permission_prompts", []).append(kind)
                if reason not in ("no_focus", "permission_prompt", "system_ui", "other_window",
                                  "screen_unavailable", "timeout"):
                    reason = "unknown"
                result.setdefault("screen_errors", []).append(reason)
                result["screen"] = "unavailable"
            if attempt < 2:
                await asyncio.sleep(1)
        if audio:
            await listen(session, result, profile)
        else:
            result["frame"] = await display(session)
    result["lease_released"] = not (await overview(base, token))["busy"]
    require(result["lease_released"], "Station still busy after release")
    return result


def error_text(exc):
    if isinstance(exc, ExceptionGroup):
        return error_text(exc.exceptions[0])
    if isinstance(exc, ClientResponseError):
        return f"HTTP {exc.status}"
    if isinstance(exc, CheckFailure):
        return str(exc)
    return type(exc).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["health", "display", "audio", "full"], default="health", nargs="?")
    parser.add_argument("--profile", choices=["png", "economy", "balanced", "fast", "turbo"], default="png")
    args = parser.parse_args()
    try:
        token = os.environ.get("HEADLESS_TOKEN")
        require(token, "Set HEADLESS_TOKEN")
        base = os.getenv("HEADLESS_URL", "http://127.0.0.1:8787")
        result = asyncio.run(check(base, token, args.mode, args.profile))
        print(json.dumps(result, indent=2))
    except Exception as exc:
        print("Station check failed — " + error_text(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
