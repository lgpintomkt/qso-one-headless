import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
import discovery
import mic_test


def page(*names):
    buttons = "".join(f'<node class="android.widget.Button" package="com.qsoone.qso_one" '
                      f'enabled="true" clickable="true" bounds="[10,{i*100}][30,{i*100+60}]" '
                      f'content-desc="{name}"/>' for i, name in enumerate(names))
    return discovery.snapshot('<hierarchy><node class="android.view.View" package="com.qsoone.qso_one" '
                              'content-desc="Let’s set up your microphone">' + buttons + '</node></hierarchy>')


class MicrophoneTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        voice = SimpleNamespace(ready=True, lost=asyncio.Event(), owner=AsyncMock())
        voice.worker = SimpleNamespace(current=voice, online=lambda: True)
        self.lease = SimpleNamespace(voice=voice, deadline=float("inf"), stop=asyncio.Event(), attempted_steps=set())
        self.inspect = self.enterContext(patch("discovery.inspect_screen", new_callable=AsyncMock))
        self.shell = self.enterContext(patch("android.shell", new_callable=AsyncMock))
        self.enterContext(patch("android.verify_focus", new_callable=AsyncMock))
        original = asyncio.sleep

        async def fast(_):
            await original(0)
        self.enterContext(patch("mic_test.asyncio.sleep", fast))

    async def test_meter_twice(self):
        pending = page("Continue")
        pending["controls"][1]["enabled"] = "false"
        self.inspect.side_effect = [page("Continue without a microphone", "Try again"),
                                    page(), pending, page("Continue"), page("Continue")]
        result = await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
        self.assertEqual(result["result"], "continue_requested")
        self.assertGreater(result["frames"], 25)
        self.assertEqual([x.args[0] for x in self.shell.await_args_list],
                         ["input tap 20 130", "input tap 20 30"])
        with self.assertRaises(web.HTTPConflict):
            await mic_test.play(self.lease, bytes(mic_test.SIZE))

    async def test_no_skip_on_exhaustion(self):
        self.inspect.return_value = page("Continue without a microphone")
        result = await mic_test.play(self.lease, bytes([50])*320*30)
        self.assertEqual(result, {"result": "testing", "frames": 60})
        self.shell.assert_not_awaited()

    async def test_wrong_screen(self):
        for screen in ("dmr_connected", "unknown", "permission_prompt", "dmr_directory"):
            self.inspect.return_value = dict(application="qso_one", screen=screen)
            with self.assertRaises(web.HTTPConflict):
                await mic_test.play(self.lease, bytes(mic_test.SIZE))
        self.shell.assert_not_awaited()
        self.lease.voice.owner.send_bytes.assert_not_awaited()

    async def test_stop_at_transition(self):
        self.inspect.side_effect = [page(), dict(application="qso_one", screen="initial_network_picker")]
        result = await mic_test.play(self.lease, bytes(mic_test.SIZE))
        self.assertEqual(result["result"], "advanced")
        self.assertLess(result["frames"], 40)
        self.shell.assert_not_awaited()
