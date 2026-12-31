"""Only fixed commands to the existing Cuttlefish ADB server. No user-supplied shell."""

import asyncio as a
import os
import re
import xml.etree.ElementTree as ET


class Problem(Exception):
    pass


PKG = "com.qsoone.qso_one"
SERIAL = "127.0.0.1:6520"


async def adb_stream(service):
    reader, writer = await a.open_connection("127.0.0.1", 5037)
    try:
        for request in (f"host:transport:{SERIAL}", service):
            b = request.encode()
            writer.write(f"{len(b):04x}".encode() + b)
            await writer.drain()
            if await reader.readexactly(4) != b"OKAY":
                raise Problem("ADB cannot reach Android. Check the disposable guest.")
        return reader, writer
    except BaseException:
        writer.close()
        raise


async def _adb(service, seconds, *, limit=8 * 1024 * 1024, payload=None):
    async with a.timeout(seconds):
        reader, writer = await adb_stream(service)
        try:
            if payload is not None:
                writer.write(payload)
                await writer.drain()
            data = bytearray()
            while chunk := await reader.read(65536):
                data.extend(chunk)
                if len(data) > limit:
                    raise Problem("Android response exceeded the size limit.")
            return bytes(data)
        finally:
            writer.close()


async def shell(cmd, seconds=12):
    return (await _adb("shell:" + cmd, seconds)).decode("utf8", "replace").strip()


async def screen_png():
    # ADB exec-out returns binary data without terminal newline conversion.
    data = await _adb("exec:screencap -p", 12)
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or not data.endswith(b"IEND\xaeB`\x82"):
        raise Problem("Could not capture the Android display. Check ADB screencap.")
    return data


def next_step(xml, licensed=False, private=None, *, inspect_licence=False):
    """Match one observed QSO One screen. Never interact with a form."""
    start, end = xml.find("<hierarchy"), xml.rfind("</hierarchy>")
    if start < 0 or end < start:
        return None
    root = ET.fromstring(xml[start:end + 12])
    titles, buttons, switches = set(), {}, []
    for node in root.iter("node"):
        kind = node.get("class", "").split(".")[-1]
        if kind == "EditText" or node.get("password") == "true" or node.get("editable") == "true":
            return None
        if node.get("package") != PKG:
            if node.get("clickable") == "true":
                return None
            continue
        label = (node.get("text") or node.get("content-desc") or "").strip()
        if kind == "Button":
            if label in buttons:
                return None
            buttons[label] = node
        elif kind == "Switch":
            switches.append(node)
        elif kind == "View" and label:
            titles.add(label)
    name = None
    if "Update available" in titles and buttons.keys() == {"Later", "Open download page"}:
        name = "Later"
    elif {"QSO One", "Amateur radio, reimagined."} <= titles and buttons.keys() == {"Get Started"}:
        name = "Get Started"
    elif ((licensed or inspect_licence) and "Are you a licensed amateur radio operator?" in titles
          and buttons.keys() == {"Yes, I'm licensed", "No, not yet"}):
        name = "Yes, I'm licensed"
    elif (private is not None and {"Diagnostics", "Include my callsign and account"} <= titles
          and buttons.keys() == {"Privacy policy", "Continue"} and len(switches) == 1):
        switch = switches[0]
        if switch.get("checkable") != "true" or switch.get("checked") not in {"true", "false"}:
            return None
        checked = switch.get("checked") == "true"
        name = "Continue" if checked != private else ("Exclude callsign" if private else "Include callsign")
    if not name or (switches and name not in ("Exclude callsign", "Include callsign", "Continue")):
        return None
    target = switches[0] if name.endswith("callsign") else buttons[name]
    if target.get("enabled") != "true" or target.get("clickable") != "true":
        return None
    bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", target.get("bounds", ""))
    if bounds:
        x, y, r, b = map(int, bounds.groups())
        if r > x and b > y:
            if inspect_licence and name == "Yes, I'm licensed":
                return "licence", None
            return name.lower(), ((x + r) // 2, (y + b) // 2)


async def grant_microphone(notify):
    if os.getenv("HEADLESS_MICROPHONE") == "1":
        await notify("Setting QSO One microphone permission")
        reply = await shell(f"pm grant {PKG} android.permission.RECORD_AUDIO"
                            " && echo QSO_MIC_OK", 6)
        if reply.strip() != "QSO_MIC_OK":
            await notify("Android microphone permission unconfirmed")


class StandbyPending(Problem):
    """Fixed diagnostic codes only. No raw screen text."""


def standby_step(xml):
    try:
        step = next_step(xml, inspect_licence=True)
    except ET.ParseError:
        raise StandbyPending("malformed_tree") from None
    if step:
        return step
    if "<hierarchy" not in xml or "<node" not in xml:
        raise StandbyPending("missing_tree")
    if "EditText" in xml or 'password="true"' in xml or 'editable="true"' in xml:
        raise Problem("Unexpected editable form")
    if "Are you a licensed amateur radio operator?" in xml:
        raise StandbyPending("licence_controls_unavailable")
    raise StandbyPending("unrecognized_screen")


async def verify_licence_prompt():
    step = standby_step(await form_xml(seconds=12))
    if step != ("licence", None):
        raise StandbyPending("welcome_visible" if step[0] == "get started" else "update_visible")
    await verify_focus()


async def prepare_standby(notify, attempted):
    # Fast snapshots can exhaust a fixed read count while Flutter is loading.
    # Limit elapsed time instead. No operator decisions are made in standby.
    from fast_reader import current
    reader = current.get()
    stats = reader.timings if reader else {}
    counts = stats["standby_screens"] = {}
    clock = a.get_running_loop().time
    deadline = clock() + 48
    seen = set()
    last = None
    candidate = None
    stalled = clock()
    refreshed = False
    while clock() + .4 < deadline:
        await a.sleep(.4)
        if clock() >= deadline:
            break
        if reader and not reader.disabled and not refreshed and clock() - stalled >= 8:
            # Drop a potentially stale accessibility window once on this
            # guest. No input is repeated and operator choices stay untouched.
            await reader.refresh()
            refreshed = True
            candidate = None
        try:
            async with a.timeout_at(deadline):
                step = standby_step(await form_xml(seconds=12))
        except StandbyPending as exc:
            last = str(exc)
            counts[last] = counts.get(last, 0) + 1
            candidate = None
            continue
        except (TimeoutError, OSError, a.IncompleteReadError):
            if clock() >= deadline:
                stats["standby_deadline"] = True
                break
            counts["read_unavailable"] = counts.get("read_unavailable", 0) + 1
            candidate = None
            continue
        name, point = step
        if name == "licence":
            counts["licence"] = 1
            return
        action = {"get started": "welcome", "later": "update"}[name]
        last = action + "_visible"
        counts[last] = counts.get(last, 0) + 1
        if action in seen or (attempted is not None and action in attempted):
            candidate = None
            continue
        # A first frame may still be animating or about to show an update.
        if candidate != step:
            candidate = step
            continue
        candidate = None
        await verify_focus()
        if a.get_running_loop().time() >= deadline:
            break
        seen.add(action)
        if attempted is not None:
            attempted.add(action)
        await notify("Opening welcome screen" if action == "update" else "Waiting for licence prompt")
        x, y = point
        # Never retry an input, even if its acknowledgement is lost.
        await shell(f"input tap {x} {y}", 3)
        stalled = clock()
    raise StandbyPending(last or "read_unavailable")


async def prepare(notify, *, licensed=False, private=None, attempted=None, standby=False):
    await notify("Checking Android")
    try:
        for _ in range(10):
            if await shell("getprop sys.boot_completed") == "1":
                break
            await a.sleep(1)
        else:
            raise Problem("Android is still starting. Try again shortly.")
        await shell("input keyevent KEYCODE_WAKEUP")
        await shell("wm dismiss-keyguard")
        notifications = "disabled"
        if os.getenv("HEADLESS_NOTIFICATIONS") == "1":
            await notify("Setting QSO One notification permission")
            # ADB's legacy shell does not supply an exit status. Require a
            # positive marker, then let screen inspection catch any prompt.
            try:
                reply = await shell(
                    f"pm grant {PKG} android.permission.POST_NOTIFICATIONS"
                    " && echo QSO_NOTIFICATION_OK", 6)
                notifications = ("command_ok" if reply.strip() == "QSO_NOTIFICATION_OK"
                                 else "unconfirmed")
            except (TimeoutError, OSError, Problem, a.IncompleteReadError):
                notifications = "unconfirmed"
        if not standby:
            await grant_microphone(notify)
        await notify("Opening QSO One")
        result = await shell(f"am start -W -n {PKG}/.MainActivity", 30)
        if "Error" in result or "Exception" in result:
            raise Problem("QSO One could not start. Check the APK in Cuttlefish.")
    except (OSError, a.IncompleteReadError):
        raise Problem(
            "ADB is unavailable. Run the ADB reconnect command in the guide."
        ) from None
    if os.getenv("RELAY_DIALOG_PROBE") == "1" and os.getenv("HEADLESS_SETUP") != "1":
        return notifications  # Leave onboarding to the operator during a diagnostic session.
    await advance_setup(notify, licensed=licensed, private=private, attempted=attempted, standby=standby)
    return notifications


async def advance_setup(notify, *, licensed, private, attempted, standby=False):
    await notify("Preparing your screen")
    if standby:
        return await prepare_standby(notify, attempted)
    guided = os.getenv("HEADLESS_SETUP") == "1"
    deadline = a.get_running_loop().time() + (48 if guided else 26)
    seen = set()
    retries = 2
    for _ in range(20 if guided else 8):
        try:
            if a.get_running_loop().time() >= deadline:
                break
            await a.sleep(.25 if guided else .6)
            xml = await form_xml(seconds=12 if guided else 6)
            step = next_step(xml, licensed, private)
            if not step or step[0] in seen:
                from fast_reader import current
                reader = current.get()
                if reader and not reader.disabled and "EditText" not in xml and 'password="true"' not in xml:
                    # Fast reads can land in a Flutter animation.
                    continue
                # A previous screen may still be visible during a transition.
                # Never tap it twice or poll an editable form.
                if (retries and "EditText" not in xml
                        and (step or "<hierarchy" not in xml or "<node" not in xml)):
                    retries -= 1
                    continue
                break
            name, (x, y) = step
            seen.add(name)
            focus = await shell("dumpsys window | grep mCurrentFocus", 3)
            if not re.search(r"\s" + re.escape(PKG) + "/", focus):
                break
            if attempted is not None and name in ("later", "get started"):
                attempted.add("update" if name == "later" else "welcome")
            if name == "yes, i'm licensed":
                await notify("Confirming your licence in QSO One")
            elif name == "exclude callsign":
                await notify("Turning off callsign and account reporting")
            elif name == "include callsign":
                await notify("Including callsign and account in diagnostics")
            elif name == "continue":
                await notify("Applying your diagnostics choice")
            await shell(f"input tap {x} {y}", 3)
        except (ET.ParseError, TimeoutError, OSError, Problem, a.IncompleteReadError):
            break


def login_form(xml):
    """Match the observed English sign-in page, excluding registration and popups."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    fields, submit, labels = [], [], set()
    selected_login = False
    for node in root.iter("node"):
        kind = node.get("class", "").split(".")[-1]
        if node.get("package") != PKG:
            if node.get("clickable") == "true":
                return None
            continue
        if kind == "EditText":
            fields.append(node)
            continue
        label = (node.get("text") or node.get("content-desc") or "").strip()
        labels.add(label)
        if kind == "Button":
            if label == "Sign In" and not fields and node.get("selected") == "true":
                selected_login = True
            if (label == "Sign in to your account" or
                    (label == "Sign In" and selected_login and len(fields) == 2 and node.get("selected") != "true")):
                submit.append(node)
            elif label == "Sign Up" and node.get("selected") == "true":
                return None
            elif label not in {"Sign In", "Sign Up", "Show password", "Forgot password?"}:
                return None
    if (len(submit) != 1 or [n.get("password") for n in fields] != ["false", "true"]
            or not {"Email", "Password", "Forgot password?", "Show password"} <= labels):
        return None
    return fields + submit


def target(node):
    bounds = re.fullmatch(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
    if not bounds or node.get("clickable") != "true" or node.get("enabled") != "true":
        raise Problem("Unavailable control")
    x, y, r, b = map(int, bounds.groups())
    if x >= r or y >= b:
        raise Problem("Invisible control")
    return (x + r) // 2, (y + b) // 2


async def form_xml(seconds=6):
    from fast_reader import current
    reader = current.get()
    if reader:
        text = await reader.read()
        if text is not None:
            return text
        reader.timings["legacy_reads"] = reader.timings.get("legacy_reads", 0) + 1
    return await shell("""umask 077
f=$(mktemp /data/local/tmp/relay.XXXXXX) || exit 1
trap 'rm -f "$f"' EXIT
uiautomator dump "$f" >/dev/null 2>&1 && cat "$f" """, seconds)


async def login_screen():
    return login_form(await form_xml(seconds=12 if os.getenv("HEADLESS_SETUP") == "1" else 6))


class FocusLost(Problem):
    """Report only a fixed category. Never return window titles."""


async def verify_focus():
    focus = await shell("dumpsys window | grep mCurrentFocus", 3)
    if not re.search(r"\s" + re.escape(PKG) + "/", focus):
        category = "other_window"
        if not focus.strip() or "mCurrentFocus=null" in focus:
            category = "no_focus"
        elif "permissioncontroller" in focus:
            category = "permission_prompt"
        elif "com.android.systemui" in focus:
            category = "system_ui"
        raise FocusLost(category)


async def sign_in(load, keyboard, notify):
    form = await login_screen()
    if not form:
        # Unknown prompt or different app version. No credentials loaded.
        raise Problem("Unexpected login screen")
    await notify("Signing in to QSO One")
    for index in (0, 1):
        field = form[index]
        if field.get("text", "").strip() not in ("", ("Email", "Password")[index]):
            raise Problem("Field not empty")
        x, y = target(field)
        await verify_focus()
        await shell(f"input tap {x} {y}", 3)
        await a.sleep(.3)
        form = await login_screen()
        if not form or form[index].get("focused") != "true":
            raise Problem("Wrong field")
        await verify_focus()
        if not await keyboard({"text": load()[index]}):
            raise Problem("Input unavailable")
        await a.sleep(.25)
        if "mInputShown=true" in await shell("dumpsys input_method | grep mInputShown", 3):
            await verify_focus()
            await shell("input keyevent KEYCODE_BACK", 3)
            await a.sleep(.3)
        form = await login_screen()
        if not form or form[0].get("text") != load()[0]:
            raise Problem("Email mismatch")
    x, y = target(form[2])
    await verify_focus()
    await shell(f"input tap {x} {y}", 3)
    await notify("Waiting for the QSO One login form to close")
    # Keep display and controls disconnected until two consecutive clean snapshots.
    # This detects form dismissal, not server-side authentication success.
    clean = 0
    for _ in range(5):
        await a.sleep(.55)
        xml = await form_xml()
        tree = ET.fromstring(xml)
        try:
            await verify_focus()
        except FocusLost as exc:
            if str(exc) != "permission_prompt" or permission_kind(xml) != "microphone":
                raise
            if any(n.get("password") == "true" for n in tree.iter("node")):
                raise
            clean += 1
            if clean == 2:
                return
            continue
        nodes = [n for n in tree.iter("node") if n.get("package") == PKG]
        if (not nodes or any(n.get("password") == "true" or
                n.get("class", "").endswith("EditText") or
                (n.get("text") or n.get("content-desc")) in {"Show password", "Sign in to your account"}
                for n in nodes)):
            clean = 0
            continue
        clean += 1
        if clean == 2:
            return
    raise Problem("Sign-in not confirmed")


def permission_kind(xml):
    """Classify only a system dialog naming QSO One. No raw labels leave here."""
    try:
        tree = ET.fromstring(xml)
    except ET.ParseError:
        return "unknown"
    controllers = {"com.android.permissioncontroller", "com.google.android.permissioncontroller"}
    kinds = set()
    for node in tree.iter("node"):
        package = node.get("package")
        if package not in controllers or node.get("visible-to-user") == "false":
            continue
        if node.get("resource-id") != package + ":id/permission_message":
            continue
        label = " ".join((node.get("text") or node.get("content-desc") or "").casefold().split())
        if not re.search(r"\bqso\s*one\b", label):
            return "unknown"
        for kind, pattern in (
            ("notifications", r"\bnotifications?\b|\bnotificaç(?:ão|ões)\b"),
            ("microphone", r"\bmicrophone\b|\brecord audio\b|\bmicrofone\b|\bgravar (?:o )?áudio\b"),
            ("nearby_devices", r"\bnearby devices\b|\bdispositivos (?:próximos|nas proximidades)\b"),
            ("location", r"\blocation\b|\blocalização\b"),
            ("camera", r"\bc[aâ]m[ae]ra\b"),
        ):
            if re.search(pattern, label):
                kinds.add(kind)
    return kinds.pop() if len(kinds) == 1 else "unknown"


async def diagnose_permission():
    """Inspect an already detected prompt and check that focus did not leave it."""
    try:
        xml = await form_xml()
        await verify_focus()
    except FocusLost as exc:
        if str(exc) == "permission_prompt":
            return permission_kind(xml)
    except (Problem, OSError, a.IncompleteReadError):
        pass
    return "unknown"


def setup_meter(data):
    """Recognize only the narrow progress track on the observed 720x1348 wizard."""
    import struct
    offset = len(data) - 720 * 1348 * 4
    if offset not in (12, 16) or struct.unpack_from("<III", data) not in (
            (720, 1348, 1), (720, 1348, 2)):
        return None
    # Exclude the icon, action buttons and rounded ends of the bar.
    green = 0
    for x in range(40, 680, 4):
        pos = offset + 4 * (443 * 720 + x)
        r, g, b = data[pos:pos+3]
        if g > 100 and g > r + 35 and g > b + 25:
            green += 1
        elif not (abs(r-33) <= 12 and abs(g-40) <= 12 and abs(b-64) <= 12):
            return None
    return round(100 * green / 160)


def recording_status(dump):
    # Avoid historical configuration entries and other packages.
    for line in dump.splitlines():
        if not re.search(r"\bactive\??\s*[:=]?\s*true\b", line, re.I):
            continue
        if not re.search(r"(?<![\w.])" + re.escape(PKG) + r"(?![\w.])", line):
            continue
        flag = re.search(r"\bsilenced\??\s*[:=]?\s*(true|false)\b", line, re.I)
        if flag:
            return "silenced" if flag[1].lower() == "true" else "unsilenced"
        return "active"
    return "unknown"


async def sample_setup(progress):
    """Optional read-only sampling. Never export pixels or Android log text."""
    try:
        await verify_focus()
        status = recording_status(await shell("dumpsys audio | grep -F " + PKG, 3))
        progress["androidRecorder"] = status
        if status != "unknown":
            progress[status + "Seen"] = True
        level = setup_meter(await _adb("exec:screencap", 4))
        if level is not None:
            progress["meterSamples"] = progress.get("meterSamples", 0) + 1
            progress["meterMaxPct"] = max(level, progress.get("meterMaxPct", 0))
    except (Problem, TimeoutError, OSError, a.IncompleteReadError):
        progress["probeMisses"] = progress.get("probeMisses", 0) + 1
