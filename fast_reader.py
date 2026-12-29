"""One private snapshot pipe per preparation task. No guest-side network listener."""
import asyncio
import contextvars
import os
from contextlib import asynccontextmanager
from pathlib import Path
import xml.etree.ElementTree as ET

import android

current = contextvars.ContextVar("setup_reader", default=None)
DEX = Path(__file__).with_name("reader") / "classes.dex"


ERRORS = {-1: "cache", -2: "root", -3: "package", -4: "visibility",
          -5: "attributes", -6: "bounds", -7: "child"}


class Reader:
    def __init__(self, timings):
        self.timings = timings
        self.stage = "dex"
        self.writer = None
        self.disabled = False

    async def open(self):
        dex = DEX.read_bytes()
        if not dex.startswith(b"dex\n") or len(dex) > 65536:
            raise ValueError()
        # The executable is fixed at image build time. The only other input
        # on this raw ADB stream is R (fresh snapshot) or Q (quit).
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
            self.timings["reader_error"] = ("timeout" if isinstance(exc, TimeoutError) else
                                            "eof" if isinstance(exc, EOFError) else
                                            "io" if isinstance(exc, OSError) else "invalid")
            self.timings["reader_fallback"] = True
            self.timings["reader_failure_stage"] = self.stage
            await self.close()
            return None

    async def close(self):
        self.disabled = True
        if self.writer:
            try:
                async with asyncio.timeout(1):
                    self.writer.write(b"Q")
                    await self.writer.drain()
                    await self.reader.read(1)
            except OSError:
                pass
            finally:
                self.writer.close()
                self.writer = None


@asynccontextmanager
async def during_setup(enabled, timings):
    timings.update(reader_enabled=bool(enabled and os.getenv("HEADLESS_FAST_READER") == "1"),
                   fast_reads=0, legacy_reads=0, reader_fallback=False)
    if not timings["reader_enabled"]:
        yield
        return
    reader = Reader(timings)
    token = current.set(reader)
    try:
        yield
    finally:
        current.reset(token)
        await reader.close()
