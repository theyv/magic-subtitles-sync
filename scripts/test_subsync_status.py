# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check failure reasons, safe log text and the English and Polish texts without Kodi."""

import importlib.util
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/service.magic.subsync"
spec = importlib.util.spec_from_file_location("status", ADDON / "status.py")
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


def entries(locale):
    path = ADDON / f"resources/language/resource.language.{locale}/strings.po"
    return {
        int(key): (int(limit), source, translation)
        for limit, key, source, translation in re.findall(
            r'^#\. .+ Max (\d+) characters\.\nmsgctxt "#(\d+)"\nmsgid "(.+)"\nmsgstr "(.*)"$',
            path.read_text("utf-8"),
            re.MULTILINE,
        )
    }


class TestStatus(unittest.TestCase):
    def test_every_reason_and_path_is_complete(self):
        for name, reason in status.REASONS.items():
            self.assertIn(reason.scope, ("film", "file"), name)
            if reason.text:
                self.assertIn(reason.text, status.TEXTS)
        for row, reasons in status.PATHS.items():
            self.assertLessEqual(set(reasons), set(status.REASONS), row)
            quiet = [r for r in reasons if status.REASONS[r].text is None]
            self.assertEqual(quiet, ["manual-delay"] if row == "A7" else [], row)

    def test_failure_text_is_safe(self):
        secret = "https://example.invalid/Title.mkv"
        failure = status.Failure(secret, secret, mib=12.5, note=secret)
        self.assertEqual(str(failure), "? internal mib 12.5")
        self.assertEqual(failure.details, {"mib": 12.5})

    def test_film_logs_changes_per_scope(self):
        logs = []
        film = status.Film(logs.append, Mock())
        film.choose("a")
        for reason in ("too-heavy", "no-match", "too-heavy", "no-match"):
            film.report(status.Failure(reason))
        self.assertEqual(logs, ["failure too-heavy film", "failure no-match file"])
        film.choose("a")
        film.report(status.Failure("no-match"))
        film.choose("b")
        film.report(status.Failure("no-match"))
        film.report(status.Failure("too-heavy"))
        self.assertEqual(logs[2:], ["failure no-match file"])

    def test_what_one_failed_sample_means(self):
        """Every reason is decided here, so a new one needs a decision too."""
        retried = {
            "connection-lost",
            "too-heavy",
            "device-slow",
            "analysis-slow",
            "internal",
        }
        # The second one comes from Film.hint(), never from one sample.
        logged = {"no-match"}
        by_film = {"wrong-file"}
        at_once = {
            "not-loaded",
            "not-switched",
            "not-resumed",
            "unsupported",
            "source-refused",
            "reader-unsupported",
            "program-missing",
            "server-unreachable",
            "server-error",
            "pairing-again",
            "cloud-limit",
            # Without a text these end no holds and give no message.
            "viewer-choice",
            "manual-delay",
            "cancelled",
        }
        self.assertEqual(retried | logged | at_once | by_film, set(status.REASONS))
        plain = {"held": False, "waiting": False, "aligned": False, "proven": False}
        for reason in retried | logged | at_once:
            for change, row in (
                ({}, [False, True]),
                ({"held": True}, [True, True]),
                ({"held": True, "waiting": True}, [False, False]),
                ({"waiting": True}, [False, False]),
                ({"aligned": True}, [False, False]),
            ):
                if reason in at_once:
                    row = [True] * 2
                if reason == "no-match" and "held" not in change:
                    row = [False] * 2
                with self.subTest(reason=reason, **change):
                    attempts = status.Attempts()
                    state = {**plain, **change}
                    found = [attempts.declares(reason, **state) for _ in row]
                    self.assertEqual(found, row)

    def test_failed_samples_in_a_row(self):
        plain = {"held": False, "waiting": False, "aligned": False, "proven": False}
        lost, late, miss = "connection-lost", "too-heavy", "no-match"
        for reasons, changes, declared in (
            # Each reason counts by itself, and a good reading clears it.
            ((lost, late, lost), {}, [False, False, True]),
            ((lost, miss, lost), {}, [False, False, False]),
            # Lost readings between them do not make samples match.
            ((miss, lost, miss, miss), {}, [False, False, False, True]),
            # One earlier match can be an accident, a proven one cannot.
            ((miss,) * 4, {"aligned": True}, [False, False, True, True]),
            ((miss,) * 4, {"aligned": True, "proven": True}, [False] * 4),
            ((miss,) * 4, {"waiting": True}, [False] * 4),
        ):
            with self.subTest(reasons=reasons, **changes):
                attempts = status.Attempts()
                state = {**plain, **changes}
                found = [attempts.declares(reason, **state) for reason in reasons]
                self.assertEqual(found, declared)
        attempts = status.Attempts()
        self.assertFalse(attempts.exhausted(proven=False))
        attempts.declares(miss, **plain)
        self.assertTrue(attempts.exhausted(proven=False))
        self.assertFalse(attempts.exhausted(proven=True))
        self.assertTrue(
            attempts.declares(miss, **{**plain, "proven": True}, unconfirmed=True)
        )
        attempts.succeeded()
        self.assertFalse(attempts.exhausted(proven=False))

    def film(self, badges=True):
        """Return a film with its first subtitle file, and a call that shows it."""
        feedback = Mock()
        film = status.Film(lambda line: None, feedback)
        film.choose("a")
        clock = [100]

        def show(after=60, **state):
            """after: seconds since the last look."""
            clock[0] += after
            feedback.reset_mock()
            state = {"waiting": False, "aligned": False, "badges": badges, **state}
            state = {"active": True, **state}
            film.show(clock[0], **state)
            return [(name, *args) for name, args, _ in feedback.mock_calls]

        return film, show

    def test_message_of_every_reason(self):
        """Scope, count, text, and what follows a success and another subtitle file."""
        keeps, timing = "failure_keeps_trying", "failure_keeps_timing"
        gone, no_video = "failure_final_file", "failure_final_film"
        final = "failure_final_timing"
        rows = {
            "not-loaded": ("not_loaded", gone, final),
            "not-switched": ("not_switched", keeps, timing),
            "unsupported": ("unsupported", gone, final),
            "too-heavy": ("too_heavy", keeps, timing),
            "device-slow": ("analysis_slow", keeps, timing),
            "connection-lost": ("connection_lost", keeps, timing),
            "source-refused": ("source_refused", no_video, final),
            "reader-unsupported": ("reader_unsupported", no_video, final),
            "program-missing": ("program_missing", no_video, final),
            "server-unreachable": ("server_unreachable", keeps, timing),
            "server-error": ("server_error", keeps, timing),
            "pairing-again": ("pairing_again", keeps, timing),
            "cloud-limit": ("cloud_limit", keeps, timing),
            "analysis-slow": ("analysis_slow", keeps, timing),
            "no-match": ("no_match", keeps, timing),
            "internal": ("internal", keeps, timing),
            "not-resumed": ("not_resumed", keeps, timing),
        }
        quiet = {"viewer-choice", "manual-delay", "cancelled"}
        by_film = {"wrong-file"}  # see test_hint_*
        self.assertEqual(set(rows) | quiet | by_film, set(status.REASONS))
        for reason, (text, outlook, aligned) in rows.items():
            with self.subTest(reason=reason):
                film, show = self.film(badges=False)
                failure = status.Failure(reason)
                shown = [("failure", "reason_" + text, outlook)]
                film.report(failure)
                self.assertEqual(show(waiting=True), [])
                self.assertEqual(show(), shown)
                film.report(failure)
                self.assertEqual(show(), [])
                # The next success shows, although the switch is off.
                film.succeeded()
                self.assertEqual(show(), [("in_sync",)])
                film.succeeded(500)
                self.assertEqual(show(), [])
                film.report(failure)
                self.assertEqual(show(), [])
                film.choose("b")
                film.report(failure)
                again = status.REASONS[reason].scope == "file"
                self.assertEqual(show(), shown * again)
                film.choose("a")
                film.report(failure)
                self.assertEqual(show(), [])

                film, show = self.film()
                film.report(failure)
                self.assertEqual(show(aligned=True)[0][2], aligned)
                film, show = self.film()
                film.report(failure, doubtful=True)
                self.assertEqual(show(aligned=True)[0][2], outlook)
        for reason in quiet:
            film, show = self.film()
            film.report(status.Failure(reason))
            self.assertEqual(show(), [])

    def test_messages_about_this_computer_come_once(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "notices.json"

        def start_kodi():
            props = {}
            return SimpleNamespace(
                getProperty=lambda key: props.get(key, ""),
                setProperty=props.__setitem__,
            )

        def told(window, versions, reason):
            """A film fails for this reason. Return whether the viewer reads it."""
            feedback = Mock()
            notices = status.Notices(folder.name, window, lambda: versions)
            film = status.Film(lambda line: None, feedback, notices)
            film.report(status.Failure(reason))
            film.show(100, waiting=False, aligned=False, badges=True, active=True)
            return feedback.failure.called

        reader, program = "reader-unsupported", "program-missing"
        kodi = start_kodi()
        for reason, row in (
            (reader, (True, False)),
            (program, (True, False)),
            ("source-refused", (True, True)),
        ):
            found = tuple(told(kodi, "0.5.0 21.3", reason) for _ in row)
            self.assertEqual(found, row, reason)
        # The reader is remembered over a restart, until one of the versions changes.
        kodi = start_kodi()
        self.assertFalse(told(kodi, "0.5.0 21.3", reader))
        self.assertTrue(told(kodi, "0.5.0 21.3", program))
        for versions in ("0.5.0 22.0", "0.5.1 22.0"):
            self.assertTrue(told(kodi, versions, reader))
            self.assertFalse(told(kodi, versions, reader))
            self.assertFalse(told(kodi, versions, program))
        # A damaged file and one that cannot be written stop nothing.
        for damage in (b"", b"[1]", b"{", b"\xff\xfe", b'{"reader-unsupported": 5}'):
            path.write_bytes(damage)
            kodi = start_kodi()
            self.assertTrue(told(kodi, "0.5.1 22.0", reader), damage)
            self.assertFalse(told(start_kodi(), "0.5.1 22.0", reader), damage)
        path.unlink()
        path.mkdir()
        kodi = start_kodi()
        self.assertTrue(told(kodi, "0.5.1 22.0", reader))
        self.assertFalse(told(kodi, "0.5.1 22.0", reader))

    def test_which_failure_gets_a_message(self):
        """One message tells it all, until something succeeds or a reason tells more."""
        for first, second, shown in (
            ("no-match", "too-heavy", False),
            ("no-match", "server-error", True),
            ("server-error", "no-match", False),
            ("server-error", "server-unreachable", False),
            ("server-error", "cloud-limit", False),
            ("server-error", "pairing-again", True),
            ("no-match", "source-refused", True),
            ("unsupported", "server-error", False),
        ):
            with self.subTest(first=first, second=second):
                film, show = self.film()
                film.report(status.Failure(first))
                self.assertEqual(len(show()), 1)
                film.report(status.Failure(second))
                self.assertEqual(len(show()), int(shown))
                if not shown:
                    film.succeeded()
                    show()
                    film.report(status.Failure(second))
                    self.assertEqual(show()[0][1], status.REASONS[second].text)
                # Both from one sample: only the one that tells more.
                film, show = self.film()
                film.report(status.Failure(first))
                film.report(status.Failure(second))
                ((_, text, _),) = show()
                self.assertEqual(text, status.REASONS[second if shown else first].text)
        # A session that ended with it promises nothing.
        film, show = self.film()
        film.report(status.Failure("internal"), final=True)
        self.assertEqual(show(), [("failure", "reason_internal", "failure_final_file")])
        # The viewer has decided otherwise before it could show.
        for reason in ("viewer-choice", "manual-delay"):
            film.choose("b")
            film.report(status.Failure("no-match"))
            film.succeeded()
            film.report(status.Failure(reason))
            self.assertEqual(show(), [])
        film.report(status.Failure("no-match"))
        film.report(status.Failure("too-heavy"))
        film.choose("c")
        self.assertEqual(show(), [])

    def test_badges(self):
        film, show = self.film()
        film.succeeded()
        self.assertEqual(show(), [("in_sync",)])
        film.succeeded()
        self.assertEqual(show(), [])
        for moved, view in (
            (0, ("show", 0)),
            (1999, ("show", 1999)),
            (-2000, ("moved", -2000)),
            (2700, ("moved", 2700)),
        ):
            film.succeeded(moved)
            film.succeeded()
            self.assertEqual(show(waiting=True), [view])
        film.choose("b")
        film.succeeded(300)
        film.succeeded()
        self.assertEqual(show(), [("show", 300)])
        film, show = self.film(badges=False)
        film.succeeded(3000)
        self.assertEqual(show(), [])

    def test_message_and_success_from_one_sample(self):
        """Only true statements, for every reason: what a success disproves is dropped."""
        final, timing = "failure_final_timing", "failure_keeps_timing"
        after_success = {
            "not-loaded": None,
            "not-switched": None,
            "unsupported": None,
            "too-heavy": None,
            "device-slow": None,
            "connection-lost": None,
            "analysis-slow": None,
            "no-match": None,
            "internal": None,
            # The index can align a film whose sound nobody can read.
            "source-refused": final,
            "reader-unsupported": final,
            "program-missing": final,
            "server-unreachable": timing,
            "server-error": timing,
            "pairing-again": timing,
            "cloud-limit": timing,
            # Shown at once, see Film.interrupt(). Kodi is still paused.
            "not-resumed": timing,
            # Without a text.
            "viewer-choice": None,
            "manual-delay": None,
            "cancelled": None,
        }
        self.assertEqual(set(after_success), set(status.REASONS) - {"wrong-file"})
        for reason, outlook in after_success.items():
            text = status.REASONS[reason].text
            told = [("failure", text, outlook)] if outlook else []
            for moved, success in ((None, ("in_sync",)), (3200, ("moved", 3200))):
                for badges in (True, False):
                    with self.subTest(reason=reason, moved=moved, badges=badges):
                        film, show = self.film(badges)
                        film.report(status.Failure(reason))
                        film.succeeded(moved)
                        if badges:
                            self.assertEqual(show(aligned=True), [success])
                            # The viewer sees the success for its 3 s.
                            self.assertEqual(show(2, aligned=True), [])
                        self.assertEqual(show(1, aligned=True), told)
                        self.assertEqual(show(aligned=True), [])
                        # The message has promised a badge.
                        film.succeeded()
                        self.assertEqual(show(), [("in_sync",)] * bool(told))
                        # A message that was dropped can still come later.
                        film.report(status.Failure(reason))
                        self.assertEqual(len(show()), int(bool(text and not told)))
        # A failure after the success is not disproved by it.
        film, show = self.film()
        film.succeeded(3200)
        film.report(status.Failure("no-match"))
        self.assertEqual(show(aligned=True), [("moved", 3200)])
        self.assertEqual(
            show(3, aligned=True), [("failure", "reason_no_match", timing)]
        )
        # The success waits in hud.py while an older message is read, and the next
        # message must not replace it before it was there.
        film.report(status.Failure("server-error"))
        film.succeeded()
        self.assertEqual(show(2, aligned=True), [("in_sync",)])
        self.assertEqual(show(8, aligned=True), [])
        self.assertEqual(show(1, aligned=True)[0][1], "reason_server_error")
        hud = (ADDON / "hud.py").read_text("utf-8")
        self.assertIn(f"BADGE_SECONDS = {status.SUCCESS_SECONDS}\n", hud)
        self.assertIn(f"READING_SECONDS = {status.READING_SECONDS} ", hud)
        self.assertIn(f"MESSAGE_SECONDS = {status.MESSAGE_SECONDS}\n", hud)

    HINT = ("failure", "reason_wrong_file", "failure_keeps_trying")
    LAST_HINT = ("failure", "reason_wrong_file", "failure_final_file")

    def miss(self, film, *starts, usable=4, ahead=True):
        for start in starts:
            film.place_missed(start, start + 65, usable=usable, ahead=ahead)

    def test_hint_needs_places_without_a_match(self):
        for starts, usable, due in (
            ((10, 165, 320), 4, False),
            ((10, 165, 320, 475), 4, True),
            ((475, 10, 320, 165), 4, True),  # after seeks
            ((10, 165, 320, 10, 165, 320), 4, False),  # another soundtrack
            ((10, 165, 320, 40, 200, 380), 4, False),  # they share sound
            ((10, 75, 140, 205), 4, True),
            ((10, 165, 320), 3, True),
            ((10, 165), 3, False),
            ((10, 165), 2, True),
            ((10,), 2, False),
            ((10,), 1, False),
            ((), 0, False),
        ):
            with self.subTest(starts=starts, usable=usable):
                film, show = self.film(badges=False)
                self.miss(film, *starts, usable=usable)
                self.assertEqual(show(), [self.HINT] * due)
                self.assertEqual(show(), [])

    def test_hint_never_follows_a_match(self):
        film, show = self.film()
        film.file_fits()
        self.miss(film, 10, 165, 320, 475, 630)
        self.assertEqual(show(), [])
        # Every file has its own places, also when the viewer takes it again.
        film.choose("b")
        self.miss(film, 10, 165, 320)
        self.assertEqual(show(), [])
        film.choose("a")
        self.miss(film, 785)
        self.assertEqual(show(), [])
        film.choose("b")
        self.miss(film, 475)
        self.assertEqual(show(), [self.HINT])
        film.choose("a")
        film.choose("b")
        self.miss(film, 630)
        self.assertEqual(show(), [])

    def test_hint_comes_after_every_other_view(self):
        """It has its own conditions, and the viewer can read each message to its end."""
        for reason, outlook in (
            ("no-match", self.HINT),
            ("server-unreachable", self.HINT),
            ("source-refused", self.LAST_HINT),
        ):
            with self.subTest(reason=reason):
                film, show = self.film()
                film.report(status.Failure(reason))
                self.miss(film, 10, 165, 320, 475)
                self.assertEqual(show()[0][1], status.REASONS[reason].text)
                self.assertEqual(show(status.MESSAGE_SECONDS - 1), [])
                self.assertEqual(show(1, waiting=True), [])
                self.assertEqual(show(0, active=False), [])
                self.assertEqual(show(0), [outlook])
                self.assertEqual(show(), [])
        # The next message waits for the hint, and "no reliable match" tells less.
        film, show = self.film()
        self.miss(film, 10, 165, 320, 475)
        self.assertEqual(show(), [self.HINT])
        film.report(status.Failure("no-match"))
        self.assertEqual(show(0), [])
        film.report(status.Failure("server-error"))
        self.assertEqual(show(status.MESSAGE_SECONDS - 1), [])
        self.assertEqual(show(1)[0][1], "reason_server_error")
        film.file_fits()
        film.succeeded(700)
        self.assertEqual(show(), [("show", 700)])
        # Without another place the addon does not promise to go on.
        film, show = self.film()
        self.miss(film, 10, 165, usable=2, ahead=False)
        self.assertEqual(show(), [self.LAST_HINT])

    def test_server_that_answers_again(self):
        for reason in ("server-unreachable", "server-error", "pairing-again"):
            film, show = self.film()
            film.report(status.Failure(reason))
            self.assertIn(reason, film.server_answered())
            self.assertEqual(show(), [])
        film.report(status.Failure("cloud-limit"))
        self.assertNotIn("cloud-limit", film.server_answered())
        self.assertEqual(len(show()), 1)
        # What the viewer has read stays.
        film, show = self.film()
        film.report(status.Failure("server-error"))
        show()
        self.assertEqual(
            film.server_answered(), ["server-unreachable", "pairing-again"]
        )

    def test_repeated_exceptions(self):
        film, _ = self.film()
        self.assertEqual([film.crashed() for _ in range(3)], [False, False, True])
        film.succeeded()
        self.assertFalse(film.crashed())

    def test_film_line(self):
        line = status.film_line
        self.assertEqual(
            line(
                "http://host/a/Title.MKV?x=1", 9 * 2**30, 7200, "eac3", "6", "eng", 25.0
            ),
            "film 9216 MiB 7200 s 10.7 Mbit/s mkv audio eac3 6 eng fps 25.000",
        )
        unknown = "film ? MiB ? s ? Mbit/s ? audio ? ? ? fps ?"
        self.assertEqual(
            line("http://host/Title", None, 0, "", None, "", None), unknown
        )
        secret = "Some Title 2026"
        self.assertEqual(
            line(f"http://host/x.{secret}|a.mkv", 0, 0, secret, secret, secret, secret),
            unknown,
        )

    def test_error_names_innermost_own_line_without_message(self):
        def fail():
            raise OSError("private")

        with patch.object(status, "FOLDER", str(Path(__file__).resolve().parent)):
            try:
                fail()
            except OSError as exc:
                line = status.error(exc)
        expected = fail.__code__.co_firstlineno + 1
        self.assertEqual(line, f"error OSError test_subsync_status.py:{expected}")
        self.assertEqual(status.error(OSError("private")), "error OSError ?")

    def test_build_changes_with_texts_but_not_with_bytecode(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "addon"
            shutil.copytree(ADDON, copy, ignore=shutil.ignore_patterns("__pycache__"))
            before = status.build(copy)
            self.assertRegex(before, "^[0-9a-f]{8}$")
            (copy / "__pycache__").mkdir()
            (copy / "__pycache__/status.pyc").write_bytes(b"cache")
            self.assertEqual(status.build(copy), before)
            for name in ("resources/settings.xml", "panel.png"):
                with (copy / name).open("ab") as out:
                    out.write(b"\n")
                after = status.build(copy)
                self.assertNotEqual(after, before)
                before = after

    def test_texts(self):
        english, polish = entries("en_gb"), entries("pl_pl")
        self.assertEqual(set(english), set(polish))
        self.assertLessEqual(set(status.TEXTS.values()), set(english))
        for key, (limit, source, translation) in polish.items():
            self.assertTrue(translation, key)
            self.assertLessEqual(max(len(source), len(translation)), limit, key)
            placeholders = [
                sorted(re.findall(r"\{\w+\}", t)) for t in (source, translation)
            ]
            self.assertEqual(*placeholders, key)

        addon = SimpleNamespace(getLocalizedString=lambda key: polish[key][2])
        gui = SimpleNamespace(Addon=lambda name: addon)
        with patch.dict(sys.modules, {"xbmcaddon": gui}):
            self.assertEqual(
                status.text("hud_moved", shift="+2.7"), "Napisy przesunięte o +2.7 s"
            )

    def test_no_polish_text_in_python(self):
        for path in ADDON.glob("*.py"):
            self.assertNotRegex(path.read_text("utf-8"), "[ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]", path)


if __name__ == "__main__":
    unittest.main()
