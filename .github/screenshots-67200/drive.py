#!/usr/bin/env python3
"""Before/after captures of the Status checks picker in German and Swedish (pingdotgg/t3code#67200).

Runs inside reactivecircus/android-emulator-runner. One local `t3 serve` server named MacBook is
paired in the dev client through its pairing form, the app language is picked in Settings ->
Language, and Settings -> Providers -> Advanced -> Status checks is opened. Before is main's
catalogs; after swaps in the PR's two lines per catalog and rebundles.
"""

import base64
import json
import os
import re
import signal
import socket
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WORK = "/tmp/shots"
OUT = os.path.join(WORK, "out")
DEBUG = os.path.join(WORK, "debug")
PKG = "com.t3tools.t3code.dev"
SCHEME = "t3code-dev"
METRO_PORT = 8081
SERIAL = os.environ.get("ANDROID_SERIAL", "emulator-5554")
ADB = os.path.join(os.environ["ANDROID_HOME"], "platform-tools", "adb")

# The PR's lines (de-sv-status-check-interval-label, adbe001583), keyed by catalog.
AFTER_LINES = {
    "apps/mobile/src/i18n/translations/de.json": {
        "e057f123111a678b": '[["count", "plural", { "one": "Jede Minute", "other": ["Alle ", ["count"], " Minuten"] }]]',
        "f0dc72d44eabad5a": '[["count", "plural", { "one": "Jede Sekunde", "other": ["Alle ", ["count"], " Sekunden"] }]]',
    },
    "apps/mobile/src/i18n/translations/sv.json": {
        "e057f123111a678b": '[["count", "plural", { "one": "Varje minut", "other": ["Med ", ["count"], " minuters mellanrum"] }]]',
        "f0dc72d44eabad5a": '[["count", "plural", { "one": "Varje sekund", "other": ["Med ", ["count"], " sekunders mellanrum"] }]]',
    },
}

LANGUAGES = {
    "de": {"name": "Deutsch", "label": "Statusprüfungen", "section": "Erweitert"},
    "sv": {"name": "Svenska", "label": "Statuskontroller", "section": "Avancerat"},
}

EXPECTED = {
    ("before", "de"): ["Every 1 minute", "Every 5 minutes"],
    ("before", "sv"): ["Every 1 minute", "Every 5 minutes"],
    ("after", "de"): ["Jede Minute", "Alle 5 Minuten", "Alle 15 Minuten"],
    ("after", "sv"): ["Varje minut", "Med 5 minuters mellanrum", "Med 15 minuters mellanrum"],
}

RESULTS = []
step_counter = [0]


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def run(args, check=True, env=None, cwd=REPO, timeout=600):
    result = subprocess.run(
        args, cwd=cwd, env=env, timeout=timeout,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"{args} failed ({result.returncode}): {result.stdout[-2000:]}")
    return result.stdout or ""


def adb(*args, check=True):
    return run([ADB, "-s", SERIAL, *args], check=check, timeout=120)


def shell(command, check=True):
    return adb("shell", command, check=check)


# ---------- T3 server ----------


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def wait_port(port, label, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.5)
    raise RuntimeError(f"{label} did not listen on {port}")


class Environment:
    def __init__(self, label):
        self.label = label
        self.base = os.path.join(WORK, "env", label.lower())
        self.userdata = os.path.join(self.base, "userdata")
        self.workspace = os.path.join(self.base, "workspace", "demo")
        self.bin = os.path.join(self.base, "bin")
        self.port = free_port()
        self.process = None
        for directory in (self.userdata, self.workspace, self.bin):
            os.makedirs(directory, exist_ok=True)
        probe = (
            "#!/bin/sh\n"
            f'if [ "$1" = "--get" ] && [ "$2" = "ComputerName" ]; then echo {label}; exit 0; fi\n'
            f'if [ "$1" = "--pretty" ]; then echo {label}; exit 0; fi\n'
            "exit 1\n"
        )
        for name in ("scutil", "hostnamectl"):
            path = os.path.join(self.bin, name)
            with open(path, "w") as handle:
                handle.write(probe)
            os.chmod(path, 0o755)

    def start(self):
        env = dict(os.environ)
        env["PATH"] = self.bin + ":" + env["PATH"]
        logfile = open(os.path.join(DEBUG, f"server-{self.label}.log"), "a")
        self.process = subprocess.Popen(
            [
                "node", "apps/server/src/bin.ts", "serve",
                "--host", "0.0.0.0", "--port", str(self.port),
                "--base-dir", self.base, "--no-browser", "--log-level", "warn",
                self.workspace,
            ],
            cwd=REPO, env=env, stdout=logfile, stderr=subprocess.STDOUT,
        )
        wait_port(self.port, self.label)
        deadline = time.time() + 60
        while not os.path.exists(os.path.join(self.userdata, "environment-id")):
            if time.time() > deadline:
                raise RuntimeError(f"{self.label} wrote no environment id")
            time.sleep(0.5)
        log(f"{self.label} listening on {self.port}")

    def stop(self):
        if self.process is None:
            return
        self.process.send_signal(signal.SIGINT)
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process = None

    def pairing_url(self):
        output = run(
            ["node", "apps/server/src/bin.ts", "auth", "pairing", "create", "--base-dir", self.base, "--json"],
            env={**os.environ, "NO_COLOR": "1"},
        )
        credential = json.loads(output[output.index("{") : output.rindex("}") + 1])["credential"]
        return f"http://10.0.2.2:{self.port}/#" + urllib.parse.urlencode({"token": credential})


# ---------- device ----------


def dump_ui(name=None):
    xml = ""
    for _ in range(4):
        output = shell("uiautomator dump /sdcard/ui.xml", check=False)
        if "dumped" in output:
            xml = adb("exec-out", "cat", "/sdcard/ui.xml", check=False)
            break
        time.sleep(1)
    if name:
        with open(os.path.join(DEBUG, f"{name}.xml"), "w") as handle:
            handle.write(xml)
    try:
        return ET.fromstring(xml[xml.index("<?xml") :])
    except (ET.ParseError, ValueError):
        return None


def node_texts(root):
    if root is None:
        return []
    texts = []
    for node in root.iter("node"):
        for key in ("text", "content-desc"):
            value = node.get(key)
            if value:
                texts.append(value)
    return texts


def screen_text(root):
    return "\n".join(node_texts(root))


def find(root, pattern, attrs=("content-desc", "text"), last=False):
    if root is None:
        return None
    regex = re.compile(pattern, re.S)
    for attr in attrs:
        nodes = list(root.iter("node"))
        for node in reversed(nodes) if last else nodes:
            value = (node.get(attr) or "").strip()
            if value and regex.fullmatch(value):
                match = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", node.get("bounds", ""))
                if match:
                    x1, y1, x2, y2 = map(int, match.groups())
                    if x2 > x1 and y2 > y1:
                        return ((x1 + x2) // 2, (y1 + y2) // 2)
    return None


def swipe_up():
    shell("input swipe 540 1700 540 700 400")
    time.sleep(1.5)


def wait_for(pattern, timeout=60, name=None, attrs=("content-desc", "text"), scroll=False):
    deadline = time.time() + timeout
    root = None
    attempts = 0
    while time.time() < deadline:
        root = dump_ui()
        if dismiss_system_dialog(root):
            continue
        point = find(root, pattern, attrs)
        if point:
            return point, root
        attempts += 1
        if scroll and attempts % 2 == 0:
            swipe_up()
        time.sleep(1.5)
    debug(name or "missing")
    raise RuntimeError(f"'{pattern}' not on screen. Visible: {node_texts(root)[:80]}")


def wait_text(substring, timeout=45):
    deadline = time.time() + timeout
    root = None
    while time.time() < deadline:
        root = dump_ui()
        if dismiss_system_dialog(root):
            continue
        if substring in screen_text(root):
            return root
        time.sleep(1.5)
    return root


def tap(point):
    shell(f"input tap {point[0]} {point[1]}")


def tap_text(pattern, timeout=60, attrs=("content-desc", "text"), scroll=False):
    point, _ = wait_for(pattern, timeout, attrs=attrs, scroll=scroll)
    tap(point)
    time.sleep(1.5)


def screencap(path):
    png = subprocess.run(
        [ADB, "-s", SERIAL, "exec-out", "screencap", "-p"], stdout=subprocess.PIPE, check=True
    ).stdout
    with open(path, "wb") as handle:
        handle.write(png)


def debug(name):
    step_counter[0] += 1
    stem = f"{step_counter[0]:03d}-{name}"
    try:
        screencap(os.path.join(DEBUG, stem + ".png"))
        root = dump_ui(stem)
        log(f"[debug {stem}] texts: {node_texts(root)[:60]}")
    except Exception as error:  # noqa: BLE001 - debugging must not end the run
        log(f"[debug {stem}] failed: {error}")


def open_link(path):
    shell(f"am start -W -a android.intent.action.VIEW -d '{SCHEME}://{path}' {PKG}")
    time.sleep(4)
    dismiss_dev_menu()


def launch_app():
    shell(f"am force-stop {PKG}")
    time.sleep(1)
    metro = urllib.parse.quote(f"http://127.0.0.1:{METRO_PORT}", safe="")
    shell(
        "am start -W -a android.intent.action.VIEW -d "
        f"'{SCHEME}://expo-development-client/?url={metro}&disableOnboarding=1&disableFab=1&disableAutoLaunch=1' {PKG}"
    )
    deadline = time.time() + 300
    while time.time() < deadline:
        time.sleep(4)
        dismiss_dev_menu()
        texts = node_texts(dump_ui())
        joined = "\n".join(texts)
        if len(texts) >= 3 and not any(word in joined for word in ("Bundling", "Loading from", "Downloading", "Connecting to")):
            break
    time.sleep(4)
    dismiss_dev_menu()
    debug("launched")


def dismiss_system_dialog(root):
    """Closes an "isn't responding" dialog (the launcher on a busy runner); True if one was up."""
    if root is None or "isn't responding" not in screen_text(root):
        return False
    point = find(root, r"Close app") or find(root, r"Wait")
    log("dismissing:", [t for t in node_texts(root) if "responding" in t])
    if point:
        tap(point)
    time.sleep(2)
    return True


def dismiss_dev_menu():
    root = dump_ui()
    if dismiss_system_dialog(root):
        root = dump_ui()
    if root is not None and "Runtime version" in screen_text(root):
        point = find(root, r"Close")
        if point:
            tap(point)
        else:
            shell("input keyevent 4")
        time.sleep(2)


def disable_dev_menu_gestures():
    preferences = (
        '<?xml version="1.0" encoding="utf-8" standalone="yes" ?><map>'
        '<boolean name="motionGestureEnabled" value="false" />'
        '<boolean name="touchGestureEnabled" value="false" />'
        '<boolean name="keyCommandsEnabled" value="false" /></map>'
    )
    encoded = base64.b64encode(preferences.encode()).decode()
    shell(
        f"run-as {PKG} sh -c 'mkdir -p shared_prefs && printf %s {encoded} | base64 -d > "
        "shared_prefs/expo.modules.devmenu.sharedpreferences.xml'",
        check=False,
    )


# ---------- Metro and catalogs ----------


def use_after_catalogs():
    for catalog, lines in AFTER_LINES.items():
        path = os.path.join(REPO, catalog)
        with open(path) as handle:
            text = handle.read()
        for key, value in lines.items():
            text, count = re.subn(rf'^  "{key}": .*?(,?)$', lambda m: f'  "{key}": {value}{m.group(1)}', text, flags=re.M)
            if count != 1:
                raise RuntimeError(f"{catalog}: {key} matched {count} lines")
        json.loads(text)
        with open(path, "w") as handle:
            handle.write(text)
        log(f"catalog: {catalog} now has the PR's lines")


def warm_bundle(phase):
    url = f"http://127.0.0.1:{METRO_PORT}/apps/mobile/index.bundle?platform=android&dev=true&minify=false"
    for attempt in range(3):
        try:
            started = time.time()
            with urllib.request.urlopen(url, timeout=1200) as response:
                body = response.read().decode("utf-8", "replace")
            has_after = "minuters mellanrum" in body
            log(f"bundle ({time.time() - started:.0f}s): {len(body)} bytes; has the PR's Swedish: {has_after}")
            return has_after == (phase == "after")
        except Exception as error:  # noqa: BLE001
            log(f"bundle attempt {attempt}: {error}")
            time.sleep(10)
    return False


def start_metro(clear=False):
    env = {**os.environ, "APP_VARIANT": "development", "EXPO_NO_GIT_STATUS": "1", "CI": "1", "NODE_ENV": "development"}
    logfile = open(os.path.join(DEBUG, "metro.log"), "a")
    process = subprocess.Popen(
        ["pnpm", "exec", "expo", "start", "--dev-client", "--scheme", SCHEME, "--port", str(METRO_PORT), *(["--clear"] if clear else [])],
        cwd=os.path.join(REPO, "apps/mobile"), env=env, stdout=logfile, stderr=subprocess.STDOUT,
    )
    wait_port(METRO_PORT, "Metro", timeout=300)
    return process


# ---------- the picker ----------


def pick_language(language):
    open_link("settings/language")
    tap_text(re.escape(LANGUAGES[language]["name"]), timeout=40, scroll=True)
    time.sleep(4)
    debug(f"language-{language}")


def open_status_checks(phase, language):
    info = LANGUAGES[language]
    open_link("settings/provider-accounts")
    time.sleep(6)
    debug(f"providers-{phase}-{language}")
    label = re.escape(info["label"])
    point, root = wait_for(rf"{label}, .*", timeout=90, attrs=("content-desc",), scroll=True, name=f"no-row-{phase}-{language}")
    # Keep the row clear of the bottom edge so the menu opens on screen.
    if point[1] > 1700:
        shell("input swipe 540 1500 540 900 600")
        time.sleep(2)
        point, root = wait_for(rf"{label}, .*", timeout=30, attrs=("content-desc",))
    screencap(os.path.join(DEBUG, f"row-{phase}-{language}.png"))
    dump_ui(f"row-{phase}-{language}")
    tap(point)
    time.sleep(3)


def capture(phase, language):
    expected = EXPECTED[(phase, language)]
    open_status_checks(phase, language)
    root = wait_text(expected[0], timeout=20)
    found = {text: text in screen_text(root) for text in expected}
    name = f"{language}-{phase}.png"
    screencap(os.path.join(OUT, name))
    dump_ui(f"final-{language}-{phase}")
    menu = [t for t in node_texts(root)]
    RESULTS.append({"file": name, "expected": found, "texts": menu[:40]})
    log(f"captured {name}: {found}")
    shell("input keyevent 4")
    time.sleep(2)


def guarded(label, action):
    try:
        action()
    except Exception as error:  # noqa: BLE001 - one shot failing must not hide the others
        log(f"SHOT FAILED {label}: {error}")
        debug(f"failed-{label}")
        RESULTS.append({"shot": label, "error": str(error)})


def pair(environment):
    pairing = urllib.parse.quote(environment.pairing_url(), safe="")
    open_link(f"connections/new?mode=direct&pairingUrl={pairing}")
    time.sleep(3)
    debug(f"pair-form-{environment.label}")
    try:
        point, _ = wait_for(r"Add environment", 60, attrs=("content-desc",))
        tap(find(dump_ui(), r"Add environment", ("content-desc",), last=True) or point)
        time.sleep(10)
        if environment.label not in screen_text(wait_text(environment.label, 20)):
            open_link("settings/environments")
            time.sleep(3)
        if environment.label not in screen_text(dump_ui()):
            raise RuntimeError("not paired after the form's button")
    except RuntimeError as error:
        log(f"pairing form button not found ({error}); using the autoConnect link")
        open_link(f"connections/new?mode=direct&autoConnect=1&pairingUrl={pairing}")
    time.sleep(10)
    debug(f"paired-{environment.label}")


def settle_device():
    for _ in range(90):
        if shell("getprop sys.boot_completed", check=False).strip() == "1":
            break
        time.sleep(2)
    # The launcher is slow to answer right after boot on the runner; clear its dialogs first.
    deadline = time.time() + 120
    quiet = 0
    while time.time() < deadline and quiet < 3:
        quiet = 0 if dismiss_system_dialog(dump_ui()) else quiet + 1
        time.sleep(5)
    shell("input keyevent 3", check=False)


def main():
    for directory in (OUT, DEBUG):
        os.makedirs(directory, exist_ok=True)
    settle_device()
    install = run(
        ["node", "scripts/mobile-native-client.ts", "ensure", "android", SERIAL],
        env={**os.environ, "T3_NATIVE_CLIENT_BUILD": "local", "T3_NATIVE_CLIENT_CACHE": "off"},
        check=False,
        timeout=3600,
    )
    log("ensure android:\n" + install[-3000:])
    shell(f"pm grant {PKG} android.permission.POST_NOTIFICATIONS", check=False)
    disable_dev_menu_gestures()
    adb("reverse", f"tcp:{METRO_PORT}", f"tcp:{METRO_PORT}")
    macbook = Environment("MacBook")
    macbook.start()

    metro = start_metro()
    try:
        warm_bundle("before")
        launch_app()
        pair(macbook)
        for phase in ("before", "after"):
            if phase == "after":
                use_after_catalogs()
                # Metro's watcher misses the rewrite on the runner; a cleared restart rebundles it.
                metro.terminate()
                metro.wait(timeout=60)
                time.sleep(3)
                metro = start_metro(clear=True)
                for _ in range(12):
                    time.sleep(10)
                    if warm_bundle("after"):
                        break
                launch_app()
            for language in ("de", "sv"):
                guarded(f"{phase}-{language}", lambda: (pick_language(language), capture(phase, language)))
    except Exception as error:  # noqa: BLE001
        log(f"RUN FAILED: {error}")
        debug("run-failed")
        RESULTS.append({"shot": "setup", "error": str(error)})
    finally:
        with open(os.path.join(OUT, "results.json"), "w") as handle:
            json.dump(RESULTS, handle, indent=2, ensure_ascii=False)
        log(json.dumps(RESULTS, indent=2, ensure_ascii=False))
        metro.terminate()
        macbook.stop()


if __name__ == "__main__":
    main()
