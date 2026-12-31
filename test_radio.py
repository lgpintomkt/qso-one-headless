import unittest
from unittest.mock import AsyncMock, patch

import android
import radio


def node(label, button=False):
    kind = "Button" if button else "View"
    active = "true" if button else "false"
    return (f'<node package="{android.PKG}" class="android.widget.{kind}" text="{label}" '
            f'clickable="{active}" enabled="true" bounds="[10,20][30,60]"/>')


def page(*parts):
    return "<hierarchy>" + node("DMR") + node("BrandMeister") + "".join(parts) + "</hierarchy>"


TG = node("TG 268", True)
DIRECTORY = page(node("Talkgroups"), node("Disconnected"), TG)
CONNECTED = page(node("Connected"), node("Talkgroup 268"), node("Disconnect", True))


class RadioTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.focus = self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        self.shell = self.enterContext(patch("android.shell", new_callable=AsyncMock))
        self.dump = self.enterContext(patch("android.form_xml", new_callable=AsyncMock))
        self.enterContext(patch("radio.asyncio.sleep", new_callable=AsyncMock))

    def test_redaction(self):
        text = page('<node package="com.qsoone.qso_one" password="true" text="sensitive"/>')
        self.assertEqual(radio.inspect(text).name, "form")
        self.assertNotIn("sensitive", str(radio.inspect(text).public()))
        self.assertEqual(radio.inspect("broken").name, "unknown")

    def test_ambiguous(self):
        for xml in (page(node("Connected"), node("TG 268"), node("TG 91"), node("Disconnect", True)),
                    page(node("Disconnected"), node("Talkgroups"), TG, TG),
                    page(node("Disconnected"), node("Talkgroups"), TG, node("PTT", True)),
                    page(node("Disconnected"), node("Talkgroups"), TG, node("TX")),
                    DIRECTORY.replace("BrandMeister", "Other"),
                    DIRECTORY.replace("TG 268", "TG 2680 something"),
                    DIRECTORY.replace("TG 268", "TG 0"),
                    DIRECTORY.replace('class="android.widget.Button"', 'class="android.widget.View"'),
                    DIRECTORY.replace("</hierarchy>", '<node package="other" focused="true"/></hierarchy>')):
            self.assertFalse(radio.inspect(xml).targets)

    async def test_roundtrip(self):
        self.dump.side_effect = [DIRECTORY] * 2 + [CONNECTED] * 4 + [DIRECTORY] * 2
        self.assertEqual((await radio.change(268)).talkgroup, 268)
        self.shell.assert_awaited_once_with("input tap 20 40", 3)
        self.assertEqual((await radio.change(None)).connection, "disconnected")
        self.assertEqual(self.shell.await_count, 2)

    async def test_idempotent(self):
        self.dump.return_value = CONNECTED
        await radio.change(268)
        with self.assertRaises(radio.Rejected):
            await radio.change(91)
        self.shell.assert_not_awaited()

    async def test_changed_screen(self):
        self.dump.side_effect = [DIRECTORY, CONNECTED]
        with self.assertRaises(radio.Rejected):
            await radio.change(268)
        self.shell.assert_not_awaited()

    async def test_focus_lost(self):
        self.dump.return_value = DIRECTORY
        self.focus.side_effect = [None] * 4 + [android.Problem("wrong app")]
        with self.assertRaises(android.Problem):
            await radio.change(268)
        self.shell.assert_not_awaited()

    async def test_never_repeat_unconfirmed_tap(self):
        self.dump.side_effect = [DIRECTORY] * 2 + [CONNECTED, DIRECTORY] * 3
        with self.assertRaises(radio.Unconfirmed):
            await radio.change(268)
        self.shell.assert_awaited_once()


class PermissionTest(unittest.TestCase):
    def test_controller_only_and_ambiguous_labels(self):
        template = ('<hierarchy><node package="com.google.android.permissioncontroller" '
                    'resource-id="com.google.android.permissioncontroller:id/permission_message" '
                    'text="{}"/></hierarchy>')
        for message, expected in [
            ("Permitir que QSO One grave áudio com o microfone?", "microphone"),
            ("Permitir que QSO One envie notificações?", "notifications"),
            ("Allow QSO One to record audio?", "microphone"),
            ("Allow QSO One to find nearby devices?", "nearby_devices"),
            ("Allow QSO One to access location and camera?", "unknown"),
            ("Allow Another App to record audio?", "unknown"),
        ]:
            with self.subTest(message=message):
                self.assertEqual(android.permission_kind(template.format(message)), expected)
        fake = template.replace("com.google.android.permissioncontroller", android.PKG)
        self.assertEqual(android.permission_kind(fake.format("QSO One microphone")), "unknown")
        self.assertEqual(android.permission_kind("<malformed>"), "unknown")


class MyTalkgroups(unittest.TestCase):
    def xml(self):
        def button(label, children="", selected="false"):
            return (f'<node package="{android.PKG}" class="android.widget.Button" '
                    f'content-desc="{label}" selected="{selected}">{children}</node>')

        def row(name, value):
            return button("Connect to " + name, button(value) + button("Remove from scan")
                          + button("Favourite"))

        return ("<hierarchy>" + node("DMR").replace('text=', 'content-desc=')
                + button("DMR, switch network&#10;DMR") + button("DMR network BrandMeister, On")
                + button("My TGs") + button("Add talkgroup")
                + f'<node package="{android.PKG}" class="android.widget.EditText" text="123456"/>'
                + button("Group", selected="true") + button("9") + button("765432")
                + row("Local", "Local&#10;9&#10;active recently") + row("", "268401")
                + row("", "268940&#10;active recently") + row("", "268401")
                + row("", "16777216") + row("", "secret") + "</hierarchy>")

    def test_my_tgs(self):
        import discovery
        state = radio.inspect(self.xml())
        self.assertEqual(state.name, "dmr_directory")
        self.assertEqual(state.connection, "unknown")
        self.assertIsNone(state.talkgroup)
        self.assertEqual(state.targets, {})
        for report in (state.public(), discovery.snapshot(self.xml())):
            self.assertEqual(report["visible_talkgroups"], [9, 268401, 268940])
            self.assertEqual(report["provider_status"], "on")
            self.assertEqual(report["call_type"], "group")
            self.assertNotIn("123456", str(report))
            self.assertNotIn("secret", str(report))

    def test_my_tgs_guards(self):
        for xml in (self.xml().replace("BrandMeister", "TGIF"),
                    self.xml().replace("My TGs", "Other"),
                    self.xml().replace('text="123456"', 'password="true"'),
                    self.xml().replace("</hierarchy>", node("Edit").replace("View", "EditText")
                                       + "</hierarchy>")):
            self.assertFalse(radio.inspect(xml).visible)
        self.assertEqual(radio.inspect(self.xml().replace(", On", ", Off")).provider_status, "off")
        self.assertFalse(radio.inspect(self.xml().replace("from scan", "other")).visible)


def call_panel():
    directory = MyTalkgroups().xml()
    body = directory.removeprefix("<hierarchy>").removesuffix("</hierarchy>")
    body = body.replace('content-desc="Connect to "', 'content-desc="Stop listening to"', 1)
    body = body.replace('content-desc="My TGs"', 'content-desc="My TGs" clickable="true" bounds="[546,236][706,301]"')
    def view(label):
        return node(label).replace("text=", "content-desc=")
    def wrap(content):
        return f'<node class="android.view.View" package="{android.PKG}">{content}</node>'
    panel = ''.join(view(v) for v in ("BrandMeister", "DMR", "Group", "TG 268401", "TG 268401",
                                       "Listening (no traffic yet)", "TX", "RX"))
    panel += node("PTT", True).replace("text=", "content-desc=")
    panel += node("Disconnect", True).replace("text=", "content-desc=").replace(
        "[10,20][30,60]", "[587,222][678,313]")
    return "<hierarchy>" + wrap(panel) + wrap(wrap(body)) + "</hierarchy>"


def ptt_panel():
    xml = call_panel().replace('content-desc="PTT"', 'content-desc="PTT" selected="true"')
    tx = node("Push to talk&#10;TX&#10;Push to talk", True).replace(
        'text=', 'content-desc=').replace('[10,20][30,60]', '[42,912][678,1037]')
    xml = xml.replace('</hierarchy>', tx + '</hierarchy>')
    return xml


class CallPanelTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.focus = self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        self.shell = self.enterContext(patch("android.shell", new_callable=AsyncMock))
        self.dump = self.enterContext(patch("android.form_xml", new_callable=AsyncMock))
        self.enterContext(patch("radio.asyncio.sleep", new_callable=AsyncMock))
        self.directory = MyTalkgroups().xml()
        self.xml = call_panel()

    def test_ptt_guard(self):
        import ptt
        xml = ptt_panel()
        tx = node("Push to talk&#10;TX&#10;Push to talk", True).replace(
            'text=', 'content-desc=').replace('[10,20][30,60]', '[42,912][678,1037]')
        self.assertEqual(ptt.target(radio.parse_dump(xml), 268401), (360, 974))
        self.assertIsNone(ptt.target(radio.parse_dump(xml), 9))
        for bad in (xml.replace(tx, tx * 2), xml.replace(tx, ''),
                    xml.replace('selected="true"', 'selected="false"'),
                    xml.replace("Listening", "Transmitting"),
                    xml.replace("BrandMeister", "TGIF"),
                    xml.replace(tx, tx + tx.replace('Push to talk', 'Overlay'))):
            self.assertIsNone(ptt.target(radio.parse_dump(bad), 268401))

    async def test_hangup(self):
        import discovery
        report = discovery.snapshot(self.xml)
        self.assertEqual(report["screen"], "dmr_connected")
        self.assertEqual(report["talkgroup"], 268401)
        self.assertTrue(report["hangup_available"])
        self.dump.side_effect = [self.xml] * 2 + [self.directory] * 2
        result = await radio.change(None, expected_group=268401)
        self.assertEqual(result.connection, "disconnected")
        self.assertEqual(result.provider_status, "on")
        self.shell.assert_awaited_once_with("input tap 632 267", 3)

    async def test_wrong_call(self):
        self.dump.return_value = self.xml
        with self.assertRaises(radio.Rejected):
            await radio.change(None, expected_group=9)
        self.shell.assert_not_awaited()

    def test_conflict(self):
        for xml in (self.xml.replace("TG 268401", "TG 9", 1),
                    self.xml.replace("Listening (no traffic yet)", "Transmitting"),
                    self.xml.replace("Stop listening to", "Connect to"),
                    self.xml.replace("</hierarchy>", node("PTT", True).replace(
                        "[10,20][30,60]", "[587,222][678,313]") + "</hierarchy>")):
            self.assertFalse(radio.inspect(xml).targets)

    async def test_active_row_without_idle_labels(self):
        tx = node("Push to talk TX Push to talk", True).replace("text=", "content-desc=")
        xml = self.xml.replace("TG 268401", "Other").replace(
            "Listening (no traffic yet)", "Recently heard").replace("</hierarchy>", tx + "</hierarchy>")
        self.dump.return_value = xml
        observed = await radio.observe()
        self.dump.assert_awaited_once_with(seconds=15)
        self.assertEqual(observed.talkgroup, 268401)
        self.assertEqual(observed.targets, {"disconnect": (632, 267)})
        for bad in (xml.replace("Recently heard", "Unknown"), xml.replace(tx, ""),
                    xml.replace("Other", "TG 9", 1), xml.replace("from scan", "other"),
                    xml.replace("Stop listening to", "Connect to")):
            self.assertFalse(radio.inspect(bad).targets)
        self.dump.return_value = xml.replace("268401", "268402")
        with self.assertRaises(radio.Rejected):
            await radio.change(None, expected_group=268401)
        self.shell.assert_not_awaited()

    async def test_empty_dump_retry_never_repeats_input(self):
        self.dump.side_effect = [self.xml, "", self.xml, "", self.directory, self.directory]
        result = await radio.change(None, expected_group=268401)
        self.assertEqual(result.connection, "disconnected")
        self.shell.assert_awaited_once_with("input tap 632 267", 3)
        self.assertEqual(self.focus.await_count, 13)

    async def test_repeated_empty_dump_blocks_input(self):
        self.dump.side_effect = [self.xml, "", "  "]
        with self.assertRaises(android.Problem):
            await radio.change(None, expected_group=268401)
        self.shell.assert_not_awaited()

    async def test_different_named_group(self):
        named = self.xml.replace("TG 268401", "TG 9").replace(
            "Stop listening to", "Stop listening to Local").replace(
            'content-desc="268401"', 'content-desc="Local&#10;9&#10;active recently"')
        self.assertEqual(radio.inspect(named).talkgroup, 9)
        self.dump.return_value = named
        with self.assertRaises(radio.Rejected):
            await radio.change(None, expected_group=268401)
        self.shell.assert_not_awaited()

    async def test_local_hangup_with_recent_activity(self):
        active = self.xml.replace("TG 268401", "TG 9").replace(
            "Stop listening to", "Stop listening to Local").replace(
            'content-desc="268401"', 'content-desc="Local&#10;9&#10;active recently"')
        recent = self.directory.replace("Local&#10;9&#10;active recently",
                                        "Local&#10;9&#10;2 recent&#10;active recently")
        self.assertIn(9, radio.inspect(recent).visible)
        self.assertNotIn(2, radio.inspect(recent).visible)
        self.dump.side_effect = [active, "", active, recent, recent]
        result = await radio.change(None, expected_group=9)
        self.assertEqual((result.connection, result.provider_status), ("disconnected", "on"))
        self.shell.assert_awaited_once()

    async def test_hangup_row_offscreen(self):
        hidden = self.directory.replace("268401", "unavailable")
        self.assertNotIn(268401, radio.inspect(hidden).visible)
        self.assertEqual(radio.inspect(hidden).connection, "unknown")
        self.dump.side_effect = [self.xml, self.xml, hidden, hidden]
        self.assertEqual((await radio.change(None)).connection, "disconnected")
        self.shell.assert_awaited_once()

    async def test_incomplete_panel_cannot_confirm(self):
        partial = self.xml.replace("Stop listening to", "Connect to").replace("Disconnect", "Unknown")
        self.dump.side_effect = [self.xml, self.xml, self.directory, partial, self.directory,
                                 self.xml, self.directory]
        with self.assertRaises(radio.Unconfirmed):
            await radio.change(None)
        self.shell.assert_awaited_once()


class ConnectRows(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        self.shell = self.enterContext(patch("android.shell", new_callable=AsyncMock))
        self.dump = self.enterContext(patch("android.form_xml", new_callable=AsyncMock))
        self.enterContext(patch("radio.asyncio.sleep", new_callable=AsyncMock))
        def item(name, box, children="", kind="Button", selected="false"):
            return (f'<node package="{android.PKG}" class="android.widget.{kind}" '
                    f'content-desc="{name}" bounds="{box}" selected="{selected}" '
                    f'clickable="{str(kind=="Button").lower()}" enabled="true">{children}</node>')
        children = (item("268401", "[23,738][424,845]") + item("Remove from scan", "[424,757][494,827]")
                    + item("Favourite", "[494,757][564,827]"))
        self.row = item("Connect to", "[21,736][699,861]", children)
        rows = item("", "[21,736][699,861]", self.row, "View")
        viewport = item("", "[0,495][720,1075]", rows, "ScrollView")
        self.xml = ("<hierarchy>" + item("DMR, switch network&#10;DMR", "[28,246][140,291]")
                    + item("DMR network BrandMeister, On", "[154,241][426,297]")
                    + item("My TGs", "[546,236][706,301]") + item("Add talkgroup", "[14,326][255,389]")
                    + item("", "[21,396][552,481]", kind="EditText")
                    + item("Group", "[262,509][382,572]", selected="true")
                    + item("", "[0,495][720,1075]", viewport, "View") + "</hierarchy>")

    def test_guarded_geometry(self):
        self.assertEqual(radio.inspect(self.xml).targets, {268401: (606, 792)})
        self.assertTrue(radio.returned_to_directory(radio.inspect(self.xml)))
        for bad in (self.xml.replace(", On", ", Off"), self.xml.replace("Group", "Private call"),
                    self.xml.replace(self.row, self.row * 2),
                    self.xml.replace("[720,1075]", "[720,861]"),
                    self.xml.replace("564,827", "650,827"),
                    self.xml.replace('selected="true"', 'selected="false"'),
                    self.xml.replace("Remove from scan", "Something else"),
                    self.xml.replace("[28,246][140,291]", "[600,700][680,800]"),
                    self.xml.replace('class="android.widget.EditText"', 'class="android.widget.EditText" focused="true"'),
                    self.xml.replace("</hierarchy>", node("PTT", True).replace("text=", "content-desc=") + "</hierarchy>")):
            self.assertFalse(radio.inspect(bad).targets)

    async def test_one_tap(self):
        self.dump.side_effect = [self.xml] * 2 + [CONNECTED.replace("268", "268401")] * 2
        result = await radio.change(268401)
        self.assertEqual(result.talkgroup, 268401)
        self.shell.assert_awaited_once_with("input tap 606 792", 3)

    async def test_wrong_group_after_tap(self):
        self.dump.side_effect = [self.xml] * 2 + [CONNECTED]
        with self.assertRaises(radio.Unconfirmed):
            await radio.change(268401)
        self.shell.assert_awaited_once()

    async def test_fast_transition_waits_for_two_fresh_confirmations(self):
        import fast_reader
        reader = fast_reader.Reader({})
        connected = CONNECTED.replace("268", "268401")
        self.dump.side_effect = [self.xml] * 8 + [connected] * 2
        async with fast_reader.bind(reader, "connect"):
            result = await radio.change(268401)
        self.assertEqual(result.talkgroup, 268401)
        self.assertEqual(self.dump.await_count, 10)
        self.shell.assert_awaited_once_with("input tap 606 792", 3)

    async def test_stabilize_other_rows_before_one_tap(self):
        import fast_reader
        reader = fast_reader.Reader({})
        changed = self.xml.replace(self.row, self.row + self.row.replace("268401", "268940")
                                   .replace("738","938").replace("845","945").replace("736","936")
                                   .replace("861","1061").replace("757","957").replace("827","1027"))
        self.assertIn(268401, radio.inspect(changed).targets)
        self.assertNotEqual(radio.inspect(self.xml), radio.inspect(changed))
        self.dump.side_effect = [self.xml, changed, changed] + [ptt_panel()] * 2
        async with fast_reader.bind(reader, "connect"):
            self.assertEqual((await radio.change(268401)).talkgroup, 268401)
        self.assertEqual(reader.timings["connect_rechecks"], 1)
        self.shell.assert_awaited_once_with("input tap 606 792", 3)

    async def test_tour_interrupts_preflight(self):
        from test_discovery import Inspection
        tour = Inspection().page("Keep screen on", "Skip", "Next")
        self.dump.side_effect = [self.xml, tour]
        with self.assertRaisesRegex(radio.Rejected, "tour_visible"):
            await radio.change(268401)
        self.shell.assert_not_awaited()

    async def test_unstable_directory_has_a_limit(self):
        import fast_reader
        a = radio.inspect(self.xml)
        b = radio.inspect(self.xml)
        b.visible += (9,)
        with patch("radio.observe", side_effect=[a,b,a,b,a]) as read:
            async with fast_reader.bind(fast_reader.Reader({}), "connect"):
                with self.assertRaisesRegex(radio.Rejected, "directory_unstable"):
                    await radio.change(268401)
            self.assertEqual(read.await_count, 5)
        self.shell.assert_not_awaited()

    async def test_move_after_unrelated_change_settles_on_new_point(self):
        import fast_reader
        reader = fast_reader.Reader({})
        old = radio.inspect(self.xml)
        old.visible += (9,)
        fresh = radio.inspect(self.xml.replace("757", "759").replace("827", "829"))
        self.assertEqual(fresh.targets[268401], (606, 794))
        active = radio.inspect(ptt_panel())
        with patch("radio.observe", side_effect=[old, radio.inspect(self.xml), fresh, fresh,
                                                fresh, active, active]) as read:
            async with fast_reader.bind(reader, "connect"):
                self.assertEqual((await radio.change(268401)).talkgroup, 268401)
            self.assertEqual(read.await_count, 7)
        self.shell.assert_awaited_once_with("input tap 606 794", 3)
        self.assertEqual(reader.timings["connect_settled"], 1)

    async def test_moving_forever_and_disappearing_never_tap(self):
        import fast_reader
        a = radio.inspect(self.xml)
        b = radio.inspect(self.xml.replace("757", "759").replace("827", "829"))
        for frames, reason in (([a,b]*4, "target_moved"),
                               ([a,b,b,radio.Screen("dmr_directory")], "screen_changed"),
                               ([a,b,b,radio.Screen("screen_tour")], "tour_visible")):
            with patch("radio.observe", side_effect=frames):
                async with fast_reader.bind(fast_reader.Reader({}), "connect"):
                    with self.assertRaisesRegex(radio.Rejected, reason):
                        await radio.change(268401)
        self.shell.assert_not_awaited()

    async def test_lost_connect_ack_requires_two_confirmations(self):
        self.dump.side_effect = [self.xml]*2 + [ptt_panel()]*2
        self.shell.side_effect = TimeoutError
        self.assertEqual((await radio.change(268401)).talkgroup, 268401)
        self.assertEqual(self.dump.await_count, 4)
        self.shell.assert_awaited_once()

    async def test_target_moved(self):
        self.dump.side_effect = [self.xml, self.xml.replace("757", "759").replace("827", "829")]
        with self.assertRaises(radio.Rejected):
            await radio.change(268401)
        self.shell.assert_not_awaited()

    async def test_connected_then_missing_confirmation_dumps(self):
        connected = CONNECTED.replace("268", "268401")
        self.dump.side_effect = [self.xml, self.xml, connected, "", "<hierarchy", connected]
        result = await radio.change(268401)
        self.assertEqual(result.talkgroup, 268401)
        self.shell.assert_awaited_once_with("input tap 606 792", 3)

    async def test_incomplete_confirmation_exhausts_budget(self):
        connected = CONNECTED.replace("268", "268401")
        self.dump.side_effect = [self.xml, self.xml, connected, "", "<hierarchy/>", "<bad", ""]
        with self.assertRaises(radio.Unconfirmed):
            await radio.change(268401)
        self.assertEqual(self.dump.await_count, 7)
        self.shell.assert_awaited_once()

    async def test_valid_directory_interrupts_confirmation(self):
        connected = CONNECTED.replace("268", "268401")
        self.dump.side_effect = [self.xml, self.xml, connected, "", self.xml, connected, ""]
        with self.assertRaises(radio.Unconfirmed):
            await radio.change(268401)
        self.shell.assert_awaited_once()
