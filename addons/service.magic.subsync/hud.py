# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Badges, HUD and failure message on Kodi's video window. None of them takes focus.

One view shows at a time: a new view replaces the present one. Only a success waits
until the viewer could read a failure message. Coordinates are 1920x1080. Every view
stays inside x 96-1824, y 54-1026 and above the subtitles.
"""

import contextlib
import os
import threading
import time

import status
import xbmc
import xbmcgui

VIDEO_WINDOW = 12005
RIGHT, TOP = 1824, 54  # corner of the TV safe area
PANEL_TOP = 150  # below the clock that the skin shows during a pause
MESSAGE_WIDTH = 1100
LINE = 42  # line height of a 32 px font, with reserve

# Names of Arctic Fuse 3. Other skins use their font13 instead.
SMALL, SMALL_SIZE = "font_main_bold", 28
BOLD, REGULAR, SIZE = "font_midi_bold", "font_midi", 32
LARGE, LARGE_SIZE = "font_head_bold", 38  # at least 32 px from ascender to descender

WHITE = "0xFFFFFFFF"
GREEN = "0xFF0B7A3B"
DARK = "0xFF101823"
TEAL = "0xFF88EAD9"
AMBER = "0xFFFFC857"

BADGE_SECONDS = 3
MESSAGE_SECONDS = 12
READING_SECONDS = 8  # a success that comes right after a message waits this long


def log(message):
    xbmc.log("OS-AUTO: " + message, xbmc.LOGINFO)


# Widths in em, at least 5 % above Inter Bold.
EM = {
    char: width
    for width, chars in (
        (0.3, " ijlıíìîïI"),
        (0.45, "t.,:;!'|()/•-fr"),
        (0.61, "akszxàáâãä"),
        (0.63, "cevyçèéêë"),
        (0.72, "0123456789+?BEFJLPRSTZ"),
        (1.1, "mwMWæœÆŒ—…"),
    )
    for char in chars
}


def text_width(text, size):
    """Estimate from above. Kodi does not tell a Python addon how wide a text is."""

    def em(char):
        if ord(char) >= 0x2E80:
            return 1.1
        return EM.get(char, 0.84 if char.isupper() else 0.67)

    return int(sum(map(em, text)) * size) + 1


def line_count(text, size, width):
    """Lines after the word wrap of a Kodi text box, estimated from above."""
    lines, used = 1, 0
    space = text_width(" ", size)
    for word in text.split():
        needed = text_width(word, size)
        if used and used + space + needed > width:
            lines, used = lines + 1, 0
        used += needed + (space if used else 0)
    return lines


def image(name, x, y, width, height, color=WHITE):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    return xbmcgui.ControlImage(x, y, width, height, path, 0, color)


def label(x, y, width, height, text, font, color=WHITE):
    # Alignment 4 centers vertically.
    return xbmcgui.ControlLabel(x, y, width, height, text, font, color, alignment=4)


def text_box(x, y, width, height, text, font, color=WHITE):
    box = xbmcgui.ControlTextBox(x, y, width, height, font, color)
    box.setText(text)
    return box


def background(x, y, width, height, stripe):
    return [
        image("badge.png", x, y, width, height, DARK),
        image("badge.png", x, y, 8, height, stripe),
    ]


class Screen:
    """Own the controls on the video window. Timers and Kodi callbacks may run together."""

    def __init__(self):
        self.lock = threading.RLock()
        self.controls = None
        self.window = None
        self.timer = None
        self.read_until = 0  # time.monotonic() until which a message is being read
        self.next = None  # timer of a view that waits for that

    def show(self, name, build, seconds=None, reading=0):
        """Replace the present view and return the new controls.

        reading: seconds that show_after_message() must leave this view alone.
        Every failure is logged, leaves nothing on the screen and raises RuntimeError.
        """
        with self.lock:
            self.forget_next()
            try:
                controls = build()
                self.remove()
                self.window = xbmcgui.Window(VIDEO_WINDOW)
                # Set before drawing, so that close() also removes half a view.
                self.controls = controls
                self.window.addControls(controls)
                if seconds:
                    self.timer = threading.Timer(seconds, self.remove, [controls])
                    self.timer.daemon = True
                    self.timer.start()
            except Exception as exc:  # noqa: BLE001 - drawing must not reach playback
                self.remove()
                log(f"draw failed {name} {type(exc).__name__}")
                raise RuntimeError("draw failed") from None
            self.read_until = time.monotonic() + reading
            log(f"shown {name}")
            return controls

    def show_after_message(self, name, build, seconds):
        """Like show(), but let the viewer read a failure message first."""
        with self.lock:
            left = self.read_until - time.monotonic()
            if self.controls is None or left <= 0:
                self.show(name, build, seconds)
                return
            self.forget_next()

            def later():
                with self.lock:
                    # close() or another view can come while this waits for the lock.
                    if self.next is timer:
                        self.next = None
                        with contextlib.suppress(RuntimeError):
                            self.show(name, build, seconds)

            timer = threading.Timer(left, later)
            timer.daemon = True
            self.next = timer
            try:
                timer.start()
            except RuntimeError:  # no more threads
                self.show(name, build, seconds)

    def forget_next(self):
        if self.next:
            self.next.cancel()
            self.next = None

    def close(self):
        """Remove the present view and the one that waits."""
        with self.lock:
            self.forget_next()
            self.remove()

    def remove(self, controls=None):
        """Remove the present view, or only the given one if it still shows."""
        with self.lock:
            if self.controls is None:
                return
            if controls is not None and controls is not self.controls:
                return
            if self.timer:
                self.timer.cancel()
                self.timer = None
            controls, self.controls = self.controls, None
            try:
                self.window.removeControls(controls)
            except Exception:  # noqa: BLE001 - one missing control stops the whole call
                for control in controls:
                    with contextlib.suppress(Exception):
                        self.window.removeControl(control)


screen = Screen()


def panel(second, third="", width=0):
    """Build the HUD: title, one line and optionally a second one."""
    title = status.text("hud_title")
    width = 164 + max(
        width,
        text_width(title, SMALL_SIZE),
        text_width(second, SIZE),
        text_width(third, SIZE),
    )
    height = 36 + 2 * LINE + (LINE if third else 0)
    x, y = (1920 - width) // 2, PANEL_TOP
    controls = [
        *background(x, y, width, height, TEAL),
        image("panel.png", x + 34, y + (height - 72) // 2, 72, 72),
        label(x + 132, y + 18, width - 164, LINE, title, SMALL, TEAL),
        label(x + 132, y + 18 + LINE, width - 164, LINE, second, BOLD),
    ]
    if third:
        controls.append(
            label(x + 132, y + 18 + 2 * LINE, width - 164, LINE, third, REGULAR)
        )
    return controls


class Panel:
    """The HUD during a hold. A failure raises RuntimeError, so the caller can use notice()."""

    def __init__(self):
        self.last = None

        def build():
            stages = [status.text(n) for n in status.TEXTS if n.startswith("stage_")]
            widest = max(text_width(stage, SIZE) for stage in stages)
            # Three digits keep the width when the seconds grow.
            counter = status.text("hud_counter", seconds="000")
            widest = max(widest, text_width(counter, SIZE))
            return panel(
                status.text("stage_reading"),
                status.text("hud_counter", seconds=0),
                widest,
            )

        self.controls = screen.show("hud", build)

    def update(self, stage, elapsed):
        """Do nothing when another view has replaced the HUD."""
        with screen.lock:
            if self.last == (stage, elapsed) or screen.controls is not self.controls:
                return
            self.last = (stage, elapsed)
            try:
                self.controls[-2].setLabel(stage)
                self.controls[-1].setLabel(status.text("hud_counter", seconds=elapsed))
            except Exception as exc:  # noqa: BLE001 - drawing must not reach playback
                log(f"draw failed hud {type(exc).__name__}")
                raise RuntimeError("draw failed") from None

    def close(self):
        screen.remove(self.controls)


def notify(build, seconds):
    """Kodi's own notification, for when a view cannot be drawn. Return whether it shows."""
    try:
        xbmcgui.Dialog().notification(
            status.text("hud_title"), build(), time=seconds * 1000, sound=False
        )
    except Exception as exc:  # noqa: BLE001 - drawing must not reach playback
        log(f"draw failed notice {type(exc).__name__}")
        return False
    log("shown notice")
    return True


def notice(stage, elapsed):
    """The stage of a hold without its HUD."""

    def build():
        return f"{stage} • " + status.text("hud_counter", seconds=elapsed)

    notify(build, 4)


class Feedback:
    """Views that close by themselves. No call raises. False: it could not be drawn."""

    def draw(self, name, build):
        """Draw a success now, or after the failure message that shows."""
        try:
            screen.show_after_message(name, build, BADGE_SECONDS)
        except RuntimeError:
            return False
        return True

    def badge(self, name, text_name, **values):
        def build():
            text = status.text(text_name, **values)
            inner = text_width(text, LARGE_SIZE)
            width = 116 + inner
            x = RIGHT - width
            return [
                # The white edge separates the badge from a green or dark picture.
                image("badge.png", x, TOP, width, 76, WHITE),
                image("badge.png", x + 3, TOP + 3, width - 6, 70, GREEN),
                image("badge-check.png", x + 24, TOP + 16, 44, 44),
                label(x + 84, TOP + 12, inner, 52, text, LARGE),
            ]

        return self.draw(name, build)

    def in_sync(self):
        """Green badge: the subtitles need no change."""
        return self.badge("badge", "badge_in_sync")

    def show(self, milliseconds):
        """Green badge after a correction, with the signed movement unless it is 0.0 s."""
        shift = f"{milliseconds / 1000:+.1f}"
        if not float(shift):
            return self.badge("label", "badge_corrected")
        return self.badge(
            f"label ms {milliseconds:.0f}", "badge_corrected_by", shift=shift
        )

    def moved(self, milliseconds):
        """HUD after a large correction, with the signed movement."""

        def build():
            shift = f"{milliseconds / 1000:+.1f}"
            return panel(status.text("hud_moved", shift=shift))

        return self.draw("hud moved", build)

    def failure(self, reason, outlook):
        """Failure message. Both are names in status.TEXTS: reason_... and failure_..."""

        def build():
            why, then = status.text(reason), status.text(outlook)
            inner = MESSAGE_WIDTH - 72
            # The last line of a text box needs a little more than one line height.
            first = LINE * line_count(why, SIZE, inner) + 10
            second = LINE * line_count(then, SIZE, inner) + 10
            x, y = (1920 - MESSAGE_WIDTH) // 2, PANEL_TOP
            height = 48 + LINE + first + second
            title = status.text("hud_title")
            return [
                *background(x, y, MESSAGE_WIDTH, height, AMBER),
                label(x + 40, y + 20, inner, LINE, title, SMALL, AMBER),
                text_box(x + 40, y + 24 + LINE, inner, first, why, BOLD),
                text_box(x + 40, y + 28 + LINE + first, inner, second, then, REGULAR),
            ]

        try:
            screen.show(reason, build, MESSAGE_SECONDS, READING_SECONDS)
        except RuntimeError:
            return notify(lambda: status.text(reason), MESSAGE_SECONDS)
        return True

    def close(self):
        """Clear the screen, including the HUD: playback has stopped or changed."""
        screen.close()
