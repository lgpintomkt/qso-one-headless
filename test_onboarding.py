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

        with (patch.dict(os.environ, {"HEADLESS_NOTIFICATIONS": setting,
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

    async def test_failed_grant_allows_inspection(self):
        for response in ("error", TimeoutError()):
            result, changes = await self.simulate("1", response)
            self.assertEqual(result, "unconfirmed")
            self.assertEqual(len(changes), 1)
