import asyncio
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock, MagicMock
import wave

import android
import capture_wsl
import fast_reader


class ReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_network_action_protocol(self):
        for code, expected in enumerate(("no_selector", "changed", "rejected", "accepted")):
            reader = fast_reader.Reader({})
            reader.writer = MagicMock()
            reader.writer.drain = AsyncMock()
            reader.reader = asyncio.StreamReader()
            reader.reader.feed_data(code.to_bytes(4, "big"))
            self.assertEqual(await reader.open_networks(), expected)
            reader.writer.write.assert_called_once_with(b"N")

    async def test_refresh_replaces_active_pipe_only(self):
        reader = fast_reader.Reader({})
        writer = reader.writer = MagicMock()
        writer.drain = AsyncMock()
        reader.reader = MagicMock()
        reader.reader.read = AsyncMock(return_value=b"")
        await reader.refresh()
        writer.close.assert_called_once()
        self.assertIsNone(reader.writer)
        self.assertFalse(reader.disabled)
        self.assertTrue(reader.timings["standby_reader_refresh"])
        await reader.close()
        await reader.refresh()
        self.assertTrue(reader.disabled)

    async def test_timeout_recovers_only_on_a_new_pipe(self):
        reader = fast_reader.Reader({})
        stream = reader.reader = MagicMock()
        old = reader.writer = MagicMock()
        old.drain = AsyncMock()
        stream.readexactly = AsyncMock(side_effect=TimeoutError)
        stream.read = AsyncMock(return_value=b"late")
        xml = f'<hierarchy><node package="{android.PKG}" text="fresh"/></hierarchy>'.encode()
        new = asyncio.StreamReader()
        new.feed_data(b"QSO1" + len(xml).to_bytes(4, "big") + xml)
        new.feed_eof()
        writer = MagicMock()
        writer.drain = AsyncMock()
        with patch.object(Path, "read_bytes", return_value=b"dex\nmock"), patch(
                "android.adb_stream", return_value=(new, writer)) as connect:
            self.assertEqual(await reader.read(), xml.decode())
            connect.assert_awaited_once()
        old.close.assert_called_once()
        self.assertEqual(reader.timings["reader_recoveries"], 1)
        self.assertFalse(reader.timings.get("reader_fallback"))
        self.assertFalse(reader.disabled)
        await reader.close()

    async def test_repeated_timeout_falls_back_once(self):
        reader = fast_reader.Reader({})
        async def open_pipe():
            reader.writer = MagicMock()
            reader.writer.drain = AsyncMock()
            reader.reader = MagicMock()
            reader.reader.readexactly = AsyncMock(side_effect=TimeoutError)
            reader.reader.read = AsyncMock(return_value=b"")
        with patch.object(reader, "open", side_effect=open_pipe) as start:
            self.assertIsNone(await reader.read())
            self.assertIsNone(await reader.read())
            self.assertEqual(start.await_count, 2)
        self.assertTrue(reader.disabled)
        self.assertEqual(reader.timings["reader_timeouts"], 2)
        self.assertTrue(reader.timings["reader_fallback"])

    async def test_transient_and_permanent(self):
        r = asyncio.StreamReader()
        xml = f'<hierarchy><node package="{android.PKG}"/></hierarchy>'.encode()
        r.feed_data((-2).to_bytes(4, "big", signed=True) + len(xml).to_bytes(4, "big") + xml)
        r.feed_data((-5).to_bytes(4, "big", signed=True))
        r.feed_eof()
        stats = {}
        reader = fast_reader.Reader(stats)
        reader.reader, reader.writer = r, MagicMock()
        reader.writer.drain = AsyncMock()
        self.assertEqual(await reader.read(), xml.decode())
        self.assertEqual(stats["reader_rechecks"], 1)
        self.assertIsNone(await reader.read())
        self.assertEqual(stats["reader_failure_stage"], "attributes")
        self.assertTrue(reader.disabled)

    async def test_cancelled_frame_cannot_reach_another_request(self):
        reader = fast_reader.Reader({})
        stream = reader.reader = asyncio.StreamReader()
        writer = reader.writer = MagicMock()
        writer.drain = AsyncMock()
        stream.feed_data(b"\x00\x00")
        task = asyncio.create_task(reader.read())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        writer.close.assert_called_once()
        self.assertTrue(reader.disabled)
        self.assertEqual(reader.timings["reader_error"], "cancelled")
        async with fast_reader.bind(reader, "hangup"):
            with patch("android.shell", return_value="fresh") as legacy:
                self.assertEqual(await android.form_xml(), "fresh")
                legacy.assert_awaited_once()
        self.assertEqual(reader.timings["hangup_legacy_reads"], 1)
        self.assertIsNone(fast_reader.current.get())

    async def test_concurrent_reads_are_serialized(self):
        reader = fast_reader.Reader({})
        stream = reader.reader = asyncio.StreamReader()
        writer = reader.writer = MagicMock()
        writer.drain = AsyncMock()
        first = asyncio.create_task(reader.read())
        second = asyncio.create_task(reader.read())
        await asyncio.sleep(0)
        writer.write.assert_called_once_with(b"R")
        for value in ("first", "second"):
            data = f'<hierarchy><node package="{android.PKG}" text="{value}"/></hierarchy>'.encode()
            stream.feed_data(len(data).to_bytes(4, "big") + data)
        stream.feed_eof()
        self.assertIn("first", await first)
        self.assertIn("second", await second)
        await reader.close()
        self.assertEqual(reader.timings["fast_reads"], 2)

    async def test_changed_package_bounded(self):
        r = asyncio.StreamReader()
        r.feed_data((-3).to_bytes(4, "big", signed=True)*5)
        r.feed_eof()
        stats = {}
        reader = fast_reader.Reader(stats)
        reader.reader, reader.writer = r, MagicMock()
        reader.writer.drain = AsyncMock()
        self.assertIsNone(await reader.read())
        self.assertEqual(stats["reader_rechecks"], 4)
        self.assertEqual(stats["reader_failure_stage"], "package")
        self.assertTrue(reader.disabled)

    async def test_private_stream(self):
        reader = asyncio.StreamReader()
        writer = MagicMock()
        writer.drain = AsyncMock()
        reader.feed_data(b"QSO1")
        for value in ("one", "two"):
            xml = f'<hierarchy><node package="{android.PKG}" text="{value}"/></hierarchy>'.encode()
            reader.feed_data(len(xml).to_bytes(4, "big") + xml)
        reader.feed_eof()
        stats = {}
        with patch.dict(os.environ, HEADLESS_FAST_READER="1"), \
                patch("android.adb_stream", return_value=(reader, writer)) as connect, \
                patch.object(Path, "read_bytes", return_value=b"dex\nmock"), \
                patch("android.shell", return_value="fallback") as shell:
            async with fast_reader.bind(fast_reader.for_lease(stats), "setup"):
                self.assertIn("one", await android.form_xml())
                self.assertIn("two", await android.form_xml())
                shell.assert_not_awaited()
                self.assertEqual(await android.form_xml(), "fallback")
                self.assertEqual(await android.form_xml(), "fallback")
            connect.assert_awaited_once()
            self.assertTrue(stats["reader_fallback"])
            self.assertTrue(stats["reader_enabled"])
            self.assertEqual(stats["reader_failure_stage"], "snapshot")
            self.assertEqual(stats["legacy_reads"], 2)
            self.assertEqual(stats["fast_reads"], 2)
            writer.close.assert_called_once()
            self.assertIsNone(fast_reader.current.get())

    async def test_disabled_reported(self):
        stats = {}
        with patch.dict(os.environ, HEADLESS_FAST_READER="0"):
            async with fast_reader.bind(fast_reader.for_lease(stats), "setup"):
                self.assertIsNone(fast_reader.current.get())
        self.assertFalse(stats["reader_enabled"])
        self.assertFalse(stats["reader_fallback"])
        self.assertEqual(stats["fast_reads"], 0)

    async def test_foreign_tree_fails_closed(self):
        r = asyncio.StreamReader()
        data = b'<hierarchy><node package="other"/></hierarchy>'
        r.feed_data(len(data).to_bytes(4, "big") + data)
        r.feed_eof()
        reader = fast_reader.Reader({})
        reader.reader, reader.writer = r, MagicMock()
        reader.writer.drain = AsyncMock()
        self.assertIsNone(await reader.read())
        self.assertTrue(reader.disabled)


class ClipTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stderr", io.StringIO()):
            target = str(Path(tmp) / "device.relay")
            samples = bytes([27, 235]) * 160000
            with patch("capture_wsl.capture", side_effect=lambda buf: buf.extend(samples)), \
                    patch("builtins.input", side_effect=["n", "y", "y"]):
                with self.assertRaises(SystemExit):
                    capture_wsl.save_clip(target)
                self.assertFalse(Path(target).exists())
                capture_wsl.save_clip(target)
                self.assertEqual(capture_wsl.load_clip(target), samples)
                with self.assertRaises(FileExistsError):
                    capture_wsl.save_clip(target)
            for bad in (bytes(320000), samples[:-1], samples + b"0"):
                Path(target).write_bytes(bad)
                with self.assertRaises(ValueError):
                    capture_wsl.load_clip(target)

    def test_wav(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stderr", io.StringIO()):
            path = str(Path(tmp) / "mic.wav")
            pcm = b"\x00\x10" * 320000
            for rate in (8000, 16000):
                with wave.open(path, "wb") as w:
                    w.setparams((1, 2, rate, 0, "NONE", "NONE"))
                    w.writeframes(pcm)
                if rate == 8000:
                    self.assertEqual(capture_wsl.load_clip(path), capture_wsl.relay(pcm))
                else:
                    with self.assertRaises(ValueError):
                        capture_wsl.load_clip(path)
