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
