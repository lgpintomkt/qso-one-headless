"""WSLg host input for lifecycle.py. Stdout must be a private pipe."""
import getpass
import json
import math
import os
import signal
import stat
import struct
import subprocess
import sys
import warnings


def relay(pcm):
    # Same signed companding as bridge.encode, with no gain or normalization.
    return bytearray(round(math.copysign(127 * math.log1p(255 * abs(x) / 32768)
                                        / math.log(256), x)) & 255
                     for x, in struct.iter_unpack("<h", pcm))


def read_clip(stream, clip):
    # Match Discovery's speech-triggered start without changing gain.
    for index in range(1250):
        if not clip and index == 250:
            break
        pcm = stream.read(640)
        if len(pcm) != 640:
            sys.exit("Microphone stream interrupted.")
        frame = relay(pcm)
        if not clip:
            if not any(23 <= sample <= 233 for sample in frame):
                continue
            print("Signal detected. Recording 40 seconds.", file=sys.stderr)
        clip.extend(frame)
        if len(clip) % 40000 == 0:
            print(f"{len(clip)//8000}/40 s", file=sys.stderr, flush=True)
        if len(clip) == 320000:
            return
    sys.exit("No usable microphone signal. Check WSLg input. No gain applied.")


def capture(clip):
    print("Speak now for 40 seconds. This audio is for microphone setup only.", file=sys.stderr)
    with subprocess.Popen(["parec", "--raw", "--format=s16le", "--rate=8000",
                           "--channels=1", "--latency-msec=100"], stdout=subprocess.PIPE) as mic:
        try:
            signal.signal(signal.SIGALRM, timeout)
            signal.alarm(55)
            read_clip(mic.stdout, clip)
        finally:
            signal.alarm(0)
            mic.kill()


def timeout(*_):
    sys.exit("Microphone timed out.")


if __name__ == "__main__":
    if not sys.stdin.isatty() or not stat.S_ISFIFO(os.fstat(1).st_mode) or sys.argv[1:] not in (["1"], ["0"]):
        sys.exit("Use the WSL lifecycle launcher.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    login = [getpass.getpass("QSO One email (hidden): "), getpass.getpass("Password (hidden): ")]
    if not all(s.isascii() and s.isprintable() and 0 < len(s) <= 128 for s in login):
        sys.exit("Expected 1 to 128 printable ASCII characters per field.")
    input_prompt = "Press Enter to authorize sign-in and start microphone capture. "
    print(input_prompt, file=sys.stderr, end="", flush=True)
    input()
    clip = bytearray()
    try:
        config = dict(login=login, licensed=True, private=sys.argv[1] == "1")
        sys.stdout.buffer.write(json.dumps(config).encode() + b"\n")
        sys.stdout.buffer.flush()
        del config, login
        capture(clip)
        sys.stdout.buffer.write(clip)
    finally:
        clip[:] = bytes(len(clip))
