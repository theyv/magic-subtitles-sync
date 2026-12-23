# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check the plans for holds, background samples and confirmations without Kodi."""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ADDON = Path(__file__).resolve().parents[1] / "addons/service.magic.subsync"
sys.path.insert(0, str(ADDON))
spec = importlib.util.spec_from_file_location("sampling", ADDON / "sampling.py")
sampling = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sampling)
import align
import audio_reader

MIB = audio_reader.MIB


def access(mbit, duration, speed):
    film = sampling.FilmAccess()
    film.size, film.speed = int(mbit * 1e6 / 8 * duration), speed * MIB
    return film


class Holds(unittest.TestCase):
    def problem(self, mbit, speed, kind="paired", duration=6171):
        film = access(mbit, duration, speed)
        limits = audio_reader.plan_sample(film.size, duration, film.speed)
        return sampling.hold_problem(limits, kind)

    def test_only_a_sample_that_fits_starts_a_hold(self):
        for mbit, speed, kind, problem in (
            (2, 9.5, "paired", None),
            (18.7, 9.5, "paired", None),
            (26, 9.5, "energy", None),
            (45, 9.5, "paired", "too slow"),
            (18.7, 5, "paired", "too slow"),
            (18.7, 9.5, "cloud", "too slow"),
            (8, 9.5, "cloud", None),
        ):
            with self.subTest(mbit=mbit, speed=speed, kind=kind):
                self.assertEqual(self.problem(mbit, speed, kind), problem)
        for size, duration, speed in ((None, 6000, MIB), (10**9, 0, MIB), (1, 1, 0)):
            limits = audio_reader.plan_sample(size, duration, speed)
            self.assertEqual(sampling.hold_problem(limits, "paired"), "unknown bitrate")

    def test_reading_analysis_and_switch_fit_into_a_minute(self):
        for kind, analysis in sampling.ANALYSIS_TIME.items():
            total = sampling.hold_read_time(kind) + analysis + sampling.SWITCH_ROOM
            self.assertEqual(total, 60)

    # Measured with 0.4.3: Mbit/s, MiB and seconds of the first place, seconds left,
    # seconds of the analysis, least and most MiB of the second place, and whether it
    # may start with the data of the place and with the average alone.
    SECOND_SAMPLES = (
        (26.4, 83.5, 13.9, 42.8, 3, 250, 280, False, False),
        (26.4, 103.5, 15.6, 41.1, 3, 250, 280, False, False),
        (26.4, 102.5, 16.4, 40.2, 3, 250, 280, False, False),
        (18.7, 114.5, 19.6, 37, 3, 111.4, 111.4, True, True),
        (18.7, 80.0, 15.3, 41, 3, 134.2, 134.2, True, True),
        (7.2, 55.5, 11.8, 45, 3, 62.0, 62.0, True, True),
        (2.7, 23.6, 4.6, 53, 3, 21.1, 21.1, True, True),
        # It ended 6 s before the limit, because the source became faster.
        (18.7, 140.5, 21.2, 38.5, 0, 245.0, 245.0, False, True),
    )

    def test_second_sample_of_each_measured_start(self):
        for row in self.SECOND_SAMPLES:
            mbit, data, seconds, left, analysis, least, most, known, unknown = row
            average = sampling.average_data(mbit * 1e6 / 8 * 6171, 6171) / MIB
            for need, starts in ((least, known), (most, known), (average, unknown)):
                with self.subTest(mbit=mbit, left=left, need=need):
                    time = sampling.confirming_time(
                        need * MIB, data * MIB, seconds, analysis
                    )
                    self.assertEqual(time <= left, starts, time)

    def test_projection(self):
        progress = audio_reader.SampleProgress()
        progress.wanted = 65
        self.assertFalse(sampling.too_late(None, 5, 46))
        # A large file header: data, but no sound yet.
        progress.data = 30 * MIB
        self.assertFalse(sampling.too_late(progress, 40, 46))
        progress.first = 5, 0.1
        for now, audio, late in (
            (7, 0.2, False),  # too early to judge
            (9, 6.1, False),  # 39 s left: just possible after a poor start
            (9, 4.1, True),
            (25, 40.1, False),
            (25, 30.1, True),
        ):
            with self.subTest(now=now, audio=audio):
                progress.audio = audio
                self.assertEqual(sampling.too_late(progress, now, 46), late)

    def test_failures_end_the_holds_in_their_scope(self):
        for reason, film, file, refused in (
            ("too-heavy", False, False, None),
            ("source-refused", False, False, "source-refused"),
            ("connection-lost", True, False, None),
            ("server-unreachable", True, False, None),
            ("cancelled", True, True, None),
            ("viewer-choice", True, True, None),
        ):
            with self.subTest(reason=reason):
                state = sampling.FilmAccess()
                state.failed(reason, "a")
                self.assertEqual(state.may_hold("b"), film)
                self.assertEqual(state.may_hold("a"), file)
                self.assertEqual(state.refused, refused)

    def test_a_ban_ends_with_its_own_cause_only(self):
        state = sampling.FilmAccess()
        state.failed("server-unreachable", "a")
        state.lift("b", ["server-unreachable"])
        self.assertFalse(state.may_hold("a"))
        state.ban("a", "late")
        state.lift("a", ["server-unreachable", "server-error"])
        self.assertFalse(state.may_hold("a"))
        state.lift("a", ["late"])
        self.assertTrue(state.may_hold("a"))


class Background(unittest.TestCase):
    def plan(self, film, ahead=100, **more):
        return sampling.background_limits(film.size, film.speed, 6000, ahead, **more)

    def test_pace_and_time(self):
        for mbit, speed in ((2, 9.5), (5, 9.5), (19, 9.5), (45, 9.5), (19, 2.5)):
            for ahead in (-10, 90, 300):
                with self.subTest(mbit=mbit, speed=speed, ahead=ahead):
                    film = access(mbit, 6000, speed)
                    limits, seconds = self.plan(film, ahead)
                    self.assertGreater(limits.pace, 0)
                    # Playback keeps about half of the measured speed.
                    self.assertLess(limits.pace, 0.66 * speed * MIB)
                    # Room for a dense scene and also for a large file header.
                    size = limits.need + audio_reader.HEADER_ROOM
                    paced = limits.pace * audio_reader.PACED_SPEED
                    self.assertLess(size / paced, seconds)

    def test_which_speed_may_set_the_pace(self):
        early, low = sampling.EARLY_TIME, sampling.LOW_SPEED_TIME
        for after, slow, expires in (
            (early - 1, False, 0),
            (early - 1, True, 0),
            (early, True, low),
            (early, False, float("inf")),
        ):
            with self.subTest(after=after, slow=slow):
                film = sampling.FilmAccess(1000)
                self.assertLessEqual(film.trusted_until, 1000)
                now = 1000 + after
                film.tested(MIB, 10**9, now, low=slow)
                self.assertEqual((film.speed, film.size), (MIB, 10**9))
                self.assertEqual(film.trusted_until, now + expires)
                self.assertEqual(film.trusted(now), MIB if expires else None)
                self.assertIsNone(film.trusted(now + expires))

    def test_a_seek_allows_a_new_first_test_once(self):
        film = sampling.FilmAccess(1000, seek_id=4)
        for seek_id, now, since, probed in (
            (4, 1010, 1000, True),
            (5, 1020, 1020, False),
            (5, 1030, 1020, True),
        ):
            film.probed = True
            film.sought(seek_id, now)
            self.assertEqual((film.since, film.probed), (since, probed))

    def test_all_speed_tests_fit_before_the_last_start_of_a_hold(self):
        # Each one takes 2 to 3 s.
        spent = sampling.SPEED_TESTS * (sampling.SPEED_TEST_PAUSE + 3) - 4
        self.assertLessEqual(spent, sampling.LATE_HOLD_WINDOW)
        # On a Chromecast the device was busy for up to 29 s.
        last = (sampling.SPEED_TESTS - 1) * sampling.SPEED_TEST_INTERVAL
        self.assertGreater(last, 29)

    def test_only_tests_without_a_good_one_give_a_hold_more_time(self):
        for tests, window in (
            ([], 25),
            (["low"], 40),
            (["failed"], 40),
            (["low", "failed", "low"], 40),
            (["good"], 25),
            (["low", "good"], 25),
        ):
            with self.subTest(tests=tests):
                self.assertEqual(sampling.hold_window(tests), window)

    def test_a_speed_measured_for_a_hold_never_sets_the_pace(self):
        film = sampling.FilmAccess(1000)
        for low in (True, False):
            film.tested(MIB, 10**9, 1000 + 200, low=low, held=True)
            self.assertIsNone(film.trusted(1201))

    def test_a_sample_that_cannot_succeed(self):
        self.assertIsNone(self.plan(access(19, 6000, 1)))
        unknown = sampling.FilmAccess()
        self.assertTrue(self.plan(unknown))

    def test_more_time_after_a_slow_sample(self):
        film = access(19, 6000, 9.5)
        limits, seconds = self.plan(film)
        slower, longer = self.plan(film, slow=True)
        self.assertLess(slower.pace, limits.pace)
        self.assertGreater(longer, seconds)


class Confirmation(unittest.TestCase):
    def test_time_in_force(self):
        anchors = [(0, 700), (600000, -1900)]
        for center, value in ((0, 700), (599999, 700), (600000, -1900), (10**7, -1900)):
            self.assertEqual(sampling.time_in_force(anchors, center), value)

    def test_similar_corrections(self):
        first = [(0, 700), (600000, -1900)]
        for other, alike in (
            ([(0, 800), (600000, -1800)], True),
            ([(0, 1000), (600000, -1900)], False),
            ([(0, 700), (640000, -1900)], False),
            ([(0, 700)], False),
            ([(0, 700), (300000, 800), (600000, -1900)], True),
        ):
            with self.subTest(other=other):
                self.assertEqual(sampling.similar(first, other), alike)
                self.assertEqual(sampling.similar(other, first), alike)

    def test_which_earlier_measurement_supports_a_new_one(self):
        def at(start, delta, ratio=1.0):
            return sampling.Waiting(sampling.LENGTH, delta, "paired", start, ratio)

        first = at(100, -3008)
        for new, earlier, expected in (
            (at(466, -2880), [first], first),
            (at(466, -2880), [first, at(280, 4000)], first),
            (at(466, -2880), [first, at(280, -3100)], at(280, -3100)),
            (at(30, -2880), [first], first),  # after a seek back
            (at(466, -2600), [first], None),
            (at(160, -3008), [first], None),  # partly the same sound
            (at(1001, -3008), [first], None),
            (at(466, -3008, 25 / 24), [first], None),
            (at(466, -2880), [], None),
        ):
            with self.subTest(new=new, earlier=earlier):
                self.assertEqual(sampling.supporting(earlier, new), expected)

    def test_which_soundtrack_can_replace_another(self):
        own = {"index": 0, "codec": "truehd_atmos", "channels": 8, "language": "eng"}
        core = {"index": 1, "codec": "ac3", "channels": 6, "language": "eng"}
        talk = {"index": 2, "codec": "ac3", "channels": 2, "language": "eng"}

        def named(name, own_name="", **more):
            return [{**own, "name": own_name}, {**core, "name": name, **more}, talk]

        for tracks, expected in (
            ([own, core], 1),
            (named(""), 1),
            (named("AC3 5.1 @ 640 kbps"), 1),
            (named("English Dolby Digital 5.1"), 1),
            (named("Compatibility Track"), 1),
            (named("Theatrical", "Theatrical TrueHD 7.1"), 1),
            (named("", codec="eac3_ddp_atmos"), 1),
            (named("Commentary by the director"), None),
            (named("Komentarz"), None),
            (named("Isolated Score"), None),
            (named("解説"), None),
            (named("German"), None),
            (named("", isimpaired=True), None),
            (named("", language="ger"), None),
            (named("", channels=2), None),
            (named("", codec="dca"), None),
            ([own, core, {**core, "index": 3}], None),
            ([{**own, "codec": "dtshd_ma"}, core], None),
            ([{**own, "language": ""}, {**core, "language": ""}], None),
            ([{**own, "language": "und"}, {**core, "language": "und"}], None),
            ([own], None),
            ([core], None),
            ([{}], None),
            ([], None),
        ):
            with self.subTest(tracks=tracks):
                found = sampling.same_speech(tracks, 0, "English")
                self.assertEqual(found, expected)

    def test_cues_of_one_place_under_each_ratio(self):
        cues = [(t, t + 1200) for t in range(0, 900000, 2700)]
        cuts = sampling.ratio_cuts(cues, 910, [25 / 24, 1.0])
        # The subtitles end at 900 s, and only a slower film has some later.
        self.assertEqual(list(cuts), [25 / 24])
        self.assertEqual(
            cuts[25 / 24],
            align.cut(align.scale(cues, 25 / 24), 910, sampling.LENGTH),
        )
        self.assertTrue(all(0 <= a < b <= 65000 for a, b in cuts[25 / 24]))
        window = align.window(cues, 300, sampling.LENGTH, 900)
        both = sampling.ratio_cuts(cues, window[0], [1.0, 24 / 25])
        self.assertEqual(both[1.0], window[1])
        self.assertEqual(list(both), [1.0, 24 / 25])
        for start in (0, 10, 6100):
            sample = sampling.Sample(start, {}, None, 0, "", False, 0, False)
            self.assertEqual(sampling.start_of(sample.center), start)

    def test_which_change_needs_a_second_sample(self):
        for change, kind, guided, strong, second in (
            (2000, "paired", False, True, False),
            (2001, "paired", False, True, True),
            (-2500, "cloud", False, False, True),
            (-1900, "energy", False, False, False),
            (-1900, "energy", False, True, True),
            (200, "energy", False, True, False),
            (800, "paired", True, True, False),
            (900, "paired", True, False, True),
            (-3000, "paired", True, True, True),
        ):
            with self.subTest(change=change, kind=kind, guided=guided, strong=strong):
                self.assertEqual(
                    sampling.needs_second(change, kind, guided=guided, strong=strong),
                    second,
                )

    def test_window_is_close_but_shares_no_sound(self):
        cues = [(t, t + 1200) for t in range(0, 1700000, 2700)]
        gap = [c for c in cues if not 70000 <= c[0] < 400000]
        for name, times, start, tried, low, high in (
            ("after", cues, 10, [10], 75, 155),
            ("one tried", cues, 10, [10, 75], 90, 315),
            ("end of the film", cues, 1630, [1630], 1485, 1565),
            ("only before", gap, 0, [0], None, None),
        ):
            with self.subTest(name=name):
                waiting = sampling.Waiting(0, 3200, "paired", start)
                window = sampling.confirming_window(times, waiting, 1700, tried)
                if low is None:
                    self.assertIsNone(window)
                    continue
                self.assertTrue(low <= window[0] <= high, window[0])
                self.assertGreaterEqual(len(window[1]), 10)
                self.assertGreaterEqual(abs(window[0] - start), sampling.LENGTH)

    def test_thresholds_agree_with_the_timeline(self):
        # timeline() ignores a smaller change, so it needs no second sample either.
        cues = [(t, t + 1200) for t in range(0, 1700000, 2700)]
        small = sampling.SMALL_CHANGE - 1
        self.assertEqual(len(align.timeline(cues, {40000: 0, 300000: small})), 1)
        points = {40000: 0, 300000: sampling.SMALL_CHANGE}
        self.assertEqual(len(align.timeline(cues, points)), 2)


class Corrections(unittest.TestCase):
    def test_movement_at_the_present_position(self):
        def times(ratio, *anchors):
            return SimpleNamespace(ratio=ratio, anchors=list(anchors))

        same = times(1, (0, 0))
        pal = times(25 / 24, (0, 400))
        steps = times(1, (0, 700), (600000, -1900))
        for position, before, after, moved in (
            (60000, same, times(1, (0, 2700)), 2700),
            (60000, times(1, (0, 2700)), same, -2700),
            (500000, same, steps, 700),
            (700000, same, steps, -1900),
            # 24 s of subtitle time become 25 s.
            (24000, same, pal, 1400),
            (240000, same, pal, 10400),
            (10400, pal, same, -800),
            (700000, steps, steps, 0),
        ):
            with self.subTest(position=position, moved=moved):
                found = sampling.movement(position, before, after)
                self.assertAlmostEqual(found, moved, delta=1)

    def test_dialogue_somewhere(self):
        def cues(*starts):
            return [(at * 1000, at * 1000 + 900) for at in starts]

        self.assertFalse(sampling.has_dialogue([]))
        self.assertFalse(sampling.has_dialogue(cues(*range(0, 6000, 8))))
        self.assertTrue(
            sampling.has_dialogue(cues(*range(0, 3000, 8), *range(3000, 3060, 5)))
        )

    def test_places_of_the_whole_film(self):
        """Counted for the whole film, wherever the present place is."""

        def cues(*scenes):
            return [
                (at * 1000, at * 1000 + 900)
                for begin, end in scenes
                for at in range(begin, end, 3)
            ]

        for duration, scenes, target, places in (
            (6000, [(0, 6000)], 165, 4),
            (6000, [(0, 6000)], 5800, 4),  # a late start
            (140, [(0, 140)], 165, 1),
            (300, [(0, 300)], 165, 2),
            (300, [(0, 300)], 295, 3),  # a start at 140 s leaves one out
            (330, [(0, 330)], 10, 3),
            (450, [(0, 450)], 475, 3),
            (450, [(0, 450)], 460, 3),  # started at 150 s
            (6000, [(0, 60), (2000, 2060), (4000, 4060)], 165, 3),
            (6000, [(3000, 3060)], 165, 1),
            (6000, [], 165, 0),
        ):
            with self.subTest(duration=duration, scenes=scenes, target=target):
                found = sampling.usable_places(cues(*scenes), target, duration, 155, 4)
                self.assertEqual(found, places)
        # Places 210 s apart so far, and now 155 s: 10, 220, 430 and perhaps 585.
        for duration, places in ((500, 3), (580, 3), (600, 4), (6000, 4)):
            with self.subTest(duration=duration):
                found = sampling.usable_places(
                    cues((0, duration)), 585, duration, 155, 4, before=210
                )
                self.assertEqual(found, places)


if __name__ == "__main__":
    unittest.main()
