"""Simulated Android and socket tests. Run check_networks separately against the APK."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import check_networks
import network_radio as api
import ptt
import radio
from routes import Route, KINDS
import test_radio
import test_discovery


DEST = {"dmr": "268401", "echolink": "*TEST*", "allstarlink": "123",
        "ysf": "Room A", "d-star": "REF001 C", "m17": "M17-TEST A",
        "p25": "123", "nxdn": "321", "iax direct": "Home", "beacon": "Test",
        "irlp": "1234"}


def node(label, box=None):
    raw = test_radio.node(label, bool(box)).replace('text=', 'content-desc=')
    return raw.replace('[10,20][30,60]', box) if box else raw


def directory(n):
    return ('<hierarchy>' + node(f'{n}, switch network&#10;{n}', '[28,246][140,291]')
            + node('Connect to ' + DEST[n], '[21,579][699,736]') + '</hierarchy>')


def panel(n):
    return ('<hierarchy><node class="android.view.View" package="' + api.android.PKG + '">'
            + ''.join(node(v) for v in (n, DEST[n], 'Listening (no traffic yet)', 'TX', 'RX'))
            + node('Disconnect', '[587,222][678,313]')
            + node('PTT', '[42,367][172,445]').replace('content-desc=', 'selected="true" content-desc=')
            + '</node>' + node('Push to talk&#10;TX&#10;Push to talk', '[42,912][678,1037]')
            + '</hierarchy>')


class Networks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test_radio.ConnectRows.setUp(self)
        self.enterContext(patch('ptt.unavailable_reason', return_value=None))

    async def exercise(self, name):
        route = Route(name, DEST[name])
        idle, active = ((self.xml, test_radio.ptt_panel()) if name == 'dmr'
                        else (directory(name), panel(name)))
        menu = test_discovery.Inspection().menu("Networks", list(DEST))
        self.dump.side_effect = [menu, menu, idle, idle]
        self.assertEqual((await api.select(name))["network"], name)
        self.dump.side_effect = [idle, idle, active, active]
        self.assertEqual((await api.operate(route, "connect"))["connection"], "connected")
        self.dump.side_effect = [active, active]
        self.assertEqual((await api.operate(route, "state"))["destination"], route.destination)
        self.dump.side_effect = [active]
        self.assertEqual(await ptt.preflight(None, 268401 if name == 'dmr' else route), ((360, 974), None))
        self.dump.side_effect = [active, active, idle, idle]
        self.assertEqual((await api.operate(route, "hangup"))["connection"], "disconnected")
        self.assertEqual(self.shell.await_count, 3)

    async def test_login_diagnostics(self):
        import network_client as sdk
        caps = dict(network_api=True, radio_routes=[dict(network="dmr")],
                    busy=False, standby=dict(state="ready"), bridge_online=True)
        station = MagicMock()
        session = AsyncMock()
        station.return_value.__aenter__.return_value = session
        session.ready.side_effect = RuntimeError("sensitive")
        session.status.return_value = dict(id="sensitive", state="failed",
            failure=dict(stage="Signing in", error="Problem", reason="focus_not_confirmed"),
            timings=dict(form_s=3, other="sensitive"))
        result = {}
        with patch.object(sdk, "station", station), patch.object(sdk, "overview", return_value=caps):
            with self.assertRaises(RuntimeError):
                await sdk.serve_network("local", "token", network="dmr", destination=None,
                                        handler=None, credentials=AsyncMock(), licensed=True,
                                        private=True, diagnostics=result)
        self.assertEqual(result["login_phase"], "sign_in")
        self.assertEqual(result["station_reason"], "focus_not_confirmed")
        self.assertNotIn("sensitive", str(result))
        session.login.assert_awaited_once()

    async def test_form_transition_read_only(self):
        import service
        lease = MagicMock(prewarmed=True, timings={})
        with patch("android.login_screen", side_effect=[None, [{}, {}, {}]]), patch(
                "android.verify_focus"), patch("android.shell") as shell:
            await service.Lease.check_form(lease)
            self.assertEqual(lease.timings["form_rechecks"], 1)
            shell.assert_not_called()

    async def test_via_dmr_diagnostics(self):
        import network_client as sdk
        caps = dict(network_api=True, radio_routes=[dict(network="echolink")],
                    busy=False, standby=dict(state="ready"), bridge_online=True)
        station = MagicMock()
        session = AsyncMock()
        station.return_value.__aenter__.return_value = session
        session.ready.return_value = {"audio_ready": True}
        session.finish_setup.return_value = {"screen": "dmr_directory"}
        session.status.return_value = {"timings": {"network_trace": ["switch"], "other": "private"}}
        session.radio.side_effect = sdk.RadioFailure("NETWORK_NOT_VISIBLE", "select")
        report = {}
        with patch.object(sdk, "station", station), patch.object(sdk, "overview", return_value=caps):
            with self.assertRaises(sdk.RadioFailure):
                await sdk.serve_network("local", "token", network="echolink", destination=None,
                                        handler=None, credentials=AsyncMock(), licensed=True,
                                        private=True, via_dmr=True, diagnostics=report)
        self.assertEqual(session.finish_setup.await_args.args, ("dmr",))
        session.radio.assert_awaited_once_with("select", "echolink", None)
        self.assertEqual(report, {"setup_screen": "dmr_directory", "network_trace": ["switch"]})

    async def test_same_session(self):
        import network_client as sdk
        caps = dict(network_api=True, radio_routes=[dict(network=n, ptt=True) for n in DEST],
                    busy=False, standby=dict(state="ready"), bridge_online=True)
        station = MagicMock()
        session = AsyncMock(url="http://local/sessions/abc")
        station.return_value.__aenter__.return_value = session
        session.ready.return_value = {"audio_ready": True}
        session.finish_setup.return_value = {"screen": "dmr_directory"}
        session.status.return_value = {"id": "abc"}
        session.channel = MagicMock()
        audio = session.channel.return_value.__aenter__.return_value
        audio.receive_str = AsyncMock(return_value="ready")
        async def block(*args):
            await api.asyncio.Event().wait()
        async def radio(op, network, destination):
            result = dict(network=network, connection="connected" if op in ("connect","state") else "disconnected")
            if destination:
                result["destination"] = destination
            return result
        session.radio.side_effect = radio
        handler = AsyncMock()
        choose = AsyncMock(side_effect=[("echolink", "123"), ("dmr", "9"), None])
        with patch.object(sdk, "station", station), patch.object(sdk, "overview", return_value=caps), patch.object(sdk, "receive", block):
            await sdk.serve_network("local", "token", network="dmr", destination="9",
                                    handler=handler, credentials=AsyncMock(), licensed=True,
                                    private=True, next_route=choose)
        session.login.assert_awaited_once()
        session.channel.assert_called_once_with("audio")
        self.assertEqual([x.args[0] for x in session.radio.await_args_list],
                         ["select", "connect", "state", "hangup"]*3)
        self.assertEqual([x.args[0].group for x in handler.await_args_list], [9, "123", 9])

    async def test_return_to_decorated_dmr(self):
        menu = test_discovery.Inspection().menu("Networks", [
            "EchoLink, selected", "DMR&#10;BrandMeister, connected", "M17", "YSF"])
        self.dump.side_effect = [directory("echolink")]*2 + [menu]*2 + [self.xml]*2
        trace = []
        self.assertEqual((await api.select("dmr", trace))["network"], "dmr")
        self.assertEqual(self.shell.await_count, 2)
        self.assertNotIn("brandmeister", str(trace).lower())

    async def test_echo_return_accessibility(self):
        menu = test_discovery.Inspection().menu("Networks", ["DMR", "EchoLink"])
        echo = directory("echolink")
        self.shell.return_value = ""
        reader = MagicMock(disabled=False)
        reader.open_networks = AsyncMock(return_value="accepted")
        for success in (True, False):
            with self.subTest(success=success), patch("network_radio.fast_reader.current") as context:
                context.get.return_value = reader
                self.shell.reset_mock()
                reader.open_networks.reset_mock()
                self.dump.side_effect = [echo]*6 + ([menu]*2 + [self.xml]*2 if success else [echo]*12)
                trace = []
                if success:
                    await api.select("dmr", trace)
                else:
                    with self.assertRaisesRegex(radio.Rejected, "network_picker_not_observed"):
                        await api.select("dmr", trace)
                reader.open_networks.assert_awaited_once()
                self.assertIn("accessibility_accepted", [e.get("tap") for e in trace])
                self.assertEqual(self.shell.await_count, 2 if success else 1)

    async def test_echo_return_consumed_menu_tap(self):
        menu = test_discovery.Inspection().menu("Networks", ["DMR", "EchoLink"])
        echo = directory("echolink")
        self.shell.return_value = ""
        self.dump.side_effect = [echo]*6 + [menu]*2 + [self.xml]*2
        trace = []
        self.assertEqual((await api.select("dmr", trace))["network"], "dmr")
        self.assertEqual([e["state"] for e in trace if "tap" in e], ["switch", "switch", "picker"])
        self.assertEqual(self.shell.await_count, 3)

    async def test_allstarlink_reflow_before_ysf(self):
        def asl(y):
            return directory("allstarlink").replace(
                "[28,246][140,291]", f"[28,{y-22}][128,{y+23}]")
        menu = test_discovery.Inspection().menu("Networks", ["AllStarLink", "YSF"])
        self.shell.return_value = ""
        for fast in (True, False):
            with self.subTest(fast=fast), patch("network_radio.fast_reader.current") as context:
                reader = MagicMock(disabled=False)
                reader.open_networks = AsyncMock(return_value="accepted")
                context.get.return_value = reader if fast else None
                self.shell.reset_mock()
                self.dump.side_effect = ([asl(459)]*2 + [asl(310)]*4 + [menu]*2
                                         + [directory("ysf")]*2)
                trace = []
                result = await api.select("ysf", trace)
                self.assertEqual(result["network"], "ysf")
                points = [e["switch_point"] for e in trace if e["state"] == "switch" and "tap" in e]
                self.assertEqual(points, [(78, 459), (78, 310)])
                if fast:
                    reader.open_networks.assert_awaited_once()
                    self.assertEqual(self.shell.await_count, 2)
                else:
                    self.assertEqual(self.shell.await_args_list[1].args[0], "input tap 78 310")

    async def test_continuously_moving_selector_never_reopens(self):
        first = directory("allstarlink")
        shifted = first.replace("[28,246][140,291]", "[28,288][128,333]")
        self.shell.return_value = ""
        self.dump.side_effect = [first]*2 + [shifted, first]*8
        with self.assertRaisesRegex(radio.Rejected, "network_picker_not_observed"):
            await api.select("ysf")
        self.shell.assert_awaited_once()

    async def test_bounded_menu_recovery(self):
        echo = directory("echolink")
        menu = test_discovery.Inspection().menu("Networks", ["DMR", "EchoLink"])
        for dumps, failure, taps in (([echo]*18, None, 2), ([echo]*18, TimeoutError, 1),
                                     ([echo]*2 + [menu]*16, None, 2),
                                     ([echo]*2 + [directory("ysf")]*16, None, 1)):
            self.shell.reset_mock()
            self.shell.return_value = ""
            self.shell.side_effect = failure
            self.dump.side_effect = dumps
            with self.assertRaises(radio.Rejected):
                await api.select("dmr")
            self.assertEqual(self.shell.await_count, taps)

    async def test_split_selector_round_trip(self):
        menu = test_discovery.Inspection().menu("Networks", ["DMR", "EchoLink"])
        field = node("Search").replace("widget.View", "widget.EditText")
        switch = node("Switch network", "[28,246][140,291]").replace("widget.Button", "widget.View")
        echo = "<hierarchy>" + switch + node("EchoLink") + field + "</hierarchy>"
        loading = "<hierarchy>" + node("EchoLink") + "</hierarchy>"
        self.dump.side_effect = [self.xml]*2 + [menu]*2 + [loading] + [echo]*4 + [menu]*2 + [self.xml]*2
        trace = []
        self.assertEqual((await api.select("echolink", trace))["network"], "echolink")
        self.assertEqual(trace[-1]["selector"], "separate")
        self.assertEqual((await api.select("dmr", trace))["network"], "dmr")
        self.assertEqual(self.shell.await_count, 4)

    def test_selector_aliases_and_conflicts(self):
        field = node("EchoLink").replace("widget.View", "widget.EditText")
        for text, heading, expected in (
                ("EchoLink, switch network&#10;Echo", "EchoLink", "directory"),
                ("Switch network: EchoLink", "EchoLink", "directory"),
                ("DMR, switch network EchoLink", "EchoLink", "directory_unavailable"),
                ("DMR, switch network", "EchoLink", "directory_unavailable"),
                ("Switch network", "", "directory_unavailable"),
                ("Switch network", "YSF", "switch")):
            with self.subTest(text=text, heading=heading):
                xml = ("<hierarchy>" + node(text, "[28,246][140,291]") +
                       node(heading) + field + "</hierarchy>")
                self.assertEqual(api.inspect(radio.parse_dump(xml), "echolink").state, expected)

    async def test_switch_from_dmr(self):
        for name in DEST.keys() - {"dmr"}:
            with self.subTest(network=name):
                self.shell.reset_mock()
                menu = test_discovery.Inspection().menu("Networks", list(DEST))
                self.dump.side_effect = [self.xml]*2 + [menu]*2 + [directory(name)]*2
                trace = []
                result = await api.select(name, trace)
                self.assertEqual(result["network"], name)
                self.assertEqual(self.shell.await_count, 2)
                self.assertEqual([x["state"] for x in trace], ["switch", "picker", "directory"])
                self.assertNotIn("268401", str(trace))

    async def test_clipped_menu(self):
        menu = test_discovery.Inspection().menu("Networks", ["DMR", "NXDN", "M17"])
        menu = menu.replace('class="android.widget.ScrollView"',
                            'class="android.widget.ScrollView" scrollable="true" bounds="[0,202][720,1264]"')
        clipped = menu.replace("[0,274][720,372]", "[0,1244][720,1264]", 2)
        # One clipped row and two full-height rows.
        clipped = clipped.replace("[0,1244][720,1264]", "[0,274][720,372]", 1)
        self.dump.side_effect = [clipped]*2 + [menu]*2 + [directory("nxdn")]*2
        await api.select("nxdn")
        self.assertEqual(self.shell.await_count, 2)
        self.assertTrue(self.shell.await_args_list[0].args[0].startswith("input swipe "))

    async def test_optional_registration(self):
        prompt = ("<hierarchy>" + node("EchoLink")
                  + node("Choose a different network", "[30,500][690,600]")
                  + node("I'll register later", "[30,620][690,720]") + "</hierarchy>")
        self.dump.side_effect = [prompt]*2 + [directory("echolink")]*2
        self.assertEqual((await api.select("echolink"))["network"], "echolink")
        self.assertEqual(self.shell.await_count, 1)
        self.dump.side_effect = [prompt]*4
        with self.assertRaisesRegex(radio.Rejected, "network_setup_required"):
            await api.select("echolink")
        self.assertEqual(self.shell.await_count, 2)
        for blocked in (prompt.replace("EchoLink", "M17"),
                        prompt.replace('<node ', '<node password="true" ')):
            self.dump.side_effect = [blocked]*2
            with self.assertRaisesRegex(radio.Rejected, "network_setup_required"):
                await api.select("echolink")
        self.assertEqual(self.shell.await_count, 2)

    async def test_unconfigured(self):
        self.dump.side_effect = ["<hierarchy>"+node("Choose a different network")+"</hierarchy>"]*2
        with self.assertRaisesRegex(radio.Rejected, "network_setup_required"):
            await api.select("echolink")
        self.shell.assert_not_called()

    async def test_block_uncertain(self):
        route = Route("p25", "123")
        xml = directory("p25")
        for changed in (xml.replace("123", "1234"), xml.replace("579", "580"),
                        xml.replace("p25", "nxdn"), xml.replace('enabled="true"', 'enabled="false"')):
            self.dump.side_effect = [xml, changed]
            with self.assertRaises(radio.Rejected):
                await api.operate(route, "connect")
        self.dump.side_effect = [panel("nxdn")] * 2
        with self.assertRaises(radio.Rejected):
            await api.operate(route, "hangup")
        self.shell.assert_not_called()

    async def test_no_press(self):
        for name, dest in DEST.items():
            call = MagicMock(route=Route(name, dest))
            call.state = AsyncMock(return_value=dict(call.route.payload(), connection="connected"))
            call.receive = AsyncMock(return_value=bytes(320))
            ws = call.ptt.return_value.__aenter__.return_value
            ready = {"talkgroup": int(dest)} if name == "dmr" else call.route.payload()
            ws.receive_json = AsyncMock(side_effect=[dict(ready, ready="nonce"), {"result": "cancelled"}])
            ws.send_json = AsyncMock()
            await check_networks.verify(call, {}, lambda _: None)
            ws.send_json.assert_awaited_once_with({"cancel": True})
            ws.send_bytes.assert_not_called()
            self.assertEqual(call.receive.await_count, 50)

    def test_inventory(self):
        self.assertEqual(set(DEST), set(KINDS))
        self.assertEqual(set(check_networks.MAIN), set(DEST) - {"irlp"})


def case(name):
    async def test(self):
        await self.exercise(name)
    return test


for network in DEST:
    setattr(Networks, "test_" + network.replace(" ", "_").replace("-", "_"), case(network))
