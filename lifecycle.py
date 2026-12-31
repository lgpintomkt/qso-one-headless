"""Shared BrandMeister lifecycle. The command-line acceptance run never transmits."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
import os
import sys
import time

from aiohttp import ClientError, ClientResponseError
from check_station import overview, require, CheckFailure
from client import station


class RadioFailure(CheckFailure):
    """Stable gateway reason, without Android text or account information."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def check_directory(state, group):
    if state.get("screen") != "dmr_directory":
        raise RadioFailure("DIRECTORY_UNAVAILABLE", "Expected a BrandMeister directory")
    if state.get("provider_status") != "on":
        raise RadioFailure("NETWORK_UNAVAILABLE", "Provider is not online")
    if state.get("call_type") != "group" or group not in state.get("connectable_talkgroups", ()):
        raise RadioFailure("DESTINATION_UNAVAILABLE", "Expected a visible, connectable BrandMeister group")


async def observe(session):
    for attempt in range(3):
        try:
            return await session.state()
        except ClientResponseError as error:
            if error.status not in (503, 504) or attempt == 2:
                raise
            await asyncio.sleep(1)


def connected(state, group):
    return (state.get("screen") == "dmr_connected" and state.get("connection") == "connected"
            and state.get("network") == "dmr" and state.get("server") == "brandmeister"
            and state.get("call_type") == "group" and state.get("provider_status") == "on"
            and state.get("talkgroup") == group)


async def receive(ws, sample, queue=None):
    while True:
        packet = await ws.receive_bytes(timeout=6)
        require(len(packet) == 320, "Invalid Relay packet")
        sample["packets"] += 1
        sample["nonzero"] |= any(packet)
        if queue is not None:
            if queue.full():
                queue.get_nowait()
                sample["rx_dropped"] = sample.get("rx_dropped", 0) + 1
            queue.put_nowait(packet)


async def check_call(session, group, emit, station_ready, on_connected=None):
    sample = {"packets": 0, "nonzero": False}
    reader = None
    async with AsyncExitStack() as stack:
        try:
            require(connected(await observe(session), group), "Active group changed")
            elapsed = time.monotonic() - station_ready
            emit("Connection verified", group=group, ready_to_connected_s=round(elapsed, 3),
                 under_30s=elapsed < 30)
            audio = await stack.enter_async_context(session.channel("audio"))
            require(await audio.receive_str(timeout=55) == "ready", "RX channel unavailable")
            if on_connected is not None:
                # A bounded live queue avoids replaying stale audio to a slow client.
                queue = asyncio.Queue(maxsize=5)
                reader = asyncio.create_task(receive(audio, sample, queue))
                handler = asyncio.create_task(on_connected(session, queue))
                try:
                    done, _ = await asyncio.wait((reader, handler), return_when=asyncio.FIRST_COMPLETED)
                    if reader in done:
                        reader.result()
                        raise CheckFailure("RX stream ended")
                    handler.result()
                finally:
                    handler.cancel()
                    await asyncio.gather(handler, return_exceptions=True)
            else:
                reader = asyncio.create_task(receive(audio, sample))
                async with asyncio.timeout(12):
                    while sample["packets"] < 50:
                        if reader.done():
                            reader.result()
                        await asyncio.sleep(.1)
                emit("RX verified", **sample)
                async with session.ptt(group) as socket:
                    reply = await socket.receive_json(timeout=47)
                    if not reply.get("ready") or reply.get("talkgroup") != group:
                        emit("PTT unavailable", reason=reply.get("reason", reply.get("result")))
                        raise CheckFailure("PTT preflight did not pass")
                    # Never echo the nonce or send a press or microphone frame.
                    await socket.send_json({"cancel": True})
                    require((await socket.receive_json(timeout=4)).get("result") == "cancelled",
                            "PTT cancellation unconfirmed")
                emit("PTT readiness verified", transmitted=False)
                if reader.done():
                    reader.result()
        finally:
            # Keep draining RX through hangup. Closing audio ends the lease.
            try:
                await end_call(session, group, emit)
            finally:
                if reader:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)
    return sample


async def end_call(session, group, emit):
    emit("Requesting group hangup", group=group)
    result = await session.hangup(group)
    require(result.get("connection") == "disconnected", "Hangup unconfirmed")
    state = await observe(session)
    require(state.get("screen") == "dmr_directory" and state.get("talkgroup") is None
            and state.get("provider_status") == "on", "Return to directory unconfirmed")
    emit("Hangup verified", provider="on")


STARTED = time.monotonic()


def report(stage, **fields):
    print(json.dumps({"stage": stage, "elapsed_s": round(time.monotonic()-STARTED, 2),
                      **fields}), flush=True)


def read_input(private):
    config = json.loads(sys.stdin.buffer.readline(2048))
    require(config.get("licensed") is True and config.get("private") is private,
            "Setup choices changed")
    return config["login"], lambda: bytearray(sys.stdin.buffer.read(320001))


def check_clip(recording):
    require(len(recording) == 320000 and any(23 <= b <= 233 for b in recording),
            "Expected 40 seconds of Relay microphone input")



@asynccontextmanager
async def report_reader(session, emit):
    try:
        yield
    finally:
        # Collect the last counters even when a radio operation failed.
        # An unavailable status must never cause a retry of the action.
        try:
            status = await session.status()
        except (ClientError, TimeoutError, OSError):
            pass
        else:
            emit("Reader summary", timings=status.get("timings", {}))


async def exercise(base, token, *, login, licensed, private, recording, group=268401, emit=report, input_reader=None, skip_mic=False, start_mic=False,
                   credentials=None, on_connected=None):
    """The caller supplies a mutable buffer and grants exclusive use of it."""
    require(isinstance(recording, bytearray), "Expected a mutable recording")
    try:
        require(licensed is True and type(private) is bool, "Explicit account choices required")
        require(type(group) is int and 1 <= group <= 16777215, "Invalid group")
        require(type(skip_mic) is bool and not (skip_mic and recording), "Conflicting microphone choices")
        require(type(start_mic) is bool and (not start_mic or skip_mic), "Start experiment requires skip")
        if input_reader is None and not skip_mic:
            check_clip(recording)
        caps = await overview(base, token)
        if caps["busy"]:
            raise RadioFailure("STATION_BUSY", "Station unavailable")
        if not (caps["bridge_online"] and caps["manager_socket"]):
            raise RadioFailure("STATION_OFFLINE", "Station unavailable")
        require(all(caps.get(key) for key in ("experimental_dmr", "experimental_ptt", "microphone_test")),
                "Missing station capabilities")
        emit("Starting display-off session", version=caps["version"])
        if on_connected is not None:
            if caps.get("api_version") != "v1" or caps["standby"]["state"] != "ready":
                raise RadioFailure("STATION_NOT_READY", "Warm standby required")
            require(credentials is not None and input_reader is None, "Deferred credentials required")
            options = dict(defer_login=True, require_standby=True)
        else:
            options = dict(defer_login=True) if input_reader else dict(login=login)
        async with station(base, token, display="off", audio="relay", ptt=True,
                           licensed=licensed, private=private, **options) as session, report_reader(session, emit):
            if on_connected is not None:
                await session.wait_login()
                emit("Login form ready")
                async with asyncio.timeout(60):
                    await session.login(await credentials())
                emit("Login submitted")
            elif input_reader:
                try:
                    await session.wait_login()
                except RuntimeError:
                    status = await session.status()
                    emit("Login unavailable", failure=status.get("failure"), timings=status.get("timings"))
                    raise
                emit("Login form ready")
                login, read_clip = await asyncio.to_thread(input_reader, private)
                emit("Submitting login")
                await session.login(login)
                del login
                if start_mic:
                    emit("Testing guest Start then skip, no client recording")
                elif skip_mic:
                    emit("Skipping calibration, no recording requested")
                else:
                    recording = await asyncio.to_thread(read_clip)
                    check_clip(recording)
                    emit("Recording received")
            status = await session.ready()
            emit("Sign-in form closed", timings=status.get("timings", {}))
            require(status["display"] == "off", "Unexpected display")
            async with asyncio.timeout(60):
                while not status["audio_ready"]:
                    await asyncio.sleep(.5)
                    status = await session.status()
                    require(status["state"] == "ready", "Bridge startup failed")
            station_ready = time.monotonic()
            emit("Station ready, running onboarding")
            try:
                setup = await session.finish_setup(
                    recording=None if skip_mic else recording, skip_mic=skip_mic, fast=True, start_mic=start_mic,
                    on_step=lambda **step: emit("Onboarding step", **step),
                    on_mic=lambda result: emit("Calibration", **result))
            except ClientResponseError as error:
                if error.request_info.url.path.endswith("/mic-test"):
                    try:
                        progress = (await session.status()).get("mic_test", {})
                    except Exception:
                        progress = {"phase": "status_unavailable"}
                    emit("Calibration interrupted", http=error.status, progress=progress)
                raise
            finally:
                recording[:] = bytes(len(recording))
            emit("Setup observation", **setup)
            if setup["screen"] == "network_registration":
                raise RadioFailure("NETWORK_SETUP_REQUIRED", "Network registration needs operator attention")
            require(setup["screen"] in ("dmr_directory", "unknown", "network_directory"),
                    "Onboarding stopped before the directory")
            tour_attempted = "skip_tour" in setup["attempted"]
            for attempt in range(5):
                state = await observe(session)
                if state["screen"] == "screen_tour":
                    if not tour_attempted and attempt < 4:
                        started = time.monotonic()
                        await session.dismiss_tour()
                        tour_attempted = True
                        emit("Onboarding step", step="late_skip_tour",
                             duration_s=round(time.monotonic()-started, 3))
                    await asyncio.sleep(.4)
                    continue
                if state["screen"] == "dmr_directory" and state["provider_status"] == "on":
                    break
                require(state["screen"] in ("unknown", "dmr_directory", "dmr_busy"),
                        "Unexpected radio state")
                await asyncio.sleep(1)
            require(state["screen"] != "screen_tour", "Tour still visible before connect")
            check_directory(state, group)
            emit("Connecting", group=group)
            result = await session.connect_dmr(group)
            require(connected(result, group), "Unexpected connection response")
            sample = await check_call(session, group, emit, station_ready, on_connected)
        if on_connected is None:
            require(not (await overview(base, token))["busy"], "Station still occupied")
        emit("Station released", **sample)
        return sample
    finally:
        recording[:] = bytes(len(recording))


def cause(error):
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    if isinstance(error, CheckFailure):
        return str(error)
    if isinstance(error, ClientResponseError):
        action = error.request_info.url.path.rsplit("/", 1)[-1]
        suffix = " at " + action if action in {
            "sessions", "login", "connect", "state", "ptt", "screen", "mic-test", "onboarding", "hangup", "audio"
        } else ""
        if action in ("connect", "hangup", "state") and error.status == 409 and error.headers:
            reason = error.headers.get("X-Radio-Conflict")
            if reason in {"station_busy", "talkgroup_changed", "screen_changed", "tour_visible",
                          "target_moved", "directory_unstable", "target_unavailable", "provider_off",
                          "group_mode_required", "group_not_visible", "antenna_unavailable"}:
                suffix += " " + reason
        if action == "mic-test" and error.status == 409 and error.headers:
            reason = error.headers.get("X-Mic-Conflict")
            if reason in {"station_busy", "already_attempted", "screen_changed",
                          "controls_unrecognized", "bridge_unavailable", "station_interrupted"}:
                suffix += " " + reason
            frames = error.headers.get("X-Mic-Frames", "")
            if frames.isascii() and frames.isdecimal() and len(frames) <= 4:
                suffix += " frames=" + frames
        return "HTTP " + str(error.status) + suffix
    return type(error).__name__


async def setup_only(base, token, private, emit=report):
    """Stop before credentials, audio, calibration or any radio operation."""
    async with station(base, token, display="off", licensed=True, private=private,
                       defer_login=True) as session:
        try:
            await session.wait_login()
        finally:
            status = await session.status()
            times = status.get("timings", {})
            duration = (round(times["form_s"] - times.get("guest_s", 0), 3)
                        if "form_s" in times else None)
            emit("Setup benchmark", login_ready=status.get("login_ready", False),
                 prewarmed=status.get("prewarmed"), failure=status.get("failure"),
                 setup_s=duration, timings=times)
    require(not (await overview(base, token))["busy"], "Station still occupied")
    emit("Station released")


if __name__ == "__main__":
    try:
        require(not sys.stdin.isatty(), "Use the WSL launcher")
        base = "http://127.0.0.1:8787"
        token = os.environ["HEADLESS_TOKEN"]
        if sys.argv[1:] in (["--prepare"], ["--setup-only"], ["--quick"]):
            require(os.getenv("HEADLESS_PRIVATE") in ("0", "1") and
                    os.getenv("HEADLESS_LICENSED") == "1", "Explicit choices required")
            if sys.argv[1:] == ["--setup-only"]:
                asyncio.run(setup_only(base, token, os.environ["HEADLESS_PRIVATE"] == "1"))
                sys.exit(0)
            asyncio.run(exercise(base, token, login=None, recording=bytearray(), licensed=True,
                                 private=os.environ["HEADLESS_PRIVATE"] == "1", input_reader=read_input,
                                 skip_mic=sys.argv[1:] == ["--quick"],
                                 start_mic=sys.argv[1:] == ["--quick"] and os.getenv("QSO_START_MIC") == "1"))
        else:
            require(not sys.argv[1:], "Invalid mode")
            config = json.loads(sys.stdin.buffer.readline(2048))
            clip = bytearray(sys.stdin.buffer.read(320001))
            asyncio.run(exercise(base, token, recording=clip, emit=report, **config))
    except Exception as exc:
        report("Stopped", reason=cause(exc))
        sys.exit(1)
