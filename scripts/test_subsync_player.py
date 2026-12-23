# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Drive the real monitor and session with synthetic Kodi events and no network."""

import contextlib
import importlib.util
import itertools
import json
import random
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/service.magic.subsync"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ADDON / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def strings(locale):
    """Read a language file as Kodi does: English for an empty translation."""
    path = ADDON / f"resources/language/resource.language.{locale}/strings.po"
    entries = re.findall(
        r'msgctxt "#(\d+)"\nmsgid "(.+)"\nmsgstr "(.*)"', path.read_text("utf-8")
    )
    return {int(key): translation or source for key, source, translation in entries}


# What Kodi's own function makes of the names in the subtitle dialog. It knows no
# Chinese with an addition, and nothing in another language than English.
DIALOG_CODES = {
    "english": "en",
    "polish": "pl",
    "german": "de",
    "portuguese": "pt",
    "portuguese (brazil)": "pb",
}
# Codes in a file name that Kodi drops there and lists as the language. Not "pb".
NAME_CODES = {
    **{code: code for code in ("en", "eng", "pl", "de", "pt", "zh", "br")},
    "pt_br": "pt-BR",
    "zh_cn": "zh-CN",
}
OLD_ADDON = "service.audio.subsync"
PROVIDER_ADDON = "service.subtitles.opensubtitles-com"
PROVIDER = "addon_data/service.subtitles.opensubtitles-com/temp"


def convert_language(name, form=1):
    """xbmc.convertLanguage(name, xbmc.ISO_639_1), or with xbmc.ENGLISH_NAME."""
    name = name.lower()
    if form == 2:
        return {"eng": "English", "pol": "Polish"}.get(name, "")
    if name in DIALOG_CODES.values() or name in NAME_CODES:
        return {"eng": "en"}.get(name, name)
    return DIALOG_CODES.get(name, "")


def listed_as(name, marker="(External)"):
    """The entry in Kodi's track list, as GetExternalStreamDetailsFromFilename."""
    language, kept = "", []
    for word in reversed([w for w in re.split("[ .-]+", name.rpartition(".")[0]) if w]):
        if not language and word.lower() in NAME_CODES:
            language = NAME_CODES[word.lower()]
        else:
            kept.insert(0, word)
    return {"name": " ".join([*kept, marker]), "language": language}


class FakeKodi:
    """Kodi as its source code and a real device show it.

    - Assign sub: SetSubtitle, by the viewer or RPC. The new index reads at once.
      A track in files opens only if Kodi can read its file.
    - lag: seconds until the player thread carries out a selection or a change of
      visibility, by anyone and in order. The new index still reads at once, for 1 s.
    - settle(index): the player changes the stream itself. The index reads up to 1 s late.
    - list_folder(): Kodi caches a listing. A file that Python creates there later
      stays unreadable until the next listing or a write through xbmcvfs.
    """

    def __init__(self, path):
        self.url = "https://example.invalid/synthetic.mkv"
        self.path = path
        self.props = {
            "os_com:last_loaded_subtitle": str(path),
            "os_com:last_loaded_subtitle_for": self.url,
            "magic_subsync.audio_only": "1",
        }
        self.subs = [
            {"index": 0, "name": "Embedded", "language": "pl"},
            {"index": 1, "name": "External", "language": "pl"},
        ]
        self.files = {}
        # Installed add-ons that the addon asks about, by ID.
        self.addons = {PROVIDER_ADDON: {"version": "2.0.0", "enabled": True}}
        self.addon_replies = {}  # by ID: a wrong answer, or an exception
        self.listed = {}
        self.clock = 0
        self.lag = 0
        self.queue = []
        self.active, self.visible = 1, True
        self.locale = "en_gb"
        self.labels = {}
        self.enabled = True
        self.sub = 1
        self.audio = 2
        self.tracks = []  # audiostreams as Kodi lists them
        self.speed = 1
        self.delay = "0.000 s"
        self.cache = 90
        self.playing = True
        self.abort = False
        self.position = 10
        self.events = []
        self.after_add = None
        self.after_select = None
        self.wait_event = None
        self.testing = False
        self.thread = None
        self.reads = []

    def message(self, kind, value):
        self.queue.append((self.clock + self.lag, kind, value))
        self.process()

    def process(self):
        while self.queue and self.queue[0][0] <= self.clock:
            _, kind, value = self.queue.pop(0)
            if kind == "visible":
                self.visible = value
            else:
                path = self.files.get(value)
                self.active = -1 if path and not self.readable(path) else value

    @property
    def sub(self):
        self.process()
        return self.active

    @sub.setter
    def sub(self, index):
        self.message("sub", index)
        self.reported, self.expires = index, self.clock + 1

    @property
    def enabled(self):
        self.process()
        return self.visible

    @enabled.setter
    def enabled(self, value):
        self.message("visible", value)

    def settle(self, index):
        self.active = index

    def reported_sub(self):
        if self.clock >= self.expires:
            self.reported, self.expires = self.sub, self.clock + 1
        return self.reported

    def readable(self, path):
        path = Path(path)
        known = self.listed.get(path.parent)
        return path.is_file() and (known is None or path.name in known)

    def list_folder(self, folder):
        folder = Path(folder)
        if not folder.is_dir():
            return [], []
        entries = sorted(folder.iterdir())
        self.listed[folder] = {entry.name for entry in entries}
        return (
            [entry.name for entry in entries if entry.is_dir()],
            [entry.name for entry in entries if not entry.is_dir()],
        )

    def label(self, key):
        known = {
            "Player.SubtitleDelay": self.delay,
            "Player.CacheLevel": str(self.cache),
            **self.labels,
        }
        return known.get(key, "")

    def text(self, key):
        return strings(self.locale).get(key, "")

    def rpc(self, raw):
        request = json.loads(raw)
        method = request["method"]
        params = request["params"]
        result = "OK"
        if method == "Addons.GetAddonDetails":
            addon, names = params["addonid"], params["properties"]
            reply = self.addon_replies.get(addon)
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
            if addon not in self.addons:
                error = {"code": -32602, "message": "Invalid params."}
                return json.dumps({"id": 1, "jsonrpc": "2.0", "error": error})
            known = {name: self.addons[addon][name] for name in names}
            details = {"addonid": addon, "type": "xbmc.service", **known}
            return json.dumps({"id": 1, "jsonrpc": "2.0", "result": {"addon": details}})
        if method == "Player.GetProperties":
            sub = self.reported_sub()
            result = {
                "subtitles": self.subs,
                "currentsubtitle": self.subs[sub] if 0 <= sub < len(self.subs) else {},
                "subtitleenabled": self.enabled,
                "currentaudiostream": {"index": self.audio},
                "audiostreams": self.tracks,
                "speed": self.speed,
            }
        elif method == "Player.PlayPause":
            self.speed = int(params["play"])
            self.events.append(("play", self.speed))
            result = {"speed": self.speed}
        elif method == "Player.AddSubtitle":
            path = Path(params["subtitle"])
            self.events.append(("add", path))
            self.files[len(self.subs)] = path
            self.subs.append(
                {"index": len(self.subs), "name": path.name.split(".")[0] + " External"}
            )
            if self.after_add:
                self.after_add()
        elif method == "Player.SetSubtitle":
            if params["subtitle"] == "off":
                self.enabled = False
            else:
                self.sub = params["subtitle"]
                if params.get("enable"):
                    self.enabled = True
            self.events.append(("select", params["subtitle"]))
            if self.after_select:
                self.after_select()
        else:
            raise AssertionError(method)
        return json.dumps({"result": result})

    def sleep(self, seconds):
        self.clock += seconds

    def wait(self, seconds):
        self.clock += seconds
        # The event belongs to a sample. The short speed test before it stays calm.
        if self.wait_event and not self.testing:
            event, self.wait_event = self.wait_event, None
            event()
        if self.thread:
            job, self.thread = self.thread, None
            job()
        return self.abort

    def worker(self, target, daemon):
        def start():
            self.thread = target

        return SimpleNamespace(start=start, is_alive=lambda: bool(self.thread))


def result(delta, confidence=0.93):
    return {
        "transform": {"type": "constant", "confidence": confidence, "offset_ms": delta}
    }


class PlayerCase(unittest.TestCase):
    """The addon on the fake Kodi, with one subtitle track ready to be attached."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.k = k = FakeKodi(Path(tmp.name) / "download.pl.srt")
        self.align = load("align")
        rng = random.Random(75)
        starts = [i * 2700 + rng.randrange(1000) for i in range(650)]
        self.raw = b"".join(
            b"%d\n%s --> %s\nLine\n\n"
            % (i, self.align.stamp(t), self.align.stamp(t + 1200))
            for i, t in enumerate(starts, 1)
        )
        k.path.write_bytes(self.raw)
        self.logs = []
        monitor = SimpleNamespace(waitForAbort=k.wait, abortRequested=lambda: k.abort)
        xbmc = SimpleNamespace(
            Player=object,
            Monitor=lambda: monitor,
            executeJSONRPC=k.rpc,
            getInfoLabel=k.label,
            getCondVisibility=lambda key: False,
            log=lambda message, level: self.logs.append(message),
            LOGINFO=1,
            getLocalizedString=lambda key: "External",
            convertLanguage=convert_language,
            ISO_639_1=1,
            ENGLISH_NAME=2,
        )
        self.lan = SimpleNamespace(
            overrides=Mock(return_value=("", None)),
            configured=Mock(return_value=True),
            request=Mock(return_value=result(1200)),
        )
        self.reader = Mock(return_value=(16000, bytes(320)))
        self.opt_in = Mock(return_value=False)
        self.feedback = Mock()
        self.show_sync = True
        settings = SimpleNamespace(
            getBool=lambda key: (
                self.show_sync if key == "show_sync" else self.opt_in(key)
            ),
            getString=lambda key: self.program if key == "ffmpeg_path" else "",
        )
        self.program = ""
        self.panel = Mock()
        modules = {
            "xbmc": xbmc,
            "xbmcaddon": SimpleNamespace(
                Addon=lambda addon=None: SimpleNamespace(
                    getSettings=lambda: settings,
                    getLocalizedString=k.text,
                    getAddonInfo=lambda key: "0.0.0" if key == "version" else "",
                )
            ),
            "xbmcgui": SimpleNamespace(
                Window=lambda _: SimpleNamespace(
                    getProperty=lambda key: k.props.get(key, ""),
                    setProperty=k.props.__setitem__,
                )
            ),
            "xbmcvfs": SimpleNamespace(translatePath=lambda _: tmp.name),
            "status": load("status"),
            "align": self.align,
            "lan": self.lan,
            "hud": SimpleNamespace(
                Feedback=lambda: self.feedback, Panel=self.panel, notice=Mock()
            ),
            "guide": load("guide"),
        }

        vfs = modules["xbmcvfs"]

        def real(path):
            special = str(path).startswith("special://")
            return Path(vfs.translatePath(path) if special else path)

        case = self  # a test can start another Kodi

        class VFS:
            def __init__(self, path, mode="r"):
                self.path = real(path)
                self.output = None
                if mode == "w":
                    self.output = self.path.open("wb")
                    case.k.listed.get(self.path.parent, set()).add(self.path.name)

            def readBytes(self, count=0):
                case.k.reads.append(self.path)
                if not case.k.readable(self.path):
                    return b""
                return self.path.read_bytes()[: count or None]

            def write(self, data):
                self.output.write(data.encode() if isinstance(data, str) else data)
                return True

            def close(self):
                if self.output:
                    self.output.close()

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.close()

        vfs.File = VFS
        self.listdir = vfs.listdir = lambda path: self.k.list_folder(real(path))
        # Texts are read when they are needed, so the modules stay for the whole test.
        kodi = patch.dict(sys.modules, modules)
        kodi.start()
        self.addCleanup(kodi.stop)
        sys.modules["audio_program"] = load("audio_program")
        sys.modules["other_addons"] = load("other_addons")
        self.audio_reader = reader = sys.modules["audio_reader"] = load("audio_reader")
        reader.sample = self.reader
        reader.choose_reader = Mock()
        # A film of 5 Mbit/s from a source that was measured.
        self.speed = reader.SourceSpeed(9.5 * reader.MIB, int(5e6 / 8 * 1700))
        reader.probe_speed = self.probe = Mock(return_value=self.speed)
        reader.time = SimpleNamespace(monotonic=lambda: k.clock)
        self.sampling = sys.modules["sampling"] = load("sampling")
        self.service = s = load("service")
        test_speed = s.Session.test_speed

        def calm(*args):
            k.testing = True
            try:
                return test_speed(*args)
            finally:
                k.testing = False

        s.Session.test_speed = calm
        s.player.getPlayingFile = lambda: k.url
        s.player.isPlayingVideo = lambda: k.playing
        s.player.getTime = lambda: k.position
        s.player.getTotalTime = lambda: 1700
        s.time = SimpleNamespace(
            monotonic=lambda: k.clock,
            thread_time=lambda: 0,
            time=lambda: k.clock,
            sleep=k.sleep,
        )
        s.threading = SimpleNamespace(Thread=k.worker, Event=s.threading.Event)
        # Start times of the subtitle tracks in the index, one list per track.
        self.index_times = Mock(return_value=[])
        s.guide.read_index = self.read_index = Mock(
            side_effect=lambda url, active, seconds: s.guide.Index(
                self.index_times(), self.index_rate, ""
            )
        )
        self.index_rate = None
        self.request = self.align.request
        self.align.request = Mock()
        self.align.local_fit = Mock(return_value=None)
        self.playback = s.Playback()

    def tick(self, elapsed=1):
        self.k.clock += elapsed
        self.playback.tick()
        return self.playback.session

    def seek(self, pos):
        self.service.player.onPlayBackSeek(pos * 1000, (pos - self.k.position) * 1000)
        self.k.position = pos

    def views(self):
        """What the viewer has seen, in order: messages as (reason, outlook).

        A small correction is only ("show",) here. small_moves() has the values.
        """
        calls = [call for call in self.feedback.mock_calls if call[0] != "close"]
        return [
            args if name == "failure" else (name, *args[name == "show" :])
            for name, args, _ in calls
        ]

    def small_moves(self):
        """The values on the badges after small corrections, in ms."""
        return [args[0] for name, args, _ in self.feedback.mock_calls if name == "show"]

    def messages(self):
        return [view for view in self.views() if view[0].startswith("reason_")]

    def plays(self):
        return [v for k, v in self.k.events if k == "play"]

    def selected(self):
        return [v for k, v in self.k.events if k == "select"]

    def autoload(self, marker="External", *, opened=False, relist=True):
        """opened: the player parsed both tracks, although VFS still reads them as empty.

        relist: a new listing lets Kodi read the files. Otherwise only a copy helps.
        """
        k = self.k
        self.service.xbmcvfs.listdir = self.listdir if relist else lambda path: ([], [])
        k.props.pop("os_com:last_loaded_subtitle", None)
        k.audio, k.sub = 0, -1
        k.subs = k.subs[:1]
        k.delay, k.enabled, k.speed = "0.000 s", True, 1
        k.after_add = None
        k.events.clear()
        self.service.player.onPlayBackStarted()
        self.assertIsNone(self.tick())
        directory = Path(self.service.temp) / "temp"
        directory.mkdir(exist_ok=True)
        number = str(self.service.player.generation + 500)
        k.path = directory / f"os_auto_{number}.pl.srt"
        # Kodi lists this folder when a video starts, before the provider writes.
        k.list_folder(directory)
        k.path.write_bytes(self.raw)
        k.files = {} if opened else {1: k.path, 2: k.path}
        epoch = k.path.stat().st_mtime - k.clock
        self.service.time.time = lambda: epoch + k.clock
        self.service.xbmcvfs.translatePath = lambda path: str(
            directory / path.replace("special://temp/", "", 1)
        )
        self.service.xbmc.getLocalizedString = lambda key: marker
        k.props["os_com:last_loaded_subtitle"] = "special://temp/" + k.path.name
        for i, lang in enumerate(("en", "pl"), 1):
            k.subs.append(
                {"index": i, "language": lang, "name": f"os_auto_{number} ({marker})"}
            )
        return k

    def pick(self, label, kind="srt", raw=None, *, known=True, opens=True, wait=None):
        """The viewer chooses a file in Kodi's dialog. label: the language of its row.

        known: by the provider that the addon follows. wait: called between its
        file and Kodi's copy. opens: Kodi can read its copy.
        """
        k, temp = self.k, Path(self.service.temp)
        special = temp / "temp"
        special.mkdir(exist_ok=True)
        self.service.xbmcvfs.translatePath = lambda path: str(
            special / path.replace("special://temp/", "", 1)
        )
        raw = raw or self.raw
        if known:
            folder = temp / PROVIDER
            folder.mkdir(parents=True, exist_ok=True)
            number = len(list(folder.iterdir())) + 1
            written = (label or "en").lower()
            k.path = folder / f"TempSubtitle.{number:08x}.{written}.{kind}"
            k.path.write_bytes(raw)
            k.props["os_com:last_loaded_subtitle"] = str(k.path)
        if wait:
            wait()
        copy = special / f"TempSubtitle.{convert_language(label)}.{kind}"
        copy.write_bytes(raw)
        k.listed.get(special, set()).add(copy.name)  # Kodi wrote it by itself
        found = [i for i, path in k.files.items() if Path(path).name == copy.name]
        index = found[0] if found else len(k.subs)
        if not found:
            k.subs.append({"index": index, **listed_as(copy.name)})
        k.files[index] = copy if opens else special / "missing" / copy.name
        k.sub, k.enabled = index, True
        return index

    def as_ass(self):
        """The present subtitles in the format ASS."""
        stamp = self.align.stamp
        return b"[Events]\n" + b"".join(
            b"Dialogue: 0,%s,%s,Default,,0,0,0,,Line\n"
            % (stamp(a, b"0:00:00.00"), stamp(b, b"0:00:00.00"))
            for a, b in self.align.timings(self.raw)
        )

    def current(self):
        return self.service.selection(self.service.properties())[0]

    def interrupt(self, reason):
        """Return True when the addon must stop, False when it must only wait."""
        k = self.k
        if reason == "off":
            k.enabled = False
        elif reason == "track":
            k.sub = 0
        elif reason == "delay":
            k.delay = "0.2 s"
        elif reason == "stop":
            k.playing = False
            self.service.player.onPlayBackStopped()
        elif reason == "next":
            k.url += "2"
            self.service.player.onPlayBackStarted()
        elif reason == "pause":
            k.speed = 0
            return False
        elif reason == "seek":
            self.seek(k.position + 500)
            return False
        elif reason == "audio":
            k.audio = 1
            return False
        return True

    REASONS = ("off", "track", "delay", "stop", "next", "pause", "seek", "audio")

    def actions(self):
        return [event for event in self.k.events if event[0] != "play"]

    def assert_times(self, session):
        """The file that Kodi shows has the times that the session claims."""
        path = self.k.files.get(self.k.sub, self.k.path)
        self.assertEqual(session.track[0], self.k.sub)
        content = self.align.shift(self.raw, session.anchors, session.ratio)
        self.assertEqual(path.read_bytes(), content)

    def setUpForSelection(self):
        self.k.delay = "0.000 s"
        self.k.enabled = True
        self.k.sub = 1
        self.k.audio = 2
        self.k.subs = self.k.subs[:2]
        self.service.player.onPlayBackStarted()
        self.tick()


class TestPlayer(PlayerCase):
    """Everything but the frame rate: a sample is compared once. See TestRatio."""

    def setUp(self):
        super().setUp()
        self.align.ratio_probes = lambda rate: ()

    def test_fake_selection_cache_errs_in_both_directions(self):
        k = self.autoload()
        k.sub = 2
        self.assertEqual((k.sub, self.current()), (-1, 2))
        k.clock += 0.9
        self.assertEqual(self.current(), 2)
        k.clock += 0.2
        self.assertEqual(self.current(), -1)
        self.assertEqual(self.service.properties()["currentsubtitle"], {})
        # Kodi selects a track itself right after a reading.
        k.settle(0)
        self.assertEqual(self.current(), -1)
        k.clock += 1
        self.assertEqual(self.current(), 0)
        # A viewer's choice reads at once.
        k.sub = 1
        k.sub = 0
        self.assertEqual(self.current(), 0)

    def test_fake_directory_cache_hides_python_files(self):
        k, vfs = self.autoload(), self.service.xbmcvfs
        special = "special://temp/" + k.path.name
        self.assertTrue(self.service.empty_in_kodi(special))
        self.assertIn(k.path.name, vfs.listdir("special://temp/")[1])
        self.assertFalse(self.service.empty_in_kodi(special))
        k.sub = 2
        k.clock += 2
        self.assertEqual(self.current(), 2)
        with vfs.File("special://temp/copy.srt", "w") as out:
            self.assertTrue(out.write(self.raw))
        with vfs.File("special://temp/copy.srt") as check:
            self.assertEqual(check.readBytes(), self.raw)

    def test_download_that_never_attaches_is_reported_once(self):
        k = self.k
        both = k.subs + [{"index": 2, "name": "Other External", "language": "pl"}]
        for sub, enabled, listed, cause in (
            (-1, True, 1, "not-loaded"),
            (0, True, 1, "not-loaded"),
            (0, True, 3, "viewer-choice"),
            (2, True, 3, "viewer-choice"),
            (1, False, 3, "viewer-choice"),
        ):
            with self.subTest(sub=sub, enabled=enabled, listed=listed):
                k.subs = both[:listed]
                if listed == 3:
                    k.subs[1] = {**both[1], "name": "download External"}
                k.sub, k.enabled = sub, enabled
                self.service.player.onPlayBackStarted()
                k.path.write_bytes(self.raw)  # a new download with the same name
                self.feedback.reset_mock()
                self.logs.clear()
                self.tick()
                if self.logs[0] == "OS-AUTO: session ended next video":
                    del self.logs[0]
                self.tick(25)
                self.assertEqual(self.logs, ["OS-AUTO: not attached waiting"])
                self.tick(10)
                self.tick(10)
                self.assertEqual(
                    self.logs[1:],
                    [
                        f"OS-AUTO: not attached {cause}",
                        f"OS-AUTO: failure {cause} file",
                    ],
                )
                shown = [("reason_not_loaded", "failure_final_file")]
                self.assertEqual(self.views(), shown * (cause == "not-loaded"))
                # A track that loads late still attaches.
                k.subs = both[:2] if listed == 1 else both
                if listed == 3:
                    k.subs[1] = {**both[1], "name": "download External"}
                k.sub, k.enabled = 1, True
                self.assertIsNotNone(self.tick())

    def test_restarted_service_does_not_judge_an_older_download(self):
        """The service starts during a playback, and the download is already there."""
        k = self.k
        k.subs, k.sub = k.subs[:1], 0
        for _ in range(60):
            self.tick()
        self.assertEqual(self.logs, ["OS-AUTO: not attached earlier playback"])
        self.assertFalse(self.views())
        k.subs.append({"index": 1, "name": "External", "language": "pl"})
        k.sub = 1
        self.assertIsNotNone(self.tick())

    def test_unsupported_subtitles_are_reported(self):
        self.k.path.write_bytes(b"{100}{200}Line\n" * 50)
        self.assertTrue(self.tick().disabled)
        self.assertIn("OS-AUTO: failure unsupported file", self.logs)

    def test_failed_sample_keeps_stage_and_reason(self):
        status = self.service.status
        self.reader.side_effect = status.Failure("source-refused", "open", mib=1.5)
        self.tick()
        self.tick()
        self.assertIn(
            "OS-AUTO: sample failed open source-refused 1.5 MiB 0.2 s "
            "track ? source ? s decoder ? s",
            self.logs,
        )
        self.assertEqual(self.logs.count("OS-AUTO: failure source-refused film"), 1)
        # No later reading of this film can succeed.
        self.seek(700)
        for _ in range(9):
            self.tick(60)
        self.reader.assert_called_once()
        self.assertEqual(self.plays(), [0, 1])

        self.reader.side_effect = ValueError(self.k.url)
        self.setUpForSelection()
        self.tick()
        log = "\n".join(self.logs)
        self.assertRegex(log, r"error ValueError service\.py:\d+")
        self.assertIn("sample failed reading internal ? MiB", log)
        self.assertNotIn(self.k.url, log)

    def test_hold_stage_follows_the_kodi_language(self):
        for locale, stage in (
            ("pl_pl", "Pobieram fragment dźwięku"),
            ("en_gb", "Reading a piece of the audio"),
        ):
            with self.subTest(locale=locale):
                self.k.locale = locale
                self.setUpForSelection()
                self.tick()
                self.panel.return_value.update.assert_any_call(stage, 0)

    def test_start_line_names_version_and_build(self):
        self.k.abort = True
        self.service.run()
        self.assertRegex(self.logs[0], r"^OS-AUTO: started 0\.0\.0 build [0-9a-f]{8}$")

    def test_android_named_download_requires_unique_exact_match(self):
        for marker in ("External", "Zewnętrzne"):
            k = self.autoload(marker, opened=True)
            k.sub = 2
            k.subs[2]["name"] = f"{k.path.stem} ({marker})"
            self.assertEqual(self.tick().track, (2, 0))
            k = self.autoload(marker, opened=True)
            k.sub = 2
            name = k.subs[2]["name"]
            for wrong in ("os_auto_5", name + " other", "other " + name, "External"):
                k.subs[2]["name"] = wrong
                self.assertIsNone(self.tick())
            k.subs[2]["name"] = name
            k.subs[1]["language"] = "pl"
            self.assertIsNone(self.tick())
            k.subs[1]["language"] = "en"
            k.sub = 1
            self.assertIsNone(self.tick())
            k.sub = 2
            self.assertEqual(self.tick().track, (2, 0))
            self.assertFalse(k.events)

    def test_provider_property_lags_new_named_tracks(self):
        key = "os_com:last_loaded_subtitle"
        for active in (2, -1):
            with self.subTest(active=active):
                k = self.autoload(opened=active == 2, relist=False)
                k.sub = active
                path = k.props.pop(key)
                self.assertIsNone(self.tick())
                self.assertIsNone(self.tick())
                k.props[key] = path
                session = self.tick()
                if active < 0:
                    self.assertIsNone(session)
                    self.tick()
                    session = self.tick()
                self.assertEqual(session.track, (2 if active == 2 else 3, 0))
                self.tick()
                self.assertEqual(session.anchors, [(0, 1200)])

        for reason in ("expired", "preexisting", "ambiguous", "renamed"):
            with self.subTest(reason=reason):
                k = self.autoload(opened=True)
                k.sub = 2
                path = k.props.pop(key)
                if reason == "preexisting":
                    self.playback = self.service.Playback()
                elif reason == "ambiguous":
                    k.subs[1]["language"] = "pl"
                elif reason == "renamed":
                    k.subs[2]["name"] = "Other"
                self.assertIsNone(self.tick())
                k.props[key] = path
                k.subs[2]["name"] = k.subs[1]["name"]
                self.assertIsNone(self.tick(10 if reason == "expired" else 1))
                k.sub = -1
                self.assertIsNone(self.tick())
                self.assertIsNone(self.tick(3))
                self.assertFalse(k.events)

    def test_autoload_waits_for_initial_audio_but_respects_viewer(self):
        for override in (False, True):
            with self.subTest(override=override):
                k = self.autoload()
                k.audio = -1
                if not override:
                    key = "os_com:last_loaded_subtitle"
                    path = k.props.pop(key)
                    self.assertIsNone(self.tick())
                    k.props[key] = path
                k.reads.clear()
                self.assertIsNone(self.tick())
                if override:
                    k.enabled = False
                    self.assertIsNone(self.tick())
                    k.enabled = True
                self.assertFalse(k.reads)
                k.audio = 0
                self.tick(40)
                session = self.tick()
                if override:
                    self.assertIsNone(session)
                    self.assertFalse(k.events)
                else:
                    self.assertEqual(session.track, (2, 0))
                    self.assertEqual(self.selected(), [2])
                    self.tick()
                    self.assertEqual(session.anchors, [(0, 1200)])

    def test_android_empty_download_recovers_then_syncs_and_restores_copy(self):
        k = self.autoload(relist=False)
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(0.9))
        self.assertFalse(k.events)
        self.tick(0.1)
        self.assertEqual(self.selected(), [2])
        session = self.tick()
        self.assertEqual(session.track, (3, 0))
        self.feedback.show.assert_not_called()
        path = k.events[1][1]
        self.assertEqual(path.parent, Path(self.service.temp))
        self.assertTrue(path.name.endswith(".pl.srt"))
        self.assertEqual(k.reads, [k.path, path])
        self.assertEqual(path.read_bytes(), self.raw)
        self.assertFalse(self.plays())
        self.tick()
        self.assertEqual(session.track, (4, 0))
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertEqual(self.reader.call_args.args[-1], 0)
        k.audio = 1
        self.tick()
        self.assertEqual(self.selected(), [2, 3, 4, 3])
        self.assertEqual(path.read_bytes(), self.raw)
        self.assertEqual(k.path.read_bytes(), self.raw)
        self.assertNotIn(k.path.name, " ".join(self.logs))

    def test_android_startup_autoselection_requires_no_switch(self):
        k = self.autoload("Zewnętrzne", relist=False)
        self.playback = self.service.Playback()

        def loaded():
            k.sub = 3
            token = k.events[-1][1].name.split(".")[0]
            k.subs[-1].update(name=f"{token} (Zewnętrzne)", language="pl")

        k.after_add = loaded
        self.assertIsNone(self.tick())
        self.tick()
        self.assertEqual(self.tick().track, (3, 0))
        self.assertEqual(self.selected(), [2])

    def test_autoload_waits_for_slow_kodi_and_rejects_stale_or_ambiguous_source(self):
        k = self.autoload()
        self.tick()
        k.list_folder(k.path.parent)
        k.sub = 2
        self.assertEqual(self.tick().track, (2, 0))
        self.assertFalse(k.events)
        for reason in (
            "duplicate",
            "other",
            "embedded",
            "disabled",
            "delay",
            "same",
        ):
            with self.subTest(reason=reason):
                k = self.autoload()
                if reason == "duplicate":
                    k.subs[1]["language"] = "pl"
                elif reason == "other":
                    k.subs[2]["name"] = "os_auto_9 (External)"
                elif reason == "embedded":
                    k.subs[2]["isexternal"] = False
                elif reason == "disabled":
                    k.enabled = False
                elif reason == "delay":
                    k.delay = "+0.250 s"
                elif reason == "same":
                    self.playback.previous = k.subs.copy()
                self.assertIsNone(self.tick())
                self.assertIsNone(self.tick(4))
                self.assertFalse(k.events)

    def test_recovery_stops_or_waits_at_each_step(self):
        for step in ("empty", "relist", "add", "select"):
            for reason in self.REASONS:
                with self.subTest(step=step, reason=reason):
                    k = self.autoload(relist=False)
                    k.playing, k.position, k.after_select = True, 10, None
                    k.url = "https://example.invalid/synthetic.mkv"
                    self.playback.tick()
                    stops = []

                    def now(reason=reason, stops=stops):
                        self.k.after_add = self.k.after_select = None
                        stops.append(self.interrupt(reason))

                    self.tick(0.1)
                    if step != "empty":
                        self.tick()
                        self.assertEqual(self.selected(), [2])
                    if step == "add":
                        k.after_add = now
                    elif step == "select":
                        k.after_select = now
                    else:
                        now()
                    session = self.tick()
                    self.assertEqual(len(stops), 1)
                    before = self.actions()
                    selected, enabled = k.sub, k.enabled
                    if reason == "pause":
                        self.tick(60)
                        self.assertEqual(self.actions(), before)
                        k.speed = 1
                    for _ in range(12):
                        self.tick()
                    if stops[0]:
                        self.assertEqual(self.actions(), before)
                        self.assertEqual((k.sub, k.enabled), (selected, enabled))
                        if reason in ("off", "track", "delay"):
                            self.assertIn(
                                "OS-AUTO: failure viewer-choice file", self.logs
                            )
                            self.assertNotIn(
                                "OS-AUTO: failure not-loaded file", self.logs
                            )
                    else:
                        session = self.playback.session
                        self.assertFalse(session.disabled)
                        self.assertGreater(k.sub, 2)
                        self.assertEqual(session.track, (k.sub, k.audio))
                    self.logs.clear()

    def test_replay_recovers_again(self):
        k = self.autoload()
        self.tick()
        self.service.player.onPlayBackStarted()
        self.tick()
        self.tick()
        self.assertEqual(self.tick().track, (2, 0))
        self.assertEqual(self.selected(), [2])
        self.assertEqual(k.sub, 2)

    def test_recovery_that_fails_for_good_is_reported_once(self):
        for reason in ("parser", "wrong", "unknown", "bad_copy", "refused"):
            with self.subTest(reason=reason):
                k = self.autoload(relist=False)
                self.logs.clear()
                rpc, read = k.rpc, self.service.xbmcvfs.File.readBytes
                if reason == "parser":
                    k.after_select = lambda kodi=k: kodi.settle(-1)
                elif reason in ("wrong", "unknown"):
                    label = "External" if reason == "unknown" else "other (External)"
                    k.after_add = lambda kodi=k, name=label: kodi.subs[-1].update(
                        name=name
                    )

                def refuse(raw, rpc=rpc):
                    return "{}" if "AddSubtitle" in raw else rpc(raw)

                with patch.object(
                    self.service.xbmc,
                    "executeJSONRPC",
                    refuse if reason == "refused" else rpc,
                ):
                    with patch.object(
                        self.service.xbmcvfs.File,
                        "readBytes",
                        (lambda vfs, count: b"") if reason == "bad_copy" else read,
                    ):
                        for _ in range(12):
                            self.tick()
                k.after_select = None
                self.assertEqual(
                    self.selected(), [2, 3, 4] if reason == "parser" else [2]
                )
                self.assertEqual(k.sub, -1)
                self.assertEqual(
                    sum(m == "add" for m, _ in k.events),
                    0 if reason in ("bad_copy", "refused") else 2,
                )
                self.assertFalse(self.plays())
                for line in (
                    "recovery ended not-loaded",
                    "session ended not-loaded",
                    "failure not-loaded file",
                ):
                    self.assertEqual(self.logs.count("OS-AUTO: " + line), 1)
                # The viewer selects the track later and it opens.
                k.files.clear()
                k.sub = 2
                self.tick()
                session = self.tick()
                self.assertFalse(session.disabled)
                self.assertIn("OS-AUTO: recovery ended original", self.logs)

    def test_selecting_a_failed_track_again_restarts_the_recovery(self):
        for repaired in ("original", "copy"):
            with self.subTest(repaired=repaired):
                k = self.autoload(relist=False)
                k.after_select = lambda: self.k.settle(-1)
                for _ in range(12):
                    session = self.tick()
                self.assertEqual(session.disabled, "not-loaded")
                k.after_select = None
                if repaired == "original":
                    self.service.xbmcvfs.listdir = self.listdir
                k.events.clear()
                # The track still does not open, but the repair can work now.
                k.sub = 2
                for _ in range(5):
                    self.tick(0.5)
                self.tick()
                self.tick()
                self.assertFalse(session.disabled)
                self.assertEqual(self.selected()[0], 2)
                self.assertGreater(k.sub, 0)
                self.assert_times(session)

    def test_device_failure_of_automatic_download(self):
        """An old index and a pause ended the recovery."""
        k = self.autoload()
        k.subs, added = k.subs[:1], k.subs[1:]
        path = k.props.pop("os_com:last_loaded_subtitle")
        k.sub = 0
        self.tick()
        # Kodi selects both files itself, right after a reading.
        k.subs = k.subs + added
        k.settle(-1)
        k.props["os_com:last_loaded_subtitle"] = path
        self.assertIsNone(self.tick(0.1))
        self.assertEqual(self.current(), 0)
        k.speed = 0
        for _ in range(60):
            self.assertIsNone(self.tick())
        self.assertFalse(k.events)
        k.speed = 1
        self.tick(0.5)
        session = self.tick()
        self.assertEqual(self.k.events, [("select", 2)])
        self.assertEqual(session.track, (2, 0))
        self.assertIn(
            "OS-AUTO: recovery relist subtitle 2 kodi read nothing", self.logs
        )
        self.assertIn("OS-AUTO: recovery ended original", self.logs)
        self.tick()
        self.assertEqual(session.anchors, [(0, 1200)])

    def test_device_failure_of_selected_download(self):
        """A track that did not open read as a viewer's choice."""
        k = self.autoload()
        k.sub = 0
        self.tick()
        k.sub = 2
        session = self.tick(0.3)
        self.assertEqual(session.track, (2, 0))
        self.tick(0.8)
        self.assertEqual(self.current(), -1)
        self.assertFalse(session.disabled)
        self.tick()
        self.assertEqual(self.selected(), [2])
        self.tick()
        self.assertIsNone(session.lost)
        self.assertEqual((k.sub, self.current()), (2, 2))
        self.assertFalse(session.disabled)
        self.assertFalse(self.plays())
        self.tick()
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertNotIn("viewer-choice", " ".join(self.logs))

    def test_device_failure_of_loaded_manual_download(self):
        """A manual download opened and was never attached."""
        k = self.k
        k.sub = 0
        self.tick()
        # The list changes in a second place, so the addition is not evident.
        k.subs[0]["isdefault"] = True
        path = self.manual_file()
        self.manual_track()
        copy = Path(self.service.temp) / "TempSubtitle.pl.srt"
        copy.write_bytes(path.read_bytes())
        self.assertIsNone(self.tick())
        session = self.tick()
        self.assertEqual(session.track, (2, 2))
        # The next download in this language reuses the file name and the track.
        self.raw = self.raw.replace(b"Line", b"Other")
        second = self.manual_file(2)
        self.assertEqual(session.file[0], str(path))
        # The old session ends, and Kodi does not show the new file yet.
        self.assertIsNone(self.tick())
        copy.write_bytes(second.read_bytes())
        k.sub = 2
        self.assertIsNone(self.tick())
        self.assertEqual(self.tick().file[0], str(second))
        self.assertFalse(k.events)

    def test_manual_download_recovers(self):
        k = self.k
        self.tick()
        path = self.manual_file()
        k.files[2] = Path(self.service.temp) / "missing"
        self.manual_track()
        self.tick()
        for _ in range(4):
            session = self.tick()
        self.assertEqual(session.file[0], str(path))
        self.assertEqual(self.selected()[:2], [2, 3])
        self.assertFalse(session.disabled)
        self.assertGreater(k.sub, 2)

    def test_recovery_formats_and_languages(self):
        cues = [(i * 2000, i * 2000 + 900) for i in range(1, 40)]
        stamp = self.align.stamp
        srt = b"".join(
            b"%d\n%s --> %s\nLine\n\n" % (i, stamp(a), stamp(b))
            for i, (a, b) in enumerate(cues, 1)
        )
        ass = b"[Events]\n" + b"".join(
            b"Dialogue: 0,%s,%s,Default,,0,0,0,,Line\n"
            % (stamp(a, b"0:00:00.00"), stamp(b, b"0:00:00.00"))
            for a, b in cues
        )
        contents = {
            "srt": srt,
            "vtt": b"WEBVTT\n\n" + srt.replace(b",", b"."),
            "ass": ass,
            "ssa": ass,
        }
        iso = {"pol": "pl", "eng": "en", "por": "pt"}
        # The tag of the provider, then the name and language that Kodi makes of it.
        tags = (
            ("pl", "", "pl"),
            ("eng", "", "en"),
            ("pt-br", " pt", "br"),
            ("zh-cn", " cn", "zh"),
            ("zh-tw", " zh", "tw"),
        )
        for (kind, raw), (tag, rest, lang), relist, manual in itertools.product(
            contents.items(), tags, (True, False), (True, False)
        ):
            with self.subTest(kind=kind, tag=tag, relist=relist, manual=manual):
                k = self.autoload("(Zewnętrzne)", relist=relist)
                self.service.xbmc.convertLanguage = lambda name, code: iso.get(
                    name, name
                )
                k.path = k.path.with_name(f"os_auto_9.{tag}.{kind}")
                if manual:
                    copy = k.path.parent / f"TempSubtitle.{lang}.{kind}"
                    copy.write_bytes(raw)
                    folder = Path(self.service.temp) / PROVIDER
                    folder.mkdir(parents=True, exist_ok=True)
                    k.path = folder / f"TempSubtitle.0123abcd.{tag}.{kind}"
                    # Kodi names the track after its own copy.
                    rest = ""
                k.path.write_bytes(raw)
                k.files = {1: copy if manual else k.path}
                k.props["os_com:last_loaded_subtitle"] = str(k.path)
                base = "TempSubtitle" if manual else "os_auto_9"
                k.subs[1:] = [
                    {
                        "index": 1,
                        "name": base + rest + " (Zewnętrzne)",
                        "language": lang,
                    }
                ]
                for _ in range(3):
                    session = self.tick()
                self.assertEqual(session.track, (1 if relist else 2, 0))
                self.assertEqual(session.cues, cues)
                k.path.unlink()
                if manual:
                    copy.unlink()
                if not relist:
                    added = k.events[-2][1].name
                    self.assertRegex(
                        added,
                        rf"^audio_sync_[0-9a-f]{{12}}\.{tag.replace('-', '_')}\.{kind}$",
                    )

    def test_manual_download_with_any_language_name(self):
        # The language of the row, and the tag of our copy: one that Kodi knows, or none.
        rows = {
            "en": ".en",
            "": ".en",  # the provider falls back to it
            "English": ".en",
            "pb": ".pt_br",
            "Portuguese (Brazil)": ".pt_br",
            "Chinese (simplified)": "",
            "St. x - y [z]": "",
            "Język polski": "",
            "中文": "",
            "Klingon": "",
        }
        contents = {
            "srt": self.raw,
            "vtt": b"WEBVTT\n\n" + self.raw.replace(b",", b"."),
            "ass": self.as_ass(),
        }
        for (label, tag), (kind, raw), proof in itertools.product(
            rows.items(), contents.items(), ("bytes", "list")
        ):
            with self.subTest(label=label, kind=kind, proof=proof):
                k = self.autoload(opened=True)
                k.sub = 2
                self.assertIsNotNone(self.tick())
                self.logs.clear()
                index = self.pick(label, kind, raw)
                copy = k.files[index]
                if proof == "list":
                    # Only the time and the list tell. Kodi's copy cannot be compared.
                    copy.write_bytes(b"")
                    if not k.subs[index]["language"]:
                        self.assertIsNone(self.tick())
                        copy.write_bytes(raw)
                for _ in range(4):
                    session = self.tick()
                self.assertEqual(session.file[0], str(k.path))
                self.assertEqual(session.original, index)
                self.assertEqual(session.anchors, [(0, 1200)])
                added = [path.name for kind, path in k.events if kind == "add"][-1]
                self.assertRegex(added, rf"^audio_sync_[0-9a-f]{{12}}{tag}\.{kind}$")
                lines = [x for x in self.logs if x.startswith("OS-AUTO: attached ")]
                self.assertEqual(len(lines), 1)
                code = tag[1:].replace("_", "-") or "?"
                self.assertTrue(lines[0].endswith(f" {kind} {code}"), lines)

    def test_tracks_that_kodi_lists_alike(self):
        """Unknown languages share a track. Two formats of one language get two."""
        k = self.autoload(opened=True)
        for label, kind in (
            ("Chinese (simplified)", "srt"),
            ("English", "srt"),
            ("Klingon", "srt"),
            ("Klingon", "ass"),
            ("English", "ass"),
            ("English", "srt"),
            ("Chinese (simplified)", "srt"),
        ):
            with self.subTest(label=label, kind=kind):
                self.raw = self.raw.replace(b"Line", b"Line ")
                raw = self.as_ass() + b"\n" * len(k.subs) if kind == "ass" else self.raw
                index = self.pick(label, kind, raw)
                for _ in range(3):
                    session = self.tick()
                self.assertEqual(session.file[0], str(k.path))
                self.assertEqual(session.original, index)
        own = [sub for sub in k.subs if sub["name"].startswith("TempSubtitle")]
        self.assertEqual(len(own), 4)

    def test_automatic_download_with_any_language_name(self):
        for tag, name, code in (
            ("english", "os_auto_9 english", ""),
            ("english", "os_auto_9", "en"),
            ("portuguese (brazil)", "os_auto_9 (brazil)", "pt"),
            ("中文 (繁體)", "os_auto_9 中文 (繁體)", ""),
            ("", "os_auto_9", ""),
        ):
            with self.subTest(tag=tag, name=name):
                k = self.autoload()
                k.path = k.path.with_name(f"os_auto_9.{tag}.srt")
                k.path.write_bytes(self.raw)
                k.files = {1: k.path}
                k.props["os_com:last_loaded_subtitle"] = str(k.path)
                k.subs[1:] = [
                    {"index": 1, "name": name + " (External)", "language": code}
                ]
                for _ in range(4):
                    session = self.tick()
                self.assertEqual(session.original, 1)
                self.assertEqual(session.anchors, [(0, 1200)])
                k.path.unlink()

    def test_cleanup_knows_region_tags(self):
        folder = Path(self.service.temp)
        old = [
            folder / f"audio_sync_0123456789ab{tag}.srt"
            for tag in ("", ".pl", ".eng", ".pt-br", ".pt_br")
        ]
        kept = folder / "audio_sync_other.pt_br.srt"
        for path in (*old, kept):
            path.write_bytes(self.raw)
        self.service.time.time = lambda: kept.stat().st_mtime + 90000
        self.k.abort = True
        self.service.run()
        self.assertEqual([path.exists() for path in (*old, kept)], [False] * 5 + [True])

    def test_one_file_gives_one_reason(self):
        k = self.autoload()
        k.path.write_bytes(b"{100}{200}Line\n" * 50)
        for _ in range(60):
            self.tick()
        failures = [line for line in self.logs if " failure " in line]
        self.assertEqual(failures, ["OS-AUTO: failure unsupported file"])
        self.assertFalse(k.events)

        # Kodi can show this one, the addon cannot use it.
        self.logs.clear()
        k.path = k.path.with_suffix(".sub")
        k.path.write_bytes(self.raw)
        k.props["os_com:last_loaded_subtitle"] = str(k.path)
        self.tick()
        self.tick()
        self.assertEqual(
            self.logs,
            ["OS-AUTO: not attached unsupported", "OS-AUTO: failure unsupported file"],
        )

    def test_failed_reading_is_no_choice(self):
        session = self.tick()
        for answer in ("{}", '{"result": {}}'):
            with patch.object(
                self.service.xbmc, "executeJSONRPC", lambda raw, answer=answer: answer
            ):
                self.tick()
                self.assertFalse(session.valid(self.service.properties()))
            self.assertFalse(session.disabled)
        self.k.delay = ""
        self.assertIs(self.tick(), session)
        self.assertFalse(session.disabled)

    def manual_file(self, number=1, age=0, directory=None):
        k = self.k
        directory = directory or (
            Path(self.service.temp)
            / "addon_data/service.subtitles.opensubtitles-com/temp"
        )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"TempSubtitle.{number:08x}.pl.srt"
        path.write_bytes(self.raw)
        epoch = path.stat().st_mtime - k.clock + age
        self.service.time.time = lambda: epoch + k.clock
        k.props["os_com:last_loaded_subtitle"] = str(path)
        return path

    def manual_track(self, marker="External"):
        k = self.k
        self.service.xbmc.getLocalizedString = lambda key: marker
        k.sub = index = len(k.subs)
        k.subs.append(
            {"index": index, "language": "pl", "name": f"TempSubtitle ({marker})"}
        )

    def test_manual_picker_both_orders_and_repeated_download(self):
        k = self.k
        key = "os_com:last_loaded_subtitle"
        k.props.pop(key)
        k.speed = 0
        self.tick()
        self.manual_file()
        self.assertIsNone(self.tick())
        self.manual_track("Zewnętrzne")
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(90))
        self.assertFalse(k.events)
        k.speed = 1
        first = self.tick()
        self.assertEqual(first.track, (2, 2))
        for number in (2, 3):
            k.speed = 0
            if number == 3:
                k.props.pop(key)
            self.manual_track()
            self.assertIs(self.tick(), first)
            path = self.manual_file(number)
            self.assertIsNone(self.tick())
            k.speed = 1
            first = self.tick(60)
            self.assertEqual(first.track, (number + 1, 2))
            self.assertEqual(first.file[0], str(path))
        self.assertFalse(k.events)
        self.tick()
        self.assertEqual(first.anchors, [(0, 1200)])
        self.manual_file(4)
        self.manual_track()
        self.assertEqual(self.tick().track, (6, 2))

    def test_manual_overlapping_files_never_claim_stripped_track(self):
        k = self.k
        key = "os_com:last_loaded_subtitle"
        for order in ("same_tick", "file_first", "empty_then_track", "three_files"):
            with self.subTest(order=order):
                self.playback = self.service.Playback()
                k.props.pop(key, None)
                k.subs = k.subs[:2]
                k.sub = 1
                k.speed = 0
                self.tick()
                self.manual_file()
                self.tick()
                if order == "empty_then_track":
                    k.props.pop(key)
                    self.manual_track()
                    self.tick()
                self.manual_file(2)
                if order in ("file_first", "three_files"):
                    self.tick()
                if order == "three_files":
                    self.manual_file(3)
                if order != "empty_then_track":
                    self.manual_track()
                self.assertIsNone(self.tick())
                k.speed = 1
                self.assertIsNone(self.tick(60))
                self.assertIsNone(self.tick())
                self.assertFalse(k.events)
                self.manual_file(4)
                self.manual_track()
                self.assertEqual(self.tick().track, (3, 2))

    def test_manual_requires_fresh_unique_selected_external_append(self):
        k = self.k
        for reason in (
            "old",
            "late_track",
            "late_file",
            "preexisting",
            "ambiguous",
            "internal",
            "wrong_language",
            "disabled",
            "delay",
            "unselected",
            "renamed",
            "other_directory",
            "reordered",
            "replay",
            "two_polls",
        ):
            with self.subTest(reason=reason):
                self.playback = self.service.Playback()
                k.props.pop("os_com:last_loaded_subtitle", None)
                k.subs = k.subs[:2]
                k.sub = 1
                k.enabled = reason != "disabled"
                k.delay = "0.5 s" if reason == "delay" else "0.000 s"
                if reason != "preexisting":
                    self.tick()
                if reason in ("late_file", "two_polls"):
                    self.manual_track()
                    self.tick()
                self.manual_file(
                    age=40 if reason == "old" else 0,
                    directory=k.path.parent if reason == "other_directory" else None,
                )
                if reason == "late_track":
                    self.tick()
                if reason == "ambiguous":
                    self.manual_track()
                if reason != "late_file":
                    self.manual_track()
                if reason == "internal":
                    k.subs[-1]["isexternal"] = False
                if reason == "wrong_language":
                    k.subs[-1]["language"] = "en"
                if reason == "unselected":
                    k.sub = 1
                if reason == "renamed":
                    k.subs[-1]["name"] = "OtherTempSubtitle (External)"
                if reason == "reordered":
                    k.subs[:2] = reversed(k.subs[:2])
                if reason == "replay":
                    self.service.player.onPlayBackStarted()
                self.assertIsNone(self.tick(5 if reason.startswith("late") else 1))
                self.assertIsNone(self.tick())
                self.assertFalse(k.events)

    def test_generic_download_waits_for_selected_addition(self):
        k = self.k
        key = "os_com:last_loaded_subtitle"
        path = k.props.pop(key)
        self.assertIsNone(self.tick())
        k.props[key] = path
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(10))
        k.subs.append({"index": 2, "name": "External", "language": "pl"})
        self.assertIsNone(self.tick())
        k.sub = 2
        self.assertEqual(self.tick().track, (2, 2))
        self.assertFalse(k.events)

    def test_truncated_guide_keeps_tail_seek_eligible(self):
        self.k.props["magic_subsync.audio_only"] = ""
        s = self.tick()
        self.index_times.return_value = [[a + 1500 for a, _ in s.cues[:390]]]
        self.tick()
        self.assertFalse(s.guided)
        self.lan.request.side_effect = [result(1500), result(-1700), result(-1650)]
        self.tick()
        self.seek(1400)
        self.tick()
        self.tick()
        self.assertGreaterEqual(self.reader.call_args.args[1], 1400)
        self.assertEqual([v for _, v in s.anchors], [1500, -1700])
        self.assertEqual(self.reader.call_count, 3)
        self.assertEqual(self.plays(), [0, 1, 0, 1])

    def test_soundtrack_switch_repeats_feedback_for_same_shift(self):
        session = self.tick()
        self.tick()
        self.assertEqual(session.anchors, [(0, 1200)])
        self.feedback.show.assert_called_once()
        self.k.audio = 0
        self.tick()
        self.assertEqual(self.k.sub, 1)
        self.feedback.show.assert_called_once()
        self.tick()
        self.assertEqual(self.selected(), [2, 1, 3])
        self.assertEqual(session.track, (3, 0))
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertEqual(self.feedback.show.call_count, 2)

    def test_soundtrack_switch_restores_original_on_miss(self):
        s = self.tick()
        self.tick()
        self.assertEqual(self.k.sub, 2)
        self.k.audio = 0
        self.lan.request.return_value = None
        self.tick()
        self.tick()
        self.assertEqual(self.selected(), [2, 1])
        self.assertEqual(self.k.sub, 1)
        self.assertEqual(s.track, (1, 0))
        self.assertEqual(s.anchors, [(0, 0)])
        self.assertFalse(s.points)
        self.assertEqual(self.reader.call_args.args[-1], 0)

    def test_manual_selection_during_soundtrack_switch(self):
        self.tick()
        self.tick()
        self.k.audio = 0
        properties = self.service.properties

        def change(tracks=False):
            if tracks:
                self.k.sub = 0
            return properties(tracks)

        with patch.object(self.service, "properties", change):
            self.tick()
        self.tick()
        self.assertEqual(self.k.sub, 0)
        self.assertEqual(self.selected(), [2])

    def test_pending_resume_across_failed_checks_and_viewer_takeover(self):
        s = self.tick()
        call = self.service.call
        for takeover in (False, True):
            with self.subTest(takeover=takeover):
                s.disabled = False
                failures = iter([{}, RuntimeError()])

                def flaky(method, failures=failures, **params):
                    if params.get("properties") == ["speed"]:
                        failure = next(failures, None)
                        if isinstance(failure, Exception):
                            raise failure
                        if failure is not None:
                            return failure
                    return call(method, **params)

                with patch.object(self.service, "call", flaky):
                    with s.hold():
                        s.disabled = True
                    self.tick()
                    self.assertTrue(s.holding)
                    self.assertEqual(self.k.speed, 0)
                    if takeover:
                        self.service.player.onPlayBackResumed()
                        self.k.speed = 0
                    self.tick()
                    self.assertFalse(s.holding)
                    self.assertEqual(self.k.speed, 0 if takeover else 1)
        self.assertEqual(self.plays(), [0, 1, 0])

    def test_attachment(self):
        k = self.k
        k.props["os_com:last_loaded_subtitle_for"] = "other"
        self.assertIsNone(self.tick())
        k.props["os_com:last_loaded_subtitle_for"] = k.url
        k.sub = 0
        self.assertIsNone(self.tick())
        k.sub = 1
        k.enabled = False
        self.assertIsNone(self.tick())
        k.enabled = True
        k.subs.append({"index": 2, "name": "", "language": "en"})
        k.sub = 2
        self.assertIsNone(self.tick())
        k.subs[2]["language"] = "pl"
        k.delay = "+0.250 s"
        self.assertIsNone(self.tick())
        k.delay = "0.000 s"
        self.assertEqual(self.tick().track, (2, 2))

    def test_invalid_override_blocks_cloud_without_pairing(self):
        self.lan.configured.return_value = False
        self.lan.overrides.return_value = ("invalid", None)
        self.opt_in.return_value = True
        self.lan.request.return_value = None
        self.tick()
        self.tick()
        self.align.request.assert_not_called()
        self.lan.request.assert_called_once()

    def test_hidden_feedback_does_not_disable_correction(self):
        self.show_sync = False
        self.tick()
        self.assertEqual(self.tick().track, (2, 2))
        self.feedback.show.assert_not_called()

    def test_audio_only_paired_with_exhausted_quota_and_signed_shifts(self):
        self.align.budget.available = Mock(return_value=False)
        self.tick()
        session = self.tick()
        self.assertEqual(self.plays(), [0, 1])
        self.assertEqual(self.selected(), [2])
        self.assertEqual(self.k.sub, 2)
        self.assertEqual(session.track, (2, 2))
        self.assertEqual(self.reader.call_args.args[-1], 2)
        self.assertEqual(self.lan.request.call_args.args[1:3], (16000, bytes(320)))
        self.assertEqual(session.anchors, [(0, 1200)])
        self.lan.request.return_value = result(-3100)
        self.tick(13)
        self.assertEqual(session.anchors, [(0, 1200)])
        self.tick()
        self.assertEqual(session.anchors[-1][1], -3100)
        self.assertTrue(session.install(session.in_force()))
        self.assertEqual(self.feedback.show.call_count, 2)
        self.service.player.onPlayBackStopped()
        self.feedback.close.assert_called_once()
        self.assertEqual(self.k.sub, 3)
        self.assertEqual(self.k.path.read_bytes(), self.raw)
        path = [v for k, v in self.k.events if k == "add"][-1]
        self.assertEqual(path.read_bytes(), self.align.shift(self.raw, session.anchors))
        self.assertNotIn(str(self.k.path), " ".join(self.logs))
        self.assertNotIn(self.k.url, " ".join(self.logs))
        self.align.request.assert_not_called()
        self.align.budget.available.assert_not_called()
        self.align.local_fit.assert_not_called()

    def test_refine_then_continue_ahead(self):
        self.lan.request.side_effect = [
            result(700),
            result(-1200),
            result(730),
            result(400),
        ]
        self.tick()
        self.tick()
        self.tick(13)
        s = self.playback.session
        before = s.anchors[-1][0]
        self.tick(13)
        self.assertGreater(s.anchors[-1][0], before)
        self.tick(13)
        self.assertEqual([delay for _, delay in s.anchors], [700, -1200, 400])
        self.assertEqual(len(s.points), 4)
        self.assertEqual(self.plays(), [0, 1])

    def test_guide_and_bad_guide(self):
        self.k.props["magic_subsync.audio_only"] = ""
        s = self.tick()
        self.index_times.return_value = [[], [a + 950 for a, b in s.cues]]
        self.tick()
        self.assertTrue(s.guided)
        self.assertEqual(s.anchors, [(0, 950)])
        self.seek(900)
        self.tick()
        self.tick()
        self.assertFalse(self.plays())
        self.index_times.return_value = [list(range(0, 1200000, 3000))]
        self.service.player.onPlayBackStarted()
        self.k.sub = 1
        self.k.subs = self.k.subs[:2]
        s = self.tick()
        self.tick()
        self.tick()
        self.assertFalse(s.guided)
        self.assertEqual(self.plays(), [0, 1])

    def test_jump_during_first_sample_then_later_jump_and_covered_seek(self):
        self.tick()

        def stale(*args):
            self.seek(850)
            self.lan.request.side_effect = None
            return result(-3333)

        self.lan.request.side_effect = stale
        s = self.tick()
        self.assertFalse(s.points)
        self.assertFalse(self.selected())
        self.tick()
        self.tick()
        self.assertGreaterEqual(self.reader.call_args.args[1], 850)
        self.assertEqual(self.selected(), [2])
        self.assertEqual(s.anchors, [(0, 1200)])
        self.seek(1300)
        self.lan.request.return_value = result(-1500)
        self.tick()
        self.tick()
        self.assertGreaterEqual(self.reader.call_args.args[1], 1300)
        self.assertEqual(self.selected(), [2, 3])
        self.assertEqual(self.plays(), [0, 1, 0, 1, 0, 1])
        self.seek(895)
        self.tick()
        self.tick()
        self.assertEqual(len(self.plays()), 6)

    def test_seek_without_callback_cancels_stale_sample(self):
        self.tick()
        self.k.wait_event = lambda: setattr(self.k, "position", 630)
        s = self.tick()
        self.assertFalse(s.points)
        self.assertFalse(self.selected())
        self.tick()
        self.tick()
        self.assertGreaterEqual(self.reader.call_args.args[1], 630)

    def test_user_paused_before_wait(self):
        self.tick()
        self.k.speed = 0
        self.tick()
        self.assertFalse(self.plays())
        self.reader.assert_not_called()

    def test_audio_changes_while_sampling(self):
        self.tick()
        self.k.wait_event = lambda: setattr(self.k, "audio", 0)
        s = self.tick()
        self.assertFalse(s.points)
        self.assertFalse(self.selected())
        self.tick()
        self.tick()
        self.assertEqual(self.reader.call_args.args[-1], 0)
        self.assertEqual(s.track, (2, 0))

    def test_play_skips_and_pause_after_play_stays_paused(self):
        self.tick()

        def skip():
            self.k.speed = 1
            self.service.player.onPlayBackResumed()

        self.k.wait_event = skip
        self.tick()
        self.assertEqual(self.plays(), [0])
        self.assertFalse(self.selected())
        self.panel.return_value.close.assert_called_once()
        self.seek(600)
        self.tick()

        def pause_again():
            skip()
            self.k.speed = 0

        self.k.wait_event = pause_again
        self.tick()
        self.assertEqual(self.plays(), [0, 0])
        self.assertEqual(self.k.speed, 0)
        self.tick(20)
        self.assertEqual(self.plays(), [0, 0])

    def test_replay_during_wait_never_resumes_new_player(self):
        self.tick()
        self.k.wait_event = self.service.player.onPlayBackStarted
        self.tick()
        self.assertEqual(self.plays(), [0])
        self.assertFalse(self.selected())

    def test_abort_releases_owned_pause(self):
        self.tick()
        self.k.wait_event = lambda: setattr(self.k, "abort", True)
        self.tick()
        self.assertEqual(self.plays(), [0, 1])
        self.assertFalse(self.selected())

    def test_exception_after_pause_always_resumes(self):
        s = self.tick()
        with self.assertRaises(RuntimeError), s.hold():
            raise RuntimeError("cancelled")
        self.assertEqual(self.plays(), [0, 1])
        self.panel.return_value.close.assert_called_once()

    def test_paired_outage_and_weak_evidence(self):
        self.tick()
        self.lan.request.side_effect = [
            OSError("private"),  # a defect of the addon, not of the server
            None,
            result(0),
            result(800, 0.1),
        ]
        self.panel.side_effect = RuntimeError()
        self.tick()
        self.assertEqual(self.plays(), [0, 1])
        self.tick(12)
        self.tick(12)
        s = self.tick(12)
        self.assertEqual(list(s.points.values()), [0])
        self.assertFalse(self.selected())
        self.assertNotIn("private", " ".join(self.logs))
        self.align.request.assert_not_called()
        self.align.local_fit.assert_not_called()

    def test_unpaired_private_by_default_and_on_settings_errors(self):
        self.lan.configured.return_value = False
        self.align.local_fit.return_value = 1100
        for value in (False, None, "true", 1, RuntimeError("private")):
            with self.subTest(value=value):
                self.opt_in.side_effect = (
                    value if isinstance(value, Exception) else None
                )
                self.opt_in.return_value = value
                self.setUpForSelection()
                self.assertEqual(self.tick().anchors, [(0, 1100)])
        self.lan.request.assert_not_called()
        self.align.request.assert_not_called()
        self.assertNotIn("private", " ".join(self.logs))

    def test_paired_override_even_with_invalid_pairing_and_opt_in(self):
        self.opt_in.side_effect = lambda key: key == "allow_cloud"
        self.service.lan = load("lan")
        pairing = Path(self.service.temp) / "lan.json"
        pairing.write_text("invalid")
        self.tick()
        self.tick()
        pairing.unlink()
        self.tick(20)
        # Analysis continues on this device, also after the file is gone.
        self.assertEqual(self.reader.call_count, 2)
        self.assertEqual(self.align.local_fit.call_count, 2)
        self.assertEqual(
            {c.args for c in self.opt_in.mock_calls}, {("cloud_fallback",)}
        )
        self.align.request.assert_not_called()
        self.assertFalse(self.selected())
        # Later samples without a match add no second message.
        self.assertEqual(
            self.views(), [("reason_pairing_again", "failure_keeps_trying")]
        )

    def test_sufficient_guide_avoids_public_work(self):
        self.k.props["magic_subsync.audio_only"] = ""
        self.lan.configured.return_value = False
        self.opt_in.return_value = True
        s = self.tick()
        self.index_times.return_value = [[a + 950 for a, _ in s.cues]]
        self.tick()
        self.tick(20)
        self.seek(900)
        self.tick()
        self.tick(30)
        self.assertEqual(s.anchors, [(0, 950)])
        self.assertTrue(s.guided)
        self.setUpForSelection()
        with patch.object(self.playback.session, "install", return_value=False):
            self.tick()
        self.tick(20)
        self.reader.assert_not_called()
        self.align.request.assert_not_called()
        self.assertFalse(self.plays())

    def cloud(self):
        """Real worker and quota. Simulate Kodi's event loop and all HTTP traffic."""
        self.assertEqual(
            Path(self.align.budget.path), Path(self.service.temp) / "sync-quota.json"
        )
        self.lan.configured.return_value = False
        self.opt_in.return_value = True
        self.service.threading = threading
        self.service.monitor.waitForAbort = self.wait_for_worker
        self.align.time = SimpleNamespace(
            time=lambda: self.k.clock, monotonic=lambda: self.k.clock, sleep=self.k.wait
        )
        self.align.budget = self.align.SyncBudget(self.service.temp)
        self.align.request = self.request
        self.http = Mock()
        self.http.post.return_value = Mock(
            status_code=202, headers={}, json=lambda: {"job_id": "id"}
        )
        self.http.get.return_value = Mock(
            status_code=200,
            headers={},
            json=lambda: {"status": "done", "result": result(1200)},
        )
        offline = patch.dict(sys.modules, {"requests": self.http})
        offline.start()
        self.addCleanup(offline.stop)
        self.addCleanup(self.join_worker)

    def wait_for_worker(self, seconds):
        time.sleep(0.001)
        return self.k.wait(seconds)

    def join_worker(self):
        if self.service.worker:
            self.service.worker.join(timeout=1)
            self.assertFalse(self.service.busy())

    def test_cloud_real_worker_rechecks_and_sends_only_clip_and_timings(self):
        self.cloud()
        reads = []

        def consent(key):
            reads.append((threading.current_thread(), key))
            return True

        self.opt_in.side_effect = consent
        self.tick()
        s = self.tick()
        self.assertGreater(len(reads), 4)
        self.assertEqual(set(reads), {(threading.current_thread(), "allow_cloud")})
        self.assertEqual(s.anchors, [(0, 1200)])
        self.assertEqual(self.plays(), [0, 1])
        self.http.post.assert_called_once()
        self.http.get.assert_called_once()
        self.assertEqual(self.reader.call_args.args[2], 65)
        files = self.http.post.call_args.kwargs["files"]
        self.assertEqual(set(files), {"audio", "subtitle"})
        self.assertIn(b"Dialogue.", files["subtitle"][1])
        payload = str(self.http.mock_calls)
        for private in (self.k.url, self.k.path.name, "Line"):
            self.assertNotIn(private, payload)
        self.assertTrue((Path(self.service.temp) / "sync-quota.json").is_file())
        self.opt_in.return_value = False
        self.opt_in.side_effect = None
        self.tick(20)
        self.align.local_fit.assert_called_once()
        self.http.post.assert_called_once()

    def test_consent_revoked_after_decoding_prevents_post(self):
        self.cloud()

        def revoke(*args, **kwargs):
            self.opt_in.return_value = False
            return 16000, bytes(320)

        self.reader.side_effect = revoke
        self.tick()
        self.tick()
        self.join_worker()
        self.http.post.assert_not_called()
        self.assertEqual(self.plays(), [0, 1])
        self.assertNotIn("error", " ".join(self.logs))

    def test_cancellation_between_post_and_poll(self):
        self.cloud()
        for reason in ("pairing", "revoked", "error", "seek"):
            with self.subTest(reason=reason):
                self.lan.configured.return_value = False
                self.opt_in.return_value = True
                self.opt_in.side_effect = None
                self.align.budget = self.align.SyncBudget()
                self.http.post.reset_mock()

                def cancel(*args, reason=reason, **kwargs):
                    if reason == "pairing":
                        self.lan.configured.return_value = True
                    elif reason == "revoked":
                        self.opt_in.return_value = False
                    elif reason == "error":
                        self.opt_in.side_effect = RuntimeError()
                    else:
                        self.seek(850)
                    return self.http.post.return_value

                self.http.post.side_effect = cancel
                self.setUpForSelection()
                self.tick()
                self.join_worker()
                self.http.post.assert_called_once()
                self.http.get.assert_not_called()
                self.assertFalse(self.selected())
                self.assertEqual(self.k.speed, 1)

    def test_cloud_revocation_during_poll_and_duplicate_seek(self):
        self.cloud()

        def revoke(*args, **kwargs):
            self.opt_in.return_value = False
            return Mock(status_code=200, headers={}, json=lambda: {"status": "queued"})

        self.http.get.side_effect = revoke
        self.tick()
        self.tick()
        self.join_worker()
        self.http.get.assert_called_once()
        self.assertFalse(self.selected())
        self.assertEqual(self.k.speed, 1)
        self.opt_in.return_value = True
        self.seek(10)
        self.tick(70)
        self.tick()
        self.http.post.assert_called_once()

    def fail_server(self, reason="server-unreachable", **switches):
        """A paired server fails. switches: consent by key, off by default."""
        self.cloud()
        self.lan.configured.return_value = True
        self.lan.request.side_effect = self.service.status.Failure(reason, "connect")
        self.switches = switches
        self.opt_in.side_effect = lambda key: self.switches.get(key, False)
        self.align.local_fit.return_value = 900

    def test_analysis_for_every_pairing_switch_and_server_state(self):
        self.fail_server()
        failures = ("server-unreachable", "server-error", "pairing-again")
        states = {"match": result(1200), "no match": None}
        for reason in failures:
            states[reason] = self.service.status.Failure(reason, "connect")
        fields = {"empty": ("", None), "filled": ("10.0.0.2", None), "bad": ValueError}
        self.align.local_fit.return_value = 900
        cloud = self.align.request = Mock(return_value=result(700))
        for file, field, older, newer, state in itertools.product(
            (False, True), fields, (False, True), (False, True), states
        ):
            with self.subTest(
                file=file, field=field, older=older, newer=newer, state=state
            ):
                self.lan.configured.return_value = file
                self.lan.overrides.side_effect = [fields[field]] * 200
                self.lan.request.side_effect = [states[state]]
                self.switches = {"allow_cloud": older, "cloud_fallback": newer}
                for mock in (self.lan.request, cloud, self.align.local_fit):
                    mock.reset_mock()
                self.reader.reset_mock()
                self.logs.clear()
                self.setUpForSelection()
                session = self.tick()
                self.join_worker()

                server = file or field != "empty"
                failed = server and state in failures
                if server and not failed:
                    expected = [(0, 1200)] if state == "match" else [(0, 0)]
                    uploads = local = 0
                else:
                    uploads = int(newer if server else older)
                    local = 1 - uploads
                    expected = [(0, 700 if uploads else 900)]
                self.assertEqual(session.anchors, expected)
                self.assertEqual(self.lan.request.call_count, int(server))
                self.assertEqual(cloud.call_count, uploads)
                self.assertEqual(self.align.local_fit.call_count, local)
                self.reader.assert_called_once()
                reported = [x for x in self.logs if x.startswith("OS-AUTO: failure")]
                quiet = state == "no match" and server
                expected = ["no-match" if quiet else state] * (failed or quiet)
                self.assertEqual(
                    reported, [f"OS-AUTO: failure {reason} file" for reason in expected]
                )

    def test_fallback_never_uploads_with_the_switch_off(self):
        self.fail_server(allow_cloud=True)
        self.tick()
        self.assertEqual(self.tick().anchors, [(0, 900)])
        self.assertFalse(self.http.mock_calls)
        # The next sample tries the server again and its result wins.
        self.lan.request.side_effect = None
        self.tick(13)
        self.assertEqual(self.lan.request.call_count, 2)
        self.assertEqual(self.align.local_fit.call_count, 1)

    def test_fallback_asks_for_consent_before_upload_and_poll(self):
        self.fail_server()
        clip = 16000, bytes(320)
        for step, posts in (("decode", 0), ("post", 1)):
            with self.subTest(step=step):
                self.switches = {"cloud_fallback": True}
                self.align.budget = self.align.SyncBudget()
                self.align.local_fit.reset_mock()
                self.http.reset_mock()

                def revoke(*args, value=None, **kwargs):
                    self.switches = {"allow_cloud": True}
                    return value

                accepted = self.http.post.return_value
                self.reader.side_effect = (
                    (lambda *a, **k: revoke(value=clip)) if step == "decode" else None
                )
                self.http.post.side_effect = lambda *a, value=accepted, **k: revoke(
                    value=value
                )
                self.setUpForSelection()
                session = self.tick()
                self.join_worker()
                self.assertEqual(self.http.post.call_count, posts)
                self.http.get.assert_not_called()
                self.align.local_fit.assert_called_once()
                self.assertEqual(session.anchors, [(0, 900)])

    def test_fallback_keeps_quota_and_uses_the_device_when_it_is_spent(self):
        self.fail_server(cloud_fallback=True)
        limited = Mock(status_code=429, headers={"Retry-After": "900"})
        for case, jobs, posts in (("spent", 30, 0), ("refused", 0, 1)):
            with self.subTest(case=case):
                self.align.budget = self.align.SyncBudget()
                self.align.budget.jobs = [self.align.budget.now()] * jobs
                self.http.post.reset_mock()
                self.http.post.return_value = limited
                self.reader.reset_mock()
                self.logs.clear()
                self.setUpForSelection()
                self.assertEqual(self.tick().anchors, [(0, 900)])
                self.join_worker()
                self.assertEqual(self.http.post.call_count, posts)
                self.reader.assert_called_once()
                self.assertIn("OS-AUTO: failure server-unreachable file", self.logs)
                self.assertIn("OS-AUTO: failure cloud-limit file", self.logs)

    def test_only_a_finished_cloud_job_is_a_verdict_on_the_sample(self):
        def reply(status, body=None, **headers):
            headers = {k.replace("_", "-"): v for k, v in headers.items()}
            return Mock(status_code=status, headers=headers, json=lambda: body)

        queued = reply(202, {"job_id": "id"})
        limit, verdict = "cloud-limit", "verdict"
        rows = {
            "no match": (queued, reply(200, {"status": "done", "result": {}}), verdict),
            "503": (reply(503), None, "http-503"),
            "503 to a poll": (queued, reply(503), "http-503"),
            "connection": (OSError("private"), None, "connection"),
            "connection during a poll": (queued, OSError("private"), "connection"),
            "429 short": (reply(429, Retry_After="30"), None, limit),
            "429 long": (reply(429, Retry_After="900"), None, limit),
            "429 bare": (reply(429), None, limit),
            "429 to a poll": (queued, reply(429, Retry_After="30"), limit),
            "unreadable": (reply(200, []), None, "reply"),
            "job failed": (queued, reply(200, {"status": "error"}), "job"),
            "out of time": (queued, reply(200, {"status": "running"}), "timeout"),
        }
        self.fail_server()
        for server, name in itertools.product((True, False), rows):
            with self.subTest(server=server, reply=name):
                post, poll, end = rows[name]
                self.lan.configured.return_value = server
                self.switches = {"cloud_fallback" if server else "allow_cloud": True}
                self.align.budget = self.align.SyncBudget()
                self.http.reset_mock()
                self.http.post.side_effect = [post]
                self.http.get.side_effect = [poll] * 30
                self.align.local_fit.reset_mock()
                self.reader.reset_mock()
                self.logs.clear()
                self.setUpForSelection()
                session = self.tick()
                self.join_worker()

                device = end != verdict
                self.http.post.assert_called_once()
                self.reader.assert_called_once()
                self.assertEqual(self.align.local_fit.call_count, int(device))
                self.assertEqual(session.anchors, [(0, 900 if device else 0)])
                self.assertEqual(
                    "OS-AUTO: no reliable match cloud" in self.logs, not device
                )
                reported = ["server-unreachable"] * server + [limit] * (end == limit)
                reported += ["no-match"] * (not device)
                self.assertEqual(
                    [x for x in self.logs if x.startswith("OS-AUTO: failure")],
                    [f"OS-AUTO: failure {reason} file" for reason in reported],
                )
                logs = " ".join(self.logs)
                self.assertNotIn("private", logs)
                if device and end != limit:
                    self.assertIn(f"fallback after cloud {end}", logs)

    def test_cancelled_cloud_job_starts_no_device_analysis(self):
        self.fail_server()
        for server in (True, False):
            with self.subTest(server=server):
                self.lan.configured.return_value = server
                self.switches = {"cloud_fallback" if server else "allow_cloud": True}
                self.align.budget = self.align.SyncBudget()
                self.http.get.reset_mock()

                def leave(*args, **kwargs):
                    self.seek(850)
                    return Mock(status_code=503, headers={})

                self.http.get.side_effect = leave
                self.logs.clear()
                self.setUpForSelection()
                self.tick()
                self.join_worker()
                self.http.get.assert_called_once()
                self.align.local_fit.assert_not_called()
                self.assertFalse(self.selected())
                self.assertIn("failure cancelled file", " ".join(self.logs))

    def test_usable_index_blocks_the_cloud_after_a_server_failure(self):
        self.fail_server(allow_cloud=True, cloud_fallback=True)
        self.k.props["magic_subsync.audio_only"] = ""
        for installed in (True, False):
            with self.subTest(installed=installed):
                self.align.local_fit.reset_mock()
                self.lan.request.reset_mock()
                self.setUpForSelection()
                s = self.playback.session
                self.index_times.return_value = [[a + 950 for a, _ in s.cues]]
                if installed:
                    self.tick()
                else:
                    # The switch is retried before audio is analyzed.
                    with patch.object(s, "install", return_value=False):
                        for _ in range(self.service.SWITCH_TRIES):
                            self.tick(6)
                self.assertTrue(s.guide_found)
                self.assertEqual(s.guided, installed)
                self.tick(5)
                self.join_worker()
                self.lan.request.assert_called_once()
                self.assertFalse(self.http.mock_calls)
                # Device analysis is too weak to correct an index result.
                self.assertEqual(self.align.local_fit.call_count, int(not installed))

    def test_cancelled_server_read_is_no_server_failure(self):
        self.fail_server("cancelled", cloud_fallback=True)
        self.tick()
        self.tick()
        self.assertFalse(self.http.mock_calls)
        self.align.local_fit.assert_not_called()
        self.assertNotIn("failure server", " ".join(self.logs))

    def test_cloud_429_and_low_budget_continue_on_the_device(self):
        self.cloud()
        self.http.post.return_value = Mock(
            status_code=429, headers={"Retry-After": "300"}
        )
        self.tick()
        self.tick()
        self.align.budget = self.align.SyncBudget(self.service.temp)
        self.seek(700)
        self.tick()
        self.tick(120)
        # The viewer has read about the limit, so no hold follows.
        self.assertEqual(self.plays(), [0, 1])
        self.http.post.assert_called_once()
        self.http.get.assert_not_called()
        self.assertEqual(self.align.local_fit.call_count, self.reader.call_count)
        self.assertEqual(self.views(), [("reason_cloud_limit", "failure_keeps_trying")])
        # Regular samples leave the last ten jobs to starts and seeks.
        self.k.clock += 300
        self.k.position += 300
        self.align.budget.jobs = [self.k.clock] * 20
        self.tick()
        self.http.post.assert_called_once()
        self.setUpForSelection()
        self.tick()
        self.assertEqual(self.http.post.call_count, 2)
        self.assertEqual(self.plays(), [0, 1] * 2)

    def test_confirmed_cloud_cut_keeps_first_match_and_refines(self):
        self.cloud()
        self.http.get.return_value.json = lambda: {
            "status": "done",
            "result": result(3200 if self.reader.call_args.args[1] >= 100 else 0),
        }
        session = self.tick()
        for pos in range(15, 706, 5):
            self.k.position = pos
            self.tick(5)
            if self.reader.call_count == 3:
                self.assertEqual(self.selected(), [2])
                self.assertEqual(session.points[252500], 3200)
                self.assertEqual(len(session.points), 3)
        starts = [call.args[1] for call in self.reader.call_args_list]
        self.assertEqual(starts[:2], [10, 220])
        self.assertGreater(starts[2], 220)
        self.assertTrue(110 <= starts[3] <= 130)
        self.assertEqual(len(set(starts)), len(starts))
        self.assertLess(abs(session.anchors[1][0] - 100000), 10000)
        self.assertEqual(len(self.align.budget.jobs), len(starts))

    def test_energy_confirmation_retains_both_offsets(self):
        self.lan.configured.return_value = False
        self.align.local_fit.side_effect = [0, 3200, 3100, 3200]
        session = self.tick()
        self.tick()
        self.tick(13)
        self.assertFalse(self.selected())
        self.tick(13)
        self.assertEqual(list(session.points.values()), [0, 3200, 3100])
        self.assertEqual(self.selected(), [2])
        self.tick(13)
        self.assertLess(self.reader.call_args.args[1], 165)

    def test_cloud_episode_cadence_with_refinements_and_confirmations(self):
        self.cloud()
        jobs = []

        def submit(rate, pcm, cut, active, reserve):
            if not active():
                raise self.align.CloudFailure("stopped")
            budget = self.align.budget
            now = budget.now()
            if not budget.claim(now, reserve, len(jobs)):
                raise self.align.CloudFailure("refused")
            budget.success(now, len(jobs))
            start = self.reader.call_args.args[1]
            jobs.append((now, reserve, start))
            return result(2800 if start < 620 else 1750)

        self.align.request = submit
        for episode in range(4):
            with self.subTest(episode=episode):
                self.align.budget = self.align.SyncBudget(self.service.temp)
                self.k.position = 10
                self.setUpForSelection()
                before = len(jobs)
                self.tick()
                for pos in range(15, 1700, 5):
                    self.k.position = pos
                    self.tick(5)
                samples = jobs[before:]
                self.assertGreater(len(samples), 3)
                self.assertEqual([entry[1] for entry in samples[:2]], [2, 2])
                self.assertEqual(len(samples), len({entry[2] for entry in samples}))
                self.assertEqual(self.k.speed, 1)
        self.assertIn(12, {entry[1] for entry in jobs})
        for end, _, _ in jobs:
            window = [reserve for t, reserve, _ in jobs if end - 3600 < t <= end]
            self.assertLessEqual(len(window), 28)
            self.assertLessEqual(sum(n >= 10 for n in window), 20)

    def test_manual_change_between_add_and_switch(self):
        for key, value in (
            ("sub", 0),
            ("delay", "0.500 s"),
            ("enabled", False),
            ("audio", 0),
        ):
            with self.subTest(key=key):
                self.setUpForSelection()
                self.k.after_add = lambda k=key, v=value: setattr(self.k, k, v)
                self.tick()
                self.assertFalse(self.selected())
                self.assertEqual(getattr(self.k, key), value)

    def test_change_during_verification(self):
        self.tick()
        self.k.after_select = lambda: setattr(self.k, "sub", 0)
        s = self.tick()
        self.assertTrue(s.disabled)
        self.assertEqual(self.k.sub, 0)
        self.assertEqual(self.selected(), [2])
        self.assertEqual(s.anchors, [(0, 0)])

    def test_stale_seek_after_auto_selection_restores_previous(self):
        self.tick()

        def change():
            self.k.sub = 2
            self.seek(750)

        self.k.after_add = change
        s = self.tick()
        self.assertEqual(self.selected(), [1])
        self.assertEqual(s.anchors, [(0, 0)])
        self.assertFalse(s.points)
        self.assertEqual(self.k.sub, 1)

    def test_failed_parser_restores_and_does_not_verify(self):
        self.tick()

        def missing():
            self.k.after_select = None
            self.k.settle(-1)

        self.k.after_select = missing
        s = self.tick()
        self.assertEqual(self.selected(), [2, 1])
        self.feedback.show.assert_not_called()
        self.assertEqual(self.k.sub, 1)
        self.assertEqual(s.anchors, [(0, 0)])

    def test_switch_stops_or_waits_at_each_step(self):
        for step in ("add", "select", "retry"):
            for reason in self.REASONS:
                with self.subTest(step=step, reason=reason):
                    k = self.k
                    k.playing, k.speed, k.position = True, 1, 10
                    k.url = "https://example.invalid/synthetic.mkv"
                    self.lan.request.return_value = result(1200)
                    self.setUpForSelection()
                    k.events.clear()
                    self.logs.clear()
                    stops = []

                    def now(reason=reason, stops=stops):
                        self.k.after_add = self.k.after_select = None
                        stops.append(self.interrupt(reason))

                    if step == "add":
                        k.after_add = now
                    elif step == "select":
                        k.after_select = now
                    else:
                        k.after_select = lambda: self.k.settle(-1)
                    self.tick()
                    if step == "retry":
                        self.assertEqual(self.selected(), [2, 1])
                        self.assertIn("OS-AUTO: switch failed not opened", self.logs)
                        k.sub = 1
                        now()
                    # Later samples would hide what the retry does.
                    self.lan.request.return_value = None
                    self.assertEqual(len(stops), 1)
                    before = self.actions()
                    if reason == "pause":
                        self.tick(60)
                        k.speed = 1
                    selected, enabled = k.sub, k.enabled
                    for _ in range(12):
                        self.tick()
                    session = self.playback.session
                    if stops[0]:
                        self.assertEqual(self.actions(), before)
                        self.assertEqual((k.sub, k.enabled), (selected, enabled))
                        if session:
                            self.assertEqual(session.disabled, "viewer-choice")
                    elif reason == "audio":
                        self.assertEqual((k.sub, session.track), (1, (1, 1)))
                        self.assertEqual(session.anchors, [(0, 0)])
                    else:
                        self.assertEqual(session.anchors, [(0, 1200)])
                        self.assertEqual(session.track[0], k.sub)

    def test_refused_switch_is_tried_again(self):
        refused = []

        def once(raw):
            if "AddSubtitle" in raw and not refused:
                refused.append(raw)
                return "{}"
            return self.k.rpc(raw)

        self.service.xbmc.executeJSONRPC = once
        self.tick()
        session = self.tick()
        self.assertEqual(session.anchors, [(0, 0)])
        self.assertIn("OS-AUTO: switch failed refused", self.logs)
        self.tick(5)
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertEqual(list(session.points.values()), [1200])
        self.assertEqual(self.reader.call_count, 1)
        self.assertNotIn("failure", " ".join(self.logs))

    def test_index_switch_that_fails_for_good_keeps_analysis_private(self):
        k = self.k
        k.props["magic_subsync.audio_only"] = ""
        self.opt_in.return_value = True
        rpc = k.rpc
        self.service.xbmc.executeJSONRPC = lambda raw: (
            "{}" if "AddSubtitle" in raw else rpc(raw)
        )
        for paired in (False, True):
            with self.subTest(paired=paired):
                self.lan.configured.return_value = paired
                self.lan.request.return_value = None
                self.reader.reset_mock()
                self.align.local_fit.reset_mock()
                self.logs.clear()
                k.subs, k.sub = k.subs[:2], 1
                self.service.player.onPlayBackStarted()
                session = self.tick()
                self.index_times.return_value = [[a + 950 for a, _ in session.cues]]
                for _ in range(40):
                    self.tick()
                self.assertEqual(sum("switch attempt" in line for line in self.logs), 3)
                self.assertEqual(
                    self.logs.count("OS-AUTO: failure not-switched file"), 1
                )
                self.assertFalse(session.disabled)
                self.assertGreater(self.reader.call_count, 1)
                self.assertEqual(self.lan.request.called, paired)
                self.assertEqual(self.align.local_fit.called, not paired)
                self.align.request.assert_not_called()
        # A second correction that Kodi does not take ends the session.
        self.lan.request.return_value = result(1200)
        self.seek(700)
        for _ in range(40):
            self.tick()
        self.assertEqual(session.disabled, "not-loaded")
        self.assertEqual(k.sub, 1)

    def test_late_track_is_adopted_or_left(self):
        k = self.k
        for reason, deleted in (
            ("adopt", False),
            ("track", False),
            ("off", False),
            ("audio", False),
            ("not selected", False),
            ("track", True),
            ("off", True),
        ):
            with self.subTest(reason=reason, deleted=deleted):
                k.path.write_bytes(self.raw)
                self.setUpForSelection()
                k.events.clear()
                self.lan.request.return_value = result(1200)
                held = []

                def hold(held=held):
                    held.append(k.subs.pop())

                k.after_add = hold
                before = k.clock
                session = self.tick()
                k.after_add = None
                self.lan.request.return_value = None
                self.assertLess(k.clock - before, self.service.SWITCH_TIME + 2)
                self.assertIn("OS-AUTO: switch failed timeout", self.logs)
                self.assertFalse(self.selected())
                if deleted:
                    k.path.unlink()
                if reason == "track":
                    k.sub = 0
                elif reason == "off":
                    k.enabled = False
                elif reason == "audio":
                    k.audio = 0
                self.tick()
                # Kodi lists the copy now, selects it and shows subtitles.
                k.subs.extend(held)
                if reason != "not selected":
                    k.settle(2)
                    k.enabled = True
                for _ in range(3):
                    self.tick(0.5)
                k.clock += 1
                if reason == "adopt":
                    self.assertEqual(session.track, (2, 2))
                    self.assertEqual(session.anchors, [(0, 1200)])
                    self.assertFalse(self.selected())
                elif reason == "track":
                    self.assertEqual((k.sub, session.disabled), (0, "viewer-choice"))
                elif reason == "off":
                    self.assertEqual((k.sub, k.enabled), (1, False))
                    self.assertEqual(session.disabled, "viewer-choice")
                elif reason == "audio":
                    self.assertEqual((k.sub, session.track), (1, (1, 0)))
                    self.assertFalse(session.disabled)
                else:
                    self.assertEqual((k.sub, session.track[0]), (1, 1))
                    self.assertFalse(session.disabled)
                self.assertFalse(self.messages())

    def test_two_late_copies_are_no_choice(self):
        k = self.k
        self.tick()
        held = []
        k.after_add = lambda: held.append(k.subs.pop())
        session = self.tick()
        self.tick(5)
        self.assertEqual(len(held), 2)
        for index, sub in enumerate(held, 2):
            # The second arrives while the first is still being checked.
            k.subs.append({**sub, "index": index})
            k.settle(index)
            k.clock += 1
            self.current()
            self.playback.tick()
        self.tick()
        self.assertFalse(session.disabled)
        self.assertEqual((k.sub, session.track), (3, (3, 2)))
        self.assertEqual(session.anchors, [(0, 1200)])

    def test_copy_that_loads_after_the_recovery_ended(self):
        for chosen, deleted in itertools.product((False, True), repeat=2):
            with self.subTest(chosen=chosen, deleted=deleted):
                k = self.autoload(relist=False)
                held = []

                def hold(held=held):
                    held.append(self.k.subs.pop())

                k.after_add = hold
                for _ in range(9):
                    session = self.tick()
                self.assertEqual(session.disabled, "not-loaded")
                if deleted:
                    k.path.unlink()
                if chosen:
                    k.sub = 0
                    self.tick()
                k.subs.append(held[0])
                k.settle(3)
                for _ in range(3):
                    self.tick()
                if chosen:
                    self.assertEqual(k.sub, 0)
                    self.assertTrue(session.disabled)
                elif deleted:
                    # The session stays ended, and the only track that opened stays.
                    self.assertEqual((k.sub, session.disabled), (3, "not-loaded"))
                else:
                    self.assertEqual((k.sub, session.track), (3, (3, 0)))
                    self.assertFalse(session.disabled)

    def test_switch_in_a_hold_is_verified_after_the_cache(self):
        session = self.tick()
        with session.hold() as ready:
            self.assertTrue(ready)
            before = self.k.clock
            self.assertTrue(
                session.install(self.service.Times(1.0, [(0, 700)], {}, False))
            )
            self.assertGreaterEqual(self.k.clock - before, 1)
            self.assertLess(self.k.clock - before, self.service.SWITCH_TIME)
            self.assertEqual(self.k.speed, 0)
        self.assertEqual(session.track, (2, 2))

    def test_repair_after_a_failed_switch_keeps_the_correction_planned(self):
        k = self.k
        for source, late in itertools.product(
            ("index", "ratio", "audio"), (False, True)
        ):
            with self.subTest(source=source, late=late):
                ratio = 25 / 24 if source == "ratio" else 1
                k.props["magic_subsync.audio_only"] = "1" if source == "audio" else ""
                self.lan.configured.return_value = source == "audio"
                k.files.clear()
                k.after_add = k.after_select = None
                self.setUpForSelection()
                session = self.playback.session
                self.index_times.return_value = [
                    [round(a * ratio) + 950 for a, _ in session.cues]
                ]
                k.events.clear()
                self.logs.clear()
                # Neither the copy nor the original opens, also after a new listing.
                k.after_select = lambda: self.k.settle(-1)
                self.tick()
                self.assertEqual(self.selected(), [2, 1])
                held = []
                if late:
                    k.after_add = lambda held=held: held.append(self.k.subs.pop())
                while sum(m == "add" for m, _ in k.events) < 2:
                    if self.selected() == [2, 1, 1]:
                        k.after_select = None
                    self.tick(0.5)
                if late:
                    k.after_add = None
                    self.assertTrue(session.late)
                    k.subs.append(held[0])
                    k.settle(3)
                    for _ in range(3):
                        self.tick(0.5)
                self.assertEqual(session.track[0], 3)
                self.assertEqual(session.anchors, [(0, 0)])
                self.assertFalse(session.guided or session.points)
                self.assert_times(session)
                for _ in range(8):
                    self.tick()
                delta = 1200 if source == "audio" else 950
                self.assertEqual(session.anchors, [(0, delta)])
                self.assertEqual(session.ratio, ratio)
                self.assertEqual(session.guided, source != "audio")
                self.assertEqual(self.reader.called, source == "audio")
                self.assertIsNone(session.wanted)
                self.assert_times(session)
                self.reader.reset_mock()

    def test_selection_that_kodi_carries_out_late(self):
        k = self.k
        for request, lag in itertools.product(
            ("soundtrack", "copy", "previous", "late copy", "relist"), (1.1, 3, 6, 12)
        ):
            with self.subTest(request=request, lag=lag):
                k.lag = 0
                k.queue.clear()
                k.after_add = k.after_select = None
                k.files.clear()
                self.lan.request.return_value = result(1200)
                self.logs.clear()
                if request == "relist":
                    k = self.autoload()
                    k.lag = lag
                    self.playback.tick()
                else:
                    k.path = Path(self.service.temp) / "download.pl.srt"
                    k.props["os_com:last_loaded_subtitle"] = str(k.path)
                    self.setUpForSelection()
                if request == "copy":
                    k.lag = lag
                elif request == "previous":
                    # A jump interrupts the switch after the copy was selected.
                    def jump(lag=lag):
                        self.k.after_add = None
                        self.k.sub = 2
                        self.k.lag = lag
                        self.seek(self.k.position + 400)

                    k.after_add = jump
                elif request == "late copy":
                    held = []
                    k.after_add = lambda held=held: held.append(self.k.subs.pop())
                    self.tick()
                    k.after_add = None
                    k.audio = 0
                    self.tick()
                    k.subs.extend(held)
                    k.settle(2)
                    k.lag = lag
                elif request == "soundtrack":
                    self.tick()
                    k.audio = 0
                    k.lag = lag
                for _ in range(120):
                    self.tick(0.5)
                session = self.playback.session
                self.assertFalse(session.disabled)
                self.assertNotIn("viewer-choice", " ".join(self.logs))
                self.assertEqual(session.anchors, [(0, 1200)])
                self.assertIsNone(session.request)
                self.assert_times(session)

    def test_viewer_during_a_late_selection(self):
        k = self.k
        for request, choice in itertools.product(
            ("soundtrack", "copy"), ("before", "third", "off", "delay")
        ):
            with self.subTest(request=request, choice=choice):
                k.lag = 0
                self.setUpForSelection()
                k.events.clear()
                self.logs.clear()
                before = 1
                if request == "soundtrack":
                    self.tick()
                    before = 2
                    k.audio = 0
                target = 1 if request == "soundtrack" else 2
                k.events.clear()

                def choose(choice=choice, before=before):
                    if choice == "before":
                        self.k.sub = before
                    elif choice == "third":
                        self.k.sub = 0
                    elif choice == "off":
                        self.k.enabled = False
                    else:
                        self.k.delay = "0.2 s"

                k.after_select = choose
                self.tick()
                for _ in range(80):
                    self.tick(0.5)
                k.after_select = None
                asked = self.selected()
                session = self.playback.session
                if choice == "before":
                    # It looks like a request that Kodi ignored.
                    self.assertEqual(asked, [target] * 2)
                    self.assertEqual(session.disabled, "not-loaded")
                    self.assertEqual(k.sub, before)
                    self.assertIn("OS-AUTO: failure not-loaded file", self.logs)
                else:
                    self.assertEqual(asked, [target])
                    self.assertEqual(session.disabled, "viewer-choice")
                    self.assertEqual(k.enabled, choice != "off")
                    if choice == "third":
                        self.assertEqual(k.sub, 0)

    def test_own_copy_chosen_by_hand_after_the_end_stays(self):
        k = self.k
        self.setUpForSelection()
        k.after_select = lambda: setattr(self.k, "sub", 0)
        session = self.tick()
        k.after_select = None
        self.assertEqual(session.disabled, "viewer-choice")
        for index in (0, 1, 2):
            k.sub = index
            for _ in range(4):
                self.tick(0.5)
            self.assertEqual((k.sub, self.selected()), (index, [2]))

    def test_subtitles_switched_on_again_stay_on(self):
        k = self.k
        for selected in (False, True):
            with self.subTest(selected=selected):
                self.setUpForSelection()
                k.events.clear()
                self.logs.clear()

                def off(selected=selected):
                    if selected:
                        self.k.settle(2)
                    self.k.enabled = False

                k.after_add = off
                session = self.tick()
                k.after_add = None
                self.assertEqual(session.disabled, "viewer-choice")
                k.enabled = True
                for _ in range(24):
                    self.tick(0.5)
                self.assertTrue(k.enabled)
                self.assertFalse(self.selected())
                self.assertNotIn("OS-AUTO: late copy hidden", self.logs)

    def test_simultaneous_addition_is_ambiguous(self):
        self.tick()
        self.k.after_add = lambda: self.k.subs.append({"index": 3, "name": "Other"})
        self.tick()
        self.assertFalse(self.selected())

    def test_kodi_auto_selects(self):
        self.tick()
        self.k.after_add = lambda: setattr(self.k, "sub", 2)
        s = self.tick()
        self.assertFalse(self.selected())
        self.assertEqual(s.track, (2, 2))
        self.assertEqual(s.anchors, [(0, 1200)])


class Turn:
    """A worker thread of the addon that runs on the fake clock, in turn with Kodi.

    sleep() in the worker ends its turn until the clock gets there.
    """

    def __init__(self, kodi, target):
        self.kodi, self.target = kodi, target
        # Two plain locks, each held until the other side releases it. The suite changes
        # threads millions of times, and a semaphore costs several changes each time.
        self.mine, self.done = threading.Lock(), threading.Lock()
        self.mine.acquire()
        self.done.acquire()
        self.wake = 0
        self.alive = False

    def start(self):
        self.alive, self.wake = True, self.kodi.clock
        self.kodi.turns.append(self)
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        self.mine.acquire()
        try:
            self.target()
        finally:
            self.alive = False
            self.done.release()

    def is_alive(self):
        return self.alive

    def sleep(self, seconds):
        self.wake = self.kodi.clock + seconds
        if self.kodi.next_turn() is self:  # so no other thread has to run before it
            self.kodi.move_to(self)
            return
        self.done.release()
        self.mine.acquire()


class MovingKodi(FakeKodi):
    """Playback, the cache and workers all move with the clock."""

    def __init__(self, path):
        super().__init__(path)
        self.turns = []
        self.running = None
        self.end = 0  # clock at the end of the present advance()
        self.watch = None  # called after each step, for events of the test
        self.paused = []  # [begin, end] of each pause that the addon asked for
        self.fill = 4  # cache percent per second
        self.drain = None  # the same while a worker reads, None: no difference
        self.caching = False
        self.stalls = []  # times at which the cache was empty, so the film stood still

    def next_turn(self):
        """The worker that goes on first in the present advance(), or None."""
        due = [t for t in self.turns if t.alive and t.wake <= self.end]
        return min(due, key=lambda t: t.wake) if due else None

    def move_to(self, turn):
        self.move(max(0, turn.wake - self.clock))

    def advance(self, seconds):
        self.end = end = self.clock + seconds
        while True:
            turn = self.next_turn()
            if not turn:
                break
            self.move_to(turn)
            self.running = turn
            turn.mine.release()
            turn.done.acquire()
            self.running = None
        self.move(end - self.clock)
        if self.watch:
            self.watch()

    def move(self, seconds):
        self.clock += seconds
        reading = self.speed and self.turns and self.turns[-1].alive
        rate = self.drain if reading and self.drain is not None else self.fill
        self.cache = max(0, min(95, self.cache + rate * seconds))
        if self.cache == 0 and not self.caching:
            self.stalls.append(self.clock)
        self.caching = self.cache < (4 if self.caching else 0.01)
        if self.playing and not self.caching:
            self.position += seconds * self.speed

    def sleep(self, seconds):
        if self.running:
            self.running.sleep(seconds)
        else:
            self.advance(seconds)

    def wait(self, seconds):
        self.advance(seconds)
        return self.abort

    def label(self, key):
        return (
            str(int(self.cache)) if key == "Player.CacheLevel" else super().label(key)
        )

    def rpc(self, raw):
        speed = self.speed
        reply = super().rpc(raw)
        if '"Player.PlayPause"' in raw and speed != self.speed:
            if self.speed == 0:
                self.paused.append([self.clock, None])
            else:
                self.paused[-1][1] = self.clock
        return reply

    def worker(self, target, daemon):
        return Turn(self, target)

    def event(self):
        kodi = self

        class Event:
            value = False

            def set(self):
                self.value = True

            def clear(self):
                self.value = False

            def is_set(self):
                return self.value

            def wait(self, timeout):
                end = kodi.clock + timeout
                while not self.value and kodi.clock < end:
                    kodi.sleep(0.05)
                return self.value

        return Event()


class Film:
    """A film on a connection of a chosen speed. Reading takes the time that it needs."""

    def __init__(self, kodi, reader, mbit, duration, speed):
        self.kodi, self.reader = kodi, reader
        self.bitrate = mbit * 1e6 / 8
        self.duration = duration
        self.speed = speed  # MiB/s without the relay
        self.header = 1  # MiB
        # Results of the next speed tests: a Failure, MiB/s, or None for a normal one.
        self.tests = []
        self.drops = 0  # connections that are lost after 3 s
        self.stuck = False
        self.decoding = {}  # by soundtrack: seconds of sound that the device gets per second
        self.refuses = False  # FFmpeg sees a reason against the other soundtrack
        self.read = []  # soundtrack of each sample
        self.programs = []  # path from the settings for each sample
        self.gap = None  # (begin, end) in film seconds without sound in the file
        self.starts = []
        self.tested = []
        self.levels = []  # cache at the start of each speed test

    def probe_speed(self, url, fraction, active, size=None, progress=None):
        self.tested.append(self.kodi.clock)
        self.levels.append(self.kodi.cache)
        found = self.tests.pop(0) if self.tests else None
        failure = found if isinstance(found, Exception) else None
        speed = found if found and not failure else self.speed
        for step in range(4 if failure else 13):
            self.kodi.sleep(0.1)
            if not active():
                raise self.reader.Failure("cancelled", "probe cancelled")
            if progress and step == 2:
                progress.connected = 0.3
        if failure:
            raise failure
        size = int(self.bitrate * self.duration)
        return self.reader.SourceSpeed(speed * self.reader.MIB, size)

    def sample(
        self,
        url,
        start,
        seconds,
        active,
        limit,
        audio,
        *,
        instead,
        pace,
        deadline,
        progress,
        program,
    ):
        self.programs.append(program)
        fail = self.reader.Failure
        k = self.kodi
        progress.began = k.clock
        progress.track = audio if instead is None or self.refuses else instead
        self.read.append(progress.track)
        decoding = self.decoding.get(progress.track, 1000)
        progress.wanted = seconds
        self.starts.append(start)
        while self.stuck:
            k.sleep(1)
        began = k.clock
        while progress.audio < seconds:
            k.sleep(0.1)
            if not active():
                raise fail("cancelled", "read cancelled", mib=1)
            if k.clock >= deadline:
                late = progress.device_too_slow(k.clock)
                raise fail(
                    "device-slow" if late else "too-heavy", "read deadline", mib=1
                )
            if progress.data > limit:
                raise fail("too-heavy", "read data limit", mib=1)
            if self.drops and k.clock > began + 3:
                self.drops -= 1
                raise fail("connection-lost", "read connection lost", mib=1)
            if k.clock < began + 2:  # opening
                continue
            speed = self.speed * self.reader.MIB * self.reader.RELAY_SPEED
            if pace:
                speed = min(speed, pace * self.reader.PACED_SPEED)
            step = min(speed, decoding * self.bitrate) * 0.1
            progress.data += int(step)
            progress.source.ended += step / speed
            progress.decoder.ended += max(0, 0.1 - step / speed)
            sound = (progress.data - self.header * self.reader.MIB) / self.bitrate
            if sound > progress.audio:
                progress.add_audio(min(seconds, sound))
        if self.gap and start < self.gap[1] and self.gap[0] < start + seconds:
            raise fail("no-match", "short audio", mib=1)
        return 16000, bytes(320)


class SimulatedCase(PlayerCase):
    """The addon against a simulated connection and an analysis that knows the truth."""

    RESULTS = ("sample failed", "matched ms", "no reliable match")

    def setUp(self):
        super().setUp()
        self.play()

    def play(self, mbit=5, duration=1700, speed=9.5, cues=650, starts=None):
        """Start a film from the beginning, on a fresh Kodi. starts: of the subtitles."""
        s, reader = self.service, self.audio_reader
        rng = random.Random(75)
        starts = starts or [i * 2700 + rng.randrange(1000) for i in range(cues)]
        self.raw = b"".join(
            b"%d\n%s --> %s\nLine\n\n"
            % (i, self.align.stamp(t), self.align.stamp(t + 1200))
            for i, t in enumerate(starts, 1)
        )
        path = self.k.path
        path.write_bytes(self.raw)
        generation = s.player.generation
        self.k = k = MovingKodi(path)
        self.film = film = Film(k, reader, mbit, duration, speed)
        reader.sample, reader.probe_speed = film.sample, film.probe_speed
        reader.time = SimpleNamespace(monotonic=lambda: k.clock)
        clock = {"monotonic": lambda: k.clock, "time": lambda: k.clock}
        clock["thread_time"] = lambda: k.clock * 0.25
        s.time = SimpleNamespace(**clock, sleep=lambda seconds: k.sleep(seconds))
        s.threading = SimpleNamespace(Thread=k.worker, Event=k.event)
        s.worker = None
        s.monitor.waitForAbort = k.wait
        s.monitor.abortRequested = lambda: k.abort
        s.xbmc.executeJSONRPC = lambda raw: k.rpc(raw)
        s.xbmc.getInfoLabel = lambda key: k.label(key)
        s.xbmc.getCondVisibility = lambda key: key == "Player.Caching" and k.caching
        s.win.getProperty = lambda key: k.props.get(key, "")
        s.win.setProperty = k.props.__setitem__
        with contextlib.suppress(FileNotFoundError):
            Path(s.temp, "notices.json").unlink()
        s.player.getPlayingFile = lambda: k.url
        s.player.isPlayingVideo = lambda: k.playing
        s.player.getTime = lambda: k.position
        s.player.getTotalTime = lambda: film.duration
        s.player.generation = generation + 1
        self.truth = lambda start: 1200  # what remains under the ratio of the subtitles
        self.ratio = 1.0
        self.accidents = {}  # (number of the sample, ratio): a match that is no proof
        self.answer = 2.9  # seconds of the home server
        self.lan.configured.return_value = True
        self.lan.request.side_effect = self.server
        self.align.local_fit.side_effect = lambda rate, pcm, cut: self.fit(cut)
        self.fits = []  # (number of the sample, ratio) of each analysis
        self.logs.clear()
        self.panel.reset_mock()
        self.feedback.reset_mock()
        self.playback = s.Playback()
        return k

    def server(self, temp, rate, pcm, cut, active, override):
        for _ in range(int(self.answer * 10)):
            self.k.sleep(0.1)
            if not active():
                raise self.service.status.Failure("cancelled", "reply")
        if isinstance(self.truth, Exception):
            raise self.truth
        delta = self.fit(cut)
        return None if delta is None else result(delta)

    def fit(self, cut):
        """The offset that a perfect analysis finds for these cues, or None."""
        start = self.film.starts[-1]
        cues, ratios = self.align.timings(self.raw), self.align.ratio_candidates()
        cuts = self.sampling.ratio_cuts(cues, start, ratios)
        tested = next(ratio for ratio in ratios if cuts.get(ratio) == cut)
        self.fits.append((len(self.film.starts), tested))
        if self.fits[-1] in self.accidents:
            return self.accidents[self.fits[-1]]
        delta = self.truth(start)
        if delta is None or abs(tested - self.ratio) > 0.002:
            return None
        sample = self.align.RatioSample(
            start * 1000, (start + 65) * 1000, self.ratio, delta
        )
        return sample.offset_at(tested)

    def run_for(self, seconds):
        """Run the monitor loop as run() does."""
        end = self.k.clock + seconds
        while self.k.clock < end:
            self.k.wait(0.5)
            self.playback.tick()
        return self.playback.session

    def run_until(self, done):
        for _ in range(1000):
            session = self.run_for(0.5)
            if done():
                return session
        self.fail("it never happened")

    def cloud_only(self, status=200, headers=None):
        """No home server. The service finds nothing, or answers with an error."""
        k, align = self.k, self.align
        self.lan.configured.return_value = False
        self.opt_in.return_value = True
        align.time = SimpleNamespace(
            time=lambda: k.clock, monotonic=lambda: k.clock, sleep=k.sleep
        )
        align.budget = align.SyncBudget()
        align.request = self.request
        http = Mock()
        http.post.return_value = SimpleNamespace(
            status_code=status, headers=headers or {}, json=lambda: {"job_id": "id"}
        )
        http.get.return_value = SimpleNamespace(
            status_code=200, headers={}, json=lambda: {"status": "done"}
        )
        offline = patch.dict(sys.modules, requests=http)
        offline.start()
        self.addCleanup(offline.stop)
        return http.post

    def lines(self, start):
        found = [line[9:] for line in self.logs]
        return [line for line in found if line.startswith(start)]

    def index(self, start):
        return next(
            i for i, x in enumerate(self.logs) if x.startswith("OS-AUTO: " + start)
        )

    def lose_index(self, times):
        """The first readings of the index fail."""
        fail, read = self.service.status.Failure, self.read_index.side_effect
        left = [fail("cancelled", "timed out", rate=25.0)] * times

        def lost(url, active, seconds):
            if left:
                raise left.pop()
            return read(url, active, seconds)

        patcher = patch.object(self.service.guide, "read_index", Mock(side_effect=lost))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def check(self):
        """What holds for every film: short pauses, given back, one result per sample."""
        for begin, end in self.k.paused:
            self.assertLessEqual((end or self.k.clock) - begin, 60)
        self.assertEqual(len(self.lines("hold start")), len(self.lines("hold ended")))
        results = [x for x in self.logs if x[9:].startswith(self.RESULTS)]
        self.assertEqual(len(self.lines("sample at")), len(results), self.logs)
        self.assertFalse(self.lines("error"))
        self.assertNotIn(self.k.url, " ".join(self.logs))

    def during_second_sample(self, action):
        """Act 5 s after the second sample started. Return a list that is filled then."""
        k, begun, acted = self.k, [], []

        def act():
            if len(self.film.starts) < 2 or acted:
                return
            begun.append(k.clock)
            if k.clock < begun[0] + 5:
                return
            acted.append(k.clock)
            if action == "cache":
                k.cache = 5
            elif action == "near seek":
                self.seek(k.position - 10)
            else:
                self.interrupt(action)

        k.watch = act
        return acted

    def tearDown(self):
        self.check()


def sampling_window(case):
    """The latest start of a hold on the clock of play(), which begins at 10 s."""
    return case.sampling.HOLD_WINDOW + 1


class TestHolds(SimulatedCase):
    """Holds, background samples and confirmations."""

    def test_hold_or_background_for_each_bitrate_and_speed(self):
        for mbit, speed, skipped in (
            (2, 9.5, None),
            (5, 9.5, None),
            (19, 9.5, None),
            (45, 9.5, "too slow"),
            (19, 2.5, "too slow"),
            (5, 1, "too slow"),
        ):
            with self.subTest(mbit=mbit, speed=speed):
                k = self.play(mbit, 6171, speed)
                k.cache = 17
                session = self.run_for(300)
                if skipped:
                    self.assertEqual(self.lines("hold"), ["hold skipped " + skipped])
                    self.assertFalse(k.paused)
                    self.assertFalse(self.lines("failure"))
                else:
                    self.assertEqual(len(k.paused), 1)
                    self.assertLess(k.paused[0][0], 10)
                    # The film goes on with the corrected subtitles.
                    self.assertLess(self.index("verified"), self.index("hold ended"))
                    self.assertRegex(self.lines("hold ended")[0], "^hold ended matched")
                self.assertEqual(session.anchors, [(0, 1200)])
                self.assertEqual(k.sub, session.track[0])
                self.check()

    def test_a_film_that_cannot_be_read_in_time_costs_little(self):
        k = self.play(19, 6171, 0.8)
        self.run_for(1200)
        self.assertFalse(k.paused)
        self.assertFalse(self.film.starts)
        self.assertEqual(self.lines("failure"), ["failure too-heavy film"])
        # Six before a hold is refused, then one before each further plan.
        self.assertLess(len(self.film.tested), 16)
        # The connection recovers.
        self.film.speed = 9.5
        self.assertEqual(self.run_for(400).anchors, [(0, 1200)])

    def test_connection_that_slows_down_ends_the_hold_early(self):
        k = self.play(19, 6171, 9.5)

        def slow():
            if k.paused and k.clock > k.paused[0][0] + 6:
                self.film.speed = 2

        k.watch = slow
        session = self.run_for(40)
        begin, end = k.paused[0]
        self.assertLess(end - begin, 20)
        self.assertRegex(self.lines("sample failed")[0], "read projection too-heavy")
        self.assertEqual(self.lines("failure"), ["failure too-heavy film"])
        # The film stays without holds, but the background goes on.
        self.seek(900)
        self.run_for(20)
        self.assertEqual(len(k.paused), 1)
        self.assertIn("hold skipped after a failure", self.lines("hold skipped"))
        self.assertTrue(self.run_for(400).points)
        self.assertFalse(session.disabled)

    def test_large_header_does_not_end_a_hold(self):
        # expected leaves the header out, and no sound arrives while it is read.
        k = self.play(1, 2700, 3)
        self.film.header = 38
        self.run_for(60)
        self.assertRegex(self.lines("hold ended")[0], "^hold ended matched")
        k.position = 10
        self.play(8, 2700, 9.5)
        self.film.header = 38
        self.run_for(1)
        self.playback.access.ban("film", "too-heavy")
        self.run_for(200)
        self.assertFalse(self.k.paused)
        self.assertFalse(self.lines("sample failed"))

    def test_unknown_size_or_length_never_pauses(self):
        for unknown in ("size", "length"):
            with self.subTest(unknown=unknown):
                k = self.play()
                lost = self.audio_reader.connection_lost()
                if unknown == "size":
                    self.film.tests = [lost] * 50
                else:
                    self.service.player.getTotalTime = lambda: 0
                session = self.run_for(200)
                self.assertFalse(k.paused)
                self.assertEqual(session.anchors, [(0, 1200)])
                self.assertEqual(len(self.lines("hold skipped")), 1)
                self.assertFalse(self.lines("failure"))
                self.check()

    def test_low_cache_after_start_and_seek_does_not_prevent_the_hold(self):
        k = self.play(19, 1700)
        for position in (10, 900):
            with self.subTest(position=position):
                k.cache, k.fill = 17, 1
                asked = k.clock
                if position > 10:
                    self.seek(position)
                self.run_for(60)
                self.assertLess(k.paused[-1][0] - asked, 8)
        self.assertEqual(len(k.paused), 2)

    def test_speed_test_without_a_result(self):
        lost = self.audio_reader.connection_lost()
        for failures, held in ((2, True), (50, False)):
            with self.subTest(failures=failures):
                k = self.play()
                self.film.tests = [lost] * failures
                self.run_for(130)
                self.assertEqual(len(k.paused), int(held))
                if held:
                    self.assertLess(k.paused[0][0], 28)
                    # A later test without a result uses the last speed.
                    self.film.tests = [lost] * 50
                    self.seek(900)
                    self.run_for(8)
                    self.assertEqual(len(k.paused), 2)
                    self.run_for(40)
                else:
                    # It has never been measured, so it is not called slow.
                    self.assertEqual(self.lines("hold"), ["hold skipped speed unknown"])
                self.check()
        # Kodi buffers: the test stops at once and is not repeated meanwhile.
        k = self.play()
        self.service.xbmc.getCondVisibility = lambda key: bool(self.film.tested)
        self.run_for(20)
        self.service.xbmc.getCondVisibility = lambda key: False
        self.assertEqual(len(self.film.tested), 1)
        self.assertFalse(k.paused)

    def test_a_low_speed_test_after_the_start_is_not_final(self):
        """The table of the first live checks: 1.4 to 9.7 MiB/s from one source."""
        status = self.service.status
        late = status.Failure("too-heavy", "reading deadline")
        lost = self.audio_reader.connection_lost()
        for tests in (
            [1.4],
            [2.1, 1.7],
            [1.7, 4.5, 6.5],
            [late],
            [late, 1.4],
            [1, lost],
        ):
            with self.subTest(tests=tests):
                k = self.play(19, 6171, cues=2280)
                self.film.tests = list(tests)
                session = self.run_until(lambda: self.lines("hold ended"))
                self.assertEqual(session.anchors, [(0, 1200)])
                self.assertLess(k.paused[0][0], sampling_window(self))
                self.assertFalse(self.lines("hold skipped"))
                self.assertEqual(len(self.film.tested), len(tests) + 1)
                # The value from the first seconds does not set the pace.
                self.run_until(lambda: len(self.film.starts) > 1)
                self.assertEqual(len(self.film.tested), len(tests) + 2)
                self.run_for(500)
                self.assertEqual(len(self.film.tested), len(tests) + 2)
                self.assertFalse(self.lines("failure"))
                self.check()
        # One low test and no other result is no proof.
        k = self.play(19, 6171, cues=2280)
        self.film.tests = [1.4, *[lost] * 20]
        self.run_for(40)
        self.assertEqual(self.lines("hold"), ["hold skipped speed unknown"])
        self.assertFalse(k.paused)

    def test_a_busy_device_gets_more_time_to_start_a_hold(self):
        """The live check: 0.5 to 5.3 MiB/s until 30 s after the start, then 9 to 11."""
        lost = self.audio_reader.connection_lost()
        for first, tests, held in (
            (10, [0.5, 2, 4.2, 5.3], True),
            (1, [0.5, 2, 4.2, 5.3, 5.3], True),
            (1, [lost] * 5, True),
            (1, [2, lost, 2, lost, 2], True),
            (1, [2] * 6, False),
            (1, [lost] * 6, False),
        ):
            for start in (0, 2000):
                with self.subTest(first=first, tests=tests, start=start):
                    k = self.play(19, 6171, cues=2280)
                    if start:
                        self.run_until(lambda: self.lines("hold ended"))
                        self.seek(start)
                    self.run_until(lambda: self.playback.session.urgent)
                    began = self.playback.access.since
                    self.playback.session.ready = began + first
                    count, self.film.tests = len(k.paused), list(tests)
                    self.film.tested.clear()
                    self.run_for(46)
                    self.assertEqual(len(k.paused) - count, int(held))
                    if not held:
                        self.assertIn("hold skipped", self.lines("hold")[-1])
                        limit = began + self.sampling.EARLY_TIME
                        early = [t for t in self.film.tested if t < limit]
                        self.assertEqual(len(early), 6)
                        self.check()
                        continue
                    waited = k.paused[-1][0] - began
                    self.assertTrue(25 < waited < 40, waited)
                    self.assertEqual(len(self.film.tested), len(tests) + 1)
                    # The value of a hold sets no pace, so the next sample gets a test.
                    count = len(self.film.starts)
                    self.run_until(lambda n=count: len(self.film.starts) > n)
                    self.assertEqual(len(self.film.tested), len(tests) + 2)
                    self.check()

    def test_other_reasons_keep_the_shorter_time_for_a_hold(self):
        # Neither shows a busy device.
        for case in ("late test", "good test without a hold"):
            with self.subTest(case=case):
                k = self.play(19, 6171, cues=2280)
                self.run_until(lambda: self.playback.session)
                session = self.playback.session
                if case == "late test":
                    session.ready = k.clock + 24.5
                else:
                    # The viewer pauses at the end of the second test.
                    self.film.tests = [1.4]
                    session.test_speed = self.pause_after(session.test_speed, 2)
                    self.run_until(lambda k=k: k.speed == 0)
                    session.origin -= 20  # as if it had played on
                    k.speed = 1
                self.run_for(30)
                self.assertEqual(self.lines("hold"), ["hold skipped too late"])
                self.assertFalse(k.paused)

    def pause_after(self, test_speed, number):
        """The viewer pauses right after this speed test."""

        def test(*args):
            speed = test_speed(*args)
            if len(self.film.tested) == number:
                self.k.speed = 0
            return speed

        return test

    def test_low_speed_before_a_background_sample_is_tested_again(self):
        """In the live check such a value made the first two samples last 128 and 188 s."""
        k = self.play(19, 6171, cues=2280)
        self.film.tests = [1.4] * 6
        session = self.run_until(lambda: self.playback.session.points)
        self.assertEqual(self.lines("hold"), ["hold skipped too slow"])
        self.assertLess(k.clock, 120)
        self.assertEqual(len(self.film.tested), 7)
        self.assertEqual(session.anchors, [(0, 1200)])
        # Also when some tests failed.
        self.play(19, 6171, cues=2280)
        lost = self.audio_reader.connection_lost()
        self.film.tests = [1.4, lost, 1.4, lost, 1.4, 1.4]
        self.run_until(lambda: self.lines("sample at"))
        self.assertEqual(self.lines("hold"), ["hold skipped too slow"])
        self.assertGreaterEqual(self.film.tested[-1], self.sampling.EARLY_TIME)
        # Low also in the background: the value expires.
        self.play(19, 6171, cues=2280)
        self.film.tests = [1.4] * 7
        self.run_for(1000)
        self.assertEqual(len(self.film.tested), 8)
        times = [float(line.split()[4]) for line in self.lines("sample read")]
        self.assertGreater(times[0], 120)
        self.assertLess(times[-1], 110)

    def test_a_failed_test_does_not_bring_back_an_old_low_speed(self):
        lost = self.audio_reader.connection_lost()
        for tests in ([1.4] * 6 + [lost], [1.1] * 6 + [lost] * 2):
            with self.subTest(tests=tests):
                k = self.play(19, 6171, cues=2280)
                self.film.tests = list(tests)
                session = self.run_until(lambda: self.playback.session.points)
                self.assertLess(k.clock, 140)
                self.assertEqual(session.anchors, [(0, 1200)])
                self.assertFalse(self.lines("sample skipped"))
                self.assertFalse(self.lines("failure"))
                self.assertTrue(self.playback.access.may_hold("another file"))
                self.check()
        # An early value does not start a hold after a seek without a new test.
        k = self.play(19, 6171, cues=2280)
        k.watch = lambda: k.paused and k.position < 900 and self.seek(900)
        self.run_until(lambda: k.position > 900)
        self.film.tests = [lost] * 3
        self.run_until(lambda: len(k.paused) > 1)
        self.assertEqual(self.film.tests, [])
        self.run_for(60)

    def test_an_early_low_speed_plans_no_background_sample(self):
        # The holds of the film have ended, so the first test is for the background.
        k = self.play(19, 6171, cues=2280)
        self.run_for(1)
        self.playback.access.ban("film", "too-heavy")
        self.film.tests = [1.1]
        self.run_until(lambda: self.film.starts)
        self.assertEqual(len(self.film.tested), 2)
        self.assertGreaterEqual(k.clock, self.sampling.EARLY_TIME)
        self.assertFalse(self.lines("sample skipped"))
        self.run_until(lambda: self.playback.session.points)
        self.assertLess(k.clock, 120)

    def test_a_test_that_gave_way_to_playback_keeps_the_slow_plan(self):
        k = self.play(19, 6171, cues=2280)
        session = self.run_until(lambda: self.lines("sample read"))
        self.run_for(20)
        session.slow = True  # as after a sample that ran out of time
        session.target = k.position
        session.ready = 0
        count = len(self.film.tested)
        k.watch = lambda: setattr(k, "cache", 30 if k.turns[-1].alive else 90)
        self.run_until(lambda: len(self.film.tested) > count)
        self.run_for(1)
        self.assertIn("speed test failed cache", self.lines("speed test")[-1])
        k.watch = None
        self.assertTrue(session.slow)

    def test_only_the_first_speed_test_may_run_on_a_low_cache(self):
        """However it ended, the next one leaves the cache to playback."""
        lost = self.audio_reader.connection_lost()
        low = self.service.REPEAT_CACHE

        def watch(ending):
            k, tested = self.k, self.film.tested
            if not tested:
                return
            if ending == "cancelled" and len(tested) == 1 and k.clock > tested[0] + 0.3:
                k.speed = int(k.clock > tested[0] + 3)
            if k.clock > tested[0] + 2:
                # Without its guard, a repeated test would empty the cache.
                k.drain = -20

        for ending, cache, tests in (
            ("low", 15, [1] * 9),
            ("failed", 15, [lost, *[1] * 9]),
            ("buffering", 2, []),
            ("cancelled", 15, []),
        ):
            for fill in (0.5, 2):
                with self.subTest(ending=ending, fill=fill):
                    k = self.play(19, 6171, 2.5, cues=2280)
                    k.cache, k.fill, k.drain = cache, fill, -6
                    self.film.tests = list(tests)
                    k.watch = lambda ending=ending: watch(ending)
                    self.run_for(24)
                    self.assertLess(self.film.levels[0], low)
                    for level in self.film.levels[1:]:
                        self.assertGreaterEqual(level, low)
                    if fill == 2:
                        self.assertGreater(len(self.film.levels), 1)
                    self.assertEqual(len(k.stalls), int(ending == "buffering"))
                    # A seek allows a new first one.
                    count = len(self.film.levels)
                    k.cache = 10
                    self.seek(900)
                    self.run_for(3)
                    self.assertEqual(len(self.film.levels), count + 1)
                    self.assertLess(self.film.levels[-1], low)

    def test_a_slow_source_costs_a_few_small_tests(self):
        k = self.play(19, 6171, 1.5, cues=2280)
        session = self.run_for(560)
        self.assertEqual(self.lines("hold"), ["hold skipped too slow"])
        self.assertLess(self.index("hold skipped"), self.index("sample at"))
        before = self.logs[: self.index("hold skipped")]
        self.assertEqual(sum("speed test" in line for line in before), 6)
        self.assertEqual(len(self.film.tested), 7)
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertFalse(k.paused)
        self.assertFalse(self.lines("failure"))

    def test_speed_tests_leave_the_cache_to_playback(self):
        # A source that is hardly faster than the film. A test takes from the cache.
        k = self.play(19, 6171, 2.5, cues=2280)
        k.cache, k.fill = 15, 0.2
        levels = []

        def drain():
            testing = k.turns and k.turns[-1].alive and not self.film.starts
            k.fill = -6 if testing else 0.2
            levels.append(k.cache)

        k.watch = drain
        self.run_for(60)
        self.assertEqual(len(self.film.tested), 1)
        self.assertGreater(min(levels), 5)
        self.assertEqual(self.lines("hold"), ["hold skipped too late"])
        # In the background a test ends when the cache falls, and no sample follows.
        k = self.play(45, 6171, cues=2280)
        k.watch = lambda: setattr(k, "cache", 90 if k.clock < 28 or not busy() else 30)

        def busy():
            return bool(k.turns) and k.turns[-1].alive

        self.run_for(40)
        self.assertIn("speed test failed cache", self.lines("speed test")[-1])
        self.assertFalse(self.film.starts)
        k.watch = None
        self.run_until(lambda: self.film.starts)

    def test_no_pause_is_longer_than_a_minute(self):
        status = self.service.status
        rpc = MovingKodi.rpc

        def refused(k):
            k.rpc = lambda raw: "{}" if "AddSubtitle" in raw else rpc(k, raw)

        def held(k):
            k.after_add = lambda: k.subs.pop()

        def silent(k):
            self.answer = 8
            self.truth = status.Failure("server-error", "reply")
            self.align.local_fit.side_effect = lambda *a: None

        def slow_device(k):
            silent(k)
            self.align.local_fit.side_effect = lambda *a: k.sleep(45) or 900

        def drops(k):
            self.film.drops = 9

        def stuck(k):
            self.film.stuck = True

        for name, change in {
            "normal": lambda k: None,
            "refused switch": refused,
            "late switch": held,
            "silent server": silent,
            "slow device": slow_device,
            "lost connections": drops,
            "stuck reader": stuck,
        }.items():
            for mbit in (5, 26):
                with self.subTest(name=name, mbit=mbit):
                    k = self.play(mbit, 6171)
                    self.truth = lambda start: 3200
                    change(k)
                    self.run_for(100)
                    self.assertEqual(k.speed, 1)
                    self.assertEqual(len(k.paused), 1)
                    self.assertIsNotNone(k.paused[0][1])
                    if name != "stuck reader":
                        self.check()
                    begin, end = k.paused[0]
                    self.assertLessEqual(end - begin, 60)
                    if name == "slow device":
                        # The analysis goes on, and its result still counts.
                        self.assertRegex(self.lines("hold ended")[0], "hold ended late")
                        self.assertTrue(self.lines("matched ms 900 in force 0 energy"))
                        self.assertFalse(
                            self.playback.access.may_hold(self.playback.file)
                        )

    def test_analysis_out_of_time_has_a_true_reason(self):
        self.lan.configured.return_value = False
        self.align.local_fit.side_effect = lambda *a: self.k.sleep(500)
        self.run_for(200)
        self.assertEqual(self.lines("failure"), ["failure analysis-slow file"])
        self.assertEqual(len(self.k.paused), 1)

    def test_one_lost_connection_is_no_failure(self):
        k = self.k
        self.film.drops = 1
        session = self.run_for(60)
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertEqual(len(k.paused), 1)
        self.assertFalse(self.lines("failure"))
        self.seek(900)
        self.film.drops = 9
        self.run_for(60)
        self.assertEqual(len(k.paused), 2)
        self.assertEqual(self.lines("failure"), ["failure connection-lost file"])
        # The film itself can still have holds, with other subtitles.
        self.assertFalse(self.playback.access.may_hold(self.playback.file))
        self.assertTrue(self.playback.access.may_hold("other"))
        self.film.drops = 0
        self.assertTrue(self.run_for(200).points)

    def fail_next_reading(self, trouble):
        """Let the next reading fail, then make the connection good again."""
        failed = len(self.lines("sample failed"))
        begun, speed = len(self.film.starts), self.film.speed

        def slow():
            # The line is fast again when the next speed test runs.
            begins = len(self.film.starts) == begun + 1
            over = len(self.lines("sample failed")) > failed
            self.film.speed = 0.3 if begins and not over else speed

        if trouble == "lost":
            self.film.drops = 1
        else:
            self.k.watch = slow
        self.run_until(lambda: len(self.lines("sample failed")) > failed)
        self.k.watch = None
        self.film.speed = speed
        reason = "connection-lost" if trouble == "lost" else "too-heavy"
        self.assertIn(reason, self.lines("sample failed")[-1])

    def test_failed_background_reading_after_a_match_keeps_the_holds(self):
        for troubles in (["late"], ["lost"], ["lost", "late", "lost"]):
            with self.subTest(troubles=troubles):
                k = self.play(19, 6171, cues=2280)
                session = self.run_until(lambda: self.lines("hold ended"))
                self.assertEqual(session.anchors, [(0, 1200)])
                for trouble in troubles:
                    self.fail_next_reading(trouble)
                points = len(session.points)
                self.run_until(lambda s=session, n=points: len(s.points) > n)
                self.seek(4000)
                self.run_for(60)
                self.assertEqual(len(k.paused), 2)
                self.assertRegex(self.lines("hold ended")[1], "^hold ended matched")
                self.assertFalse(self.lines("failure"))
                self.assertFalse(self.lines("hold skipped"))
                self.check()

    def test_background_readings_before_the_first_match(self):
        """One failed reading proves nothing. Two in a row are a failure."""
        for troubles, failures in (
            (["lost"], []),
            (["late"], []),
            (["lost", "lost"], ["failure connection-lost file"]),
            (["late", "late"], ["failure too-heavy film"]),
        ):
            with self.subTest(troubles=troubles):
                self.play(45, 6171, cues=2280)
                for trouble in troubles:
                    self.fail_next_reading(trouble)
                self.assertEqual(self.lines("failure"), failures)
                access = self.playback.access
                file = self.playback.file
                self.assertEqual(access.may_hold(file), not failures)
                self.assertEqual(access.may_hold("other"), "late" not in troubles[1:])
                self.assertEqual(self.run_for(400).anchors, [(0, 1200)])
                self.assertEqual(self.lines("failure"), failures)
                self.check()

    def test_gap_in_the_sound_is_a_sample_without_a_match(self):
        def places():
            return [line.split()[2] for line in self.lines("sample at")]

        # In the background after a match.
        self.film.gap = 100, 240
        session = self.run_until(lambda: self.lines("sample failed"))
        self.assertIn("short audio no-match", self.lines("sample failed")[0])
        self.run_until(lambda: len(session.points) > 1)
        self.assertEqual(len(places()), 3)
        self.assertGreater(int(places()[2]), int(places()[1]) + 65)
        self.assertFalse(self.lines("failure"))
        self.seek(1200)
        self.run_for(40)
        self.assertEqual(len(self.k.paused), 2)
        self.check()

        # In a hold it is a hold without a result, so it is the last one.
        k = self.play()
        self.film.gap = 0, 90
        session = self.run_for(200)
        self.assertRegex(self.lines("hold ended")[0], "^hold ended no-match")
        self.assertEqual(session.anchors, [(0, 1200)])
        self.assertEqual(len(set(places())), len(places()))
        self.seek(1200)
        self.run_for(40)
        self.assertEqual(len(k.paused), 1)
        self.check()

        # A measurement that waits gets one more place.
        for mbit, speed, second in ((5, 9.5, "hold"), (19, 7.5, "background")):
            with self.subTest(second=second):
                self.play(mbit, 6171, speed)
                self.truth = lambda start: 3200
                self.film.gap = 76, 78  # behind the first sample
                session = self.run_for(200)
                self.assertRegex(self.lines("sample at")[1], second)
                self.assertIn("short audio", self.lines("sample failed")[0])
                self.assertEqual(
                    self.lines("confirm"), ["confirm waiting", "confirm agreed"]
                )
                self.assertEqual(session.anchors, [(0, 3200)])
                self.assertTrue(self.playback.access.may_hold(session.file))
                self.assertFalse(self.lines("failure"))
                self.check()

    def test_lost_readings_while_a_measurement_waits_are_no_failure(self):
        for mbit, speed in ((5, 9.5), (19, 7.5)):
            with self.subTest(mbit=mbit):
                self.play(mbit, 6171, speed)
                self.truth = lambda start: 3200
                drops = [3 if mbit == 5 else 2]

                def drop(drops=drops):
                    if drops and "confirm waiting" in self.lines("confirm"):
                        self.film.drops = drops.pop()

                self.k.watch = drop
                session = self.run_for(300)
                self.assertGreater(len(self.lines("sample failed")), 1)
                self.assertFalse(self.lines("failure"))
                self.assertTrue(self.playback.access.may_hold(session.file))
                self.assertEqual(session.anchors, [(0, 3200)])
                self.check()

    def test_hold_without_a_match_is_the_last_one(self):
        self.truth = lambda start: None
        self.run_for(60)
        self.assertRegex(self.lines("hold ended")[0], "hold ended no-match")
        self.seek(900)
        self.truth = lambda start: 1500
        session = self.run_for(200)
        self.assertEqual(len(self.k.paused), 1)
        self.assertEqual(session.anchors, [(0, 1500)])

    def test_large_change_is_confirmed_in_the_same_hold_if_it_fits(self):
        stages = self.panel.return_value.update
        for mbit, second in ((5, "hold"), (19, "background")):
            with self.subTest(mbit=mbit):
                k = self.play(mbit, 6171, 9.5 if mbit == 5 else 7.5)
                self.truth = lambda start: 3200
                session = self.run_for(200)
                self.assertEqual(session.anchors, [(0, 3200)])
                self.assertEqual(len(k.paused), 1)
                self.assertEqual(
                    self.lines("confirm"), ["confirm waiting", "confirm agreed"]
                )
                places = [line.split()[5] for line in self.lines("sample at")][:2]
                self.assertEqual(places, ["hold", second])
                first, other = self.film.starts[:2]
                self.assertTrue(65 <= other - first <= 145)
                ended = "matched" if second == "hold" else "waiting"
                self.assertRegex(self.lines("hold ended")[0], "hold ended " + ended)
                # A result that waits is no failed hold.
                self.assertTrue(self.playback.access.may_hold(session.file))
                self.assertFalse(self.lines("failure"))
                shown = {call.args[0] for call in stages.mock_calls}
                confirming = self.service.status.text("stage_confirming")
                self.assertEqual(confirming in shown, second == "hold")
                if second == "background":
                    second = self.index("sample at " + str(other))
                    self.assertLess(self.index("hold ended"), second)
                self.check()
                stages.reset_mock()

    def test_data_of_the_second_place_decides(self):
        """The index knows it. Without it, the average of the film has a reserve."""
        for mbit, mib, place in (
            (8, None, "hold"),
            (8, 260, "background"),
            (18, None, "background"),
            (18, 139, "hold"),
        ):
            with self.subTest(mbit=mbit, mib=mib):
                k = self.play(mbit, 6171, 7.5)
                k.props["magic_subsync.audio_only"] = ""
                self.truth = lambda start: 3200
                step = 0 if mib is None else mib * 2**20 // 65
                clusters = [(t * 1000, t * step) for t in range(6171) if step]
                index = self.service.guide.Index([], None, "no match", clusters)
                with patch.object(
                    self.service.guide, "read_index", Mock(return_value=index)
                ):
                    session = self.run_for(200)
                self.assertEqual(session.anchors, [(0, 3200)])
                places = [line.split()[5] for line in self.lines("sample at")][:2]
                self.assertEqual(places, ["hold", place])
                later = self.lines("second sample later")
                self.assertEqual(len(later), int(place == "background"))
                if later:
                    origin = "index" if mib else "average"
                    self.assertRegex(later[0], f"later {origin} {mib or '1[0-9]+'} MiB")
                    # Playback goes on at once.
                    known = self.index("confirm waiting")
                    self.assertLess(self.index("hold ended"), known + 3)
                    begin, end = k.paused[0]
                    self.assertLess(end - begin, 32)
                self.assertFalse(self.lines("sample failed"))
                self.check()

    def test_evidence_for_a_large_change(self):
        """The first sample measures 3200. rest: the next ones, None without a match."""
        for rest, anchors, confirms in (
            ([3100], [(0, 3200)], ["waiting", "agreed"]),
            ([-3200, 0], [(0, 0)], ["waiting", "dropped"]),
            ([100], [(0, 0)], ["waiting", "dropped"]),
            ([None, 3300], [(0, 3200)], ["waiting", "agreed"]),
            ([None, None, 0], [(0, 0)], ["waiting", "dropped"]),
            # The first one still counts after misses and after another result.
            ([None, None, 3300], [(0, 3200)], ["waiting", "dropped", "agreed"]),
            ([-3200, 3300], [(0, 3200)], ["waiting", "dropped", "agreed"]),
            # The last value goes on, so it confirms itself, but not with the first one.
            (
                [None, None, 3700],
                [(0, 3700)],
                ["waiting", "dropped", "waiting", "agreed"],
            ),
            # Not after a result that proves the times in force.
            ([0, 3300], None, ["waiting", "dropped", "waiting", "agreed"]),
        ):
            for paired in (True, False):
                with self.subTest(rest=rest, paired=paired):
                    self.play()
                    self.lan.configured.return_value = paired
                    values = [3200, *rest]
                    self.truth = lambda start, values=values: values[
                        min(len(self.film.starts), len(values)) - 1
                    ]
                    count = len(values)
                    session = self.run_until(
                        lambda count=count: len(self.lines(self.RESULTS)) >= count
                    )
                    self.run_for(1)
                    if anchors:
                        self.assertEqual(session.anchors, anchors)
                    self.assertEqual(
                        self.lines("confirm"), ["confirm " + x for x in confirms]
                    )
                    self.check()

    def test_what_ends_the_memory_of_a_measurement(self):
        """3200, then two samples without a match and the event, then 3200 again."""
        for event, kept in (
            ("nothing", True),
            ("seek", True),
            ("far", False),
            ("audio", False),
        ):
            with self.subTest(event=event):
                self.play(5, 6171, cues=2280)
                self.truth = lambda start: None if len(self.film.starts) > 1 else 3200
                session = self.run_until(lambda: len(self.lines("no reliable")) == 2)
                self.assertFalse(session.pending)
                self.truth = lambda start: 3200
                if event in ("seek", "far"):
                    self.seek(600 if event == "seek" else 3000)
                elif event == "audio":
                    self.k.audio = 0
                self.run_until(lambda: len(self.lines("matched")) >= 2)
                self.run_for(1)
                third = "confirm agreed" if kept else "confirm waiting"
                self.assertEqual(self.lines("confirm")[2], third)
                if kept:
                    self.assertEqual(session.anchors, [(0, 3200)])
                self.check()

    MIX = (
        {"index": 0, "codec": "truehd_atmos", "channels": 8, "language": "eng"},
        {"index": 1, "codec": "ac3", "channels": 6, "language": "eng"},
    )

    def play_truehd(self, tracks, decoding):
        """A film with TrueHD sound. decoding: seconds of TrueHD sound per second."""
        k = self.play(13, 7200, 10, cues=2650)
        k.tracks, k.audio = [{"name": "", **t} for t in tracks], 0
        self.film.decoding = {0: decoding, 1: 4}
        return k

    def test_truehd_film_with_an_ac3_track(self):
        """Both samples of a start fit into the pause."""
        k = self.play_truehd(self.MIX, 65 / 38)
        self.truth = lambda start: -3000
        session = self.run_for(70)
        self.assertEqual(session.anchors, [(0, -3000)])
        self.assertEqual(set(self.film.read), {1})
        places = [line.split()[5] for line in self.lines("sample at")][:2]
        self.assertEqual(places, ["hold", "hold"])
        self.assertIn(" track 1 source ", self.lines("sample read")[0])
        self.assertEqual(len(k.paused), 1)
        # FFmpeg sees that the other one is a commentary.
        self.play_truehd(self.MIX, 65 / 38)
        self.film.refuses = True
        self.run_for(70)
        self.assertEqual(set(self.film.read), {0})

    def test_other_soundtrack_without_a_match_is_given_up(self):
        for first, read in ((None, [1, 0]), (1200, [1, 1])):
            with self.subTest(first=first):
                self.play_truehd(self.MIX, 65 / 38)
                values = [first, None]
                self.truth = lambda start, v=values: v[
                    min(len(self.film.starts), 2) - 1
                ]
                self.run_until(lambda: len(self.film.starts) > 2)
                self.assertEqual(self.film.read[:2], read)
                # A match proves that it has the same speech.
                self.assertEqual(self.film.read[2], read[1])

    def test_slow_device_is_not_called_a_slow_connection(self):
        """A film with TrueHD only, on a device that cannot decode it in a pause."""
        k = self.play_truehd(self.MIX[:1], 1)
        self.run_until(lambda: k.paused and k.paused[0][1])
        self.assertRegex(self.lines("sample failed")[0], "read projection device-slow")
        self.run_for(20)
        self.assertEqual(
            self.messages(), [("reason_analysis_slow", "failure_keeps_trying")]
        )
        for place in (2000, 4000):
            self.seek(place)
            self.run_for(30)
        self.assertEqual(len(k.paused), 1)
        self.assertEqual(self.lines("failure"), ["failure device-slow film"])
        # The background has more time.
        session = self.run_for(300)
        self.assertEqual(session.anchors, [(0, 1200)])

    def test_waiting_measurement_when_the_viewer_acts(self):
        for action, kept in (
            ("pause", True),
            ("cache", True),
            ("near seek", True),
            ("seek", False),
            ("audio", False),
            ("track", False),
            ("next", False),
        ):
            with self.subTest(action=action):
                # The confirming sample runs in the background here.
                k = self.play(19, 6171, 7.5)
                self.truth = lambda start: 3200
                acted = self.during_second_sample(action)
                session = self.run_until(lambda acted=acted: acted)
                self.run_for(0.5)
                if action == "next":
                    self.assertIsNot(self.playback.session, session)
                    continue
                self.assertEqual(bool(session.pending), kept)
                self.assertEqual("confirm dropped" in self.lines("confirm"), not kept)
                self.assertFalse(self.lines("failure too"))
                k.speed = 1
                if kept:
                    self.run_for(200)
                    self.assertEqual(session.anchors, [(0, 3200)])
                    self.assertEqual(len(k.paused), 1)
                self.check()

    def test_viewer_at_each_stage_of_a_hold(self):
        moments = {
            "test": lambda s: self.film.tested and not s.holding,
            "reading": lambda s: s.stage == "reading" and s.holding,
            "comparing": lambda s: s.stage == "comparing",
            "confirming": lambda s: s.stage == "confirming",
            "loading": lambda s: s.stage == "loading",
        }
        actions = ("play", "play and pause", *self.REASONS)
        for moment, action in itertools.product(moments, actions):
            if action == "pause" or (moment == "test" and action.startswith("play")):
                continue
            with self.subTest(moment=moment, action=action):
                k = self.play()
                self.truth = lambda start: 3200
                acted = []

                def act(k=k, acted=acted, moment=moment, action=action):
                    session = self.playback.session
                    if acted or not session or not moments[moment](session):
                        return
                    acted.append((k.clock, len(k.paused)))
                    if action.startswith("play"):
                        k.speed = 1
                        self.service.player.onPlayBackResumed()
                        if action == "play and pause":
                            k.speed = 0
                    else:
                        self.interrupt(action)

                k.watch = act
                self.run_for(45)
                self.assertTrue(acted)
                ((at, holds),) = acted
                kept = self.playback.session
                if action == "play and pause":
                    # The pause belongs to the viewer now.
                    self.assertEqual(k.speed, 0)
                    self.assertEqual(len(k.paused), 1)
                    k.paused[-1][1] = at
                    self.check()
                    continue
                if action == "play":
                    k.paused[-1][1] = at
                    self.assertEqual(len(k.paused), 1)
                    self.assertRegex(self.lines("hold ended")[0], "skipped")
                    self.assertTrue(self.playback.access.may_hold(kept.file))
                if action in ("stop", "next"):
                    # The addon must not resume another player.
                    self.assertEqual(len(k.paused), holds)
                    if holds:
                        self.assertIsNone(k.paused[-1][1])
                        k.paused[-1][1] = at
                    continue
                self.assertEqual(k.speed, 1)
                self.assertFalse(self.lines("failure too"))
                if action in ("off", "track", "delay"):
                    self.assertEqual(kept.disabled, "viewer-choice")
                    self.assertEqual(k.sub, 0 if action == "track" else k.sub)
                else:
                    self.run_for(250)
                    self.assertFalse(kept.disabled)
                    self.assertEqual(kept.anchors, [(0, 3200)])
                    self.assertEqual(kept.track[0], k.sub)
                self.check()

    def test_comparison_with_the_times_at_the_measured_place(self):
        """After a seek back, the last segment is another place."""
        for value, waits in ((700, False), (900, False), (-1900, True)):
            with self.subTest(value=value):
                k = self.play(5, 1700)
                session = self.run_for(20)
                session.anchors = [(0, 700), (700000, -1900)]
                session.points = {600000: 700, 800000: -1900}
                before = len(self.film.starts)
                self.truth = lambda start, value=value, before=before: (
                    value if len(self.film.starts) == before + 1 else 700
                )
                self.seek(200)
                self.run_for(30)
                self.assertIn(
                    f"matched ms {value} in force 700 paired", self.lines("matched")
                )
                self.assertEqual("confirm waiting" in self.lines("confirm"), waits)
                early = self.sampling.time_in_force(session.anchors, 240000)
                self.assertEqual(early, 900 if value == 900 else 700)
                self.assertEqual(len(k.paused), 2)
                self.check()

    def test_device_alone_does_not_overrule_the_server(self):
        for second, anchor in ((-700, -700), (1200, 1200)):
            with self.subTest(second=second):
                self.play()
                session = self.run_for(40)
                self.assertEqual(session.anchors, [(0, 1200)])
                self.truth = self.service.status.Failure(
                    "server-unreachable", "connect"
                )
                values = iter([-700, *[second] * 9])
                self.align.local_fit.side_effect = lambda *a, v=values: next(v, 0)
                self.run_until(lambda: "confirm waiting" in self.lines("confirm"))
                self.assertEqual(session.anchors, [(0, 1200)])
                self.run_for(100)
                self.assertEqual(session.anchors[-1][1], anchor)
                self.check()

    def test_large_difference_from_the_index_needs_two_samples(self):
        for rest, final in ((4000, 4000), (950, 950)):
            with self.subTest(rest=rest):
                k = self.play()
                k.props["magic_subsync.audio_only"] = ""
                cues = self.align.timings(self.raw)
                self.index_times = Mock(return_value=[[a + 950 for a, _ in cues]])
                self.truth = lambda start, rest=rest: (
                    4000 if len(self.film.starts) == 1 else rest
                )
                session = self.run_for(20)
                self.assertEqual(session.anchors, [(0, 950)])
                self.assertTrue(session.guided)
                self.run_for(200)
                self.assertGreaterEqual(len(self.film.starts), 2)
                self.assertIn(
                    "matched ms 4000 in force 950 paired", self.lines("matched")
                )
                self.assertEqual(session.anchors, [(0, final)])
                self.assertFalse(k.paused)
                self.check()

    def test_background_sample_gives_way_to_playback(self):
        k = self.k
        acted = self.during_second_sample("cache")
        session = self.run_until(lambda: acted)
        self.assertLess(k.clock - acted[0], 1)
        self.assertRegex(self.lines("sample failed")[-1], "cache cancelled")
        self.assertEqual(self.lines("failure"), ["failure cancelled file"])
        k.cache, k.fill = 20, 0
        self.run_for(50)
        self.assertEqual(len(self.film.starts), 2)
        k.fill = 4
        self.run_for(100)
        self.assertEqual(self.film.starts[1], self.film.starts[2])
        self.assertGreater(len(session.points), 1)
        self.assertEqual(len(k.paused), 1)

    def sample_times(self):
        """Run the film. Return the start of each sample on the clock."""
        times, read = [], self.film.sample

        def sample(*args, **options):
            times.append(self.k.clock)
            return read(*args, **options)

        self.audio_reader.sample = sample
        self.run_for(self.film.duration - 20)
        return times

    def test_long_pause_of_the_cloud_leaves_no_gap(self):
        """Errors and results without a match. jobs: how many 0.4.3 sent."""

        def longest(times):
            return max(b - a for a, b in zip(times, times[1:]))

        for need in (0, None):
            self.play(5, 3000, cues=1100)
            self.lan.configured.return_value = False
            self.opt_in.return_value = False
            self.truth = lambda start, need=need: need
            alone = self.sample_times()
            for status, headers, jobs in (
                (500, {}, 8),
                (503, {"Retry-After": "300"}, 7),
                (200, {}, 8),
            ):
                with self.subTest(need=need, status=status):
                    self.play(5, 3000, cues=1100)
                    self.truth = lambda start, need=need: need
                    post = self.cloud_only(status, headers)
                    times = self.sample_times()
                    # The wait for a cloud job shifts a start by a few seconds.
                    self.assertLess(longest(times), longest(alone) + 5)
                    self.assertGreaterEqual(len(times), len(alone) - 1)
                    self.assertLessEqual(post.call_count, jobs)
                    self.assertGreater(post.call_count, jobs / 2)
                    self.assertTrue(self.lines("cloud paused"))
                    self.assertFalse(self.lines("failure cloud-limit"))
                    self.check()

    def test_which_pause_of_the_cloud_is_waited_for(self):
        """After a restart of Kodi: the rest of a pause, and the failures before it."""
        for wait, failures, kind in (
            (40, 1, "cloud"),
            (40, 4, "energy"),
            (300, 1, "energy"),
            (float("inf"), 0, "energy"),
        ):
            with self.subTest(wait=wait, failures=failures):
                k = self.play(5, 3000, cues=1100)
                post = self.cloud_only()
                self.truth = lambda start: None
                budget = self.align.budget
                budget.resume, budget.failures = budget.now() + wait, failures
                budget.usual = budget.now() + (60 if failures < 3 else 0)
                self.run_until(lambda: self.film.starts)
                self.assertEqual(k.clock > 40, kind == "cloud")
                self.run_until(lambda: self.lines("no reliable match"))
                self.assertEqual(self.lines("no rel"), ["no reliable match " + kind])
                self.assertEqual(post.call_count, int(kind == "cloud"))
                self.assertFalse(self.lines("failure cloud-limit"))
                self.check()

    def test_limit_in_a_long_pause_is_reported_once(self):
        """A film that starts in it. Other causes of a long pause stay silent."""
        for status, headers, jobs, told in (
            (429, {"Retry-After": "3000"}, 1, 1),
            (429, {"Retry-After": "3000", "X-RateLimit-Remaining": "0"}, 1, 1),
            (429, {"Retry-After": "300"}, 1, 1),
            (500, {"Retry-After": "3000"}, 30, 1),
            (500, {"Retry-After": "3000"}, 1, 0),
        ):
            with self.subTest(status=status, headers=headers, jobs=jobs):
                self.play(5, 3000, cues=1100)
                post = self.cloud_only()
                budget = self.align.budget
                now = budget.now()
                budget.jobs = [now] * jobs
                budget.observe(now, status, headers, charged=True)
                budget.fail(now)
                self.run_for(250)
                self.assertGreater(len(self.film.starts), 1)
                self.assertEqual(len(self.lines("failure cloud-limit")), told)
                shown = [view for view in self.messages() if "cloud" in view[0]]
                self.assertEqual(len(shown), told)
                post.assert_not_called()
                self.check()

    def test_whole_film_without_seeks(self):
        """One hold at most, and each later change is known before the film gets there.

        A slow line needs minutes for each sample. It must at least not fall behind.
        """
        for minutes, mbit, speed, late in (
            (45, 5, 9.5, 5),
            (45, 19, 9.5, 5),
            (45, 19, 2.2, 230),
            (120, 2, 9.5, 5),
            (120, 19, 9.5, 5),
            (120, 45, 9.5, 5),
        ):
            with self.subTest(minutes=minutes, mbit=mbit, speed=speed):
                duration = minutes * 60
                k = self.play(mbit, duration, speed, cues=int(duration / 2.7))
                cuts = {duration * 0.4: 2600, duration * 0.8: -1500}

                def truth(start, cuts=cuts):
                    passed = [v for at, v in cuts.items() if start + 32 >= at]
                    return passed[-1] if passed else 400

                self.truth = truth
                known = {}

                def watch(k=k, known=known):
                    session = self.playback.session
                    for value in {v for _, v in session.anchors} if session else ():
                        known.setdefault(value, k.position)

                k.watch = watch
                self.run_for(duration + 60 - k.position)
                self.assertLessEqual(len(k.paused), 1)
                for at, value in cuts.items():
                    self.assertLess(known[value], at + late, value)
                self.assertFalse(self.lines("failure"))
                self.check()


class TestClosing(SimulatedCase):
    """Kodi closes a video: it still reports one, but every read of the player fails."""

    TIMING = "failure_keeps_timing"

    def start(self, breaks=None, lasts=1.2):
        """Play with each kind of work: two tries of the index, speed tests, a hold with
        a confirmation and a switch, a server message, and background samples.

        breaks: the number of the read from which all fail, for lasts seconds.
        """
        k = self.play()
        k.props["magic_subsync.audio_only"] = ""
        status, guide = self.service.status, self.service.guide
        lost = status.Failure("cancelled", "timed out")
        empty = guide.Index([], None, "no index")
        guide.read_index = Mock(side_effect=[lost, *[empty] * 9])
        self.film.tests = [1.4]
        self.truth = lambda start: 3200 if start < 300 else 700
        self.lan.request.side_effect = status.Failure("server-error", "reply")
        self.broken = None  # the time of the first failure
        self.places = {}  # first and last read at each place of the addon
        reads = itertools.count(1)
        player = self.service.player

        def wrap(name, read):
            def wrapped():
                number = next(reads)
                if number == breaks:
                    self.broken = k.clock
                if self.broken is not None and k.clock < self.broken + lasts:
                    raise RuntimeError("Kodi is not playing any media file")
                frame, place = sys._getframe(1), [name]
                while frame:
                    if frame.f_code.co_filename.endswith("service.py"):
                        place.append((frame.f_code.co_name, frame.f_lineno))
                    frame = frame.f_back
                first, _ = self.places.get(tuple(place), (number, number))
                self.places[tuple(place)] = first, number
                return read()

            setattr(player, name, wrapped)

        for name in ("getTime", "getTotalTime", "getPlayingFile"):
            wrap(name, getattr(player, name))
        return k

    def positions(self):
        """The numbers of the reads that stand for all places in one long session."""
        self.start()
        self.run_for(330)
        functions = {name for place in self.places for name, _ in place[1:]}
        for name in (
            *("bind", "prepare", "test_speed", "hold_samples", "confirm_in_hold"),
            *("next_sample", "correct", "adopt", "resume", "show", "describe_film"),
        ):
            self.assertIn(name, functions)
        self.assertGreater(len(self.lines("sample at")), 3)
        self.assertEqual(
            self.views()[:2], [("moved", 3200), ("reason_server_error", self.TIMING)]
        )
        return sorted({number for pair in self.places.values() for number in pair})

    def test_video_ends_at_each_read_of_the_player(self):
        positions = self.positions()
        self.assertGreater(len(positions), 40)
        for number in positions:
            with self.subTest(read=number):
                k = self.start(number)

                def end(k=k):
                    broken = self.broken is not None
                    if broken and k.playing and k.clock >= self.broken + 1:
                        k.playing = False
                        self.service.player.onPlayBackStopped()

                k.watch = end
                self.run_until(lambda k=k: not k.playing)
                crashes = self.playback.film.crashes
                self.run_for(0.5)
                self.assertIsNone(self.playback.session)
                self.assertEqual(crashes, 0)
                self.assertFalse(self.lines("failure internal"))
                ended = ["session ended stopped"] * bool(self.lines("attached"))
                self.assertEqual(self.lines("session ended"), ended)
                if k.paused and k.paused[-1][1] is None:
                    k.paused[-1][1] = k.clock  # Kodi has no player that could resume
                self.check()
                # The next video starts at once.
                views = len(self.views())
                k.watch, k.playing, k.position, k.speed = None, True, 0, 1
                k.subs, k.files, k.sub = k.subs[:2], {}, 1
                self.logs.clear()
                k.paused.clear()
                self.service.player.onPlayBackStarted()
                self.run_until(lambda n=views: len(self.views()) > n)
                self.assertEqual(self.views()[views], ("moved", 3200))
                self.assertEqual(len(self.lines("attached")), 1)
                self.assertEqual(len(k.paused), 1)

    def test_short_trouble_during_the_film_changes_nothing(self):
        self.positions()
        for number in sorted({first for first, _ in self.places.values()}):
            with self.subTest(read=number):
                k = self.start(number)
                self.run_for(120)
                self.assertEqual(k.speed, 1)
                session = self.playback.session
                self.assertFalse(session.disabled)
                self.assertTrue(session.points)
                self.assertEqual(k.sub, session.track[0])
                self.assertFalse(self.lines("failure internal"))
                self.check()

    def test_reads_that_never_work_again_are_an_error(self):
        moments = {
            "hold": lambda k: k.speed == 0,
            "sample": lambda k: len(self.lines("sample at")) == 3,
            "between": lambda k: self.lines("matched ms 3200 in force 3200"),
        }
        for moment, reached in moments.items():
            with self.subTest(moment=moment):
                k = self.start()
                began = []

                def watch(k=k, reached=reached, began=began):
                    if not began and reached(k):
                        began.append(k.clock)
                        for name in ("getTime", "getTotalTime", "getPlayingFile"):
                            broken = Mock(side_effect=RuntimeError("private"))
                            setattr(self.service.player, name, broken)
                    k.abort = k.clock > (began[0] + 60 if began else 400)

                k.watch = watch
                with patch.object(self.service, "Playback", lambda: self.playback):
                    self.service.run()
                k.watch, k.abort = None, False
                errors = self.lines("error")
                self.assertTrue(3 <= len(errors) <= 5, errors)
                self.assertRegex(errors[0], r"^error PlayerClosed service\.py:\d+$")
                reasons = [reason for reason, _ in self.messages()]
                self.assertEqual(reasons.count("reason_internal"), 1, self.logs)
                self.assertEqual(k.speed, 1)
                self.logs.clear()

    def test_another_error_still_counts_at_once(self):
        self.start()
        broken = patch.object(self.service.Session, "tick", side_effect=RuntimeError)
        with broken, self.assertRaises(RuntimeError):
            self.run_for(3)


NTSC = 24000 / 1001
# Frame rate ratio of the subtitles, and the frame rate that the film then has.
RATIOS = (
    (25 / NTSC, NTSC),
    (25 / 24, 24),
    (NTSC / 25, 25),
    (24 / 25, 25),
)


class TestRatio(SimulatedCase):
    """Subtitles for another frame rate, and the index of the film."""

    PAL = 25 / NTSC

    def play_ratio(self, ratio, steps=((0, 400),), *, index=True, label="", **options):
        """Start a film whose subtitles need this ratio and these (second, ms) steps."""

        def step(ms):
            return [v for at, v in steps if ms >= at * 1000][-1]

        rng = random.Random(9)
        duration = options.setdefault("duration", 1700)
        speech, t = [], 5000
        while t < (duration - 20) * 1000:
            speech.append(t)
            t += rng.randrange(1500, 4200) + (9000 if rng.random() < 0.06 else 0)
        times = [(t, round((t - step(t)) / ratio)) for t in speech]
        times = [(t, start) for t, start in times if start >= 0]
        k = self.play(starts=[start for _, start in times], **options)
        k.props["magic_subsync.audio_only"] = ""
        k.labels["Player.Process(videofps)"] = label
        self.ratio, self.steps, self.speech = ratio, steps, times
        self.truth = lambda start: step((start + 32.5) * 1000)
        self.index_times.return_value = (
            [[t + rng.randrange(-80, 80) for t, _ in times]] if index else []
        )
        self.read_index.reset_mock()
        return k

    def errors(self, begin, end):
        """Distance in ms between the shown subtitles and the speech in this part."""
        path = self.k.files.get(self.k.sub, self.k.path)
        shown = [a for a, _ in self.align.timings(path.read_bytes())]
        self.assertEqual(len(shown), len(self.speech))
        return [
            abs(a - t)
            for a, (t, _) in zip(shown, self.speech)
            if begin * 1000 <= t < end * 1000
        ]

    def test_each_ratio_with_a_step(self):
        steps = (0, 400), (600, 2000)
        for (ratio, rate), index, known in itertools.product(
            RATIOS, (True, False), ("known", "unknown", "odd")
        ):
            label = {"known": f"{rate:.3f}", "unknown": "", "odd": "29.970"}[known]
            with self.subTest(ratio=ratio, index=index, known=known):
                k = self.play_ratio(ratio, steps, index=index, label=label)
                session = self.run_for(20 if index else 900)
                # A film of 25 fps can need both members of the family.
                exact = index or (known == "known" and rate != 25)
                self.assertAlmostEqual(session.ratio, ratio, places=9 if exact else 2)
                self.assertEqual(session.guided, index)
                for part in ((10, 560), (640, 1000)):
                    self.assertLess(max(self.errors(*part)), 250 if exact else 500)
                self.assertFalse(self.lines("failure"))
                self.assertLessEqual(len(k.paused), 1)
                name = f"ratio {session.ratio:.6g} "
                self.assertIn(name, self.lines("verified")[0])
                if index:
                    self.assertFalse(k.paused)
                    self.assertIn(name, self.lines("index segments")[0])
                    for ms in self.lines("index error ms")[-1].split()[3:]:
                        self.assertLess(int(ms), 250)
                self.assert_times(session)
                self.check()

    def test_ratio_without_an_offset_is_a_correction_too(self):
        for index in (True, False):
            with self.subTest(index=index):
                self.play_ratio(self.PAL, ((0, 0),), index=index, label="23.976")
                session = self.run_for(200)
                self.assertEqual(session.anchors, [(0, 0)])
                self.assertAlmostEqual(session.ratio, self.PAL)
                self.assertLess(max(self.errors(10, 1700)), 250)
                self.assertEqual(len(self.lines("verified")), 1)
                self.check()

    def test_a_tenth_of_a_percent_is_followed_in_steps(self):
        for label in ("23.976", ""):
            with self.subTest(label=label):
                self.play_ratio(24 / NTSC, index=False, label=label, duration=2700)
                session = self.run_for(2500)
                self.assertEqual(session.ratio, 1)
                self.assertGreater(len(session.anchors), 3)
                self.assertLess(max(self.errors(100, 2500)), 500)
                self.assertFalse(self.lines("failure"))
                self.assertLessEqual(len(self.k.paused), 1)
                self.check()

    def test_index_that_arrives_late_or_never(self):
        for ratio, lost in itertools.product((1, self.PAL), (2, 99)):
            with self.subTest(ratio=ratio, lost=lost):
                self.play_ratio(ratio, ((0, 900), (800, -900)), label="23.976")
                read = self.lose_index(lost)
                session = self.run_for(60)
                # Samples do not wait for the index.
                self.assertTrue(session.points)
                self.assertFalse(session.guided)
                self.assertAlmostEqual(session.ratio, ratio)
                self.run_for(500)
                self.assertEqual(read.call_count, 3 if lost == 2 else 4)
                self.assertEqual(
                    self.lines("index failed"),
                    [
                        f"index failed timed out attempt {n}"
                        for n in range(1, min(lost, 4) + 1)
                    ],
                )
                self.assertEqual(session.guided, lost == 2)
                if lost == 2:
                    # The index also knows what the samples have not reached.
                    self.assertLess(max(self.errors(10, 1600)), 250)
                self.assertAlmostEqual(session.ratio, ratio)
                self.assertFalse(self.lines("failure"))
                self.assertEqual(len(self.k.paused), 1)
                self.check()

    def test_late_index_that_agrees_with_the_samples_switches_nothing(self):
        k = self.play_ratio(1, ((0, 1000),))
        self.lose_index(1)
        session = self.run_for(200)
        self.assertTrue(session.guided)
        self.assertEqual(len(self.lines("index segments")), 1)
        self.assertEqual(sum(kind == "add" for kind, _ in k.events), 1)

    def test_viewer_during_the_index_is_no_failed_attempt(self):
        k = self.play_ratio(1)
        read = self.read_index.side_effect
        begun = []

        def slow(url, active, seconds):
            begun.append(k.clock)
            for _ in range(30):
                k.sleep(0.1)
                if not active():
                    raise self.service.status.Failure("cancelled", "stopped")
            return read(url, active, seconds)

        def pause():
            if len(begun) == 1 and k.speed and k.clock > begun[0] + 1:
                k.speed = 0

        self.read_index.side_effect = slow
        k.watch = pause
        self.run_for(30)
        self.assertEqual((len(begun), k.speed), (1, 0))
        self.assertFalse(self.lines("index"))
        k.watch, k.speed = None, 1
        self.assertTrue(self.run_for(10).guided)
        self.assertFalse(self.lines("index failed"))

    def test_ratio_search_that_runs_out_of_time(self):
        guide = self.service.guide
        find = guide.find_ratio
        self.play_ratio(self.PAL)
        times = []

        def slow(cues, refs, unscaled, rate, active, seconds):
            times.append(seconds)
            if len(times) == 1:
                return unscaled, False
            return find(cues, refs, unscaled, rate, active, seconds)

        with patch.object(guide, "find_ratio", slow):
            self.lan.request.side_effect = lambda *a: None
            session = self.run_for(120)
        # The second search has more time and needs no second reading.
        self.assertLess(times[0], times[1])
        self.read_index.assert_called_once()
        self.assertEqual(session.ratio, self.PAL)
        self.assertRegex(self.lines("ratio search")[0], "s out of time$")
        self.assertEqual(
            self.lines("index failed"), ["index failed search time attempt 1"]
        )
        # Without that time the result for ratio 1 counts.
        self.play_ratio(1, ((0, 900),))
        with patch.object(guide, "find_ratio", lambda c, r, first, *a: (first, False)):
            self.assertEqual(self.run_for(10).anchors[0][1] // 100, 9)

    def test_films_without_a_usable_index(self):
        real = load("guide").read_index
        for name, rate in (("mp4", None), ("webm", None), ("mkv", 25.0)):
            with self.subTest(name=name):
                k = self.play_ratio(24 / 25, index=False)
                k.url = k.url.replace("mkv", name)
                k.props["os_com:last_loaded_subtitle_for"] = k.url
                if rate:
                    found = self.service.guide.Index([], rate, "no subtitle tracks")
                    read = Mock(return_value=found)
                else:
                    read = Mock(side_effect=real)
                with patch.object(self.service.guide, "read_index", read):
                    session = self.run_for(400)
                read.assert_called_once()
                cause = "no subtitle tracks" if rate else "not mkv"
                self.assertEqual(
                    self.lines("index failed"), [f"index failed {cause} attempt 1"]
                )
                self.assertAlmostEqual(session.ratio, 24 / 25, places=2)
                # With the rate from the header, one family is left to try.
                first = [ratio for number, ratio in self.fits if number == 1]
                self.assertEqual(len(first), 2 if rate else 3)
                self.assertLess(max(self.errors(10, 400)), 500)
                self.assertFalse(self.lines("failure"))
                self.check()

    def test_one_match_under_a_wrong_ratio_changes_nothing(self):
        k = self.play_ratio(1, index=False)
        truth = self.truth
        self.truth = lambda start: truth(start) if len(self.film.starts) > 1 else None
        self.accidents = {(1, self.PAL): 700}
        session = self.run_for(30)
        self.assertEqual(self.lines("confirm"), ["confirm waiting", "confirm dropped"])
        self.assertIn(
            "matched ms 700 in force ? paired ratio 1.04271", self.lines("matched")
        )
        self.run_for(300)
        self.assertEqual((session.ratio, session.anchors), (1, [(0, 400)]))
        self.assertTrue(all(" ratio 1 " in x for x in self.lines("verified")))
        self.assertFalse(self.lines("failure"))
        self.assertEqual(len(k.paused), 1)
        # Two samples have proved ratio 1, so no other ratio is tried any more.
        self.assertFalse(session.ratio_open)

    def test_one_match_at_ratio_1_does_not_stop_the_correction(self):
        for delta, sample in itertools.product((700, -5000), (1, 2)):
            with self.subTest(delta=delta, sample=sample):
                self.play_ratio(self.PAL, index=False, label="23.976")
                self.accidents = {(sample, 1.0): delta}
                session = self.run_for(300)
                self.assertAlmostEqual(session.ratio, self.PAL)
                self.assertLess(max(self.errors(10, 300)), 250)
                self.assertFalse(self.lines("failure"))
                self.check()

    def test_ratio_that_no_second_sample_confirms(self):
        k = self.play_ratio(self.PAL, index=False)
        truth, blind = self.truth, [True]
        self.truth = lambda start: (
            None if blind[0] and len(self.film.starts) > 1 else truth(start)
        )
        session = self.run_until(lambda: len(self.lines("no reliable match")) == 1)
        self.assertTrue(session.waits_for_ratio())
        self.assertRegex(self.lines("hold ended")[0], "hold ended waiting")
        self.assertFalse(self.lines("failure"))
        self.run_until(lambda: len(self.lines("no reliable match")) == 2)
        self.assertEqual(self.lines("failure"), ["failure no-match file"])
        self.assertEqual((session.ratio, k.sub), (1, 1))
        # It goes on in the background, and the first match still counts.
        blind[0] = False
        self.run_for(300)
        self.assertAlmostEqual(session.ratio, self.PAL, places=2)
        self.assertEqual(self.lines("confirm")[-1], "confirm agreed")
        self.assertEqual(len(k.paused), 1)

    def test_two_samples_with_an_edit_between_them(self):
        self.play_ratio(self.PAL, ((0, 400), (90, 2000)), index=False, label="23.976")
        session = self.run_for(120)
        self.assertEqual(
            self.lines("confirm"),
            ["confirm waiting", "confirm dropped", "confirm waiting", "confirm agreed"],
        )
        self.assertAlmostEqual(session.ratio, self.PAL)
        self.assertLess(max(self.errors(160, 400)), 250)
        self.assertFalse(self.lines("failure"))

    def test_evidence_survives_a_seek_but_not_another_soundtrack(self):
        for action in ("seek", "audio"):
            with self.subTest(action=action):
                # The confirming sample runs in the background here.
                k = self.play_ratio(
                    self.PAL,
                    index=False,
                    label="23.976",
                    mbit=19,
                    duration=6171,
                    speed=7.5,
                )
                acted = self.during_second_sample(action)
                session = self.run_until(lambda acted=acted: acted)
                self.run_for(1)
                self.assertFalse(session.pending)
                self.assertEqual(len(session.evidence), int(action == "seek"))
                before = len(self.film.starts)
                self.run_until(lambda s=session: s.ratio != 1)
                used = len(self.film.starts) - before
                self.assertEqual(used, 1 if action == "seek" else 2)
                k.watch = None
                self.assertLess(max(self.errors(k.position, k.position + 60)), 250)
                self.check()

    def test_every_reset_includes_the_ratio(self):
        for action in ("audio", "subtitle", "next"):
            with self.subTest(action=action):
                k = self.play_ratio(self.PAL, label="23.976")
                session = self.run_for(20)
                self.assertEqual(session.ratio, self.PAL)
                self.assertEqual(session.cues[5][0], self.speech[5][0] - 400)
                if action == "subtitle":
                    self.raw += b"\n"
                    k.path.write_bytes(self.raw)
                    k.subs.append({**k.subs[1], "index": 3})
                    k.sub = 3
                else:
                    self.interrupt(action)
                if action == "next":
                    k.subs, k.sub = k.subs[:2], 1
                    k.props["os_com:last_loaded_subtitle_for"] = k.url
                # The first tick that sees the change, before any new measurement.
                fresh = lambda: (
                    self.playback.session and self.playback.session.ratio == 1
                )
                current = self.run_until(fresh)
                self.assertEqual(current is session, action == "audio")
                self.assertEqual(current.anchors, [(0, 0)])
                self.assertEqual(current.cues, self.align.timings(self.raw))
                self.assertFalse(current.evidence)
                self.assert_times(current)

    def test_other_copies_keep_the_ratio(self):
        for case in ("lost", "late"):
            with self.subTest(case=case):
                k = self.play_ratio(self.PAL, ((0, 400), (600, 2000)))
                held = []
                if case == "late":
                    k.after_add = lambda k=k, held=held: held.append(k.subs.pop())
                    self.run_until(lambda: self.lines("switch failed timeout"))
                    k.after_add = None
                    k.subs.extend(held)
                    k.settle(2)
                else:
                    self.run_for(20)
                    k.files[2].unlink()
                    k.settle(-1)
                wanted = 1 if held else 2
                self.run_until(lambda n=wanted: len(self.lines("verified")) == n)
                session = self.run_for(5)
                self.assertEqual(session.track[0], 2 if held else 3)
                self.assertEqual(session.ratio, self.PAL)
                self.assertTrue(session.guided)
                self.assertFalse(session.ratio_open)
                self.assertLess(max(self.errors(10, 1700)), 250)
                self.assert_times(session)

    def test_no_cloud_job_searches_for_a_ratio(self):
        self.play_ratio(self.PAL, ((0, 400), (600, 2000)), index=False)
        self.lan.configured.return_value = False
        self.opt_in.return_value = True
        self.align.budget.available = Mock(return_value=True)
        jobs = []

        def request(rate, pcm, cut, active, reserve):
            self.assertTrue(active())
            delta = self.fit(cut)
            jobs.append((*self.fits[-1], self.playback.session.ratio))
            return None if delta is None else result(delta)

        self.align.request = request
        session = self.run_for(900)
        self.assertAlmostEqual(session.ratio, self.PAL, places=2)
        samples = [n for n, _, _ in jobs]
        self.assertEqual(len(samples), len(set(samples)))
        # The second sample only had to confirm the ratio.
        self.assertNotIn(2, samples)
        self.assertGreater(len(samples), 2)
        for _, tested, in_force in jobs:
            self.assertEqual(tested, in_force)

    def test_server_failure_at_another_ratio_uses_no_cloud(self):
        # The first request has the ratio in force, the later ones search.
        for request, uploads in ((1, True), (2, False), (3, False)):
            with self.subTest(request=request):
                self.play_ratio(self.PAL, index=False)
                self.opt_in.return_value = True
                self.align.budget.available = Mock(return_value=True)
                asked, jobs = [], []

                def server(temp, rate, pcm, cut, active, override, n=request, a=asked):
                    a.append(len(self.film.starts))
                    if a.count(a[-1]) == n:
                        raise self.service.status.Failure("server-error", "reply")
                    # The match for the needed ratio must not come before the failure.
                    if self.film.starts[1:] or n == 1:
                        return self.server(temp, rate, pcm, cut, active, override)

                def cloud(rate, pcm, cut, active, reserve, jobs=jobs):
                    delta = self.fit(cut)
                    jobs.append((self.fits[-1][1], self.playback.session.ratio))
                    return None if delta is None else result(delta)

                self.lan.request.side_effect = server
                self.align.request = cloud
                session = self.run_for(300)
                self.assertIn("fallback after reply server-error", self.lines("fall"))
                self.assertAlmostEqual(session.ratio, self.PAL, places=2)
                for tested, in_force in jobs:
                    self.assertEqual(tested, in_force)
                self.assertEqual(bool(jobs), uploads)
                self.check()

    def test_late_hold_without_a_measurement_is_the_last_one(self):
        # The film has resumed, and the server still compares another ratio.
        for action in ("seek", "audio"):
            with self.subTest(action=action):
                k = self.play_ratio(
                    self.PAL, index=False, mbit=19, duration=6171, speed=7
                )
                self.answer = 7.5
                self.film.header = 90
                session = self.run_until(lambda: self.playback.session)

                def act(k=k, action=action):
                    if self.lines("hold ended late"):
                        k.watch = None
                        self.seek(900) if action == "seek" else self.interrupt(action)

                k.watch = act
                self.run_until(lambda: self.lines("sample failed"))
                self.assertFalse(self.lines("matched"))
                self.assertFalse(self.playback.access.may_hold(session.file))
                self.run_for(2)
                self.seek(2500)
                self.run_for(200)
                self.assertEqual(len(k.paused), 1)
                self.assertIn("hold skipped after a failure", self.lines("hold"))
                self.check()

    def test_contradictory_rates_give_the_same_candidates_in_every_search(self):
        # The header alone would rule out the ratio that these subtitles need.
        k = self.play_ratio(24 / 25, label="25.000")
        self.index_rate = NTSC
        self.addCleanup(setattr, self, "index_rate", None)
        first = self.run_for(20)
        self.raw += b"\n"
        k.path.write_bytes(self.raw)
        k.subs.append({**k.subs[1], "index": len(k.subs)})
        k.sub = len(k.subs) - 1
        self.run_until(lambda: len(self.lines("ratio search")) == 2)
        self.assertIsNot(self.playback.session, first)
        for line in self.lines("ratio search"):
            self.assertRegex(line, "s ratio 0.96$")
        self.assertFalse(k.paused)

    def test_other_ratios_keep_the_hold_short(self):
        # The server is slow, so the film resumes before the second ratio is known.
        for ratio, holds in ((self.PAL, True), (None, False)):
            with self.subTest(ratio=ratio):
                self.play_ratio(self.PAL, index=False, mbit=19, duration=6171, speed=7)
                self.answer = 7.5
                self.film.header = 90
                if not ratio:
                    self.truth = lambda start: None
                session = self.run_until(
                    lambda: self.lines("matched") or self.lines("no reliable")
                )
                self.assertRegex(self.lines("hold ended")[0], "hold ended late 5[3-6]")
                self.assertEqual(self.playback.access.may_hold(session.file), holds)
                self.assertEqual(
                    self.lines("failure"), ["failure no-match file"] * (not holds)
                )
                self.check()

    def test_index_only_measures_in_the_test_mode(self):
        k = self.play_ratio(self.PAL, ((0, 400), (300, 2000)), label="23.976")
        k.props["magic_subsync.audio_only"] = "1"
        session = self.run_until(lambda: self.lines("index error"))
        # Two samples first. The index comes later and corrects nothing.
        self.assertFalse(session.guided)
        self.assertGreater(len(self.film.starts), 1)
        self.read_index.assert_called_once()
        early, _, late = self.lines("index error ms")[0].split()[3:]
        self.assertLess(int(early), 250)
        self.assertGreater(int(late), 1300)
        self.run_for(300)
        self.assertGreater(len(self.lines("index error ms")), 1)
        self.assertLess(int(self.lines("index error ms")[-1].split()[-1]), 250)
        self.assertFalse(session.guided)
        self.assertFalse(self.lines("index segments"))
        self.assertGreater(len(session.points), 2)


# What each line of the log may hold, by the leading words that a reader looks for.
WORD = "[a-z][a-z-]*"
WORDS = f"{WORD}(?: {WORD})*"
TRACK = r"track (?:\d+|\?) source (?:[\d.]+|\?) s decoder (?:[\d.]+|\?) s"
VIEW = r"(?:badge|label(?: ms -?\d+)?|hud|hud moved|notice|reason_[a-z_]+)"
LOG_LINES = {
    "started": r"started \S+ build [0-9a-f]{8}",
    "film": r"film (?:\d+|\?) MiB (?:\d+|\?) s (?:[\d.]+|\?) Mbit/s (?:mkv|mp4|webm|\?) "
    r"audio [a-z0-9?]+ [\d.?]+ [a-z?]+ fps [\d.?]+",
    "attached": r"attached cues \d+ subtitle \d+ audio \d+ (?:srt|ass|vtt) [a-z?-]+",
    "not attached": f"not attached {WORDS}",
    "recovery": r"recovery (?:copy attempt \d|relist subtitle \d+ kodi read \w+)",
    "recovery ended": f"recovery ended {WORD}",
    "index segments": r"index segments \d+ ratio [\d.]+ [\d.]+ s",
    "index failed": rf"index failed {WORDS} attempt \d",
    "ratio search": rf"ratio search [\d.]+ s (?:ratio [\d.]+|{WORDS})",
    "index error": r"index error ms(?: (?:\d+|\?)){3}",
    "hold start": r"hold start need \d+ MiB speed [\d.]+ MiB/s expected \d+ s",
    "hold skipped": f"hold skipped {WORDS}",
    "hold ended": rf"hold ended {WORD} [\d.]+ s",
    "sample at": r"sample at \d+ cues \d+ (?:hold|background) audio \d+",
    "sample read": rf"sample read [\d.]+ MiB [\d.]+ s cache min \d+ {TRACK}",
    "sample failed": rf"sample failed {WORDS} (?:[\d.]+|\?) MiB [\d.]+ s {TRACK}",
    "matched": r"matched ms -?\d+ in force (?:-?\d+|\?) \w+(?: ratio [\d.]+)?",
    "no reliable match": r"no reliable match \w+",
    "confirm": "confirm (?:waiting|agreed|dropped)",
    "second sample": r"second sample later (?:index|average) \d+ MiB "
    r"needs [\d.]+ s left [\d.]+ s",
    "switch attempt": r"switch attempt \d",
    "verified": r"verified track \d+ audio \d+ segments \d+ ratio [\d.]+ final ms -?\d+",
    "switch failed": f"switch failed {WORDS}",
    "failure": f"failure {WORD} (?:film|file)",
    "session ended": f"session ended {WORDS}",
    "shown": f"shown {VIEW}",
    "draw failed": rf"draw failed {VIEW} \w+",
    "error": r"error \w+ \w+\.py:\d+",
}
SPEED_FACTS = (
    r"connect (?:[\d.]+|\?) s read [\d.]+ MiB in [\d.]+ s "
    r"cache min \d+ cpu (?:[\d.]+|\?) since start or seek \d+ s"
)
# Remarks between the lines of a sample or a switch.
OTHER_LINES = (
    rf"speed test (?:[\d.]+ MiB/s|failed {WORDS}) {SPEED_FACTS}",
    r"planned segments \d+ next boundary \d+",
    r"audio changed to \d+",
    r"old add-on (?:enabled|off|unknown)|provider (?:missing|[0-9][0-9A-Za-z.~+-]*)",
    r"cloud paused (?:\d+|inf) s|download deleted",
    rf"fallback after {WORDS}(?:-\d+)? {WORD}",
    "seek covered|seek rescan|sample skipped too slow|requested previous subtitle",
    rf"decoder ffmpeg [0-9A-Za-z.+?-]+ self-test (?:passed|failed {WORDS}) [\d.]+ s",
    "late copy (?:adopted|left|hidden)|resume check failed|ratio search refused",
)


def covering_rows(choices, seed=3):
    """Return few rows that hold every pair of values of any two columns."""
    rng = random.Random(seed)
    names = list(choices)

    def pairs(row):
        return {((a, row[a]), (b, row[b])) for a, b in itertools.combinations(names, 2)}

    left = {
        ((a, x), (b, y))
        for a, b in itertools.combinations(names, 2)
        for x in choices[a]
        for y in choices[b]
    }
    rows = []
    while left:
        tries = [{n: rng.choice(choices[n]) for n in names} for _ in range(60)]
        best = max(tries, key=lambda row: len(pairs(row) & left))
        if pairs(best) & left:
            left -= pairs(best)
            rows.append(best)
    return rows


class TestStatusFlow(SimulatedCase):
    """What the viewer sees and what the log says, from the start of a film to its end."""

    KEEPS, TIMING = "failure_keeps_trying", "failure_keeps_timing"
    NOT_FILE, NOT_FILM = "failure_final_file", "failure_final_film"
    FINAL_TIMING = "failure_final_timing"
    HINT, LAST_HINT = (("reason_wrong_file", outlook) for outlook in (KEEPS, NOT_FILE))

    def play(self, *args, **options):
        # Every film begins with the download of PlayerCase, see load_subtitles().
        self.first = getattr(self, "first", self.k.path)
        self.k.path = self.first
        k = super().play(*args, **options)
        self.show_sync = True
        self.service.xbmcvfs.listdir = self.listdir
        self.service.xbmcvfs.translatePath = lambda path: self.service.temp
        self.lan.configured.return_value = True
        self.opt_in.side_effect = None
        self.opt_in.return_value = False
        return k

    def pair_only(self, paired=True, **switches):
        self.lan.configured.return_value = paired
        self.opt_in.side_effect = lambda key: switches.get(key, False)

    def as_format(self, kind):
        """The present subtitles in another format."""
        if kind == "vtt":
            return b"WEBVTT\n\n" + self.raw.replace(b",", b".")
        return self.as_ass() if kind == "ass" else self.raw

    def load_subtitles(self, kind="srt", tag="pl", *, manual=False, raw=None):
        """The provider writes a file while the film plays, and Kodi lists its track.

        Kodi cannot open an automatic one before it lists the folder again.
        """
        k = self.k
        k.subs, k.sub = k.subs[:1], 0
        k.props.pop("os_com:last_loaded_subtitle")
        self.run_for(1)
        folder = Path(self.service.temp) / "temp"
        folder.mkdir(exist_ok=True)
        self.service.xbmcvfs.translatePath = lambda path: str(
            folder / path.replace("special://temp/", "", 1)
        )
        k.list_folder(folder)
        self.raw = raw or self.as_format(kind)
        number = len(list(folder.iterdir())) + 1
        if manual:
            return self.pick(tag, kind)
        k.path = folder / f"os_auto_{number}.{tag}.{kind}"
        k.path.write_bytes(self.raw)
        k.files[1] = k.path
        k.subs.append({"index": 1, **listed_as(k.path.name)})
        k.props["os_com:last_loaded_subtitle"] = str(k.path)
        k.sub = 1

    def choose(self, label, need, **options):
        """Choose other subtitles in the dialog that need a shift. Forget the past."""
        self.raw = self.raw.replace(b"Line", b"Line ")
        self.truth = lambda start: need
        self.logs.clear()
        self.feedback.reset_mock()
        # The addon sees the file of the provider before Kodi has copied it.
        return self.pick(label, wait=lambda: self.run_for(1), **options)

    def test_device_failure_of_a_full_language_name(self):
        """A manual download with "english" in its file name was not recognized."""
        self.play()
        self.truth = lambda start: 0
        self.load_subtitles(tag="en")
        self.run_for(60)
        self.assertEqual(self.views(), [("in_sync",)])
        self.assertEqual(self.choose("English", 1200), 2)
        self.assertEqual(self.k.path.name, "TempSubtitle.00000001.english.srt")
        session = self.run_for(60)
        self.assertIn("session ended new subtitles", self.lines("session"))
        self.assertEqual(session.file[0], str(self.k.path))
        self.assertRegex(self.lines("attached")[0], "subtitle 2 audio 2 srt en$")
        self.assertEqual(self.views(), [("show",)])
        self.assert_times(session)
        self.check_log()

    def test_each_manual_choice_ends_with_one_clear_state(self):
        shown = {0: ("in_sync",), 1200: ("show",), 3200: ("moved",)}
        shown[None] = ("reason_no_match", self.KEEPS)
        for first in (0, 1200):
            with self.subTest(first=first):
                k = self.play(5, 6000, cues=2200)
                self.truth = lambda start, first=first: first
                self.load_subtitles(tag="en")
                self.run_for(100)
                self.assertEqual(self.views(), [shown[first]])
                for step, (label, need, opens) in enumerate(
                    (
                        ("English", 1200, True),
                        ("English", 0, True),  # the same track again
                        ("English", 3200, True),
                        ("Portuguese (Brazil)", 1200, True),
                        ("Chinese (traditional)", 0, True),
                        ("Polish", 1200, False),
                        ("Polish", 0, False),
                        ("en", None, True),
                    )
                ):
                    with self.subTest(step=step):
                        before = self.playback.session
                        self.choose(label, need, opens=opens)
                        session = self.run_for(400)
                        self.assertIsNot(session, before)
                        self.assertEqual(session.file[0], str(k.path))
                        self.assertEqual(len(self.lines("attached")), 1)
                        views = [v[: len(shown[need])] for v in self.views()]
                        hint = [self.HINT] if need is None else []
                        self.assertEqual(views, [shown[need], *hint])
                        self.assertEqual(bool(self.lines("recovery")), not opens)
                        self.assert_times(session)
                        self.assertEqual((k.speed, session.disabled), (1, False))
                        self.check_log()
                self.assertFalse(self.lines("error"))

    def test_unbound_manual_choice_gives_one_message(self):
        """Neither the time nor the bytes prove the track that Kodi made of it."""
        for case in ("new track", "same track", "other name", "nothing listed"):
            with self.subTest(case=case):
                k = self.play()
                self.truth = lambda start: 0
                self.load_subtitles(tag="en")
                self.run_for(60)
                if case == "same track":
                    self.pick("English")
                    self.run_for(60)
                index = self.choose("English", 0)
                k.files[index].write_bytes(b"other")
                if case == "other name":
                    k.subs[index]["name"] = "(External)"
                elif case == "nothing listed":
                    del k.subs[index]
                    k.sub = 1
                self.run_for(100)
                self.assertIsNone(self.playback.session)
                self.assertEqual(self.views(), [("reason_not_loaded", self.NOT_FILE)])
                self.assertEqual(self.lines("failure"), ["failure not-loaded file"])
                self.check_log()

    def test_choice_that_the_addon_cannot_know_stays_silent(self):
        for before, choice in itertools.product(
            ("automatic", "in sync", "corrected", "unbound"),
            ("embedded", "off", "other language", "same language"),
        ):
            with self.subTest(before=before, choice=choice):
                k = self.play()
                self.truth = lambda start, before=before: (
                    1200 if before == "corrected" else 0
                )
                self.load_subtitles(tag="en")
                self.run_for(60)
                if before != "automatic":
                    index = self.pick("English")
                    if before == "unbound":
                        k.files[index].write_bytes(b"other")
                    self.run_for(10 if before == "unbound" else 60)
                self.logs.clear()
                self.feedback.reset_mock()
                if choice == "embedded":
                    k.sub = 0
                elif choice == "off":
                    k.enabled = False
                elif before == "unbound" and choice == "same language":
                    continue  # nothing tells this from the unbound one
                else:
                    label = "English" if choice == "same language" else "Polish"
                    raw = self.raw.replace(b"Line", b"Foreign")
                    self.pick(label, raw=raw, known=False)
                active, events = k.sub, len(k.events)
                self.run_for(300)
                self.assertFalse(self.views())
                self.assertEqual((k.sub, len(k.events)), (active, events))
                self.assertIn("failure viewer-choice file", self.lines("failure"))
                self.check_log()

    def test_foreign_file_during_a_sample_is_never_overridden(self):
        k = self.play()
        self.load_subtitles(tag="en")
        self.truth = lambda start: 3200
        index = self.pick("English")
        raw = self.raw.replace(b"Line", b"Foreign")

        def act():
            if self.film.starts and k.turns[-1].alive:
                k.watch = None
                self.assertEqual(self.pick("English", raw=raw, known=False), index)

        k.watch = act
        self.run_for(200)
        self.assertIsNone(k.watch)
        self.assertEqual((k.sub, k.speed), (index, 1))
        self.assertFalse(self.actions())
        self.assertFalse(self.views())
        self.check()

    def test_other_subtitles_are_no_new_start_for_the_speed_test(self):
        k = self.play(19, 6171, cues=2280)
        self.film.tests = [1.4] * 3
        k.cache, k.fill = 10, 0
        self.load_subtitles()
        self.run_until(lambda: self.film.levels and not k.turns[-1].alive)
        first = self.playback.session
        self.load_subtitles()
        self.run_for(6)
        self.assertNotIn(self.playback.session, (first, None))
        self.assertTrue(self.playback.session.urgent)
        self.assertEqual(self.film.levels, [10])
        # A seek is one, also when no session was there to see it.
        self.playback.leave("new subtitles")
        self.seek(900)
        self.load_subtitles()
        self.run_until(lambda: len(self.film.levels) > 1)
        self.assertEqual(self.film.levels, [10, 10])

    def test_every_film_ends_with_one_clear_state(self):
        rows = covering_rows(
            {
                "container": ("mkv", "mp4", "webm"),
                "index": (True, False),
                "channels": ("2", "6"),
                "mbit": (3, 19),
                "tag": ("pl", "en", "de"),
                "format": ("srt", "ass", "vtt"),
                "server": (None, "working", "server-unreachable", "pairing-again"),
                "allow_cloud": (True, False),
                "cloud_fallback": (True, False),
                "manual": (True, False),
                # What the subtitles need, None: they belong to another film.
                "need": (0, 1200, 3200, None),
            }
        )
        self.assertLess(len(rows), 60)
        # Rows whose other values must not matter.
        rows += [{**row, "format": "utf-16"} for row in rows[:8]]
        rows += [{**row, "need": "off"} for row in rows[:8]]
        no_index = load("guide").read_index
        shown = {0: "in_sync", 1200: "show", 3200: "moved"}
        for row in rows:
            with self.subTest(**row):
                need, server = row["need"], row["server"]
                k = self.play(row["mbit"], 3000, cues=1100)
                url = k.url.replace("mkv", row["container"])
                k.url = k.props["os_com:last_loaded_subtitle_for"] = url
                k.props["magic_subsync.audio_only"] = ""
                k.labels["VideoPlayer.AudioChannels"] = row["channels"]
                switches = {n: row[n] for n in ("allow_cloud", "cloud_fallback")}
                self.pair_only(bool(server), **switches)
                self.truth = lambda start, need=need: None if need == "off" else need
                if server and server != "working":
                    self.lan.request.side_effect = self.service.status.Failure(
                        server, "connect"
                    )
                self.align.budget.available = Mock(return_value=True)
                self.align.request = lambda rate, pcm, cut, active, reserve: (
                    None if (delta := self.fit(cut)) is None else result(delta)
                )
                indexed = row["container"] == "mkv" and row["index"]
                starts = [a for a, _ in self.align.timings(self.raw)]
                if need is None:
                    rng = random.Random(1)
                    starts = sorted(rng.randrange(3000000) for _ in starts)
                read = self.read_index.side_effect
                if row["container"] != "mkv":
                    read = no_index
                times = [a + (need or 0) for a in starts] if need != "off" else starts
                self.index_times.return_value = [times] if indexed else []
                if need == "off":

                    def turn_off(k=k):
                        if k.turns:
                            k.enabled = False

                    k.watch = turn_off
                raw = self.raw.decode().encode("utf-16")
                broken = row["format"] == "utf-16"
                kind = "srt" if broken else row["format"]
                with patch.object(
                    self.service.guide, "read_index", Mock(side_effect=read)
                ):
                    self.load_subtitles(
                        kind,
                        row["tag"],
                        manual=row["manual"],
                        raw=raw if broken else None,
                    )
                    self.run_for(400)

                failed = [server] if server not in (None, "working") else []
                failed = [f"reason_{reason.replace('-', '_')}" for reason in failed]
                if broken:
                    expected = [("reason_unsupported", self.NOT_FILE)]
                elif need == "off":
                    expected = []
                elif need is None:
                    expected = [(*(failed or ["reason_no_match"]), self.KEEPS)]
                    if len(self.lines("no reliable match")) > 3:
                        expected.append(self.HINT)
                else:
                    # The message is true after the success, and promises a badge.
                    expected = [(shown[need],)]
                    expected += [(reason, self.TIMING) for reason in failed]
                    if failed and not indexed:
                        expected.append(("in_sync",))
                views = self.views()
                self.assertEqual(
                    [v[: 1 if v[0] == "moved" else 2] for v in views], expected
                )
                for view in views:
                    if view[0] == "moved":
                        self.assertAlmostEqual(view[1], 3200, delta=20)
                self.assertEqual(k.speed, 1)
                self.assertTrue(
                    self.lines(f"film {row['mbit'] * 3000e6 / 8 / 2**20:.0f} MiB")
                    or self.lines("film ? MiB"),
                    self.lines("film"),
                )
                self.assertEqual(len(self.lines("film")), 1)
                self.assertIn(
                    f"{row['container']} audio ? {row['channels']} ?",
                    self.lines("film")[0],
                )
                self.check_log()
                self.check()

    def check_log(self):
        """Every line has a known form, without addresses, names or subtitle text."""
        known = "|".join((*LOG_LINES.values(), *OTHER_LINES))
        for line in self.logs:
            self.assertRegex(line, f"^OS-AUTO: (?:{known})$")
        text = " ".join(self.logs).casefold()
        for secret in (
            "://",
            "example",
            "synthetic",
            "os_auto",
            "tempsub",
            "audio_sync",
        ):
            self.assertNotIn(secret, text)
        self.assertNotRegex(text, r"\d+\.\d+\.\d+\.\d+|\bline\b")

    # One scenario or more for each row of status.PATHS. Each one changes a new film
    # with a paired server and returns the messages to expect.

    def refuse_copies(self, k):
        rpc = k.rpc
        k.rpc = lambda raw: "{}" if "AddSubtitle" in raw else rpc(raw)

    def path_a1(self, k):
        k.url = k.props["os_com:last_loaded_subtitle_for"] = "/storage/film.mkv"
        yield [("reason_source_refused", self.NOT_FILM)]

    def path_a2(self, k):
        self.load_subtitles("sub")
        yield [("reason_unsupported", self.NOT_FILE)]

    def path_a2_large(self, k):
        self.load_subtitles(raw=self.raw + b"\n" * 2**21)
        yield [("reason_unsupported", self.NOT_FILE)]

    def path_a3(self, k):
        self.load_subtitles()
        k.subs.pop()
        k.sub = 0
        yield [("reason_not_loaded", self.NOT_FILE)]

    def path_a4(self, k):
        """The recovery begins with unsuitable readings, and Kodi refuses the copy."""
        self.load_subtitles()
        self.service.xbmcvfs.listdir = lambda path: ([], [])
        self.refuse_copies(k)
        k.speed, k.audio = 0, -1
        self.run_for(3)
        k.speed, k.audio = 1, 2
        yield [("reason_not_loaded", self.NOT_FILE)]

    def path_a5(self, k):
        """The viewer pauses for longer than the recovery had time in 0.4.2."""
        self.load_subtitles()
        self.service.xbmcvfs.listdir = lambda path: ([], [])
        self.refuse_copies(k)
        k.speed = 0
        self.run_for(40)
        k.speed = 1
        yield [("reason_not_loaded", self.NOT_FILE)]

    def path_a6(self, k):
        """The recovery is disturbed while it waits."""
        self.load_subtitles()
        self.service.xbmcvfs.listdir = lambda path: ([], [])
        self.refuse_copies(k)
        self.run_for(1.5)
        self.seek(400)
        self.run_for(1)
        k.audio = 1
        yield [("reason_not_loaded", self.NOT_FILE)]

    def path_a7(self, k):
        k.delay = "0.250 s"
        yield []

    def path_b1(self, k):
        self.load_subtitles(raw=b"{100}{200}Line\n" * 50)
        yield [("reason_unsupported", self.NOT_FILE)]

    def path_b2(self, k):
        """The track is lost after a correction, and the repair fails."""
        self.run_for(40)
        self.assertEqual(self.views(), [("show",)])
        self.refuse_copies(k)
        k.files[2].write_bytes(b"")
        k.files[2] = Path(self.service.temp) / "missing"
        k.settle(-1)
        yield [("show",), ("reason_not_loaded", self.NOT_FILE)]

    def path_b4(self, k):
        """The same, first seen while a sample is read."""
        self.refuse_copies(k)

        def lose():
            if k.paused and 1 not in k.files:
                k.files[1] = Path(self.service.temp) / "missing"
                k.settle(-1)

        k.watch = lose
        yield [("reason_not_loaded", self.NOT_FILE)]

    def path_b5(self, k):
        self.run_for(40)
        k.subs[1] = {**k.subs[1], "name": "Other"}
        k.audio = 1
        yield [("show",), ("reason_internal", self.FINAL_TIMING)]

    def path_b6(self, k):
        self.refuse_copies(k)
        yield [
            ("reason_not_switched", self.KEEPS),
            ("reason_not_loaded", self.NOT_FILE),
        ]

    def path_b7(self, k):
        """Kodi selects each copy and then cannot open it."""

        def lose():
            if k.active > 1:
                k.settle(-1)

        k.after_select = k.after_add = lose
        add = k.rpc

        def rpc(raw):
            reply = add(raw)
            if "AddSubtitle" in raw:
                k.files[len(k.subs) - 1] = Path(self.service.temp) / "missing"
                k.sub = len(k.subs) - 1
            return reply

        k.rpc = rpc
        yield [("reason_not_switched", self.KEEPS)]

    def path_c1(self, k):
        k.props["magic_subsync.audio_only"] = ""
        starts = [a for a, _ in self.align.timings(self.raw)]
        self.index_times.return_value = [[a + 1200 for a in starts]]
        self.truth = lambda start: None
        self.refuse_copies(k)
        yield [("reason_not_switched", self.KEEPS)]

    def path_c2(self, k):
        fail = self.service.status.Failure
        for reason, outlook in (
            ("source-refused", self.NOT_FILM),
            ("reader-unsupported", self.NOT_FILM),
            ("program-missing", self.NOT_FILM),
            ("too-heavy", self.KEEPS),
            ("device-slow", self.KEEPS),
            ("connection-lost", self.KEEPS),
            ("internal", self.KEEPS),
        ):
            for mbit in (5, 45):  # in a hold and in the background
                k = self.play(mbit, 6171)
                self.audio_reader.sample = Mock(side_effect=fail(reason, "open"))
                yield [(self.service.status.REASONS[reason].text, outlook)]
                # Two in a row in the background, or one proof.
                self.assertEqual(len(k.paused), int(mbit == 5))

    def path_c3(self, k):
        for reason in ("server-unreachable", "server-error", "pairing-again"):
            for need, outlook in ((None, self.KEEPS), (1200, self.TIMING)):
                self.play()
                failure = self.service.status.Failure(reason, "connect")
                self.lan.request.side_effect = failure
                self.truth = lambda start, need=need: need
                message = "reason_" + reason.replace("-", "_"), outlook
                success = [("show",)], [("in_sync",)]
                yield [*success[0], message, *success[1]] if need else [message]

    def path_c4(self, k):
        for need, outlook in ((None, self.KEEPS), (1200, self.TIMING)):
            self.play()
            self.pair_only(False, allow_cloud=True)
            self.align.budget.available = Mock(return_value=False)
            self.truth = lambda start, need=need: need
            with patch.object(self.service, "cloud_spent", lambda reserve: True):
                message = "reason_cloud_limit", outlook
                yield [("show",), message, ("in_sync",)] if need else [message]

    def path_c5(self, k):
        # Too low from the start, a reading that is always given up, and buffering.
        for case in ("low", "drops", "buffers"):
            k = self.play(45, 6171)
            k.fill = 0
            if case == "low":
                k.cache = 5
            elif case == "drops":

                def drop(k=k):
                    k.cache = 5 if k.turns and k.turns[-1].alive else 90

                k.watch = drop
            else:
                self.service.xbmc.getCondVisibility = lambda key: True
            yield [("reason_too_heavy", self.KEEPS)]
            self.assertGreater(k.clock, self.service.CACHE_TIME)
            self.service.xbmc.getCondVisibility = lambda key: False

    def path_c6(self, k):
        k = self.play(45, 6171)
        self.film.stuck = True
        yield [("reason_internal", self.KEEPS)]
        self.film.stuck = False
        k.advance(2)
        self.play()
        self.pair_only(False)
        self.align.local_fit.side_effect = lambda *a: self.k.sleep(300)
        yield [("reason_analysis_slow", self.KEEPS)]

    def path_c7(self, k):
        self.run_for(40)
        k.path.rename(k.path.with_name("elsewhere"))
        yield [("show",)]
        k.files[2] = Path(self.service.temp) / "missing"
        k.settle(-1)
        yield [("show",), ("reason_not_loaded", self.NOT_FILE)]
        k.path.with_name("elsewhere").rename(k.path)

    def path_c8(self, k):
        self.play(starts=[i * 9000 for i in range(180)])
        yield [("reason_no_match", self.KEEPS)]
        self.assertFalse(self.film.starts)
        self.assertFalse(self.k.paused)

    def path_c9(self, k):
        def broken(session, state):
            raise OSError(k.url)

        with patch.object(self.service.Session, "tick", broken):
            k.watch = lambda: setattr(k, "abort", k.clock > 40)
            with patch.object(self.service, "Playback", lambda: self.playback):
                self.service.run()
        k.watch, k.abort = None, False
        self.assertGreater(len(self.lines("error OSError")), 3)
        # The error was temporary.
        yield [("reason_internal", self.KEEPS), ("show",)]
        self.assertFalse(k.paused)

    def path_c10(self, k):
        rpc = k.rpc
        k.rpc = lambda raw: "{}" if '"play": true' in raw else rpc(raw)
        yield [("reason_not_resumed", self.TIMING)]
        self.assertEqual(k.speed, 0)
        # The viewer presses Play.
        k.rpc, k.speed = rpc, 1
        self.service.player.onPlayBackResumed()
        self.run_for(2)
        self.assertFalse(self.playback.session.holding)
        self.assertFalse(self.playback.access.may_hold("other"))
        self.assertEqual(self.views()[1:], [("show",)])

    def replay(self, kind="srt", url=None):
        """Download subtitles, stop the film and play it again without their track."""
        k = self.play()
        k.url = k.props["os_com:last_loaded_subtitle_for"] = url or k.url
        self.load_subtitles(kind)
        self.run_for(40)
        k.playing = False
        self.service.player.onPlayBackStopped()
        self.run_for(1)
        self.logs.clear()
        self.feedback.reset_mock()
        self.leftover_track = k.subs[1]
        k.subs, k.files = k.subs[:1], {}
        k.playing, k.position, k.sub = True, 0, 0
        self.service.player.onPlayBackStarted()
        return k

    def assert_silent(self):
        self.assertEqual(self.views(), [])
        self.assertFalse(self.lines("failure"))
        self.assertFalse(self.k.paused[1:])

    def test_replay_does_not_judge_the_leftover_download(self):
        lost = [("reason_not_loaded", self.NOT_FILE)]
        for case in ("embedded", "nothing", "off", "deleted", "crash"):
            with self.subTest(case=case):
                k = self.replay()
                k.sub = -1 if case == "nothing" else 0
                k.enabled = case != "off"
                self.run_for(1)
                if case == "deleted":
                    k.path.unlink()
                elif case == "crash":
                    for _ in range(4):
                        self.playback.crashed()
                self.run_for(60)
                self.assert_silent()
                self.assertEqual(
                    self.lines("not attached"), ["not attached earlier playback"]
                )
                # The same name again is a new download.
                k.enabled = True
                k.path.write_bytes(self.raw)
                self.run_for(40)
                self.assertEqual(self.views(), lost)

    def test_replay_does_not_judge_an_unusable_leftover(self):
        """An unsupported type, or a film whose address the addon cannot read."""
        for kind, url, reason, outlook in (
            ("sub", None, "unsupported", self.NOT_FILE),
            ("srt", "/storage/film.mkv", "source_refused", self.NOT_FILM),
        ):
            for again in ("listed", "written"):
                with self.subTest(kind=kind, again=again):
                    k = self.replay(kind, url)
                    self.run_for(60)
                    self.assert_silent()
                    if again == "written":
                        k.path.write_bytes(self.raw)
                    else:
                        k.subs.append(self.leftover_track)
                        k.sub = 1
                    self.run_for(2)
                    self.assertEqual(self.views(), [("reason_" + reason, outlook)])

    def test_replay_follows_the_leftover_when_kodi_lists_it(self):
        for opens in (True, False):
            with self.subTest(opens=opens):
                k = self.replay()
                self.run_for(40)
                self.assert_silent()
                if not opens:
                    k.files[1] = Path(self.service.temp) / "missing"
                    self.refuse_copies(k)
                k.subs.append(self.leftover_track)
                k.sub = 1
                self.run_for(60)
                lost = ("reason_not_loaded", self.NOT_FILE)
                self.assertEqual(self.views(), [("show",) if opens else lost])
                self.assertEqual(bool(self.lines("recovery copy")), not opens)

    def test_download_before_the_first_look_at_a_new_playback_is_judged(self):
        k = self.replay()
        k.path.write_bytes(self.raw)
        self.run_for(40)
        self.assertEqual(self.views(), [("reason_not_loaded", self.NOT_FILE)])

    def empty_download(self, content=b""):
        """The provider names a new download, and Kodi cannot load an empty one."""
        k = self.play()
        k.subs, k.sub = k.subs[:1], 0
        k.path = k.path.with_name("os_auto_90.pl.srt")
        k.props["os_com:last_loaded_subtitle"] = str(k.path)
        if content is None:
            k.path.unlink(missing_ok=True)
        else:
            k.path.write_bytes(content)
        return k

    def test_download_that_stays_empty_is_reported_once(self):
        lost = [("reason_not_loaded", self.NOT_FILE)]
        for content in (b"", None):  # None: not even a file
            for action in (None, "pause", "off", "delay"):
                with self.subTest(content=content, action=action):
                    k = self.empty_download(content)
                    self.run_for(20)
                    self.assertEqual(self.views(), [])
                    self.assertFalse(self.lines("failure"))
                    if action:
                        self.interrupt(action)
                    self.run_for(200)
                    if action == "pause":
                        self.assertEqual(self.views(), [])
                        k.speed = 1
                        self.run_for(40)
                    told = action in (None, "pause")
                    self.assertEqual(self.views(), lost * told)
                    if told:
                        self.assertEqual(
                            self.lines("not attached"),
                            ["not attached waiting", "not attached empty file"],
                        )
                        self.assertEqual(
                            self.lines("failure"), ["failure not-loaded file"]
                        )
                    self.check_log()

    def test_download_that_is_filled_after_a_moment(self):
        for content in (b"", None):
            with self.subTest(content=content):
                k = self.empty_download(content)
                self.run_for(4)
                k.path.write_bytes(self.raw)
                track = {"index": 1, "name": "os_auto_90 (External)", "language": "pl"}
                k.subs.append(track)
                k.sub = 1
                self.run_for(60)
                self.assertEqual(self.views(), [("show",)])
                self.assertFalse(self.lines("failure"))

    def test_empty_download_after_another_one(self):
        """The older session ends, as for every new download, with one message."""
        k = self.play()
        self.run_for(40)
        k.path = k.path.with_name("os_auto_91.pl.srt")
        k.path.write_bytes(b"")
        k.props["os_com:last_loaded_subtitle"] = str(k.path)
        self.run_for(90)
        self.assertEqual(
            self.views(), [("show",), ("reason_not_loaded", self.NOT_FILE)]
        )
        self.assertEqual(self.lines("session ended"), ["session ended new subtitles"])

    def test_empty_leftover_is_not_judged(self):
        for content in (b"", None):
            with self.subTest(content=content):
                k = self.empty_download(content)
                self.run_for(5)
                k.playing = False
                self.service.player.onPlayBackStopped()
                self.run_for(1)
                k.playing, k.position = True, 0
                self.service.player.onPlayBackStarted()
                self.run_for(100)
                self.assert_silent()

    def test_film_without_a_soundtrack_is_reported(self):
        k = self.play()
        k.audio = -1
        self.run_for(20)
        self.assertEqual(self.views(), [])
        self.run_for(20)
        self.assertEqual(self.views(), [("reason_no_match", self.KEEPS)])
        self.assertEqual(self.lines("not attached"), ["not attached no soundtrack"])
        k.audio = 2
        self.run_for(300)
        self.assertEqual(self.views()[1:], [("show",)])

    def test_every_path_reaches_the_viewer(self):
        found = set()
        times = {"A5": 100, "B6": 400, "C2": 400, "C5": 400, "C6": 700}
        for name in sorted(name for name in dir(self) if name.startswith("path_")):
            row = name.split("_")[1].upper()
            with self.subTest(path=name):
                told = set()
                for expected in getattr(self, name)(self.play()):
                    self.run_for(times.get(row, 60))
                    self.assertEqual(self.views(), expected, self.logs)
                    told |= {view[0] for view in expected if len(view) == 2}
                    self.check_log()
                    found.add(row)
                status = self.service.status
                texts = {status.REASONS[reason].text for reason in status.PATHS[row]}
                self.assertLessEqual(told, texts)
                if row not in ("B7", "A7"):
                    self.assertEqual(told, texts - {None})
        self.play()
        self.assertEqual(found, set(self.service.status.PATHS))

    def wait_for_second(self, mbit=45, speed=9.5, before=(), server=True):
        """Play until a shift of 3.2 s waits for its second sample in the background.

        before: what the samples until then find. server: False: the cloud analyzes.
        """
        k = self.play(mbit, 6171, speed, cues=2280)
        if not server:
            self.pair_only(False, allow_cloud=True)
            self.align.budget.available = Mock(return_value=True)
            self.align.request = lambda rate, pcm, cut, active, reserve: result(
                self.fit(cut)
            )
        found = list(before)
        self.truth = lambda start: (
            found[len(self.film.starts) - 1]
            if len(self.film.starts) <= len(found)
            else 3200
        )
        self.run_until(lambda: self.lines("confirm waiting"))
        self.assertTrue(self.playback.session.pending)
        self.assertFalse(self.messages())
        return k

    def new_file(self, raw=None, kind="srt", *, listed=True, opens=True):
        """The viewer takes another download while the old track is still selected."""
        k = self.k
        k.path = k.path.with_name(f"os_auto_{len(k.subs) + 700}.pl.{kind}")
        k.path.write_bytes(raw or self.raw + b"\n")
        k.props["os_com:last_loaded_subtitle"] = str(k.path)
        if listed:
            index = len(k.subs)
            name = k.path.name.split(".")[0] + " (External)"
            k.subs.append({"index": index, "name": name, "language": "pl"})
            if not opens:
                k.files[index] = Path(self.service.temp) / "missing"
                self.refuse_copies(k)
            k.sub = index

    def waiting_failures(self):
        """Yield (row, expected messages) after each failure during a wait."""
        fail = self.service.status.Failure
        lost = [("reason_not_loaded", self.NOT_FILE)]
        unusable = [("reason_unsupported", self.NOT_FILE)]
        switches = [("reason_not_switched", self.KEEPS), *lost]
        k = self.wait_for_second()
        k.url = k.props["os_com:last_loaded_subtitle_for"] = "/storage/film.mkv"
        yield "A1", [("reason_source_refused", self.NOT_FILM)]
        for raw in (None, self.raw + b"\n" * 2**21):
            k = self.wait_for_second()
            self.new_file(raw, "srt" if raw else "sub", listed=False)
            yield "A2", unusable
        k = self.wait_for_second()
        self.new_file(listed=False)
        yield "A3", lost
        for row in ("A4", "A5", "A6"):
            k = self.wait_for_second()
            self.new_file(opens=False)
            if row == "A4":
                k.speed, k.audio = 0, -1
                self.run_for(3)
                k.speed, k.audio = 1, 2
            elif row == "A5":
                k.speed = 0
                self.run_for(40)
                k.speed = 1
            else:
                self.run_for(1.5)
                self.seek(400)
                self.run_for(1)
                k.audio = 1
            yield row, lost
        k = self.wait_for_second()
        k.delay = "0.250 s"
        yield "A7", []
        k = self.wait_for_second()
        self.new_file(b"{100}{200}Line\n" * 50)
        yield "B1", unusable
        for row in ("B2", "B4"):  # between two samples, and while one is read
            k = self.wait_for_second()
            self.refuse_copies(k)

            def lose(k=k, reading=row == "B4"):
                if 1 not in k.files and k.turns[-1].alive == reading:
                    k.files[1] = Path(self.service.temp) / "missing"
                    k.settle(-1)

            k.watch = lose
            yield row, lost
        k = self.wait_for_second(before=[400])
        k.subs[1] = {**k.subs[1], "name": "Other"}
        k.audio = 1
        yield "B5", [("reason_internal", self.FINAL_TIMING)]
        k = self.wait_for_second()
        self.refuse_copies(k)
        yield "B6", switches
        k = self.wait_for_second()
        next(self.path_b7(k))
        yield "B7", switches
        # The index can be read only after the wait, and then Kodi takes no copy.
        self.lose_index(1)
        with patch.object(self.service, "INDEX_PAUSES", (100,)):
            k = self.play(45, 6171, cues=2280)
            k.props["magic_subsync.audio_only"] = ""
            starts = [a + 1200 for a, _ in self.align.timings(self.raw)]
            self.index_times.return_value = [starts]
            self.truth = lambda start: 3200 if len(self.film.starts) == 1 else None
            self.run_until(lambda: self.lines("confirm waiting"))
            self.refuse_copies(k)
            yield "C1", switches[:1]
        self.index_times.return_value = []
        for reason, outlook in (
            ("source-refused", self.NOT_FILM),
            ("reader-unsupported", self.NOT_FILM),
            ("too-heavy", self.KEEPS),
            ("connection-lost", self.KEEPS),
            ("internal", self.KEEPS),
        ):
            self.wait_for_second()
            self.audio_reader.sample = Mock(side_effect=fail(reason, "open"))
            yield "C2", [("reason_" + reason.replace("-", "_"), outlook)]
        for reason in ("server-unreachable", "server-error", "pairing-again"):
            for need, outlook, *hint in (
                (None, self.KEEPS, self.HINT),
                (3200, self.TIMING),
            ):
                self.wait_for_second()
                self.lan.request.side_effect = fail(reason, "connect")
                self.truth = lambda start, need=need: need
                yield "C3", [("reason_" + reason.replace("-", "_"), outlook), *hint]
        self.wait_for_second(server=False)
        self.align.budget.available = Mock(return_value=False)
        self.truth = lambda start: None
        with patch.object(self.service, "cloud_spent", lambda reserve: True):
            yield "C4", [("reason_cloud_limit", self.KEEPS), self.HINT]
        k = self.wait_for_second()
        k.fill, k.cache = 0, 5
        yield "C5", [("reason_too_heavy", self.KEEPS)]
        self.wait_for_second()
        self.film.stuck = True
        yield "C6", [("reason_internal", self.KEEPS)]
        self.film.stuck = False
        self.k.advance(2)
        self.wait_for_second()
        self.answer = 200
        yield "C6", [("reason_analysis_slow", self.KEEPS)]
        k = self.wait_for_second()
        k.path.rename(k.path.with_name("elsewhere"))
        k.files[1] = Path(self.service.temp) / "missing"
        k.settle(-1)
        yield "C7", lost
        k.path.with_name("elsewhere").rename(k.path)
        self.wait_for_second()
        sparse = b"".join(
            b"%d\n%s --> %s\nLine\n\n"
            % (i, self.align.stamp(i * 9000), self.align.stamp(i * 9000 + 1200))
            for i in range(1, 600)
        )
        self.new_file(sparse)
        yield "C8", [("reason_no_match", self.KEEPS)]
        self.wait_for_second()
        with patch.object(self.service.Session, "tick", side_effect=OSError):
            for _ in range(4):
                with self.assertRaises(OSError):
                    self.playback.tick()
                self.playback.crashed()
        yield "C9", [("reason_internal", self.KEEPS)]
        # Too slow for a second sample in the same hold.
        k = self.play(19, 6171, 7.5, cues=2280)
        self.truth = lambda start: 3200
        rpc = k.rpc
        k.rpc = lambda raw: "{}" if '"play": true' in raw else rpc(raw)
        yield "C10", [("reason_not_resumed", self.KEEPS)]
        self.assertTrue(self.playback.session.pending)
        # The viewer comes back late. The measurement is still good.
        k.rpc, k.speed = rpc, 1
        self.service.player.onPlayBackResumed()
        self.run_until(lambda: self.lines("confirm agreed"))
        self.assertEqual(self.lines("confirm"), ["confirm waiting", "confirm agreed"])

    def test_every_failure_while_a_measurement_waits(self):
        """No failure stays silent because of a second sample that cannot come."""
        found = set()
        times = {"A5": 100, "B6": 900, "B7": 900, "C1": 900, "C2": 900, "C3": 600}
        times.update({"C4": 600, "C5": 400, "C6": 2500, "C7": 200, "C10": 200})
        for row, expected in self.waiting_failures():
            with self.subTest(row=row, expected=expected):
                found.add(row)
                # A permanent reason counts at once.
                at_once = expected and expected[0][1] == self.NOT_FILM
                self.run_for(30 if at_once else times.get(row, 90))
                self.assertEqual(self.messages(), expected, self.logs)
                self.assertIsNone(self.playback.film.owed)
                self.check_log()
                if row in ("A2", "A3", "B1"):
                    # The session of the older file says nothing about the new one.
                    self.assertEqual(
                        [x for x in self.lines("session ended") if "unsup" not in x],
                        ["session ended new subtitles"],
                    )
                    self.assertEqual(len(self.lines("failure")), 1)
                    self.assertFalse(self.lines("download deleted"))
        self.assertEqual(found, set(self.service.status.PATHS))
        self.play()

    def test_wait_survives_a_pause_errors_and_a_long_job(self):
        """None of them ends the confirmation of a large change for good."""
        k = self.wait_for_second()
        session = self.playback.session
        self.playback.report(self.service.status.Failure("server-error", "reply"))
        k.speed = 0
        self.run_for(600)
        self.assertTrue(session.pending)
        self.assertFalse(self.messages())
        with patch.object(self.service.Session, "tick", side_effect=OSError):
            for _ in range(3):
                with self.assertRaises(OSError):
                    self.playback.tick()
                self.playback.crashed()
        self.assertIsNone(session.pending)
        told = [("reason_server_error", self.KEEPS)]
        self.assertEqual(self.views(), told)
        # The errors have ended. A new wait lasts, also over one long job in vain.
        k.speed = 1
        self.truth = lambda start: 5200
        self.run_until(lambda: session.pending)
        self.playback.report(self.service.status.Failure("pairing-again", "reply"))
        self.answer = 200
        self.run_until(lambda: self.lines("sample failed comparing deadline"))
        self.assertTrue(session.pending)
        self.assertEqual(self.views(), told)
        self.lan.request.side_effect = self.service.status.Failure(
            "pairing-again", "reply"
        )
        self.run_until(lambda: session.points)
        self.run_for(5)
        told += [("moved", 5200), ("reason_pairing_again", self.TIMING)]
        self.assertEqual(self.views(), told)

    def test_message_about_the_server_ends_when_it_answers(self):
        """The first sample finds no server. The second one, which confirms, does."""
        for reason, later in (
            ("server-unreachable", 3200),
            ("server-error", 3200),
            ("pairing-again", 3200),
            # The server works, but finds no match at the second place.
            ("server-unreachable", None),
        ):
            with self.subTest(reason=reason, later=later):
                self.play()
                self.truth = lambda start, later=later: (
                    later if len(self.film.starts) == 2 else 3200
                )
                failure = self.service.status.Failure(reason, "connect")

                def server(*args, failure=failure):
                    if len(self.film.starts) == 1:
                        raise failure
                    return self.server(*args)

                self.lan.request.side_effect = server
                self.run_for(200)
                self.assertIn(f"failure {reason} file", self.lines("failure"))
                self.assertEqual(self.views(), [("moved", 3200)])
                # The viewer has read nothing about it, so the holds go on.
                count = len(self.k.paused)
                self.seek(1000)
                self.run_for(30)
                self.assertEqual(len(self.k.paused), count + 1)
                self.check()

    def test_message_that_was_shown_ends_the_pauses_for_good(self):
        """Also when the server answers later. And another reason keeps its own ban."""
        for case in ("shown", "other reason"):
            with self.subTest(case=case):
                self.play()
                unreachable = self.service.status.Failure(
                    "server-unreachable", "connect"
                )

                def server(*args, failure=unreachable):
                    if len(self.film.starts) == 1:
                        raise failure
                    return self.server(*args)

                self.lan.request.side_effect = server
                if case == "shown":
                    self.run_for(100)
                    self.assertEqual(len(self.messages()), 1)
                else:
                    self.truth = lambda start: 3200
                    self.run_until(lambda: self.lines("confirm waiting"))
                    self.playback.access.ban(self.playback.session.file, "late")
                    self.run_for(100)
                    self.assertFalse(self.messages())
                self.assertTrue(self.playback.session.points)
                count = len(self.k.paused)
                self.seek(1000)
                self.run_for(30)
                self.assertEqual(len(self.k.paused), count)
                self.assertIn("hold skipped after a failure", self.lines("hold"))
                self.check()

    def test_download_that_disappears_while_nothing_is_selected(self):
        """Its track closes after a correction, or it goes before a session starts."""
        k = self.play()
        self.run_for(40)
        self.refuse_copies(k)
        k.files[2] = Path(self.service.temp) / "missing"
        k.settle(-1)
        k.path.rename(k.path.with_name("elsewhere"))
        self.run_for(60)
        lost = ("reason_not_loaded", self.NOT_FILE)
        self.assertEqual(self.views(), [("show",), lost])
        self.assertEqual(self.lines("failure"), ["failure not-loaded file"])
        k.path.with_name("elsewhere").rename(k.path)
        # A choice of the viewer stays silent.
        for action in ("off", "track", "delay"):
            with self.subTest(action=action):
                k = self.wait_for_second()
                self.interrupt(action)
                k.path.rename(k.path.with_name("elsewhere"))
                self.run_for(200)
                self.assertFalse(self.messages())
                self.assertIn("session ended viewer-choice", self.lines("session"))
                k.path.with_name("elsewhere").rename(k.path)
        k = self.play()
        k.subs.pop()
        k.sub = 0
        self.run_for(5)
        k.path.rename(k.path.with_name("elsewhere"))
        self.run_for(60)
        self.assertEqual(self.views(), [lost])
        k.path.with_name("elsewhere").rename(k.path)
        self.play()

    def test_session_goes_on_without_its_deleted_file(self):
        for manual, moment in itertools.product(
            (False, True),
            ("in the film", "hold", "switch", "failed switch", "soundtrack"),
        ):
            with self.subTest(manual=manual, moment=moment):
                k = self.play(5, 3000, cues=1100)
                self.truth = lambda start: 1200 if start < 600 else 3000
                self.load_subtitles(manual=manual)

                def delete(k=k, moment=moment):
                    if k.path.exists():
                        k.path.unlink()
                        if moment == "failed switch":
                            self.seek(k.position + 100)

                if moment == "hold":
                    k.watch = lambda k=k, delete=delete: k.speed or delete()
                elif "switch" in moment:
                    k.after_add = delete
                else:
                    self.run_for(60)
                    self.assertEqual(self.views(), [("show",)])
                    delete()
                    if moment == "soundtrack":
                        k.audio = 1
                session = self.run_for(900)
                self.assertFalse(k.path.exists())
                self.assertEqual(self.lines("download"), ["download deleted"])
                self.assertFalse(self.lines("session ended"))
                self.assertEqual([v for _, v in session.anchors], [1200, 3000])
                self.assert_times(session)
                self.assertFalse(self.messages())
                self.assertFalse(self.lines("failure"))
                self.check_log()
                # A lasting error is still reported.
                with patch.object(self.service.Session, "tick", side_effect=OSError):
                    for _ in range(3):
                        with self.assertRaises(OSError):
                            self.playback.tick()
                        self.playback.crashed()
                self.assertEqual(self.messages(), [("reason_internal", self.TIMING)])
        self.play()

    def test_what_ends_a_session_without_its_file(self):
        for action in ("off", "track", "delay", "written again", "new download"):
            with self.subTest(action=action):
                k = self.play(5, 3000, cues=1100)
                self.load_subtitles(manual=action == "written again")
                self.run_for(60)
                first = self.playback.session
                k.path.unlink()
                self.run_for(60)
                self.assertIs(self.playback.session, first)
                if action == "written again":
                    k.path.write_bytes(self.raw)
                    k.sub = 1
                elif action == "new download":
                    self.raw += b"\n"
                    self.new_file(self.raw)
                else:
                    self.interrupt(action)
                session = self.run_for(60)
                self.assertFalse(self.messages())
                if action in ("off", "track", "delay"):
                    ended = "viewer-choice"
                    self.assertEqual(session.disabled, ended)
                else:
                    ended = "new subtitles"
                    self.assertIsNot(session, first)
                    self.assertEqual(session.anchors, [(0, 1200)])
                    self.assert_times(session)
                ended = "session ended " + ended
                self.assertEqual(self.lines("session ended"), [ended])
        self.play()

    def test_three_misses_after_another_soundtrack_matched(self):
        """Matches at ratio 1 that drift, then a soundtrack without any match."""
        self.play(5, 3000, cues=1100)
        self.truth = lambda start: 1200 + len(self.film.starts) * 300
        session = self.run_until(lambda: len(self.lines("matched")) == 3)
        self.assertFalse(self.messages())
        self.truth = lambda start: None
        self.k.audio = 1
        self.run_until(lambda: len(self.lines("no reliable match")) == 2)
        self.assertFalse(self.messages())
        self.run_until(lambda: len(self.lines("no reliable match")) == 3)
        shown = [("reason_no_match", self.KEEPS)]
        self.assertEqual(self.messages(), shown)
        # It goes on, tells it once, and a success has its badge.
        self.run_until(lambda: len(self.lines("no reliable match")) == 5)
        self.assertEqual(self.messages(), shown)
        self.truth = lambda start: 0
        before = len(self.views())
        self.run_until(lambda: session.points)
        self.assertEqual(self.views()[before:], [("in_sync",)])
        self.assertEqual(len(self.k.paused), 1)

    def test_misses_in_the_background(self):
        """Three in a row are a failure, unless the present timing is proven."""
        for matches, message in ((0, self.KEEPS), (1, self.TIMING), (2, None)):
            with self.subTest(matches=matches):
                self.play(45, 4000, cues=1450)
                self.truth = lambda start, n=matches: (
                    1200 if len(self.film.starts) <= n else None
                )
                self.run_until(lambda: len(self.lines("no reliable match")) == 2)
                self.assertFalse(self.messages())
                self.run_until(lambda: len(self.lines("no reliable match")) == 4)
                expected = [("reason_no_match", message)] if message else []
                self.assertEqual(self.messages()[:1], expected)
                self.assertFalse(self.k.paused)
                self.check()

    def misfit(self, *args, **options):
        """Start a film without any match. Return a list of (time, message)."""
        k = self.play(*args, **options)
        self.truth = lambda start: None
        shown = []
        self.feedback.failure.side_effect = lambda *view: shown.append((k.clock, view))
        self.addCleanup(setattr, self.feedback.failure, "side_effect", None)
        return shown

    def places(self):
        """Starts of the samples without a match."""
        return self.film.starts[: len(self.lines("no reliable match"))]

    def test_hint_after_the_first_message(self):
        """No reliable match, or the server that is off, and then the hint. Each once."""
        for mbit, reason in itertools.product(
            (5, 45), ("no-match", "server-unreachable")
        ):
            with self.subTest(mbit=mbit, reason=reason):
                shown = self.misfit(mbit, 6171, cues=2280)
                if reason != "no-match":
                    self.lan.request.side_effect = self.service.status.Failure(
                        reason, "connect"
                    )
                self.run_until(lambda s=shown: len(s) > 1)
                self.assertEqual(len(self.places()), 4)
                self.run_for(1500)
                (first, message), (second, hint) = shown
                text = "reason_" + reason.replace("-", "_")
                self.assertEqual((message, hint), ((text, self.KEEPS), self.HINT))
                self.assertGreaterEqual(second - first, 12)
                self.assertGreater(len(self.places()), 8)
                # A later match has its badge, also with the switch off.
                self.show_sync = False
                self.lan.request.side_effect = self.server
                self.truth = lambda start: 700
                self.run_until(lambda: self.playback.session.points)
                self.run_for(1)
                self.assertEqual(self.views()[2:], [("show",)])
                self.assertEqual(self.small_moves(), [700])
                self.check_log()
                self.check()

    def test_hint_after_a_match_that_was_dropped(self):
        """It neither blocks the hint nor counts as a place without a match."""
        for ratio, delta in ((25 / NTSC, 700), (1.0, 3200)):
            for number in (1, 3):
                with self.subTest(ratio=ratio, number=number):
                    shown = self.misfit(45, 6171, cues=2280)
                    self.accidents = {(number, ratio): delta}
                    self.run_until(lambda s=shown: self.HINT in [view for _, view in s])
                    self.assertEqual(
                        self.lines("confirm"), ["confirm waiting", "confirm dropped"]
                    )
                    self.assertGreaterEqual(len(self.lines("no reliable match")), 4)
                    self.assertGreaterEqual(len(self.film.starts), 5)
                    self.assertFalse(self.playback.session.points)
                    self.check()

    def test_no_hint_after_a_result(self):
        """An index result, also when Kodi refuses its copy, and an accidental match."""
        for case in ("index", "refused copy", "one match", "another soundtrack"):
            with self.subTest(case=case):
                shown = self.misfit(45, 6171, cues=2280)
                k = self.k
                if case in ("index", "refused copy"):
                    k.props["magic_subsync.audio_only"] = ""
                    starts = [a + 1200 for a, _ in self.align.timings(self.raw)]
                    self.index_times.return_value = [starts]
                    if case == "refused copy":
                        self.refuse_copies(k)
                else:
                    self.accidents = {(1, 1.0): 700}
                if case == "another soundtrack":
                    self.run_until(lambda: self.lines("verified"))
                    k.audio = 1
                self.run_for(1500)
                if case != "index":  # there the addon takes few samples
                    self.assertGreater(len(self.lines("no reliable match")), 4)
                self.assertNotIn(self.HINT, [view for _, view in shown])
                self.index_times.return_value = []
                self.check()

    def test_hint_in_a_film_with_few_places(self):
        """After the last of two or three places in the whole film, never after one."""
        scenes = [
            at * 1000
            for begin in (40, 1140, 1900)
            for at in range(begin, begin + 60, 3)
        ]
        for duration, position, starts, hint in (
            (140, 10, None, []),
            (300, 10, None, [2]),
            (400, 10, None, [3]),
            (450, 10, None, [3]),
            (450, 200, None, []),  # the rest of the film
            (4000, 10, scenes, [3]),
            (4000, 1000, scenes, []),
            (4000, 3500, None, []),
        ):
            with self.subTest(duration=duration, position=position):
                shown = self.misfit(45, duration, starts=starts, cues=1450)
                self.k.position = position
                places = []

                def told(reason, outlook, shown=shown, places=places):
                    shown.append((self.k.clock, (reason, outlook)))
                    if reason == "reason_wrong_file":
                        places.append(len(self.film.starts))

                self.feedback.failure.side_effect = told
                # A sparse film shows it soon after the last place, not at its end.
                self.run_for(min(duration - position + 20, 2400))
                self.assertEqual(places, hint)
                expected = [("reason_no_match", self.KEEPS)]
                expected += [self.LAST_HINT] * len(hint)
                self.assertEqual([view for _, view in shown], expected)
                self.check()

    def test_hint_when_the_cloud_pauses_in_a_short_film(self):
        """The device goes on at a shorter distance than the places before."""
        for mbit, duration, places in (
            (5, 400, 2),
            (5, 450, 3),
            (5, 575, 3),
            (5, 600, 4),
            (45, 475, 3),
            (45, 600, 3),
            (45, 700, 4),
        ):
            with self.subTest(mbit=mbit, duration=duration):
                shown = self.misfit(mbit, duration, cues=round(duration / 2.7))
                self.cloud_only()
                self.run_for(duration - 20)
                self.assertEqual(len(self.places()), places)
                expected = [("reason_no_match", self.KEEPS), self.LAST_HINT]
                self.assertEqual([view for _, view in shown], expected)
                self.check()

    def test_hint_and_value_without_the_deleted_file(self):
        shown = self.misfit(45, 6171, cues=2280)
        self.load_subtitles()
        self.run_until(lambda: self.places())
        self.k.path.unlink()
        self.run_until(lambda: self.HINT in [view for _, view in shown])
        self.assertEqual(self.lines("download"), ["download deleted"])
        self.truth = lambda start: 700
        self.run_until(self.small_moves)
        self.assertEqual(self.small_moves(), [700])
        self.check_log()

    def test_what_does_not_count_for_the_hint(self):
        """The same places again, sound with a gap, lost and slow readings."""
        shown = self.misfit(45, 6171, cues=2280)
        self.run_until(lambda: len(self.places()) == 3)
        self.k.audio = 1
        self.seek(10)
        self.run_until(lambda: self.HINT in [view for _, view in shown])
        self.assertEqual(len(self.places()), 7)
        self.check()
        fail = self.service.status.Failure
        for reason in ("no-match", "connection-lost", "device-slow", "analysis-slow"):
            with self.subTest(reason=reason):
                shown = self.misfit(45, 6171, cues=2280)
                self.run_until(lambda: len(self.places()) == 3)
                read = self.audio_reader.sample
                self.audio_reader.sample = Mock(side_effect=fail(reason, "short audio"))
                self.run_for(900)
                self.assertGreater(len(self.lines("sample failed")), 2)
                self.assertNotIn(self.HINT, [view for _, view in shown])
                self.audio_reader.sample = read
                self.run_until(lambda s=shown: self.HINT in [view for _, view in s])
                self.check()

    def test_hint_for_a_new_file_and_after_a_choice(self):
        shown = self.misfit(45, 6171, cues=2280)
        self.run_until(lambda: len(self.places()) == 3)
        self.new_file(self.raw.replace(b"Line", b"Other"))
        self.run_until(lambda: self.HINT in [view for _, view in shown])
        self.assertEqual(len(self.places()), 7)
        self.check()
        for action in ("off", "track", "delay"):
            with self.subTest(action=action):
                shown = self.misfit(45, 6171, cues=2280)
                show, acted = self.playback.show, []

                def choose(action=action, acted=acted, show=show, k=self.k):
                    if self.playback.film.hint_due(k.clock) and not acted:
                        acted.append(self.interrupt(action))
                    show()

                self.playback.show = choose
                self.run_for(600)
                self.assertTrue(acted)
                self.assertNotIn(self.HINT, [view for _, view in shown])
                self.assertEqual(self.playback.session.disabled, "viewer-choice")

    def test_few_places_for_samples(self):
        """A film that ends before the third miss."""
        for need, expected in ((None, [("reason_no_match", self.KEEPS)]), (0, [])):
            with self.subTest(need=need):
                self.play(45, 300, cues=110)
                self.truth = lambda start, need=need: need
                self.run_for(280)
                self.assertLess(len(self.film.starts), 3)
                self.assertEqual(self.messages()[:1], expected)
                self.check()

    def test_matches_that_never_agree_are_a_failure(self):
        self.play(19, 6171, 7.5, cues=2280)
        values = (3000, -3000, 4000, -4000, 5000, -5000, 6000, -6000, 7000, -7000)
        self.truth = lambda start: values[len(self.film.starts) % len(values)]
        self.run_for(700)
        self.assertGreater(len(self.film.starts), 5)
        self.assertEqual(self.views(), [("reason_no_match", self.KEEPS)])
        self.assertEqual(self.playback.session.anchors, [(0, 0)])

    def test_no_message_while_a_measurement_waits(self):
        """The server fails at the first sample, and the device finds a large change."""
        seen = []
        original = [a for a, _ in self.align.timings(self.raw)]

        def failure(*args):
            seen.append(self.playback.session.pending)
            self.assertFalse(self.playback.session.holding)

        self.feedback.failure.side_effect = failure
        self.addCleanup(setattr, self.feedback.failure, "side_effect", None)
        for ratio in (1.0, 25 / NTSC):
            for mbit, place in ((5, "hold"), (45, "background")):
                with self.subTest(ratio=ratio, mbit=mbit):
                    starts = [round(a / ratio) for a in original]
                    self.play(mbit, 1800, starts=starts)
                    self.ratio = ratio
                    self.truth = lambda start, ratio=ratio: 3200 if ratio == 1 else 400
                    self.lan.request.side_effect = self.service.status.Failure(
                        "server-error", "reply"
                    )
                    seen.clear()
                    self.run_for(300)
                    self.assertIn("confirm waiting", self.lines("confirm"))
                    self.assertIn(place, self.lines("sample at")[1])
                    self.assertEqual(seen, [None])
                    correction, message, badge = self.views()
                    self.assertEqual(message, ("reason_server_error", self.TIMING))
                    self.assertIn(correction[0], ("moved", "show"))
                    self.assertEqual(badge, ("in_sync",))
                    self.check()

    def test_wait_ends_when_the_source_becomes_too_slow(self):
        """No second sample can be planned, so the waiting measurement ends."""
        self.play(45, 6171, cues=2280)
        self.truth = lambda start: 3200
        session = self.run_until(lambda: self.lines("confirm waiting"))
        self.film.speed = 0.5
        self.film.drops = 1
        self.run_until(self.messages)
        self.assertEqual(self.lines("confirm"), ["confirm waiting", "confirm dropped"])
        self.assertIsNone(session.pending)
        self.assertEqual(self.views(), [("reason_too_heavy", self.KEEPS)])
        self.film.speed = 9.5
        self.run_until(lambda: session.points)
        self.assertEqual(self.views()[1:], [("moved", 3200)])

    def test_correction_shows_how_far_the_subtitles_moved(self):
        """The ratio counts at the present position, a later segment does not."""
        for ratio, steps, view in (
            (25 / NTSC, ((0, 0),), "moved"),
            (1, ((0, 0), (600, 3000)), "show"),
            (1, ((0, -600), (600, 3000)), "show"),
            (1, ((0, -2600), (600, 0)), "moved"),
        ):
            with self.subTest(ratio=ratio, steps=steps):
                k = self.play_steps(ratio, steps)
                k.position = 100
                self.run_until(self.views)
                ((name, *value),) = self.views()
                self.assertEqual(name, view)
                if name == "moved":
                    expected = steps[0][1] or 100000 * (1 - 1 / ratio)
                    self.assertAlmostEqual(value[0], expected, delta=400)
                else:
                    (small,) = self.small_moves()
                    self.assertAlmostEqual(small, steps[0][1], delta=20)
                self.check()

    def play_steps(self, ratio, steps):
        """Start a film whose index knows the right times."""

        def step(ms):
            return [v for at, v in steps if ms >= at * 1000][-1]

        rng = random.Random(9)
        speech = [i * 2700 + rng.randrange(1000) for i in range(3, 620)]
        k = self.play(starts=[round((t - step(t)) / ratio) for t in speech])
        k.props["magic_subsync.audio_only"] = ""
        self.index_times.return_value = [speech]
        return k

    def test_switch_hides_badges_but_no_failure(self):
        for show_sync in (True, False):
            with self.subTest(show_sync=show_sync):
                self.play(45, 4000, cues=1450)
                self.show_sync = show_sync
                self.truth = lambda start: 1200
                self.run_until(lambda: self.lines("verified"))
                self.assertEqual(self.views(), [("show",)] * show_sync)
                self.lan.request.side_effect = self.service.status.Failure(
                    "server-error", "reply"
                )
                self.align.local_fit.side_effect = lambda *a: None
                before = len(self.views())
                self.run_until(self.messages)
                self.lan.request.side_effect = self.server
                points = len(self.playback.session.points)
                self.run_until(
                    lambda n=points: len(self.playback.session.points) > n + 1
                )
                self.assertEqual(
                    self.views()[before:],
                    [("reason_server_error", self.TIMING), ("in_sync",)],
                )
                self.check()
        self.play()
        self.show_sync = False
        self.run_until(lambda: self.k.paused)
        self.panel.assert_called_once()

    def test_no_message_after_a_choice_of_the_viewer(self):
        """The viewer acts after the server failed, or just before the message."""
        for action, late in itertools.product(("off", "track", "delay"), (False, True)):
            with self.subTest(action=action, late=late):
                self.play()
                acted = []
                self.lan.request.side_effect = self.service.status.Failure(
                    "server-error", "reply"
                )

                def analyze(*args, action=action, late=late, acted=acted):
                    if not (late or acted):
                        acted.append(self.interrupt(action))
                    self.k.sleep(1)

                self.align.local_fit.side_effect = analyze
                show = self.playback.show

                def choose(action=action, acted=acted, show=show):
                    if self.playback.film.owed and not acted:
                        acted.append(self.interrupt(action))
                    show()

                self.playback.show = choose
                self.run_for(60)
                self.assertTrue(acted)
                self.assertIn("fallback after reply server-error", self.lines("fall"))
                self.assertEqual(self.views(), [])
                self.assertEqual(self.playback.session.disabled, "viewer-choice")
                self.assertEqual(
                    self.lines("session ended"), ["session ended viewer-choice"]
                )

    def test_nothing_shows_for_a_short_video(self):
        """Some source add-ons play one before the film. The film itself starts fresh."""
        for duration, known in ((8, True), (100, True), (8, False)):
            for url in ("https://example.invalid/wait.mp4", "/storage/wait.mp4"):
                with self.subTest(duration=duration, known=known, url=url):
                    k = self.play(5, duration)
                    if not known:
                        self.service.player.getTotalTime = lambda: 0
                    film, k.url = k.url, url
                    k.props["os_com:last_loaded_subtitle_for"] = url
                    raw = b"{100}{200}Line\n" * 50
                    k.path.write_bytes(raw)
                    self.run_for(duration)
                    self.assertTrue(self.lines("failure"))
                    self.assertEqual(self.views(), [])
                    # The film follows.
                    self.service.player.getTotalTime = lambda: 1700
                    self.film.duration = 1700
                    self.service.player.onPlayBackStarted()
                    k.url = k.props["os_com:last_loaded_subtitle_for"] = film
                    k.position = 0
                    k.path.write_bytes(self.raw)
                    self.run_for(40)
                    self.assertEqual(self.views(), [("show",)])

    def test_a_new_file_starts_fresh(self):
        k = self.play()
        self.truth = lambda start: None
        self.run_until(self.messages)
        file = self.playback.file
        for number, need in ((2, None), (3, 1200)):
            self.truth = lambda start, need=need: need
            self.raw += b"\n"
            k.path.write_bytes(self.raw)
            k.subs.append({**k.subs[1], "index": number})
            k.sub = number
            self.run_for(40)
        self.assertNotEqual(self.playback.file, file)
        self.assertEqual(
            self.views(), [("reason_no_match", self.KEEPS)] * 2 + [("show",)]
        )
        self.assertEqual(
            self.lines("session ended"), ["session ended new subtitles"] * 2
        )
        self.assertEqual(len(k.paused), 3)

    def real_hud(self):
        """Draw with the real hud module on a window that takes everything."""
        gui = sys.modules["xbmcgui"]
        window = SimpleNamespace(
            getProperty=lambda key: self.k.props.get(key, ""),
            addControls=Mock(),
            removeControls=Mock(),
        )
        gui.Window = lambda number: window
        gui.ControlImage = gui.ControlLabel = gui.ControlTextBox = Mock()
        gui.Dialog = Mock()
        hud = load("hud")
        hud.time = SimpleNamespace(monotonic=lambda: self.k.clock)

        class Timer:
            """Its view closes with the next one, or when the test runs it."""

            def __init__(timer, seconds, run, args=()):
                timer.due = seconds, run, args
                timer.cancel = Mock()

            def start(timer):
                self.timers.append(timer)

        self.timers = []
        hud.threading = SimpleNamespace(RLock=threading.RLock, Timer=Timer)
        self.service.hud = hud
        self.service.feedback = hud.Feedback()
        self.playback = self.service.Playback()
        return window

    def next_film(self):
        """Another film starts in the same Kodi, with an automatic download."""
        k = self.k
        k.url = k.url.replace(".mkv", "2.mkv")
        k.props["os_com:last_loaded_subtitle_for"] = k.url
        k.files, k.position, k.cache = {}, 0, 90
        self.service.player.onPlayBackStarted()
        self.load_subtitles()
        self.logs.clear()
        self.feedback.reset_mock()

    def test_films_without_a_reader_give_one_message(self):
        fail = self.service.status.Failure
        for reason in ("reader-unsupported", "program-missing"):
            for paired in (True, False):
                with self.subTest(reason=reason, paired=paired):
                    k = self.play()
                    self.pair_only(paired)
                    k.props["magic_subsync.audio_only"] = ""
                    self.index_times.return_value = []
                    choose = Mock(side_effect=fail(reason, "library"))
                    self.audio_reader.choose_reader = choose
                    text = self.service.status.REASONS[reason].text
                    for shown in ([(text, self.NOT_FILM)], []):
                        self.run_for(200)
                        self.assertEqual(self.views(), shown)
                        self.assertEqual(
                            self.lines("failure"), [f"failure {reason} film"]
                        )
                        self.check_log()
                        self.next_film()
                    # No pause, no speed test, and only one try for each film.
                    self.assertEqual((k.paused, k.speed), ([], 1))
                    self.assertEqual((self.film.tested, self.film.starts), ([], []))
                    self.assertEqual(choose.call_count, 2)
                    # The index still works, and then nobody misses the sound.
                    k = self.play()
                    self.pair_only(paired)
                    k.props["magic_subsync.audio_only"] = ""
                    starts = [a + 1200 for a, _ in self.align.timings(self.raw)]
                    self.index_times.return_value = [starts]
                    session = self.run_for(200)
                    self.assertEqual(self.views(), [("show",)])
                    self.assert_times(session)
                    self.assertEqual((k.paused, self.film.starts), ([], []))

    def test_a_program_entered_in_the_settings_works_for_the_next_film(self):
        missing = self.service.status.Failure("program-missing", "program")

        def choose(setting):
            if not setting:
                raise missing

        self.play()
        self.audio_reader.choose_reader = choose
        self.run_for(60)
        self.assertEqual(self.views(), [("reason_program_missing", self.NOT_FILM)])
        self.next_film()
        self.program = "C:\\ffmpeg.exe"
        self.run_for(60)
        self.assertEqual(self.views(), [("show",)])
        self.assertEqual(set(self.film.programs), {self.program})
        self.assertNotIn("ffmpeg", " ".join(self.logs))

    def test_the_self_test_of_ffmpeg_is_one_line_of_the_log(self):
        reader = self.audio_reader
        reader.open_library = Mock(side_effect=OSError(self.k.url))
        for _ in range(2):
            with self.assertRaises(self.service.status.Failure):
                reader.library()
        self.assertEqual(
            self.logs, ["OS-AUTO: decoder ffmpeg ? self-test failed library 0.0 s"]
        )
        self.check_log()
        self.logs.clear()

    def test_every_line_of_the_log(self):
        """Sessions that together write each line, and nothing that is private."""
        logs = []

        def start(*args, **options):
            logs.extend(self.logs)
            k = self.play(*args, **options)
            window = self.real_hud()
            return k, window

        self.k.abort = True
        self.service.run()
        # No ffmpeg program outlives the addon, and no other one starts.
        self.assertTrue(sys.modules["audio_program"].closing.is_set())
        # An automatic download that Kodi cannot open, corrected in one hold.
        k, window = start(5, 3000, cues=1100)
        k.labels.update(
            {
                "VideoPlayer.AudioCodec": "eac3",
                "VideoPlayer.AudioChannels": "6",
                "VideoPlayer.AudioLanguage": "eng",
                "Player.Process(videofps)": "23.976",
            }
        )
        k.props["magic_subsync.audio_only"] = ""
        self.truth = lambda start: 3200 if start < 600 else 1000
        self.load_subtitles("ass")
        self.run_for(60)
        self.run_for(700)
        k.playing = False
        self.service.player.onPlayBackStopped()
        self.run_for(1)
        self.assertIn(
            "film 1788 MiB 3000 s 5.0 Mbit/s mkv audio eac3 6 eng fps 23.976",
            self.lines("film"),
        )
        self.assertIn("session ended stopped", self.lines("session ended"))
        # From the index, with a ratio; then the viewer turns subtitles off.
        ratio = 25 / NTSC
        speech = [a for a, _ in self.align.timings(self.raw)][:600]
        k, window = start(starts=[round(t / ratio) for t in speech])
        k.props["magic_subsync.audio_only"] = ""
        self.index_times.return_value = [speech]
        self.run_for(20)
        k.enabled = False
        self.run_for(2)
        # An index that never comes, and no match at all.
        k, window = start()
        k.props["magic_subsync.audio_only"] = ""
        self.lose_index(9)
        self.truth = lambda start: None
        self.run_for(700)
        # Nothing can be drawn, the switch fails, and later the reader breaks.
        k, window = start(45, 6171)
        window.addControls.side_effect = RuntimeError(k.url)
        k.speed = 0
        self.run_for(1)
        k.speed = 1
        self.refuse_copies(k)
        self.run_until(lambda: self.lines("failure not-switched"))
        self.audio_reader.sample = Mock(side_effect=ValueError(k.url))
        self.run_for(300)
        # Too much data for a second sample in the same hold.
        start(19, 6171, 7.5)
        self.truth = lambda start: 3200
        self.run_for(40)
        # Subtitles that need no change.
        start()
        self.truth = lambda start: 0
        self.run_for(40)
        start()
        self.logs[:] = logs
        self.check_log()
        lines = [line[9:] for line in logs]
        for name, pattern in LOG_LINES.items():
            with self.subTest(line=name):
                self.assertTrue([x for x in lines if re.fullmatch(pattern, x)])
        for view in (
            "badge",
            "hud",
            "hud moved",
            "notice",
            "reason_no_match",
            "reason_wrong_file",
        ):
            self.assertIn("shown " + view, lines)
        self.assertTrue([x for x in lines if x.startswith("shown label ms ")])
        failed = " ".join(line for line in lines if line.startswith("draw failed"))
        for view in ("label", "hud moved"):
            self.assertNotIn(view, failed)
        self.logs.clear()

    # The old add-on beside this one, and a provider that reports no downloads.

    OLD = ("reason_old_addon", "failure_old_addon")
    UNFIT = ("reason_provider", "failure_provider")
    WRONG_REPLIES = (
        RuntimeError("no answer"),
        "",
        "[]",
        "{}",
        '{"error": {"code": -32100}}',
        '{"error": 5}',
        '{"result": {"addon": {}}}',
        '{"result": {"addon": {"enabled": "yes"}}}',
        '{"result": {"addon": {"enabled": null}}}',
    )

    def set_old(self, state):
        """state: None (not installed), "on", "off" or a wrong reply of Kodi."""
        self.k.addons.pop(OLD_ADDON, None)
        self.k.addon_replies.pop(OLD_ADDON, None)
        if state in ("on", "off"):
            self.k.addons[OLD_ADDON] = {"version": "0.5.0", "enabled": state == "on"}
        elif state is not None:
            self.k.addon_replies[OLD_ADDON] = state

    def restart_kodi(self, **options):
        """A new Kodi forgets its window properties, but the files of the addon stay."""
        notices = Path(self.service.temp, "notices.json")
        kept = notices.read_bytes() if notices.exists() else None
        addons, replies = self.k.addons, self.k.addon_replies
        k = self.play(**options)
        k.addons, k.addon_replies = addons, replies
        self.service.old_addon = "off"
        if kept is not None:
            notices.write_bytes(kept)
        return k

    def assert_untouched(self, k, events=0, pauses=0, samples=0):
        """Nothing was changed, paused or read since then, and the film plays."""
        self.assertEqual(self.actions()[events:], [])
        self.assertEqual(len(k.paused), pauses)
        self.assertEqual(len(self.film.starts), samples)
        self.assertEqual(k.speed, 1)
        self.check_log()

    def test_old_addon_enabled_from_the_start(self):
        k = self.play()
        k.props["magic_subsync.audio_only"] = ""
        self.set_old("on")
        for shown in ([self.OLD], []):  # one message for two films
            self.run_for(300)
            self.assertEqual(self.views(), shown)
            self.assert_untouched(k)
            self.assertEqual(self.film.tested, [])
            self.read_index.assert_not_called()
            self.next_film()
        for state in ("off", None):
            self.set_old(state)
            self.restart_kodi()
            session = self.run_for(60)
            self.assertEqual(self.views(), [("show",)])
            self.assert_times(session)

    def test_old_addon_tells_again_after_the_next_start(self):
        self.play()
        self.set_old("on")
        for _ in range(2):
            self.run_for(30)
            self.assertEqual(self.views(), [self.OLD])
            self.restart_kodi()

    def test_old_addon_enabled_between_two_films(self):
        self.play()
        self.run_for(60)
        self.assertEqual(self.views(), [("show",)])
        self.set_old("on")
        with patch.object(self.feedback, "reset_mock"):  # the film starts at once
            self.next_film()
        k = self.k
        events, pauses = len(self.actions()), len(k.paused)
        samples = len(self.film.starts)
        self.run_for(300)
        self.assertEqual(self.views(), [("show",), self.OLD])
        self.assert_untouched(k, events, pauses, samples)

    def test_old_addon_during_an_analysis_or_a_pause(self):
        """Also when Kodi does not answer, and with a second sample still to come."""
        for state, sample, mbit in itertools.product(("on", "{}"), (1, 2), (5, 45)):
            with self.subTest(state=state, sample=sample, mbit=mbit):
                k = self.play(mbit, 3000, cues=1100)
                self.truth = lambda start: 6000  # needs a second sample
                changed = []

                def act(k=k, state=state, sample=sample, changed=changed):
                    if len(self.film.starts) == sample and not changed:
                        held = bool(k.paused) and k.paused[-1][1] is None
                        changed.append((k.clock, held, len(k.paused)))
                        self.set_old(state)

                k.watch = act
                self.run_for(600)
                k.watch = None
                ((at, held, pauses),) = changed
                self.assertEqual(held, mbit == 5)
                if held:
                    self.assertLess(k.paused[-1][1] - at, 1.5)
                self.assertIsNone(self.playback.session.pending)
                self.assertFalse(self.service.busy())
                self.assertEqual(
                    self.lines("matched"), self.lines("matched")[: sample - 1]
                )
                self.assertEqual(self.views(), [self.OLD] * (state == "on"))
                self.assert_untouched(k, 0, pauses, sample)
                self.assertEqual(k.sub, 1)

    def test_one_bad_answer_during_the_second_sample_discards_the_first(self):
        """Kodi's next answer is "off" again, so only running work sees the bad one."""
        for state, mbit, ratio in itertools.product(
            ("on", "{}"), (5, 45), (1, TestRatio.PAL)
        ):
            with self.subTest(state=state, mbit=mbit, ratio=ratio):
                k = self.play(mbit, 3000, cues=1000)
                self.ratio = ratio
                self.truth = lambda start: 6000  # needs a second sample
                rpc, asked, before = k.rpc, [], []

                def answer(raw, k=k, rpc=rpc, state=state, asked=asked, before=before):
                    if OLD_ADDON not in raw or asked or len(self.film.starts) < 2:
                        return rpc(raw)
                    before.append(self.playback.session.pending)
                    asked.append(raw)
                    self.set_old(state)
                    try:
                        return rpc(raw)
                    finally:
                        self.set_old("off")

                k.rpc = answer
                self.run_until(lambda asked=asked: asked)
                session = self.playback.session
                self.assertIsNotNone(before[0])
                self.assertIsNone(session.pending)
                self.assertEqual((session.unproven, session.evidence), ([], []))
                self.assertEqual((k.sub, k.speed), (1, 1))
                self.run_until(lambda: self.lines("verified"))
                # The third sample waits like a first one, and the fourth confirms it.
                self.assertEqual(len(self.film.starts), 4)
                self.assertEqual(
                    self.lines("confirm"),
                    [
                        "confirm waiting",
                        "confirm dropped",
                        "confirm waiting",
                        "confirm agreed",
                    ],
                )
                self.assertAlmostEqual(session.ratio, ratio, places=2)
                self.check_log()

    def test_old_addon_at_every_question(self):
        """It is enabled between two questions, also just before a pause or a switch."""
        for number in range(1, 400, 7):
            k = self.play()
            rpc, asked, original = k.rpc, [], k.sub

            def answer(raw, number=number, rpc=rpc, asked=asked, k=k):
                if OLD_ADDON in raw:
                    asked.append(k.clock)
                    if len(asked) == number:
                        self.set_old("on")
                        asked.append((len(k.events),))
                return rpc(raw)

            k.rpc = answer
            self.run_for(80)
            self.run_for(5)
            (events,) = next(x for x in asked if isinstance(x, tuple))
            later = k.events[events:]
            with self.subTest(number=number, later=later):
                # Only the way back: Play, and the subtitles from before a new copy.
                self.assertNotIn(("play", 0), later)
                self.assertFalse([e for e in later if e[0] == "add"])
                self.assertLessEqual(len(later), 2)
                # At the first question there is no session yet.
                session = self.playback.session
                self.assertEqual(k.sub, session.track[0] if session else original)
                self.assertEqual(k.speed, 1)
                self.assertEqual(self.views()[-1:], [self.OLD])

    def test_corrected_subtitles_stay_when_the_old_addon_comes(self):
        for action in (None, "off", "track", "delay"):
            with self.subTest(action=action):
                k = self.play()
                self.run_until(lambda: self.lines("verified"))
                self.run_for(20)
                self.set_old("on")
                self.run_for(1)
                if action:
                    self.interrupt(action)
                state = k.sub, k.enabled, k.delay
                events, pauses = len(self.actions()), len(k.paused)
                samples = len(self.film.starts)
                self.seek(900)
                self.run_for(300)
                self.assertEqual((k.sub, k.enabled, k.delay), state)
                self.assertEqual(self.views(), [("show",), self.OLD])
                self.assert_untouched(k, events, pauses, samples)
                self.set_old("off")
                self.run_for(100)
                self.assertEqual((k.sub, k.enabled, k.delay), state)
                ended = self.playback.session.disabled
                self.assertEqual(ended, "viewer-choice" if action else False)

    def test_unknown_state_of_the_old_addon(self):
        for reply in self.WRONG_REPLIES:
            with self.subTest(reply=reply):
                k = self.play()
                self.set_old(reply)
                self.run_for(60)
                self.assertEqual(self.views(), [])
                self.assert_untouched(k)
                self.set_old(None)
                session = self.run_for(60)
                self.assertEqual(self.views(), [("show",)])
                self.assert_times(session)
        # Never an answer in the whole film.
        k = self.play()
        self.set_old("{}")
        self.run_for(1500)
        self.assertEqual(self.views(), [])
        self.assert_untouched(k)

    def test_one_missed_answer_does_not_end_the_corrections(self):
        """Also a correction that only waits for its switch is made later."""
        for number in range(1, 200, 19):
            k = self.play()
            rpc, asked = k.rpc, []

            def answer(raw, number=number, rpc=rpc, asked=asked):
                if OLD_ADDON in raw:
                    asked.append(raw)
                    if len(asked) == number:
                        return "{}"
                return rpc(raw)

            k.rpc = answer
            session = self.run_for(700)
            with self.subTest(number=number):
                self.assertEqual(self.views(), [("show",)])
                self.assert_times(session)
                self.assertEqual(session.anchors, [(0, 1200)])

    def test_message_about_the_provider(self):
        for version, shown in (
            (None, True),
            ("1.0.90", True),
            ("1.0.91~beta1", True),
            ("2.0.0-beta.1", False),
            ("2.0.0~beta1", False),
            ("2.0.0", False),
            ("2.1", False),
            ("10.0", False),
            ("", False),
            ("beta", False),
            ("1x.0", False),
            (5, False),
        ):
            with self.subTest(version=version):
                k = self.play()
                k.addons = {}
                if version is not None:
                    k.addons[PROVIDER_ADDON] = {"version": version, "enabled": True}
                first = True
                for _ in range(2):
                    for _ in range(2):
                        # Without the provider no download comes.
                        self.k.props["os_com:last_loaded_subtitle"] = ""
                        self.k.subs = self.k.subs[:1]
                        self.k.sub = 0
                        self.run_for(120)
                        self.assertEqual(self.views(), [self.UNFIT] * (shown and first))
                        self.check_log()
                        first = False
                        self.next_film()
                    self.restart_kodi()

    def test_every_version_of_the_provider_is_told_once(self):
        k = self.play()
        told = []
        for version in ("1.0.90", None, "1.0.91", "2.0.0", "1.0.90", None):
            k.addons = {}
            if version:
                k.addons[PROVIDER_ADDON] = {"version": version, "enabled": True}
            self.next_film()
            self.run_for(120)
            told.append(self.UNFIT in self.views())
            k = self.restart_kodi()
        self.assertEqual(told, [True, True, True, False, False, False])

    def test_addon_works_without_the_provider(self):
        k = self.play()
        k.addons = {}
        session = self.run_for(120)
        self.assertEqual(self.views(), [("show",), self.UNFIT])
        self.assert_times(session)

    def test_unknown_provider_stops_nothing(self):
        for reply in self.WRONG_REPLIES:
            with self.subTest(reply=reply):
                self.play().addon_replies[PROVIDER_ADDON] = reply
                session = self.run_for(120)
                self.assertEqual(self.views(), [("show",)])
                self.assert_times(session)

    def test_messages_that_cannot_be_drawn_or_saved(self):
        self.feedback.failure.return_value = False
        self.addCleanup(setattr, self.feedback.failure, "return_value", Mock())
        for old in ("on", None):
            k = self.play()
            self.set_old(old)
            k.addons.pop(PROVIDER_ADDON)
            self.run_for(120)
            # One try for each film, and the next film tries again.
            with patch.object(self.feedback, "reset_mock"):
                for films in (1, 2):
                    self.assertEqual(self.feedback.failure.call_count, films)
                    self.assertEqual(k.speed, 1)
                    self.next_film()
                    self.run_for(120)

    def test_no_message_about_other_addons_in_a_short_video(self):
        for old in ("on", None):
            k = self.play(5, 100)
            self.set_old(old)
            k.addons.pop(PROVIDER_ADDON)
            self.run_for(90)
            self.assertEqual(self.messages(), [])


if __name__ == "__main__":
    unittest.main()
