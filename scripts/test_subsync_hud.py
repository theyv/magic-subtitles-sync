# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check size, place, text fit and lifetime of every view without Kodi."""

import importlib.util
import re
import sys
import threading
import unicodedata
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/service.magic.subsync"

# Advance widths of Inter Bold in 1/100 em. Inter Regular is narrower.
WIDTHS = {
    char: width
    for width, chars in {
        24: " ",
        28: "ijlłıI",
        34: ".,:;!'",
        37: "t",
        39: "()/",
        41: "fr",
        47: "-•",
        50: "–",
        58: "sL?zakxJ",
        60: "cFevy",
        63: "oEøhnubdgpqđ",
        67: "PBRSZßT0123456789",
        68: "+",
        74: "DKUYCX",
        78: "AGHVNOQ",
        85: "w",
        93: "mæM",
        104: "œ—W",
    }.items()
    for char in chars
}
MARGIN = 1.05  # for kerning, rounding and a slightly wider font
SIZES = {
    "font_main_bold": 28,
    "font_midi_bold": 32,
    "font_midi": 32,
    "font_head_bold": 38,
}
SUBTITLES = 760  # leaves room for four subtitle lines above y 1026


def load(name):
    spec = importlib.util.spec_from_file_location(name, ADDON / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def texts(path):
    """Read one language as Kodi does: an empty translation falls back to English."""
    return {
        int(key): (int(limit), translation or source)
        for limit, key, source, translation in re.findall(
            r'^#\. .+ Max (\d+) characters\.\nmsgctxt "#(\d+)"\nmsgid "(.+)"\nmsgstr "(.*)"$',
            path.read_text("utf-8"),
            re.MULTILINE,
        )
    }


LANGUAGES = {
    path.parent.name.rsplit(".", 1)[-1]: texts(path)
    for path in sorted(ADDON.glob("resources/language/*/strings.po"))
}


def filled(limit, text):
    """A text as long as its limit allows, so that a later translation fits too."""
    keep = "".join(re.findall(r"\{\w+\}", text))
    words = keep + " Untertitel werden abgeglichen" * 20
    return words[: limit - 1].rstrip().ljust(limit, "n")


LANGUAGES["longest"] = {
    key: (limit, filled(limit, text))
    for key, (limit, text) in LANGUAGES["en_gb"].items()
}


def measure(text, size):
    em = sum(
        WIDTHS.get(char) or WIDTHS.get(unicodedata.normalize("NFD", char)[0], 110)
        for char in text
    )
    return em / 100 * size * MARGIN


def lines(text, size, width):
    count, line = 1, ""
    for word in text.split():
        longer = f"{line} {word}".strip()
        if line and measure(longer, size) > width:
            count, line = count + 1, word
        else:
            line = longer
    return count


class Control:
    def __init__(self, kind, x, y, width, height, *args, **kwargs):
        self.kind = kind
        self.box = (x, y, x + width, y + height)
        self.width, self.height = width, height
        self.text = self.font = self.path = None
        if kind == "image":
            self.path, _, self.color = args
        elif kind == "label":
            self.text, self.font, self.color = args
        else:
            self.font, self.color = args

    def setLabel(self, text):
        self.text = text

    setText = setLabel


class Window:
    def __init__(self):
        self.live = []
        self.fail_after = None

    def addControls(self, controls):
        for i, control in enumerate(controls):
            if i == self.fail_after:
                raise RuntimeError("private")
            self.live.append(control)

    def removeControl(self, control):
        if control not in self.live:
            raise RuntimeError("Control does not exist in window")
        self.live.remove(control)

    def removeControls(self, controls):
        for control in controls:
            self.removeControl(control)


class Timer:
    def __init__(self, seconds, run, args=()):
        self.seconds, self.run, self.args = seconds, run, args
        self.start, self.cancel = Mock(), Mock()

    def fire(self):
        self.run(*self.args)


class TestHud(unittest.TestCase):
    def setUp(self):
        self.window = Window()
        self.logs = []
        self.language = LANGUAGES["en_gb"]
        self.timers = []
        self.gui = SimpleNamespace(
            Window=lambda number: self.window,
            ControlImage=lambda *a, **k: Control("image", *a, **k),
            ControlLabel=lambda *a, **k: Control("label", *a, **k),
            ControlTextBox=lambda *a, **k: Control("box", *a, **k),
            Dialog=Mock(),
        )
        modules = {
            "xbmc": SimpleNamespace(
                log=lambda message, level: self.logs.append(message), LOGINFO=1
            ),
            "xbmcaddon": SimpleNamespace(
                Addon=lambda name: SimpleNamespace(
                    getLocalizedString=lambda key: self.language[key][1]
                )
            ),
            "xbmcgui": self.gui,
            "status": load("status"),
        }
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.status = modules["status"]
        self.hud = load("hud")
        self.feedback = self.hud.Feedback()

        def timer(*args):
            self.timers.append(Timer(*args))
            return self.timers[-1]

        patcher = patch.object(threading, "Timer", timer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def shown(self):
        return [control.text for control in self.window.live if control.text]

    def views(self):
        """Draw every view with every text that it can show."""
        self.feedback.close()
        self.assertTrue(self.feedback.in_sync())
        yield "in_sync"
        for shift in (0, 400, -1999):
            self.assertTrue(self.feedback.show(shift))
            yield f"show {shift}"
        for shift in (2700, -12345.6, 754321):
            self.assertTrue(self.feedback.moved(shift))
            yield "moved"
        panel = self.hud.Panel()
        for name in self.status.TEXTS:
            if name.startswith("stage_"):
                panel.update(self.status.text(name), 60)
                yield name
        endings = [n for n in self.status.TEXTS if n.startswith("failure_")]
        reasons = [n for n in self.status.TEXTS if n.startswith("reason_")]
        for reason in reasons:
            for ending in endings:
                self.assertTrue(self.feedback.failure(reason, ending))
                yield f"{reason} {ending}"

    def test_every_language_fits_inside_the_safe_area(self):
        self.assertEqual(len(LANGUAGES), 9)
        for locale, language in LANGUAGES.items():
            self.language = language
            for view in self.views():
                with self.subTest(locale=locale, view=view):
                    self.check_layout()

    def check_layout(self):
        live = self.window.live
        frame = live[0]
        # The last large fill lies directly behind the text.
        back = [
            control
            for control in live
            if control.path and Path(control.path).name == "badge.png"
            if control.width > 8
        ][-1]
        self.assertTrue(back.color.startswith("0xFF"), "background must be opaque")
        written = [control for control in live if control.text]
        self.assertTrue(written)
        for control in live:
            left, top, right, bottom = control.box
            self.assertTrue(96 <= left < right <= 1824, control.box)
            self.assertTrue(54 <= top < bottom <= SUBTITLES, control.box)
            self.assertTrue(frame.box[0] <= left and right <= frame.box[2])
            self.assertTrue(frame.box[1] <= top and bottom <= frame.box[3])
            if control.path:
                self.assertTrue(Path(control.path).is_file(), control.path)
        for control in written:
            size = SIZES[control.font]
            self.assertGreaterEqual(contrast(control.color, back.color), 4.5)
            if control.kind == "label":
                rows = 1
                self.assertLessEqual(measure(control.text, size), control.width)
            else:
                rows = lines(control.text, size, control.width)
            # Inter needs 1.21 em for each line.
            self.assertLessEqual(rows * size * 1.21, control.height, control.text)
        for above, below in zip(written, written[1:]):
            self.assertLessEqual(above.box[3], below.box[1])

    def test_badges_are_large_green_and_at_the_top_right(self):
        for draw, *shift in (
            (self.feedback.in_sync,),
            (self.feedback.show, 0),
            (self.feedback.show, -400),
        ):
            draw(*shift)
            frame, back, *_, text = self.window.live
            self.assertEqual((frame.box[2], frame.box[1]), (1824, 54))
            red, green, blue = bytes.fromhex(back.color[4:])
            self.assertGreater(green, 1.5 * max(red, blue))
            # Inter has 0.94 em from ascender to descender; 60 % of 52 px is 31.2.
            self.assertGreaterEqual(SIZES[text.font] * 0.94, 32)
            self.assertEqual(self.timers[-1].seconds, 3)

    def test_small_correction_shows_its_value(self):
        plain = "Subtitles corrected"
        for shift, text, line in (
            (400, plain + " by +0.4 s", "label ms 400"),
            (-1250, plain + " by -1.2 s", "label ms -1250"),
            (1999, plain + " by +2.0 s", "label ms 1999"),
            (51, plain + " by +0.1 s", "label ms 51"),
            (49, plain, "label"),
            (-49, plain, "label"),
            (0, plain, "label"),
        ):
            with self.subTest(shift=shift):
                self.feedback.show(shift)
                self.assertEqual(self.shown(), [text])
                self.assertEqual(self.logs[-1], "OS-AUTO: shown " + line)

    def test_views_replace_each_other_and_old_timers_do_nothing(self):
        panel = self.hud.Panel()
        self.feedback.moved(-2700)
        self.assertEqual(
            self.shown(), ["Subtitle synchronization", "Subtitles moved by -2.7 s"]
        )
        panel.update("late", 5)
        panel.close()
        self.assertNotIn("late", self.shown())
        self.assertTrue(self.window.live)
        self.feedback.show(0)
        self.feedback.show(0)
        moved, first, second = self.timers
        moved.fire()
        first.fire()
        self.assertEqual(self.shown(), ["Subtitles corrected"])
        first.cancel.assert_called_once()
        second.fire()
        self.assertEqual(self.window.live, [])
        self.feedback.failure("reason_no_match", "failure_keeps_trying")
        self.assertTrue(10 <= self.timers[-1].seconds <= 15)
        self.hud.Panel()
        self.timers[-1].fire()
        self.assertIn("Reading a piece of the audio", self.shown())
        self.feedback.close()
        self.assertEqual(self.window.live, [])
        self.assertEqual(
            self.logs,
            [
                f"OS-AUTO: shown {name}"
                for name in (
                    "hud",
                    "hud moved",
                    "label",
                    "label",
                    "reason_no_match",
                    "hud",
                )
            ],
        )

    def test_success_waits_until_the_message_is_read(self):
        clock = [100.0]
        patcher = patch.object(
            self.hud, "time", SimpleNamespace(monotonic=lambda: clock[0])
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        def message():
            self.feedback.close()
            self.feedback.failure("reason_server_error", "failure_keeps_timing")
            clock[0] += 2
            self.assertTrue(self.feedback.in_sync())
            self.assertIn("The home server did not return a result.", self.shown())
            return self.timers[-1]

        waiting = message()
        self.assertEqual(waiting.seconds, 6)
        clock[0] += 6
        waiting.fire()
        self.assertEqual(self.shown(), ["Subtitles in sync"])
        self.assertEqual(self.timers[-1].seconds, 3)
        # Another view, or the end of playback, cancels it, even when it is due.
        for end in (self.feedback.close, self.hud.Panel):
            waiting = message()
            end()
            before = self.shown()
            waiting.cancel.assert_called_once()
            waiting.fire()
            self.assertEqual(self.shown(), before)
        # Later there is nothing to wait for.
        message()
        clock[0] += 7
        self.feedback.moved(3000)
        self.assertIn("Subtitles moved by +3.0 s", self.shown())

    def test_message_that_cannot_be_drawn_becomes_a_notification(self):
        self.window.fail_after = 2
        notification = self.gui.Dialog.return_value.notification
        self.assertTrue(self.feedback.failure("reason_no_match", "failure_final_file"))
        self.assertIn("No reliable match", notification.call_args.args[1])
        self.assertEqual(
            self.logs,
            [
                "OS-AUTO: draw failed reason_no_match RuntimeError",
                "OS-AUTO: shown notice",
            ],
        )
        self.gui.Dialog.side_effect = RuntimeError("private")
        self.assertFalse(self.feedback.failure("reason_no_match", "failure_final_file"))
        self.assertEqual(self.logs[-1], "OS-AUTO: draw failed notice RuntimeError")

    def test_drawing_errors_are_logged_and_leave_nothing(self):
        self.feedback.show(0)
        self.window.fail_after = 2
        self.assertFalse(self.feedback.in_sync())
        self.assertEqual(self.window.live, [])
        with self.assertRaises(RuntimeError):
            self.hud.Panel()
        self.assertEqual(self.window.live, [])
        self.window.fail_after = None
        with patch.object(threading, "Timer", side_effect=RuntimeError("private")):
            self.assertFalse(self.feedback.moved(3000))
        self.assertEqual(self.window.live, [])
        panel = self.hud.Panel()
        panel.controls[-1].setLabel = Mock(side_effect=ValueError("private"))
        with self.assertRaises(RuntimeError):
            panel.update("stage", 1)
        # A control that Kodi has already dropped does not keep the others alive.
        self.window.live.pop(1)
        panel.close()
        self.assertEqual(self.window.live, [])
        self.gui.Dialog.side_effect = RuntimeError("private")
        self.hud.notice("stage", 4)
        self.assertEqual(
            [line for line in self.logs if "shown" not in line],
            [
                "OS-AUTO: draw failed badge RuntimeError",
                "OS-AUTO: draw failed hud RuntimeError",
                "OS-AUTO: draw failed hud moved RuntimeError",
                "OS-AUTO: draw failed hud ValueError",
                "OS-AUTO: draw failed notice RuntimeError",
            ],
        )


def contrast(first, second):
    def luminance(color):
        parts = [part / 255 for part in bytes.fromhex(color[4:])]
        red, green, blue = (
            p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts
        )
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    dark, light = sorted((luminance(first), luminance(second)))
    return (light + 0.05) / (dark + 0.05)


if __name__ == "__main__":
    unittest.main()
