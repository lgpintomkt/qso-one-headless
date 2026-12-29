"""Loopback-only operator console. Run inside the discovery Compose backend."""
import asyncio
import os
from pathlib import Path
import secrets
import time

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
    def __init__(self, session, ws):
        self.session = session
        self.ws = ws
        self.key = secrets.token_urlsafe(32)
        self.lock = asyncio.Lock()
        self.end = asyncio.Event()
        self.last = time.monotonic()
        self.image = None
        self.serial = 0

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

    async def handle(self, request):
        if request.host != HOST or request.headers.get("Origin", "http://" + HOST) != "http://" + HOST:
            raise web.HTTPForbidden()
        if request.path == "/":
            return web.Response(text=Path(__file__).with_name("console.html").read_text(),
                                content_type="text/html", headers={
                                    "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                    "style-src 'unsafe-inline'; connect-src 'self'; img-src blob:; frame-ancestors 'none'",
                                    "Referrer-Policy": "no-referrer"})
        if not secrets.compare_digest(request.headers.get("X-Discovery", "").encode(), self.key.encode()):
            raise web.HTTPUnauthorized()
        headers = {"Cache-Control": "no-store"}
        if request.path == "/frame":
            if not self.image or request.query.get("since") == str(self.serial):
                return web.Response(status=204, headers=headers)
            return web.Response(body=self.image, content_type="image/png",
                                headers={**headers, "X-Frame": str(self.serial)})
        self.last = time.monotonic()
        if request.path == "/end":
            self.end.set()
            return web.Response(text="Ended")
        # Keep draining control frames and heartbeat pings during ADB confirmation.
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
        for path in ("/", "/frame", "/screen"):
            app.router.add_get(path, self.handle, allow_head=False)
        for path in ("/input", "/end", "/hangup", "/onboarding", "/navigation"):
            app.router.add_post(path, self.handle)
        return app


async def run():
    if os.getenv("RELAY_DIALOG_PROBE") != "1":
        raise RuntimeError("Use the discovery Compose override")
    async with station("http://127.0.0.1:8787", os.environ["HEADLESS_TOKEN"], display="png") as session:
        await session.ready()
        async with session.channel("control") as ws:
            if not (await ws.receive_json(timeout=10)).get("ready"):
                raise RuntimeError("Control unavailable")
            console = Console(session, ws)
            runner = web.AppRunner(console.application(), access_log=None)
            await runner.setup()
            try:
                await web.TCPSite(runner, "0.0.0.0", 8789).start()
                print("Private link — open in Windows, do not share or log:")
                print("http://" + HOST + "/#" + console.key, flush=True)
                await race(console.frames(), console.end.wait())
            finally:
                await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run())
