# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Control a device with Kodi for the live checks. See docs/live-tests.md.

Values come from the environment or from options:

    SUBSYNC_ADB            path of adb (option --adb)
    SUBSYNC_DEVICE         ADB address, HOST:PORT or serial number (--device)
    SUBSYNC_KODI_URL       Kodi's web server, http://HOST:PORT (--kodi-url)
    SUBSYNC_KODI_USER      its user, when it has one
    SUBSYNC_KODI_PASSWORD  its password, only from the environment
    SUBSYNC_KODI_HOME      Kodi's data folder on the device, when it is not the usual one
"""

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
PROBE = "script.subsync.probe"
SERVICE = "service.magic.subsync"
PACKAGE = "org.xbmc.kodi"
KODI_HOME = f"/sdcard/Android/data/{PACKAGE}/files/.kodi"
LOG_HEAD = re.compile(r"\d{4}-\d\d-\d\d [\d:.]+ T:\d+ +\w+ +<[\w:. -]*>: ")
# Lines that Kodi and other add-ons write. Only these words of them are shown.
OTHER_WORDS = (
    "EXCEPTION",
    "Traceback",
    "Kodi is not playing any media file",
    "item that's out of range",
    "subtitle parser",
    "CloseFile",
)
LOG_LINES = "|".join(["OS-AUTO: ", '  File "', "Error Type: ", *OTHER_WORDS])
ADB_ERRORS = (
    "unauthorized",
    "offline",
    "not found",
    "no such file",
    "does not exist",
    "no space left",
    "permission denied",
    "closed",
)
RPC_ERRORS = {
    -32100: "failed to execute",
    -32601: "unknown method",
    -32602: "invalid params",
}
VIDEO_MODES = "step", "speed"  # modes of the probe that start a video
SETTLED = 60  # seconds after its start until Kodi can quit without hanging
STARTS_VIDEO = re.compile(
    r"Player\.(Open|PlayPause|GoTo)|Addons\.ExecuteAddon|Input\..+", re.IGNORECASE
)


def safe_line(line):
    """A line of Kodi's log without private data.

    Error texts can hold a host, a path or a title in any form, so they are not cleaned:
    only known words, the class of an error and the place in an add-on are kept.
    """
    head = LOG_HEAD.match(line)
    head = head[0] if head else ""
    _, own, text = line.partition("OS-AUTO: ")
    if own:  # the add-on writes no addresses; this is a second barrier
        return head + own + re.sub(r"\b[a-z][a-z0-9+.-]*://.*", "URL", text)
    if '  File "' in line:
        place = re.search(r'/addons/([\w./-]+\.py)", line (\d+)', line)
        return f'{head}  File "{place[1]}", line {place[2]}' if place else "  File"
    if "Error Type: " in line:
        kind = re.search(r"Error Type: <class '([\w.]+)'>", line)
        return f"{head}Error Type: {kind[1] if kind else 'unknown'}"
    return head + ", ".join(word for word in OTHER_WORDS if word in line)


def stamp():
    now = time.time()
    return time.strftime("%H%M%S", time.localtime(now)) + f".{int(now % 1 * 10)}"


class Device:
    def __init__(self, adb, serial, url, home=KODI_HOME):
        self.program, self.serial, self.home = adb, serial, home.rstrip("/")
        self.endpoint = url.rstrip("/") + "/jsonrpc"
        self.data = f"{self.home}/userdata/addon_data/{PROBE}"
        # A proxy of the computer must not get requests to the local network.
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ADB

    def adb(self, *command, timeout=120):
        try:
            done = subprocess.run(
                [self.program, "-s", self.serial, *command],
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SystemExit(f"adb {command[0]} failed: {type(e).__name__}") from None
        if done.returncode and command[0] != "shell":
            # The whole text can hold the address of the device and names of files.
            text = done.stderr.decode("utf-8", "replace").lower()
            known = [reason for reason in ADB_ERRORS if reason in text]
            reason = ", ".join(known) or f"exit code {done.returncode}"
            raise SystemExit(f"adb {command[0]} failed: {reason}")
        return done.stdout

    def shell(self, command):
        return self.adb("shell", command).decode("utf-8", "replace").strip()

    def check(self):
        state = self.adb("get-state", timeout=20).decode().strip()
        if state != "device":
            raise SystemExit(f"the device is not ready for adb: {state or 'no answer'}")

    def push(self, path, name=None):
        """Copy a file to the probe's folder."""
        self.shell(f"mkdir -p {self.data}")
        self.adb("push", str(path), f"{self.data}/{name or Path(path).name}")

    def pull(self, name, target):
        """Copy a file from the probe's folder. It can hold private data."""
        self.adb("pull", f"{self.data}/{name}", str(target))

    def screenshot(self, path):
        picture = self.adb("exec-out", "screencap", "-p", timeout=20)
        if not picture.startswith(b"\x89PNG"):  # adb reports no error for this
            raise SystemExit("the device sent no picture")
        Path(path).write_bytes(picture)

    def pid(self):
        return self.shell(f"pidof {PACKAGE}")

    def screen_control_is_off(self):
        """HDMI-CEC can wake or switch the screen when the device wakes."""
        answer = self.shell("cmd hdmi_control cec_setting get hdmi_cec_enabled")
        return answer.endswith("= 0")

    def refuse_with_screen_control(self):
        """Call it before anything is stopped or started."""
        if not self.screen_control_is_off():
            raise SystemExit(
                "refused: HDMI-CEC is on or unknown, so this can wake the screen"
            )

    # Kodi

    def rpc(self, method, params=None):
        """The result of a JSON-RPC call. SystemExit when Kodi does not answer."""
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        headers = {"Content-Type": "application/json"}
        user = os.environ.get("SUBSYNC_KODI_USER", "")
        if user:
            secret = f"{user}:{os.environ.get('SUBSYNC_KODI_PASSWORD', '')}"
            encoded = base64.b64encode(secret.encode()).decode()
            headers["Authorization"] = f"Basic {encoded}"
        body = json.dumps(request).encode()
        try:
            call = urllib.request.Request(self.endpoint, body, headers)
            with self.http.open(call, timeout=30) as reply:
                answer = json.load(reply)
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Kodi refused {method}: HTTP {e.code}") from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise SystemExit(
                f"Kodi does not answer {method}: {type(e).__name__}"
            ) from None
        if "error" in answer:
            code = answer["error"].get("code")
            raise SystemExit(f"Kodi refused {method}: {RPC_ERRORS.get(code, code)}")
        return answer.get("result")

    def idle(self):
        return self.rpc("Player.GetActivePlayers") == []

    def stop(self):
        """Stop the video and wait until Kodi has closed it."""
        if self.idle():
            return
        self.rpc("Player.Stop", {"playerid": 1})
        for _ in range(20):
            if self.idle():
                return
            time.sleep(1)
        raise SystemExit("the video did not stop")

    def mute(self):
        """The first call after a start can be lost, so read the state back."""
        for _ in range(5):
            self.rpc("Application.SetMute", {"mute": True})
            time.sleep(2)
            state = self.rpc("Application.GetProperties", {"properties": ["muted"]})
            if state["muted"]:
                return
        raise SystemExit("Kodi does not stay muted")

    def settle(self):
        """Quitting Kodi while other add-ons still start can hang for minutes."""
        text = self.shell(f"ps -o ETIME -p {self.pid()}")
        age = re.search(r"(\d+-)?(\d+:)?(\d+):(\d+)$", text)
        if not age:  # unknown
            time.sleep(SETTLED)
        elif not (age[1] or age[2]):
            time.sleep(max(0, SETTLED - int(age[3]) * 60 - int(age[4])))

    def quit(self):
        """Quit Kodi in order to start it again."""
        self.refuse_with_screen_control()
        if not self.pid():
            return
        self.settle()
        if not self.idle():
            raise SystemExit("a video plays: stop it first")
        self.rpc("Application.Quit")
        for _ in range(100):
            if not self.pid():
                return
            time.sleep(1)
        raise SystemExit("Kodi did not quit")

    def start(self):
        self.refuse_with_screen_control()
        self.shell(f"am start -n {PACKAGE}/.Splash")
        for _ in range(60):
            try:
                if self.rpc("JSONRPC.Ping") == "pong":
                    break
            except SystemExit:
                time.sleep(2)
        else:
            raise SystemExit("Kodi did not start")
        time.sleep(12)  # the skin and the services
        self.mute()

    # The log

    def log_length(self):
        return int(self.shell(f"wc -l < {self.home}/temp/kodi.log") or 0)

    def log_after(self, line):
        """All complete lines after this number."""
        text = self.adb("shell", f"tail -n +{line + 1} {self.home}/temp/kodi.log")
        return text.decode("utf-8", "replace").rpartition("\n")[0].splitlines()

    # The probe

    def results(self, tag):
        text = self.shell(f"cat {self.data}/result.jsonl 2>/dev/null")
        rows = []
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:  # the probe is still writing it
                continue
            if row.get("tag") == tag:
                rows.append(row)
        return rows

    def launch_probe(self, **params):
        """Start the probe. Return the tag of its results."""
        if params.get("mode") in VIDEO_MODES:
            self.refuse_with_screen_control()
        if not self.shell(f"ls -d {self.home}/addons/{PROBE} 2>/dev/null"):
            raise SystemExit("the probe is not installed, see install-probe")
        tag = params.setdefault("tag", f"t{int(time.time() * 10) % 10**8}")
        values = {key: str(value) for key, value in params.items()}
        call = {"addonid": PROBE, "params": values, "wait": False}
        self.rpc("Addons.ExecuteAddon", call)
        return tag

    def probe(self, wait=60, **params):
        """Start the probe and wait for its end. Return its results."""
        tag, end = self.launch_probe(**params), time.monotonic() + wait
        while time.monotonic() < end:
            time.sleep(1)
            rows = self.results(tag)
            if any("done" in row or "failed" in row for row in rows):
                return rows
        raise SystemExit(f"the probe did not finish within {wait:.0f} s")

    def remove_probe(self):
        self.stop()
        self.launch_probe(mode="cleanup")
        folders = f"{self.data} {self.home}/addons/{PROBE}"
        for _ in range(20):
            time.sleep(1)
            if not self.shell(f"ls -d {folders} 2>/dev/null"):
                return
        raise SystemExit("the probe is still there")

    # Installation

    def replace_addon(self, folder, *, enable=True):
        """Copy an add-on into Kodi while Kodi is stopped, and compare all files."""
        folder = Path(folder)
        target = f"{self.home}/addons/{folder.name}"
        self.quit()
        self.shell(f"mkdir -p {target}")
        self.adb("push", f"{folder}/.", target)
        # The files of the ZIP all have the same date. Python then takes old bytecode
        # for a new file of the same size.
        self.shell(f"rm -rf {target}/__pycache__")
        expected = {
            path.relative_to(folder).as_posix(): hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
            for path in folder.rglob("*")
            if path.is_file()
        }
        listing = self.shell(f"cd {target} && find . -type f -exec sha256sum {{}} +")
        found = {}
        for line in listing.splitlines():
            digest, _, name = line.partition(" ")
            found[str(PurePosixPath(name.strip()))] = digest
        if found != expected:
            wrong = sorted(
                name
                for name in found.keys() | expected.keys()
                if found.get(name) != expected.get(name)
            )
            raise SystemExit(f"Kodi stays stopped, these files differ: {wrong}")
        self.start()
        if enable:
            params = {"addonid": folder.name, "enabled": True}
            self.rpc("Addons.SetAddonEnabled", params)

    def require_disabled(self, addon):
        """Ask Kodi for the state of an add-on and print it. Fail unless it is off."""
        params = {"addonid": addon, "properties": ["enabled"]}
        details = (self.rpc("Addons.GetAddonDetails", params) or {}).get("addon") or {}
        enabled = details.get("enabled")
        state = {True: "enabled", False: "disabled"}.get(enabled, "unknown")
        print(f"{addon} is {state}")
        if enabled is not False:
            raise SystemExit(f"{addon} must be disabled, but Kodi says: {state}")


def add_device_options(parser):
    env = os.environ.get
    parser.add_argument("--adb", default=env("SUBSYNC_ADB"), help="path of adb")
    parser.add_argument("--device", default=env("SUBSYNC_DEVICE"), help="ADB address")
    parser.add_argument(
        "--kodi-url", default=env("SUBSYNC_KODI_URL"), help="http://HOST:PORT"
    )


def connect(args):
    """The device of the options, or a message that names what is missing."""
    values = {
        "SUBSYNC_ADB or --adb (path of adb)": args.adb,
        "SUBSYNC_DEVICE or --device (ADB address)": args.device,
        "SUBSYNC_KODI_URL or --kodi-url (http://HOST:PORT)": args.kodi_url,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise SystemExit("missing: " + "; ".join(missing))
    if not re.match(r"https?://[^/]+/?$", args.kodi_url):
        raise SystemExit("the address of Kodi must look like http://HOST:PORT")
    if not shutil.which(args.adb):
        raise SystemExit(f"no program at the path of adb: {args.adb}")
    home = os.environ.get("SUBSYNC_KODI_HOME") or KODI_HOME
    device = Device(args.adb, args.device, args.kodi_url, home)
    device.check()
    return device


def parse_pairs(items):
    pairs = [item.partition("=") for item in items]
    wrong = [
        str(number)
        for number, (key, sep, _) in enumerate(pairs, 1)
        if not re.fullmatch(r"\w+", key) or not sep
    ]
    if wrong:  # not the text itself: it can be an address
        raise SystemExit(f"expected key=value, see value {', '.join(wrong)}")
    return {key: value for key, _, value in pairs}


def print_status(device):
    player = "nothing plays" if device.idle() else "a video plays"
    names = {"properties": ["muted", "volume"]}
    print(player, json.dumps(device.rpc("Application.GetProperties", names)))
    print("HDMI-CEC", "off" if device.screen_control_is_off() else "ON or unknown")
    print("Kodi process", device.pid())
    print(device.shell("df -h /data"))


def install(device, path, *, leave_disabled=False):
    with tempfile.TemporaryDirectory() as folder:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if not all(name.startswith(SERVICE + "/") for name in names):
                raise SystemExit(f"not a package of {SERVICE}")
            archive.extractall(folder)
        device.replace_addon(Path(folder) / SERVICE, enable=not leave_disabled)
    if leave_disabled:
        device.require_disabled(SERVICE)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_device_options(parser)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def command(name, text, *arguments):
        sub = commands.add_parser(name, help=text, description=text)
        for argument, options in arguments:
            sub.add_argument(argument, **options)

    command("status", "show player, sound, HDMI-CEC, process and free space")
    command("stop", "stop the video and wait until it is closed")
    command("mute", "mute Kodi, not the device")
    command("restart", "quit Kodi, start it again and mute it")
    text = "do not enable the add-on, and fail when Kodi has it enabled"
    command(
        "install",
        "replace the add-on, restart Kodi, enable the add-on",
        ("zip", {}),
        ("--leave-disabled", {"action": "store_true", "help": text}),
    )
    command("install-probe", "copy the probe, restart Kodi")
    command("remove-probe", "let the probe remove its files and itself")
    command(
        "probe",
        "run the probe once, for example: probe mode=provider",
        ("pairs", {"nargs": "+", "metavar": "key=value"}),
        ("--wait", {"type": float, "default": 60, "help": "seconds"}),
    )
    command("push", "copy files to the probe's folder", ("files", {"nargs": "+"}))
    command(
        "pull", "copy one file from the probe's folder", ("name", {}), ("target", {})
    )
    command("screenshot", "save a PNG", ("target", {}))
    command("log", "print the lines of Kodi's log that matter, without addresses")
    command("save-log", "save the whole log. It can hold private data", ("target", {}))
    command(
        "rpc",
        "one call of Kodi's JSON-RPC. The answer can hold private data",
        ("method", {}),
        ("params", {"nargs": "?", "type": json.loads, "default": {}, "help": "JSON"}),
    )
    # argparse does not take key=value on both sides of an option.
    args, rest = parser.parse_known_args()
    if rest and (args.command != "probe" or any(r.startswith("-") for r in rest)):
        parser.error("unknown arguments, see --help")
    device = connect(args)

    if args.command == "status":
        print_status(device)
    elif args.command == "stop":
        device.stop()
    elif args.command == "mute":
        device.mute()
    elif args.command == "restart":
        device.quit()
        device.start()
    elif args.command == "install":
        install(device, args.zip, leave_disabled=args.leave_disabled)
    elif args.command == "install-probe":
        device.replace_addon(HERE / PROBE)
    elif args.command == "remove-probe":
        device.remove_probe()
    elif args.command == "probe":
        for row in device.probe(args.wait, **parse_pairs(args.pairs + rest)):
            print(json.dumps(row))
    elif args.command == "push":
        for path in args.files:
            device.push(path)
    elif args.command == "pull":
        device.pull(args.name, args.target)
    elif args.command == "screenshot":
        device.screenshot(args.target)
    elif args.command == "log":
        for line in device.log_after(0):
            if re.search(LOG_LINES, line):
                print(safe_line(line))
    elif args.command == "save-log":
        device.adb("pull", f"{device.home}/temp/kodi.log", args.target)
    elif args.command == "rpc":
        if STARTS_VIDEO.fullmatch(args.method):
            device.refuse_with_screen_control()
        print(json.dumps(device.rpc(args.method, args.params)))


if __name__ == "__main__":
    sys.exit(main())
