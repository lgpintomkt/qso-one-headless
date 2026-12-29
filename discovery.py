"""Allowlisted foreground snapshots and explicit onboarding actions."""
import re
import xml.etree.ElementTree as ET

import android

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
CLASSES = set("View Button TextView EditText ImageButton ImageView Switch CheckBox RadioButton "
              "Spinner ScrollView FrameLayout ListView RecyclerView ViewGroup LinearLayout SeekBar".split())
CONTROLLERS = {"com.android.permissioncontroller", "com.google.android.permissioncontroller"}


def snapshot(xml, prompt=False):
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        raise android.Problem("No hierarchy") from None
    if tree.tag != "hierarchy":
        raise android.Problem("Unexpected hierarchy")
    packages = CONTROLLERS if prompt else {android.PKG}
    result = ET.Element("hierarchy")
    controls = []
    networks = set()
    selected = set()

    def normalize(value):
        return " ".join(value.casefold().replace("’", "'").split())

    initial = not prompt and any(
        n.get("package") == android.PKG and n.get("visible-to-user") != "false"
        and n.get("class", "").endswith(".View")
        and normalize(n.get("content-desc", "")) == PICKER for n in tree.iter("node"))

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
                if initial and kind == "Button" and key == "content-desc" and not private:
                    for name in NETWORKS.values():
                        if value.startswith((name + " ", name + ", ", name + ": ")):
                            value = name
                            break
                if value:
                    attrs[key] = value if not private and value in LABELS else "[redacted]"
                    if not prompt and attrs[key] in NETWORKS:
                        name = NETWORKS[value]
                        networks.add(name)
                        if "true" in (attrs.get("selected"), attrs.get("checked")):
                            selected.add(name)
            controls.append(dict(attrs, parent=parent.get("id")))
            visit(node, ET.SubElement(parent, "node", attrs))

    visit(tree, result)
    if not controls:
        raise android.Problem("No visible nodes")
    screen = "permission_prompt" if prompt else "unknown"
    actions = {}
    if not prompt:
        screen, actions = classify(controls)
    if screen == "unknown" and len(networks) >= 3:
        screen = "network_picker"
    return dict(application="permission_controller" if prompt else "qso_one",
                screen=screen, permission=android.permission_kind(xml) if prompt else None,
                network=next(iter(selected)) if len(selected) == 1 else None,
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
    xml = await android.form_xml()
    if await foreground() != before:
        raise android.FocusLost("focus_changed")
    return snapshot(xml, before == "permission")

PICKER = "which network would you like to start with?"
LABELS.update({PICKER, "update available", "later", "open download page", "get started",
               "qso one", "are you a licensed amateur radio operator?", "yes, i'm licensed",
               "no, not yet", "diagnostics", "include my callsign and account", "privacy policy",
               "sign up", "sign in to your account", "forgot password?", "show password",
               "let's set up your microphone", "try again", "continue without a microphone",
               "i'll register later", "choose a different network", "i'm registered",
               "hardware ptt button users", "keep screen on", "skip", "pular", "ignorar"})


def classify(controls):
    """Return a screen name and unique, contextual controls for optional steps."""
    def label(n):
        return n.get("content-desc") or n.get("text")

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
    if any(n["class"] == "EditText" or n.get("editable") == "true" for n in controls):
        return ("network_directory" if labels.intersection({"connect", "conectar"}) and titles.intersection(NETWORKS) else "unknown"), {}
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
        if labels == {"try again", "continue without a microphone"}:
            add("skip_mic_test", "continue without a microphone")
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
    result = await inspect_screen()
    screen, actions = classify(result["controls"])
    if (result["application"] != "qso_one" or action not in actions
            or screen in attempted or result["screen"] != screen):
        return None
    x, y = android.target(actions[action])
    await android.verify_focus()
    attempted.add(screen)
    await android.shell(f"input tap {x} {y}", 3)
    return {"attempted": action, "previous_screen": screen}
