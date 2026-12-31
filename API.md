# Station API v1

## Deployment

The host manager alone runs Docker. The unprivileged service connects to
`/run/qso-one-headless/guest.sock`. A manager connection owns one fresh guest.
The manager serializes leases and removes the container and anonymous
volumes on EOF. Run one manager and one API worker per station.

Use a clean image compatible with HAMNET Relay's preinstalled APK setup.
Its entrypoint must boot one Cuttlefish device within the configured boot window, stay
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

## Boot deadline

HEADLESS_BOOT_SECONDS defaults to 360 seconds (range 60–900) after
container launch, including APK installation and readiness probes. Set it
in the launch environment for both the manager and backend. Keep the
same value when running them separately. The API reports boot_seconds
in health responses. Session snapshots report startup_seconds, including
extra time for Docker operations, onboarding and optional sign-in.
Clients must keep renewing the independent session lease during startup.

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
4. DELETE the Location to release the station (204). Closing control, audio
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
| /control | Wait for ready. Send JSON commands below. Frame replies are binary PNG or JPEG or JSON with unchanged=true. |
| /audio | Wait for the text ready, then exchange 40 ms binary packets. Receive only for PTT leases. |
| /ptt?talkgroup=268401 | One verified BrandMeister group press. See the PTT protocol below. |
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

## Station media

The Compose audio worker runs the Relay Chromium bridge, isolated in its
own non-root container with no host audio devices. It shares the backend
network namespace. Its internal HTTP server is on 127.0.0.1:8788 only.
Never publish it. The inherited Chromium launcher disables the Chromium
sandbox inside this container. Use a dedicated trusted host and image.
Keep the worker isolated from untrusted content and host mounts.

For a remote PWA session, POST /v1/sessions with
`{"display":"balanced","audio":"relay"}`. Open control and audio separately.
The control channel still accepts a frame request at a time. Profiles
economy, balanced, fast and turbo cap active sampling at 4, 10, 15 and
20 fps respectively. Unchanged images return JSON. Missing or stale video
falls back to ADB PNG. The default display is png. Direct WebRTC via media
is available only without bridge audio or a JPEG profile.

For an audio-only consumer use `{"display":"off","audio":"pcm_s16le"}`.
This disables control and direct media. No image frames are delivered to
the client. Wait for the audio socket's ready message. Audio formats are
mono 8 kHz, 320 samples per packet in both directions. Relay uses its own
320-byte signed logarithmic format. PCM uses 640 bytes, signed little-endian
16-bit samples converted through the Relay codec. It retains that codec's
quality limits. Send packets at real-time speed. Audio delivery alone
does not select a destination or key the radio.

Check bridge_online on /v1/capabilities before allocation. Worker-dependent
sessions return 503 if offline. Losing the worker terminates an active
bridged lease. GET the session for audio_ready, levels and frame counters.
The tx and rx counters are WebRTC packet counts, not radio state.

## Standalone checks

Run check_station.py from the checkout with HEADLESS_TOKEN set. The
default URL is http://127.0.0.1:8787. For a remote check set HEADLESS_URL
to a trusted HTTPS base URL. A nonzero exit indicates a failed check.

| Command | What it checks |
| --- | --- |
| `python check_station.py health` | Authenticated API, manager socket presence, worker and occupancy flags. No guest allocation. |
| `python check_station.py display` | Fresh guest, control handshake and image signature. |
| `python check_station.py audio` | Display disabled, incoming audio negotiation and ten 640-byte packets. |
| `python check_station.py full --profile balanced` | Audio and display in one lease. Check frame for jpeg or png fallback. |

Media checks also report screen recognition and check the API is idle
after lease release. A missing worker blocks audio and JPEG sessions.
The probe retries HTTP 503/504 screen reads twice and reports
screen_errors as fixed categories. A permission_prompt, system_ui,
no_focus or other_window result indicates that QSO One did not have
verified focus. No screen content is logged. Unknown means the adapter has no match. Neither result prevents
display or audio testing. These checks do not prove audibility, microphone
routing, radio connectivity or physical container deletion.

### Optional notification permission

Set HEADLESS_NOTIFICATIONS=1 in the backend launch environment to grant
only android.permission.POST_NOTIFICATIONS to com.qsoone.qso_one before
each disposable guest opens the app. Compose defaults to 0. For sudo
launches include HEADLESS_NOTIFICATIONS in the preserved environment.
No API request can enable this setting. This does not grant microphone
access, confirm licensing, select diagnostics preferences or sign in.

The session snapshot and probe report notifications as disabled, pending,
command_ok or unconfirmed. Command_ok means the Android command succeeded.
Check the observed screen separately. On failure the app still opens for
inspection and the service leaves system dialogs untouched.

### Permission diagnostics

GET `/v1/sessions/{id}/state?diagnose=1` adds a read-only UI inspection
when Android's permission controller holds focus. HTTP 503 still indicates
that the app is unavailable. The extra `permission` field reports a hint
from a visible English or Portuguese system message naming QSO One.
The probe includes these hints in `permission_prompts`. Possible values
are notifications, microphone, nearby_devices, location, camera and unknown.
An unrecognized, ambiguous or unreadable message yields unknown. This check
never taps a button, changes grants or returns raw dialog text.

## Screen state and experimental DMR

GET `/v1/sessions/{id}/state` reads the current Android accessibility tree
on demand. A ready lease may still be showing onboarding, diagnostics, a
login form, an unknown screen or a disconnected directory. The response
does not include XML, credentials or arbitrary labels. Example fixture output:

```json
{"screen":"dmr_directory","connection":"disconnected","network":"dmr",
 "server":"brandmeister","talkgroup":null,"visible_talkgroups":[268]}
```

The DMR screen rules are provisional and tested against synthetic English
fixtures only. First navigate manually with the control channel on an
isolated test station. Compare GET state with the actual directory and
connected screens. Do not enable actions until they agree. To opt in on
a subsequent launch, export HEADLESS_DMR=1 and include HEADLESS_DMR in
the sudo --preserve-env list. Confirm experimental_dmr on /v1/capabilities.

- POST `/v1/sessions/{id}/connect` with
  `{"network":"dmr","server":"brandmeister","talkgroup":268}`.
- POST `/v1/sessions/{id}/disconnect` with an empty body.
- Python equivalents are `await session.state()`, `await session.connect_dmr(268)`
  and `await session.disconnect()`. Continue renewing the lease throughout.

The original directory layout must show DMR, BrandMeister, Talkgroups, Disconnected and
a unique enabled leaf button labeled TG 268 or Talkgroup 268 (substitute
the destination). The connected view must show DMR, BrandMeister, Connected,
one identified group and a Disconnect button. Switching groups requires
disconnecting first. The adapter does not search, scroll or navigate menus.
Two matching observations precede any tap. Two observations must confirm
the outcome. The adapter never taps twice within a request.

Actions return 403 when disabled. Conflicts, including held pointers,
direct WebRTC control, changing screens and missing targets, return 409.
ADB or focus failures can return 503. On 504 the outcome is uncertain.
Read state again before issuing another command. The API rejects manual
input while inspecting or acting and sends inputRejected on the control
channel. Frame requests, heartbeats and bridge audio can continue.

## Live acceptance checks

- Boot with a clean image. Run client.py and confirm a frame arrives and
  the guest disappears. Repeat and check no account state was retained.
- Close the client during startup. Check cleanup and a successful next boot.
- Check keyboard, taps, swipes and disconnect while touching a harmless
  control. Verify manager cleanup after killing the gateway and expiry.
- Negotiate direct WebRTC using a test client. Check received audio and
  microphone routing in isolation before enabling any radio transmission.

### Interactive discovery (0.4.0)

Authenticated GET `/v1/sessions/{id}/screen` takes one fresh Android view tree
on a ready lease. The ordinary control channel may stay open. An active touch,
media channel or conflicting automation returns 409. A focus change, unknown
foreground or missing hierarchy returns 503. Retry inspection after transitions.

The response contains application, screen, permission, network, visible_networks,
controls and redacted XML. Control IDs and parent IDs are snapshot-local strings.
Flags are Android string values, bounds are device pixels. Only allowlisted labels
survive. Editable and password labels are masked. Three or more distinct network
labels suggest a picker. Only one explicitly selected or checked network label
sets network. Neither field proves a connection. Use /state for radio state.

For local discovery use `docker compose -f compose.yaml -f compose.discovery.yaml`
for both startup and teardown with the normal guest manager running. Execute
`docker compose exec -T backend python -u -B console.py` after startup.
By default the override skips onboarding taps. Leave HEADLESS_NOTIFICATIONS=0 to inspect
the initial prompt. Open the private link locally and never share it. The
console defaults to PNG control only. To enable receive audio at startup, run
`docker compose exec -T -e HEADLESS_RX=1 backend python -u -B console.py`
with the same Compose files. Select Listen after sign-in. Mute or refresh
closes browser playback while the station continues draining Relay audio.
The authenticated GET `/rx` stream carries 320-byte Relay packets. The
peak shows absolute compressed sample values. Silence can be normal.
Listening does not renew the idle timer or request a browser microphone.
Control dpad now accepts BACK. Browser refresh keeps the guest. End session or
20 minutes without input or inspection releases the lease. Inspect manually
after each transition. Review fixtures before sharing. PNGs contain raw pixels.

### Guided onboarding (0.4.1)

GET `/screen` now returns an `actions` list. A client can request one
offered step with POST `/v1/sessions/{id}/onboarding` and a JSON body such
as `{"action":"select:echolink"}`. The console displays these choices
after Inspect screen. Discovery mode still leaves sign-in and permission,
licence and diagnostics decisions to the operator. Normal sessions retain
the creation options above. A QSO One microphone permission prompt after
sign-in can now return control to the client.

The English flow recognizes `defer_update`, `get_started`, `skip_mic_test`,
`select:<network>` on visible initial setup cards, `defer_registration`,
`continue_ptt_tip` and `skip_tour`. Network titles are extracted from
combined button descriptions only under the initial picker heading.
Skipping the microphone test leaves audio unverified. Deferring registration
does not verify saved credentials. Selecting a network can start its own
background login. These actions never request a station connection or PTT.

Each request reads fresh controls and rechecks focus. HTTP 202 means one tap
was attempted. Read /screen again after the transition. A missing, ambiguous
or previously attempted step returns 409. Never automatically retry a timed-out
tap. Each setup screen allows one attempt per lease. Use manual control if a
step remains visible. An open directory or tour does not establish radio readiness.

### Network navigation (0.4.2)

Open the desired dropdown manually and GET `/screen`. In the general
`network_picker` or `dmr_provider_picker`, use one returned action with
POST `/v1/sessions/{id}/navigation`, for example `{"action":"network:dmr"}`
or `{"action":"provider:tgif"}`. Selecting a provider can change the active
connection. The console sends these actions only on explicit button clicks.

The service checks the visible menu and unique enabled row again. A 202
reports an attempted tap only. Inspect the resulting screen to verify it.
A 409 means the step is unavailable. A menu is blocked after a tap until
GET /screen recognizes a network directory or DMR directory. Use manual
controls for other outcomes. No automated scrolling or master selection.

The provider sheet can show a radio dot while exposing no checked or selected
row. In that case provider is null. visible_providers lists recognized rows
only. DMR directory and dmr_add_talkgroup detection do not establish an
active connection. Only explicit TG or Talkgroup numeric button labels
populate visible_talkgroups. Bare numbers and editable values remain masked.

### Discovery scrolling (0.4.3)

Hover over the Android image and use the mouse wheel or trackpad. Each
wheel gesture sends one vertical swipe near the center of the guest.
Scroll down swipes upward to reveal lower rows. Scroll up reverses it.
The two scroll buttons send the same gestures. For a smaller scrollable
region, drag inside it. Short drags are ignored to avoid accidental taps.
After scrolling, wait for the display to settle and inspect again.
Run `node test_scroll.js` to exercise browser input handlers with a simulated DOM.

### BrandMeister master discovery (0.4.4)

Scroll the DMR provider sheet to Connection. The English connected view
is recognized as `dmr_connection` even after the Network heading scrolls
out of view. If offered, POST `{"action":"open_master_picker"}` to the
session's `/navigation` route to open the server list. Inspect again.
No master is selected by this operation. Changing servers can reconnect
the station. Talkgroup entry does not require this step.

On `brandmeister_master_picker`, provider describes the list being viewed.
`visible_masters` contains only recognized four-digit IDs with country codes
from visible buttons. Empty means no supported labels were found. No active
master or connection success is inferred. The account and configured master
labels stay masked. There is no master-switch action.

### BrandMeister My TGs (0.4.5)

The English My TGs directory has a search EditText. The adapter checks the
single field against its sibling network, provider, filter and add controls.
GET /state and /screen distinguish provider_status (on or off) from an
active talkgroup. Group, auto and private call are reported as call_type
when exactly one choice is selected. Null means unconfirmed.

Visible talkgroups now include distinct numeric IDs from nested Connect to
rows with a scan control. This includes partially visible rows. Their names,
search text and scan controls are not exported by the radio adapter. See 0.5.0 below for eligible row targets. Until a connected view can be verified,
connection remains unknown and talkgroup remains null on this directory.

### Verified group hangup (0.4.6)

The discovery override enables HEADLESS_HANGUP=1 independently of
HEADLESS_DMR. Inspect the active call and use Hang up TG when available.
The explicit POST `/v1/sessions/{id}/hangup` takes `{"talkgroup":268401}`.
It requires either flag, the current lease and the same automation lock as
disconnect. Ordinary pointer input still requires a current frame.

The English BrandMeister group panel takes precedence over My TGs behind
it. Both TG labels must agree with the Stop listening row. TX and RX meter
labels are not evidence of transmission. A unique enabled Disconnect control
and a verified active group are required for a tap. GET /screen reports
hangup_available for this UI match. Permissions are checked when posting.

Two matching observations precede one tap. Two consecutive returns to My TGs with the call panel gone confirm the call ended. Provider On can
persist. The response describes UI confirmation only. A later directory
read alone cannot prove that a call ended. On 409 or 504 inspect again
before taking any further action. Never automatically retry a hangup.

### Active row verification (0.4.7)

Radio and discovery reads allow 15 seconds for each UIAutomator dump.
Login keeps its original timeout. The action deadline is 90 seconds.
The operator must keep renewing the lease while a request is pending.

The active Stop listening row must contain the current numeric group.
If fewer than two TG header labels are available, the row must also belong
to the search directory and have a scan control. The foreground panel must
contain Recently heard, PTT and the associated TX control. Conflicting
TG labels, explicit transmission or disconnection in progress, and
ambiguous targets prevent a tap. The idle Listening caption is optional.

### Empty radio observations (0.4.8)

An empty UIAutomator result during radio observation gets one fresh read
within the existing deadline, including foreground checks. This never repeats
an input command. On a group mismatch inspect the current call and explicitly
request its ID only if that is the intended destination to disconnect.

### My TGs after hangup (0.4.9)

After one verified group hangup, two consecutive My TGs reads with
BrandMeister On, no active group and no call controls confirm the UI
transition. The old row may be offscreen. Its recent activity count and
highlight do not imply an active call. Reading the directory outside this
transition still reports unknown connection state. No extra tap is sent.

### Connect from BrandMeister My TGs (0.5.0)

Enable HEADLESS_DMR=1 for the backend. On the English DMR directory with
BrandMeister On, My TGs and Group selected, leave search empty and unfocused.
GET /state lists visible_talkgroups and the subset connectable_talkgroups.
The latter describes UI eligibility only. The API still requires the action flag.

POST /v1/sessions/{id}/connect with JSON
`{"network":"dmr","server":"brandmeister","talkgroup":268401}`.
The full row must be inside the scroll viewport and match the observed
three-child layout. The antenna is an inferred point in the Connect to row
beside the favourite icon. It has no separate accessibility node. Changing
layouts, clipped rows, overlapping controls and ambiguous IDs can block a tap.

Two matching reads precede one tap. Two observations of the requested call
panel confirm the UI transition. Provider On alone cannot confirm it. A
different active group stops the operation. On an uncertain result inspect
before any further input. Never auto-retry a connection request. No PTT,
provider change, search, scroll or talkgroup creation is performed.

### Confirmation after transient dump failures (0.5.1)

With the legacy reader, a single radio tap allows up to five reads within
the request deadline. Empty, malformed and node-less hierarchies consume
a read without confirming or contradicting the previous observation.
Two matching valid outcomes are still required. A valid intervening
directory interrupts connection confirmation. A different connected
group stops verification. A focus failure stops the request. If the
outcome remains unconfirmed, check GET /state before any further input.


## Experimental push-to-talk API (0.5.3)

The trusted gateway controls operator access. Enable `HEADLESS_PTT=1` on
the backend and request `{"audio":"relay","ptt":true}` at lease creation.
The station reports `experimental_ptt` in capabilities. The gateway must
authorize the operator and intended talkgroup. Use `"display":"off"` for
a headless client that has already arranged onboarding. Wait for
`audio_ready`. Keep the lease heartbeat and any open audio/control sockets
running. The regular `/audio` socket becomes receive-only for this lease.
Sending microphone data there ends the channel and lease.

Open the bearer-authenticated session WebSocket `/ptt?talkgroup=268401`
(or `Session.ptt(268401)`) once per gesture. No browser Origin is accepted
on the station API. The Discovery proxy keeps the bearer token server-side.
The endpoint checks the English BrandMeister listening panel, requested
active group, selected PTT mode and unique foreground TX button. Inspection
can take up to 43 seconds including one reread for an empty or malformed dump. During this operation conflicting input and
radio actions are blocked. No coordinates are supplied by the client.

1. Wait for `{"ready":"<nonce>","talkgroup":268401}`. Check the group.
   Require a fresh operator press within five seconds. Send
   `{"down":"<nonce>"}` only while held. Never queue a press during inspection.
2. On `{"capture":true}`, send live 320-byte Relay packets every 40 ms
   while held, including silence. The first packet proves capture is running
   and is discarded. Wait for `{"pressed":true}` before speaking.
3. On release immediately stop capture and send the literal text frame
   `up` even if still waiting for acknowledgement. Close on loss of control.
   Expect `{"result":"released"}` for an acknowledged UP. The socket closes.
   ADB acknowledgements do not establish that the radio transmitted or stopped.
4. Other results include `blocked`, `cancelled`, `timeout`, `interrupted`,
   `down_unconfirmed` and `release_unconfirmed`. On errors or missing
   acknowledgement inspect the radio directly. Never replay a press.

The server attempts UP on socket loss, bad packets, an 800 ms packet gap,
or the 30 second limit. An unconfirmed UP stops the lease. Closing only
the PTT socket normally leaves RX and the guest running. Deadlines initiate
release. Android command latency can delay it. These safeguards apply
to the PTT endpoint. Raw pointer access remains privileged.

For Discovery, enable both HEADLESS_PTT on the backend and HEADLESS_RX=1
on console.py. Enter the active group and choose **Prepare mic**. This
requests local microphone access and inspects the guest without pressing
TX. Cancel or wait for expiry for a non-transmitting check. **Hold to
transmit** is a live action. Playback mutes on press. Select Listen again
after release. Browser microphone permission and Android microphone
permission are separate.

## Guided Discovery startup (0.5.4)

Set HEADLESS_SETUP=1 in the Discovery Compose environment to run the
normal Android startup steps. The operator console accepts HEADLESS_LICENSED=1
only after licence confirmation and HEADLESS_PRIVATE=1 to exclude identity
from diagnostics (0 includes it). Omit either to answer in Android.
HEADLESS_NOTIFICATIONS=1 opts into the existing guest notification grant.
HEADLESS_SIGN_IN=1 uses an interactive terminal for hidden credential input
and the existing session login API. Leave it unset for manual sign-in.
Automated sign-in requires the exact supported login screen. Unexpected
prompts before login can end the session.

After startup the console calls Python Session.finish_setup(network="dmr").
The helper uses GET /screen and POST /onboarding. It defers updates, advances
welcome, pauses for microphone setup by default, selects the requested
initial network (DMR or EchoLink), defers registration, acknowledges the PTT
tip and skips the introductory tour. Selecting a network may use saved login
details. The helper stops at manual decisions, login, permission requests
and unknown screens. Use Resume setup after handling a prompt. Inspect the
screen before resuming after any error. No talkgroup is joined by this helper.

Prepare mic checks /state before requesting browser microphone access. The
PTT socket independently rechecks the Android panel. Android microphone
permission and browser permission remain separate operator decisions.

## Microphone setup (0.5.5)

Enable HEADLESS_MICROPHONE=1 on the backend to request Android RECORD_AUDIO
for QSO One at launch in the disposable guest. The default is off. Browser
microphone consent remains independent. This option enables the session's
POST /mic-test endpoint. Check the station microphone_test capability and
request audio="relay" when creating a session. Wait for audio_ready.

A trusted gateway can record before opening the station and call
`await session.finish_setup(network="dmr", recording=clip)` with a bytes
or bytearray object. The helper posts it only on microphone_setup. Dispose
of your copy afterwards. Without a clip the helper pauses on this screen.
Use skip_mic=True to request the app’s explicit microphone skip action.

POST /mic-test takes application/octet-stream with Content-Length 320000
and no content encoding. Supply exactly 1,000 consecutive 320-byte
Relay packets (40 seconds at 8 kHz, mono, signed logarithmic samples).
Use a 155-second client timeout and renew the lease concurrently. Never
log this request body, cache it or automatically retry it.

The station rechecks the wizard and bridge under the same lock as radio
control and PTT. It can tap Try again, play one clip up to twice while
the test remains visible and then request the enabled Continue action.
Do not control the guest separately during playback. Screen changes are
detected by polling and can take several seconds. The helper never keys
PTT. An upload is accepted for at most one attempt per lease. A response
includes frames sent and result. Only advanced means the network picker
was observed. For continue_requested inspect the next screen. Results
testing, retry, start and unknown do not establish success. Do not infer
success from either meter, the number of frames or elapsed time.

Discovery provides **Record 40 s and run test** after explicit Android
opt-in. Capture starts after local input is detected. Speak throughout.
The browser stops its local mic before uploading. The client and service
keep the recording in memory and clear their working buffers. They write
no recording file. This does not control Android app, browser or OS storage.

### Microphone diagnostics (0.5.6)

During POST /mic-test, poll the session Location for mic_test. The response
also includes a final progress object. Frames count packets sent to the
bridge, signalFrames counts packets with at least one absolute Relay
sample of 23 or more, mic counts bridge arrivals, scheduled counts frames
queued by Web Audio and peak is the maximum reported compressed magnitude.
When available, sourceEnergy is the change in outbound WebRTC audio source
energy scaled by 1e9. The tx delta counts outbound audio RTP packets,
including possible silence. These counters do not confirm Android capture.
Missing measurements are unknown. No gain, normalization or sample changes
are applied to the clip.

If the setup screen offers Start or Try again, the station feeds audio
for 600 ms before tapping and continues during input. If an already running
test expires while the clip plays, a newly observed Try again can be tapped
once provided no start action was already attempted. See the bounded
recovery below for a later failure. A new upload requires a new lease.

### Microphone completion (0.5.7)

The English microphone setup heading with a single enabled **Finish**
button offers `finish_mic_test` on `microphone_complete`. POST /mic-test
stops playback and rechecks the screen before tapping. A result of
`finish_requested` means the tap was requested. Read the next screen
to verify navigation. Session.finish_setup() and Discovery resume
onboarding automatically and can handle this screen without a new clip.
The action shares the once-per-lease guard with POST /onboarding.


### PTT preparation diagnostics (0.5.8)

A blocked WebSocket preparation includes a reason such as
`{"result":"blocked","reason":"not_listening"}`. Screen reasons are
missing_dump, focus_lost, panel_unverified, group_mismatch, hangup_unavailable,
ptt_mode_unselected, not_listening, tx_unverified, tx_disabled,
directory_unverified and control_overlap. Station reasons are lease_inactive,
audio_unavailable, bridge_offline and input_busy. A valid but rejected
screen stops immediately. Only an unusable hierarchy gets a second read.
No input or microphone packets are sent during preparation.

### Display-off API acceptance run (0.5.9)

A trusted gateway can call the coroutine below with a mutable 320000-byte
Relay recording, explicit licence confirmation and the operator's diagnostics
choice. The runner consumes and clears the buffer. Use a disposable station
with HEADLESS_DMR, HEADLESS_SETUP, HEADLESS_MICROPHONE, HEADLESS_NOTIFICATIONS
and HEADLESS_PTT set to 1. Keep the bearer token on the gateway.

```python
from lifecycle import exercise

sample = await exercise(base, token, login=[email, password],
                        licensed=licensed, private=exclude_identifiers,
                        recording=clip, group=268401)
```

1. Check GET /v1/station, allocate a display-off Relay session and renew
   the lease through boot and sign-in. Wait for the audio bridge.
2. Use /screen, /onboarding and /mic-test for known setup steps. The test
   recording goes only to setup. Stop on unresolved prompts.
3. Require a visible connectable BrandMeister group in /state. Use /connect
   once and check /state again. The operator must already have DMR configured.
4. Read at least 50 Relay packets from /audio. Silence is valid. A nonzero
   sample does not establish intelligible speech. Check the /ptt readiness
   nonce for this group, then send `{"cancel":true}` and require cancellation.
   The runner never sends down or live microphone frames.
5. After confirmed connection, try /hangup with the expected talkgroup even
   on RX or PTT failure. Verify the directory with provider still on. Close
   audio, release the session and check station availability on success.
   An uncertain change must be investigated before repeating a run.

The WSL launcher runs capture_wsl.py as the operator with a private pipe
into lifecycle.py in the backend. It requires WSLg and parec from
pulseaudio-utils. The first line is a JSON object with login, licensed
and private. Exactly 40 s of 8 kHz mono signed Relay bytes follow, then
EOF. No file, gain adjustment, Discovery UI or physical device is needed.
Do not redirect the capture to disk or log its output.

### Microphone conflict diagnostics (0.5.10)

A 409 from /mic-test includes X-Mic-Conflict. Values distinguish station_busy,
already_attempted, screen_changed, controls_unrecognized, bridge_unavailable,
station_interrupted and conflict. X-Mic-Frames, when present, counts 40 ms
packets sent to the bridge. It does not confirm Android heard those packets.
The client reports only known codes and numeric counts. Never retry a POST
automatically. Before playback, the station can re-read the same ambiguous
microphone wizard up to three more times. It sends no input during that wait.
If the initial network picker has already appeared, setup continues without
sending the recording.

### Android calibration observations (0.5.11)

The WSL recorder waits up to ten seconds for input above the existing
signal threshold before collecting 40 seconds. No gain changes are applied.
Within the original 80-second playback budget, the station may tap Try again
one additional time after observing the test in progress, at least ten
seconds since its first tap, two matching retry targets, sufficient scheduled
and nonquiet frames, and at least 32 seconds of playback budget remaining.
This never repeats the upload. The API reports starts and retryAtFrame.

HEADLESS_MIC_PROBE=1 enables optional Android checks during calibration.
The station processes raw display samples in memory and checks Android
recording status for QSO One. No pixels or recording configuration text
are returned. meterMaxPct and meterSamples describe the recognized bar
at 720x1348. Missing samples indicate an unknown reading. Zero means no
green progress was seen at the sampled times. androidRecorder reports
the last recognized state or unknown. An unsilenced recorder does not prove
that samples have reached the application. Neither observation authorizes
an input action. The service defaults to probe off.

### Prewarming and login latency (0.6.0)

Set HEADLESS_PREWARM=1 in the host manager environment to keep one clean
Android instance on standby. The manager adopts in-progress boots and
revalidates completed ones. A guest that received a lease is discarded
on release. Its replacement boots in the background. Standby uses VM
resources even when idle. HEADLESS_PREWARM=once stops replenishment after
the first lease and is intended for the one-session WSL benchmark.
The default remains cold startup.

Use deferred sign-in to overlap operator input with Android preparation.
After the operator confirms licence and diagnostics choices, allocate an
exclusive session with display off and defer_login true. Do not send login
at creation. Keep heartbeats running. The session remains starting while
login_ready is true. POST /v1/sessions/{id}/login with the usual login array
in a JSON object within 300 seconds. A 202 acknowledges submission only.
An early or duplicate request gets 409. Never automatically resubmit.
The server verifies the form and focus again before typing. No credentials
are supplied to the idle manager.

```python
async with station(base, token, licensed=licensed, private=private,
                   display="off", audio="relay", defer_login=True) as session:
    await session.wait_login()
    await session.login([email, password])
    status = await session.ready()
    # Wait for audio_ready and finish setup within this same lease.
```

With HEADLESS_SETUP=1 and microphone permission enabled, call
session.finish_setup(recording=clip, fast=True) after the bridge is ready.
POST /onboarding with {"next":"dmr"} or {"next":"echolink"} makes one
fresh screen inspection under the station guard (plus the delayed tour checks described below) and applies at most one
known setup action. It returns 202 for a tap or 200 for a stopping point.
By default it pauses at microphone calibration. It cannot submit credentials, accept licence
terms, set diagnostics, connect a group or trigger PTT. The action-based
onboarding endpoint remains available. Do not retry an uncertain POST.

Session timings are cumulative seconds from allocation. guest_s marks
handoff, form_s the verified sign-in screen, submit_s the start of sign-in
automation and ready_s the end of preparation. Subtract submit_s from
ready_s to measure sign-in automation. The CLI reports elapsed_s separately
from runner startup. That clock excludes image builds and prior standby time.

### Client-owned calibration and faster sign-in (0.6.1)

A trusted client may reuse a previous calibration clip. Keep the recording
under the authenticated operator and input device pair, with explicit consent.
Use a new recording when the microphone or capture settings change. Keep a
way to delete or replace the clip. Verify the pair before every upload and
avoid falling back to another device or account. The station has no recording
library and does not receive a storage key, file path or device identifier.

For a ready session with Relay audio, use the same calibration request for
a saved clip as for a fresh recording. In this example the caller supplies
an authorized store and a verified input device identifier.

```python
clip = bytearray(await store.read(operator_id, input_device_id))
try:
    result = await session.finish_setup(recording=clip, fast=True)
finally:
    clip[:] = bytes(len(clip))
```

The client must supply exactly 40 seconds of Relay audio. POST /mic-test
accepts those bytes only during the wizard. Never stream a calibration file
to /ptt or /audio. The WSL capture helper can also convert mono 8 kHz 16-bit
PCM WAV to Relay without adjusting gain. Its optional --record path saves
only after confirmation and refuses to overwrite a file. Use a private local
directory. HEADLESS_CLIP selects one explicit client file for the WSL test.
Without it, the existing capture remains memory-only. The frame count is
a crude signal indicator and does not establish intelligibility.

The optional reader covers the full station lifecycle as of 0.8.0. Build it before building the backend with
`bash build-reader.sh`
and set HEADLESS_FAST_READER=1 for the backend. The WSL launcher handles this
automatically. The helper uses a private ADB pipe to return one fresh view
tree per request. It opens no listener and cannot issue taps. Password text
is omitted. A failed read closes the pipe and falls back to UIAutomator.
The pipe stays open through the session. Ordinary screen checks remain
in force for calibration, connection, hangup and PTT.

The 0.6.2 launcher checks the reader build before allocating a guest.
It uses docker create and docker cp with a stopped container so the legacy
builder can export the DEX without Buildx. Run the launcher in reader mode
for the build check alone. A failed build stops the benchmark. Set
HEADLESS_FAST_READER=0 explicitly for a baseline run. Check timings.reader_enabled,
fast_reads and reader_fallback. On runtime failure, reader_failure_stage indicates
the last stage reached and legacy_reads counts subsequent fallback inspections.
Measure form_s minus guest_s and ready_s minus submit_s separately.
Compare repeat runs on the same station and with the same clip.

### Setup benchmark (0.6.3)

The launcher’s setup mode ends at the verified sign-in screen. It still
requires a disposable guest and explicit licence and diagnostics choices.
It disables microphone permission, DMR and PTT, requests no audio, and
releases the lease without requesting credentials. The Setup benchmark
record reports setup_s from guest handoff to form readiness.

The reader uses raw stdin and stdout descriptors. A transient cache,
missing root, unexpected package or incomplete child read can trigger up
to four additional inspections within the read timeout. No input is repeated.
Only complete QSO One trees are accepted. Check reader_rechecks, fast_reads,
legacy_reads and reader_fallback. If the reader falls back, reader_failure_stage
locates the last operation, and reader_error distinguishes timeout, EOF,
I/O and invalid responses. No exception messages or screen contents are logged.

### Optional local login for the WSL test client

Run the launcher as your normal WSL user with save-login to enter or
replace one QSO One login. Use login-status to test retrieval without
printing either field, and forget-login to delete the local file.
These commands require no Docker, Android guest or QSO One network login.
They fetch the pinned source on first use. Never put credentials on the
command line. Saving verifies local encryption and decryption only.

The client uses Windows PowerShell through WSL interoperability and
Windows DPAPI CurrentUser. The encrypted pair lives in
~/.config/qso-one-headless/login.dpapi inside WSL, separate from recordings
and source. Programs running under the same Windows identity with access
to that file can decrypt it. Use a private account. The launcher passes the
decrypted pair through its existing private session input only for test
and warm, after the operator authorizes the run. A selected HEADLESS_CLIP is used
without another Enter prompt. Live capture still waits for Enter. Setup stops at the login
screen. With no saved login, hidden prompts work as before. No plaintext
storage fallback is provided. Deleting the local file does not change the
account password or revoke an active session.

## Persistent standby (0.7.1)

Keep the backend and manager running. HEADLESS_PREWARM=1 also allows the
manager to boot a bare Android guest independently of application setup.

1. PUT /v1/standby with an empty JSON object. No operator data is accepted.
   The service opens QSO One, handles the welcome screen and waits at
   the unanswered amateur radio licence question. It checks the screen
   every minute. This replaces the 0.7.0 PUT payload.
2. Poll GET /v1/station for standby.state equal to ready. The standby
   timings guest_s and prompt_s cover boot and arrival at that question.
   No credentials, operator choices, microphone grant or media are needed.
3. At session startup, obtain licence confirmation and the operator's
   diagnostics preference. POST /v1/sessions with
   `{"display":"off","licensed":true,"private":true,"defer_login":true}`.
   Set private to false only to include callsign and account in diagnostics.
   Add audio and ptt as appropriate. Early or competing claims return 409.
4. Start heartbeats. For a prewarmed claim, handoff_s measures the fresh
   licence screen check. The guest then applies this session's choices.
   Wait for login_ready before submitting credentials. Session form_s
   includes these steps and excludes idle time and prewarming. The 300 s
   sign-in window starts when the verified form is available.
5. DELETE the session to release it. The guest is discarded and a fresh
   one prepares automatically. No operator answers, login or radio actions
   are replayed. A failed preparation retries after 10 seconds. Inspect
   standby.last_failure for the stage and exception class.
6. DELETE /v1/standby to disable replenishment and release an idle guest.
   A claimed session remains active until released or expired. A separately
   configured Android manager may still preboot a bare guest. Enable
   application standby again after restarting the backend.

### Calibration diagnostics (0.7.2)

On a mic-test error, read the session's mic_test object before release.
For a failed Android inspection, failure and failedPhase identify the
category and phase. missingReads counts missing UI trees. The API retries
only the affected read up to twice, with new foreground checks. Focus loss
interrupts the test. Do not retry the POST automatically. Bridge frame
counts describe audio delivery to the bridge. They cannot establish that
Android heard the clip. Check meterMaxPct when meter samples are available.

### Optional microphone skip (0.7.3)

Use `await session.finish_setup(network="dmr", fast=True, skip_mic=True)`
without a recording, or send `{"next":"dmr","skip_mic":true}` to the session
onboarding endpoint for each step. The service taps “Continue without a
microphone” once when the wizard exposes the enabled button. If that
control is missing, the fast client allows up to 35 additional wizard
observations with a 35-second polling budget before returning the observed
screen. A pending observation may finish after that budget. It does not submit audio.

The WSL quick mode retains Android microphone permission and the audio
bridge for the PTT readiness check. It ignores HEADLESS_CLIP and skips
local capture. A successful preflight cannot establish that QSO One sends
microphone audio after skipping. Use persistent mode for calibration.

### Session-wide Android reader (0.8.0)

Build the DEX with `bash build-reader.sh` before the backend image build
and set `HEADLESS_FAST_READER=1`. The WSL launcher does both by default.
The HTTP and WebSocket protocols are unchanged. Each lease owns one
private pipe from initial setup through release. A claimed standby keeps
the pipe and resets its read counters. A new guest gets a new reader.

Each request for a UI tree clears the Android accessibility cache and
walks the current window. No coordinates or snapshots are cached across
requests. The existing focus checks, session guard, talkgroup checks,
single tap and two confirmation reads remain in place. Fast connection
and hangup verification can observe a slow transition beyond the first
five checks, up to 25 checks within the action deadline. Additional reads
stop after a 12-second polling budget or on fallback. No tap is retried.
A broken or cancelled frame disables that pipe for the remaining lease.
The next read uses UIAutomator. Cancellation does not retry the operation.

GET the session and inspect `timings`. With the reader enabled, fast_reads
and legacy_reads are cumulative since allocation. Completed operations
add counters such as onboarding_fast_reads, connect_fast_reads,
state_fast_reads, ptt_fast_reads and hangup_fast_reads. A corresponding
legacy_reads suffix indicates fallback. Zero per-operation totals are
omitted. The WSL lifecycle prints a Reader summary before release when
status is available. These counts describe UI reads, not RX/TX packets.
Audio streaming, focus verification, taps and PTT release still use
their own transports. For a comparison run, set HEADLESS_FAST_READER=0.

### Directory stabilization and diagnostics (0.8.1)

After the hardware PTT tip, fast DMR onboarding watches the first directory
for a delayed introductory tour. Up to six additional inspections start
within a three-second polling window. Only a recognized Skip control on
the expected tour can be used, once per lease. GET /state can also report
screen_tour. The lifecycle client handles that case before connecting
through POST /onboarding with `{"action":"skip_tour"}`. The server
rechecks the screen before input. A tour that arrives during POST /connect
blocks the connection. Do not retry the connection automatically.

In 0.8.1 through 0.8.8, fast connection preflight separates its first pair of observations by
250 ms. If unrelated directory rows change while the provider, group mode
and requested target stay valid and its coordinates remain identical,
the backend can make up to three further observations at 350 ms intervals.
Two matching consecutive observations are required before one tap. Moving
targets, changed modes, overlays and lost focus still stop the action.

Radio HTTP 409 responses expose X-Radio-Conflict. The CLI reports a fixed
reason such as station_busy, screen_changed, tour_visible, target_moved,
directory_unstable, provider_off, group_mode_required, group_not_visible or
antenna_unavailable. No raw screen text or credentials are included.

The optional Python finish_setup(on_step=...) callback receives step and
duration_s. Durations include the wait and inspections since the previous
step. The separate late_skip_tour entry measures just that request. The
session timings include tour_checks and connect_rechecks when used.

## Standby verification (0.8.2)

Standby waits up to 48 seconds for the licence screen. A slow welcome
screen can use that window even with the fast reader. Welcome and update
actions are each attempted at most once. The initial confirmation allows
up to five extra reads within 25 seconds on the same guest. The standby
timings report licence_rechecks when used. Loss of focus during verification
still stops preparation. Claiming a guest requires a fresh check and the
operator's licence and diagnostics choices.

For unclaimed guests, standby.last_failure includes timings, welcome_attempted
and update_attempted. Screen and focus errors can include a fixed reason
such as missing_tree, licence_controls_unavailable or permission_prompt.

## Initial network picker (0.8.3)

When the picker appears before the requested network button is usable,
automatic onboarding with the fast reader schedules up to eight extra
observations within five seconds. A read already in progress can finish
later. A ready button incurs no extra wait. A screen change ends the
check. Only one selection is attempted per lease.

If the choice remains unavailable, the response includes picker_rechecks
and picker_status (missing, ambiguous, unavailable or invalid_bounds).
The reader summary also records ready when the target passes inspection.

## Quick standby and reader recovery (0.8.5)

Quick sessions use the normal early microphone grant. Remove the experimental
0.8.4 defer_mic option from POST /v1/sessions. Continue using skip_mic=true
with automatic onboarding. The wizard can now present its explicit
"Continue without a microphone" button alongside a known start or continue
button. The skip path never presses those other buttons. If the skip remains
unavailable, the normal wait still applies. The reader summary reports
mic_skip_observations by fixed category without recording labels or audio.

During transitions the fast client requests the next guarded onboarding
step directly. Each screen can still trigger only one action. Connection and
hangup still require fresh checks before and after the tap.

After a snapshot or frame timeout the reader retires the pipe and requests
a fresh hierarchy on a new pipe. It allows one restart per read and up to
two per standby or claimed session. A second consecutive timeout falls back
to legacy reads. A cancellation or invalid frame never triggers recovery.
The timings report reader_timeouts, reader_restarts and reader_recoveries
when applicable. No input is repeated during recovery.

The lifecycle client measures ready_to_connected_s from station audio
readiness through independent verification of the active group. under_30s
indicates whether the unrounded interval was below 30 seconds. Warmup,
sign-in, RX sampling, PTT readiness and hangup are outside this interval.

## Standby screen transitions (0.8.6)

The welcome and update buttons must match on two consecutive reads before
a tap. Each is still attempted at most once. After eight seconds without
progress the fast reader can reopen its accessibility connection once on
the same guest. This does not reset the standby deadline or prior actions.

standby_screens counts fixed screen categories in standby timings. If the
deadline interrupts the last read, last_failure.reason retains the last
observed screen category when possible. standby_reader_refresh indicates
that the manager closed the previous reader for a fresh observation.

## Microphone skip confirmation (0.8.7)

With explicit skip enabled, the microphone wizard accepts a single
unambiguous skip button, including Skip, Skip for now, Skip microphone
test or Skip calibration. Cancel and Back are never treated as skip.

If the final focus check times out, the API reads the wizard again and
requires the same target and a successful focus check before sending input.
If the tap acknowledgement is lost, the API only observes the foreground
for the initial network picker. The action stays consumed even on failure.

The reader summary includes mic_skip_phase and, when available,
mic_other_controls. The latter counts fixed control categories without
exporting arbitrary button labels.

## Optional microphone skip timing experiment (0.8.8)

Ordinary quick sessions still wait for an explicit skip. With guest
microphone support enabled, a client may instead opt into this experiment
on POST /v1/sessions/{id}/onboarding.

    {"next":"dmr","skip_mic":true,"start_mic":true}

If Skip is already available, it takes priority. If the only button in the
verified microphone wizard is Start, the API presses it once. QSO One can
then listen to the guest microphone. The quick client sends no audio or
calibration clip and never keys PTT. Continue the same onboarding requests
to check for an explicit skip. The client reports start_to_skip_s from
Start acknowledgement to Skip acknowledgement. It stops if Skip never
appears. Use the existing ready_to_connected_s to compare total latency.


## Gateway release candidate (0.9.0)

See [HAMNET.md](HAMNET.md) for the end-to-end gateway contract.
GET /v1/station includes api_version v1. The optional boolean
require_standby on session creation prevents a cold boot if standby
has been disabled between a readiness check and the claim.

The following supersedes the moving-target rule from 0.8.1. On a
verified BrandMeister group directory, the fast reader discards old
coordinates when a unique target moves. It requires three consecutive
matching directory observations after movement. Up to six extra reads
are allowed within eight seconds after the initial pair. Unrelated row
changes alone retain the three-recheck limit. A missing or ambiguous
target, overlay, provider change, call type change, failed focus check
or loss of the fast reader during stabilization prevents the tap.

The timings counters connect_moves and connect_settled record movement
and successful stabilization. If the tap acknowledgement is lost, the
backend can still verify the outcome from two fresh observations. It
never repeats the tap. radio_ack_lost records this path when the reader
is enabled. A 504 is unconfirmed and must not trigger automatic replay.

## Streamed standby handoff (0.9.3)

When GET /v1/station reports streamed_standby and standby.state ready,
an authorized gateway may POST /v1/sessions with require_standby true,
an explicit licensed true and private boolean, audio "relay" and display
"balanced", "png", "economy", "fast" or "turbo". Omit ptt and defer_login.
Use the normal /control and duplex /audio channels after ready. Leave
login absent for manual sign-in on the streamed screen. Only provide a
login pair after explicit operator authorization. The guest is the same
one that waited at the licence prompt. No network or talkgroup is selected.

With HEADLESS_PREWARM=1 the API enables and maintains standby at startup.
It waits for the manager socket independently of HTTP traffic. A gateway
only reads readiness. DELETE /v1/standby pauses it until PUT or restart.

## Experimental main network routes

Set HEADLESS_NETWORKS=1 alongside the normal standby, setup, audio and PTT
settings in staging. DMR also requires HEADLESS_DMR=1. Read network_api and
radio_routes from GET /v1/station. A route advertises an automation handler,
not proof of account setup or live validation. See [NETWORKS.md](NETWORKS.md).

After login and onboarding, POST JSON to /v1/sessions/{id}/radio/select with
`{"network":"m17"}`. For connect, state and hangup under the same prefix,
send `{"network":"m17","destination":"M17-TEST A"}` using an actual visible
destination. All destinations are strings. Successful responses echo the
network and connection plus the destination for calls. A 409 reports a
conflict in X-Radio-Conflict. Treat 504 as an unknown outcome. Never replay a
tap after a timeout. Release the session on failure.

The packaged SDK exposes serve_network with network, destination, credentials,
licensed, private and handler keyword arguments. NetworkCall provides route,
state(), receive() and ptt(). For non-DMR, /ptt?route=current requires the
current verified route. Match both network and destination in the ready
response before using the existing gesture protocol. DMR retains the
talkgroup parameter and integer ready response.
