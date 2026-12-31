"""Conservative English UIAutomator adapter. Never return arbitrary UI text."""
import asyncio
from dataclasses import dataclass, field
import re
import xml.etree.ElementTree as ET

import android
import fast_reader


class Rejected(Exception):
    """No matching, unambiguous operation on the current screen."""


class Unconfirmed(Exception):
    """An action may have taken effect. Read fresh state before proceeding."""


@dataclass
class Screen:
    name: str = "unknown"
    connection: str = "unknown"
    talkgroup: int | None = None
    targets: dict = field(default_factory=dict)

    visible: tuple = ()
    provider_status: str | None = None
    call_type: str | None = None

    def public(self):
        return {
            "screen": self.name,
            "connection": self.connection,
            "network": "dmr" if self.name.startswith("dmr_") else None,
            "server": "brandmeister" if self.name.startswith("dmr_") else None,
            "talkgroup": self.talkgroup,
            "connectable_talkgroups": sorted(k for k in self.targets if type(k) is int),
            "visible_talkgroups": sorted(set(self.visible) | {k for k in self.targets if type(k) is int}),
            "provider_status": self.provider_status,
            "call_type": self.call_type,
        }


def group(label):
    match = re.fullmatch(r"(?:tg|talkgroup)\s*([1-9][0-9]{0,7})", label)
    if match and int(match[1]) <= 16777215:
        return int(match[1])


def desc(n):
    return " ".join(n.get("content-desc", "").casefold().split())


def button(n):
    return n.get("class") == "android.widget.Button"


def call_panel(tree):
    """Match the foreground BrandMeister group panel before the directory behind it."""
    nodes = list(tree.iter("node"))
    ends = [n for n in nodes if button(n) and desc(n) == "disconnect"]
    stops = [n for n in nodes if button(n) and desc(n).startswith("stop listening to")]
    if not stops and not (ends and any(desc(n) == "ptt" for n in nodes)):
        # A partial or minimized panel cannot confirm a return to My TGs.
        if any(desc(n) == "add talkgroup" for n in nodes) and (
                ends or any(desc(n) in {"ptt", "push to talk tx push to talk"}
                            or desc(n).startswith(("transmitting", "disconnecting")) for n in nodes)):
            return Screen("obscured")
        return None
    blocked = Screen("obscured")
    if len(ends) != 1 or len(stops) != 1:
        return blocked
    background = directory(tree)
    if not background or background.provider_status != "on":
        return blocked
    parents = {child: parent for parent in tree.iter() for child in parent}
    end = ends[0]
    panel = parents[end]
    views = [desc(n) for n in panel if n.get("class", "").endswith(".View")]
    if not {"dmr", "brandmeister", "group", "tx", "rx"} <= set(views):
        return blocked
    # Traffic can replace the listening caption and the header labels.
    # Require the number in the active row, never a generic directory match.
    row = stops[0]
    if not len(row) or not button(row[0]):
        return blocked
    lines = row[0].get("content-desc", "").strip().casefold().splitlines()
    if desc(row) != "stop listening to":
        if not lines or desc(row) != "stop listening to " + lines.pop(0).strip():
            return blocked
    if not lines or not re.fullmatch(r"[1-9][0-9]{0,7}", lines[0].strip()):
        return blocked
    number = int(lines[0])
    if number > 16777215:
        return blocked
    ids = [group(v) for v in views if group(v)]
    if any(v != number for v in ids):
        return blocked
    for v in views:
        if re.search(r"\b(?:tg|talkgroup)\b", v) and group(v) != number:
            return blocked
    if len(ids) < 2:
        # Without the duplicate header, require the independent foreground
        # call controls and the active row in the same My TGs list.
        search = next(n for n in nodes if n.get("class", "").endswith("EditText"))
        ancestors = set()
        parent = row
        while parent in parents:
            parent = parents[parent]
            ancestors.add(parent)
        if (parents[search] not in ancestors or "recently heard" not in views
                or not any(desc(n) == "push to talk tx push to talk" and button(n)
                           for n in parents[panel])
                or not any(desc(n).endswith("from scan") for n in row[1:])):
            return blocked
    connected = Screen("dmr_connected", "connected", number, provider_status="on", call_type="group")
    if (any(desc(n).startswith(("transmitting", "disconnecting")) for n in nodes)
            or not any(desc(n) == "ptt" and button(n) for n in panel.iter("node"))
            or len(end)):
        return connected
    try:
        x, y = android.target(end)
    except android.Problem:
        return connected
    for other in nodes:
        if other is end or other.get("clickable") != "true":
            continue
        bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", other.get("bounds", ""))
        if not bounds:
            return connected
        left, top, right, bottom = map(int, bounds.groups())
        if left <= x < right and top <= y < bottom:
            # Flutter retains My TGs underneath the panel. Only exempt that
            # exact button in the separate directory subtree sharing its root.
            container = parents[other]
            if not (button(other) and desc(other) == "my tgs"
                    and parents.get(parents.get(container)) is parents.get(panel)
                    and container is not panel
                    and any(desc(n) == "add talkgroup" for n in container)):
                return connected
    connected.targets["disconnect"] = (x, y)
    return connected


def bounds(node):
    match = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if match:
        x, y, right, bottom = map(int, match.groups())
        if x < right and y < bottom:
            return x, y, right, bottom


def antenna(row, parents, nodes, container):
    """The antenna is part of the Connect to parent, beside three child controls."""
    if len(row) != 3 or not desc(row[1]).endswith("from scan"):
        return None
    if any(n.get("enabled") != "true" or n.get("clickable") != "true"
           for n in (row, *row)):
        return None
    viewport = parents.get(parents.get(row))
    if viewport is None or not viewport.get("class", "").endswith(".ScrollView"):
        return None
    if parents.get(parents.get(viewport)) is not container:
        return None
    boxes = [bounds(n) for n in (viewport, row, *row)]
    if not all(boxes):
        return None
    (vx, vy, vr, vb), (left, top, right, bottom), title, scan, star = boxes
    if not (vx <= left < right <= vr and vy < top < bottom < vb):
        return None
    if not (left <= title[0] < title[2] <= scan[0] < scan[2] <= star[0] < star[2] < right):
        return None
    unit = star[2] - star[0]
    if (unit < 12 or scan[2] - scan[0] != unit or scan[1::2] != star[1::2]
            or abs(star[3] - star[1] - unit) > 2
            or not 1.7 * unit <= right - star[2] <= 2.1 * unit
            or not top < star[1] < star[3] < bottom):
        return None
    # In the observed layout the antenna is 0.6 icon widths past the star.
    # The chevron is further right. Reject any other overlapping control.
    x, y = star[2] + round(.6 * unit), (star[1] + star[3]) // 2
    for other in nodes:
        if other is row or other.get("clickable") != "true":
            continue
        box = bounds(other)
        if not box or (box[0] <= x < box[2] and box[1] <= y < box[3]):
            return None
    return x, y


def directory(tree, *, allow_targets=False):
    """Recognize English My TGs. Only a verified foreground directory may offer targets."""
    nodes = []
    fields = []
    for n in tree.iter("node"):
        if n.get("visible-to-user") == "false" or n.get("package") != android.PKG:
            return None
        if n.get("password") == "true":
            return None
        if n.get("class", "").endswith("EditText") or n.get("editable") == "true":
            fields.append(n)
            continue
        nodes.append(n)
    if len(fields) != 1 or not fields[0].get("class", "").endswith("EditText"):
        return None

    buttons = [n for n in nodes if button(n)]
    labels = [desc(n) for n in buttons]
    if any(labels.count(k) != 1 for k in ("dmr, switch network dmr", "my tgs", "add talkgroup")):
        return None
    headers = [v for v in labels if v.startswith("dmr network ")]
    if len(headers) != 1 or headers[0] not in {"dmr network brandmeister, on", "dmr network brandmeister, off"}:
        return None
    # The search box and controls share a parent. Never treat a popup form as search.
    parents = {child: parent for parent in tree.iter() for child in parent}
    if not all(parents[n] is parents[fields[0]] for n in buttons
               if desc(n) in {"dmr, switch network dmr", headers[0], "my tgs", "add talkgroup"}):
        return None
    modes = [desc(n) for n in buttons if desc(n) in {"group", "auto", "private call"}
             and n.get("selected") == "true"]
    visible = []
    candidates = {}
    can_connect = (allow_targets and modes == ["group"] and headers[0].endswith(", on")
                   and fields[0].get("focused") != "true" and not fields[0].get("text", "").strip()
                   and not any(v in {"skip", "next", "close", "cancel", "disconnect", "ptt"}
                               or v.startswith(("stop listening", "push to talk", "connecting",
                                                "transmitting", "disconnecting")) for v in labels))
    for row in buttons:
        if not re.fullmatch(r"connect to(?: .+)?", desc(row)):
            continue
        children = list(row.findall("node"))
        if len(children) < 3 or not all(button(n) and n in buttons for n in children):
            continue
        # The first child holds optional name, number, and optional activity.
        # The other children control scan and favourites. Never use their numbers.
        if not any(desc(n).endswith("from scan") for n in children[1:]):
            continue
        lines = children[0].get("content-desc", "").strip().casefold().splitlines()
        lines = [line.strip() for line in lines]
        if lines and lines[-1] == "active recently":
            lines.pop()
        if lines and re.fullmatch(r"[0-9]+ recent", lines[-1]):
            lines.pop()
        if len(lines) == 2 and desc(row) == "connect to " + lines[0] and not lines[0].isdigit():
            lines.pop(0)
        if len(lines) == 1 and re.fullmatch(r"[1-9][0-9]{0,7}", lines[0]):
            number = int(lines[0])
            if number <= 16777215:
                visible.append(number)
                if can_connect:
                    point = antenna(row, parents, nodes, parents[fields[0]])
                    if point:
                        candidates[number] = point
    targets = {k: v for k, v in candidates.items() if visible.count(k) == 1}
    return Screen("dmr_directory", targets=targets, visible=tuple(sorted(set(visible))),
                  provider_status=headers[0].split(", ")[-1],
                  call_type=modes[0] if len(modes) == 1 else None)


class MissingDump(android.Problem):
    """The guest did not supply a usable UI hierarchy."""


def parse_dump(xml):
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        raise MissingDump("Invalid UI hierarchy") from None
    if tree.tag != "hierarchy" or tree.find("node") is None:
        raise MissingDump("Missing UI nodes")
    return tree


def inspect(xml):
    try:
        return inspect_tree(parse_dump(xml), xml)
    except MissingDump:
        return Screen()


def inspect_tree(tree, xml):
    # The tour can appear over a still-clickable directory during startup.
    labels = {(n.get("content-desc") or n.get("text", "")).strip().casefold() for n in tree.iter("node")}
    if {"keep screen on", "skip", "next"} <= labels:
        return Screen("screen_tour")
    panel = call_panel(tree)
    if panel is not None:
        return panel
    nodes = []
    for node in tree.iter("node"):
        if node.get("visible-to-user") == "false":
            continue
        if node.get("package") != android.PKG:
            if node.get("clickable") == "true" or node.get("focused") == "true":
                return Screen("obscured")
            continue
        if (node.get("password") == "true" or node.get("editable") == "true"
                or node.get("class", "").endswith("EditText")):
            return directory(tree, allow_targets=True) or Screen("login" if android.login_form(xml) else "form")
        text = (node.get("text") or "").strip().casefold()
        desc = (node.get("content-desc") or "").strip().casefold()
        if text and desc and text != desc:
            return Screen()
        nodes.append((text or desc, node))
    labels = [label for label, _ in nodes]
    if "are you a licensed amateur radio operator?" in labels or "get started" in labels:
        return Screen("onboarding")
    if "diagnostics" in labels and "include my callsign and account" in labels:
        return Screen("diagnostics")
    if "dmr" not in labels or "brandmeister" not in labels:
        return Screen()
    if any(label in labels for label in ("transmitting", "tx", "connecting", "disconnecting")):
        return Screen("dmr_busy")

    counts = {}
    targets = {}
    for label, node in nodes:
        key = group(label) or label
        if key != "disconnect" and type(key) is not int:
            continue
        counts[key] = counts.get(key, 0) + 1
        if node.get("class") != "android.widget.Button" or len(node):
            continue
        try:
            targets[key] = android.target(node)
        except android.Problem:
            continue
    targets = {key: pos for key, pos in targets.items() if counts[key] == 1}
    # A modal or a second button covering a target makes a coordinate tap unsafe.
    for key, (x, y) in list(targets.items()):
        for other_label, other in nodes:
            if (group(other_label) or other_label) == key or other.get("clickable") != "true":
                continue
            bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", other.get("bounds", ""))
            if not bounds:
                return Screen()
            left, top, right, bottom = map(int, bounds.groups())
            if left <= x < right and top <= y < bottom:
                del targets[key]
                break
    groups = [key for key in counts if type(key) is int]
    if labels.count("connected") == 1 and "disconnected" not in labels:
        if len(groups) == 1 and counts[groups[0]] == 1 and "disconnect" in targets:
            return Screen("dmr_connected", "connected", groups[0],
                          {"disconnect": targets["disconnect"]})
    if (labels.count("disconnected") == 1 and "connected" not in labels
            and "disconnect" not in labels and "talkgroups" in labels):
        return Screen("dmr_directory", "disconnected", targets=targets)
    return Screen()


def returned_to_directory(screen):
    """Only meaningful as a transition after a verified group hangup."""
    return (screen.name == "dmr_directory" and screen.provider_status == "on"
            and screen.talkgroup is None and "disconnect" not in screen.targets)


async def observe(*, attempts=2):
    for attempt in range(attempts):
        await android.verify_focus()
        xml = await android.form_xml(seconds=15)
        await android.verify_focus()
        try:
            tree = parse_dump(xml)
        except MissingDump:
            if attempt + 1 == attempts:
                raise
            await asyncio.sleep(.5)
            continue
        return inspect_tree(tree, xml)


async def change(destination, *, expected_group=None):
    """Perform at most one tap. Confirm the result on two fresh observations."""
    def complete(screen):
        if destination is None:
            return screen.connection == "disconnected"
        return screen.connection == "connected" and screen.talkgroup == destination

    first = await observe()
    reader = fast_reader.current.get()
    if destination is not None and reader and not reader.disabled:
        # Separate frames even when using a warm snapshot pipe.
        await asyncio.sleep(.25)
    second = await observe()
    if destination is not None:
        # During live activity the rows can change height. Discard old
        # coordinates on movement. Every observation must independently
        # resolve the same unique group in an unobstructed directory.
        deadline = asyncio.get_running_loop().time() + 8
        moved = False
        stable = 1
        attempt = 0
        while True:
            if "screen_tour" in (first.name, second.name):
                raise Rejected("tour_visible")
            if first == second:
                stable += 1
                if not moved or stable >= 3:
                    break
            else:
                stable = 1
                if not all(s.name == "dmr_directory" and s.provider_status == "on"
                           and s.call_type == "group" and destination in s.targets
                           and s.talkgroup is None for s in (first, second)):
                    raise Rejected("screen_changed")
                if first.targets[destination] != second.targets[destination]:
                    moved = True
                    if reader:
                        stats = reader.timings
                        stats["connect_moves"] = stats.get("connect_moves", 0) + 1
            if (not reader or reader.disabled or attempt >= (6 if moved else 3)
                    or asyncio.get_running_loop().time() + .35 >= deadline):
                raise Rejected("target_moved" if moved else "directory_unstable")
            await asyncio.sleep(.35)
            attempt += 1
            reader.timings["connect_rechecks"] = reader.timings.get("connect_rechecks", 0) + 1
            first, second = second, await observe()
            if reader.disabled or asyncio.get_running_loop().time() >= deadline:
                raise Rejected("target_moved" if moved else "directory_unstable")
        if moved:
            stats["connect_settled"] = stats.get("connect_settled", 0) + 1
    if expected_group is not None and (second.talkgroup != expected_group or
                                       second.call_type != "group" or second.provider_status != "on"):
        raise Rejected("talkgroup_changed")
    if first != second:
        raise Rejected("screen_changed")
    if complete(second):
        return second
    key = destination if destination is not None else "disconnect"
    if key not in second.targets:
        if destination is not None and second.name == "dmr_directory":
            if second.provider_status == "off":
                raise Rejected("provider_off")
            if second.call_type in ("auto", "private call"):
                raise Rejected("group_mode_required")
            if destination not in second.visible:
                raise Rejected("group_not_visible")
            raise Rejected("antenna_unavailable")
        raise Rejected("target_unavailable")
    x, y = second.targets[key]
    await android.verify_focus()
    try:
        try:
            await android.shell(f"input tap {x} {y}", 3)
        except (TimeoutError, OSError, asyncio.IncompleteReadError):
            # Input may have reached Android. Only verify the resulting
            # screen from here, never repeat a connect or hangup tap.
            if reader:
                reader.timings["radio_ack_lost"] = True
        hits = 0
        returned = 0
        # Fast reads can spend all five observations inside one animation.
        # Extend only observation, never replay the tap or extend legacy retries.
        reader = fast_reader.current.get()
        until = asyncio.get_running_loop().time() + 12
        for attempt in range(25):
            if attempt >= 5 and (not reader or reader.disabled or asyncio.get_running_loop().time() >= until):
                break
            await asyncio.sleep(.35)
            try:
                screen = await observe(attempts=1)
            except MissingDump:
                # A missing read consumes one slot, but supplies no contradictory
                # state. Never return to the tap path or retry lost focus.
                continue
            # Provider On can persist after the foreground group call ends.
            back = (destination is None and second.provider_status == "on"
                    and returned_to_directory(screen))
            returned = returned + 1 if back else 0
            if returned == 2:
                screen.connection = "disconnected"
                return screen
            if destination is not None and screen.connection == "connected" and screen.talkgroup != destination:
                raise Unconfirmed()
            hits = hits + 1 if complete(screen) else 0
            if hits == 2:
                return screen
    except (android.Problem, OSError, asyncio.IncompleteReadError):
        pass
    raise Unconfirmed()
