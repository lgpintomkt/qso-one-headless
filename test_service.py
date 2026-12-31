import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import service
import bridge

TOKEN = "a" * 40
AUTH = {"Authorization": "Bearer " + TOKEN}


class StationTest(unittest.IsolatedAsyncioTestCase):
    async def test_automated_radio_routes(self):
        for flag in ("0", "1"):
            with patch.dict("os.environ", HEADLESS_PTT=flag):
                response = await self.client.get("/v1/capabilities", headers=AUTH)
                self.assertEqual((await response.json())["radio_routes"], [
                    dict(network="dmr", provider="brandmeister", destination="visible_group", ptt=flag == "1")])

    async def test_setup_only(self):
        import lifecycle
        records = []
        with patch("android.login_screen", return_value=True), patch("android.verify_focus"), \
                patch("android.sign_in") as login, patch("radio.change") as change, \
                patch("mic_test.play") as playback:
            await lifecycle.setup_only(str(self.client.make_url("/")).rstrip("/"), TOKEN, True,
                                       emit=lambda stage, **kw: records.append((stage, kw)))
            self.assertTrue(records[0][1]["login_ready"])
            self.assertGreaterEqual(records[0][1]["setup_s"], 0)
            self.assertEqual(records[-1][0], "Station released")
            login.assert_not_awaited()
            change.assert_not_awaited()
            playback.assert_not_awaited()
            self.assertIsNone(self.worker.current)

    async def test_deferred_login(self):
        self.boot.clear()
        form = self.enterContext(patch("android.login_screen", return_value=True))
        self.enterContext(patch("android.verify_focus"))
        sign = self.enterContext(patch("android.sign_in"))
        options = dict(display="off", licensed=True, private=True, defer_login=True)
        for override in (dict(licensed=False), dict(login=["u","p"]), dict(display="png"),
                         dict(private=None), dict(defer_login=1)):
            response = await self.client.post("/v1/sessions", headers=AUTH, json=options | override)
            self.assertEqual(response.status, 400)
        await self.create(**options)
        async def submit():
            return await self.client.post(self.path + "/login", headers=AUTH, json={"login":["u","p"]})
        self.assertEqual((await submit()).status, 409)
        self.boot.set()
        async with asyncio.timeout(1):
            while not (await (await self.client.get(self.path, headers=AUTH)).json())["login_ready"]:
                await asyncio.sleep(.01)
        form.assert_awaited_once()
        sign.assert_not_awaited()
        self.assertEqual((await submit()).status, 202)
        self.assertEqual((await submit()).status, 409)
        await self.wait()
        sign.assert_awaited_once()

    async def test_fast_setup_one_inspection(self):
        await self.create()
        await self.wait()
        xml = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
          content-desc="Hardware PTT button users"><node package="com.qsoone.qso_one"
          class="android.widget.Button" enabled="true" clickable="true" content-desc="Continue"
          bounds="[56,1103][664,1194]"/></node></hierarchy>"""
        with patch("android.verify_focus"), patch("android.form_xml", return_value=xml) as read, \
                patch("android.shell") as shell:
            for status in (202, 200):
                r = await self.client.post(self.path + "/onboarding", headers=AUTH, json={"next":"dmr"})
                self.assertEqual(r.status, status)
                if status == 202:
                    self.assertEqual(read.await_count, 1)
            shell.assert_awaited_once()
            self.assertEqual(read.await_count, 2)

    async def test_mic_missing_tree_diagnostics(self):
        await self.prepare_ptt()
        with patch.dict("os.environ", HEADLESS_MICROPHONE="1"), patch(
                "discovery.inspect_screen", side_effect=service.discovery.MissingHierarchy("private")):
            res = await self.client.post(self.path+"/mic-test", headers=AUTH, data=bytes([40])*320000)
            self.assertEqual(res.status, 503)
            status = await (await self.client.get(self.path, headers=AUTH)).json()
            self.assertEqual(status["mic_test"], dict(phase="interrupted", failedPhase="checking",
                             failure="missing_hierarchy", frames=0, missingReads=3))
            self.command.assert_not_awaited()

    async def test_mic_conflict_diagnostics(self):
        import lifecycle
        from client import Session
        from aiohttp import ClientSession, ClientResponseError
        await self.prepare_ptt()
        with patch.dict("os.environ", HEADLESS_MICROPHONE="1"), patch(
                "discovery.inspect_screen", return_value=dict(application="qso_one", screen="login")):
            async with ClientSession(headers=AUTH, raise_for_status=True) as http:
                client = Session(http, str(self.client.make_url(self.path)))
                with self.assertRaises(ClientResponseError) as caught:
                    await client.microphone_test(bytes([40])*320000)
                self.assertEqual(lifecycle.cause(caught.exception),
                                 "HTTP 409 at mic-test screen_changed frames=0")
                self.command.assert_not_awaited()

    async def lifecycle_case(self, *, blocked=False, absent=False, deferred=False, standby=False, quick=False, gateway=False):
        import lifecycle
        import radio
        from test_mic_test import page
        from unittest.mock import call
        worker = await self.attach_worker()

        async def peer():
            key = (await worker.receive_json())["start"]
            await worker.send_json({"session": key, "ready": True})
            while not self.closed.is_set():
                await worker.send_bytes(key.encode() + bytes(320))
                await asyncio.sleep(.02)

        self.enterContext(patch.dict("os.environ", HEADLESS_PTT="1", HEADLESS_MICROPHONE="1"))
        self.enterContext(patch("service.Path.is_socket", return_value=True))
        login = self.enterContext(patch("android.sign_in", new_callable=AsyncMock))
        self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        self.enterContext(patch("android.form_xml", return_value="<hierarchy><node/></hierarchy>"))
        self.enterContext(patch("android.shell", return_value="QSO_MIC_OK"))
        target = (None, "busy") if blocked else ((360, 974), None)
        self.enterContext(patch("ptt.check_target", return_value=target))
        command = self.enterContext(patch("transport.command_ok", return_value=True))
        retry = page("Try again", "Continue without a microphone")
        done = page("Finish")
        pages = [retry, retry, done, done, dict(screen="dmr_directory", application="qso_one", actions=[])]
        if quick:
            pages = [page(), retry, pages[-1]]
            playback = self.enterContext(patch("mic_test.play"))
        if quick:
            from test_discovery import Inspection
            import discovery
            pages.append(discovery.snapshot(Inspection().page("Keep screen on", "Skip", "Next")))
        self.enterContext(patch("discovery.inspect_screen", side_effect=pages))
        ready = dict(provider_status="on", call_type="group")
        directory = radio.Screen("dmr_directory", targets={9 if absent else 268401: (606, 792)}, **ready)
        active = radio.Screen("dmr_connected", "connected", 268401, **ready)
        observations = [directory, active, directory]
        if quick:
            observations.insert(0, radio.Screen("screen_tour"))
        self.enterContext(patch("radio.observe", side_effect=observations))
        change = self.enterContext(patch("radio.change", side_effect=[
            active, radio.Screen("dmr_directory", "disconnected", **ready)]))
        stages = []
        verified = {}
        def emit(stage, **fields):
            stages.append(stage)
            if stage == "Connection verified":
                verified.update(fields)
        clip = bytearray() if quick else bytearray([40])*320000
        task = asyncio.create_task(peer())
        try:
            reader = None
            if deferred:
                self.enterContext(patch("android.login_screen", return_value=[{}, {}, {}]))
                if standby:
                    self.enterContext(patch("android.verify_licence_prompt"))
                    self.enterContext(patch("android.advance_setup"))
                    response = await self.client.put("/v1/standby", headers=AUTH,
                                                     json={})
                    self.assertEqual(response.status, 202)
                    async with asyncio.timeout(2):
                        while (await (await self.client.get("/v1/station", headers=AUTH)).json())["standby"]["state"] != "ready":
                            await asyncio.sleep(.01)
                reader = lambda private: (["email", "password"], lambda: self.fail("read clip") if quick else clip)
            if gateway:
                import hamnet_dmr
                async def handler(call):
                    self.assertEqual(call.group, 268401)
                    self.assertEqual(len(await call.receive()), 320)
                    async with call.ptt() as channel:
                        self.assertEqual((await channel.receive_json())["talkgroup"], 268401)
                        await channel.send_json({"cancel": True})
                        self.assertEqual((await channel.receive_json())["result"], "cancelled")
                    stages.append("PTT readiness verified")
                base = str(self.client.make_url("/"))
                self.assertEqual((await hamnet_dmr.standby(base, TOKEN))["standby"]["state"], "ready")
                credentials = AsyncMock(return_value=["email", "password"])
                run = hamnet_dmr.serve_dmr(base, TOKEN, licensed=True, private=True, group=268401,
                                           credentials=credentials, handler=handler, progress=emit)
            else:
                run = lifecycle.exercise(str(self.client.make_url("/")).rstrip("/"), TOKEN,
                                         login=["email", "password"], licensed=True, private=True,
                                         recording=clip, input_reader=reader, skip_mic=quick, emit=emit)
            if absent or blocked:
                with self.assertRaises(ExceptionGroup) as error:
                    await run
                self.assertIn("connectable" if absent else "preflight", lifecycle.cause(error.exception))
            else:
                sample = await run
                if gateway:
                    credentials.assert_awaited_once()
                self.assertGreaterEqual(sample["packets"], 1 if gateway else 50)
                self.assertFalse(sample["nonzero"])
                self.assertIn("PTT readiness verified", stages)
                self.assertGreater(verified["ready_to_connected_s"], 0)
                self.assertTrue(verified["under_30s"])
                self.assertEqual(stages[-2:], ["Reader summary", "Station released"])
            login.assert_awaited_once()
            if quick:
                playback.assert_not_awaited()
                self.assertNotIn("Calibration", stages)
                self.assertNotIn("Recording received", stages)
                self.assertEqual(stages.count("Onboarding step"), 4)
            self.assertFalse(any(clip))
            self.assertEqual(change.await_args_list, [] if absent else [
                call(268401), call(None, expected_group=268401)])
            command.assert_not_awaited()
            await asyncio.wait_for(self.closed.wait(), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_relay_live_context(self):
        await self.lifecycle_case(deferred=True, standby=True, quick=True, gateway=True)
        self.assertEqual((await self.client.delete("/v1/standby", headers=AUTH)).status, 204)

    async def test_warm_only_claim_cannot_boot_cold(self):
        for required, expected in [(True, 409), (1, 400)]:
            response = await self.client.post("/v1/sessions", headers=AUTH, json={
                "display":"off", "licensed":True, "private":True, "defer_login":True,
                "require_standby":required})
            self.assertEqual(response.status, expected)
        self.prepare.assert_not_awaited()

    async def test_quick_lifecycle(self):
        await self.lifecycle_case(deferred=True, standby=True, quick=True)
        self.assertEqual((await self.client.delete("/v1/standby", headers=AUTH)).status, 204)

    async def test_start_then_skip_experiment(self):
        from aiohttp import ClientSession
        from client import Session
        from test_mic_test import page
        await self.create()
        await self.wait()
        steps = []
        pages = [page("Start"), page("Start"), page(),
                 page("Try again", "Continue without a microphone"),
                 dict(screen="dmr_directory", application="qso_one", actions=[])]
        with patch.dict("os.environ", HEADLESS_MICROPHONE="1"), patch(
                "android.verify_focus"), patch("android.shell") as shell, patch(
                "discovery.inspect_screen", side_effect=pages), patch("mic_test.play") as play:
            async with ClientSession(headers=AUTH, raise_for_status=True) as http:
                client = Session(http, str(self.client.make_url(self.path)))
                async with asyncio.TaskGroup() as group:
                    pulse = group.create_task(client.renew(.25))
                    try:
                        result = await client.finish_setup(fast=True, skip_mic=True, start_mic=True,
                                                           on_step=lambda **kw: steps.append(kw))
                    finally:
                        pulse.cancel()
            self.assertEqual(result["attempted"], ["start_mic_test", "skip_mic_test"])
            self.assertEqual([x.args[0] for x in shell.await_args_list], ["input tap 20 30", "input tap 20 130"])
            self.assertGreater(next(x for x in steps if x["step"] == "skip_mic_test")["start_to_skip_s"], 0)
            play.assert_not_awaited()

    async def test_start_requires_opt_in_and_explicit_skip(self):
        from test_mic_test import page
        await self.create()
        await self.wait()
        with patch("android.verify_focus"), patch("android.shell") as shell, patch(
                "discovery.inspect_screen", return_value=page("Start")):
            for body, expected in [({"skip_mic": True}, 200), ({"start_mic": True}, 400),
                                   ({"skip_mic": False, "start_mic": True}, 400),
                                   ({"skip_mic": True, "start_mic": 1}, 400),
                                   ({"skip_mic": True, "start_mic": True}, 403)]:
                with patch.dict("os.environ", HEADLESS_MICROPHONE="0"):
                    response = await self.client.post(self.path+"/onboarding", headers=AUTH,
                                                      json=dict(body, next="dmr"))
                    self.assertEqual(response.status, expected)
            shell.assert_not_awaited()

    async def test_fast_skip_requires_opt_in_and_taps_once(self):
        from test_mic_test import page
        await self.create()
        await self.wait()
        with patch("android.verify_focus"), patch("android.shell") as shell, patch(
                "discovery.inspect_screen", return_value=page("Continue without a microphone")):
            for body, expected in [({"next":"dmr"}, 200), ({"next":"dmr", "skip_mic":1}, 400),
                                   ({"next":"dmr", "skip_mic":True}, 202),
                                   ({"next":"dmr", "skip_mic":True}, 200)]:
                response = await self.client.post(self.path+"/onboarding", headers=AUTH, json=body)
                self.assertEqual(response.status, expected)
            shell.assert_awaited_once_with("input tap 20 30", 3)

    async def test_standby_lifecycle(self):
        await self.lifecycle_case(deferred=True, standby=True)
        self.assertEqual((await self.client.delete("/v1/standby", headers=AUTH)).status, 204)

    async def test_warm_lifecycle(self):
        await self.lifecycle_case(deferred=True)

    async def test_lifecycle(self):
        await self.lifecycle_case()

    async def test_lifecycle_blocked(self):
        await self.lifecycle_case(blocked=True)

    async def test_lifecycle_absent(self):
        await self.lifecycle_case(absent=True)

    def test_capture_codec(self):
        from capture_wsl import relay
        frame = bridge.SAMPLES.pack(*([-32768, 0, 1, -3, 42, -89, 870, 32767]*40))
        self.assertEqual(relay(frame), bridge.encode(frame))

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
        self.worker = bridge.Worker()
        self.client = TestClient(TestServer(service.build(
            TOKEN, path, ttl=1, worker=self.worker, dmr=True)))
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

    async def test_screen(self):
        await self.create()
        await self.wait()
        ws = await self.ws("control")
        await ws.receive_json()
        xml = '<hierarchy><node package="com.qsoone.qso_one" text="Redes"/></hierarchy>'
        with patch("android.verify_focus"), patch("android.form_xml", return_value=xml):
            r = await self.client.get(self.path + "/screen", headers=AUTH)
            self.assertEqual(r.status, 200)
            self.assertEqual((await r.json())["controls"][0]["text"], "redes")
            self.assertEqual(r.headers["Cache-Control"], "no-store")
        await ws.close()

    async def test_onboarding_step(self):
        await self.create()
        await self.wait()
        xml = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
          content-desc="Hardware PTT button users"><node package="com.qsoone.qso_one"
          class="android.widget.Button" enabled="true" clickable="true" content-desc="Continue"
          bounds="[56,1103][664,1194]"/></node></hierarchy>"""
        with patch("android.verify_focus"), patch("android.form_xml", return_value=xml), \
                patch("android.shell") as shell:
            for action, expected in [("connect", 409), ("continue_ptt_tip", 202),
                                     ("continue_ptt_tip", 409)]:
                response = await self.client.post(self.path + "/onboarding", headers=AUTH,
                                                  json={"action": action})
                self.assertEqual(response.status, expected)
            shell.assert_awaited_once_with("input tap 360 1148", 3)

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

    async def attach_worker(self):
        from aiohttp import web
        app = web.Application()
        app.router.add_get("/{name}", self.worker.serve)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        headers = {"Host": "127.0.0.1:8788"}
        ws = await client.ws_connect("/bridge", headers=headers, origin="http://127.0.0.1:8788")
        await ws.send_json({"heartbeat": True})
        async with asyncio.timeout(1):
            while not self.worker.online():
                await asyncio.sleep(.01)
        async def connect(http, signals):
            return AsyncMock(), asyncio.Event().wait
        self.enterContext(patch("transport.connect_cvd", connect))
        return ws

    async def prepare_ptt(self):
        self.enterContext(patch.dict("os.environ", HEADLESS_PTT="1"))
        worker = await self.attach_worker()
        await self.create(display="off", audio="relay", ptt=True)
        start = await worker.receive_json(timeout=1)
        await worker.send_json({"session": start["start"], "ready": True})
        async with asyncio.timeout(.5):
            while not self.worker.current.ready:
                await asyncio.sleep(.005)
        self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        self.enterContext(patch("android.form_xml", return_value="<hierarchy><node/></hierarchy>"))
        self.enterContext(patch("ptt.check_target", return_value=((360, 974), None)))
        self.command = self.enterContext(patch("transport.command_ok", return_value=True))
        return worker

    async def press(self):
        ws = await self.ws("ptt?talkgroup=268401")
        ready = await ws.receive_json(timeout=1)
        self.assertEqual(ready["talkgroup"], 268401)
        await ws.send_json({"down": ready["ready"]})
        self.assertTrue((await ws.receive_json(timeout=1))["capture"])
        await ws.send_bytes(bytes(320))
        self.assertTrue((await ws.receive_json(timeout=1))["pressed"])
        return ws

    async def test_recording_through_station(self):
        from aiohttp import ClientSession
        from client import Session
        from test_mic_test import page
        worker = await self.prepare_ptt()
        retry = page("Try again", "Continue without a microphone")
        with patch.dict("os.environ", HEADLESS_MICROPHONE="1"), \
                patch("discovery.inspect_screen", side_effect=[retry, retry, retry]), \
                patch("android.shell", new_callable=AsyncMock) as tap:
            async with ClientSession(headers=AUTH, raise_for_status=True) as http:
                client = Session(http, str(self.client.make_url(self.path)))
                heartbeat = asyncio.create_task(client.renew(.25))
                try:
                    result = await client.finish_setup(recording=bytes([40])*320000)
                    self.assertEqual(result["attempted"], ["mic_test"])
                    self.assertEqual(result["microphone"]["result"], "retry")
                    self.assertEqual(await worker.receive_bytes(timeout=1), bytes([40])*320)
                    tap.assert_awaited_once_with("input tap 20 30", 3)
                    self.command.assert_not_awaited()
                finally:
                    heartbeat.cancel()
                    await asyncio.gather(heartbeat, return_exceptions=True)

    async def test_mic_upload(self):
        await self.prepare_ptt()
        raw = bytes([50])*320000
        with patch.dict("os.environ", HEADLESS_MICROPHONE="0"):
            r = await self.client.post(self.path + "/mic-test", headers=AUTH, data=raw)
            self.assertEqual(r.status, 403)
        with patch.dict("os.environ", HEADLESS_MICROPHONE="1"), patch("mic_test.play") as play:
            for body in (b"short", bytes(320000)):
                r = await self.client.post(self.path + "/mic-test", headers=AUTH, data=body)
                self.assertEqual(r.status, 400)
            play.assert_not_called()
            play.return_value = {"result": "testing", "frames": 2000}
            r = await self.client.post(self.path + "/mic-test", headers=AUTH, data=raw)
            self.assertEqual(r.status, 200)
            self.assertEqual(play.await_args.args[1], bytes(320000))

    async def test_bound_network_route(self):
        from test_networks import panel, directory
        await self.prepare_ptt()
        data = {"network": "p25", "destination": "123"}

        async def post(op, body=data):
            return await self.client.post(self.path + "/radio/" + op, json=body, headers=AUTH)

        with patch.dict("os.environ", HEADLESS_NETWORKS="0"):
            self.assertEqual((await post("connect")).status, 403)
        self.enterContext(patch.dict("os.environ", HEADLESS_NETWORKS="1"))
        self.enterContext(patch("network_radio.asyncio", sleep=AsyncMock()))
        shell = self.enterContext(patch("android.shell", new_callable=AsyncMock))
        idle, active = directory("p25"), panel("p25")
        with patch("android.form_xml", side_effect=[idle]*4 + [active]*7 + [idle]*2):
            self.assertEqual((await post("select", {"network": "p25"})).status, 200)
            self.assertEqual((await post("connect")).status, 200)
            self.assertEqual((await post("hangup", dict(data, destination="456"))).status, 409)
            self.assertEqual((await post("state")).status, 200)
            with self.assertRaises(WSServerHandshakeError):
                await self.ws("ptt?talkgroup=123")
            ws = await self.ws("ptt?route=current")
            ready = await ws.receive_json(timeout=1)
            self.assertEqual(ready["network"], "p25")
            self.assertEqual(ready["destination"], "123")
            await ws.send_json({"cancel": True})
            self.assertEqual(await ws.receive_json(timeout=1), {"result": "cancelled"})
            await ws.close()
            self.assertEqual((await post("hangup")).status, 200)
            self.assertEqual((await post("state")).status, 409)
        self.assertEqual(shell.await_count, 2)
        self.command.assert_not_awaited()

    async def test_ptt_disabled(self):
        with patch.dict("os.environ", HEADLESS_PTT="0"):
            r = await self.client.post("/v1/sessions", headers=AUTH, json={"ptt": True, "audio": "relay"})
            self.assertEqual(r.status, 403)

    async def test_ptt_press_and_up(self):
        worker = await self.prepare_ptt()
        ws = await self.press()
        with self.assertRaises(WSServerHandshakeError):
            await self.ws("ptt?talkgroup=9")
        self.assertEqual((await self.client.get(self.path + "/state", headers=AUTH)).status, 409)
        await ws.send_bytes(b"x" * 320)
        self.assertEqual(await worker.receive_bytes(timeout=1), b"x" * 320)
        await ws.send_str("up")
        self.assertEqual(await ws.receive_json(timeout=1), {"result": "released"})
        self.assertEqual([x.args[0] for x in self.command.await_args_list],
                         ["input touchscreen motionevent DOWN 360 974",
                          "input touchscreen motionevent UP 360 974"])
        await ws.close()
        await self.wait()

    async def test_ptt_proxy(self):
        from aiohttp import ClientSession
        from client import Session
        import console
        worker = await self.prepare_ptt()
        async with ClientSession(headers=AUTH) as http:
            session = Session(http, str(self.client.make_url(self.path)))
            viewer = console.Console(session, None, rx=True)
            async with TestClient(TestServer(viewer.application())) as browser:
                headers = {"Host": console.HOST, "Origin": "http://" + console.HOST}
                for key in ("wrong", viewer.key):
                    ws = await browser.ws_connect("/ptt", headers=headers)
                    await ws.send_json({"key": key, "talkgroup": 268401})
                    if key != viewer.key:
                        await ws.receive(timeout=1)
                        self.assertTrue(ws.closed)
                        continue
                    ready = await ws.receive_json(timeout=1)
                    await ws.send_json({"down": ready["ready"]})
                    await ws.receive_json(timeout=1)
                    await ws.send_bytes(bytes(320))
                    self.assertTrue((await ws.receive_json(timeout=1))["pressed"])
                    await ws.send_bytes(b"a" * 320)
                    self.assertEqual(await worker.receive_bytes(timeout=1), b"a" * 320)
                    await ws.send_str("up")
                    self.assertEqual(await ws.receive_json(timeout=1), {"result": "released"})
                    await ws.close()
        self.assertEqual(self.command.await_count, 2)

    async def test_ptt_quick_release(self):
        await self.prepare_ptt()
        ws = await self.ws("ptt?talkgroup=9")
        ready = await ws.receive_json(timeout=1)
        await ws.send_json({"down": ready["ready"]})
        await ws.send_str("up")
        await ws.receive_json(timeout=1)
        self.assertEqual(await ws.receive_json(timeout=1), {"result": "cancelled"})
        self.command.assert_not_awaited()
        await ws.close()

    async def test_ptt_transient_dump(self):
        await self.prepare_ptt()
        with patch("android.form_xml", side_effect=["", "<hierarchy><node/></hierarchy>"]) as dump:
            ws = await self.ws("ptt?talkgroup=268401")
            self.assertIn("ready", await ws.receive_json(timeout=1))
            self.assertEqual(dump.await_count, 2)
            await ws.close()
        self.command.assert_not_awaited()

    async def test_ptt_missing_twice(self):
        await self.prepare_ptt()
        with patch("android.form_xml", side_effect=["", "<partial"]) as dump:
            ws = await self.ws("ptt?talkgroup=268401")
            self.assertEqual(await ws.receive_json(timeout=1), {"result":"blocked","reason":"missing_dump"})
            self.assertEqual(dump.await_count, 2)
            await ws.close()
        self.command.assert_not_awaited()

    async def test_ptt_block_no_retry(self):
        await self.prepare_ptt()
        with patch("ptt.check_target", return_value=(None, "not_listening")) as check:
            ws = await self.ws("ptt?talkgroup=268401")
            self.assertEqual(await ws.receive_json(timeout=1), {"result":"blocked","reason":"not_listening"})
            check.assert_called_once()
            await ws.close()
        self.command.assert_not_awaited()

    async def test_ptt_stale(self):
        await self.prepare_ptt()
        ws = await self.ws("ptt?talkgroup=9")
        await ws.receive_json(timeout=1)
        await ws.send_json({"down": "stale"})
        self.assertEqual(await ws.receive_json(timeout=1), {"result": "cancelled"})
        self.command.assert_not_awaited()
        await ws.close()

    async def test_ptt_limits(self):
        await self.prepare_ptt()
        for limit in ("GAP_SECONDS", "MAX_SECONDS"):
            with patch("ptt." + limit, .08):
                ws = await self.press()
                self.assertEqual(await ws.receive_json(timeout=.5), {"result": "timeout"})
                self.assertIn(" UP ", self.command.await_args.args[0])
                await ws.close()

    async def test_ptt_lost(self):
        await self.prepare_ptt()
        ws = await self.press()
        await ws.close()
        self.assertIn(" UP ", self.command.await_args.args[0])

    async def test_ptt_failed_release_ends_lease(self):
        await self.prepare_ptt()
        self.command.side_effect = [True, False]
        ws = await self.press()
        await ws.send_str("up")
        await self.wait("closed")
        await ws.close()

    async def test_missing_worker(self):
        response = await self.client.post("/v1/sessions", headers=AUTH, json={"audio": "relay"})
        self.assertEqual(response.status, 503)
        self.assertFalse(self.started.is_set())

    async def test_discovery_receive_only(self):
        import console
        from client import Session
        from aiohttp import ClientSession
        worker = await self.attach_worker()
        await self.create(display="png", audio="relay")
        key = (await worker.receive_json(timeout=1))["start"]
        async with ClientSession(headers=AUTH) as http:
            session = Session(http, str(self.client.make_url(self.path)))
            viewer = console.Console(session, None, rx=True)
            async with TestClient(TestServer(viewer.application())) as browser:
                headers = {"Host": console.HOST}
                self.assertEqual((await browser.get("/rx", headers=headers)).status, 401)
                headers["X-Discovery"] = viewer.key
                self.assertEqual((await browser.post("/rx", headers=headers)).status, 405)
                task = asyncio.create_task(viewer.audio())
                try:
                    await worker.send_json({"session": key, "ready": True})
                    for value in (0, 60):
                        response = await browser.get("/rx", headers=headers)
                        packet = bytes([value]) * 320
                        async with asyncio.timeout(.4):
                            while not self.worker.current.client:
                                await asyncio.sleep(.005)
                            await worker.send_bytes(key.encode() + packet)
                            self.assertEqual(await response.content.readexactly(320), packet)
                        response.close()
                        self.assertFalse(task.done())
                        self.assertFalse(viewer.end.is_set())
                finally:
                    viewer.end.set()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_pcm_without_screen(self):
        worker = await self.attach_worker()
        await self.create(display="off", audio="pcm_s16le")
        start = await worker.receive_json(timeout=1)
        self.assertNotIn("display", start)
        key = start["start"]
        with self.assertRaises(WSServerHandshakeError):
            await self.ws("control")
        audio = await self.ws("audio")
        await worker.send_json({"session": key, "ready": True})
        self.assertEqual(await audio.receive_str(timeout=1), "ready")
        await worker.send_bytes(b"x" * 43 + bytes(320))
        await worker.send_bytes(key.encode() + b"\x7f\x81" * 160)
        frame = await audio.receive_bytes(timeout=1)
        self.assertEqual(frame, b"\xff\x7f\x01\x80" * 160)
        await audio.send_bytes(frame)
        self.assertEqual(await worker.receive_bytes(timeout=1), b"\x7f\x81" * 160)
        await audio.close()
        self.assertEqual(await worker.receive_json(timeout=1), {"end": key})
        await self.wait("closed")

    async def test_display(self):
        self.enterContext(patch("android.screen_png", return_value=b"PNG"))
        self.enterContext(patch("android.shell", new_callable=AsyncMock))
        worker = await self.attach_worker()
        await self.create(display="fast")
        start = await worker.receive_json(timeout=1)
        key = start["start"]
        self.assertEqual(start["display"], "fast")
        await worker.send_json({"session": key, "video": True})
        ws = await self.ws("control")
        await ws.receive_json()
        await ws.send_json({"type": "back"})
        jpeg = b"\xff\xd8\xffimage\xff\xd9"
        for index in range(3):
            await ws.send_json({"type": "frame"})
            pull = await worker.receive_json(timeout=1)
            self.assertEqual(pull["width"], 480)
            await worker.send_bytes(bytes(17) + jpeg)
            await worker.send_bytes(bytes.fromhex(pull["pull"]) + (jpeg if index < 2 else b""))
            if index == 1:
                self.assertEqual(await ws.receive_json(timeout=1), {"unchanged": True})
            else:
                self.assertEqual(await ws.receive_bytes(timeout=1), jpeg if index == 0 else b"PNG")
        await ws.close()
        await self.wait("closed")

    async def test_state_only(self):
        from test_radio import DIRECTORY
        await self.create()
        await self.wait()
        with patch("android.verify_focus"), patch("android.form_xml", return_value=DIRECTORY):
            response = await self.client.get(self.path + "/state", headers=AUTH)
            self.assertEqual((await response.json())["visible_talkgroups"], [268])
        async with TestClient(TestServer(service.build(TOKEN, "/mock/manager"))) as disabled:
            created = await disabled.post("/v1/sessions", headers=AUTH, json={})
            path = created.headers["Location"]
            self.assertEqual((await disabled.post(path + "/disconnect", headers=AUTH)).status, 403)

    async def test_hangup_only(self):
        import radio
        async with TestClient(TestServer(service.build(TOKEN, "/mock/manager"))) as api:
            created = await api.post("/v1/sessions", headers=AUTH, json={})
            path = created.headers["Location"]
            async with asyncio.timeout(2):
                while (await (await api.get(path, headers=AUTH)).json())["state"] != "ready":
                    await asyncio.sleep(.01)
            async def submit(tg):
                return await api.post(path + "/hangup", headers=AUTH, json={"talkgroup": tg})
            with patch.dict("os.environ", HEADLESS_HANGUP="0"):
                self.assertEqual((await submit(268401)).status, 403)
            with patch.dict("os.environ", HEADLESS_HANGUP="1"):
                self.assertEqual((await submit(True)).status, 400)
                self.assertEqual((await api.post(path + "/connect", headers=AUTH)).status, 403)
                with patch("radio.change", return_value=radio.Screen("dmr_directory", "disconnected")) as fn:
                    self.assertEqual((await submit(268401)).status, 200)
                    fn.assert_awaited_once_with(None, expected_group=268401)

    async def test_connect_diagnostics(self):
        import radio, lifecycle
        from client import Session
        from aiohttp import ClientSession, ClientResponseError
        await self.create()
        await self.wait()
        async with ClientSession(headers=AUTH, raise_for_status=True) as http:
            session = Session(http, str(self.client.make_url(self.path)))
            with patch("radio.change", side_effect=radio.Rejected("tour_visible")) as change:
                with self.assertRaises(ClientResponseError) as err:
                    await session.connect_dmr(268401)
                self.assertEqual(lifecycle.cause(err.exception), "HTTP 409 at connect tour_visible")
                change.assert_awaited_once_with(268401)

    async def test_dmr_api(self):
        import radio
        await self.create()
        await self.wait()
        request = {"network": "dmr", "server": "brandmeister", "talkgroup": 268}

        async def submit(data):
            return await self.client.post(self.path + "/connect", headers=AUTH, json=data)

        self.assertEqual((await submit({**request, "talkgroup": True})).status, 400)
        with patch("radio.change", side_effect=radio.Unconfirmed):
            self.assertEqual((await submit(request)).status, 504)
        with patch("radio.change", return_value=radio.Screen("dmr_connected", "connected", 268)) as fn:
            response = await submit(request)
            self.assertEqual((await response.json())["talkgroup"], 268)
            fn.assert_awaited_once_with(268)
        ws = await self.ws("control")
        await ws.receive_json()
        with patch("transport.command_ok", return_value=True), patch("android.shell", return_value="Physical size: 800x600"):
            await ws.send_json({"type": "pointer", "action": "down", "u": 0, "v": 0})
            await ws.receive_json()
            self.assertEqual((await submit(request)).status, 409)
            await ws.close()
            await self.wait("closed")

    async def test_commissioning(self):
        import check_station
        from test_radio import DIRECTORY
        worker = await self.attach_worker()
        base = str(self.client.make_url("/"))
        self.enterContext(patch("service.Path.is_socket", return_value=True))
        self.enterContext(patch("android.verify_focus"))
        self.enterContext(patch("android.form_xml", return_value=DIRECTORY))
        info = await check_station.check(base, TOKEN, "health", "png")
        self.assertTrue(info["bridge_online"])
        self.assertFalse(self.started.is_set())

        async def send_media():
            key = (await worker.receive_json(timeout=3))["start"]
            await worker.send_json({"session": key, "video": True})
            await worker.send_json({"session": key, "ready": True})
            async with asyncio.timeout(5):
                while not self.worker.current.client:
                    await asyncio.sleep(.01)
            for _ in range(10):
                await worker.send_bytes(key.encode() + b"\x7f" * 320)
                await asyncio.sleep(.025)
            pull = await worker.receive_json(timeout=2)
            await worker.send_bytes(bytes.fromhex(pull["pull"]) + b"\xff\xd8\xffimage\xff\xd9")

        result, _ = await asyncio.gather(check_station.check(base, TOKEN, "full", "balanced"),
                                         send_media())
        self.assertEqual(result["audio_packets"], 10)
        self.assertTrue(result["nonzero_samples"])
        self.assertEqual(result["frame"], "jpeg")
        self.assertEqual(result["screen"], "dmr_directory")
        self.assertTrue(result["lease_released"])

    async def test_probe_invalid_frame_releases_station(self):
        import check_station
        self.enterContext(patch("service.Path.is_socket", return_value=True))
        self.enterContext(patch("android.verify_focus"))
        self.enterContext(patch("android.form_xml", return_value="<hierarchy/>"))
        self.enterContext(patch("android.screen_png", return_value=b"not an image"))
        with self.assertRaises(ExceptionGroup) as error:
            await check_station.check(str(self.client.make_url("/")), TOKEN, "display", "png")
        self.assertEqual(check_station.error_text(error.exception), "Invalid display frame")
        await asyncio.wait_for(self.closed.wait(), 1)

    async def test_permission_dialog_is_reported_without_window_title(self):
        await self.create()
        await self.wait()
        focus = "mCurrentFocus=Window{u0 com.android.permissioncontroller/private}"
        with patch("android.shell", return_value=focus):
            response = await self.client.get(self.path + "/state", headers=AUTH)
            self.assertEqual(response.status, 503)
            self.assertEqual(await response.json(), {"error": "permission_prompt"})

    async def test_permission_diagnosis_is_read_only(self):
        await self.create()
        await self.wait()
        focus = "mCurrentFocus=Window{u0 com.android.permissioncontroller/private}"
        xml = ('<hierarchy><node package="com.android.permissioncontroller" '
               'resource-id="com.android.permissioncontroller:id/permission_message" '
               'text="Allow QSO One to send you notifications?"/></hierarchy>')
        with patch("android.shell", return_value=focus) as shell, patch("android.form_xml", return_value=xml):
            response = await self.client.get(self.path + "/state?diagnose=1", headers=AUTH)
            self.assertEqual(response.status, 503)
            self.assertEqual(await response.json(), {"error": "permission_prompt",
                                                     "permission": "notifications"})
            self.assertEqual([call.args[0] for call in shell.await_args_list],
                             ["dumpsys window | grep mCurrentFocus"] * 2)


class StandbyTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = StationTest.asyncSetUp
    create = StationTest.create
    wait = StationTest.wait
    choices = dict(licensed=True, private=True)
    options = dict(choices, defer_login=True, display="off")

    async def enable(self):
        self.enterContext(patch("android.shell"))
        self.enterContext(patch("android.verify_focus"))
        self.verify = self.enterContext(patch("android.verify_licence_prompt"))
        self.advance = self.enterContext(patch("android.advance_setup"))
        self.grant = self.enterContext(patch("android.grant_microphone"))
        self.form = self.enterContext(patch("android.login_screen", return_value=[{}, {}, {}]))
        self.sign = self.enterContext(patch("android.sign_in"))
        response = await self.client.put("/v1/standby", headers=AUTH, json={})
        self.assertEqual(response.status, 202)

    async def status_until(self, state):
        async with asyncio.timeout(2):
            while True:
                data = await (await self.client.get("/v1/station", headers=AUTH)).json()
                if data["standby"]["state"] == state:
                    return data
                await asyncio.sleep(.01)

    async def test_station_owns_prewarm_before_client_request(self):
        self.enterContext(patch("service.Path.is_socket", return_value=True))
        self.enterContext(patch("android.shell"))
        self.enterContext(patch("android.verify_licence_prompt"))
        self.enterContext(patch("android.verify_focus"))
        async with TestClient(TestServer(service.build(TOKEN, "/mock/manager", prewarm=True))) as client:
            await asyncio.wait_for(self.started.wait(), 1)
            async with asyncio.timeout(2):
                while True:
                    data = await (await client.get("/v1/station", headers=AUTH)).json()
                    if data["standby"]["state"] == "ready":
                        break
                    await asyncio.sleep(.01)
            self.assertFalse(data["busy"])
            self.prepare.assert_awaited_once()

    async def test_streamed_standby(self):
        await self.enable()
        self.assertTrue((await self.status_until("ready"))["streamed_standby"])
        self.enterContext(patch.object(self.worker, "online", return_value=True))
        async def hold(voice):
            self.assertEqual(voice.display, "balanced")
            await asyncio.Event().wait()
        self.enterContext(patch("bridge.Voice.run", hold))
        opts = dict(self.choices, audio="relay", display="balanced", require_standby=True)
        for key in ("private", "licensed", "require_standby", "audio"):
            invalid = opts.copy()
            del invalid[key]
            self.assertEqual((await self.client.post("/v1/sessions", headers=AUTH, json=invalid)).status, 409)
        session = await self.create(**opts)
        self.assertTrue(session["prewarmed"])
        self.assertEqual(session["display"], "balanced")
        await self.wait()
        self.sign.assert_not_awaited()
        self.assertEqual(self.prepare.await_count, 1)
        async with self.client.ws_connect(self.path + "/control", headers=AUTH) as ws:
            self.assertTrue((await ws.receive_json(timeout=1))["pointer"])

    async def test_initial_prompt_recovers_without_reboot(self):
        self.boot.clear()
        await self.enable()
        self.verify.side_effect = [service.android.StandbyPending("missing_tree"), None]
        self.boot.set()
        status = await self.status_until("ready")
        self.assertEqual(self.prepare.await_count, 1)
        self.assertEqual(status["standby"]["timings"]["licence_rechecks"], 1)
        self.advance.assert_not_awaited()
        self.sign.assert_not_awaited()

    async def test_unexpected_focus_stops_standby(self):
        self.boot.clear()
        await self.enable()
        self.verify.side_effect = service.android.FocusLost("permission_prompt")
        self.boot.set()
        status = await self.status_until("retrying")
        self.assertEqual(status["standby"]["last_failure"]["reason"], "permission_prompt")
        self.verify.assert_awaited_once()
        self.advance.assert_not_awaited()
        self.sign.assert_not_awaited()

    async def test_replenish_and_claim_twice(self):
        await self.enable()
        first = await self.status_until("ready")
        self.assertFalse(first["busy"])
        self.assertFalse(first["login_ready"])
        self.assertNotIn("id", first["standby"])
        self.assertTrue(self.prepare.await_args.kwargs["standby"])
        self.assertNotIn("licensed", self.prepare.await_args.kwargs)
        self.assertNotIn("private", self.prepare.await_args.kwargs)
        self.advance.assert_not_awaited()
        self.form.assert_not_awaited()
        self.grant.assert_not_awaited()
        await asyncio.sleep(1.05)  # idle guest outlives the one-second test TTL
        ids = set()
        for i in range(2):
            await self.status_until("ready")
            self.assertEqual(self.prepare.await_count, i+1)
            session = await self.create(**dict(self.options, private=bool(i)))
            self.assertTrue(session["prewarmed"])
            self.assertNotIn(session["id"], ids)
            ids.add(session["id"])
            self.assertEqual((await self.client.post("/v1/sessions", headers=AUTH,
                                                    json=self.options)).status, 409)
            async with asyncio.timeout(1):
                while not (await (await self.client.get(self.path, headers=AUTH)).json())["login_ready"]:
                    await asyncio.sleep(.01)
            self.assertEqual(self.prepare.await_count, i+1)
            if i:
                self.assertEqual((await self.client.delete("/v1/standby", headers=AUTH)).status, 204)
                response = await self.client.post(self.path+"/login", headers=AUTH,
                                                  json={"login":["user","pass"]})
                self.assertEqual(response.status, 202)
                await self.wait()
            self.assertEqual((await self.client.delete(self.path, headers=AUTH)).status, 204)
        self.sign.assert_awaited_once()
        self.assertEqual(self.form.await_count, 2)
        self.assertEqual(self.grant.await_count, 2)
        self.assertEqual([c.kwargs["private"] for c in self.advance.await_args_list], [False, True])
        await self.status_until("disabled")

    async def test_choices_and_early_claim(self):
        for bad in (self.choices, dict(licensed=1, private=True), dict(self.choices, login=["x","y"])):
            self.assertEqual((await self.client.put("/v1/standby", headers=AUTH, json=bad)).status, 400)
        self.boot.clear()
        await self.enable()
        self.assertEqual((await self.client.post("/v1/sessions", headers=AUTH, json=self.options)).status, 409)
        self.boot.set()
        await self.status_until("ready")
        for bad in ({}, dict(self.options, defer_login=False)):
            self.assertEqual((await self.client.post("/v1/sessions", headers=AUTH, json=bad)).status, 409)
        self.assertEqual((await self.client.delete("/v1/standby", headers=AUTH)).status, 204)
        await asyncio.wait_for(self.closed.wait(), 1)
        self.sign.assert_not_awaited()

    async def test_stale_prompt_fails_closed(self):
        await self.enable()
        await self.status_until("ready")
        self.verify.side_effect = service.android.Problem("unexpected screen")
        await self.create(**self.options)
        await self.wait("failed")
        status = await self.status_until("retrying")
        self.assertEqual(status["standby"]["last_failure"]["stage"], "Rechecking licence prompt")
        self.assertFalse(status["login_ready"])
        self.sign.assert_not_awaited()


class LifecycleReaderTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = StationTest.asyncSetUp
    create = StationTest.create
    wait = StationTest.wait
    ws = StationTest.ws
    attach_worker = StationTest.attach_worker

    async def test_one_pipe_across_http_audio_setup_and_ptt(self):
        import android
        import test_radio
        from unittest.mock import MagicMock, call
        from pathlib import Path
        self.enterContext(patch.dict("os.environ", HEADLESS_FAST_READER="1",
                                     HEADLESS_PTT="1", HEADLESS_MICROPHONE="1"))
        self.enterContext(patch.object(Path, "read_bytes", return_value=b"dex\nmock"))
        self.enterContext(patch("android.verify_focus"))
        shell = self.enterContext(patch("android.shell"))
        pipe, writer = asyncio.StreamReader(), MagicMock()
        writer.drain = AsyncMock()
        pipe.feed_data(b"QSO1")
        def frame(xml):
            data = xml.encode()
            pipe.feed_data(len(data).to_bytes(4, "big") + data)
        directory = test_radio.DIRECTORY.replace("268", "268401")
        panel = test_radio.ptt_panel()
        tip = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
          content-desc="Hardware PTT button users"><node package="com.qsoone.qso_one"
          class="android.widget.Button" enabled="true" clickable="true" content-desc="Continue"
          bounds="[56,1103][664,1194]"/></node></hierarchy>"""
        picker = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
                  content-desc="Which network would you like to start with?"/></hierarchy>"""
        for tree in [directory, picker, directory, tip, directory, directory, directory,
                     panel, panel, panel, panel, panel, test_radio.MyTalkgroups().xml(),
                     test_radio.MyTalkgroups().xml()]:
            frame(tree)
        pipe.feed_eof()
        connect = self.enterContext(patch("android.adb_stream", return_value=(pipe, writer)))
        async def prepare(*args, **kwargs):
            self.assertEqual(await android.form_xml(), directory)
            return "disabled"
        self.prepare.side_effect = prepare
        worker = await self.attach_worker()
        await self.create(display="off", audio="relay", ptt=True)
        start = await worker.receive_json(timeout=1)
        await worker.send_json({"session": start["start"], "ready": True})
        await self.wait()
        async def api(method, name, **kwargs):
            res = await self.client.request(method, self.path+name, headers=AUTH, **kwargs)
            self.assertIn(res.status, (200, 202), await res.text())
            return await res.json()
        self.assertEqual((await api("POST", "/mic-test", data=bytes([40])*320000))["result"], "advanced")
        self.assertEqual((await api("GET", "/state"))["talkgroup"], None)
        self.assertEqual((await api("POST", "/onboarding", json={"next":"dmr"}))["attempted"], "continue_ptt_tip")
        await api("GET", "/screen")
        request = dict(network="dmr", server="brandmeister", talkgroup=268401)
        real_sleep = asyncio.sleep
        async def short_sleep(seconds):
            await real_sleep(0)
        with patch("radio.asyncio.sleep", short_sleep):
            result = await api("POST", "/connect", json=request)
            self.assertEqual(result["talkgroup"], 268401)
            sock = await self.ws("ptt?talkgroup=268401")
            self.assertIn("ready", await sock.receive_json(timeout=1))
            await sock.send_json({"cancel": True})
            self.assertEqual((await sock.receive_json(timeout=1))["result"], "cancelled")
            await sock.close()
            result = await api("POST", "/hangup", json={"talkgroup":268401})
            self.assertEqual(result["connection"], "disconnected")
        timings = (await api("GET", ""))["timings"]
        for key, n in dict(setup=1, calibration=1, state=1, onboarding=1, screen=1, connect=4, ptt=1, hangup=4).items():
            self.assertEqual(timings[key+"_fast_reads"], n)
        self.assertEqual(timings["legacy_reads"], 0)
        self.assertEqual(timings["fast_reads"], 14)
        connect.assert_awaited_once()
        self.assertEqual(shell.await_args_list, [call("input tap 360 1148", 3),
                         call("input tap 20 40", 3), call("input tap 632 267", 3)])
        writer.close.assert_not_called()
        await self.client.delete(self.path, headers=AUTH)
        writer.close.assert_called_once()
        self.assertEqual(writer.write.call_args_list[-1], call(b"Q"))
