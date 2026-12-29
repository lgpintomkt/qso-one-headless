import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import service

TOKEN = "a" * 40
AUTH = {"Authorization": "Bearer " + TOKEN}


class StationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        path = "/mock/manager"
        self.boot = asyncio.Event()
        self.boot.set()
        self.closed = asyncio.Event()
        self.started = asyncio.Event()

        async def manager(reader, writer):
            self.writer = writer
            self.started.set()
            ready = asyncio.create_task(self.boot.wait())
            end = asyncio.create_task(reader.read())
            await asyncio.wait([ready, end], return_when=asyncio.FIRST_COMPLETED)
            if not end.done():
                writer.write(b"READY\n")
                await end
            ready.cancel()
            writer.close()
            self.closed.set()

        self.server = await asyncio.start_server(manager, "127.0.0.1", 0)

        async def open_manager(address):
            self.assertEqual(address, path)
            return await asyncio.open_connection(*self.server.sockets[0].getsockname())

        self.enterContext(patch("asyncio.open_unix_connection", open_manager))
        self.addCleanup(self.server.close)
        self.prepare = self.enterContext(patch("android.prepare", new_callable=AsyncMock))
        self.client = TestClient(TestServer(service.build(TOKEN, path, ttl=1)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def create(self, **options):
        res = await self.client.post("/v1/sessions", json=options, headers=AUTH)
        self.assertEqual(res.status, 202)
        self.path = res.headers["Location"]
        return await res.json()

    async def wait(self, state="ready"):
        async with asyncio.timeout(2):
            while True:
                res = await self.client.get(self.path, headers=AUTH)
                data = await res.json()
                if data["state"] == state:
                    return
                await asyncio.sleep(.01)

    async def ws(self, channel):
        return await self.client.ws_connect(self.path + "/" + channel, headers=AUTH)

    async def test_access(self):
        self.assertEqual((await self.client.get("/v1/health")).status, 401)
        self.assertEqual((await self.client.get("/v1/health", headers={
            **AUTH, "Origin": "https://example.com"})).status, 401)
        for data in ({"mode": "persistent"}, {"licensed": 1}, {"login": ["a", "b"]}):
            r = await self.client.post("/v1/sessions", headers=AUTH, json=data)
            self.assertEqual(r.status, 400)
        self.assertFalse(self.started.is_set())

    async def test_exclusivity_and_stop_during_boot(self):
        self.boot.clear()
        await self.create()
        await asyncio.wait_for(self.started.wait(), 1)
        res = await self.client.post("/v1/sessions", headers=AUTH, json={})
        self.assertEqual(res.status, 409)
        with self.assertRaises(WSServerHandshakeError):
            await self.ws("control")
        res = await self.client.delete(self.path, headers=AUTH)
        self.assertEqual(res.status, 204)
        await asyncio.wait_for(self.closed.wait(), 1)
        self.prepare.assert_not_called()

    async def test_expiry_and_renewal(self):
        await self.create()
        await self.wait()
        await asyncio.sleep(.6)
        r = await self.client.post(self.path + "/heartbeat", headers=AUTH)
        self.assertEqual(r.status, 200)
        await asyncio.sleep(.55)
        self.assertFalse(self.closed.is_set())
        await self.wait("closed")
        await asyncio.wait_for(self.closed.wait(), 1)
        old = self.path
        await self.create()
        self.assertNotEqual(old, self.path)
        self.assertEqual((await self.client.delete(old, headers=AUTH)).status, 404)
        await self.wait()

    async def test_events(self):
        self.boot.clear()
        await self.create()
        ws = await self.ws("events")
        self.assertEqual((await ws.receive_json())["state"], "starting")
        self.boot.set()
        self.assertEqual((await ws.receive_json())["state"], "ready")
        await ws.close()
        await self.wait()

    async def test_manager_exit(self):
        await self.create()
        await self.wait()
        ws = await self.ws("control")
        await ws.receive_json()
        self.writer.close()
        await self.wait("failed")
        await ws.close()

    async def test_login(self):
        with patch("android.sign_in", new_callable=AsyncMock) as login:
            res = await self.create(licensed=True, private=True, login=["name", "secret"])
            self.assertNotIn("secret", str(res))
            await self.wait()
            login.assert_awaited_once()
            self.assertTrue(self.prepare.call_args.kwargs["private"])

    async def test_media(self):
        send = AsyncMock()
        async def connect(http, ws):
            return send, asyncio.Event().wait
        with patch("transport.connect_cvd", connect):
            await self.create()
            await self.wait()
            ws = await self.ws("media")
            await ws.receive_json()
            await ws.send_json({"type": "request-offer"})
            await ws.send_json({"type": "stop"})
            await self.wait("closed")
            send.assert_awaited_once_with({"type": "request-offer", "ice_servers": []})
            await ws.close()

    async def test_control(self):
        async def shell(cmd, timeout):
            if cmd == "wm size":
                return "Physical size: 800x600"
            return "RELAY_INPUT_OK"

        with (patch("android.shell", side_effect=shell) as adb,
              patch("android.screen_png", return_value=b"frame")):
            await self.create()
            await self.wait()
            ws = await self.ws("control")
            await ws.receive_json()
            with self.assertRaises(WSServerHandshakeError):
                await self.ws("control")
            await ws.send_json({"type": "frame"})
            self.assertEqual(await ws.receive_bytes(), b"frame")
            await ws.send_json({"type": "pointer", "action": "down", "u": 32768, "v": 32768})
            self.assertTrue((await ws.receive_json())["pointerOK"])
            await ws.close()
            await self.wait("closed")
            self.assertIn("CANCEL 400 300", adb.call_args.args[0])

    async def test_gateway_client(self):
        import client
        with patch("android.screen_png", return_value=b"frame"):
            async with client.station(str(self.client.make_url("/")), TOKEN) as session:
                await session.ready()
                async with session.channel("control") as ws:
                    await ws.receive_json()
                    await ws.send_json({"type": "frame"})
                    self.assertEqual(await ws.receive_bytes(), b"frame")
            await asyncio.wait_for(self.closed.wait(), 1)

    async def test_relay_adapter(self):
        from aiohttp import web
        from relay_adapter import relay_session

        async def handler(request):
            browser = web.WebSocketResponse()
            await browser.prepare(request)
            await relay_session(browser, str(self.client.make_url("/")), TOKEN)
            return browser

        async def connect(http, ws):
            async def send(payload):
                await ws.send_json({"signal": payload})
            return send, asyncio.Event().wait

        app = web.Application()
        app.router.add_get("/session", handler)
        with patch("transport.connect_cvd", connect):
            async with TestClient(TestServer(app)) as gateway:
                ws = await gateway.ws_connect("/session")
                while not (await ws.receive_json(timeout=2)).get("ready"):
                    pass
                await ws.send_json({"type": "offer", "sdp": "test"})
                self.assertEqual((await ws.receive_json())["signal"]["sdp"], "test")
                await ws.send_json({"type": "stop"})
                await asyncio.wait_for(self.closed.wait(), 2)
                await ws.close()
