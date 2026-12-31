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
    async def test_warm_retry(self):
        retry = page("Try again", "Continue without a microphone")
        done = page("Finish")
        voice = self.lease.voice
        voice.levels = {"scheduled": 0}
        reached = asyncio.Event()

        async def send(packet):
            voice.levels["scheduled"] += 1
            if voice.levels["scheduled"] == 909:
                reached.set()

        pages = iter([retry, page(), retry, retry, done, done])

        async def inspect():
            report = next(pages)
            if report is retry and voice.levels["scheduled"]:
                await reached.wait()
            return report

        self.inspect.side_effect = inspect
        voice.owner.send_bytes.side_effect = send
        result = await mic_test.play(self.lease, bytes([40])*mic_test.SIZE)
        self.assertEqual(result["result"], "finish_requested")
        self.assertEqual(self.lease.mic_progress["starts"], 2)
        self.assertGreaterEqual(self.lease.mic_progress["retryAtFrame"], 909)
        self.assertEqual(self.shell.await_count, 3)

    def test_speech_start(self):
        import io
        import capture_wsl
        clip = bytearray()
        with patch("sys.stderr", io.StringIO()):
            capture_wsl.read_clip(io.BytesIO(bytes(6400) + b"\x00\x10"*320000), clip)
        self.assertEqual(clip, capture_wsl.relay(b"\x00\x10"*320000))
        with self.assertRaises(SystemExit):
            capture_wsl.read_clip(io.BytesIO(bytes(640*250)), bytearray())

    async def test_pending_wizard(self):
        self.inspect.side_effect = [page("Unrecognized"), page("Try again", "Continue without a microphone"),
                                    page("Finish"), page("Finish")]
        result = await mic_test.play(self.lease, bytes([40])*mic_test.SIZE)
        self.assertEqual(result["result"], "finish_requested")
        self.assertEqual(self.shell.await_count, 2)

    async def test_persistent_unknown_controls(self):
        self.inspect.return_value = page("Unrecognized")
        with self.assertRaises(web.HTTPConflict):
            await mic_test.play(self.lease, bytes([40])*mic_test.SIZE)
        self.assertEqual(self.inspect.await_count, 4)
        self.lease.voice.owner.send_bytes.assert_not_awaited()
        self.shell.assert_not_awaited()

    async def test_already_advanced(self):
        self.inspect.return_value = dict(application="qso_one", screen="initial_network_picker")
        result = await mic_test.play(self.lease, bytes([40])*mic_test.SIZE)
        self.assertEqual(result, dict(result="advanced", frames=0))
        self.lease.voice.owner.send_bytes.assert_not_awaited()
        self.shell.assert_not_awaited()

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

    async def test_unmodified_audio_and_bridge_counters(self):
        retry = page("Try again", "Continue without a microphone")
        self.inspect.side_effect = [page(), retry, page(), retry]
        voice = self.lease.voice
        voice.levels = dict(mic=7, scheduled=4, tx=200, sourceEnergy=10)
        submitted = []
        tapped = []

        async def send(packet):
            submitted.append(packet)
            voice.levels["mic"] += 1
            voice.levels["scheduled"] += 1
            voice.levels["tx"] += 2
            voice.levels["sourceEnergy"] += 3
            voice.levels["micPeak"] = 25

        async def tap(*args):
            tapped.append(len(submitted))

        voice.owner.send_bytes.side_effect = send
        self.shell.side_effect = tap
        clip = bytes([0, 1, 255, 25, 231])*64000
        result = await mic_test.play(self.lease, clip)
        self.assertEqual(result["result"], "retry")
        self.assertEqual(len(tapped), 1)
        self.assertGreater(tapped[0], 0)
        self.assertEqual(b"".join(submitted), clip[:len(submitted)*320])
        p = self.lease.mic_progress
        self.assertEqual(p["mic"], len(submitted))
        self.assertEqual(p["scheduled"], len(submitted))
        self.assertEqual(p["tx"], 2*len(submitted))
        self.assertEqual(p["sourceEnergy"], 3*len(submitted))
        self.assertEqual(p["peak"], 25)

    async def test_finish_after_playback_once(self):
        done = page("Finish")
        self.assertEqual(done["actions"], ["finish_mic_test"])
        self.inspect.side_effect = [page(), done, done, done]
        result = await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
        self.assertEqual(result["result"], "finish_requested")
        self.assertIsNone(await discovery.advance("finish_mic_test", self.lease.attempted_steps))
        self.shell.assert_awaited_once_with("input tap 20 30", 3)

    async def test_finish_changed_or_ambiguous(self):
        for changed in (page("Finish", "Finish"), page("Finish", "Try again"), page()):
            self.inspect.side_effect = [page("Finish"), changed]
            result = await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
            self.assertEqual(result["result"], "unknown")
        self.shell.assert_not_awaited()
        self.lease.voice.owner.send_bytes.assert_not_awaited()

    async def test_missing_tree_during_playback(self):
        done = page("Finish")
        self.inspect.side_effect = [page(), discovery.MissingHierarchy(), done, done]
        result = await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
        self.assertEqual(result["result"], "finish_requested")
        self.assertEqual(self.lease.mic_progress["missingReads"], 1)
        self.shell.assert_awaited_once_with("input tap 20 30", 3)
        self.assertEqual(self.lease.voice.owner.send_bytes.await_count, result["frames"])

    async def test_stop_after_three_missing_reads(self):
        self.inspect.side_effect = discovery.MissingHierarchy()
        with self.assertRaises(discovery.MissingHierarchy):
            await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
        self.assertEqual(self.inspect.await_count, 3)
        self.shell.assert_not_awaited()
        self.lease.voice.owner.send_bytes.assert_not_awaited()

    async def test_focus_failure_not_retried(self):
        self.inspect.side_effect = mic_test.android.FocusLost("other_window")
        with self.assertRaises(mic_test.android.FocusLost):
            await mic_test.play(self.lease, bytes([50])*mic_test.SIZE)
        self.inspect.assert_awaited_once()
        self.shell.assert_not_awaited()


class AndroidMicProbe(unittest.TestCase):
    def test_meter(self):
        import android
        import struct
        frame = bytearray(struct.pack("<IIII", 720, 1348, 1, 0)) + bytearray(720*1348*4)
        start = 16 + (443*720+40)*4
        self.assertIsNone(android.setup_meter(frame))
        frame[start:start+640*4] = bytes([33, 40, 64, 255])*640
        self.assertEqual(android.setup_meter(frame), 0)
        frame[start:start+320*4] = bytes([65, 185, 80, 255])*320
        self.assertEqual(android.setup_meter(frame), 50)
        self.assertIsNone(android.setup_meter(frame[:-1]))

    def test_recording(self):
        import android
        row = "riid:7 active? true -- pack:com.qsoone.qso_one -- silenced:false"
        self.assertEqual(android.recording_status(row), "unsilenced")
        self.assertEqual(android.recording_status(row.replace("false", "true")), "silenced")
        self.assertEqual(android.recording_status(row.replace("true", "false")), "unknown")
        self.assertEqual(android.recording_status(row.replace("one", "other")), "unknown")
