"""Interactive staging acceptance matrix. No microphone or PTT press."""
import argparse
import asyncio
from getpass import getpass
import json
import os
import sys
import time

from aiohttp import ClientResponseError
from check_station import overview
from lifecycle import RadioFailure
from network_client import serve_network
from routes import KINDS, Route

BASE = "http://127.0.0.1:8787"
MAIN = tuple(n for n in KINDS if n != "irlp")


async def verify(call, report, stage):
    route = call.route
    stage("state")
    if await call.state() != {**route.payload(), "connection": "connected"}:
        raise RadioFailure("WRONG_DESTINATION", "state")
    stage("rx")
    report.update(packets=0, nonzero=False)
    async with asyncio.timeout(15):
        for _ in range(50):
            packet = await call.receive()
            if len(packet) != 320:
                raise RadioFailure("INVALID_AUDIO", "rx")
            report["packets"] += 1
            report["nonzero"] |= any(packet)
    stage("ptt_preflight")
    async with call.ptt() as ws:
        ready = await ws.receive_json(timeout=47)
        expected = ({"talkgroup": int(route.destination)} if route.network == "dmr"
                    else route.payload())
        if not ready.get("ready") or any(ready.get(k) != v for k, v in expected.items()):
            raise RadioFailure("PTT_UNVERIFIED", "preflight")
        await ws.send_json({"cancel": True})
        if (await ws.receive_json(timeout=5)).get("result") != "cancelled":
            raise RadioFailure("CANCEL_UNCONFIRMED", "preflight")
        report["ptt_cancelled"] = True


async def run(targets, private, login, via_dmr=False, switch=False):
    token = os.environ["HEADLESS_TOKEN"]
    async def credentials():
        return list(login)

    results = []
    if switch:
        sequence = ["dmr"] + [n for n in targets if n != "dmr"] + ["dmr"]
        targets = {"dmr": None}
        visited = []

        async def advance(current):
            if current != sequence[len(visited)]:
                raise RadioFailure("WRONG_NETWORK", "Unexpected directory")
            visited.append(current)
            print(json.dumps(dict(directory=current, same_session=True)), flush=True)
            if len(visited) < len(sequence):
                result["pending"] = sequence[len(visited)]
                return result["pending"], None
            result.pop("pending", None)

    for network, dest in targets.items():
        started = time.monotonic()
        result = dict(network=network, scope="call" if dest else "directory", passed=False)
        results.append(result)

        def stage(name):
            result["stage"] = name
            print(result.get("pending", network), name, round(time.monotonic() - started, 1), flush=True)

        async def handler(call):
            try:
                if call.route != Route(network, dest):
                    raise RadioFailure("WRONG_DESTINATION", "connect")
                await verify(call, result, stage)
            except Exception:
                result["failed_check"] = result["stage"]
                raise

        try:
            stage("standby")
            async with asyncio.timeout(600):
                while True:
                    status = await overview(BASE, token)
                    if status["busy"] or not status.get("network_api"):
                        raise RadioFailure("STATION_UNAVAILABLE", "standby")
                    if status["standby"]["state"] == "ready" and status["bridge_online"]:
                        break
                    await asyncio.sleep(2)
            if switch:
                result.update(scope="switch", visited=visited, planned=sequence, pending="dmr")
            async with asyncio.timeout(360 + (100 * len(sequence) if switch else 0)):
                await serve_network(BASE, token, network=network, destination=dest,
                                    private=private, licensed=True, credentials=credentials,
                                    handler=handler if dest else None, progress=stage,
                                    diagnostics=result, via_dmr=via_dmr, next_route=advance if switch else None)
            stage("release")
            if (await overview(BASE, token))["busy"]:
                raise RadioFailure("RELEASE_UNCONFIRMED", "release")
            result["passed"] = True
        except Exception as error:
            while isinstance(error, BaseExceptionGroup):
                error = error.exceptions[0]
            result["error"] = (f"HTTP_{error.status}" if isinstance(error, ClientResponseError)
                               else getattr(error, "code", type(error).__name__))
        print(json.dumps(result), flush=True)
        if not result["passed"] and result["stage"] in ("standby", "login", "release"):
            break  # Do not repeat rejected credentials or claim a busy station.
    for name in list(targets)[len(results):]:
        results.append(dict(network=name, passed=False, error="NOT_RUN"))
    print(json.dumps({"results": results}), flush=True)
    return int(not all(r["passed"] for r in results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--network", choices=KINDS, action="append")
    parser.add_argument("--directories", action="store_true")
    parser.add_argument("--via-dmr", action="store_true", help="Onboard via DMR, then switch in Networks")
    parser.add_argument("--switch", action="store_true", help="Verify directories in one session, starting and ending at DMR")
    args = parser.parse_args()
    if args.switch:
        args.directories = True
        if args.network and set(args.network) == {"dmr"}:
            parser.error("Choose at least one other network")
    targets = dict.fromkeys(args.network or MAIN)
    if not args.directories:
        print("These calls join real destinations. Choose authorized visible entries only.")
        for n in targets:
            while True:
                try:
                    targets[n] = Route(n, input(f"{n} {KINDS[n]} or visible name: ").strip()).destination
                    break
                except ValueError:
                    print("Invalid destination")
    print("Single session from DMR and back via" if args.switch else "Selected sessions:", ", ".join(targets))
    if input("Licensed operator authorizing these sessions? [y/N] ").lower() != "y":
        return 2
    choice = input("Exclude account and callsign from diagnostics? [y/n] ").lower()
    if choice not in ("y", "n"):
        return 2
    login = [input("QSO One email: ").strip(), getpass("Password: ")]
    try:
        return asyncio.run(run(targets, choice == "y", login, args.via_dmr, args.switch))
    finally:
        login.clear()


if __name__ == "__main__":
    sys.exit(main())
