"""Allowlisted foreground snapshots and explicit onboarding actions."""
import asyncio
import re
import xml.etree.ElementTree as ET

import android
import fast_reader
import radio

LABELS = set("""
redes|networks|asl|allstarlink|allstar|echolink|echo|iax direct|m17|dmr|ysf|d-star|p25|nxdn|beacon|irlp|fcs|
todos|todas|all|favorites|favourites|favoritos|favoritas|app auth|país|country|tipo|type|região|region|
brandmeister|brandmeister dmr|tgif|freedmr|dmr+|adn|system x|vkdmr|bc-trbo|amcomm|
servidor|server|master|rede|network|host|reflector|refletor|módulo|module|talkgroup|talkgroups|talk group|
grupo de conversação|grupos de conversação|grupo|tg|id|número|number|timeslot|time slot|slot|ts1|ts2|1|2|
manual|manual entry|entrada manual|add|adicionar|add talkgroup|adicionar talkgroup|new talkgroup|novo talkgroup|
search|buscar|pesquisar|connect|conectar|ligar|disconnect|desconectar|desligar|connected|conectado|disconnected|
desconectado|cancel|cancelar|ok|save|salvar|guardar|continue|continuar|next|avançar|back|voltar|close|fechar|
confirm|confirmar|ptt|ptt na tela|push to talk|ptt on screen|receive only|somente recepção|rx|tx|
buscar estação, indicativo ou descrição|buscar nº do nó, indicativo ou descrição|buscar talkgroup|search talkgroups
""".replace("\n", "").split("|"))
LABELS.update({"allow", "permitir", "don't allow", "don’t allow", "não permitir",
               "deny", "negar", "while using the app", "durante o uso do app",
               "only this time", "apenas desta vez", "login", "entrar", "sign in",
               "password", "senha", "callsign", "indicativo", "experimental"})
NETWORKS = {"asl": "allstarlink", "echo": "echolink", **{s: s for s in (
    "allstarlink", "echolink", "iax direct", "m17", "dmr", "ysf", "d-star",
    "p25", "nxdn", "beacon", "irlp")}}
ALIASES = {**NETWORKS, "allstar": "allstarlink", "echo link": "echolink",
           "allstar link": "allstarlink", "d star": "d-star", "dstar": "d-star"}
NETWORK_WORD = re.compile(r"(?<!\w)(" + "|".join(
    re.escape(n) for n in sorted(ALIASES, key=len, reverse=True)) + r")(?!\w)")


PROVIDERS = {"brandmeister", "tgif", "hamthings", "system x", "amcomm", "vkdmr",
             "dmr+", "adn systems", "bc-trbo nextgen", "dvsph network", "freedmr"}
CALL_TYPES = {"auto", "group", "private call", "grupo", "chamada privada"}
LABELS.update(PROVIDERS | CALL_TYPES | {"call type", "tipo de chamada", "my tgs", "scan"})
MENUS = {"network_picker", "dmr_provider_picker", "dmr_connection"}
LABELS.update({"connection", "edit dmr login", "recently connected", "brandmeister master",
               "custom server"})
MASTER_ROW = re.compile(r"(?:[^0-9]{1,80}[ ,])?([1-9][0-9]{3}) *(?:[·•,]|-) *([a-z]{2})")


def master_entries(controls, sources):
    """Expose only the numeric ID and two-letter country from direct list rows."""
    lists = [n["id"] for n in controls if n["class"] == "ScrollView"]
    if len(lists) != 1:
        return []
    entries = []
    for node, source in zip(controls, sources):
        if node["class"] != "Button" or node["parent"] != lists[0]:
            continue
        value = " ".join((source.get("content-desc") or source.get("text", "")).lower().split())
        match = MASTER_ROW.fullmatch(value)
        if match:
            entries.append({"id": int(match[1]), "country": match[2].upper()})
    return entries

CLASSES = set("View Button TextView EditText ImageButton ImageView Switch CheckBox RadioButton "
              "Spinner ScrollView FrameLayout ListView RecyclerView ViewGroup LinearLayout SeekBar".split())
CONTROLLERS = {"com.android.permissioncontroller", "com.google.android.permissioncontroller"}


class MissingHierarchy(android.Problem):
    """Android returned no usable UI tree."""


def snapshot(xml, prompt=False):
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        raise MissingHierarchy("No hierarchy") from None
    if tree.tag != "hierarchy":
        raise android.Problem("Unexpected hierarchy")
    packages = CONTROLLERS if prompt else {android.PKG}
    result = ET.Element("hierarchy")
    controls = []
    sources = []
    networks = set()
    selected = set()

    def normalize(value):
        return " ".join(value.casefold().replace("’", "'").split())

    initial = not prompt and any(
        n.get("package") == android.PKG and n.get("visible-to-user") != "false"
        and n.get("class", "").split(".")[-1] in ("View", "TextView")
        and normalize(n.get("content-desc") or n.get("text", "")) == PICKER for n in tree.iter("node"))

    def picker_name(node):
        # Flutter may merge a network heading with its provider, status or
        # badge. Only evaluate direct buttons in the Networks sheet.
        names = set()
        for part in node.iter("node"):
            if (part.get("package") != android.PKG or part.get("visible-to-user") == "false"
                    or part.get("password") == "true" or part.get("editable") == "true"
                    or part.get("class", "").endswith("EditText")):
                continue
            for key in ("text", "content-desc"):
                value = normalize(part.get(key, ""))
                if re.search(r"\b(?:disconnect|connect to|remove|delete|log out|switch network)\b", value):
                    return None
                names.update(ALIASES[word] for word in NETWORK_WORD.findall(value))
        return next(iter(names)) if len(names) == 1 else None

    def visit(source, parent):
        for node in source.findall("node"):
            if node.get("package") not in packages or node.get("visible-to-user") == "false":
                continue
            kind = node.get("class", "").split(".")[-1]
            attrs = {"id": str(len(controls)), "class": kind if kind in CLASSES else "Other"}
            for key in ("clickable", "enabled", "focused", "selected", "scrollable",
                        "checked", "checkable", "editable", "password"):
                if node.get(key) in ("true", "false"):
                    attrs[key] = node.get(key)
            if re.fullmatch(r"\[\d+,\d+\]\[\d+,\d+\]", node.get("bounds", "")):
                attrs["bounds"] = node.get("bounds")
            private = kind == "EditText" or any(attrs.get(k) == "true" for k in ("editable", "password"))
            for key in ("text", "content-desc", "hint"):
                value = normalize(node.get(key, ""))
                # Flutter combines the card heading and explanatory text.
                if initial and kind == "Button" and key in ("content-desc", "text") and not private:
                    for name in NETWORKS.values():
                        if value.startswith((name + " ", name + ", ", name + ": ")):
                            value = name
                            break
                if not private and kind == "Button":
                    if value.startswith("master: ") and len(value) > 8:
                        value = "master"
                    plain = re.sub(r"(?:,? +experimental| +[(]experimental[)])$", "", value)
                    if plain in PROVIDERS or plain in NETWORKS or plain == "custom server":
                        value = plain
                if value:
                    attrs[key] = value if not private and value in LABELS else "[redacted]"
                    if not prompt and attrs[key] in NETWORKS:
                        name = NETWORKS[value]
                        networks.add(name)
                        if "true" in (attrs.get("selected"), attrs.get("checked")):
                            selected.add(name)
            if (not prompt and not private and kind == "Button" and parent.get("class") == "View"
                    and label(parent) in ("networks", "redes") and parent.get("id") is not None
                    and label(attrs) not in ("close", "fechar")):
                header = controls[int(parent.get("id"))]
                container = header["parent"]
                if container is not None and controls[int(container)]["class"] == "ScrollView":
                    name = picker_name(node)
                    if name:
                        attrs["content-desc"] = name
                        networks.add(name)
                        if marked_row(attrs):
                            selected.add(name)
                    elif label(attrs) in NETWORKS:
                        attrs["content-desc"] = "[redacted]"
            sources.append(node)
            controls.append(dict(attrs, parent=parent.get("id")))
            visit(node, ET.SubElement(parent, "node", attrs))

    visit(tree, result)
    if not controls:
        raise MissingHierarchy("No visible nodes")
    screen = "permission_prompt" if prompt else "unknown"
    actions = {}
    if not prompt:
        screen, actions = classify(controls)
    panel = radio.call_panel(tree) if not prompt else None
    if panel is not None:
        screen, actions = panel.name, {}
    if screen == "unknown" and len(networks) >= 3:
        screen = "network_picker"
    rows = menu_rows(controls, screen)
    providers = sorted({label(n) for n in rows if label(n) in PROVIDERS or label(n) == "custom server"})
    masters = master_entries(controls, sources) if screen == "brandmeister_master_picker" else []
    marked = {label(n) for n in rows if label(n) in PROVIDERS and marked_row(n)}
    call_types = set()
    talkgroups = set()
    directory = radio.directory(tree) if screen == "dmr_directory" else None
    if panel and panel.connection == "connected":
        marked.add("brandmeister")
        call_types.add(panel.call_type)
        talkgroups.add(panel.talkgroup)
    if directory:
        talkgroups.update(directory.visible)
        marked.add("brandmeister")
    if screen == "dmr_directory":
        for node, raw in zip(controls, sources):
            if node["class"] != "Button" or node.get("password") == "true" or node.get("editable") == "true":
                continue
            if label(node) in CALL_TYPES and marked_row(node):
                call_types.add(label(node))
            # Never export bare numeric strings, names or arbitrary row descriptions.
            match = re.fullmatch(r"(?:tg|talkgroup) *([1-9][0-9]{0,7})",
                                 normalize(raw.get("content-desc", "")))
            if match and int(match[1]) <= 16777215:
                talkgroups.add(int(match[1]))
    return dict(application="permission_controller" if prompt else "qso_one",
                screen=screen, permission=android.permission_kind(xml) if prompt else None,
                network="dmr" if screen.startswith("dmr_") or screen == "brandmeister_master_picker" else (
                    next(iter(selected)) if len(selected) == 1 else None),
                provider_status=(directory or panel).provider_status if directory or panel else None,
                hangup_available=bool(panel and "disconnect" in panel.targets),
                talkgroup=panel.talkgroup if panel else None,
                connection=panel.connection if panel else "unknown",
                visible_providers=providers, visible_masters=masters,
                provider="brandmeister" if screen == "brandmeister_master_picker" else (
                    next(iter(marked)) if len(marked) == 1 else None),
                call_type=next(iter(call_types)) if len(call_types) == 1 else None,
                visible_talkgroups=sorted(talkgroups),
                visible_networks=sorted(networks), controls=controls, actions=sorted(actions),
                xml=ET.tostring(result, encoding="unicode"))


async def foreground():
    try:
        await android.verify_focus()
        return "app"
    except android.FocusLost as exc:
        if str(exc) != "permission_prompt":
            raise
        return "permission"


async def inspect_screen():
    before = await foreground()
    xml = await android.form_xml(seconds=15)
    if await foreground() != before:
        raise android.FocusLost("focus_changed")
    return snapshot(xml, before == "permission")

PICKER = "which network would you like to start with?"
LABELS.update({PICKER, "update available", "later", "open download page", "get started",
               "qso one", "are you a licensed amateur radio operator?", "yes, i'm licensed",
               "no, not yet", "diagnostics", "include my callsign and account", "privacy policy",
               "sign up", "sign in to your account", "forgot password?", "show password",
               "finish", "skip for now", "skip microphone test", "skip calibration", "start", "start test", "test microphone", "start microphone test",
               "let's set up your microphone", "try again", "continue without a microphone",
               "i'll register later", "choose a different network", "i'm registered",
               "hardware ptt button users", "keep screen on", "skip", "pular", "ignorar"})


def label(n):
    return n.get("content-desc") or n.get("text")


def marked_row(n):
    return "true" in (n.get("selected"), n.get("checked"))


def menu_rows(controls, screen):
    if screen not in MENUS:
        return []
    if screen == "dmr_connection":
        parent = connection_list(controls)
        return [n for n in controls if parent is not None and n["parent"] == parent
                and n["class"] == "Button" and label(n) in PROVIDERS | {"custom server"}]
    provider = screen == "dmr_provider_picker"
    headings = {"network", "rede"} if provider else {"networks", "redes"}
    headers = [n for n in controls if n["class"] == "View" and label(n) in headings]
    if len(headers) != 1:
        return []
    header = headers[0]
    parent = header["parent"] if provider else header["id"]
    if not any(n["id"] == header["parent"] and n["class"] == "ScrollView" for n in controls):
        return []
    names = PROVIDERS if provider else NETWORKS
    return [n for n in controls if n["class"] == "Button" and n["parent"] == parent
            and label(n) in names]


def connection_list(controls):
    # The Network heading scrolls offscreen before Connection becomes visible.
    matches = []
    for n in controls:
        if n["class"] != "ScrollView":
            continue
        children = [c for c in controls if c["parent"] == n["id"]]
        titles = {label(c) for c in children if c["class"] == "View"}
        buttons = {label(c) for c in children if c["class"] == "Button"}
        if "connection" in titles and "edit dmr login" in buttons and "disconnect" in buttons:
            matches.append(n["id"])
    return matches[0] if len(matches) == 1 else None


def classify(controls):
    """Return a screen name and unique, contextual controls for optional steps."""

    titles = {label(n) for n in controls if n["class"] in ("TextView", "View")}
    buttons = [n for n in controls if n["class"] == "Button"]
    labels = {label(n) for n in buttons}
    actions = {}

    def add(key, name):
        matches = [n for n in buttons if label(n) == name]
        if len(matches) == 1 and matches[0].get("enabled") == matches[0].get("clickable") == "true":
            actions[key] = matches[0]

    if "keep screen on" in titles and {"skip", "next"} <= labels:
        add("skip_tour", "skip")
        return "screen_tour", actions
    if any(n.get("password") == "true" for n in controls):
        return ("login" if "sign in" in labels and "sign up" in labels else "unknown"), {}
    fields = [n for n in controls if n["class"] == "EditText" or n.get("editable") == "true"]
    if fields:
        if (len(fields) == 2 and titles.intersection({"add talkgroup", "adicionar talkgroup"})
                and labels in ({"cancel", "add"}, {"cancelar", "adicionar"})):
            return "dmr_add_talkgroup", {}
        if len(fields) == 1 and "dmr" in titles and labels.intersection({"add talkgroup", "adicionar talkgroup"}):
            return "dmr_directory", {}
        return ("network_directory" if labels.intersection({"connect", "conectar"}) and titles.intersection(NETWORKS) else "unknown"), {}
    if "brandmeister master" in titles and any(n["class"] == "ScrollView" for n in controls):
        return "brandmeister_master_picker", {}
    parent = connection_list(controls)
    if parent is not None:
        if any(n["parent"] == parent and label(n) == "master" for n in buttons):
            add("open_master_picker", "master")
        return "dmr_connection", actions
    for screen, prefix in (("network_picker", "network:"), ("dmr_provider_picker", "provider:")):
        rows = menu_rows(controls, screen)
        if len({label(n) for n in rows}) < 2:
            continue
        for row in rows:
            name = label(row)
            if (not marked_row(row) and name not in ("asl", "echo")
                    and len([n for n in buttons if label(n) == name]) == 1
                    and row.get("enabled") == row.get("clickable") == "true"):
                try:
                    android.target(row)
                except android.Problem:
                    continue
                actions[prefix + name] = row
        return screen, actions
    if "update available" in titles and labels == {"later", "open download page"}:
        add("defer_update", "later")
        return "update", actions
    if "qso one" in titles and labels == {"get started"}:
        add("get_started", "get started")
        return "welcome", actions
    if "are you a licensed amateur radio operator?" in titles:
        return "licence", {}
    if "diagnostics" in titles and "include my callsign and account" in titles:
        return "diagnostics", {}
    if "let's set up your microphone" in titles:
        if len(buttons) == 1 and labels == {"finish"}:
            add("finish_mic_test", "finish")
            return "microphone_complete", actions
        skips = labels & {"continue without a microphone", "skip microphone test",
                          "skip calibration", "skip for now", "skip"}
        skip = next(iter(skips)) if len(skips) == 1 else None
        companions = {"try again", "continue", "start", "start test", "test microphone", "start microphone test"}
        if (skip and len(buttons) == len(labels) <= 2 and labels - {skip} <= companions):
            add("skip_mic_test", skip)
        return "microphone_setup", actions
    if PICKER in titles:
        for name in labels.intersection(NETWORKS):
            if name == NETWORKS[name]:
                add("select:" + name, name)
        return "initial_network_picker", actions
    if len(titles.intersection(NETWORKS)) == 1 and "choose a different network" in labels:
        add("defer_registration", "i'll register later")
        return "network_registration", actions
    if "hardware ptt button users" in titles and labels == {"continue"}:
        add("continue_ptt_tip", "continue")
        return "hardware_ptt_tip", actions
    return "unknown", {}


async def advance(action, attempted):
    """Re-read before acting. A failed or delayed transition must never replay a tap."""
    return await apply_step(await inspect_screen(), action, attempted)


def picker_status(report, network):
    rows = [n for n in report["controls"] if n["class"] == "Button" and label(n) == network]
    if not rows:
        return "missing"
    if len(rows) != 1:
        return "ambiguous"
    if "select:" + network not in report["actions"]:
        return "unavailable"
    try:
        android.target(rows[0])
    except android.Problem:
        return "invalid_bounds"
    return "ready"


async def next_setup(network, attempted, *, skip_mic=False, start_mic=False, tour=None):
    """Retry transient observations within the client's 30 second request budget."""
    reader = fast_reader.current.get()
    stats = reader.timings if reader else {}
    before = attempted.copy()
    async with asyncio.timeout(26):
        for attempt in range(3):
            stats["setup_phase"] = "inspect"
            try:
                result = await _next_setup(network, attempted, skip_mic=skip_mic,
                                           start_mic=start_mic, stats=stats, tour=tour)
            except (TimeoutError, MissingHierarchy, asyncio.IncompleteReadError) as error:
                stats["setup_error_phase"] = stats["setup_phase"]
                stats["setup_error"] = type(error).__name__
                # Every input records its screen before dispatch, including Start.
                if attempted != before or attempt == 2:
                    raise
                stats["setup_rechecks"] = stats.get("setup_rechecks", 0) + 1
                await asyncio.sleep(.35)
                continue
            stats["setup_phase"] = "complete"
            return result


def tour_target(report):
    if report["screen"] != "screen_tour" or report["application"] != "qso_one":
        return None
    controls = report["controls"]
    skip = classify(controls)[1].get("skip_tour")
    if not skip or any(n.get("password") == "true" for n in controls):
        return None
    try:
        x, y = android.target(skip)
    except android.Problem:
        return None
    # The directory may remain in the tree behind the tour. Use only a
    # point inside Skip that is clear of every other interactive control.
    left, top, right, bottom = radio.bounds(skip)
    boxes = [radio.bounds(n) for n in controls if n is not skip and n.get("clickable") == "true"]
    if not all(boxes):
        return None
    for px in (x, (left + x)//2, (right + x)//2):
        for py in (y, (top + y)//2, (bottom + y)//2):
            if not any(l <= px < r and t <= py < b for l, t, r, b in boxes):
                return skip["bounds"], px, py
    return None


async def _next_setup(network, attempted, *, skip_mic, start_mic, stats, tour):
    """One guarded action. Allow the first directory to reveal a delayed tour."""
    report = await inspect_screen()
    if tour and tour.get("pending"):
        if report["screen"] not in ("unknown", "screen_tour"):
            tour.clear()
            stats["tour_recovery"] = "dismissed"
        elif report["screen"] == "screen_tour":
            # Never reuse the first tap's coordinates. The card may have
            # moved during its entrance animation. Require two fresh matches.
            candidate = tour_target(report)
            stats["tour_recovery"] = "blocked_target" if not candidate else "settling"
            if candidate:
                await asyncio.sleep(.8)
                report = await inspect_screen()
                if candidate == tour_target(report):
                    await android.verify_focus()
                    tour.clear()
                    attempted.add("tour_retry")
                    stats["tour_recovery"] = "retry_sent"
                    await android.shell(f"input tap {candidate[1]} {candidate[2]}", 3)
                    return {"attempted": "retry_skip_tour", "previous_screen": "screen_tour"}
                if report["screen"] not in ("unknown", "screen_tour"):
                    tour.clear()
                    stats["tour_recovery"] = "dismissed"
                else:
                    stats["tour_recovery"] = "target_changed"
    reader = fast_reader.current.get()
    if (report["screen"] == "initial_network_picker" and report["application"] == "qso_one"
            and report["screen"] not in attempted):
        # The heading can arrive several frames before the network cards.
        deadline = asyncio.get_running_loop().time() + 5
        for checks in range(9):
            status = picker_status(report, network)
            if reader:
                reader.timings["picker_rechecks"] = checks
                reader.timings["picker_status"] = status
            if status == "ready":
                break
            if (not reader or reader.disabled or checks == 8
                    or asyncio.get_running_loop().time() >= deadline):
                return dict(screen=report["screen"], application="qso_one", actions=[],
                            picker_status=status, picker_rechecks=checks)
            await asyncio.sleep(.35)
            report = await inspect_screen()
            if report["screen"] != "initial_network_picker" or report["application"] != "qso_one":
                return dict(screen=report["screen"], application=report["application"],
                            permission=report.get("permission"), actions=[])
    if (network == "dmr" and "hardware_ptt_tip" in attempted
            and "screen_tour" not in attempted and "tour_checked" not in attempted
            and report["screen"] == "dmr_directory" and reader and not reader.disabled):
        stats["setup_phase"] = "tour_inspect"
        until = asyncio.get_running_loop().time() + 3
        for _ in range(6):
            if reader.disabled or asyncio.get_running_loop().time() >= until:
                break
            await asyncio.sleep(.5)
            report = await inspect_screen()
            reader.timings["tour_checks"] = reader.timings.get("tour_checks", 0) + 1
            if report["screen"] != "dmr_directory":
                break
        if report["screen"] == "dmr_directory":
            attempted.add("tour_checked")
    name = report["screen"]
    action = {"welcome": "get_started", "update": "defer_update",
              "microphone_complete": "finish_mic_test",
              "initial_network_picker": "select:" + network,
              "network_registration": "defer_registration",
              "hardware_ptt_tip": "continue_ptt_tip", "screen_tour": "skip_tour"}.get(name)
    if skip_mic and name == "microphone_setup":
        action = "skip_mic_test"
        if reader and name not in attempted:
            stats = reader.timings
            labels = [label(n) for n in report.get("controls", []) if n["class"] == "Button"]
            if action in report["actions"]:
                phase = "skip_available"
            elif any(x in labels for x in ("continue without a microphone", "skip", "skip for now",
                                            "skip microphone test", "skip calibration")):
                phase = "skip_unavailable"
            elif not labels:
                phase = "no_buttons"
            elif "continue" in labels:
                phase = "continue_only"
            elif any(x in labels for x in ("start", "start test", "start microphone test", "test microphone")):
                phase = "start_visible"
            else:
                phase = "other_buttons"
                for node in report.get("controls", []):
                    if node["class"] != "Button":
                        continue
                    key = label(node)
                    if key not in {"cancel", "try again", "finish", "back", "close", "next", "ok"}:
                        key = "unmapped" if key else "unlabelled"
                    if node.get("enabled") != "true" or node.get("clickable") != "true":
                        key += "_inactive"
                    tally = stats.setdefault("mic_other_controls", {})
                    tally[key] = tally.get(key, 0) + 1
            counts = stats.setdefault("mic_skip_observations", {})
            counts[phase] = counts.get(phase, 0) + 1
        # Start and Skip share the same screen but have separate one-shot guards.
        if (start_mic and report["application"] == "qso_one" and not report["actions"]
                and not attempted.intersection({"start_mic_test", "mic_playback", name})):
            controls = report.get("controls", [])
            buttons = [n for n in controls if n["class"] == "Button"]
            if (len(buttons) == 1 and label(buttons[0]) == "start"
                    and classify(controls)[0] == name):
                try:
                    x, y = android.target(buttons[0])
                except android.Problem:
                    pass
                else:
                    await android.verify_focus()
                    attempted.add("start_mic_test")
                    await android.shell(f"input tap {x} {y}", 3)
                    return {"attempted": "start_mic_test", "previous_screen": name}
    if action and action in report["actions"] and name not in attempted:
        stats["setup_phase"] = "prepare_" + action
        result = await apply_step(report, action, attempted, tour=tour)
        if result:
            return result
    return dict(screen=name, permission=report.get("permission"), application=report["application"],
                actions=[], already_attempted=name in attempted)


async def apply_step(result, action, attempted, *, tour=None):
    screen, actions = classify(result["controls"])
    if (result["application"] != "qso_one" or action not in actions
            or screen in attempted or result["screen"] != screen):
        return None
    x, y = android.target(actions[action])
    if action == "skip_mic_test":
        return await skip_microphone(screen, attempted, (x, y))
    reader = fast_reader.current.get()
    stats = reader.timings if reader else {}
    stats["setup_phase"] = "focus_" + action
    await android.verify_focus()
    attempted.add(screen)
    stats["setup_phase"] = "tap_" + action
    try:
        if action == "skip_tour" and tour is not None:
            output = await android.shell(f"input tap {x} {y} && echo QSO_SKIP_OK", 3)
            if output.splitlines()[-1:] == ["QSO_SKIP_OK"]:
                tour["pending"] = True
                stats["tour_recovery"] = "armed"
            else:
                stats["tour_recovery"] = "input_unconfirmed"
        else:
            await android.shell(f"input tap {x} {y}", 3)
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        if action not in ("skip_tour", "continue_ptt_tip"):
            raise
        # The input may already have landed. Never dispatch it again.
        stats["setup_phase"] = "verify_" + action
        if not await confirmed_transition(action):
            raise
        stats["setup_verified_after_timeout"] = action
    return {"attempted": action, "previous_screen": screen}


async def confirmed_transition(action):
    expected = {"dmr_directory", "network_directory"}
    if action == "continue_ptt_tip":
        expected.add("screen_tour")
    previous = None
    async with asyncio.timeout(9):
        for _ in range(5):
            await asyncio.sleep(.35)
            try:
                report = await inspect_screen()
            except (TimeoutError, MissingHierarchy, asyncio.IncompleteReadError):
                previous = None
                continue
            if report["application"] != "qso_one":
                return False
            name = report["screen"]
            if name in expected and name == previous:
                return True
            if name not in expected | {"unknown", "hardware_ptt_tip", "screen_tour"}:
                return False
            previous = name
    return False



async def skip_microphone(screen, attempted, point):
    """Retry inspection only. A timeout after input never permits a second tap."""
    reader = fast_reader.current.get()
    stats = reader.timings if reader else {}
    stats["mic_skip_phase"] = "checking_focus"
    try:
        await android.verify_focus()
    except TimeoutError:
        stats["mic_skip_phase"] = "rechecking_target"
        fresh = await inspect_screen()
        name, actions = classify(fresh["controls"])
        if (fresh["application"] != "qso_one" or fresh["screen"] != screen or name != screen
                or "skip_mic_test" not in actions or android.target(actions["skip_mic_test"]) != point):
            stats["mic_skip_phase"] = "target_changed"
            raise android.Problem("Microphone skip changed")
        await android.verify_focus()
    x, y = point
    attempted.add(screen)
    stats["mic_skip_phase"] = "sending_tap"
    try:
        await android.shell(f"input tap {x} {y}", 3)
    except (TimeoutError, OSError, asyncio.IncompleteReadError):
        stats["mic_skip_phase"] = "checking_picker"
        async with asyncio.timeout(8):
            for _ in range(4):
                await asyncio.sleep(.35)
                try:
                    fresh = await inspect_screen()
                except MissingHierarchy:
                    continue
                if fresh["application"] != "qso_one":
                    break
                if fresh["screen"] == "initial_network_picker":
                    stats["mic_skip_phase"] = "picker_verified"
                    return {"attempted": "skip_mic_test", "previous_screen": screen}
                if fresh["screen"] not in (screen, "unknown"):
                    break
        stats["mic_skip_phase"] = "unconfirmed"
        raise TimeoutError("Microphone skip unconfirmed") from None
    stats["mic_skip_phase"] = "tap_acknowledged"
    return {"attempted": "skip_mic_test", "previous_screen": screen}
