# QSO One Headless

QSO One Headless is a self-hosted project for running a QSO One digital voice station on Linux and controlling it through an API.

**Status** — Experimental. The first implementation provides an exclusive,
disposable Android session, onboarding and optional sign-in automation,
PNG and adaptive JPEG display, input controls, direct WebRTC signaling and an audio bridge. It requires a
separately prepared Cuttlefish image. Live Android and audio validation
is still pending.

## How it works

Headless runs the QSO One Android app in a virtual device using Cuttlefish. It automates startup and exposes the station through a private API. Selecting talkgroups and using push-to-talk (PTT) still require the app interface. Screenless radio commands are planned.

Clients can request screen frames and send touch and keyboard input.

## HAMNET Relay integration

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
run the following to boot one guest, request a frame and release it.

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python client.py
```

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

The [HAMNET Relay gateway](https://github.com/lgpintomkt/hamnet-relay/blob/feat/mvp/HEADLESS.md)
chooses whether to start a local station or use an existing server. Both use
this API. For low-bandwidth clients, request a display profile and Relay
audio. An audio gateway can request 8 kHz PCM without receiving images.
