# Hamnet Relay integration for QSO One Headless 0.9.0

This release candidate covers one operator and one visible English-language
BrandMeister group per disposable guest. The gateway owns authorization,
the operator queue, credentials, PTT gestures and browser connections.
The station owns Android, onboarding, audio transport and cleanup.
Keep the existing Relay frontend. The older relay_adapter.py is for a
different direct WebRTC session and does not provide this headless flow.

## Service setup

Use a dedicated station and the matching 0.9.0 backend. The WSL acceptance
launcher owns its test guest, token and teardown. It is not a permanent
service. For a persistent deployment follow the station prerequisites in
API.md. Prepare the reader with bash build-reader.sh before the image build.
Set HEADLESS_DMR, HEADLESS_SETUP, HEADLESS_MICROPHONE, HEADLESS_NOTIFICATIONS,
HEADLESS_FAST_READER, HEADLESS_PTT and HEADLESS_PREWARM to 1 in the relevant
backend and manager environments. Supply HEADLESS_TOKEN and the clean
ANDROID_IMAGE as described in API.md. Never share a Cuttlefish instance
with the existing Relay supervisor. Use a private backend connection.
Loopback in the example assumes the gateway shares the host network.
Never distribute the token or session URL to browsers.

## Python gateway

Use Python 3.11+ and install the client with
`python -m pip install ./qso-headless-0.9.0.zip`. Rebuild from the
headless source with `python build_sdk.py`. No APK, station secret or
operator data is bundled.

```python
import asyncio
import os
from qso_headless import standby, serve_dmr

base = "http://127.0.0.1:8787"
token = os.environ["HEADLESS_TOKEN"]

async def startup():
    # Run after the station manager has started.
    await standby(base, token, enable=True)

async def available():
    s = await standby(base, token)
    return (s["standby"]["state"] == "ready" and not s["busy"]
            and s["bridge_online"] and s["manager_socket"]
            and s["experimental_dmr"] and s["experimental_ptt"]
            and s["microphone_test"])

async def operator_session(group, licensed, private, credentials, send_rx,
                           supervise_operator, report):
    # Relay has authenticated the operator and authorized this specific TG.
    async def connected(call):
        async def receive():
            while True:
                await send_rx(await call.receive())

        async with asyncio.TaskGroup() as tasks:
            pump = tasks.create_task(receive())
            try:
                # Relay supplies this coroutine. Return on operator disconnect.
                # It may open call.ptt() per authorized gesture, as below.
                await supervise_operator(call)
            finally:
                pump.cancel()

    return await serve_dmr(base, token, group=group, licensed=licensed,
                           private=private, credentials=credentials,
                           handler=connected, progress=report)
```

- Call startup once. Poll available while queued. A readiness check is
  advisory. The server atomically claims the warm lease or returns 409.
- Pass the operator's actual boolean choices each time. licensed must be
  true. private=true excludes callsign and account from diagnostics.
  credentials is an async function returning a two-element list of email
  and password only after the login form is ready. Never log the list.
- report is an optional synchronous function accepting a stage string and
  keyword fields. Keep it nonblocking. Relay should cancel the session task
  if its operator leaves during setup. Do not swallow cancellation.
- The default is passive microphone skip. For calibration, supply recording
  as a disposable 320000-byte bytearray of Relay audio. It is zeroed on exit.
- handler runs only after a separate active-group check and RX socket ready.
  call.receive() yields 320-byte signed logarithmic Relay packets every
  40 ms, 8 kHz mono. The client queue holds five frames and drops oldest
  frames on overload. The returned summary counts received packets and
  any rx_dropped. Silent packets do not establish audible reception.
- call.state() reads the public state. Do not poll during a gesture.
  call.ptt() opens one group-bound WebSocket. Use the complete PTT protocol
  in API.md. Require a fresh operator press after the nonce, stream only
  while held, send text up on release and never replay a gesture. A normal
  RX handler does not open PTT. Close any PTT socket before returning.
- Returning from handler initiates a group-specific hangup while RX is
  drained, followed by lease deletion. Socket loss or timeout can prevent
  confirmation. Check the station before offering another call. The SDK
  uses TaskGroup, so failures may be nested in an ExceptionGroup. Do not
  repeat writes in an exception handler.

## Private HTTP contract

Use Authorization Bearer on HTTP and WebSocket upgrades. Omit Origin.
All session paths below are relative to /v1/sessions/{sid}.

| Operation | Success or required check |
|---|---|
| PUT /v1/standby with {} | 202, only at station startup |
| GET /v1/station | api_version v1 and standby.state ready |
| POST /v1/sessions | 202 with id, lease_seconds and startup_seconds |
| POST /heartbeat | Renew at one third of lease_seconds until release |
| GET session then POST /login | Wait for login_ready, submit login array once, expect 202 |
| GET session | Wait for state ready and audio_ready |
| POST /onboarding | Send {"next":"dmr","skip_mic":true}. 202 means one action attempted. Inspect again. 200 reports the current screen |
| GET /state | Require DMR directory, provider on, group mode and the requested connectable talkgroup |
| POST /connect | Send {"network":"dmr","server":"brandmeister","talkgroup":268401}. Verify via GET /state |
| WS /audio | Wait for text ready, then receive binary audio only |
| WS /ptt?talkgroup=268401 | One explicit gesture per socket |
| POST /hangup | Send {"talkgroup":268401}. Verify return to directory with GET /state |
| DELETE session | 204, then wait for a fresh standby |

The SDK constructs the claim from the operator choices and these fixed
options. Both choices below are illustrative and must come from the operator.

```json
{"require_standby":true,"defer_login":true,"display":"off","audio":"relay","ptt":true,"licensed":true,"private":true}
```

A successful connect requires dmr_connected, connected, network dmr,
server brandmeister, provider_status on, call_type group and the exact
numeric talkgroup. HTTP 409 with X-Radio-Conflict target_moved means
movement persisted past the stabilization limit. No connect tap was sent.
For a busy station, queue the operator. For a blocked screen, recheck
state and surface the condition. On HTTP 503, 504 or transport loss during
a write, treat the outcome as unknown. Do not replay a radio command.
Close the session if state cannot be confirmed. See API.md for the full
state, audio, microphone, heartbeat and PTT protocols.

## Acceptance before rollout

Test repeated warm claims against a changing directory, a disappearing
target, a second simultaneous claimant, an operator leaving during login,
RX loss, and normal hangup. Verify fresh standby after each release.
Check connect_moves, connect_settled, connect_rechecks, legacy_reads and
ready_to_connected_s. The receive-only launcher checks PTT readiness and
cancels it. It cannot certify live transmission or operator release.

## Telephone gateway discovery

Read the authenticated v1 capabilities response before offering IVR routes.
The optional `radio_routes` array lists automated routes, independent of the
streamed interface. An absent or empty array advertises no telephone routes.
The first route is DMR / BrandMeister / visible_group. Check its `ptt` flag,
station readiness and the operator's current directory separately.

Rebuild the SDK for `qso_headless.RadioFailure.code`. Known reasons include
STATION_BUSY, STATION_OFFLINE, STATION_NOT_READY, DIRECTORY_UNAVAILABLE,
NETWORK_SETUP_REQUIRED, NETWORK_UNAVAILABLE and DESTINATION_UNAVAILABLE.
A registration screen requiring intervention is distinct from an offline
provider. A missing visible row does not establish that a group does not exist.
Other failures should play a generic error and release the lease without replay.
