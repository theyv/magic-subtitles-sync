# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Scene of docs/images/subtitle-sync.gif, drawn with Cinetic Studio. See README.md here.

Two clocks: t is the time of the animation, film_time(t) stands still during the hold.
The speech repeats with the length of the film part, so the last frame runs into the first.
"""

import argparse
import math
import re
import sys
from pathlib import Path

import numpy as np
import skia as sk

ADDON = Path(__file__).resolve().parents[2] / "addons" / "service.magic.subsync"
WIDTH, HEIGHT, FPS = 960, 540, 25
FILM = 392  # height of the picture; the two tracks are below it

LATE = 1.3  # seconds; below 2 s the add-on shows the badge, above it a panel
HOLD, RESUME = 4.4, 7.8  # the add-on pauses the film
SCAN = (4.7, 6.3)
SLIDE = (6.4, 7.4)
BADGE = (8.0, 11.0)  # 3 seconds, as in hud.py
LOOP = 9.2  # length of the film part
SECONDS = LOOP + RESUME - HOLD

FOX, OWL = 0xFFFF9D5C, 0xFF7DB7FF
LINES = (
    (0.6, 2.0, FOX, "Is that cheese?"),
    (2.6, 4.0, OWL, "It's the moon."),
    (5.0, 6.4, FOX, "Can I try it?"),
    (7.0, 8.4, OWL, "Please don't."),
)

# Colors and sizes of hud.py. HUD enlarges its 1920x1080 layout for a small picture.
WHITE, GREEN, DARK, TEAL = 0xFFFFFFFF, 0xFF0B7A3B, 0xFF101823, 0xFF88EAD9
HUD = 0.8

HEAD, PER_SECOND = 400, 100  # x of the present moment; pixels per second
SPEECH, SUBTITLES, ROW = 408, 480, 44


def film_time(t):
    return t if t < HOLD else max(HOLD, t - (RESUME - HOLD))


def paint(color, alpha=1.0, stroke=0.0):
    p = sk.Paint(AntiAlias=True, Color=color)
    p.setAlphaf(max(0.0, min(1.0, alpha)))
    if stroke:
        p.setStyle(sk.Paint.kStroke_Style)
        p.setStrokeWidth(stroke)
        p.setStrokeCap(sk.Paint.kRound_Cap)
        p.setStrokeJoin(sk.Paint.kRound_Join)
    return p


def addon_texts():
    """English texts of the add-on, so that the animation cannot show other words."""
    po = ADDON / "resources/language/resource.language.en_gb/strings.po"
    found = re.findall(r'msgctxt "#(\d+)"\nmsgid "(.*)"', po.read_text("utf-8"))
    return {int(number): text for number, text in found}


class Outlines:
    """One outline per glyph. getPaths() of skia-python 144.1 on macOS leaves out the space,
    and lettering.py then gives each later letter the position of the one before it."""

    def __init__(self, font):
        self.font = font

    def getPaths(self, glyphs):  # noqa: N802 - name of Skia
        return [self.font.getPath(glyph) for glyph in glyphs]


def use_outlines(lettering):
    instance = lettering._instance

    def with_outlines(*args):
        shaper, font, em = instance(*args)
        return shaper, Outlines(font), em

    lettering._instance = with_outlines


class Scene:
    def __init__(self, stage, lettering, font):
        use_outlines(lettering)
        self.stage, self.lettering, self.font = stage, lettering, str(font)
        self.texts = addon_texts()
        self.panel = sk.Image.open(str(ADDON / "panel.png"))
        self.check = sk.Image.open(str(ADDON / "badge-check.png"))

    def text(self, c, text, x, y, size, color=WHITE, weight=600, align=0.0, edge=0.0, alpha=1.0):
        """One line, centered vertically around y by the height of its capitals."""
        path = self.shape(text, weight).place(size, x, y + size * 0.36, align=align).path
        if edge:
            c.drawPath(path, paint(0xFF000000, alpha, edge))
        c.drawPath(path, paint(color, alpha))

    def shape(self, text, weight):
        return self.lettering.shape(self.font, text, axes={"wght": weight, "opsz": 14})

    def width(self, text, size, weight):
        return self.shape(text, weight).width(size)

    def __call__(self, t, _frame):
        surface = sk.Surface(WIDTH, HEIGHT)
        c = surface.getCanvas()
        now = film_time(t)
        moved = self.stage.travel(t, *SLIDE)
        late = LATE * (1 - moved)
        c.save()
        c.clipRect(sk.Rect.MakeWH(WIDTH, FILM))
        self.film(c, now)
        for start, end, _, words in LINES:
            if start + late <= now < end + late:
                self.text(c, words, WIDTH / 2, 358, 32, align=0.5, edge=6)
        c.restore()
        self.tracks(c, t, now, late, moved)
        if HOLD <= t < RESUME:
            self.waiting(c, t)
        if BADGE[0] <= t < BADGE[1]:
            self.badge(c)
        return surface.makeImageSnapshot().toarray(colorType=sk.kRGBA_8888_ColorType)[:, :, :3].copy()

    # The invented film

    def film(self, c, now):
        c.clear(0xFF17233F)
        for x, y, r in ((70, 60, 2), (170, 120, 1.5), (300, 40, 2), (610, 50, 1.5),
                        (860, 130, 2), (900, 210, 1.5), (100, 210, 1.5), (760, 80, 2)):
            c.drawCircle(x, y, r, paint(0xFFC9D6F2))
        for r, color in ((112, 0xFF1D2C4D), (92, 0xFF26385C), (72, 0xFFF6E7B4)):
            c.drawCircle(480, 212, r, paint(color))
        for x, y, r in ((455, 236, 11), (505, 250, 8), (512, 200, 14)):
            c.drawCircle(x, y, r, paint(0xFFE6D296))
        c.drawOval(sk.Rect.MakeXYWH(-200, 296, 1360, 300), paint(0xFF22403F))
        speaker = {color: 0.0 for color in (FOX, OWL)}
        for start, end, color, _ in LINES:
            if start <= now < end:
                fade = min(1, (now - start) / 0.12, (end - now) / 0.12)
                speaker[color] = fade * (0.35 + 0.65 * abs(math.sin((now - start) * 11)))
                self.voice(c, now, color, fade)
        blink = now % 4.6 > 4.45
        self.fox(c, 235, 316, speaker[FOX], blink)
        self.owl(c, 725, 316, speaker[OWL], blink)

    def voice(self, c, now, color, fade):
        x, side = (313, 1) if color == FOX else (668, -1)
        for i in range(3):
            r = 16 + 15 * i
            p = paint(color, fade * (0.45 + 0.55 * math.sin(now * 9 - i * 1.3) ** 2), 5)
            box = sk.Rect.MakeLTRB(x - r, 236 - r, x + r, 236 + r)
            c.drawArc(box, -38 if side > 0 else 142, 76, False, p)

    def fox(self, c, x, y, mouth, blink):
        c.save()
        c.translate(x, y)
        tail = sk.Path()
        tail.moveTo(-28, -8)
        tail.cubicTo(-110, 6, -112, -74, -70, -86)
        tail.cubicTo(-78, -48, -50, -38, -22, -42)
        c.drawPath(tail, paint(0xFFE07A38))
        c.drawCircle(-73, -79, 9, paint(0xFFFFF1E2))
        c.drawRoundRect(sk.Rect.MakeXYWH(-36, -72, 72, 76), 34, 34, paint(0xFFE07A38))
        c.drawOval(sk.Rect.MakeXYWH(-4, -56, 32, 54), paint(0xFFFFF1E2))
        for ear in (((-30, -100), (-26, -142), (0, -116)), ((8, -118), (32, -142), (36, -100))):
            path = sk.Path()
            path.addPoly([sk.Point(*p) for p in ear], True)
            c.drawPath(path, paint(0xFFE07A38))
        jaw = sk.Path()
        drop = 20 * mouth
        jaw.addPoly([sk.Point(16, -80), sk.Point(62, -76 + drop), sk.Point(18, -62 + drop / 2)], True)
        c.drawPath(jaw, paint(0xFF7A2E1C))
        c.drawCircle(2, -92, 35, paint(0xFFE07A38))
        snout = sk.Path()
        snout.addPoly([sk.Point(20, -106), sk.Point(74, -82), sk.Point(14, -70)], True)
        c.drawPath(snout, paint(0xFFFFF1E2))
        c.drawCircle(72, -83, 6, paint(0xFF1A1A22))
        self.eye(c, 16, -102, 5.5, blink)
        c.restore()

    def owl(self, c, x, y, mouth, blink):
        c.save()
        c.translate(x, y)
        c.drawRoundRect(sk.Rect.MakeXYWH(-48, -20, 96, 60), 10, 10, paint(0xFF5B4636))
        c.drawOval(sk.Rect.MakeXYWH(-48, -28, 96, 18), paint(0xFF7A604A))
        for side in (-1, 1):
            ear = sk.Path()
            ear.addPoly([sk.Point(46 * side, -100), sk.Point(44 * side, -146), sk.Point(8 * side, -124)], True)
            c.drawPath(ear, paint(0xFF4C7FC4))
        c.drawRoundRect(sk.Rect.MakeXYWH(-48, -132, 96, 112), 46, 46, paint(0xFF4C7FC4))
        c.drawOval(sk.Rect.MakeXYWH(-30, -74, 50, 50), paint(0xFFCFE2FB))
        c.drawOval(sk.Rect.MakeXYWH(24, -84, 28, 58), paint(0xFF3A66A3))
        for ex in (-26, 16):
            c.drawCircle(ex, -98, 21, paint(0xFFF3F8FF))
            self.eye(c, ex - 5, -97, 8, blink)
        drop = 20 * mouth
        for color, points in ((0xFF7A2E1C, ((-14, -84), (4, -84), (-8, -72 + drop))),
                              (0xFFFFC857, ((-18, -88), (6, -88), (-16, -70)))):
            beak = sk.Path()
            beak.addPoly([sk.Point(*p) for p in points], True)
            c.drawPath(beak, paint(color))
        c.restore()

    def eye(self, c, x, y, r, blink):
        if blink:
            c.drawLine(x - r, y, x + r, y, paint(0xFF1A1A22, 1, 3))
        else:
            c.drawCircle(x, y, r, paint(0xFF1A1A22))
            c.drawCircle(x + r / 3, y - r / 3, r / 3, paint(WHITE))

    # Speech and subtitles on a time axis

    def tracks(self, c, t, now, late, moved):
        c.drawRect(sk.Rect.MakeLTRB(0, FILM, WIDTH, HEIGHT), paint(DARK))
        for y in (SPEECH, SUBTITLES):
            c.drawRect(sk.Rect.MakeXYWH(0, y, WIDTH, ROW), paint(0xFF1B2738))
        # A new subtitle file comes at the start of each round.
        shown = min(1, t / 0.4, max(0, (SECONDS - t - 0.1) / 0.4))
        scan = self.stage.phase(t, *SCAN)
        beam = 130 + scan * (WIDTH - 130)
        for turn in (-1, 0, 1):
            for start, end, color, words in LINES:
                x = HEAD + (start + turn * LOOP - now) * PER_SECOND
                w = (end - start) * PER_SECOND
                if x < WIDTH and x + w > 0:
                    self.wave(c, x, w, color, start)
                if turn < 0:
                    continue
                sx = x + late * PER_SECOND
                if x < WIDTH and sx + w > 0:
                    link = sk.Path()
                    top, bottom = SPEECH + ROW, SUBTITLES
                    link.addPoly([sk.Point(x, top), sk.Point(x + w, top),
                                  sk.Point(sx + w, bottom), sk.Point(sx, bottom)], True)
                    found = self.stage.phase(beam, x + w / 2, x + w / 2 + 60) if scan else 0
                    c.drawPath(link, paint(color, 0.5 * found * shown))
                if sx < WIDTH and sx + w > 0:
                    box = sk.Rect.MakeXYWH(sx, SUBTITLES + 5, w, ROW - 10)
                    c.drawRoundRect(box, 7, 7, paint(color, shown))
                    c.save()
                    c.clipRect(sk.Rect.MakeXYWH(sx + 8, SUBTITLES, w - 16, ROW))
                    self.text(c, words, sx + 10, SUBTITLES + ROW / 2, 16, DARK, alpha=shown)
                    c.restore()
        c.drawRect(sk.Rect.MakeLTRB(0, FILM, 118, HEIGHT), paint(DARK))
        self.text(c, "Speech", 14, SPEECH + ROW / 2, 20)
        self.text(c, "Subtitles", 14, SUBTITLES + ROW / 2, 20)
        c.drawLine(HEAD, FILM + 8, HEAD, HEIGHT - 8, paint(WHITE, 1, 3))
        if 0 < scan < 1:
            c.drawRect(sk.Rect.MakeXYWH(beam - 46, SPEECH, 46, ROW), paint(TEAL, 0.28))
            c.drawRect(sk.Rect.MakeXYWH(beam - 4, SPEECH - 4, 4, ROW + 8), paint(TEAL))

    def wave(self, c, x, w, color, seed):
        for i in range(int(w // 7)):
            level = 0.3 + 0.7 * abs(math.sin(i * 1.7 + seed) * math.cos(i * 0.45 + seed * 2))
            h = level * (ROW - 10)
            c.drawRoundRect(
                sk.Rect.MakeXYWH(x + 7 * i + 1, SPEECH + (ROW - h) / 2, 4, h), 2, 2, paint(color)
            )

    # The views of hud.py

    def waiting(self, c, t):
        """panel() of hud.py: title, stage and counter."""
        stage = self.texts[32023 if t < SLIDE[0] else 32026]
        counter = self.texts[32027].replace("{seconds}", str(int(t - HOLD)))
        width = 164 + self.width(self.texts[32023], 32, 700) + 10
        c.save()
        c.translate((WIDTH - width * HUD) / 2, 14)
        c.scale(HUD, HUD)
        c.drawRect(sk.Rect.MakeWH(width, 162), paint(DARK))
        c.drawRect(sk.Rect.MakeWH(8, 162), paint(TEAL))
        c.drawImageRect(self.panel, sk.Rect.MakeXYWH(34, 45, 72, 72), SMOOTH)
        self.text(c, self.texts[32021], 132, 39, 28, TEAL, 700)
        self.text(c, stage, 132, 81, 32, WHITE, 700)
        self.text(c, counter, 132, 123, 32, WHITE, 400)
        c.restore()

    def badge(self, c):
        """badge() of hud.py: white edge, green field, check mark and text."""
        text = self.texts[32036].replace("{shift}", f"{-LATE:+.1f}")
        width = 116 + self.width(text, 38, 700)
        c.save()
        c.translate(WIDTH - 24 - width * HUD, 22)
        c.scale(HUD, HUD)
        c.drawRect(sk.Rect.MakeWH(width, 76), paint(WHITE))
        c.drawRect(sk.Rect.MakeXYWH(3, 3, width - 6, 70), paint(GREEN))
        c.drawImageRect(self.check, sk.Rect.MakeXYWH(24, 16, 44, 44), SMOOTH)
        self.text(c, text, 84, 38, 38, WHITE, 700)
        c.restore()


SMOOTH = sk.SamplingOptions(sk.FilterMode.kLinear, sk.MipmapMode.kLinear)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio", type=Path, required=True, help="scripts folder of Cinetic Studio")
    parser.add_argument("--font", type=Path, required=True, help="InterVariable.ttf")
    parser.add_argument("--movie", type=Path, help="new MP4 file")
    parser.add_argument("--still", type=float, nargs="+", default=[], help="seconds to draw as PNG")
    parser.add_argument("--stills", type=Path, default=Path("."), help="folder for the PNG files")
    options = parser.parse_args()
    sys.path.insert(0, str(options.studio.resolve()))
    import lettering
    import stage

    scene = Scene(stage, lettering, options.font)
    for t in options.still:
        picture = np.dstack([scene(t, 0), np.full((HEIGHT, WIDTH), 255, np.uint8)])
        image = sk.Image.fromarray(picture, colorType=sk.kRGBA_8888_ColorType)
        image.save(str(options.stills / f"still-{t:05.2f}.png"), sk.kPNG)
    if options.movie:
        stage.render(scene, options.movie, SECONDS, WIDTH, HEIGHT, FPS, crf=4, threads=2)


if __name__ == "__main__":
    main()
