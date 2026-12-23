# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Offline checks for subtitle timing and decisions. No media or account needed."""

import importlib.util
import unittest
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "addons/service.magic.subsync/align.py"
spec = importlib.util.spec_from_file_location("align", path)
align = importlib.util.module_from_spec(spec)
spec.loader.exec_module(align)


class TestTiming(unittest.TestCase):
    def test_budget_across_episodes(self):
        quota = align.SyncBudget()
        for i in range(26):
            quota.observe(1000 + i * 120, 202, {})
        self.assertFalse(quota.available(4050, 4))
        self.assertTrue(quota.available(4050))
        for i in range(4):
            quota.observe(4100 + i, 202, {})
        self.assertFalse(quota.available(4599))
        self.assertTrue(quota.available(4600))

    def test_server_limits_and_retry(self):
        q = align.SyncBudget()
        t = 1800000000
        q.observe(
            t, 202, {"X-RateLimit-Remaining": "2", "X-RateLimit-Reset": str(t + 80)}
        )
        self.assertFalse(q.available(t + 1, 4))
        self.assertTrue(q.available(t + 2))
        self.assertTrue(q.available(t + 80, 4))
        q.observe(t + 90, 429, {"Retry-After": "110"})
        self.assertFalse(q.available(t + 199))
        self.assertTrue(q.available(t + 200))
        self.assertEqual(len(q.jobs), 1)

    def test_multiple_offsets(self):
        raw = b"1\n00:00:01,001 --> 00:00:02,002\nA\n\n2\n00:03:00,000 --> 00:03:02,000\nB\n\n3\n00:06:00,000 --> 00:06:02,000\nC"
        updated = align.shift(raw, [(0, 0), (120000, 500), (300000, 1000)])
        self.assertEqual(
            align.timings(updated), [(1001, 2002), (180500, 182500), (361000, 363000)]
        )
        self.assertIn(b"\nB\n", updated)
        self.assertEqual(align.shift(raw, [(0, 0)]), raw)

    def test_non_ascii(self):
        s = "Dialogue: 0,0:00:01.23,0:00:03.44,Default,,0,0,0,,Żółw".encode()
        self.assertEqual(
            align.shift(s, [(0, -310)]),
            s.replace(b"1.23", b"0.92").replace(b"3.44", b"3.13"),
        )

    def test_webvtt(self):
        raw = b"WEBVTT\n\n00:01.010 --> 00:02.000 line:10%\nA"
        self.assertIn(
            b"00:00.000 --> 00:00.990 line:10%", align.shift(raw, [(0, -2000)])
        )

    def test_ssa_preserves_comments_and_format(self):
        comment = b"  Comment: 0,0:00:01.20,0:00:03.44,Default,,0,0,0,,Comment"
        line = b"Dialogue: Marked=0,0:00:01.20,0:00:03.44,Default,,0,0,0,,Line"
        original = comment + b"\r\n" + line
        changed = align.shift(original, [(0, 320)])
        self.assertEqual(align.timings(changed), [(1520, 3760)])
        self.assertTrue(changed.startswith(comment + b"\r\n"))
        raw = b"\xef\xbb\xbf00:00:00,000 --> 00:00:01,000\r\nA"
        self.assertEqual(align.timings(align.shift(raw, [(0, 100)])), [(100, 1100)])

    def test_ratio_in_every_format(self):
        ratio = 25025 / 24000  # 10:00 becomes 10:25.625, 58:00 becomes 1:00:28.625
        srt = "1\n00:10:00,000 --> 00:10:02,000\n%s\n\n2\n00:58:00,000 --> 00:58:02,000\n%s\n"
        styled = "Dialogue: %s,0:10:00.00,0:10:02.00,Default,,0,0,0,,%s\nDialogue: %s,0:58:00.00,0:58:02.00,Default,,0,0,0,,%s\n"
        polish, thai = "Zażółć gęślą jaźń", "สวัสดีครับ"
        files = {
            "srt": srt % (polish, thai),
            "webvtt": "WEBVTT\n\n" + srt.replace(",", ".") % (polish, thai),
            "webvtt without hours": "WEBVTT\n\n10:00.000 --> 10:02.000 line:90%\nA\n\n58:00.000 --> 58:02.000\nB\n",
            "ass": "[Events]\n" + styled % ("0", polish, "0", thai),
            "ssa": "[Events]\n" + styled % ("Marked=0", polish, "Marked=0", thai),
        }
        times = [(600000, 602000), (3480000, 3482000)]
        for name, text in files.items():
            for bom in (b"", b"\xef\xbb\xbf"):
                for end in ("\n", "\r\n"):
                    with self.subTest(name=name, bom=bom, end=end):
                        raw = bom + text.replace("\n", end).encode()
                        self.assertEqual(align.timings(raw), times)
                        moved = align.timings(align.shift(raw, [(0, 0)], ratio))
                        wanted = align.scale(times, ratio)
                        self.assertEqual(len(moved), len(wanted))
                        for one, two in zip(moved, wanted):
                            self.assertLessEqual(abs(one[0] - two[0]), 5)
                            self.assertLessEqual(abs(one[1] - two[1]), 5)
                        # Everything except the times stays as it was, byte for byte.
                        rest = align.TIMING.sub(b"", align.shift(raw, [(0, 0)], ratio))
                        self.assertEqual(rest, align.TIMING.sub(b"", raw))
        self.assertIn(
            b"01:00:28.625 --> 01:00:30.710",
            align.shift(files["webvtt without hours"].encode(), [(0, 0)], ratio),
        )
        cp1250 = (srt % (polish, polish)).encode("cp1250")
        self.assertEqual(
            align.shift(cp1250, [(0, 0)], ratio).decode("cp1250"),
            align.shift((srt % (polish, polish)).encode(), [(0, 0)], ratio).decode(),
        )
        for raw in (
            files["srt"].encode("utf-16"),
            files["ass"].encode("utf-16-le"),
            b"{1}{1}23.976\n{14385}{14433}Frames\n",
            b"[6000][6020]Tenths\n",
        ):
            self.assertEqual(align.timings(raw), [])
            self.assertEqual(align.shift(raw, [(0, 500)], ratio), raw)

    def test_ratio_with_steps(self):
        raw = b"1\n00:00:01,000 --> 00:00:02,000\nA\n\n2\n00:20:00,000 --> 00:20:02,000\nB\n"
        # The boundary is a scaled time: 1200 s becomes 1250 s.
        for edge, start in ((1250000, 1250700), (1250001, 1249500)):
            changed = align.shift(raw, [(0, -500), (edge, 700)], 25 / 24)
            self.assertEqual(align.timings(changed)[1][0], start)
        self.assertEqual(
            align.timings(align.shift(raw, [(0, -3000)], 24 / 25))[0], (0, 960)
        )

    def test_frame_rate_spellings(self):
        for value in (
            "23.976",
            "23.98",
            "24000/1001",
            "23,976 fps",
            23.976024,
            "23.97",
        ):
            self.assertEqual(align.frame_rate(value), 24000 / 1001, value)
        for value in (24, "24.000", "24/1"):
            self.assertEqual(align.frame_rate(value), 24)
        self.assertEqual(align.frame_rate(" 25.0 FPS "), 25)
        for value in (None, "", "29.970", "50", "0", "24/0", "auto", "nan", "-25"):
            self.assertIsNone(align.frame_rate(value), value)
        ntsc = 24000 / 1001
        self.assertEqual(align.ratio_candidates("23.976"), (1, 24 / ntsc, 25 / ntsc))
        self.assertEqual(align.ratio_candidates(24), (1, ntsc / 24, 25 / 24))
        self.assertEqual(align.ratio_candidates(25), (1, ntsc / 25, 24 / 25))
        self.assertEqual(len(align.ratio_candidates("29.97")), 7)
        self.assertEqual(align.ratio_probes("23.976"), (25 / ntsc,))
        self.assertEqual(align.ratio_probes(), (25 / ntsc, ntsc / 25))

    def test_film_rate_from_the_player_and_the_header(self):
        ntsc = 24000 / 1001
        for values, rate in (
            (("23.976", None), ntsc),
            (("", 25.0), 25),
            (("23,976 fps", 23.97602), ntsc),
            (("24.000", 23.97602), None),
            (("59.940", 25.0), 25),
            (("Player.Process(videofps)", None), None),
            (("0.000", None), None),
        ):
            with self.subTest(values=values):
                self.assertEqual(align.agreed_rate(*values), rate)

    def test_ratio_from_samples(self):
        ntsc = 24000 / 1001
        pal, slow = 25 / ntsc, ntsc / 25

        def sample(at, ratio, offset, tested=None):
            """A match of a subtitle that needs this ratio and offset."""
            spoken = (at * 1000 - offset) / ratio
            tested = tested or ratio
            left = round(at * 1000 - spoken * tested)
            return align.RatioSample(at * 1000 - 32500, at * 1000 + 32500, tested, left)

        decide = align.decide_ratio
        near, far = sample(300, pal, 400), sample(1500, pal, 450)
        self.assertEqual(decide([near]), (None, {}, False))
        # The same audio twice, or overlapping audio, is one piece of evidence.
        self.assertIsNone(decide([near, near, sample(340, pal, 400)]).ratio)
        self.assertIsNone(decide([near, sample(1500, pal, 900)], 23.976).ratio)
        verdict = decide([near, far], "23.976")
        self.assertEqual(verdict, (pal, {300000: 400, 1500000: 450}, False))
        # One probe per family is enough: the film's rate selects the member.
        probed = [sample(at, 25 / 24, 300, tested=pal) for at in (300, 1500)]
        self.assertGreater(abs(probed[0].offset - probed[1].offset), 1000)
        ratio, points, _ = decide(probed, 24)
        self.assertEqual(ratio, 25 / 24)
        for offset in points.values():
            self.assertAlmostEqual(offset, 300, delta=2)
        # Without a rate the smallest remaining offsets win.
        self.assertEqual(decide(probed).ratio, 25 / 24)
        self.assertEqual(decide([near, far]).ratio, pal)
        # Accidental matches neither confirm nor disturb.
        self.assertEqual(decide([near, far, sample(900, slow, -6000)]).ratio, pal)
        self.assertEqual(decide([near, far, sample(900, 1, 5000)]).ratio, pal)
        self.assertIsNone(decide([near, sample(1500, slow, 400)]).ratio)
        # A ratio that the film's rate rules out is no evidence.
        self.assertIsNone(decide([near, far], 25).ratio)

        ones = [sample(300, 1, 100), sample(1500, 1, -50)]
        self.assertEqual(decide(ones), (1, {300000: 100, 1500000: -50}, False))
        # 24 against 23.976 stays at ratio 1; the offsets follow it in steps.
        steps = [sample(at, 1001 / 1000, 0, tested=1) for at in (300, 3000)]
        self.assertEqual(decide(steps).ratio, 1)
        self.assertGreater(abs(steps[1].offset - steps[0].offset), 2000)
        for both in (ones, [sample(600, slow, 0), sample(2000, slow, 0)]):
            self.assertEqual(decide([near, far, *both]), (None, {}, True))

        cues = [(t, t + 1500) for t in range(0, 2640000, 4000)]
        self.assertEqual(decide([near, far], 23.976, cues, 2760000).ratio, pal)
        self.assertTrue(decide([near, far], 23.976, cues, 2700000).refused)
        self.assertFalse(decide(ones, 23.976, cues, 2500000).refused)
        advert = [*cues[:600], (2690000, 2700000)]
        self.assertEqual(decide([near, far], 23.976, advert, 2700000).ratio, pal)

    def test_results(self):
        def match(conf, ms):
            return align.offset(
                {
                    "transform": {
                        "type": "constant",
                        "confidence": conf,
                        "offset_ms": ms,
                    }
                },
                65,
            )

        self.assertEqual(match(0.881, -310), -310)
        self.assertIsNone(match(0.836, -1510))
        self.assertIsNone(match(float("nan"), 0))
        self.assertIsNone(match(0.99, 9000))
        self.assertIsNone(match(True, 0))
        self.assertIsNone(match(0.95, float("nan")))
        self.assertIsNone(match(0.95, "500"))
        self.assertEqual(match(0.85, 0), 0)

    def test_no_dialogue(self):
        self.assertFalse(
            align.window([(a, a + 1000) for a in range(0, 200000, 10000)], 0, 65, 200)[
                1
            ]
        )
        self.assertIsNone(align.local_fit(16000, bytes(16000 * 2), []))

    def test_audio_without_index(self):
        import random

        rng = random.Random(217)
        starts = [90 + i * 120 + rng.randrange(50) for i in range(22)]
        cut = [(20 * t, 20 * (t + rng.randrange(38, 78))) for t in starts]
        for lag in (-55, 134, 212):
            power = [rng.random() for _ in range(3250)]
            for a, b in cut:
                for i in range(a // 20 + lag, b // 20 + lag):
                    power[i] += 5
            self.assertEqual(align.fit_power(power, cut), lag * 20)
        self.assertIsNone(align.fit_power([8 * rng.random() for _ in power], cut))

    def test_find_three_segments(self):
        import random

        module = importlib.util.spec_from_file_location(
            "guide", path.with_name("guide.py")
        )
        guide = importlib.util.module_from_spec(module)
        module.loader.exec_module(guide)
        rnd = random.Random(1337)
        t = 0
        cues = []
        reference = []
        for i in range(240):
            t += rnd.randint(1200, 5300)
            cues.append((t, t + 1000))
            reference.append(t + [800, 1500, 3200][i // 80] + rnd.randint(-65, 65))
        segments = guide.segments(cues, reference)
        self.assertEqual(len(segments), 3)
        for actual, expected in zip(segments, [800, 1500, 3200]):
            self.assertLess(abs(actual[1] - expected), 80)
        unrelated = sorted(rnd.sample(range(t), 240))
        self.assertEqual(guide.segments(cues, unrelated), [])
        self.assertEqual(guide.segments(cues, []), [])
        periodic = [(t, t + 1300) for t in range(0, 360000, 3000)]
        self.assertEqual(guide.segments(periodic, [a + 700 for a, _ in periodic]), [])
        # A partial translation can still be distinctive through a scene cut.
        partial = [t for i, t in enumerate(reference) if i >= 80 or i % 5 in (0, 1)]
        self.assertEqual(len(guide.segments(cues, partial)), 3)

    def test_prefetch_and_refinement(self):
        points = {682500: 1720, 992500: 3480}
        anchored = align.timeline([], points)
        self.assertEqual(anchored, [(0, 1720), (837500, 3480)])
        points[882500] = 1670
        self.assertEqual(align.timeline([], points), [(0, 1720), (937500, 3480)])
        self.assertEqual(align.timeline([], {40000: 65, 190000: -80}), [(0, 0)])

    def test_reject_implausible_rate(self):
        result = {
            "transform": {
                "type": "linear",
                "offset_ms": -490,
                "confidence": 0.941,
                "scale": 1.25,
            }
        }
        self.assertIsNone(align.offset(result, 65))


if __name__ == "__main__":
    unittest.main()
