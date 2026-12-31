"""Station-local Chromium media endpoint. Adapted from HAMNET Relay."""
import asyncio as a
import math
from pathlib import Path
import secrets
import struct
import time

from aiohttp import ClientSession, TCPConnector, WSMsgType, web

import transport

# Width, JPEG quality, max active FPS, target image payload bytes/second.
PROFILES = {
    "economy": (360, 0.62, 4, 48000),
    "balanced": (540, 0.76, 10, 100000),
    "fast": (480, 0.65, 15, 200000),
    "turbo": (480, 0.60, 20, 350000),
}

FORMATS = ("relay", "pcm_s16le")
SAMPLES = struct.Struct("<320h")


def decode(frame):
    # Relay's signed logarithmic samples differ from G.711.
    def expand(x):
        return round(math.copysign((256 ** (abs(x) / 127) - 1) * 32767 / 255, x))
    return SAMPLES.pack(*(expand(max(-127, x)) for x in struct.unpack("320b", frame)))


def encode(frame):
    def compress(x):
        return round(math.copysign(127 * math.log1p(255 * abs(x) / 32768) / math.log(256), x))
    return struct.pack("320b", *(compress(x) for x in SAMPLES.unpack(frame)))


class Worker:
    socket = None
    beat = 0
    current = None

    def online(self):
        return bool(self.socket and not self.socket.closed and time.monotonic() - self.beat < 10)

    async def serve(self, request):
        if request.host != "127.0.0.1:8788":
            raise web.HTTPForbidden()
        name = request.match_info["name"]
        if name == "audio-status":
            return web.json_response(dict(online=self.online(), automatic=True,
                                          phase="active" if self.current else "waiting"))
        if name in ("bridge.js", "codec.js", "bridge.html"):
            return web.FileResponse(Path(__file__).parent / "worker" / name)
        if (name != "bridge" or self.socket is not None
                or request.headers.get("Origin") != "http://127.0.0.1:8788"):
            raise web.HTTPForbidden()
        ws = web.WebSocketResponse(heartbeat=10, compress=False, max_msg_size=131072)
        self.socket = ws
        self.beat = float("-inf")
        try:
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    data = msg.json()
                    if data.get("heartbeat") is True:
                        self.beat = time.monotonic()
                    elif self.current and data.get("session") == self.current.key:
                        await self.current.message(data)
                elif msg.type == WSMsgType.BINARY and self.current:
                    await self.current.packet(msg.data)
        finally:
            self.socket = None
            if self.current:
                self.current.lost.set()
        return ws

    async def local_server(self, app):
        private = web.Application()
        private.router.add_get("/{name}", self.serve)
        runner = web.AppRunner(private, access_log=None, shutdown_timeout=2)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 8788).start()
            yield
        finally:
            if self.socket:
                await self.socket.close()
            await runner.cleanup()


class Voice:
    def __init__(self, worker, display, fmt):
        self.worker = worker
        self.owner = worker.socket
        self.display = display
        self.fmt = fmt
        self.lost = a.Event()
        self.levels = {}
        self.queue = a.Queue(5)
        self.key = secrets.token_urlsafe(32)
        self.client = None
        self.ready = False
        self.video = False
        self.pending = None
        self.retry = 0
        self.stats = dict(source="starting", frames=0, bytes=0, samples=0, misses=0)

    def picture(self, data):
        # A fresh challenge per pull prevents late responses crossing sessions.
        if not self.pending or len(data) > 98304 + 17:
            return
        token, future = self.pending
        if not future.done() and data.startswith(token):
            jpeg = data[len(token):]
            valid = jpeg.startswith(b"\xff\xd8\xff") and jpeg.endswith(b"\xff\xd9")
            future.set_result(jpeg if valid else None)

    async def pull(self, profile):
        if (self.worker.current is not self or not self.video or self.owner.closed
                or time.monotonic() < self.retry):
            return None
        token = b"\x00" + secrets.token_bytes(16)
        future = a.get_running_loop().create_future()
        self.pending = token, future
        try:
            async with a.timeout(0.35):
                await self.owner.send_json({"session": self.key, "pull": token.hex(),
                                            "width": profile[0], "quality": profile[1]})
                jpeg = await future
                if jpeg and self.worker.current is self:
                    return jpeg
        except (TimeoutError, ConnectionError):
            pass
        finally:
            self.pending = None
        self.retry = time.monotonic() + 3
        self.stats["misses"] += 1
        return None

    async def send_json(self, data):
        await self.owner.send_json({"session": self.key, **data})

    async def message(self, data):
        if data.get("video") is True:
            self.video = True
        elif isinstance(data.get("levels"), dict):
            self.levels = {k: v for k, v in data["levels"].items()
                           if k in ("mic", "output", "micPeak", "outputPeak", "tx", "rx",
                                    "videoBytes", "decoded", "scheduled", "sourceEnergy") and type(v) is int and 0 <= v < 2**53}
        elif data.get("failed"):
            self.lost.set()
        elif data.get("ready"):
            self.ready = True
            if self.client:
                await self.client.send_str("ready")
        elif "signal" in data:
            await self.forward(data["signal"])

    async def packet(self, data):
        if data.startswith(b"\0"):
            self.picture(data)
        elif self.ready and self.client and len(data) == 363 and data.startswith(self.key.encode()):
            if self.queue.full():
                self.queue.get_nowait()
            self.queue.put_nowait(data[43:])

    async def audio(self, ws, *, receive_only=False):
        self.client = ws
        if self.ready:
            await ws.send_str("ready")

        async def receive():
            async for msg in ws:
                if receive_only or msg.type != WSMsgType.BINARY or len(msg.data) != (320 if self.fmt == "relay" else 640):
                    return
                if self.ready and self.worker.online():
                    await self.owner.send_bytes(msg.data if self.fmt == "relay" else encode(msg.data))

        async def send():
            while True:
                data = await self.queue.get()
                await ws.send_bytes(data if self.fmt == "relay" else decode(data))

        await transport.race(receive(), send())

    async def run(self):
        async with ClientSession(connector=TCPConnector(ssl=False), trust_env=False) as http:
            self.forward, read = await a.wait_for(transport.connect_cvd(http, self), 20)
            if not self.worker.online() or self.owner is not self.worker.socket:
                raise ConnectionError("Station worker lost")
            self.worker.current = self
            try:
                start = {"start": self.key}
                if self.display in PROFILES:
                    start["display"] = self.display
                await self.owner.send_json(start)

                async def monitor():
                    while self.worker.online() and not self.lost.is_set():
                        await a.sleep(1)

                await transport.race(read(), monitor())
                raise ConnectionError("Station stream ended")
            finally:
                self.worker.current = None
                if not self.owner.closed:
                    async with a.timeout(2):
                        await self.owner.send_json({"end": self.key})
