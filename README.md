# QSO One Headless

QSO One Headless is a self-hosted project for running a QSO One digital voice station on Linux and controlling it through an API.

**Status** — Experimental. The first implementation provides an exclusive,
disposable Android session, onboarding and optional sign-in automation,
PNG and adaptive JPEG display, input controls, direct WebRTC signaling and an audio bridge. It requires a
separately prepared Cuttlefish image. Receive audio has been heard in Discovery on a WSL Cuttlefish guest.
Live transmit validation is pending.

## How it works

Headless runs the QSO One Android app in a virtual device using Cuttlefish. It automates startup and exposes the station through a private API. The state API reports recognized screens without returning raw UI text.
An experimental adapter can select a visible BrandMeister talkgroup or
disconnect on matching English screens. It is disabled by default.
The optional [push-to-talk WebSocket](API.md#experimental-push-to-talk-api-053)
accepts a group-bound press and live Relay microphone packets. It defaults
to disabled. Discovery provides a small test client for this same API.

Clients can request screen frames and send touch and keyboard input.

## HAMNET Relay integration

See [the v1 gateway guide](HAMNET.md) for the 0.9.0 headless DMR client,
standby claims, RX, PTT and disconnect handling.

[HAMNET Relay](https://github.com/lgpintomkt/hamnet-relay) is the first integration target. Headless manages the Android device, QSO One sessions and audio. Relay handles operator access and the browser interface.

Other clients, including custom radio terminals, can use the Headless API directly.

QSO One is proprietary and distributed separately.

## Run a station

Use a dedicated Linux host with Python 3.11+, Docker Compose v2, KVM
and TUN. Supply a trusted, clean local Docker image with QSO One installed
and signed out. See [station requirements and API](API.md) before starting.

```bash
export HEADLESS_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
export ANDROID_IMAGE=station-clean:v1
export CVD_ID=cvd_1-1-1
sudo --preserve-env=HEADLESS_TOKEN,ANDROID_IMAGE,CVD_ID bash start.sh
```

Keep the manager running. From a second shell with the same token,
run the standalone checks. The health check does not allocate a guest.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python check_station.py health
python check_station.py display
python check_station.py audio
python check_station.py full --profile balanced
```

Each check after health creates a fresh guest and releases its lease.
The full check waits for incoming PCM and a display frame. Check the
reported frame format for JPEG or PNG fallback. Silent packets can be
normal on an idle station. These checks do not send microphone audio,
select a talkgroup or press PTT. See [the API guide](API.md#standalone-checks)
for diagnostics and the limits of these checks.

For shutdown, stop the foreground manager with Ctrl+C and run the
following in the original shell.

```bash
sudo python3 guest_manager.py --cleanup
sudo --preserve-env=HEADLESS_TOKEN docker compose down
```

## Development

With the Python dependencies installed, run `python -m unittest -v`.
Tests use simulated peers and require no Android image or radio account.
See [client.py](client.py) for the async client and
[relay_adapter.py](relay_adapter.py) for the local Relay integration.

## License

[AGPL-3.0-only](LICENSE). See [NOTICE](NOTICE) for HAMNET Relay attribution.

## Faster startup

For a dedicated station, export HEADLESS_PREWARM=1 and include
HEADLESS_PREWARM in the manager's sudo environment allowlist. This keeps
one disposable VM warm between sessions. For the API sequence and latency
measurements see [prewarming and deferred login](API.md#prewarming-and-login-latency-060).
