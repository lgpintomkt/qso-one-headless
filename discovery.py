"""Read-only, allowlisted snapshots of the foreground accessibility hierarchy."""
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
                value = " ".join(node.get(key, "").casefold().split())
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
    if len(networks) >= 3:
        screen = "network_picker"
    return dict(application="permission_controller" if prompt else "qso_one",
                screen=screen, permission=android.permission_kind(xml) if prompt else None,
                network=next(iter(selected)) if len(selected) == 1 else None,
                visible_networks=sorted(networks), controls=controls,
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
