"""Backend-only SDK for a display-off network call, or a directory-only check."""
import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from aiohttp import ClientResponseError

from check_station import overview
from client import station
from lifecycle import RadioFailure, receive
from routes import Route, KINDS


async def request(session, operation, network, destination=None):
    try:
        return await session.radio(operation, network, destination)
    except ClientResponseError as error:
        reason = (error.headers or {}).get("X-Radio-Conflict", "")
        code = {
            "network_setup_required": "NETWORK_SETUP_REQUIRED",
            "network_picker_not_observed": "NETWORK_PICKER_NOT_OBSERVED",
            "network_selector_unstable": "NETWORK_SELECTOR_UNSTABLE",
            "network_selection_unconfirmed": "NETWORK_SELECTION_UNCONFIRMED",
            "network_not_visible": "NETWORK_NOT_VISIBLE",
            "destination_unavailable": "DESTINATION_UNAVAILABLE",
            "group_not_visible": "DESTINATION_UNAVAILABLE",
            "target_moved": "TARGET_MOVED",
            "overlay": "OVERLAY",
            "call_unverified": "CALL_UNVERIFIED",
            "station_busy": "STATION_BUSY",
        }.get(reason, "UNCONFIRMED" if error.status == 504 else "RADIO_UNAVAILABLE")
        raise RadioFailure(code, operation) from None


@dataclass(frozen=True)
class NetworkCall:
    route: Route
    session: object = field(repr=False)
    queue: asyncio.Queue = field(repr=False)

    @property
    def group(self):
        return int(self.route.destination) if self.route.network == "dmr" else self.route.destination

    async def receive(self):
        return await self.queue.get()

    async def state(self):
        return await request(self.session, "state", **self.route.payload())

    def ptt(self):
        return self.session.ptt(self.route)


async def serve_network(base, token, *, network, destination, credentials, licensed,
                        private, handler, progress=None, diagnostics=None, via_dmr=False, next_route=None):
    """None destination + None handler only verifies the directory. No automatic retry."""
    if network not in KINDS or licensed is not True or type(private) is not bool:
        raise ValueError("Check network and operator choices")
    if (handler is None) != (destination is None):
        raise ValueError("A destination requires a handler")
    route = None if destination is None else Route(network, destination)
    emit = progress or (lambda stage: None)
    caps = await overview(base, token)
    if not caps.get("network_api") or not any(
            row["network"] == network and (not route or row["ptt"]) for row in caps.get("radio_routes", ())):
        raise RadioFailure("UNSUPPORTED_OPERATION", "Network automation disabled")
    if caps["busy"] or caps["standby"]["state"] != "ready" or not caps["bridge_online"]:
        raise RadioFailure("STATION_NOT_READY", "Warm standby required")
    async with station(base, token, display="off", audio="relay", ptt=bool(route),
                       defer_login=True, require_standby=True, licensed=True, private=private) as session:
        emit("login")
        phase = "wait_form"
        try:
            await session.wait_login()
            phase = "credentials"
            login = await credentials()
            phase = "submit"
            await session.login(login)
            del login
            phase = "sign_in"
            status = await session.ready()
            phase = "audio_ready"
            async with asyncio.timeout(60):
                while not status["audio_ready"]:
                    if status["state"] != "ready":
                        raise RadioFailure("AUDIO_UNAVAILABLE", "Station closed")
                    await asyncio.sleep(.5)
                    status = await session.status()
        except Exception:
            if diagnostics is not None:
                diagnostics["login_phase"] = phase
                try:
                    async with asyncio.timeout(3):
                        last = await session.status()
                    failure = last.get("failure") or {}
                    diagnostics["station_state"] = last.get("state")
                    diagnostics["station_stage"] = failure.get("stage", last.get("stage"))
                    diagnostics["station_error"] = failure.get("error")
                    diagnostics["station_reason"] = failure.get("reason")
                    timings = last.get("timings", {})
                    diagnostics["login_timings"] = {
                        k: timings[k] for k in ("handoff_s", "form_s", "form_rechecks",
                            "submit_s", "ready_s", "fast_reads", "legacy_reads", "reader_error")
                        if k in timings}
                except Exception:
                    diagnostics["status_unavailable"] = True
            raise
        sid = session.url.rsplit("/", 1)[-1] if next_route else None
        try:
            emit("onboarding")
            def record(**step):
                if diagnostics is not None:
                    diagnostics.setdefault("steps", []).append(step)

            initial = "dmr" if via_dmr else network
            setup = await session.finish_setup(initial, fast=True, skip_mic=True, on_step=record)
            if setup.get("picker_status") == "missing" and initial != "dmr":
                # Some releases offer fewer cards than the Networks menu.
                setup = await session.finish_setup("dmr", fast=True, skip_mic=True, on_step=record)
            if diagnostics is not None:
                diagnostics["setup_screen"] = setup["screen"]
            if setup["screen"] in ("network_registration", "login"):
                raise RadioFailure("NETWORK_SETUP_REQUIRED", "Complete network setup")
            if setup["screen"] not in ("unknown", "dmr_directory", "network_directory"):
                raise RadioFailure("SETUP_INCOMPLETE", "Directory unavailable")
        finally:
            if diagnostics is not None:
                try:
                    timings = (await session.status())["timings"]
                    for key in ("network_trace", "picker_status", "setup_phase", "reader_error",
                                "fast_reads", "legacy_reads", "tour_recovery"):
                        if key in timings:
                            diagnostics[key] = timings[key]
                except Exception:
                    diagnostics["trace_unavailable"] = True
        async with AsyncExitStack() as stack:
            reader = None
            try:
                while True:
                    emit("select")
                    try:
                        selected = await request(session, "select", network)
                    except RadioFailure as exc:
                        if exc.code != "OVERLAY" or "skip_tour" in setup.get("attempted", ()):
                            raise
                        await session.dismiss_tour()
                        selected = await request(session, "select", network)
                    finally:
                        if diagnostics is not None:
                            try:
                                diagnostics["network_trace"] = (await session.status())["timings"]["network_trace"]
                            except Exception:
                                pass
                    if selected != {"network": network, "connection": "disconnected"}:
                        raise RadioFailure("NETWORK_UNVERIFIED", "Unexpected directory")
                    if next_route and (await session.status()).get("id") != sid:
                        raise RadioFailure("SESSION_CHANGED", "Station lease changed")
                    if route:
                        emit("connect")
                        result = await request(session, "connect", network, destination)
                        try:
                            if result != {**route.payload(), "connection": "connected"}:
                                raise RadioFailure("CALL_UNVERIFIED", "Unexpected call")
                            if reader is None:
                                audio = await stack.enter_async_context(session.channel("audio"))
                                if await audio.receive_str(timeout=55) != "ready":
                                    raise RadioFailure("AUDIO_UNAVAILABLE", "Audio unavailable")
                                queue = asyncio.Queue(maxsize=5)
                                reader = asyncio.create_task(receive(audio, {"packets": 0, "nonzero": False}, queue))
                            call = NetworkCall(route, session, queue)
                            await call.state()
                            while not queue.empty():
                                queue.get_nowait()
                            await guarded(handler(call), reader)
                        finally:
                            emit("hangup")
                            end = await request(session, "hangup", network, destination)
                            if end != {**route.payload(), "connection": "disconnected"}:
                                raise RadioFailure("UNCONFIRMED", "Hangup unconfirmed")
                    if not next_route:
                        return
                    choice = await guarded(next_route(network), reader)
                    if choice is None:
                        return
                    network, destination = choice
                    if (destination is None) != (handler is None) or not any(
                            r["network"] == network and (handler is None or r["ptt"])
                            for r in caps["radio_routes"]):
                        raise RadioFailure("UNSUPPORTED_OPERATION", "Unavailable route")
                    route = Route(network, destination) if handler else None
            finally:
                if reader:
                    reader.cancel()
                    await asyncio.gather(reader, return_exceptions=True)


async def guarded(action, reader):
    if reader is None:
        return await action
    task = asyncio.create_task(action)
    try:
        done, _ = await asyncio.wait((reader, task), return_when=asyncio.FIRST_COMPLETED)
        if reader in done:
            reader.result()
            raise RadioFailure("AUDIO_UNAVAILABLE", "Audio ended")
        return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
