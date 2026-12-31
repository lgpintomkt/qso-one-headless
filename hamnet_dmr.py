"""Backend-only Hamnet Relay binding for the v1 headless DMR API."""
from dataclasses import dataclass, field
import asyncio

from aiohttp import ClientSession, ClientTimeout

from check_station import overview
from client import Session
from lifecycle import exercise


async def standby(base, token, *, enable=False):
    """Call enable once at gateway startup. Poll without claiming a guest."""
    base = base.rstrip("/")
    if enable:
        async with ClientSession(timeout=ClientTimeout(total=10)) as http:
            async with http.put(base + "/v1/standby", json={}, allow_redirects=False,
                                headers={"Authorization": "Bearer " + token}) as response:
                response.raise_for_status()
                if response.status != 202:
                    raise RuntimeError("Standby request not accepted")
    status = await overview(base, token)
    if status.get("api_version") != "v1":
        raise RuntimeError("Incompatible headless API")
    return status


@dataclass(frozen=True)
class DMRCall:
    """Valid only inside the authorized handler. One consumer per call."""
    group: int
    _session: Session = field(repr=False)
    _rx: asyncio.Queue = field(repr=False)

    async def receive(self):
        return await self._rx.get()

    async def state(self):
        return await self._session.state()

    def ptt(self):
        """One group-bound WebSocket per explicit human gesture."""
        return self._session.ptt(self.group)


async def serve_dmr(base, token, *, group, licensed, private, credentials, handler,
                    progress=None, recording=None):
    """Hold one warm station until handler returns or the connection is lost.

    credentials is an async function returning [email, password] for this
    operator. handler is an async function accepting one DMRCall. A supplied
    calibration bytearray is consumed and cleared. No automatic press or retry.
    """
    async def connected(session, rx):
        await handler(DMRCall(group, session, rx))

    def emit(stage, **fields):
        if progress is not None:
            progress(stage, **fields)

    return await exercise(base.rstrip("/"), token, login=None, licensed=licensed,
                          private=private, group=group, credentials=credentials,
                          recording=recording if recording is not None else bytearray(),
                          skip_mic=recording is None, emit=emit, on_connected=connected)
