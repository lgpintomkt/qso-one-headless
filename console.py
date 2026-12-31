"""Loopback-only operator console. Run inside the discovery Compose backend."""
import asyncio
import os
from pathlib import Path
import secrets
import time
import mic_test

from aiohttp import web, WSMsgType, ClientError
from client import station
from transport import race

HOST = "127.0.0.1:8789"


def valid(data):
    if not isinstance(data, dict):
        return False
    if data.get("type") == "pointer":
        action = data.get("action")
        keys = ("u", "v", "endU", "endV") if action == "swipe" else ("u", "v")
        return (action in ("tap", "swipe") and set(data) == {"type", "action", *keys}
                and all(type(data[k]) is int and 0 <= data[k] <= 65535 for k in keys))
    if data.get("type") == "keyboard":
        value = data.get("text")
        return (set(data) == {"type", "text"} and isinstance(value, str)
                and value.isascii() and value.isprintable() and 1 <= len(value) <= 128)
    return data == {"type": "dpad", "key": "BACK"}


class Console:
    def __init__(self, session, ws, rx=False):
        self.session = session
        self.ws = ws
        self.key = secrets.token_urlsafe(32)
        self.lock = asyncio.Lock()
        self.end = asyncio.Event()
        self.last = time.monotonic()
        self.image = None
        self.serial = 0
        self.rx = rx
        self.ptt = rx and os.getenv("HEADLESS_PTT") == "1"
        self.listeners = set()
        self.setup_lock = asyncio.Lock()

    async def audio(self):
        # The lease owns the upstream socket. Browser refresh and mute must
        # never close it (closing a station channel destroys the guest).
        async with self.session.channel("audio") as source:
            if await source.receive_str(timeout=55) != "ready":
                raise RuntimeError("Audio bridge unavailable")
            async for msg in source:
                if msg.type != WSMsgType.BINARY or len(msg.data) != 320:
                    raise RuntimeError("Invalid Relay audio frame")
                for queue in self.listeners:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(msg.data)
            raise RuntimeError("Audio bridge closed")

    async def listen(self, request):
        if not self.rx:
            raise web.HTTPConflict(text="Audio disabled for this session.")
        if len(self.listeners) >= 4:
            raise web.HTTPServiceUnavailable(text="Too many listeners.")
        queue = asyncio.Queue(5)
        self.listeners.add(queue)
        try:
            stream = web.StreamResponse(headers={"Content-Type": "application/octet-stream",
                                                 "Cache-Control": "no-store, no-transform",
                                                 "X-Content-Type-Options": "nosniff"})
            await stream.prepare(request)
            while not self.end.is_set() and request.transport is not None:
                try:
                    packet = await asyncio.wait_for(queue.get(), 1)
                except TimeoutError:
                    continue
                await asyncio.wait_for(stream.write(packet), 2)
            return stream
        except (ConnectionError, TimeoutError):
            return stream
        finally:
            self.listeners.discard(queue)

    async def frames(self):
        while time.monotonic() - self.last < 1200:
            async with self.lock:
                await self.ws.send_json({"type": "frame"})
                msg = await self.ws.receive(timeout=20)
                if msg.type == WSMsgType.BINARY:
                    self.image = msg.data
                    self.serial += 1
                elif msg.type != WSMsgType.TEXT or not msg.json().get("unchanged"):
                    raise RuntimeError("Display closed")
            await asyncio.sleep(.35)
        print("Discovery expired after 20 minutes without operator input or inspection.")

    async def transmit(self, request):
        if not self.ptt or request.headers.get("Origin") != "http://" + HOST:
            raise web.HTTPForbidden()
        browser = web.WebSocketResponse(max_msg_size=512, compress=False, timeout=1)
        await browser.prepare(request)
        try:
            auth = await browser.receive_json(timeout=4)
            if (not isinstance(auth, dict) or not isinstance(auth.get("key"), str)
                    or not secrets.compare_digest(auth["key"].encode(), self.key.encode())):
                return browser
            self.last = time.monotonic()
            async with self.session.ptt(auth.get("talkgroup")) as upstream:
                async def forward(source, destination):
                    async for msg in source:
                        if msg.type == WSMsgType.TEXT:
                            await destination.send_str(msg.data)
                        elif msg.type == WSMsgType.BINARY:
                            await destination.send_bytes(msg.data)
                        else:
                            return
                await race(forward(browser, upstream), forward(upstream, browser))
        except (ClientError, TimeoutError, ValueError, TypeError, OSError):
            if not browser.closed:
                await browser.send_json({"result": "unavailable"})
        finally:
            await browser.close()
        return browser

    async def handle(self, request):
        if request.host != HOST or request.headers.get("Origin", "http://" + HOST) != "http://" + HOST:
            raise web.HTTPForbidden()
        if request.path == "/ptt":
            return await self.transmit(request)
        if request.path == "/codec.js":
            return web.FileResponse(Path(__file__).parent / "worker" / "codec.js")
        if request.path == "/":
            return web.Response(text=Path(__file__).with_name("console.html").read_text(),
                                content_type="text/html", headers={
                                    "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                                    "style-src 'unsafe-inline'; connect-src 'self' ws://127.0.0.1:8789; img-src blob:; frame-ancestors 'none'",
                                    "Referrer-Policy": "no-referrer"})
        if not secrets.compare_digest(request.headers.get("X-Discovery", "").encode(), self.key.encode()):
            raise web.HTTPUnauthorized()
        headers = {"Cache-Control": "no-store"}
        if request.path == "/rx":
            return await self.listen(request)
        if request.path == "/frame":
            headers["X-Mic-Test"] = "1" if self.rx and mic_test.enabled() else "0"
            headers["X-PTT"] = "1" if self.ptt else "0"
            headers["X-Audio"] = "relay" if self.rx else "off"
            if not self.image or request.query.get("since") == str(self.serial):
                return web.Response(status=204, headers=headers)
            return web.Response(body=self.image, content_type="image/png",
                                headers={**headers, "X-Frame": str(self.serial)})
        self.last = time.monotonic()
        if request.path == "/mic-progress":
            try:
                status = await self.session.status()
                return web.json_response(status.get("mic_test", {}), headers=headers)
            except (ClientError, TimeoutError):
                raise web.HTTPServiceUnavailable()
        if request.path == "/mic-test":
            if not mic_test.enabled() or not self.rx:
                raise web.HTTPForbidden()
            if self.setup_lock.locked():
                raise web.HTTPConflict(text="Setup still running.")
            try:
                async with self.setup_lock:
                    clip = await mic_test.recording(request)
                    try:
                        result = await self.session.microphone_test(clip)
                    finally:
                        clip[:] = bytes(len(clip))
                    if result["result"] in ("continue_requested", "finish_requested", "advanced"):
                        await asyncio.sleep(.8)
                        result["setup"] = await self.session.finish_setup()
                    return web.json_response(result, headers=headers)
            except (ClientError, TimeoutError, RuntimeError, asyncio.IncompleteReadError):
                raise web.HTTPConflict(text="Test unconfirmed. Inspect Android.")
        if request.path == "/setup":
            if self.setup_lock.locked():
                raise web.HTTPConflict(text="Setup already running")
            try:
                async with self.setup_lock:
                    return web.json_response(await self.session.finish_setup(), headers=headers)
            except (ClientError, TimeoutError, RuntimeError):
                raise web.HTTPConflict(text="Setup paused. Check Android before resuming.")
        if request.path == "/state":
            try:
                return web.json_response(await self.session.state(), headers=headers)
            except (ClientError, TimeoutError):
                raise web.HTTPConflict(text="Cannot confirm a connected group. Check Android.")
        if request.path == "/end":
            self.end.set()
            return web.Response(text="Ended")
        # Keep draining control frames and heartbeat pings during ADB confirmation.
        if self.setup_lock.locked() and request.path != "/screen":
            raise web.HTTPConflict(text="Setup in progress. Wait for the terminal status.")
        if request.path == "/hangup":
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            try:
                async with self.session.http.post(self.session.url + "/hangup", json=data,
                                                  timeout=95, raise_for_status=False) as response:
                    if response.status == 200:
                        return web.Response(text="Talkgroup disconnected. Inspect again.")
                    if response.status in (400, 403, 409):
                        raise web.HTTPConflict(text="Hangup blocked. Inspect the active call again.")
            except (ClientError, TimeoutError):
                pass
            raise web.HTTPBadGateway(text="Hangup unconfirmed. Inspect before retrying.")
        async with self.lock:
            if request.path == "/screen":
                try:
                    async with self.session.http.get(self.session.url + "/screen", timeout=27,
                                                     raise_for_status=False) as response:
                        if response.content_type == "application/json":
                            return web.json_response(await response.json(), status=response.status, headers=headers)
                except (ClientError, TimeoutError):
                    pass
                raise web.HTTPServiceUnavailable(text="Retry inspection")
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            if request.path in ("/onboarding", "/navigation"):
                try:
                    async with self.session.http.post(self.session.url + request.path, json=data,
                                                      timeout=30, raise_for_status=False) as response:
                        if response.status == 202:
                            return web.Response(text="Step sent. Inspect again to confirm.")
                except (ClientError, TimeoutError):
                    pass
                raise web.HTTPConflict(text="Step unavailable or unconfirmed. Inspect again.")
            if not valid(data):
                raise web.HTTPBadRequest()
            if request.headers.get("X-Frame") != str(self.serial) or not self.image:
                raise web.HTTPConflict(text="Screen changed. Check the display.")
            try:
                await self.ws.send_json(data)
                answer = await self.ws.receive_json(timeout=30)
            except Exception:
                self.end.set()
                raise web.HTTPBadGateway(text="Unconfirmed input. Closing session.")
            if not any(answer.get(k) for k in ("pointerOK", "keyboardOK", "padOK")):
                raise web.HTTPConflict(text="Input unconfirmed. Check the display.")
            return web.Response(text="Input sent")

    def application(self):
        app = web.Application(client_max_size=4096)
        for path in ("/", "/frame", "/screen", "/state", "/mic-progress", "/rx", "/codec.js", "/ptt"):
            app.router.add_get(path, self.handle, allow_head=False)
        for path in ("/input", "/mic-test", "/setup", "/end", "/hangup", "/onboarding", "/navigation"):
            app.router.add_post(path, self.handle)
        return app


async def run():
    if os.getenv("RELAY_DIALOG_PROBE") != "1":
        raise RuntimeError("Use the discovery Compose override")
    options = {"audio": "relay"} if os.getenv("HEADLESS_RX") == "1" else {}
    if options and os.getenv("HEADLESS_PTT") == "1":
        options["ptt"] = True
    guided = os.getenv("HEADLESS_SETUP") == "1"
    if guided:
        if os.getenv("HEADLESS_LICENSED") == "1":
            options["licensed"] = True
        if os.getenv("HEADLESS_PRIVATE") in ("0", "1"):
            options["private"] = os.environ["HEADLESS_PRIVATE"] == "1"
        if os.getenv("HEADLESS_SIGN_IN") == "1":
            import getpass
            import sys
            if not (options.get("licensed") and sys.stdin.isatty()):
                raise RuntimeError("Sign-in requires licence confirmation and a terminal")
            options["login"] = [getpass.getpass("QSO One email (hidden): "),
                                getpass.getpass("QSO One password: ")]
    async with station("http://127.0.0.1:8787", os.environ["HEADLESS_TOKEN"], display="png", **options) as session:
        options.pop("login", None)
        await session.ready()
        async with session.channel("control") as ws:
            if not (await ws.receive_json(timeout=10)).get("ready"):
                raise RuntimeError("Control unavailable")
            console = Console(session, ws, rx="audio" in options)
            if guided:
                async def initial_setup():
                    try:
                        result = await session.finish_setup()
                        print("Setup paused at", result["permission"] or result["screen"], flush=True)
                    except (ClientError, TimeoutError, RuntimeError):
                        print("Inspect Android and use Resume setup.", flush=True)
                # The control socket requires an active reader while setup runs.
                async def guide():
                    async with console.setup_lock:
                        await initial_setup()
                    await console.end.wait()
            runner = web.AppRunner(console.application(), access_log=None, shutdown_timeout=2, handler_cancellation=True)
            await runner.setup()
            try:
                await web.TCPSite(runner, "0.0.0.0", 8789).start()
                print("Private link — open in Windows, do not share or log:")
                print("http://" + HOST + "/#" + console.key, flush=True)
                jobs = [console.frames(), console.end.wait()]
                if guided:
                    jobs.append(guide())
                if console.rx:
                    jobs.append(console.audio())
                await race(*jobs)
            finally:
                console.end.set()
                await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
