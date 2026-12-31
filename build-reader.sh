#!/usr/bin/env bash
# Build the one-file reader image and extract it without starting a container.
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d ./reader/.build-XXXXXXXX)
cid=
cleanup() {
    if [[ -n $cid ]]; then docker rm -v "$cid" >/dev/null || echo "Check reader build container $cid" >&2; fi
    rm -rf -- "$tmp"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
docker build --iidfile "$tmp/image" -f Dockerfile.reader .
image=$(cat "$tmp/image")
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Invalid reader image ID" >&2; exit 1; }
cid=$(docker create --network none "$image" /never-started)
[[ $cid =~ ^[0-9a-f]{64}$ ]] || { cid=; echo "Invalid container ID" >&2; exit 1; }
docker cp "$cid:/classes.dex" - | tar -xOf - > "$tmp/classes.dex"
python3 -I -B - "$tmp/classes.dex" <<'PY'
import pathlib, sys
dex = pathlib.Path(sys.argv[1]).read_bytes()
if not (112 <= len(dex) <= 65536 and dex.startswith(b"dex\n")
        and int.from_bytes(dex[32:36], "little") == len(dex) and b"LSetupReader;" in dex):
    sys.exit("Invalid SetupReader DEX")
print("Setup reader build verified,", len(dex), "bytes")
PY
chmod 0644 "$tmp/classes.dex"
mv -f "$tmp/classes.dex" reader/classes.dex
