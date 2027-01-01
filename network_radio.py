"""Conservative English accessibility controls for main network directories."""
import asyncio
from dataclasses import dataclass
import re
from statistics import median

import android
import discovery
from discovery import ALIASES, NETWORK_WORD
import fast_reader
import radio
from routes import KINDS, Route


def label(n):
    return radio.desc(n) or " ".join(n.get("text", "").casefold().split())


def matches(value, route):
    key = route.destination.casefold()
    prefixes = {
        "talkgroup": ("tg", "talkgroup"), "node": ("node", "station", "conference"),
        "reflector": ("reflector",), "room": ("room",), "profile": ("profile",),
    }[KINDS[route.network]]
    return value == key or any(value == p + " " + key for p in prefixes)


def unique(items):
    items = list(items)
    return items[0] if len(items) == 1 else None


@dataclass(frozen=True)
class View:
    state: str
    network: str | None = None
    point: tuple | None = None
    tx: tuple | None = None


# The network title and action can be merged, abbreviated or separate.
# Never infer the current network from the requested destination.
def directory_switch(nodes, parents, info):
    switches = [n for n in nodes if "switch network" in label(n)
                and not n.get("class", "").endswith("EditText")]
    info["switches"] = len(switches)
    if len(switches) != 1:
        return None, None
    source = owner = switches[0]
    while owner is not None and owner.get("clickable") != "true":
        owner = parents.get(owner)
    if owner is None or owner not in nodes or owner.get("enabled") != "true":
        info["selector"] = "inactive"
        return None, None

    names = {ALIASES[word] for word in NETWORK_WORD.findall(label(source))}
    titles = {ALIASES[label(n)] for n in nodes
              if n.get("class", "").endswith((".View", ".TextView"))
              and n.get("clickable") != "true" and label(n) in ALIASES}
    info.update(selector_names=sorted(names), titles=sorted(titles))
    if len(names) > 1 or (titles and names and titles != names):
        info["selector"] = "conflict"
        return None, None
    if names:
        info["selector"] = "inline"
        return owner, next(iter(names))
    # A standalone switch needs independent directory evidence. Ignore picker
    # buttons, editable values and ambiguous titles during transitions.
    fields = [n for n in nodes if n.get("class", "").endswith(".EditText")]
    if len(titles) == 1 and len(fields) == 1:
        info["selector"] = "separate"
        return owner, next(iter(titles))
    info["selector"] = "missing_title"
    return None, None


def inspect(tree, network, route=None, *, info=None):
    nodes = [n for n in tree.iter("node") if n.get("visible-to-user") != "false"]
    parents = {n: p for p in tree.iter() for n in p}
    if any(n.get("package") != android.PKG for n in nodes):
        return View("foreign_window")
    buttons = [n for n in nodes if radio.button(n)]
    names = {label(n) for n in nodes}
    if names.intersection({"choose a different network", "sign in", "configure network",
                           "setup required", "log in"}) or any(n.get("password") == "true" for n in nodes):
        return View("network_setup_required")
    if {"keep screen on", "next", "skip"} <= names or any(
            n.get("class", "").endswith("Dialog") for n in nodes):
        return View("overlay")

    def safe(n):
        if n is None:
            return None
        try:
            x, y = android.target(n)
        except android.Problem:
            return None
        for other in nodes:
            if other is n or other.get("clickable") != "true":
                continue
            box = radio.bounds(other)
            if not box or (box[0] <= x < box[2] and box[1] <= y < box[3]):
                return None
        return x, y

    end = [n for n in buttons if label(n) in ("disconnect", "leave room", "hang up")]
    txs = [n for n in buttons if label(n) in ("push to talk tx push to talk", "push to talk")]
    if end or txs or "ptt" in names or any(
            label(n).startswith(("stop listening", "disconnect from", "unlink from")) for n in buttons):
        if len(end) != 1 or not route or network == "dmr":
            return View("call_unverified")
        panel = parents[end[0]]
        views = [n for n in panel if n in nodes and n.get("class","").endswith((".View", ".TextView"))]
        titles = {label(n) for n in views}
        if (titles.intersection(KINDS) != {network} or not {"tx", "rx"} <= titles
                or not any(matches(v, route) for v in titles - {network, "tx", "rx"})
                or any(v.startswith(("transmitting", "disconnecting")) for v in titles)):
            return View("call_unverified")
        modes = [n for n in panel if n in buttons and label(n) == "ptt"]
        tx = unique(txs)
        point = None
        if (tx is not None and not len(tx) and parents[tx] in (panel, parents.get(panel))
                and len(modes) == 1 and modes[0].get("selected") == "true"
                and any(v.startswith("listening") for v in titles)):
            point = safe(tx)
        return View("connected", network, safe(end[0]), point)

    switch, current = directory_switch(nodes, parents, info if info is not None else {})
    if switch is None:
        return View("directory_unavailable")
    if current != network:
        return View("switch", current, safe(switch))
    if route is None or network == "dmr":
        return View("directory", network)
    rows = []
    for n in buttons:
        action = label(n)
        if not action.startswith(("connect to ", "join ", "link to ")) and action not in ("connect to", "join"):
            continue
        target = re.sub(r"^(?:connect to|join|link to) ?", "", action)
        if matches(target, route) or (not target and len(n) and any(
                matches(" ".join(line.lower().split()), route)
                for line in n[0].get("content-desc", "").splitlines())):
            rows.append(n)
    row = unique(rows)
    point = None
    if row is not None:
        if not len(row):
            point = safe(row)
        else:
            # Never tap a favourite or scan icon in a compound row.
            viewport = parents.get(parents.get(row))
            container = parents.get(parents.get(viewport))
            if container is not None:
                point = radio.antenna(row, parents, nodes, container)
    return View("directory", network, point)


async def read():
    await android.verify_focus()
    xml = await android.form_xml(seconds=15)
    await android.verify_focus()
    return xml


async def tap(point):
    if not point:
        raise radio.Rejected("target_unavailable")
    await android.verify_focus()
    try:
        output = await android.shell("input tap %d %d" % point, 3)
        return "output" if output else "sent"
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        return "uncertain"  # Verification only after transport failure.


async def select(network, trace=None):
    info = {}
    async def snapshot():
        xml = await read()
        report = discovery.snapshot(xml)
        controls = report["controls"]
        tree = radio.parse_dump(xml)
        info.clear()
        info.update(screen=report["screen"], visible=report["visible_networks"],
                    fields=sum(n["class"] == "EditText" for n in controls),
                    buttons=sum(n["class"] == "Button" for n in controls),
                    switches=sum("switch network" in label(n) for n in tree.iter("node")))
        if report["screen"] == "network_registration":
            # QSO One can offer registration even with saved credentials.
            # Only dismiss a positively identified, optional prompt before dialing.
            _, actions = discovery.classify(controls)
            later = actions.get("defer_registration")
            nodes = list(tree.iter("node"))
            titles = {ALIASES[label(n)] for n in nodes if label(n) in ALIASES}
            if (later is not None and titles == {network}
                    and all(n.get("package") == android.PKG for n in nodes)
                    and not any(n.get("password") == "true" or
                                n.get("class", "").endswith(("EditText", "Dialog")) or
                                label(n) in {"disconnect", "ptt", "push to talk"}
                                for n in nodes)):
                return View("defer_registration", network, android.target(later))
        if report["screen"] == "network_picker":
            controls = report["controls"]
            rows = discovery.menu_rows(controls, "network_picker")
            if rows:
                # Only allowlisted network names and flags, never raw subtitles.
                info["rows"] = [
                    [discovery.label(n) if n in rows else "other",
                     n.get("selected") == "true" or n.get("checked") == "true",
                     n.get("enabled") == n.get("clickable") == "true"]
                    for n in controls if n["class"] == "Button" and n["parent"] == rows[0]["parent"]]
            if len(rows) < 2:
                return View("directory_unavailable")
            _, actions = discovery.classify(controls)
            row = actions.get("network:" + network)
            heights = [box[3] - box[1] for n in rows if (box := radio.bounds(n))]
            if row:
                box = radio.bounds(row)
                if box and box[3] - box[1] >= .8 * median(heights):
                    return View("picker", report["network"], android.target(row))
            # Scroll only within a confirmed Networks sheet, never in the directory.
            scroll = unique(n for n in controls if n["class"] == "ScrollView"
                            and n.get("scrollable") == "true")
            box = radio.bounds(scroll) if scroll else None
            if box and heights and box[3] - box[1] >= 3 * median(heights):
                return View("scroll", report["network"], box)
            return View("picker", report["network"])
        return inspect(tree, network, info=info)

    attempted = set()
    previous = retry_view = None
    unchanged = 0
    opens = 0
    saw_picker = False
    for _ in range(18):
        view = await snapshot()
        saw_picker |= view.state in ("picker", "scroll")
        if retry_view is not None:
            if view.state != "switch" or view.network != retry_view.network or not view.point:
                retry_view = None
            elif view.point != retry_view.point:
                # The directory can reflow as entries arrive. Discard the old
                # point and count stability only at the newly verified selector.
                retry_view = view
                unchanged = 1
            else:
                unchanged += 1
        if trace is not None:
            event = dict(info, requested=network, state=view.state, current=view.network,
                         target=bool(view.point), opens=opens)
            if view.state == "switch":
                event["switch_point"] = view.point
            if not trace or event != trace[-1]:
                trace.append(event)
                del trace[:-20]
        if view == previous:
            if view.state == "directory":
                return {"network": network, "connection": "disconnected"}
            if view.state in ("network_setup_required", "call_unverified", "foreign_window", "overlay"):
                raise radio.Rejected(view.state)
            if view.state == "defer_registration":
                if view.state in attempted:
                    raise radio.Rejected("network_setup_required")
                attempted.add(view.state)
                outcome = await tap(view.point)
                if trace is not None:
                    trace[-1]["tap"] = outcome
                previous = None
                await asyncio.sleep(.6)
                continue
            if view.state == "scroll":
                if "scroll" in attempted:
                    raise radio.Rejected("network_not_visible")
                attempted.add("scroll")
                left, top, right, bottom = view.point
                x, delta = (left + right) // 2, (bottom - top) // 4
                await android.verify_focus()
                await android.shell(f"input swipe {x} {bottom-delta} {x} {top+delta} 400", 3)
                previous = None
                await asyncio.sleep(.6)
                continue
            # The first menu tap may be consumed while the directory settles.
            # Only reopen a stable selector. Never repeat a picker or radio action.
            reopen = retry_view is not None and unchanged >= 4
            if view.state in ("switch", "picker") and (view.state not in attempted or reopen):
                if not view.point:
                    raise radio.Rejected("network_not_visible")
                attempted.add(view.state)
                reader = fast_reader.current.get()
                if reopen and reader is not None and not reader.disabled:
                    await android.verify_focus()
                    outcome = "accessibility_" + await reader.open_networks()
                else:
                    outcome = await tap(view.point)
                if trace is not None:
                    trace[-1]["tap"] = outcome
                if view.state == "switch":
                    opens += 1
                    retry_view = view if opens == 1 and outcome == "sent" and not saw_picker else None
                previous = None
                await asyncio.sleep(.35)
                continue
        previous = view
        await asyncio.sleep(.25)
    if not saw_picker and opens:
        raise radio.Rejected("network_picker_not_observed")
    if not saw_picker and previous and previous.state == "switch":
        raise radio.Rejected("network_selector_unstable")
    raise radio.Rejected("network_selection_unconfirmed")


async def operate(route, action):
    if route.network == "dmr":
        group = int(route.destination)
        if action == "connect":
            state = await radio.change(group)
        elif action == "hangup":
            state = await radio.change(None, expected_group=group)
        else:
            state = await radio.observe()
        if action == "hangup":
            if not radio.returned_to_directory(state):
                raise radio.Unconfirmed()
        elif state.connection != "connected" or state.talkgroup != group:
            raise radio.Rejected("call_unverified")
    else:
        async def snapshot():
            return inspect(radio.parse_dump(await read()), route.network, route)

        first = await snapshot()
        await asyncio.sleep(.2)
        second = await snapshot()
        if first != second:
            raise radio.Rejected("target_moved")
        expected = "directory" if action == "connect" else "connected"
        if second.state != expected:
            raise radio.Rejected(second.state if second.state == "network_setup_required" else "unexpected_screen")
        if action != "state":
            if not second.point:
                raise radio.Rejected("destination_unavailable" if action == "connect" else "hangup_unavailable")
            await tap(second.point)
            wanted = "connected" if action == "connect" else "directory"
            hits = 0
            for _ in range(16):
                await asyncio.sleep(.35)
                view = await snapshot()
                if view.state == "network_setup_required":
                    raise radio.Rejected(view.state)
                hits = hits + 1 if view.state == wanted else 0
                if hits == 2:
                    break
            else:
                raise radio.Unconfirmed()
    return {**route.payload(), "connection": "disconnected" if action == "hangup" else "connected"}
