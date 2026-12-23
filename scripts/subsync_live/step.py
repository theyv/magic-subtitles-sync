# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Run one step of the live checks and collect the evidence in a folder.

The probe plays a video and loads subtitles (key=value, see the probe's mode "step"):

    step.py out/a2 video=0 sub=moved.pl.srt audio_only=1 --until 'verified track' --stop

Or follow a video that is started the normal way, after this command:

    step.py out/v1 --follow --expect 'S01E02' --until 'shown' --after 60

The folder gets log.txt (lines of the add-on), readings.jsonl (the player, each second)
and shots/ with screenshots around each sign. Look at them before you publish any:
they show the film. log.txt holds no addresses and no error texts, only their class.

Actions for --do and --at: stop, toggle (play or pause), seek:SECONDS, run:COMMAND
(a command of this computer, for example one that starts the server again).
"""

import argparse
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import device as live

SIGNS = re.compile("shown|switch attempt|failure")
CALM = 30  # seconds after the start without screenshots: they load a busy device
SHOTS_AFTER_SIGN = 9
SHOT_PAUSE = 20
LONG_VIDEO = 600  # seconds; some add-ons play a short video before the film


def parse_after(text):
    """'REGEX=SECONDS:ACTION'"""
    match = re.fullmatch(r"(.+)=([\d.]+):(.+)", text)
    if not match or not known(match[3]):
        raise argparse.ArgumentTypeError("expected REGEX=SECONDS:ACTION")
    return re.compile(match[1]), float(match[2]), match[3]


def parse_at(text):
    """'SECONDS:ACTION'"""
    match = re.fullmatch(r"([\d.]+):(.+)", text)
    if not match or not known(match[2]):
        raise argparse.ArgumentTypeError("expected SECONDS:ACTION")
    return float(match[1]), match[2]


def known(action):
    return re.fullmatch(r"stop|toggle|seek:\d+|run:.+", action)


class Step:
    def __init__(self, device, args):
        self.device, self.args = device, args
        self.folder = Path(args.folder)
        self.shots = self.folder / "shots"
        self.shots.mkdir(parents=True)
        self.log = (self.folder / "log.txt").open("w")
        self.began = time.monotonic()
        self.started = self.matched = None
        self.wanted = 0  # screenshots without a pause until then
        self.due = []  # (time, action)
        self.waiting = list(args.do or [])
        self.done = threading.Event()
        self.saved = self.failed = 0  # screenshots
        self.line = device.log_length()

    def note(self, text):
        print(text, flush=True)
        self.log.write(text + "\n")
        self.log.flush()

    def act(self, action):
        self.note(f"ACTION {action.partition(':')[0]} at {live.stamp()}")
        kind, _, value = action.partition(":")
        if kind == "stop":
            self.device.stop()
        elif kind == "toggle":
            self.device.rpc("Input.ExecuteAction", {"action": "playpause"})
        elif kind == "seek":
            minutes, seconds = divmod(int(value), 60)
            hours, minutes = divmod(minutes, 60)
            place = {"hours": hours, "minutes": minutes, "seconds": seconds}
            self.device.rpc("Player.Seek", {"playerid": 1, "value": {"time": place}})
        else:
            done = subprocess.run(value, shell=True, timeout=120, check=False)
            self.note(f"command ended with {done.returncode}")

    def read_log(self):
        lines = self.device.log_after(self.line)
        self.line += len(lines)
        now = time.monotonic()
        for line in lines:
            if not re.search(live.LOG_LINES, line):
                continue
            self.note(live.safe_line(line))
            if SIGNS.search(line):
                self.wanted = now + SHOTS_AFTER_SIGN
            for item in self.waiting[:]:
                pattern, seconds, action = item
                if pattern.search(line):
                    self.waiting.remove(item)
                    self.due.append((now + seconds, action))
            if self.args.until and not self.matched and self.args.until.search(line):
                self.matched = now

    def take_shots(self):
        last = 0
        while not self.done.wait(0.3):
            now = time.monotonic()
            if not self.started or now < self.started + CALM:
                continue
            if now < self.wanted or now - last >= SHOT_PAUSE:
                last = now
                try:
                    self.device.screenshot(self.shots / f"{live.stamp()}.png")
                    self.saved += 1
                except (SystemExit, OSError):  # the next one can work
                    self.failed += 1

    def has_started(self, tag):
        if not self.args.follow:
            rows = self.device.results(tag)
            failed = [r for r in rows if "failed" in r or r.get("started") is False]
            if failed:
                raise SystemExit(f"the probe could not play the video: {failed[0]}")
            return any(row.get("started") for row in rows)
        if self.device.idle():
            return False
        names = {"playerid": 1, "properties": ["totaltime"]}
        total = self.device.rpc("Player.GetProperties", names)["totaltime"]
        if total["hours"] * 3600 + total["minutes"] * 60 < LONG_VIDEO:
            return False
        item = self.device.rpc(
            "Player.GetItem", {"playerid": 1, "properties": ["file", "title"]}
        )["item"]
        # A source add-on can play another file than the chosen one.
        if self.args.expect and not self.args.expect.search(json.dumps(item)):
            self.device.stop()
            raise SystemExit("another video than expected, stopped")
        self.device.launch_probe(mode="record", tag=tag, seconds=self.args.timeout)
        return True

    def run(self):
        args, device = self.args, self.device
        tag = f"s{int(time.time()) % 10**7}"
        if args.follow:
            self.note(f"start the video now, {live.stamp()}")
        else:
            values = live.parse_pairs(args.pairs)
            values = {"mode": "step", "seconds": args.timeout, "tag": tag, **values}
            tag = device.launch_probe(**values)
            self.note(f"launched at {live.stamp()}")
        camera = threading.Thread(target=self.take_shots, daemon=True)
        camera.start()
        try:
            while time.monotonic() - self.began < args.timeout:
                if not self.started and self.has_started(tag):
                    self.started = time.monotonic()
                    self.note(f"playback started, seen at {live.stamp()}")
                    self.due += [(self.started + s, a) for s, a in args.at or []]
                self.read_log()
                for item in sorted(self.due):
                    if time.monotonic() >= item[0]:
                        self.due.remove(item)
                        self.act(item[1])
                if self.matched and time.monotonic() >= self.matched + args.after:
                    break
                time.sleep(0.5)
        finally:
            self.done.set()
            camera.join(30)
            self.note(f"screenshots: {self.saved} saved, {self.failed} FAILED")
            if args.finally_run:
                self.act("run:" + args.finally_run)
        if args.stop:
            device.stop()
        time.sleep(3)
        self.read_log()
        for row in device.results(tag):
            if "failed" in row:
                self.note(f"the probe failed: {row['failed']}")
        if self.started:
            device.pull(f"readings_{tag}.jsonl", self.folder / "readings.jsonl")
        if not args.follow:
            device.probe(wait=20, mode="clear")
        if args.until:
            self.note(f"the expected line {'came' if self.matched else 'NEVER CAME'}")
        return 0 if self.started and (self.matched or not args.until) else 1


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    live.add_device_options(parser)
    parser.add_argument("folder", help="a new folder for the evidence")
    parser.add_argument("pairs", nargs="*", metavar="key=value", help="for the probe")
    parser.add_argument("--follow", action="store_true", help="wait for a normal start")
    parser.add_argument("--expect", type=re.compile, help="regex for title or file")
    parser.add_argument("--until", type=re.compile, help="regex of the expected line")
    parser.add_argument(
        "--after", type=float, default=6, help="seconds after that line"
    )
    parser.add_argument("--timeout", type=int, default=300, help="seconds in total")
    parser.add_argument(
        "--do", type=parse_after, action="append", help="REGEX=SECONDS:ACTION"
    )
    parser.add_argument("--at", type=parse_at, action="append", help="SECONDS:ACTION")
    parser.add_argument("--stop", action="store_true", help="stop the video at the end")
    parser.add_argument(
        "--finally-run", metavar="COMMAND", help="always runs at the end"
    )
    # parse_args() of Python 3.9 refuses key=value after an option.
    args = parser.parse_intermixed_args()
    if bool(args.pairs) == args.follow:
        parser.error("give either --follow or key=value for the probe")
    if Path(args.folder).exists():
        parser.error("the folder exists already, evidence is never overwritten")
    device = live.connect(args)
    device.refuse_with_screen_control()
    if not device.idle():
        raise SystemExit("a video plays already: is somebody watching?")
    return Step(device, args).run()


if __name__ == "__main__":
    sys.exit(main())
