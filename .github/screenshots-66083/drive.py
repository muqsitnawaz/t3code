#!/usr/bin/env python3
"""Before/after captures of three German Tools-page lines (pingdotgg/t3code#66083).

Runs inside reactivecircus/android-emulator-runner. Two local `t3 serve` servers named
MacBook and Linux are paired in the dev client through its pairing form, the app follows the
device locale (de-DE), and each state is reached on the real servers:

- couldn't check: the environment's secret store is unreadable (a header secret file with mode
  000), so its MCP gateway read fails while it stays connected.
- gateway off: the server runs under a managed policy with `limits.mcpGateway: false`
  (T3CODE_DEV_MANAGED_POLICY_PATH, honored by source builds), with an OAuth HTTP server
  (Linear's) configured.
- remove: the Remove server confirmation on a server's page.
"""

import base64
import http.server
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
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
DOCS_PORT = 47900
SERIAL = os.environ.get("ANDROID_SERIAL", "emulator-5554")
ADB = os.path.join(os.environ["ANDROID_HOME"], "platform-tools", "adb")
CATALOG = "apps/mobile/src/i18n/translations/de.json"
BEFORE_SHA = "5fd4c177f07d29bd2735f46865965d0f841f87f9"
AFTER_SHA = "3e621db674395d994f29d47040382a2a5f179ea6"
SECRET_NAME = "mcp-env-ZG9jcw-header-WC1BcGktS2V5"  # docs / header / X-Api-Key
ONLY = set(filter(None, os.environ.get("SHOT_STATES", "").split(",")))

EXPECTED = {
    "before": {
        "couldnt-check-1env": "MacBook konnte nicht geprüft werden",
        "couldnt-check-2env": "MacBook, Linux konnte nicht geprüft werden",
        "gateway-off-1env": "Das MCP-Gateway ist aus auf: MacBook. Anmeldungen werden dort nicht verwendet.",
        "gateway-off-2env": "Das MCP-Gateway ist aus auf: MacBook, Linux. Anmeldungen werden dort nicht verwendet.",
        "remove-1env": "Er wird entfernt von: MacBook",
        "remove-2env": "Er wird entfernt von: MacBook, Linux",
    },
    "after": {
        "couldnt-check-1env": "Prüfung fehlgeschlagen auf: MacBook",
        "couldnt-check-2env": "Prüfung fehlgeschlagen auf: MacBook, Linux",
        "gateway-off-1env": "Das MCP-Gateway ist auf MacBook ausgeschaltet, daher werden Anmeldungen dort nicht verwendet.",
        "gateway-off-2env": "Das MCP-Gateway ist auf MacBook, Linux ausgeschaltet, daher werden Anmeldungen dort nicht verwendet.",
        "remove-1env": "Er wird entfernt aus: MacBook",
        "remove-2env": "Er wird entfernt aus: MacBook, Linux",
    },
}

RESULTS = []
step_counter = [0]
STARTED = time.time()
DEADLINE_S = 70 * 60


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def run(args, check=True, env=None, cwd=REPO, timeout=600):
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        timeout=timeout,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"{args} failed ({result.returncode}): {result.stdout[-2000:]}")
    return result.stdout or ""


def adb(*args, check=True):
    return run([ADB, "-s", SERIAL, *args], check=check, timeout=120)


def shell(command, check=True):
    return adb("shell", command, check=check)


# ---------- a local MCP server with no sign-in ----------


class DocsHandler(http.server.BaseHTTPRequestHandler):
    def _send(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self._send(200)

    def do_GET(self):
        self._send(404 if self.path.startswith("/.well-known/") else 200, b"{}")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            message = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            message = {}
        result = {}
        if message.get("method") == "initialize":
            result = {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "docs", "version": "1.0.0"},
            }
        elif message.get("method") == "tools/list":
            result = {"tools": []}
        self._send(200, json.dumps({"jsonrpc": "2.0", "id": message.get("id"), "result": result}).encode())

    def log_message(self, *args):
        pass


def start_docs_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", DOCS_PORT), DocsHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


# ---------- T3 servers ----------


def settings_for(label, broken=False):
    header = {"name": "X-Api-Key", "value": "", "sensitive": True}
    if broken:
        # Points the header at the secret store, whose file is then unreadable.
        header["valueRedacted"] = True
    servers = {
        "docs": {
            "enabled": True,
            "transport": {
                "type": "http",
                "url": f"http://127.0.0.1:{DOCS_PORT}/docs",
                "headers": [header],
            },
        },
        "linear": {
            "enabled": True,
            "transport": {"type": "http", "url": "https://mcp.linear.app/mcp", "headers": []},
        },
    }
    if label == "MacBook":
        servers["notes"] = {
            "enabled": True,
            "transport": {"type": "http", "url": f"http://127.0.0.1:{DOCS_PORT}/notes", "headers": []},
        }
    return {"mcpServers": servers}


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
        self.policy = os.path.join(self.base, "policy.json")
        self.port = free_port()
        self.process = None
        for directory in (self.userdata, self.workspace, self.bin):
            os.makedirs(directory, exist_ok=True)
        # The environment's label comes from the host name the server reads.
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
        with open(self.policy, "w") as handle:
            json.dump({"schemaVersion": 1, "organization": "Acme", "limits": {"mcpGateway": False}}, handle)
        self.write_settings(broken=False)

    @property
    def settings_path(self):
        return os.path.join(self.userdata, "settings.json")

    def write_settings(self, broken):
        temporary = self.settings_path + ".tmp"
        with open(temporary, "w") as handle:
            json.dump(settings_for(self.label, broken), handle, indent=2)
        os.replace(temporary, self.settings_path)

    def start(self, gateway_off=False):
        env = dict(os.environ)
        env["PATH"] = self.bin + ":" + env["PATH"]
        env.pop("T3CODE_DEV_MANAGED_POLICY_PATH", None)
        if gateway_off:
            env["T3CODE_DEV_MANAGED_POLICY_PATH"] = self.policy
        logfile = open(os.path.join(DEBUG, f"server-{self.label}.log"), "a")
        logfile.write(f"\n==== start gateway_off={gateway_off} {time.ctime()}\n")
        logfile.flush()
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
        log(f"{self.label} listening on {self.port} (gateway off: {gateway_off})")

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
        time.sleep(2)

    def restart(self, gateway_off):
        self.stop()
        self.start(gateway_off)

    def pairing_url(self):
        output = run(
            ["node", "apps/server/src/bin.ts", "auth", "pairing", "create", "--base-dir", self.base, "--json"],
            env={**os.environ, "NO_COLOR": "1"},
        )
        credential = json.loads(output[output.index("{") : output.rindex("}") + 1])["credential"]
        return f"http://10.0.2.2:{self.port}/#" + urllib.parse.urlencode({"token": credential})

    def break_reads(self):
        """Make the secret store unreadable for this environment's docs header."""
        secrets = os.path.join(self.userdata, "secrets")
        os.makedirs(secrets, exist_ok=True)
        path = os.path.join(secrets, SECRET_NAME + ".bin")
        if os.path.exists(path):
            os.chmod(path, 0o600)
        with open(path, "w") as handle:
            handle.write("unused")
        os.chmod(path, 0)
        self.write_settings(broken=True)
        log(f"{self.label}: secret store made unreadable")

    def repair_reads(self):
        path = os.path.join(self.userdata, "secrets", SECRET_NAME + ".bin")
        if os.path.exists(path):
            os.chmod(path, 0o600)
            os.remove(path)
        self.write_settings(broken=False)
        log(f"{self.label}: secret store readable again")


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
    regex = re.compile(pattern)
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
        point = find(root, pattern, attrs)
        if point:
            return point, root
        attempts += 1
        if scroll and attempts % 3 == 0:
            swipe_up()
        time.sleep(1.5)
    debug(name or "missing")
    raise RuntimeError(f"'{pattern}' not on screen. Visible: {node_texts(root)[:80]}")


def wait_text(substring, timeout=45):
    deadline = time.time() + timeout
    root = None
    while time.time() < deadline:
        root = dump_ui()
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
        texts = [t for t in node_texts(dump_ui()) if t not in ("Tools",)]
        joined = "\n".join(texts)
        if len(texts) >= 3 and not any(word in joined for word in ("Bundling", "Loading from", "Downloading", "Connecting to")):
            break
    time.sleep(4)
    dismiss_dev_menu()
    debug("launched")


def dismiss_dev_menu():
    root = dump_ui()
    if root is not None and "Runtime version" in screen_text(root):
        point = find(root, r"Close")
        if point:
            tap(point)
        else:
            shell("input keyevent 4")
        time.sleep(2)


def set_device_locale():
    current = shell("getprop persist.sys.locale", check=False).strip()
    log(f"device locale: '{current}'")
    if current == "de-DE":
        return
    adb("root", check=False)
    time.sleep(3)
    adb("wait-for-device")
    shell("setprop persist.sys.locale de-DE", check=False)
    shell("setprop ctl.restart zygote", check=False)
    time.sleep(20)
    adb("wait-for-device")
    for _ in range(90):
        if shell("getprop sys.boot_completed", check=False).strip() == "1":
            break
        time.sleep(2)
    time.sleep(10)
    log("device locale now:", shell("getprop persist.sys.locale", check=False).strip())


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


def use_catalog(phase):
    sha = BEFORE_SHA if phase == "before" else AFTER_SHA
    content = run(["git", "show", f"{sha}:{CATALOG}"])
    with open(os.path.join(REPO, CATALOG), "w") as handle:
        handle.write(content)
    log(f"catalog: {CATALOG} from {sha[:10]} ({phase})")


def warm_bundle(phase):
    url = f"http://127.0.0.1:{METRO_PORT}/apps/mobile/index.bundle?platform=android&dev=true&minify=false"
    marker = EXPECTED[phase]["remove-1env"].replace(": MacBook", "")
    for attempt in range(3):
        try:
            started = time.time()
            with urllib.request.urlopen(url, timeout=1200) as response:
                body = response.read().decode("utf-8", "replace")
            log(f"bundle ({time.time() - started:.0f}s): {len(body)} bytes; has '{marker}': {marker in body}")
            return marker in body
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


# ---------- states ----------


def capture(phase, state):
    expected = EXPECTED[phase][state]
    root = wait_text(expected, timeout=40)
    visible = expected in screen_text(root)
    if not visible:
        swipe_up()
        root = wait_text(expected, timeout=10)
        visible = expected in screen_text(root)
    name = f"{phase}-{state}.png"
    screencap(os.path.join(OUT, name))
    dump_ui(f"final-{phase}-{state}")
    RESULTS.append({"file": name, "expected": expected, "found_in_ui_tree": visible})
    log(f"captured {name}: expected text {'FOUND' if visible else 'MISSING'}: {expected}")
    if not visible:
        log("visible texts:", node_texts(root))


def open_tools():
    open_link("settings/tools")
    wait_for(r"docs", timeout=90, name="tools-missing")
    time.sleep(5)


def remove_states(phase):
    for server, state in (("docs", "remove-2env"), ("notes", "remove-1env")):
        launch_app()
        open_tools()
        tap_text(server)
        tap_text(r"Server entfernen", timeout=40, scroll=True)
        time.sleep(2)
        capture(phase, state)
        tap_text(r"(?i)abbrechen", timeout=20)


def couldnt_check_states(phase, macbook, linux):
    try:
        reach_couldnt_check(phase, macbook, linux)
    finally:
        macbook.repair_reads()
        linux.repair_reads()
        time.sleep(5)


def reach_couldnt_check(phase, macbook, linux):
    # The note sits under a server's name only in the plain list, which a narrow screen gets.
    shell("wm density 600")
    try:
        reach_couldnt_check_narrow(phase, macbook, linux)
    finally:
        shell("wm density reset")


def reach_couldnt_check_narrow(phase, macbook, linux):
    launch_app()
    time.sleep(8)
    macbook.break_reads()
    time.sleep(6)
    open_tools()
    capture(phase, "couldnt-check-1env")
    linux.break_reads()
    time.sleep(8)
    if EXPECTED[phase]["couldnt-check-2env"] not in screen_text(dump_ui()):
        open_link("settings")
        time.sleep(3)
        open_tools()
    capture(phase, "couldnt-check-2env")


def gateway_off_states(phase, macbook, linux):
    try:
        macbook.restart(gateway_off=True)
        launch_app()
        open_tools()
        capture(phase, "gateway-off-1env")
        linux.restart(gateway_off=True)
        launch_app()
        open_tools()
        capture(phase, "gateway-off-2env")
    finally:
        macbook.restart(gateway_off=False)
        linux.restart(gateway_off=False)


def guarded(label, action):
    if ONLY and not any(label.endswith(state) for state in ONLY):
        return
    if time.time() - STARTED > DEADLINE_S:
        log(f"STATE SKIPPED {label}: past the run's time limit")
        RESULTS.append({"state": label, "error": "skipped: time limit"})
        return
    try:
        action()
    except Exception as error:  # noqa: BLE001 - one state failing must not hide the others
        log(f"STATE FAILED {label}: {error}")
        debug(f"failed-{label}")
        RESULTS.append({"state": label, "error": str(error)})


def pair(environment):
    pairing = urllib.parse.quote(environment.pairing_url(), safe="")
    open_link(f"connections/new?mode=direct&pairingUrl={pairing}")
    time.sleep(3)
    debug(f"pair-form-{environment.label}")
    try:
        # The sheet's header button is the last "Add environment" in the tree; Home's sits behind it.
        point, _ = wait_for(r"Add environment", 60, attrs=("content-desc",))
        tap(find(dump_ui(), r"Add environment", ("content-desc",), last=True) or point)
        time.sleep(10)
        if environment.label not in screen_text(wait_text(environment.label, 20)):
            open_link("settings/environments")
            time.sleep(3)
        if environment.label not in screen_text(dump_ui()):
            raise RuntimeError("not paired after the form's button")
    except RuntimeError as error:
        # The form's own submit is the header button; if the tree hides it, the dev pairing link
        # runs the same pairEnvironment call.
        log(f"pairing form button not found ({error}); using the autoConnect link")
        open_link(f"connections/new?mode=direct&autoConnect=1&pairingUrl={pairing}")
    time.sleep(10)
    debug(f"paired-{environment.label}")


def main():
    for directory in (OUT, DEBUG):
        os.makedirs(directory, exist_ok=True)
    start_docs_server()
    use_catalog("before")
    log("memory:\n" + run(["free", "-m"]))
    set_device_locale()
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
    log("memory:\n" + run(["free", "-m"]))
    macbook = Environment("MacBook")
    linux = Environment("Linux")
    macbook.start()
    linux.start()

    metro = start_metro()
    try:
        warm_bundle("before")
        log("memory:\n" + run(["free", "-m"]))
        launch_app()
        for environment in (macbook, linux):
            pair(environment)
        open_link("settings/language")
        debug("language")
        tap_text(r"System default", timeout=30)
        time.sleep(4)
        debug("language-set")
        open_link("settings/environments")
        time.sleep(4)
        debug("environments")

        for phase in ("before", "after"):
            if phase == "after":
                use_catalog("after")
                # Metro's watcher misses the rewrite on the runner; a cleared restart rebundles it.
                metro.terminate()
                metro.wait(timeout=60)
                time.sleep(3)
                metro = start_metro(clear=True)
                for _ in range(12):
                    time.sleep(10)
                    if warm_bundle("after"):
                        break
            guarded(f"{phase}-remove", lambda: remove_states(phase))
            guarded(f"{phase}-couldnt-check", lambda: couldnt_check_states(phase, macbook, linux))
            guarded(f"{phase}-gateway-off", lambda: gateway_off_states(phase, macbook, linux))
    except Exception as error:  # noqa: BLE001
        log(f"RUN FAILED: {error}")
        debug("run-failed")
        RESULTS.append({"state": "setup", "error": str(error)})
    finally:
        with open(os.path.join(OUT, "results.json"), "w") as handle:
            json.dump(RESULTS, handle, indent=2)
        log(json.dumps(RESULTS, indent=2, ensure_ascii=False))
        metro.terminate()
        macbook.stop()
        linux.stop()
        shutil.copy(os.path.join(REPO, CATALOG), os.path.join(DEBUG, "de.json.last"))


if __name__ == "__main__":
    main()
