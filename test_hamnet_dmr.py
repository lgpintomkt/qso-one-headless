import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import hamnet_dmr
import lifecycle


class GatewayFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_handler_failure_hangs_up_before_audio_close(self):
        events = []
        session = AsyncMock()
        audio = AsyncMock()
        audio.receive_str.return_value = "ready"
        async def hold(**kw):
            await asyncio.Event().wait()
        audio.receive_bytes.side_effect = hold

        @asynccontextmanager
        async def channel(kind):
            self.assertEqual(kind, "audio")
            try:
                yield audio
            finally:
                events.append("audio_closed")

        session.channel = channel

        async def handler(session, queue):
            raise RuntimeError("operator left")

        async def end(session, group, emit):
            events.append(("hangup", group))

        with patch("lifecycle.connected", return_value=True), patch("lifecycle.end_call", end):
            with self.assertRaisesRegex(RuntimeError, "operator left"):
                await lifecycle.check_call(session, 268401, lambda *a, **k: None, 0, handler)
        self.assertEqual(events, [("hangup", 268401), "audio_closed"])

    async def test_no_standby_no_login(self):
        credentials, handler = AsyncMock(), AsyncMock()
        caps = dict(standby={"state": "preparing"}, api_version="v1", busy=False,
                    bridge_online=True, manager_socket=True, experimental_dmr=True,
                    experimental_ptt=True, microphone_test=True, version="0.9.0")
        with patch("lifecycle.overview", return_value=caps):
            with self.assertRaisesRegex(lifecycle.CheckFailure, "Warm standby required"):
                await hamnet_dmr.serve_dmr("http://unused", "unused", group=268401,
                    licensed=True, private=True, credentials=credentials, handler=handler)
        credentials.assert_not_awaited()
        handler.assert_not_awaited()

    async def test_slow_consumer_keeps_latest_frames(self):
        queue = asyncio.Queue(maxsize=5)
        ws = AsyncMock()
        ws.receive_bytes.side_effect = [bytes([n])*320 for n in range(10)] + [ConnectionError()]
        sample = dict(packets=0, nonzero=False)
        with self.assertRaises(ConnectionError):
            await lifecycle.receive(ws, sample, queue)
        self.assertEqual(sample["rx_dropped"], 5)
        self.assertEqual([queue.get_nowait()[0] for _ in range(5)], list(range(5, 10)))

class DirectoryTests(unittest.TestCase):
    def test_gateway_reasons(self):
        good = dict(screen="dmr_directory", provider_status="on",
                    call_type="group", connectable_talkgroups=[9])
        lifecycle.check_directory(good, 9)
        for change, reason in [
            (dict(screen="unknown"), "DIRECTORY_UNAVAILABLE"),
            (dict(provider_status="off"), "NETWORK_UNAVAILABLE"),
            (dict(call_type="private"), "DESTINATION_UNAVAILABLE"),
            (dict(connectable_talkgroups=[]), "DESTINATION_UNAVAILABLE"),
        ]:
            with self.assertRaises(lifecycle.RadioFailure) as error:
                lifecycle.check_directory(good | change, 9)
            self.assertEqual(error.exception.code, reason)
