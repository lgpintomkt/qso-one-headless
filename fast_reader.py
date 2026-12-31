"""One private snapshot pipe per station lease. No guest-side network listener."""
import asyncio
import contextvars
import os
from contextlib import asynccontextmanager
from pathlib import Path
import xml.etree.ElementTree as ET

import android

current = contextvars.ContextVar("lease_reader", default=None)
DEX = Path(__file__).with_name("reader") / "classes.dex"


ERRORS = {-1: "cache", -2: "root", -3: "package", -4: "visibility",
          -5: "attributes", -6: "bounds", -7: "child"}


class Reader:
    def __init__(self, timings):
        self.timings = timings
        self.stage = "dex"
        self.writer = None
        self.disabled = False
        self.lock = asyncio.Lock()

    async def open(self):
        dex = DEX.read_bytes()
        if not dex.startswith(b"dex\n") or len(dex) > 65536:
            raise ValueError()
        # The executable is fixed at image build time. The only other input
        # on this raw ADB stream is R (snapshot), N (network menu) or Q (quit).
        command = ("exec:umask 077; d=$(mktemp -d /data/local/tmp/qso.XXXXXX) || exit 1; "
                   "trap 'rm -f \"$d/r.dex\"; rmdir \"$d\"' EXIT; "
                   f'head -c {len(dex)} > "$d/r.dex" && chmod 400 "$d/r.dex" && '
                   'CLASSPATH="$d/r.dex" app_process /system/bin SetupReader 2>/dev/null')
        self.stage = "adb"
        self.reader, self.writer = await android.adb_stream(command)
        self.stage = "handshake"
        self.writer.write(dex)
        await self.writer.drain()
        if await self.reader.readexactly(4) != b"QSO1":
            raise ValueError()

    async def read(self):
        # A cancelled request may leave a partial frame. Never reuse that
        # channel or interpret its late reply as the next request's tree.
        async with self.lock:
            try:
                return await self._read()
            except asyncio.CancelledError:
                self.timings.update(reader_fallback=True, reader_error="cancelled",
                                    reader_failure_stage=self.stage)
                self.disabled = True
                if self.writer:
                    self.writer.close()
                    self.writer = None
                raise

    async def _read(self, *, recover=True):
        if self.disabled:
            return None
        try:
            async with asyncio.timeout(7 if not self.writer else 3):
                if not self.writer:
                    await self.open()
                for attempt in range(5):
                    self.stage = "snapshot"
                    self.writer.write(b"R")
                    await self.writer.drain()
                    length = int.from_bytes(await self.reader.readexactly(4), "big", signed=True)
                    if length >= 0:
                        break
                    self.stage = ERRORS.get(length, "protocol")
                    if length not in (-1, -2, -3, -7) or attempt == 4:
                        raise ValueError()
                    # A transitioning window can momentarily have no root or
                    # incomplete children. Repeat only the read, never input.
                    self.timings["reader_rechecks"] = self.timings.get("reader_rechecks", 0) + 1
                    await asyncio.sleep(.2)
                self.stage = "frame"
                if not 1 <= length <= 2**20:
                    raise ValueError()
                text = (await self.reader.readexactly(length)).decode()
                self.stage = "tree"
                tree = ET.fromstring(text)
                if tree.tag != "hierarchy" or tree.find("node") is None or any(
                        n.get("package") != android.PKG for n in tree.iter("node")):
                    raise ValueError()
                self.timings["fast_reads"] = self.timings.get("fast_reads", 0) + 1
                return text
        except (OSError, EOFError, ValueError, ET.ParseError, android.Problem) as exc:
            # Timeout can leave arbitrary bytes in flight. Retire this pipe
            # before requesting a fresh tree. Never retry caller input.
            if isinstance(exc, TimeoutError) and self.stage in ("snapshot", "frame"):
                stats = self.timings
                stats["reader_timeouts"] = stats.get("reader_timeouts", 0) + 1
                if recover and stats.get("reader_restarts", 0) < 2:
                    stats["reader_restarts"] = stats.get("reader_restarts", 0) + 1
                    await self.close()
                    self.disabled = False
                    fresh = await self._read(recover=False)
                    if fresh is not None:
                        stats["reader_recoveries"] = stats.get("reader_recoveries", 0) + 1
                    return fresh
            self.timings["reader_error"] = ("timeout" if isinstance(exc, TimeoutError) else
                                            "eof" if isinstance(exc, EOFError) else
                                            "io" if isinstance(exc, OSError) else "invalid")
            self.timings["reader_fallback"] = True
            self.timings["reader_failure_stage"] = self.stage
            await self.close()
            return None

    async def open_networks(self):
        """One semantic click on the last snapshot's unique network selector."""
        async with self.lock:
            if self.disabled or not self.writer:
                return "unavailable"
            try:
                async with asyncio.timeout(4):
                    self.writer.write(b"N")
                    await self.writer.drain()
                    code = int.from_bytes(await self.reader.readexactly(4), "big", signed=True)
                    if code in (-1, 0, 1, 2, 3):
                        return {-1: "uncertain", 0: "no_selector", 1: "changed",
                                2: "rejected", 3: "accepted"}[code]
            except (OSError, EOFError, RuntimeError):
                pass
            except asyncio.CancelledError:
                await self.close()
                raise
            await self.close()
            return "uncertain"

    async def refresh(self):
        """Reopen on the next read, without reviving a failed pipe."""
        async with self.lock:
            if self.disabled or not self.writer:
                return
            await self.close()
            self.disabled = False
            self.timings["standby_reader_refresh"] = True

    async def close(self):
        self.disabled = True
        if self.writer:
            try:
                async with asyncio.timeout(1):
                    self.writer.write(b"Q")
                    await self.writer.drain()
                    await self.reader.read(1)
            except (OSError, RuntimeError):
                pass
            finally:
                self.writer.close()
                self.writer = None


def for_lease(timings):
    enabled = os.getenv("HEADLESS_FAST_READER") == "1"
    timings.update(reader_enabled=enabled, fast_reads=0, legacy_reads=0, reader_fallback=False)
    return Reader(timings) if enabled else None


@asynccontextmanager
async def bind(reader, stage):
    """HTTP and WebSocket requests run outside the lease's asyncio task."""
    token = current.set(reader)
    stats = reader.timings if reader else {}
    fast, legacy = stats.get("fast_reads", 0), stats.get("legacy_reads", 0)
    try:
        yield
    finally:
        current.reset(token)
        if reader:
            for name, start in (("fast_reads", fast), ("legacy_reads", legacy)):
                delta = stats.get(name, 0) - start
                if delta > 0:
                    key = stage + "_" + name
                    stats[key] = stats.get(key, 0) + delta
