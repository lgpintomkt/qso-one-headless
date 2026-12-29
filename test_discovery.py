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
