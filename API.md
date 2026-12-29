# Station API v1

## Deployment

The host manager alone runs Docker. The unprivileged service connects to
`/run/qso-one-headless/guest.sock`. A manager connection owns one fresh guest.
The manager serializes leases and removes the container and anonymous
volumes on EOF. Run one manager and one API worker per station.

Use a clean image compatible with HAMNET Relay's preinstalled APK setup.
Its entrypoint must boot one Cuttlefish device within 180 seconds, stay
running and work with KVM, TUN and NET_ADMIN in the backend network namespace.
Provide `/android/bin/adb`, `cvd fleet`, loopback ADB port 5037, serial
`127.0.0.1:6520`, Cuttlefish HTTPS port 1443 and a matching WebRTC device ID.
Do not reuse a signed-in container or mount persistent operator data.

The API listens on host loopback port 8787. Use a trusted server client.
Send `Authorization: Bearer <HEADLESS_TOKEN>` on every request and WebSocket
upgrade. The same token controls the entire station. Browser Origin headers
are rejected. Keep the token, login and API off the public network. Use
an authenticated encrypted tunnel across hosts. Keep ADB and Cuttlefish
private. Direct WebRTC also needs routable ICE candidates and media ports
between browser and guest. Compose publishes only the HTTP API.

## Session flow

1. After operator approval, POST `/v1/sessions` with `{}`. Expect 202,
   a Location header and a JSON snapshot containing id, state, stage and
   lease_seconds. Only ephemeral mode is implemented. A second owner gets 409.
2. POST to the Location plus `/heartbeat` every 20 seconds, including
   during boot. The lease expires after 60 seconds without renewal.
   WebSocket traffic does not renew it.
3. GET the Location or open its `/events` WebSocket. Wait for state
   `ready` before connecting controls. Ready means the controls are
   available. Confirm account identity and radio connection separately.
4. DELETE the Location to release the station (204). Closing control
   or media also ends the lease. A stopped lease may already return 404.
   The most recent terminal snapshot is retained as closed or failed.
   A failed guest requires a new session.

GET `/v1/health`, `/v1/station` and `/v1/capabilities` return the same
station overview. The manager_socket flag checks the socket file only.
It cannot prove successful boot, authentication or media connectivity.

Optional creation fields include `mode` ("ephemeral"), `licensed` (boolean,
only after explicit operator confirmation), and `private` (true excludes
callsign and account from diagnostics, false includes them). Omit choices
to leave those prompts for manual input. Optional `login` is a two-element
array of email and password, each 1–128 printable ASCII characters. It
requires licensed=true and a matching English sign-in form. The service
does not persist credentials. Use only a trusted guest since automated
typing passes through Android shell commands. Disable body logging.

## WebSockets relative to the session Location

One connection per channel. Duplicate connections return 409.

| Channel | Messages |
| --- | --- |
| /events | Read-only JSON snapshots starting with current state. Poll GET after disconnect. |
| /control | Wait for ready. Send JSON commands below. Frame replies are binary PNG or JSON with unchanged=true. |
| /media | Wait for ready. Send request-offer, offer/answer with sdp, or ice-candidate with candidate. Incoming Cuttlefish signals are wrapped in a signal field. |

```json
{"type":"frame"}
{"type":"pointer","action":"tap","u":32768,"v":32768}
{"type":"pointer","action":"swipe","u":100,"v":50000,"endU":100,"endV":1000}
{"type":"keyboard","text":"example"}
{"type":"keyboard","key":"Enter"}
{"type":"dpad","key":"UP"}
{"type":"back"}
```

Pointer coordinates are integers from 0 to 65535 on each axis. For a
held pointer, send down, optional move, then up or cancel. Renew with
{"type":"hold"} at least every two seconds. A four-second lapse ends
the session. This is a pointer watchdog, not verified radio TX control.
No unattended transmission, automated network selection or TX status API
is implemented. Use an isolated test station during commissioning.

## HAMNET Relay

Use client.py and relay_adapter.py together in the trusted gateway.
For the local direct-WebRTC path, after Relay's existing authorization
and exclusive lock, replace its local guest allocation call with
`await relay_session(ws, base, token)` from relay_adapter. Pass the API
base URL without /v1. Ensure Docker networking allows the gateway to reach
the API. A different container's localhost points to that container.
The adapter forwards startup progress, signaling and controls and releases
the session on browser closure. Relay keeps operator policy and credentials.
The existing Relay repository has not been modified. Its separate remote
voice bridge, OTP integration and saved disks are outside this version.

## Live acceptance checks

- Boot with a clean image. Run client.py and confirm a frame arrives and
  the guest disappears. Repeat and check no account state was retained.
- Close the client during startup. Check cleanup and a successful next boot.
- Check keyboard, taps, swipes and disconnect while touching a harmless
  control. Verify manager cleanup after killing the gateway and expiry.
- Negotiate direct WebRTC using a test client. Check received audio and
  microphone routing in isolation before enabling any radio transmission.
