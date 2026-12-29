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
import wave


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


def clip_summary(clip):
    if len(clip) != 320000:
        raise ValueError("Expected exactly 40 seconds")
    frames = sum(any(23 <= b <= 233 for b in clip[i:i+320]) for i in range(0, len(clip), 320))
    if not frames:
        raise ValueError("No usable microphone signal")
    print(f"Setup signal in {frames}/1000 frames. No gain applied.", file=sys.stderr)
    return frames


def load_clip(path):
    """Client-side only. Keep the original file under the caller's control."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError("Expected a regular file")
    if path.lower().endswith(".wav"):
        with wave.open(path, "rb") as wav:
            if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth(), wav.getnframes(),
                    wav.getcomptype()) != (1, 8000, 2, 320000, "NONE"):
                raise ValueError("Expected 40 s mono 8 kHz 16-bit PCM WAV")
            clip = relay(wav.readframes(320000))
    elif path.lower().endswith(".relay"):
        with open(path, "rb") as f:
            clip = bytearray(f.read(320001))
    else:
        raise ValueError("Use .wav or .relay")
    try:
        clip_summary(clip)
        return clip
    except Exception:
        clip[:] = bytes(len(clip))
        raise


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


def save_clip(path):
    if not path.lower().endswith(".relay"):
        sys.exit("Choose a new .relay file for this user and device.")
    clip = bytearray()
    try:
        capture(clip)
        clip_summary(clip)
        answer = input("Keep this voice recording on this client for later setup? [y/N] ")
        if answer.lower() != "y":
            sys.exit("Recording discarded.")
        with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
            f.write(clip)
        print("Client recording saved. Delete it when no longer needed.")
    finally:
        clip[:] = bytes(len(clip))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--record" and sys.stdin.isatty():
        save_clip(sys.argv[2])
        sys.exit(0)
    path = os.getenv("HEADLESS_CLIP")
    if sys.argv[1:] == ["--check"] and path:
        try:
            checked = load_clip(path)
            checked[:] = bytes(len(checked))
        except (OSError, EOFError, ValueError, wave.Error, struct.error) as error:
            sys.exit(str(error) if isinstance(error, ValueError) else "Cannot read calibration clip")
        sys.exit(0)
    if not sys.stdin.isatty() or not stat.S_ISFIFO(os.fstat(1).st_mode) or sys.argv[1:] not in (["1"], ["0"]):
        sys.exit("Use the WSL lifecycle launcher.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    login = [getpass.getpass("QSO One email (hidden): "), getpass.getpass("Password (hidden): ")]
    if not all(s.isascii() and s.isprintable() and 0 < len(s) <= 128 for s in login):
        sys.exit("Expected 1 to 128 printable ASCII characters per field.")
    input_prompt = "Press Enter to authorize sign-in and start microphone capture. "
    if path:
        input_prompt = "Press Enter to sign in and use the selected setup clip. "
    print(input_prompt, file=sys.stderr, end="", flush=True)
    input()
    clip = bytearray()
    try:
        if path:
            clip = load_clip(path)
        config = dict(login=login, licensed=True, private=sys.argv[1] == "1")
        sys.stdout.buffer.write(json.dumps(config).encode() + b"\n")
        sys.stdout.buffer.flush()
        del config, login
        if not path:
            capture(clip)
            clip_summary(clip)
        sys.stdout.buffer.write(clip)
    finally:
        clip[:] = bytes(len(clip))
