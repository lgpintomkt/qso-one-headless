# Main network acceptance tests

Use a separate WSL checkout of feat/voip-gateway. These are experimental
accessibility selectors. They assume the English QSO One interface, an
already configured account and an exact, visible destination. The tests
never save screenshots, request a microphone recording or send a PTT press.
A full run joins real calls. Use only destinations you are authorized to join.

## Before the maintenance window

Use the same WSL Docker host, clean hamnet-relay-clean:wsl image, KVM,
vhost devices and APK as the existing station. Read test-networks.sh before
running it with sudo. It builds the reader and the backend in Docker.
No host pip installation is required. The staging project shares port 8787,
the guest socket, guest name and virtualization resources with production.
Stop Relay and Headless using the station's normal shutdown procedure first.
Do not run the old pinned production launcher at the same time.

## Run inside the staging checkout

Adjust the APK location if necessary.

```bash
export HEADLESS_APK="$HOME/hamnet-station/qsoone.apk"
WINDOW_READY=yes bash test-networks.sh --directories
```

This checks login, onboarding and the directory on each of ten fresh guests.
Allow several minutes per guest. To run full checks instead, use the following
command. Enter an actual visible number or name for each network when asked.

```bash
WINDOW_READY=yes bash test-networks.sh
```

To test just selected networks, repeat --network as needed.

```bash
WINDOW_READY=yes bash test-networks.sh --network dmr --network echolink
WINDOW_READY=yes bash test-networks.sh --network "iax direct"
```

Default order is dmr, echolink, allstarlink, ysf, d-star, m17, p25, nxdn,
iax direct and beacon. IRLP is optional via --network irlp when present.
Use a BrandMeister group for DMR, node numbers for AllStarLink and IRLP,
an EchoLink number or name, numeric talkgroups for P25 and NXDN, reflector
labels including modules for D-STAR and M17, room labels for YSF and Beacon,
and a saved profile name for IAX Direct. Do not enter SIP credentials as a
destination. No provider changes, searches or automatic registrations occur.

The runner asks for login once in memory for the selected sessions. Each
full pass requires confirmed network and destination, 50 valid RX packets,
a matching PTT readiness response cancelled without pressing, confirmed
hangup and lease release. Silence is valid on idle channels. Nonzero samples
alone cannot verify speech quality. Directory passes do not certify calls.
Missing setup, mismatched labels and unavailable routes fail the test.
A startup, login or release failure stops the batch. The JSON summary marks
unattempted networks NOT_RUN. Any incomplete matrix exits nonzero.

The launcher tears down its staging containers on exit. Verify cleanup
before manually restarting production. Share only the final JSON results.

## Switch networks without restarting

Run `WINDOW_READY=yes bash test-networks.sh --switch --network echolink`
for DMR to EchoLink and back. Omit --network to visit every main directory
and return to DMR. This uses one login and checks the session ID at every
stop. Only directory navigation occurs. The first unverified transition
stops the run. The summary records planned, visited and pending networks.

For calls, pass an async next_route(current_network) callback to serve_network.
After the media handler returns and hangup is confirmed, return a pair of
network and destination strings, or None to end. Keep the audio socket open.
Use via_dmr=True for initial DMR onboarding regardless of the first destination.

If a menu tap leaves the same selector unchanged across four fresh reads,
the fast reader can request one Android accessibility click on that selector.
The private N command takes no coordinates or label input. It requires a
unique visible, enabled QSO One switch with unchanged bounds and label.
The trace reports accessibility_accepted when Android accepts the request.
The test still requires the picker and destination directory to be observed.
This action cannot select a destination, start a call or press PTT.
