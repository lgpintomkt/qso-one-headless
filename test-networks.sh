#!/usr/bin/env bash
# Run only from a reviewed staging checkout during a maintenance window.
set -euo pipefail
cd "$(dirname "$0")"
fail() { echo "STOP: $*" >&2; exit 1; }
[[ -t 0 && ${WINDOW_READY:-} == yes ]] || fail "Stop production and confirm WINDOW_READY=yes in a terminal."
: "${HEADLESS_APK:?Set HEADLESS_APK}"
apk=$(realpath "$HEADLESS_APK")
[[ -f $apk && $apk != *,* ]] || fail "Invalid APK"
if (( EUID )); then
    exec sudo env WINDOW_READY=yes HEADLESS_APK="$apk" bash ./test-networks.sh "$@"
fi
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock COMPOSE_FILE=compose.yaml COMPOSE_PROJECT_NAME=qso-network-test
exec 8>/run/qso-network-test.lock
flock -n 8 || fail "Staging already running"
names=$(docker ps -a --format '{{.Names}} {{.Label "com.docker.compose.project"}}')
if grep -Eq '^(hamnet-relay-disposable|relay-android|relay-pwa-|qso-one-headless-disposable)| (relay-pwa|qso-one-headless|relay-headless-preview|qso-network-test)$' <<<"$names" ||
   pgrep -f '(^|[ /])guest_manager[.]py( |$)' >/dev/null || [[ -S /run/qso-one-headless/guest.sock ]]; then
    fail "Existing Relay or Headless resources. Inspect first."
fi
for dev in kvm net/tun vhost-net vhost-vsock; do [[ -c /dev/$dev ]] || fail "Missing /dev/$dev"; done
ANDROID_IMAGE=$(docker image inspect --format '{{.Id}}' hamnet-relay-clean:wsl)
HEADLESS_TOKEN=$(python3 -I -c 'import secrets;print(secrets.token_hex(32))')
export ANDROID_IMAGE HEADLESS_TOKEN HEADLESS_APK="$apk" CVD_ID=cvd_1-1-1
export HEADLESS_NETWORKS=1 HEADLESS_DMR=1 HEADLESS_PREWARM=1 HEADLESS_FAST_READER=1
export HEADLESS_SETUP=1 HEADLESS_MICROPHONE=1 HEADLESS_NOTIFICATIONS=1 HEADLESS_PTT=1
export HEADLESS_BOOT_SECONDS=420 HEADLESS_MIC_PROBE=0
bash build-reader.sh
install -d -m 0755 /run/qso-one-headless
manager=
cleanup() {
    local rc=$?
    trap - EXIT
    trap '' INT TERM
    if [[ -n $manager ]]; then
        kill -TERM "$manager" 2>/dev/null || true
        wait "$manager" || true
    fi
    docker compose down || rc=1
    remaining=$(docker ps -aq --filter 'name=^/qso-one-headless-disposable$')
    [[ -z $remaining ]] || fail "Guest remains. Inspect before restarting production."
    echo "Staging stopped. Production has not been restarted."
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
docker compose up -d --build --wait --wait-timeout 120
python3 -I -B guest_manager.py &
manager=$!
for i in {1..30}; do
    kill -0 "$manager"
    [[ -S /run/qso-one-headless/guest.sock ]] && break
    sleep 1
done
[[ -S /run/qso-one-headless/guest.sock ]] || fail "No guest manager"
docker compose exec backend python -B check_networks.py "$@"
