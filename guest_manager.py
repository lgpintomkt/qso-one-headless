"""Host-only, single-station supervisor. Each socket owns one disposable VM."""
import logging
import os
import re
import select
import signal
import socketserver
import subprocess
import time
import sys
from pathlib import Path

SOCKET = Path("/run/qso-one-headless/guest.sock")
NAME = "qso-one-headless-disposable"
LABEL = "org.qso-one-headless.disposable=true"
BOOT_SECONDS = int(os.getenv("HEADLESS_BOOT_SECONDS", "360"))
if not 60 <= BOOT_SECONDS <= 900:
    raise ValueError("HEADLESS_BOOT_SECONDS must be between 60 and 900")
ADB = "/android/bin/adb"
SERIAL = "127.0.0.1:6520"


def run(*args, timeout=30):
    return subprocess.run(
        ["docker", *args], check=True, timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE if args[0] == "rm" else None, text=True,
    ).stdout.strip()


def guest_id():
    return run("ps", "-aq", "--no-trunc", "--filter", "label=" + LABEL,
               "--filter", f"name=^/{NAME}$", timeout=5)


def discard():
    # A supervisor can request shutdown just as the client drops its lease.
    # Defer termination until the synchronous docker rm has finished.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        cid = guest_id()
        if not cid:
            return
        try:
            run("rm", "-fv", cid, timeout=60)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            # An earlier manager may already have handed removal to Docker.
            # Poll the original ID only. Never remove a replacement by name.
            if guest_id() != cid:
                return
            if (isinstance(exc, subprocess.CalledProcessError)
                    and "already in progress" not in (exc.stderr or "")):
                raise
            deadline = time.monotonic() + 60
            while guest_id() == cid:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Guest removal did not finish within 60 seconds") from exc
                time.sleep(1)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def launch(image, apk=None):
    backend = run("compose", "ps", "-q", "backend")
    if not re.fullmatch("[a-f0-9]{12,64}", backend):
        raise RuntimeError("Expected one running Headless backend")
    options = []
    if apk:
        options = ["--device", "/dev/vhost-net", "--device", "/dev/vhost-vsock",
                   "--mount", f"type=bind,src={apk},dst=/relay.apk,readonly"]
    return run("run", "-d", "--pull=never", "--name", NAME, "--label", LABEL,
               "--network", "container:" + backend, "--device", "/dev/kvm",
               "--device", "/dev/net/tun", "--cap-add", "NET_ADMIN",
               "--log-driver", "none", *options, image, timeout=60)


def ready(cid, device, apk=None):
    if run("inspect", "-f", "{{.State.Running}}", cid) != "true":
        raise RuntimeError("Guest exited")
    try:
        if apk:
            run("exec", cid, "test", "-f", "/run/relay-installed", timeout=5)
        binary = "/relay-base/bin/adb" if apk else ADB
        run("exec", cid, binary, "connect", SERIAL, timeout=5)
        def adb(*args):
            return run("exec", cid, binary, "-s", SERIAL, "shell", *args, timeout=5)
        if adb("getprop", "sys.boot_completed") != "1":
            return False
        if not adb("pm", "path", "com.qsoone.qso_one").startswith("package:"):
            return False
        fleet = run("exec", cid, "cvd", "fleet", timeout=5)
        return re.findall(r'"webrtc_device_id"\s*:\s*"([^"]+)"', fleet) == [device]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False


class GuestServer(socketserver.UnixStreamServer):
    """The synchronous server runs idle work and leases on the same thread."""

    prewarm = False
    single_use = False
    standby = None
    prepared = False
    retry_at = 0
    poll_at = 0

    def service_actions(self):
        # Called between requests, never while a lease owns the guest.
        now = time.monotonic()
        if not self.prewarm or self.prepared or now < max(self.retry_at, self.poll_at):
            return
        try:
            if self.standby is None:
                discard()
                self.started = now
                self.standby = launch(self.image, self.apk)
                self.deadline = time.monotonic() + BOOT_SECONDS
                print("Preparing clean Android standby", flush=True)
            elif now >= self.deadline:
                raise TimeoutError("Standby boot timed out")
            elif ready(self.standby, self.device, self.apk):
                self.prepared = True
                print(f"Android standby ready in {time.monotonic() - self.started:.1f}s", flush=True)
            self.poll_at = time.monotonic() + 1
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self.standby = None
            self.prepared = False
            self.retry_at = time.monotonic() + 60
            logging.warning("Standby failed (%s), using on-demand boot", type(exc).__name__)
            try:
                discard()
            except (OSError, subprocess.SubprocessError):
                logging.exception("Could not clean standby, retrying before any new launch")

    def take_standby(self):
        # Transfer ownership before checking health. A lease is never returned
        # to the pool, even when the caller disconnects during validation.
        cid, prepared = self.standby, self.prepared
        self.standby, self.prepared, self.poll_at = None, False, 0
        if cid is None:
            return None
        try:
            # The guest shares the backend's network namespace. A replaced
            # backend cannot safely talk to a guest from its predecessor.
            backend = run("compose", "ps", "-q", "backend", timeout=5)
            network = run("inspect", "-f", "{{.HostConfig.NetworkMode}}", cid, timeout=5)
            if not backend or network != "container:" + backend:
                return None
            if prepared:
                if not ready(cid, self.device, self.apk):
                    return None
                return cid, True
            if time.monotonic() < self.deadline:
                return cid, False
        except (OSError, RuntimeError, subprocess.SubprocessError):
            logging.warning("Standby unavailable, starting a fresh guest")
        return None


class Lease(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        if select.select([sock], [], [], 0)[0]:
            return
        started = time.monotonic()
        try:
            apk = getattr(self.server, "apk", None)
            standby = self.server.take_standby() if getattr(self.server, "prewarm", False) else None
            if getattr(self.server, "single_use", False):
                self.server.prewarm = False
            if standby:
                cid, prepared = standby
                if prepared:
                    self.serve_guest(sock, started, "standby")
                    return
                deadline = self.server.deadline
            else:
                discard()
                cid = launch(self.server.image, apk)
                deadline = time.monotonic() + BOOT_SECONDS
            last_step = None
            while time.monotonic() < deadline:
                if select.select([sock], [], [], 1)[0]:
                    return
                if apk:
                    try:
                        step = run("exec", cid, "cat", "/run/relay-step", timeout=5)
                    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                        step = "starting"
                    if step != last_step and step in {"starting", "services", "create", "android", "install", "ready"}:
                        print("WSL guest stage:", step, flush=True)
                        last_step = step
                if ready(cid, self.server.device, apk):
                    self.serve_guest(sock, started, "booting" if standby else "cold")
                    return
            logging.error("Android boot exceeded %ss, last stage %s", BOOT_SECONDS, last_step or "unknown")
        finally:
            discard()

    @staticmethod
    def serve_guest(sock, started, source):
        print(f"Guest handoff ({source}) in {time.monotonic() - started:.1f}s", flush=True)
        sock.sendall(b"READY\n")
        sock.recv(1)  # EOF, even if the backend crashed


def terminate(signum, frame):
    raise SystemExit(0)


if __name__ == "__main__":
    # Run as a singleton under systemd in the Compose project directory.
    import fcntl
    SOCKET.parent.mkdir(mode=0o755, exist_ok=True)
    lock = (SOCKET.parent / "manager.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    discard()
    if sys.argv[1:] == ["--cleanup"]:
        SOCKET.unlink(missing_ok=True)
        sys.exit(0)
    image = run("image", "inspect", "-f", "{{.Id}}", os.environ["ANDROID_IMAGE"])
    SOCKET.unlink(missing_ok=True)
    with GuestServer(str(SOCKET), Lease) as server:
        os.chown(SOCKET, 0, 10001)
        SOCKET.chmod(0o660)
        server.apk = os.environ.get("HEADLESS_APK")
        if server.apk:
            path = Path(server.apk).resolve(strict=True)
            if not path.is_file() or "," in str(path):
                raise ValueError("Invalid HEADLESS_APK file")
            server.apk = str(path)
        server.image = image
        server.device = os.environ.get("CVD_ID", "cvd_1-1-1")
        server.single_use = os.getenv("HEADLESS_PREWARM") == "once"
        server.prewarm = server.single_use or os.getenv("HEADLESS_PREWARM") == "1"
        signal.signal(signal.SIGTERM, terminate)
        try:
            server.serve_forever()
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                discard()
            finally:
                SOCKET.unlink(missing_ok=True)
