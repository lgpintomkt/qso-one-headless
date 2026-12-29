"""Conservative English UIAutomator adapter. Never return arbitrary UI text."""
import asyncio
from dataclasses import dataclass, field
import re
import xml.etree.ElementTree as ET

import android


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

    def public(self):
        return {
            "screen": self.name,
            "connection": self.connection,
            "network": "dmr" if self.name.startswith("dmr_") else None,
            "server": "brandmeister" if self.name.startswith("dmr_") else None,
            "talkgroup": self.talkgroup,
            "visible_talkgroups": sorted(k for k in self.targets if type(k) is int),
        }


def group(label):
    match = re.fullmatch(r"(?:tg|talkgroup)\s*([1-9][0-9]{0,7})", label)
    if match and int(match[1]) <= 16777215:
        return int(match[1])


def inspect(xml):
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        return Screen()
    if tree.tag != "hierarchy":
        return Screen()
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
            return Screen("login" if android.login_form(xml) else "form")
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


async def observe():
    await android.verify_focus()
    xml = await android.form_xml()
    await android.verify_focus()
    return inspect(xml)


async def change(destination):
    """Perform at most one tap. Confirm the result on two fresh observations."""
    def complete(screen):
        if destination is None:
            return screen.connection == "disconnected"
        return screen.connection == "connected" and screen.talkgroup == destination

    first = await observe()
    second = await observe()
    if first != second:
        raise Rejected("screen_changed")
    if complete(second):
        return second
    key = destination if destination is not None else "disconnect"
    if key not in second.targets:
        raise Rejected("target_unavailable")
    x, y = second.targets[key]
    await android.verify_focus()
    try:
        await android.shell(f"input tap {x} {y}", 3)
        hits = 0
        for _ in range(5):
            await asyncio.sleep(.35)
            screen = await observe()
            hits = hits + 1 if complete(screen) else 0
            if hits == 2:
                return screen
    except (android.Problem, OSError, asyncio.IncompleteReadError):
        pass
    raise Unconfirmed()
