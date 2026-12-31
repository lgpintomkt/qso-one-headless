import os
import unittest
from unittest.mock import AsyncMock, patch

import android


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def simulate(self, setting, grant_reply):
        commands = []

        async def shell(command, *args):
            commands.append(command)
            if command == "getprop sys.boot_completed":
                return "1"
            if command.startswith("pm grant"):
                if isinstance(grant_reply, Exception):
                    raise grant_reply
                return grant_reply
            return ""

        with (patch.dict(os.environ, {"HEADLESS_NOTIFICATIONS": setting, "HEADLESS_SETUP": "0",
                                     "RELAY_DIALOG_PROBE": "1"}),
              patch.object(android, "shell", shell)):
            result = await android.prepare(AsyncMock())
        self.assertTrue(commands[-1].startswith("am start"))
        self.assertFalse(any("input tap" in command for command in commands))
        return result, [c for c in commands if c.startswith("pm ")]

    async def test_default_does_not_change_permissions(self):
        for setting in ("", "0", "true"):
            self.assertEqual(await self.simulate(setting, ""), ("disabled", []))

    async def test_only_notification_permission_before_launch(self):
        result, changes = await self.simulate("1", "QSO_NOTIFICATION_OK")
        self.assertEqual(result, "command_ok")
        self.assertEqual(changes, ["pm grant com.qsoone.qso_one android.permission.POST_NOTIFICATIONS"
                                   " && echo QSO_NOTIFICATION_OK"])

    async def test_disposable_microphone_grant(self):
        with patch.dict(os.environ, HEADLESS_MICROPHONE="1"):
            result, changes = await self.simulate("0", "QSO_MIC_OK")
        self.assertEqual(changes, ["pm grant com.qsoone.qso_one android.permission.RECORD_AUDIO"
                                   " && echo QSO_MIC_OK"])
        self.assertEqual(result, "disabled")

    async def test_failed_grant_allows_inspection(self):
        for response in ("error", TimeoutError()):
            result, changes = await self.simulate("1", response)
            self.assertEqual(result, "unconfirmed")
            self.assertEqual(len(changes), 1)

class GuidedSetup(unittest.IsolatedAsyncioTestCase):
    async def test_guided_probe_advances_once(self):
        welcome = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
        content-desc="QSO One"/><node package="com.qsoone.qso_one" class="android.view.View"
        content-desc="Amateur radio, reimagined."/><node package="com.qsoone.qso_one"
        class="android.widget.Button" enabled="true" clickable="true"
        bounds="[0,0][40,40]" content-desc="Get Started"/></hierarchy>"""
        async def fake(command, *args):
            if command == "getprop sys.boot_completed":
                return "1"
            if "uiautomator" in command:
                return welcome
            if "mCurrentFocus" in command:
                return " " + android.PKG + "/.MainActivity"
            return ""
        seen = set()
        with (patch.dict(os.environ, RELAY_DIALOG_PROBE="1", HEADLESS_SETUP="1",
                         HEADLESS_NOTIFICATIONS="0"),
              patch("android.a.sleep", new_callable=AsyncMock),
              patch("android.shell", side_effect=fake) as shell):
            await android.prepare(AsyncMock(), attempted=seen)
        self.assertEqual(seen, {"welcome"})
        self.assertEqual([x.args[0] for x in shell.await_args_list if x.args[0].startswith("input tap")],
                         ["input tap 20 20"])

    async def test_setup_stops_at_decisions(self):
        from aiohttp import web, ClientSession
        from aiohttp.test_utils import TestServer
        from client import Session
        reports = [
            ("welcome", ["get_started"]), ("licence", []), ("diagnostics", []),
            ("login", []), ("permission_prompt", []),
            ("microphone_setup", ["skip_mic_test"]),
            ("initial_network_picker", ["select:dmr", "select:echolink"]),
            ("network_registration", ["defer_registration"]),
            ("hardware_ptt_tip", ["continue_ptt_tip"]),
            ("screen_tour", ["skip_tour"]), ("unknown", ["skip_tour"]),
        ]
        steps = []
        async def screen(request):
            name, actions = reports.pop(0)
            return web.json_response(dict(screen=name, actions=actions,
                                          application="permission_controller" if name == "permission_prompt"
                                          else "qso_one"))
        async def advance(request):
            steps.append((await request.json())["action"])
            return web.json_response({}, status=202)
        app = web.Application()
        app.router.add_get("/screen", screen)
        app.router.add_post("/onboarding", advance)
        async with TestServer(app) as server, ClientSession(raise_for_status=True) as http:
            session = Session(http, str(server.make_url("/")).rstrip("/"))
            for name in ("licence", "diagnostics", "login", "permission_prompt", "unknown"):
                self.assertEqual((await session.finish_setup(skip_mic=True))["screen"], name)
        self.assertEqual(steps, ["get_started", "skip_mic_test", "select:dmr",
                                 "defer_registration", "continue_ptt_tip", "skip_tour"])


class NeutralStandby(unittest.IsolatedAsyncioTestCase):
    async def test_no_operator_taps_before_claim(self):
        xml = """<hierarchy><node package="com.qsoone.qso_one" class="android.view.View"
        content-desc="Are you a licensed amateur radio operator?"/>
        <node package="com.qsoone.qso_one" class="android.widget.Button" enabled="true"
        clickable="true" bounds="[10,10][50,70]" content-desc="Yes, I'm licensed"/>
        <node package="com.qsoone.qso_one" class="android.widget.Button"
        content-desc="No, not yet"/></hierarchy>"""
        with (patch("android.form_xml", return_value=xml),
              patch("android.a.sleep", new_callable=AsyncMock),
              patch("android.shell", return_value=" "+android.PKG+"/.MainActivity") as shell):
            await android.advance_setup(AsyncMock(), standby=True, licensed=False, private=None, attempted=set())
            await android.verify_licence_prompt()
            self.assertFalse(any("input tap" in c.args[0] for c in shell.await_args_list))
            await android.advance_setup(AsyncMock(), licensed=True, private=True, attempted=set())
            self.assertEqual([c.args[0] for c in shell.await_args_list if "input tap" in c.args[0]],
                             ["input tap 30 40"])

    async def test_late_welcome_same_guest(self):
        from test_discovery import Inspection
        welcome = Inspection().page("QSO One", "Get Started").replace(
            "</hierarchy>", '<node package="com.qsoone.qso_one" class="android.view.View" '
            'content-desc="Amateur radio, reimagined."/></hierarchy>')
        licence = Inspection().page("Are you a licensed amateur radio operator?", "Yes, I'm licensed", "No, not yet")
        attempted = set()
        with (patch("android.form_xml", side_effect=[""]*24+[welcome, welcome, licence]),
              patch("android.a.sleep", new_callable=AsyncMock),
              patch("android.verify_focus"), patch("android.shell") as shell):
            await android.prepare_standby(AsyncMock(), attempted)
            self.assertEqual(attempted, {"welcome"})
            shell.assert_awaited_once_with("input tap 20 30", 3)

    async def test_unknown_form_stops_standby(self):
        with patch("android.form_xml", return_value='<hierarchy><node editable="true"/></hierarchy>'), patch(
                "android.a.sleep", new_callable=AsyncMock), patch("android.shell") as shell:
            with self.assertRaises(android.Problem):
                await android.prepare_standby(AsyncMock(), set())
            shell.assert_not_awaited()

    async def test_transition_uses_guarded_onboarding_only(self):
        from aiohttp import web, ClientSession
        from aiohttp.test_utils import TestServer
        from client import Session
        replies = [
            {"attempted": "skip_mic_test"},
            {"screen": "microphone_setup", "already_attempted": True},
            {"screen": "unknown"},
            {"attempted": "select:dmr"},
            {"screen": "dmr_directory", "actions": [], "application": "qso_one"},
        ]

        async def advance(request):
            self.assertEqual(await request.json(), {"next": "dmr", "skip_mic": True})
            return web.json_response(replies.pop(0))

        app = web.Application()
        app.router.add_post("/onboarding", advance)
        async with TestServer(app) as server, ClientSession(raise_for_status=True) as http:
            session = Session(http, str(server.make_url("/")).rstrip("/"))
            result = await session.finish_setup(skip_mic=True, fast=True)
        self.assertEqual(result["attempted"], ["skip_mic_test", "select:dmr"])
        self.assertEqual(result["screen"], "dmr_directory")
        self.assertFalse(replies)

    async def test_standby_update_interrupts_first_welcome_frame(self):
        from test_discovery import Inspection
        page = Inspection().page
        welcome = page("QSO One", "Get Started").replace(
            "</hierarchy>", '<node package="com.qsoone.qso_one" class="android.view.View" '
            'content-desc="Amateur radio, reimagined."/></hierarchy>')
        update = page("Update available", "Later", "Open download page")
        licence = page("Are you a licensed amateur radio operator?", "Yes, I'm licensed", "No, not yet")
        attempted = set()
        with (patch("android.form_xml", side_effect=[welcome, update, update, update, licence]),
              patch("android.a.sleep", new_callable=AsyncMock),
              patch("android.verify_focus"), patch("android.shell") as shell):
            await android.prepare_standby(AsyncMock(), attempted)
            self.assertEqual(attempted, {"update"})
            shell.assert_awaited_once_with("input tap 20 30", 3)

    async def test_stalled_frame_refresh_does_not_repeat_input(self):
        import fast_reader
        from test_discovery import Inspection
        page = Inspection().page
        welcome = page("QSO One", "Get Started").replace(
            "</hierarchy>", '<node package="com.qsoone.qso_one" class="android.view.View" '
            'content-desc="Amateur radio, reimagined."/></hierarchy>')
        reader = fast_reader.Reader({})
        now = [android.a.get_running_loop().time()]
        async def tick(seconds):
            now[0] += 5
        with (patch("android.form_xml", return_value=welcome), patch("android.a.sleep", tick),
              patch("android.a.get_running_loop") as loop, patch.object(reader, "refresh") as refresh,
              patch("android.verify_focus"), patch("android.shell") as shell):
            loop.return_value.time.side_effect = lambda: now[0]
            async with fast_reader.bind(reader, "setup"):
                with self.assertRaisesRegex(android.StandbyPending, "welcome_visible"):
                    await android.prepare_standby(AsyncMock(), set())
            refresh.assert_awaited_once()
            shell.assert_awaited_once()
            self.assertGreater(reader.timings["standby_screens"]["welcome_visible"], 2)
