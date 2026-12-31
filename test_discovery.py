import unittest
from unittest.mock import patch, AsyncMock

import android
import console
import discovery

APP = '<hierarchy><node package="com.qsoone.qso_one" text="Redes">{}</node></hierarchy>'
NODE = '<node package="com.qsoone.qso_one" {} />'


class Inspection(unittest.IsolatedAsyncioTestCase):
    def test_mask(self):
        raw = APP.format(NODE.format('class="android.widget.EditText" text="dmr" hint="secret"')
                         + NODE.format('password="true" content-desc="echo"')
                         + NODE.format('text="private" resource-id="secret" bounds="[1,2][3,4]"')
                         + '<node package="other" text="m17"/>')
        data = discovery.snapshot(raw)
        self.assertEqual(len(data["controls"]), 4)
        self.assertEqual(data["controls"][1]["parent"], "0")
        for value in ("dmr", "secret", "private", "echo", "m17"):
            self.assertNotIn(value, str(data))

    def test_picker(self):
        raw = APP.format(''.join(NODE.format('text="' + name + '" selected="' + flag + '"')
                                 for name, flag in (("EchoLink", "false"), ("DMR", "false"),
                                                    ("AllStarLink", "true"))))
        result = discovery.snapshot(raw)
        self.assertEqual(result["network"], "allstarlink")
        self.assertEqual(result["screen"], "network_picker")
        self.assertIsNone(discovery.snapshot(raw.replace("false", "true"))["network"])

    def test_permission(self):
        result = discovery.snapshot('<hierarchy><node package="com.android.permissioncontroller" '
                                    'resource-id="com.android.permissioncontroller:id/permission_message" '
                                    'text="Permitir que QSO One envie notificações?"/></hierarchy>', True)
        self.assertEqual(result["permission"], "notifications")
        self.assertNotIn("envie", result["xml"])

    async def test_changed(self):
        with patch("android.verify_focus", side_effect=[None, android.FocusLost("permission_prompt")]), \
                patch("android.form_xml", AsyncMock(return_value=APP.format(""))):
            with self.assertRaises(android.FocusLost):
                await discovery.inspect_screen()

    def test_inputs(self):
        for action in ("down", "hold", "up", "cancel"):
            self.assertFalse(console.valid(dict(type="pointer", action=action, u=1, v=2)))
        self.assertTrue(console.valid(dict(type="pointer", action="swipe", u=1, v=2, endU=3, endV=4)))
        self.assertFalse(console.valid(dict(type="keyboard", text="a\nb")))

    async def test_console_access_and_stale_input(self):
        from aiohttp.test_utils import TestClient, TestServer
        viewer = console.Console(None, AsyncMock())
        viewer.image = b"private"
        viewer.serial = 2
        async with TestClient(TestServer(viewer.application())) as client:
            headers = {"Host": console.HOST}
            self.assertEqual((await client.get("/frame", headers=headers)).status, 401)
            headers["X-Discovery"] = viewer.key
            r = await client.get("/frame", headers={**headers, "Origin": "https://example.com"})
            self.assertEqual(r.status, 403)
            r = await client.get("/frame", headers=headers)
            self.assertEqual(await r.read(), b"private")
            self.assertEqual(r.headers["Cache-Control"], "no-store")
            r = await client.post("/input", json={"type": "dpad", "key": "BACK"},
                                  headers={**headers, "X-Frame": "1"})
            self.assertEqual(r.status, 409)
            viewer.ws.send_json.assert_not_called()
            await client.post("/end", headers=headers)
            self.assertTrue(viewer.end.is_set())

    def page(self, title, *buttons):
        return APP.format(NODE.format(f'class="android.view.View" content-desc="{title}"') +
                          ''.join(NODE.format(f'class="android.widget.Button" enabled="true" '
                                              f'clickable="true" bounds="[10,20][30,40]" '
                                              f'content-desc="{name}"') for name in buttons))

    def test_onboarding(self):
        for title, buttons, step in [
                ("Update available", ["Later", "Open download page"], "defer_update"),
                ("QSO One", ["Get Started"], "get_started"),
                ("Let’s set up your microphone", ["Try again", "Continue without a microphone"],
                 "skip_mic_test"),
                ("EchoLink", ["I'll register later", "Choose a different network"], "defer_registration"),
                ("Let’s set up your microphone", ["Finish"], "finish_mic_test"),
                ("Hardware PTT button users", ["Continue"], "continue_ptt_tip"),
                ("Keep screen on", ["Connect", "Next", "Skip"], "skip_tour")]:
            self.assertEqual(discovery.snapshot(self.page(title, *buttons))["actions"], [step])
            self.assertFalse(discovery.snapshot(self.page("Other", *buttons))["actions"])

    async def test_explicit_mic_skip_with_companion(self):
        import fast_reader
        title = "Let's set up your microphone"
        skip = "Continue without a microphone"
        for other in ("Start test", "Test microphone", "Start microphone test", "Continue"):
            reader = fast_reader.Reader({})
            xml = self.page(title, other, skip).replace("[10,20][30,40]", "[30,30][50,50]", 1)
            frame = discovery.snapshot(xml)
            attempted = set()
            with patch("android.verify_focus"), patch("android.shell") as shell, patch(
                    "discovery.inspect_screen", return_value=frame):
                async with fast_reader.bind(reader, "onboarding"):
                    self.assertNotIn("attempted", await discovery.next_setup("dmr", attempted))
                    result = await discovery.next_setup("dmr", attempted, skip_mic=True)
                    self.assertEqual(result["attempted"], "skip_mic_test")
                    await discovery.next_setup("dmr", attempted, skip_mic=True)
                shell.assert_awaited_once_with("input tap 20 30", 3)
                self.assertEqual(reader.timings["mic_skip_observations"], {"skip_available": 1})
        for buttons in ((skip, skip), ("Continue",), (skip, "Unknown"), (skip, "Start test", "Continue")):
            self.assertFalse(discovery.snapshot(self.page(title, *buttons))["actions"])
        disabled = self.page(title, skip).replace('enabled="true"', 'enabled="false"')
        self.assertFalse(discovery.snapshot(disabled)["actions"])

    def test_skip_variants_require_unique_mic_action(self):
        from test_mic_test import page
        for label in ("Skip", "Skip for now", "Skip calibration", "Skip microphone test"):
            self.assertEqual(page(label)["actions"], ["skip_mic_test"])
            self.assertFalse(page(label, "Continue without a microphone")["actions"])
            self.assertFalse(discovery.snapshot(self.page("Other", label))["actions"])
        for label in ("Cancel", "Back", "Close", "Continue"):
            self.assertFalse(page(label)["actions"])

    async def test_skip_missing_ack_read_only_confirmation(self):
        import fast_reader
        from test_mic_test import page
        mic = page("Continue without a microphone")
        picker = discovery.snapshot(self.page(discovery.PICKER, "DMR"))
        reader = fast_reader.Reader({})
        attempted = set()
        with patch("android.verify_focus"), patch("android.shell", side_effect=TimeoutError) as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", side_effect=[mic, mic, picker, mic]):
            async with fast_reader.bind(reader, "onboarding"):
                result = await discovery.next_setup("dmr", attempted, skip_mic=True)
                self.assertEqual(result["attempted"], "skip_mic_test")
                self.assertEqual(reader.timings["mic_skip_phase"], "picker_verified")
                self.assertTrue((await discovery.next_setup("dmr", attempted, skip_mic=True))["already_attempted"])
            shell.assert_awaited_once()

    async def test_skip_stalled_no_second_tap(self):
        from test_mic_test import page
        mic = page("Continue without a microphone")
        attempted = set()
        with patch("android.verify_focus"), patch("android.shell", side_effect=TimeoutError) as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", return_value=mic):
            with self.assertRaises(TimeoutError):
                await discovery.next_setup("dmr", attempted, skip_mic=True)
            await discovery.next_setup("dmr", attempted, skip_mic=True)
            shell.assert_awaited_once()

    async def test_skip_preinput_timeout_requires_same_target(self):
        from test_mic_test import page
        mic = page("Skip microphone test")
        for changed in (True, False):
            with patch("android.verify_focus", side_effect=[TimeoutError, None]), patch(
                    "android.shell") as shell, patch("discovery.inspect_screen",
                    return_value=page("Cancel") if changed else mic):
                if changed:
                    with self.assertRaises(android.Problem):
                        await discovery.apply_step(mic, "skip_mic_test", set())
                    shell.assert_not_awaited()
                else:
                    await discovery.apply_step(mic, "skip_mic_test", set())
                    shell.assert_awaited_once()

    def test_combined_labels(self):
        xml = self.page(discovery.PICKER, "DMR&#10;Digital voice talkgroups", "EchoLink, private",
                        "AllStarLink Repeaters and nodes", "IAX Direct&#10;private", "M17")
        data = discovery.snapshot(xml)
        self.assertEqual(data["visible_networks"], ["allstarlink", "dmr", "echolink", "iax direct", "m17"])
        self.assertNotIn("private", str(data))
        self.assertIn("select:dmr", data["actions"])
        self.assertFalse(discovery.snapshot(self.page(discovery.PICKER, "DMR", "DMR"))["actions"])
        self.assertFalse(discovery.snapshot(self.page("Other", "DMR private"))["visible_networks"])

    async def test_picker_late_card_one_tap(self):
        import fast_reader
        reader = fast_reader.Reader({})
        page = self.page(discovery.PICKER, "DMR")
        frames = [discovery.snapshot(xml) for xml in (
            self.page(discovery.PICKER, "EchoLink"),
            page.replace('enabled="true"', 'enabled="false"'),
            page.replace("[30,40]", "[10,20]"), page, page)]
        attempted = {"microphone_setup"}
        with patch("android.verify_focus"), patch("android.shell") as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", side_effect=frames):
            async with fast_reader.bind(reader, "onboarding"):
                result = await discovery.next_setup("dmr", attempted)
                self.assertEqual(result["attempted"], "select:dmr")
                self.assertTrue((await discovery.next_setup("dmr", attempted))["already_attempted"])
            shell.assert_awaited_once_with("input tap 20 30", 3)
            self.assertEqual(reader.timings["picker_rechecks"], 3)

    async def test_picker_duplicate_stops(self):
        import fast_reader
        frame = discovery.snapshot(self.page(discovery.PICKER, "DMR", "DMR"))
        with patch("android.shell") as shell, patch("discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", return_value=frame) as inspect:
            async with fast_reader.bind(fast_reader.Reader({}), "onboarding"):
                result = await discovery.next_setup("dmr", set())
            self.assertEqual(result["picker_status"], "ambiguous")
            self.assertEqual(inspect.await_count, 9)
            shell.assert_not_awaited()

    async def test_picker_changed_screen_stops(self):
        import fast_reader
        frames = [discovery.snapshot(self.page(discovery.PICKER)),
                  discovery.snapshot(self.page("Hardware PTT button users", "Continue"))]
        with patch("android.shell") as shell, patch("discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", side_effect=frames):
            async with fast_reader.bind(fast_reader.Reader({}), "onboarding"):
                result = await discovery.next_setup("dmr", set())
            self.assertEqual(result["screen"], "hardware_ptt_tip")
            shell.assert_not_awaited()

    def test_picker_text_labels(self):
        xml = self.page(discovery.PICKER, "DMR&#10;Digital voice talkgroups").replace("content-desc=", "text=")
        self.assertEqual(discovery.snapshot(xml)["actions"], ["select:dmr"])

    async def test_delayed_tour_after_directory(self):
        import fast_reader
        reader = fast_reader.Reader({})
        directory = dict(screen="dmr_directory", application="qso_one", actions=[])
        tour = discovery.snapshot(self.page("Keep screen on", "Skip", "Next", "Connect"))
        attempted = {"hardware_ptt_tip"}
        with patch("android.verify_focus"), patch("android.shell") as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", side_effect=[directory, directory, tour, tour]):
            async with fast_reader.bind(reader, "onboarding"):
                result = await discovery.next_setup("dmr", attempted)
                self.assertEqual(result["attempted"], "skip_tour")
                self.assertTrue((await discovery.next_setup("dmr", attempted))["already_attempted"])
            shell.assert_awaited_once_with("input tap 20 30", 3)
            self.assertEqual(reader.timings["tour_checks"], 2)

    async def test_tour_transient_failures_refresh_before_input(self):
        import fast_reader
        reader = fast_reader.Reader({})
        directory = dict(screen="dmr_directory", application="qso_one", actions=[])
        tour = discovery.snapshot(self.page("Keep screen on", "Skip", "Next"))
        attempted = {"hardware_ptt_tip"}
        with patch("discovery.inspect_screen", side_effect=[
                directory, directory, TimeoutError, tour, tour]), patch(
                "android.verify_focus", side_effect=[TimeoutError, None]), patch(
                "android.shell") as shell, patch("discovery.asyncio.sleep", new_callable=AsyncMock):
            async with fast_reader.bind(reader, "onboarding"):
                result = await discovery.next_setup("dmr", attempted)
        self.assertEqual(result["attempted"], "skip_tour")
        self.assertEqual(reader.timings["setup_rechecks"], 2)
        shell.assert_awaited_once()

    async def test_tour_tap_timeout_only_reconciles_with_fresh_reads(self):
        tour = discovery.snapshot(self.page("Keep screen on", "Skip", "Next"))
        directory = dict(screen="dmr_directory", application="qso_one", actions=[])
        attempted = {"hardware_ptt_tip"}
        with patch("discovery.inspect_screen", side_effect=[
                tour, TimeoutError, directory, directory]), patch("android.verify_focus"), patch(
                "android.shell", side_effect=TimeoutError) as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock):
            result = await discovery.next_setup("dmr", attempted)
        self.assertEqual(result["attempted"], "skip_tour")
        shell.assert_awaited_once()

    async def test_sticky_tour_recovery(self):
        xml = self.page("Keep screen on", "Skip", "Next").replace(
            '[10,20][30,40]" content-desc="Next"', '[50,20][70,40]" content-desc="Next"')
        tour = discovery.snapshot(xml)
        moved = discovery.snapshot(xml.replace("[10,20][30,40]", "[11,20][31,40]"))
        directory = dict(screen="dmr_directory", application="qso_one", actions=[])
        unknown = dict(screen="unknown", application="qso_one", actions=[])
        for pages, count in (([tour, tour, tour, tour], 2), ([tour, tour, moved, directory], 1),
                             ([tour, tour, directory, tour], 1), ([tour, unknown, moved, moved], 2),
                             ([tour, tour, moved, moved, moved], 2)):
            attempted, guard = set(), {}
            with patch("discovery.inspect_screen", side_effect=pages), patch(
                    "android.verify_focus"), patch("android.shell", return_value="warning\nQSO_SKIP_OK") as shell, patch(
                    "discovery.asyncio.sleep", new_callable=AsyncMock):
                for _ in range(3):
                    await discovery.next_setup("dmr", attempted, tour=guard)
                self.assertEqual(shell.await_count, count)

    def test_tour_avoids_overlapping_controls(self):
        xml = self.page("Keep screen on", "Skip", "Next")
        self.assertIsNone(discovery.tour_target(discovery.snapshot(xml)))
        partial = xml.replace('[10,20][30,40]" content-desc="Next"',
                              '[18,20][30,40]" content-desc="Next"')
        self.assertEqual(discovery.tour_target(discovery.snapshot(partial)),
                         ("[10,20][30,40]", 15, 30))

    async def test_tour_unconfirmed_input_disarms_retry(self):
        tour = discovery.snapshot(self.page("Keep screen on", "Skip", "Next"))
        attempted, guard = set(), {}
        with patch("discovery.inspect_screen", return_value=tour), patch(
                "android.verify_focus"), patch("android.shell", return_value="error") as shell:
            for _ in range(3):
                await discovery.next_setup("dmr", attempted, tour=guard)
            shell.assert_awaited_once()
            self.assertFalse(guard)

    async def test_unconfirmed_tour_never_replays(self):
        tour = discovery.snapshot(self.page("Keep screen on", "Skip", "Next"))
        attempted = {"hardware_ptt_tip"}
        with patch("discovery.inspect_screen", return_value=tour), patch(
                "android.verify_focus"), patch("android.shell", side_effect=TimeoutError) as shell, patch(
                "discovery.asyncio.sleep", new_callable=AsyncMock):
            with self.assertRaises(TimeoutError):
                await discovery.next_setup("dmr", attempted)
            self.assertTrue((await discovery.next_setup("dmr", attempted))["already_attempted"])
        shell.assert_awaited_once()

    async def test_setup_retry_limits_and_focus_loss(self):
        for error, count in [(TimeoutError, 3), (android.FocusLost, 1)]:
            with patch("discovery.inspect_screen", side_effect=error) as inspect, patch(
                    "android.shell") as shell, patch("discovery.asyncio.sleep", new_callable=AsyncMock):
                with self.assertRaises(error):
                    await discovery.next_setup("dmr", set())
                self.assertEqual(inspect.await_count, count)
                shell.assert_not_awaited()

    async def test_no_tour_wait_once(self):
        import fast_reader
        reader = fast_reader.Reader({})
        directory = dict(screen="dmr_directory", application="qso_one", actions=[])
        attempted = {"hardware_ptt_tip"}
        with patch("android.shell") as shell, patch("discovery.asyncio.sleep", new_callable=AsyncMock), patch(
                "discovery.inspect_screen", return_value=directory) as inspect:
            async with fast_reader.bind(reader, "onboarding"):
                for _ in range(2):
                    self.assertEqual((await discovery.next_setup("dmr", attempted))["screen"], "dmr_directory")
            self.assertEqual(inspect.await_count, 8)
            shell.assert_not_awaited()

    async def test_no_replay(self):
        attempted = set()
        xml = self.page("Keep screen on", "Skip", "Next", "Connect")
        with patch("android.verify_focus"), patch("android.form_xml", return_value=xml), \
                patch("android.shell") as shell:
            self.assertIsNone(await discovery.advance("select:dmr", attempted))
            self.assertTrue(await discovery.advance("skip_tour", attempted))
            self.assertIsNone(await discovery.advance("skip_tour", attempted))
            shell.assert_awaited_once_with("input tap 20 30", 3)

    def test_login_tab_is_not_submit(self):
        xml = APP.format(''.join(NODE.format(f'class="android.widget.{kind}" {attrs}')
                         for kind, attrs in [
                             ("Button", 'content-desc="Sign In" selected="true"'),
                             ("Button", 'content-desc="Sign Up" selected="false"'),
                             ("View", 'content-desc="Email"'),
                             ("EditText", 'password="false"'),
                             ("View", 'content-desc="Password"'),
                             ("EditText", 'password="true"'),
                             ("Button", 'content-desc="Show password"'),
                             ("Button", 'content-desc="Forgot password?"'),
                             ("Button", 'content-desc="Sign In" bounds="[56,1115][664,1199]"')]))
        self.assertEqual(discovery.snapshot(xml)["screen"], "login")
        self.assertEqual(android.login_form(xml)[2].get("bounds"), "[56,1115][664,1199]")
        self.assertIsNone(android.login_form(xml.replace('selected="false"', 'selected="true"')))

    def menu(self, title, labels):
        rows = ''.join(NODE.format(f'class="android.widget.Button" enabled="true" '
                                   f'clickable="true" bounds="[0,274][720,372]" '
                                   f'selected="false" checked="false" content-desc="{name}"')
                       for name in labels)
        heading = NODE.format(f'class="android.view.View" content-desc="{title}"')
        if title == "Networks":
            rows = heading.replace('/>', '>' + rows + '</node>')
        else:
            rows = heading + rows
        return APP.format(NODE.format('class="android.widget.ScrollView"').replace('/>', '>' + rows + '</node>'))

    def test_provider_flags(self):
        xml = self.menu("Network", ["BrandMeister", "TGIF", "HamThings, Experimental",
                                    "System X&#10;Experimental", "private data"])
        data = discovery.snapshot(xml)
        self.assertEqual(data["screen"], "dmr_provider_picker")
        self.assertEqual(data["visible_providers"], ["brandmeister", "hamthings", "system x", "tgif"])
        self.assertIsNone(data["provider"])
        self.assertNotIn("private data", str(data))
        self.assertIn("provider:brandmeister", data["actions"])
        selected = discovery.snapshot(xml.replace('checked="false"', 'checked="true"', 1))
        self.assertEqual(selected["provider"], "brandmeister")
        self.assertNotIn("provider:brandmeister", selected["actions"])
        self.assertFalse(discovery.snapshot(xml.replace('Network"', 'Other"'))["actions"])

    def test_network_flags(self):
        xml = self.menu("Networks", ["DMR", "EchoLink", "P25 Experimental", "D-STAR (Experimental)"])
        result = discovery.snapshot(xml.replace('selected="false"', 'selected="true"', 1))
        self.assertEqual(result["network"], "dmr")
        self.assertEqual(result["actions"], ["network:d-star", "network:echolink", "network:p25"])

    def test_decorated_network_names(self):
        menu = self.menu("Networks", ["EchoLink, selected", "DMR • BrandMeister", "M17", "YSF"])
        report = discovery.snapshot(menu.replace('selected="false"', 'selected="true"', 1))
        self.assertEqual(report["network"], "echolink")
        self.assertIn("network:dmr", report["actions"])
        self.assertNotIn("network:echolink", report["actions"])
        self.assertNotIn("brandmeister", report["xml"].lower())
        for bad in ("DMRplus", "DMR / M17", "M17", "123", "Private", "Disconnect DMR"):
            report = discovery.snapshot(menu.replace("DMR • BrandMeister", bad))
            self.assertNotIn("network:dmr", report["actions"])
        self.assertNotIn("network:dmr", discovery.snapshot(menu.replace("Networks", "Network"))["actions"])

    async def test_provider_no_replay(self):
        xml = self.menu("Network", ["BrandMeister", "TGIF", "TGIF"])
        attempted = set()
        with patch("android.verify_focus"), patch("android.form_xml", return_value=xml), \
                patch("android.shell") as shell:
            self.assertIsNone(await discovery.advance("provider:tgif", attempted))
            self.assertTrue(await discovery.advance("provider:brandmeister", attempted))
            self.assertIsNone(await discovery.advance("provider:brandmeister", attempted))
            shell.assert_awaited_once_with("input tap 360 323", 3)

    def test_directory_and_entry(self):
        field = NODE.format('class="android.widget.EditText" text="123456"')
        xml = self.page("DMR", "Add talkgroup", "Group", "TG 268940", "654321")
        xml = xml.replace('content-desc="Group"', 'selected="true" content-desc="Group"')
        data = discovery.snapshot(xml.replace('</hierarchy>', field + '</hierarchy>'))
        self.assertEqual(data["screen"], "dmr_directory")
        self.assertEqual(data["visible_talkgroups"], [268940])
        self.assertEqual(data["call_type"], "group")
        for value in ("123456", "654321"):
            self.assertNotIn(value, str(data))
        xml = self.page("Add talkgroup", "Add", "Cancel")
        data = discovery.snapshot(xml.replace('</hierarchy>', field * 2 + '</hierarchy>'))
        self.assertEqual(data["screen"], "dmr_add_talkgroup")
        self.assertFalse(data["actions"])

    def test_scrolled_connection(self):
        xml = self.menu("Connection", ["Custom server Experimental", "FreeDMR", "Disconnect",
                                        "Connected as SECRET", "Master: United States (Chicago)",
                                        "Recently connected", "Edit DMR login"])
        result = discovery.snapshot(xml)
        self.assertEqual(result["screen"], "dmr_connection")
        self.assertEqual(result["actions"], ["open_master_picker"])
        self.assertIsNone(result["provider"])
        self.assertEqual(result["visible_providers"], ["custom server", "freedmr"])
        self.assertNotIn("secret", str(result).lower())
        self.assertNotIn("chicago", str(result).lower())
        self.assertFalse(discovery.snapshot(xml.replace("Edit DMR login", "Other"))["actions"])

    def test_master_list(self):
        xml = self.menu("BrandMeister master", ["Greece&#10;2022 · GR", "France (Roubaix), 2081 · FR",
                                               "France (Strasbourg) 2082 · FR", "Secret 4321", "123456"])
        result = discovery.snapshot(xml)
        self.assertEqual(result["screen"], "brandmeister_master_picker")
        self.assertEqual(result["provider"], "brandmeister")
        self.assertEqual(result["visible_masters"], [{"id": 2022, "country": "GR"},
                                                      {"id": 2081, "country": "FR"},
                                                      {"id": 2082, "country": "FR"}])
        self.assertFalse(result["actions"])
        self.assertNotIn("secret", str(result).lower())
        self.assertFalse(discovery.snapshot(xml.replace("BrandMeister master", "Other"))["visible_masters"])
