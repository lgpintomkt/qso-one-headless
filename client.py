"""Small async client for a trusted gateway. Keep the token off the browser."""
import asyncio
import os
from routes import KINDS, Route
from contextlib import asynccontextmanager

from aiohttp import ClientResponseError, ClientSession, ClientTimeout


class Session:
    def __init__(self, http, url, startup_seconds=420):
        self.startup_seconds = startup_seconds
        self.http = http
        self.url = url

    async def status(self):
        async with self.http.get(self.url) as response:
            return await response.json()

    async def state(self):
        async with self.http.get(self.url + "/state", timeout=27) as response:
            return await response.json()

    async def wait_login(self):
        # Avoid rounding a warm claim up to half a second on loopback.
        quick_until = asyncio.get_running_loop().time() + 1
        async with asyncio.timeout(self.startup_seconds):
            while True:
                status = await self.status()
                if status.get("login_ready"):
                    return
                if status["state"] != "starting":
                    raise RuntimeError("Login unavailable")
                await asyncio.sleep(.05 if asyncio.get_running_loop().time() < quick_until else .5)

    async def login(self, login):
        async with self.http.post(self.url + "/login", json={"login": login},
                                  allow_redirects=False) as response:
            if response.status != 202:
                raise RuntimeError("Login submission unconfirmed")

    async def microphone_test(self, recording):
        """One 40-second, 8 kHz Relay recording. Do not retry on timeout."""
        if not isinstance(recording, (bytes, bytearray)) or len(recording) != 320000:
            raise ValueError("Expected 320000 bytes")
        async with self.http.post(self.url + "/mic-test", data=recording,
                                  timeout=155, allow_redirects=False) as response:
            return await response.json()

    async def finish_setup(self, network="dmr", *, recording=None, skip_mic=False, on_mic=None, fast=False, on_step=None, start_mic=False):
        """Drive only the known setup pages. Return at any operator decision."""
        if network not in KINDS:
            raise ValueError("Unsupported initial network")
        steps = {"welcome": "get_started", "update": "defer_update",
                 "microphone_setup": "skip_mic_test", "microphone_complete": "finish_mic_test",
                 "initial_network_picker": "select:" + network,
                 "network_registration": "defer_registration",
                 "hardware_ptt_tip": "continue_ptt_tip", "screen_tour": "skip_tour"}
        if type(skip_mic) is not bool or (skip_mic and recording is not None):
            raise ValueError("Choose either calibration or microphone skip")
        if type(start_mic) is not bool or (start_mic and not (fast and skip_mic)):
            raise ValueError("Start experiment requires fast microphone skip")
        options = {"next": network}
        if start_mic:
            options["start_mic"] = True
        if skip_mic:
            options["skip_mic"] = True
        sent = []
        clock = asyncio.get_running_loop().time
        previous = clock()
        mic_started = None

        def mark(step):
            nonlocal previous, mic_started
            now = clock()
            if on_step:
                extra = {}
                if step == "start_mic_test":
                    mic_started = now
                if step == "skip_mic_test" and mic_started is not None:
                    extra["start_to_skip_s"] = round(now - mic_started, 3)
                on_step(step=step, duration_s=round(now - previous, 3), **extra)
            previous = now

        transition = None
        transition_until = 0
        waits = 0
        skip_deadline = None
        max_waits = 35 if fast and skip_mic else 0
        for _ in range(2 * len(steps) + 2 + max_waits):
            if fast:
                async with self.http.post(self.url + "/onboarding", json=options,
                                          timeout=30, allow_redirects=False) as response:
                    report = await response.json()
                if "attempted" in report:
                    transition = None
                    sent.append(report["attempted"])
                    mark(report["attempted"])
                    await asyncio.sleep(.25)
                    continue
                if "picker_status" in report:
                    mark("network_choice_unavailable")
                    return dict(screen=report["screen"], permission=None, attempted=sent,
                                picker_status=report["picker_status"], picker_rechecks=report["picker_rechecks"])
                if report.get("already_attempted") or report["screen"] == "unknown":
                    # Let the next guarded /onboarding read handle a changed
                    # page directly. The server records each attempted screen.
                    if transition != report["screen"]:
                        transition = report["screen"]
                        transition_until = clock() + (12 if transition == "screen_tour" else 3)
                    if clock() < transition_until:
                        await asyncio.sleep(.4)
                        continue
                else:
                    transition = None
            else:
                for attempt in range(3):
                    try:
                        async with self.http.get(self.url + "/screen", timeout=27) as response:
                            report = await response.json()
                        break
                    except ClientResponseError as error:
                        if error.status not in (503, 504) or attempt == 2:
                            raise
                        await asyncio.sleep(1)
            screen = report["screen"]
            if screen == "microphone_setup" and fast and skip_mic:
                # The wizard can listen for a while before showing the skip button.
                now = asyncio.get_running_loop().time()
                if skip_deadline is None:
                    mark("waiting_for_mic_skip")
                    skip_deadline = now + 35
                if ("skip_mic_test" not in sent and waits < max_waits and now < skip_deadline
                        and report["application"] == "qso_one"):
                    waits += 1
                    await asyncio.sleep(.8)
                    continue
                mark("mic_skip_unavailable")
                return dict(screen=screen, permission=None, attempted=sent)
            if screen == "microphone_setup" and (recording is not None or not skip_mic):
                if recording is None or "mic_test" in sent:
                    return dict(screen=screen, permission=None, attempted=sent)
                mark("microphone_setup")
                result = await self.microphone_test(recording)
                if on_mic:
                    on_mic(result)
                sent.append("mic_test")
                mark("mic_test")
                if result["result"] not in ("advanced", "continue_requested", "finish_requested"):
                    return dict(screen=screen, permission=None, attempted=sent, microphone=result)
                await asyncio.sleep(.8)
                continue
            step = steps.get(screen)
            if (not step or step in sent or step not in report["actions"]
                    or report["application"] != "qso_one"):
                mark(screen)
                return dict(screen=screen, permission=report.get("permission"), attempted=sent)
            async with self.http.post(self.url + "/onboarding", json={"action": step},
                                      timeout=30, allow_redirects=False) as response:
                if response.status != 202:
                    raise RuntimeError("Setup step unconfirmed")
            sent.append(step)
            mark(step)
            await asyncio.sleep(.8)
        raise RuntimeError("Setup incomplete")

    async def dismiss_tour(self):
        """The server rechecks the exact tour and enforces one skip per lease."""
        async with self.http.post(self.url + "/onboarding", json={"action": "skip_tour"},
                                  timeout=30, allow_redirects=False) as response:
            if response.status != 202:
                raise RuntimeError("Tour dismissal unconfirmed")

    async def radio(self, operation, network, destination=None):
        if operation not in ("select", "connect", "state", "hangup") or network not in KINDS:
            raise ValueError("Invalid radio request")
        data = {"network": network} if operation == "select" else Route(network, destination).payload()
        async with self.http.post(self.url + "/radio/" + operation, json=data, timeout=95,
                                  allow_redirects=False) as response:
            return await response.json()

    async def connect_dmr(self, talkgroup):
        data = {"network": "dmr", "server": "brandmeister", "talkgroup": talkgroup}
        async with self.http.post(self.url + "/connect", json=data, timeout=95,
                                  allow_redirects=False) as response:
            return await response.json()

    async def hangup(self, group):
        async with self.http.post(self.url + "/hangup", json={"talkgroup": group},
                                  timeout=95, allow_redirects=False) as response:
            return await response.json()

    async def disconnect(self):
        async with self.http.post(self.url + "/disconnect", timeout=95,
                                  allow_redirects=False) as response:
            return await response.json()

    async def ready(self):
        async with asyncio.timeout(self.startup_seconds):
            while True:
                result = await self.status()
                if result["state"] == "ready":
                    return result
                if result["state"] != "starting":
                    raise RuntimeError("Station startup failed")
                await asyncio.sleep(1)

    async def renew(self, interval):
        while True:
            await asyncio.sleep(interval)
            async with self.http.post(self.url + "/heartbeat"):
                pass

    def ptt(self, talkgroup):
        """One press per socket. Use only after an explicit operator request."""
        if isinstance(talkgroup, Route):
            if talkgroup.network != "dmr":
                return self.http.ws_connect(self.url + "/ptt", params={"route": "current"},
                                            max_msg_size=512, compress=0)
            talkgroup = int(talkgroup.destination)
        if type(talkgroup) is not int or not 1 <= talkgroup <= 16777215:
            raise ValueError("Invalid talkgroup")
        return self.http.ws_connect(self.url + "/ptt", params={"talkgroup": str(talkgroup)},
                                    max_msg_size=512, compress=0)

    def channel(self, name):
        if name not in ("control", "media", "events", "audio"):
            raise ValueError("Unknown channel")
        return self.http.ws_connect(self.url + "/" + name, heartbeat=10,
                                    max_msg_size=8 * 1024 * 1024)


@asynccontextmanager
async def station(base, token, **options):
    """Allocate after gateway approval. Exiting the context releases the lease."""
    async with ClientSession(headers={"Authorization": "Bearer " + token},
                             raise_for_status=True, timeout=ClientTimeout(total=15)) as http:
        url = base.rstrip("/") + "/v1/sessions"
        async with http.post(url, json=options, allow_redirects=False) as response:
            info = await response.json()
        session = Session(http, url + "/" + info["id"], info.get("startup_seconds", 420))
        try:
            async with asyncio.TaskGroup() as group:
                heartbeat = group.create_task(session.renew(info["lease_seconds"] / 3))
                try:
                    yield session
                finally:
                    heartbeat.cancel()
        finally:
            async with http.delete(session.url, raise_for_status=False) as response:
                if response.status != 404:
                    response.raise_for_status()


async def probe():
    async with station(os.getenv("HEADLESS_URL", "http://127.0.0.1:8787"),
                       os.environ["HEADLESS_TOKEN"]) as session:
        await session.ready()
        async with session.channel("control") as ws:
            await ws.receive_json(timeout=10)
            await ws.send_json({"type": "frame"})
            frame = await ws.receive_bytes(timeout=20)
            print(f"Received {len(frame)} display bytes. Releasing station.")


if __name__ == "__main__":
    asyncio.run(probe())
