"""One authenticated, group-bound PTT gesture per WebSocket."""
import asyncio
import re
import secrets

from aiohttp import web, WSMsgType
import android
import radio
import network_radio
from routes import Route
import transport

ARM_SECONDS = 5
GAP_SECONDS = .8
MAX_SECONDS = 30


def target(tree, group):
    return check_target(tree, group)[0]


def check_target(tree, group):
    state = radio.call_panel(tree)
    if not state or state.name != "dmr_connected":
        return None, "panel_unverified"
    if state.talkgroup != group:
        return None, "group_mismatch"
    if "disconnect" not in state.targets:
        return None, "hangup_unavailable"
    nodes = list(tree.iter("node"))
    parents = {child: parent for parent in tree.iter() for child in parent}
    buttons = [n for n in nodes if radio.button(n)]
    panel = parents[next(n for n in buttons if radio.desc(n) == "disconnect")]
    modes = [n for n in panel.iter("node") if radio.desc(n) == "ptt" and radio.button(n)]
    if len(modes) != 1 or modes[0].get("selected") != "true":
        return None, "ptt_mode_unselected"
    if not any(radio.desc(n).startswith("listening") for n in panel):
        return None, "not_listening"
    tx = [n for n in buttons if radio.desc(n) == "push to talk tx push to talk"]
    if len(tx) != 1 or parents[tx[0]] is not parents[panel] or len(tx[0]):
        return None, "tx_unverified"
    try:
        x, y = android.target(tx[0])
    except android.Problem:
        return None, "tx_disabled"
    # Flutter keeps directory controls behind the call. Exempt only the
    # verified directory subtree, never a dialog or another foreground button.
    directory = parents[next(n for n in buttons if radio.desc(n) == "my tgs")]
    if parents.get(parents.get(directory)) is not parents[panel] or directory is panel:
        return None, "directory_unverified"
    background = set(directory.iter("node"))
    for n in nodes:
        if n is tx[0] or n in background or n.get("clickable") != "true":
            continue
        box = radio.bounds(n)
        if not box or (box[0] <= x < box[2] and box[1] <= y < box[3]):
            return None, "control_overlap"
    return (x, y), None


def unavailable_reason(lease):
    voice = lease.voice
    if (lease.state != "ready" or lease.stop.is_set()
            or asyncio.get_running_loop().time() >= lease.deadline):
        return "lease_inactive"
    if not voice or not voice.ready or voice.worker.current is not voice or voice.lost.is_set():
        return "audio_unavailable"
    if not voice.worker.online():
        return "bridge_offline"
    if lease.touch.last:
        return "input_busy"
    return None


def available(lease):
    return unavailable_reason(lease) is None


async def preflight(lease, group):
    for attempt in range(2):
        await android.verify_focus()
        xml = await android.form_xml(seconds=15)
        await android.verify_focus()
        try:
            tree = radio.parse_dump(xml)
        except radio.MissingDump:
            if attempt:
                return None, "missing_dump"
            await asyncio.sleep(.25)
            continue
        if isinstance(group, Route):
            view = network_radio.inspect(tree, group.network, group)
            if view.state != "connected" or not view.point or not view.tx:
                return None, "panel_unverified"
            return view.tx, unavailable_reason(lease)
        point, reason = check_target(tree, group)
        return point, reason or unavailable_reason(lease)


async def gesture(ws, lease, group):
    async with asyncio.timeout(43):
        try:
            point, reason = await preflight(lease, group)
        except android.FocusLost:
            reason = "focus_lost"
        if reason:
            await ws.send_json({"result": "blocked", "reason": reason})
            return None
    nonce = secrets.token_urlsafe(16)
    async with asyncio.timeout(ARM_SECONDS):
        destination = group.payload() if isinstance(group, Route) else {"talkgroup": group}
        await ws.send_json({"ready": nonce, **destination})
        if await ws.receive_json() != {"down": nonce}:
            return "cancelled"
    # Demand a live capture packet after checking focus. Never turn a
    # queued press/release pair during slow inspection into a later press.
    async with asyncio.timeout(1):
        await android.verify_focus()
        await ws.send_json({"capture": True})
        first = await ws.receive()
        if first.type != WSMsgType.BINARY or len(first.data) != 320 or not available(lease):
            return "cancelled"
    x, y = point
    command = f"input touchscreen motionevent {{}} {x} {y}"
    released = False
    result = "interrupted"
    try:
        async with asyncio.timeout(MAX_SECONDS):
            async with asyncio.timeout(GAP_SECONDS):
                if not await transport.command_ok(command.format("DOWN")):
                    return "down_unconfirmed"
                await ws.send_json({"pressed": True})
            while available(lease):
                async with asyncio.timeout(GAP_SECONDS):
                    msg = await ws.receive()
                    if msg.type == WSMsgType.TEXT and msg.data == "up":
                        result = "released"
                        break
                    if msg.type != WSMsgType.BINARY or len(msg.data) != 320 or not available(lease):
                        result = "interrupted"
                        break
                    await lease.voice.owner.send_bytes(msg.data)
    finally:
        try:
            released = await transport.command_ok(command.format("UP"))
        finally:
            if not released:
                lease.stop.set()
                raise radio.Unconfirmed()
    return result


async def serve(request, lease):
    if not lease.options.get("ptt"):
        raise web.HTTPForbidden()
    raw = request.query.get("talkgroup", "")
    if request.query.get("route") == "current":
        if raw or not lease.route or lease.route.network == "dmr":
            raise web.HTTPConflict()
        group = lease.route
    elif lease.route and (lease.route.network != "dmr" or lease.route.destination != raw):
        raise web.HTTPConflict()
    elif not re.fullmatch("[1-9][0-9]{0,7}", raw) or int(raw) > 16777215:
        raise web.HTTPBadRequest()
    else:
        group = int(raw)
    if lease.guard.locked() or "ptt" in lease.channels or not available(lease):
        raise web.HTTPConflict()
    ws = web.WebSocketResponse(compress=False, max_msg_size=512, timeout=1)
    if not ws.can_prepare(request).ok:
        raise web.HTTPBadRequest()
    lease.channels["ptt"] = asyncio.current_task()
    try:
        async with lease.guard:
            await ws.prepare(request)
            try:
                result = await gesture(ws, lease, group)
            except radio.Unconfirmed:
                result = "release_unconfirmed"
            except TimeoutError:
                result = "timeout"
            except (android.Problem, ValueError, TypeError, OSError, asyncio.IncompleteReadError):
                result = "interrupted"
        if result is not None and not ws.closed:
            await ws.send_json({"result": result})
    finally:
        lease.channels.pop("ptt", None)
        await ws.close()
    return ws
