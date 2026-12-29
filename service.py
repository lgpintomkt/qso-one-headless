"""One private station, one expiring lease. Run a single aiohttp worker."""
import asyncio
import logging
import os
import secrets
from pathlib import Path

from aiohttp import web

import android
import fast_reader
import discovery
import bridge
import transport
import radio
import ptt
import mic_test

SOCKET = "/run/qso-one-headless/guest.sock"
VERSION = "0.6.2"
BOOT_SECONDS = int(os.getenv("HEADLESS_BOOT_SECONDS", "360"))
if not 60 <= BOOT_SECONDS <= 900:
    raise ValueError("HEADLESS_BOOT_SECONDS must be between 60 and 900")
# Include Docker cleanup, launch and the last readiness probe.
HANDOFF_SECONDS = BOOT_SECONDS + 210
# Allow for onboarding, optional sign-in and client polling.
STARTUP_SECONDS = HANDOFF_SECONDS + 150


def valid_login(login):
    return (isinstance(login, list) and len(login) == 2 and
            all(isinstance(s, str) and s.isascii() and s.isprintable() and 0 < len(s) <= 128
                for s in login))


class Lease:
    def __init__(self, station, options):
        self.station = station
        self.options = options
        self.id = secrets.token_urlsafe(24)
        self.state = "starting"
        self.stage = "Starting Android"
        self.notifications = "pending"
        self.stop = asyncio.Event()
        self.started = asyncio.get_running_loop().time()
        self.timings = {}
        self.login_event = asyncio.Event()
        self.login_ready = False
        self.listeners = set()
        self.channels = {}
        self.guard = asyncio.Lock()
        self.attempted_steps = set()
        self.mic_progress = {}
        self.touch = transport.GuestTouch()
        self.display = options.get("display", "png")
        self.voice = None
        if "audio" in options or self.display in bridge.PROFILES:
            self.voice = bridge.Voice(station.worker, self.display, options.get("audio", "relay"))
        self.renew()
        self.task = asyncio.create_task(self.run())

    def renew(self):
        self.deadline = asyncio.get_running_loop().time() + self.station.ttl

    def snapshot(self):
        return dict(timings=dict(self.timings), login_ready=self.login_ready, id=self.id, state=self.state, stage=self.stage,
                    notifications=self.notifications,
                    lease_seconds=self.station.ttl, startup_seconds=STARTUP_SECONDS, display=self.display,
                    audio=self.options.get("audio"), ptt=self.options.get("ptt", False),
                    mic_test=dict(self.mic_progress),
                    audio_ready=bool(self.voice and self.voice.ready
                    and self.state == "ready"), levels=self.voice.levels if self.voice else {},
                    frames=self.voice.stats if self.voice else {})

    async def notify(self, stage):
        self.stage = stage
        for queue in self.listeners:
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(self.snapshot())

    async def watchdog(self):
        while not self.stop.is_set():
            remaining = self.deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self.stop.wait(), remaining)
            except TimeoutError:
                continue

    def mark(self, name):
        self.timings[name] = round(asyncio.get_running_loop().time() - self.started, 3)

    async def onboarding(self):
        async with asyncio.timeout(75):
            status = await android.prepare(self.notify, licensed=self.options.get("licensed", False),
                                           private=self.options.get("private"), attempted=self.attempted_steps)
            self.notifications = status if status in ("command_ok", "disabled") else "unconfirmed"
        if self.options.get("defer_login"):
            async with asyncio.timeout(25):
                if not await android.login_screen():
                    raise android.Problem("Login form unavailable")
                await android.verify_focus()
            self.mark("form_s")
            self.login_ready = True
            try:
                await self.notify("Ready for credentials")
                await asyncio.wait_for(self.login_event.wait(), 300)
            finally:
                self.login_ready = False
        login = self.options.pop("login", None)
        if login:
            self.mark("submit_s")
            async with asyncio.timeout(60):
                await android.sign_in(lambda: login, transport.display_keyboard, self.notify)
            del login

    async def prepare(self):
        self.mark("guest_s")
        async with fast_reader.during_setup(self.options.get("defer_login"), self.timings):
            await self.onboarding()
        self.mark("ready_s")
        self.state = "ready"
        await self.notify("Controls available")
        if self.voice:
            await transport.race(self.voice.run(), self.stop.wait())
        else:
            await self.stop.wait()

    async def guest(self):
        reader, writer = await asyncio.open_unix_connection(self.station.socket)
        try:
            if await asyncio.wait_for(reader.readline(), HANDOFF_SECONDS) != b"READY\n":
                raise android.Problem("Boot failed")

            async def monitor():
                await reader.read(1)
                raise android.Problem("Manager disconnected")

            await transport.race(self.prepare(), monitor())
        finally:
            # Close the guest even if a WebSocket is stalled.
            writer.close()

    async def run(self):
        try:
            await transport.race(self.guest(), self.watchdog())
        except Exception as exc:
            logging.warning("Station failed (%s)", type(exc).__name__)
            self.state = "failed"
        finally:
            self.options.clear()
            if self.state != "failed":
                self.state = "closed"
            await self.notify("Session ended")
            tasks = list(self.channels.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.station.last = self.snapshot()
            self.station.current = None


class Station:
    def __init__(self, socket, ttl, dmr):
        self.dmr = dmr
        self.worker = bridge.Worker()
        self.socket = socket
        self.ttl = ttl
        self.current = self.last = None

    async def shutdown(self, app):
        if self.current:
            self.current.stop.set()
            await self.current.task

    async def status(self, request):
        ptt_enabled = os.getenv("HEADLESS_PTT") == "1"
        return web.json_response(dict(
            login_ready=bool(self.current and self.current.login_ready), version=VERSION, boot_seconds=BOOT_SECONDS, busy=self.current is not None,
            manager_socket=Path(self.socket).is_socket(),
            modes=["ephemeral"], channels=["control", "media", "events", "audio"] + (["ptt"] if ptt_enabled else []),
            bridge_online=self.worker.online(), display_profiles=["png", *bridge.PROFILES],
            audio_formats=bridge.FORMATS,
            automation=["defer_login", "next_setup", "onboarding", "login_form", "screen_state", "screen_inspection"],
            microphone_test=mic_test.enabled(), experimental_ptt=ptt_enabled, experimental_dmr=self.dmr, max_sessions=1))

    async def create(self, request):
        try:
            data = await request.json() if request.can_read_body else {}
        except (ValueError, web.HTTPBadRequest):
            raise web.HTTPBadRequest(text="Invalid JSON")
        if (not isinstance(data, dict) or set(data) - {"mode", "licensed", "private", "login", "display", "audio", "ptt", "defer_login"}
                or data.get("mode", "ephemeral") != "ephemeral"
                or any(type(data[k]) is not bool for k in ("licensed", "private", "ptt", "defer_login") if k in data)):
            raise web.HTTPBadRequest(text="Invalid session options")
        if (data.get("display", "png") not in ("png", "off", *bridge.PROFILES)
                or data.get("audio", "relay") not in bridge.FORMATS):
            raise web.HTTPBadRequest(text="Unsupported media options")
        if data.get("ptt") and (os.getenv("HEADLESS_PTT") != "1" or data.get("audio") != "relay"):
            raise web.HTTPForbidden(text="PTT disabled or missing Relay audio")
        if ("audio" in data or data.get("display", "png") in bridge.PROFILES) and not self.worker.online():
            raise web.HTTPServiceUnavailable(text="Media worker unavailable")
        if data.get("defer_login") and ("login" in data or data.get("display") != "off"
                                        or not data.get("licensed") or "private" not in data):
            raise web.HTTPBadRequest(text="Deferred login requires display off and explicit choices")
        if "login" in data and (not data.get("licensed") or not valid_login(data["login"])):
            raise web.HTTPBadRequest(text="Invalid login options")
        if self.current:
            raise web.HTTPConflict(text="Station busy")
        self.current = Lease(self, data)
        return web.json_response(self.current.snapshot(), status=202,
                                 headers={"Location": "/v1/sessions/" + self.current.id})

    async def login(self, request):
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(data, dict) or set(data) != {"login"} or not valid_login(data["login"]):
            raise web.HTTPBadRequest()
        lease = self.lookup(request)
        if (not lease.login_ready or lease.login_event.is_set() or lease.stop.is_set()
                or asyncio.get_running_loop().time() >= lease.deadline):
            raise web.HTTPConflict(text="Login unavailable")
        lease.options["login"] = data["login"]
        lease.login_ready = False
        lease.login_event.set()
        return web.Response(status=202)

    def lookup(self, request):
        lease = self.current
        if not lease or lease.id != request.match_info["sid"]:
            raise web.HTTPNotFound()
        return lease

    async def get(self, request):
        if self.last and self.last["id"] == request.match_info["sid"]:
            return web.json_response(self.last)
        return web.json_response(self.lookup(request).snapshot())

    async def heartbeat(self, request):
        lease = self.lookup(request)
        if lease.stop.is_set() or asyncio.get_running_loop().time() >= lease.deadline:
            raise web.HTTPGone()
        lease.renew()
        return web.json_response(lease.snapshot())

    async def delete(self, request):
        lease = self.lookup(request)
        lease.stop.set()
        await asyncio.shield(lease.task)
        return web.Response(status=204)

    async def radio_request(self, request):
        lease = self.lookup(request)
        change = request.method == "POST"
        onboarding = request.path.endswith(("/onboarding", "/navigation"))
        test = request.path.endswith("/mic-test")
        if test and (not mic_test.enabled() or lease.options.get("audio") != "relay"):
            raise web.HTTPForbidden(text="Microphone test requires opt-in and Relay audio")
        hangup = request.path.endswith("/hangup")
        if change and not test and not onboarding and not self.dmr and not (
                hangup and os.getenv("HEADLESS_HANGUP") == "1"):
            raise web.HTTPForbidden(text="DMR actions disabled")
        destination = None
        if onboarding:
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            auto = (request.path.endswith("/onboarding") and isinstance(data, dict)
                    and set(data) == {"next"} and data["next"] in ("dmr", "echolink"))
            if not auto and (not isinstance(data, dict) or set(data) != {"action"}
                             or not isinstance(data["action"], str)):
                raise web.HTTPBadRequest()
        elif hangup:
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest()
            if (not isinstance(data, dict) or set(data) != {"talkgroup"}
                    or type(data["talkgroup"]) is not int or not 1 <= data["talkgroup"] <= 16777215):
                raise web.HTTPBadRequest(text="Expected current talkgroup")
        elif change and request.path.endswith("/connect"):
            try:
                data = await request.json()
            except ValueError:
                raise web.HTTPBadRequest(text="Invalid request")
            if (not isinstance(data, dict) or set(data) != {"network", "server", "talkgroup"}
                    or data["network"] != "dmr" or data["server"] != "brandmeister"
                    or type(data["talkgroup"]) is not int or not 1 <= data["talkgroup"] <= 16777215):
                raise web.HTTPBadRequest(text="Expected a BrandMeister DMR talkgroup")
            destination = data["talkgroup"]
        elif change and not test and request.can_read_body:
            raise web.HTTPBadRequest(text="Disconnect takes no body")

        if (lease.state != "ready" or lease.stop.is_set() or lease.guard.locked()
                or lease.touch.last or "media" in lease.channels or "radio" in lease.channels
                or asyncio.get_running_loop().time() >= lease.deadline):
            headers = {"X-Mic-Conflict": "station_busy"} if test else None
            raise web.HTTPConflict(text="Station not available for inspection", headers=headers)
        lease.channels["radio"] = asyncio.current_task()
        try:
            async with lease.guard, asyncio.timeout(150 if test else 90 if change else 23):
                try:
                    if test:
                        lease.mic_progress = {"phase": "uploading"}
                        clip = await mic_test.recording(request)
                        try:
                            report = await mic_test.play(lease, clip)
                            lease.mic_progress["phase"] = report["result"]
                            return web.json_response({**report, "progress": lease.mic_progress})
                        except web.HTTPConflict as error:
                            reason = {
                                "Test already attempted": "already_attempted",
                                "Microphone screen changed": "screen_changed",
                                "Unrecognized microphone controls": "controls_unrecognized",
                                "Audio bridge unavailable": "bridge_unavailable",
                                "Station unavailable": "station_interrupted",
                            }.get(error.text, "conflict")
                            error.headers["X-Mic-Conflict"] = reason
                            error.headers["X-Mic-Frames"] = str(lease.mic_progress.get("frames", 0))
                            raise
                        finally:
                            clip[:] = bytes(len(clip))
                            if lease.mic_progress["phase"] in ("uploading", "checking", "warming", "playing", "confirming_retry"):
                                lease.mic_progress["phase"] = "interrupted"
                    if onboarding and auto:
                        result = await discovery.next_setup(data["next"], lease.attempted_steps)
                        return web.json_response(result, status=202 if "attempted" in result else 200)
                    if onboarding:
                        navigation = (data["action"] == "open_master_picker" or
                                      data["action"].startswith(("provider:", "network:")))
                        if navigation != request.path.endswith("/navigation"):
                            raise web.HTTPBadRequest()
                        result = await discovery.advance(data["action"], lease.attempted_steps)
                        if not result:
                            return web.json_response({"error": "step_unavailable"}, status=409)
                        return web.json_response(result, status=202)
                    if request.path.endswith("/screen"):
                        report = await discovery.inspect_screen()
                        if report["screen"] in {"network_directory", "dmr_directory"}:
                            lease.attempted_steps.difference_update(discovery.MENUS)
                        if report["screen"] in lease.attempted_steps:
                            report["actions"] = []
                        return web.json_response(report)
                    if hangup:
                        screen = await radio.change(None, expected_group=data["talkgroup"])
                    else:
                        screen = await radio.change(destination) if change else await radio.observe()
                except android.FocusLost as exc:
                    if (not change and str(exc) == "permission_prompt"
                            and request.query.get("diagnose") == "1"):
                        kind = await android.diagnose_permission()
                        return web.json_response({"error": "permission_prompt",
                                                  "permission": kind}, status=503)
                    raise
                return web.json_response(screen.public())
        except radio.Rejected as exc:
            return web.json_response({"error": str(exc)}, status=409)
        except (radio.Unconfirmed, TimeoutError):
            return web.json_response({"error": "unconfirmed" if change else "timeout"}, status=504)
        except android.FocusLost as exc:
            return web.json_response({"error": str(exc)}, status=503)
        except (android.Problem, OSError, asyncio.IncompleteReadError):
            return web.json_response({"error": "screen_unavailable"}, status=503)
        finally:
            lease.channels.pop("radio", None)

    async def channel(self, request):
        lease = self.lookup(request)
        kind = request.match_info["kind"]
        if kind == "ptt":
            return await ptt.serve(request, lease)
        if ((kind == "audio" and "audio" not in lease.options)
                or (kind == "media" and (lease.voice or lease.display == "off" or "radio" in lease.channels))
                or (kind == "control" and lease.display == "off")):
            raise web.HTTPConflict()
        if kind in lease.channels or (kind != "events" and lease.state != "ready"):
            raise web.HTTPConflict()
        if lease.stop.is_set() or lease.state in ("failed", "closed"):
            raise web.HTTPGone()
        ws = web.WebSocketResponse(heartbeat=10, timeout=2, max_msg_size=131072)
        if not ws.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        lease.channels[kind] = asyncio.current_task()
        try:
            await ws.prepare(request)
            if kind == "events":
                queue = asyncio.Queue(16)
                lease.listeners.add(queue)

                async def publish():
                    await ws.send_json(lease.snapshot())
                    while True:
                        await ws.send_json(await queue.get())

                try:
                    await transport.race(publish(), ws.receive())
                finally:
                    lease.listeners.remove(queue)
            elif kind == "audio":
                await lease.voice.audio(ws, receive_only=lease.options.get("ptt", False))
            elif kind == "control":
                await transport.control(ws, lease.voice, bridge.PROFILES.get(lease.display),
                                        touch=lease.touch, guard=lease.guard)
            else:
                await transport.media(ws)
        except Exception as exc:
            logging.warning("Channel failed (%s)", type(exc).__name__)
        finally:
            if kind != "events":
                lease.stop.set()
            lease.channels.pop(kind)
            await ws.close()
        return ws


def build(token, socket=SOCKET, ttl=60, *, worker=None, serve_worker=False, dmr=False):
    if token != token.strip() or not token.isascii() or not token.isprintable() or len(token.strip()) < 32:
        raise ValueError("Set HEADLESS_TOKEN to a random secret of at least 32 characters")

    @web.middleware
    async def authorize(request, handler):
        if "Origin" in request.headers or not secrets.compare_digest(
                request.headers.get("Authorization", "").encode(), ("Bearer " + token).encode()):
            raise web.HTTPUnauthorized()
        response = await handler(request)
        if not response.prepared:
            response.headers["Cache-Control"] = "no-store"
        return response

    app = web.Application(middlewares=[authorize], client_max_size=4096)
    station = Station(socket, ttl, dmr)
    if worker is not None:
        station.worker = worker
    if serve_worker:
        app.cleanup_ctx.append(station.worker.local_server)
    app.on_shutdown.append(station.shutdown)
    for route in ("health", "station", "capabilities"):
        app.router.add_get("/v1/" + route, station.status)
    path = "/v1/sessions/{sid}"
    app.router.add_post("/v1/sessions", station.create)
    app.router.add_get(path, station.get)
    app.router.add_delete(path, station.delete)
    app.router.add_get(path + "/state", station.radio_request, allow_head=False)
    app.router.add_get(path + "/screen", station.radio_request, allow_head=False)
    for action in ("mic-test", "connect", "disconnect", "hangup", "onboarding", "navigation"):
        app.router.add_post(path + "/" + action, station.radio_request)
    app.router.add_post(path + "/login", station.login)
    app.router.add_post(path + "/heartbeat", station.heartbeat)
    app.router.add_get(path + "/{kind:events|control|media|audio|ptt}", station.channel)
    return app


if __name__ == "__main__":
    web.run_app(build(os.environ["HEADLESS_TOKEN"], serve_worker=True,
                      dmr=os.getenv("HEADLESS_DMR") == "1"), access_log=None,
                host=os.getenv("HEADLESS_BIND", "127.0.0.1"), port=8787)
