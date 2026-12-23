# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Offline checks for guide coverage and bounded Matroska range reads."""

import importlib.util
import io
import random
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

path = Path(__file__).resolve().parents[1] / "addons/service.magic.subsync/guide.py"
spec = importlib.util.spec_from_file_location("guide", path)
guide = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guide)
sys.path.insert(0, str(path.parent))
import align
from status import Failure


class Coverage(unittest.TestCase):
    def setUp(self):
        rng = random.Random(1234)
        self.cues = []
        stamp = 0
        for _ in range(300):
            stamp += rng.randint(2000, 5300)
            self.cues.append((stamp, stamp + 1000))
        self.ref = [a + 1500 for a, _ in self.cues]

    def test_translated_scene_with_distinct_cuts(self):
        rng = random.Random(0)
        ref = []
        for i, (start, _) in enumerate(self.cues):
            shift = (-700, 1000, 2450)[i // 100]
            # Roughly half of the translated lines start at different times,
            # including a continuous stretch with no close matches at all.
            if i % 2 == 0 or 130 <= i < 144:
                shift += rng.choice([-1, 1]) * rng.randint(310, 950)
            ref.append(start + shift)
        self.assertEqual(
            guide.segments(self.cues, sorted(ref)),
            [
                (0, -700, 50, 100),
                (self.cues[100][0], 1000, 43, 100),
                (self.cues[200][0], 2450, 50, 100),
            ],
        )

    def test_missing_coverage(self):
        for start, count in [(0, 10), (110, 10), (290, 10), (180, 120)]:
            with self.subTest(start=start):
                ref = self.ref[:start] + self.ref[start + count :]
                self.assertEqual(guide.segments(self.cues, ref), [])
        small_gap = self.ref[:120] + self.ref[126:]
        self.assertEqual(guide.segments(self.cues, small_gap), [(0, 1500, 294, 300)])

    def test_conflicting_shift_or_long_unmatched_scene(self):
        for change in (-1200, 9000):
            ref = self.ref.copy()
            ref[120:130] = [t + change for t in ref[120:130]]
            self.assertEqual(guide.segments(self.cues, sorted(ref)), [])
        ref = self.ref.copy()
        ref[90:120] = [
            t + (-900, -450, 450, 900)[i % 4] for i, t in enumerate(ref[90:120])
        ]
        self.assertEqual(guide.segments(self.cues, ref), [])

    def test_ordered_edit_with_incidental_matches_to_adjacent_lines(self):
        ref = self.ref.copy()
        ref[238:253] = [t + 3000 for t in ref[238:253]]
        self.assertEqual(ref, sorted(ref))
        self.assertEqual(guide.segments(self.cues, ref), [])

    def test_dense_translation_does_not_count_split_lines_as_an_edit(self):
        ref = self.ref.copy()
        ref[120:126] = [
            t + offset for t in ref[120:126] for offset in (1050, 1150, 1250)
        ]
        self.assertEqual(guide.segments(self.cues, ref), [(0, 1500, 294, 300)])

    def test_cancel_during_segment_validation(self):
        active = Mock(side_effect=[True] * len(self.cues) + [False])
        self.assertEqual(guide.segments(self.cues, self.ref, active), [])


class RangeReads(unittest.TestCase):
    url = "https://example.invalid/fixture.mkv"
    offset = 70000

    def setUp(self):
        # Synthetic Cues element followed by a short trailer at EOF.
        self.times = list(range(0, 60000, 1000))
        body = b"".join(
            b"\xbb\x89\xb3\x82" + t.to_bytes(2, "big") + b"\xb7\x83\xf7\x81\x01"
            for t in self.times
        )
        self.tail = (
            b"\x1c\x53\xbb\x6b"
            + (0x4000 + len(body)).to_bytes(2, "big")
            + body
            + b"trailer"
        )
        self.size = self.offset + len(self.tail)
        self.get = Mock()
        modules = patch.dict(sys.modules, requests=SimpleNamespace(get=self.get))
        tracks = patch.object(
            guide, "tracks", return_value=(self.offset, 1000000, {1: b"pol"}, 25.0)
        )
        for p in (modules, tracks):
            p.start()
            self.addCleanup(p.stop)
        self.head = self.reply(0, 65536, [bytes(32768), bytes(32768)])

    def reply(self, start, stop, reads, **headers):
        values = {
            "Content-Range": f"bytes {start}-{stop - 1}/{self.size}",
            "Content-Length": str(stop - start),
        }
        values.update(headers)
        raw = SimpleNamespace(read=Mock(side_effect=reads))
        return SimpleNamespace(status_code=206, headers=values, raw=raw)

    def serve(self, *responses):
        self.get.side_effect = [nullcontext(response) for response in responses]

    def failed(self, **options):
        with self.assertRaises(Failure) as caught:
            guide.read_index(self.url, **options)
        return caught.exception.stage

    def test_later_read_can_succeed(self):
        for code in (429, 503):
            self.head.status_code = code
            self.serve(self.head)
            self.assertEqual(self.failed(), "source busy")
        self.get.side_effect = OSError("https://example.invalid/secret")
        self.assertEqual(self.failed(), "connection lost")
        # The caller's deadline counts, and a slow answer is not a lost connection.
        clock = [0]

        def slow(*_, **options):
            clock[0] += options["timeout"][1]
            raise OSError

        self.get.side_effect = slow
        with patch.object(guide.time, "monotonic", lambda: clock[0]):
            self.assertEqual(self.failed(seconds=3), "timed out")
            self.assertEqual(self.failed(seconds=20), "connection lost")

    def test_final_refusal(self):
        for code, cause in ((403, "source refused"), (200, "no range support")):
            self.head.status_code = code
            self.serve(self.head)
            index = guide.read_index(self.url)
            self.assertEqual((index.refs, index.rate, index.cause), ([], None, cause))
        self.get.side_effect = ValueError
        self.assertEqual(guide.read_index(self.url).cause, "bad address")
        for url in ("https://example.invalid/film.mp4", self.url + "|Cookie=x"):
            self.get.reset_mock()
            self.assertEqual(guide.read_index(url).cause, "not mkv")
            self.get.assert_not_called()

    def test_eof_and_resume_only_unread_suffix(self):
        for fail in (True, False):
            with self.subTest(fail=fail):
                self._check_eof(fail)

    def _check_eof(self, fail):
        head = self.reply(0, 65536, [bytes(32768), bytes(32768)])
        reads = [self.tail[:50], OSError() if fail else self.tail[50:]]
        index = self.reply(self.offset, self.size, reads)
        retry = self.reply(self.offset + 50, self.size, [self.tail[50:]])
        self.serve(head, index, retry)
        self.get.reset_mock()
        self.assertEqual(guide.read_index(self.url).refs, [self.times])
        self.assertEqual(
            [c.args[0] for c in index.raw.read.call_args_list],
            [len(self.tail), len(self.tail) - 50],
        )
        self.assertEqual(retry.raw.read.call_count, int(fail))
        expected = ["bytes=0-65535", f"bytes={self.offset}-{self.size - 1}"]
        if fail:
            expected.append(f"bytes={self.offset + 50}-{self.size - 1}")
        self.assertEqual(
            [c.kwargs["headers"]["Range"] for c in self.get.call_args_list], expected
        )

    def test_bad_range_headers(self):
        for value in (
            "bytes 1-65535/99999",
            "bytes 0-65536/99999",
            "bytes 0-100/99999",
            "bytes 0-65535/65535",
            "bytes 0-65535/*",
            "bytes 0-65535/99999 extra",
        ):
            with self.subTest(value=value):
                self.head.headers["Content-Range"] = value
                self.serve(self.head)
                index = guide.read_index(self.url)
                self.assertEqual((index.refs, index.cause), ([], "no range support"))
                self.head.raw.read.assert_not_called()

    def test_truncation_even_after_a_complete_index(self):
        self.serve(self.head, self.reply(self.offset, self.size, [self.tail[:-1], b""]))
        self.assertEqual(self.failed(), "connection lost")

    def test_retry_wrong_position(self):
        first = self.reply(self.offset, self.size, [self.tail[:50], OSError()])
        replay = self.reply(self.offset, self.size, [self.tail])
        self.serve(self.head, first, replay)
        self.assertEqual(guide.read_index(self.url).cause, "no range support")
        replay.raw.read.assert_not_called()

    def test_single_retry_across_both_ranges(self):
        first = self.reply(0, 65536, [OSError()])
        self.serve(first, self.head, self.reply(self.offset, self.size, [OSError()]))
        with self.assertRaises(Failure) as caught:
            guide.read_index(self.url)
        self.assertEqual(caught.exception.stage, "connection lost")
        self.assertEqual(caught.exception.details, {"rate": 25.0})
        self.assertEqual(self.get.call_count, 3)

    def test_cancel_or_deadline_prevents_retry(self):
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                self.get.reset_mock()
                first = self.reply(0, 65536, [OSError()])
                self.serve(first)
                with patch.object(
                    guide.time,
                    "monotonic",
                    side_effect=[0, 0, 1, 2 if cancel else 7],
                ):
                    with self.assertRaises(Failure) as caught:
                        guide.read_index(
                            self.url, Mock(side_effect=[True, True, not cancel])
                        )
                self.assertEqual(
                    caught.exception.stage, "stopped" if cancel else "timed out"
                )
                self.assertEqual(self.get.call_count, 1)


def element(tag, *body):
    """One EBML element. An int becomes a number, other parts are joined."""
    data = b"".join(
        part.to_bytes(5, "big") if isinstance(part, int) else part for part in body
    )
    return bytes.fromhex(tag) + (0x10000000 + len(data)).to_bytes(4, "big") + data


def matroska(
    times,
    *,
    scale=1000000,
    codec=b"S_HDMV/PGS",
    subtitle=True,
    frame=41708333,
    language=None,
    more=(),
    video=((0, None),),
    place=None,
):
    """A file with one video track and one subtitle track. times are index ticks.

    language: of the subtitle track, None: the file does not say it.
    more: (times, language) of further subtitle tracks.
    video: (tick, byte position or None) of each video entry in the index.
    place: gives the byte position for a tick of a subtitle, None: the index has none.
    """
    subtitles = [(times, language), *more] if subtitle else []
    entries = element(
        "ae", element("d7", 1), element("83", 1), element("23e383", frame)
    )
    for track, (_, name) in enumerate(subtitles, 2):
        entries += element(
            "ae",
            element("d7", track),
            element("83", 17),
            element("86", codec),
            element("22b59c", name) if name else b"",
        )
    index = b"".join(
        element(
            "bb",
            element("b3", t),
            element(
                "b7",
                element("f7", track),
                b"" if at is None else element("f1", at),
            ),
        )
        for track, t, at in [(1, t, at) for t, at in video]
        + [
            (n, t, place(t) if place else None)
            for n, (ticks, _) in enumerate(subtitles, 2)
            for t in ticks
        ]
    )
    info = element("1549a966", element("2ad7b1", scale))
    rest = info + element("1654ae6b", entries)

    def seek(offset):
        place = element("4dbb", element("53ab", 0x1C53BB6B), element("53ac", offset))
        return element("114d9b74", place)

    padding = element("ec", bytes(70000))
    start = seek(0) + rest + padding
    body = seek(len(start)) + rest + padding + element("1c53bb6b", index)
    return element("1a45dfa3", b"") + element("18538067", body)


class WholeFile(unittest.TestCase):
    def read(self, file):
        self.requests = 0

        def get(url, headers, **_):
            self.requests += 1
            start, stop = map(int, headers["Range"][6:].split("-"))
            part = file[start : stop + 1]
            stream = io.BytesIO(part)
            where = f"bytes {start}-{start + len(part) - 1}/{len(file)}"
            return nullcontext(
                SimpleNamespace(
                    status_code=206, headers={"Content-Range": where}, raw=stream
                )
            )

        with patch.dict(sys.modules, requests=SimpleNamespace(get=get)):
            return guide.read_index("https://example.invalid/film.mkv")

    def test_picture_subtitles(self):
        cues, ref = film(5, 1500, "25/23.976")
        # Picture subtitles store one entry for every picture and one that clears it.
        rng = random.Random(5)
        ticks = sorted({x for t in ref for x in (t, t + rng.randint(700, 3800))})
        for scale in (1000000, 500000):
            with self.subTest(scale=scale):
                index = self.read(
                    matroska([t * 1000000 // scale for t in ticks], scale=scale)
                )
                self.assertEqual(index.refs, [ticks])
                self.assertEqual(align.frame_rate(index.rate), align.NTSC)
        match, _ = guide.find_ratio(cues, index.refs, None, index.rate)
        self.assertEqual(match.ratio, RATIOS["25/23.976"])

    def test_language_of_the_index(self):
        """Any language gives the times of the speech. Polish and English come first."""
        for languages, order in (
            ((b"jpn",), (0,)),
            ((b"jpn", b"kor"), (0, 1)),
            ((b"jpn", b"eng"), (1, 0)),
            ((b"jpn", b"pol"), (1, 0)),
            ((b"kor", b"jpn", b"eng", b"pol"), (3, 2)),
            # Matroska: without a language it is English.
            ((b"jpn", None), (1, 0)),
        ):
            with self.subTest(languages=languages):
                tracks = [
                    ([t + 100 * n for t in range(0, 300000, 3000)], language)
                    for n, language in enumerate(languages)
                ]
                (times, language), *more = tracks
                index = self.read(matroska(times, language=language, more=more))
                self.assertEqual(index.refs, [tracks[n][0] for n in order])

    def test_data_of_one_place(self):
        """The index gives the byte positions, also when its times are of no use."""
        mib = 2**20
        # A cluster every 5 s. From 100 s on each one holds four times the data.
        video = [
            (t * 1000, (t + 3 * max(0, t - 100)) * mib) for t in range(0, 301, 5)
        ]

        def place(tick):
            # A subtitle lies inside the cluster that began before it.
            return dict(video)[tick // 5000 * 5000]

        for ticks, cause in (
            (list(range(1000, 300000, 3000)), ""),
            (list(range(1000, 30000, 3000)), "too few index times"),
        ):
            with self.subTest(cause=cause):
                index = self.read(matroska(ticks, video=video, place=place))
                self.assertEqual((index.cause, self.requests), (cause, 2))
                self.assertEqual(index.data_between(20000, 85000), 65 * mib)
                # Reading starts at the cluster before.
                self.assertEqual(index.data_between(22000, 87000), 70 * mib)
                self.assertEqual(index.data_between(120000, 185000), 260 * mib)
                # The end of the last cluster is not known.
                self.assertIsNone(index.data_between(240000, 305000))
        ticks = list(range(1000, 300000, 3000))
        for name, options in (
            ("no positions", {}),
            ("few entries", {"video": [(0, 0), (299000, 900 * mib)]}),
            ("backwards", {"video": [(t, 10**9 - at) for t, at in video]}),
        ):
            with self.subTest(name):
                index = self.read(matroska(ticks, **options))
                self.assertEqual(len(index.refs), 1)
                self.assertIsNone(index.data_between(20000, 85000))

    def test_final_causes(self):
        ticks = list(range(0, 300000, 3000))
        good = matroska(ticks)
        for file, cause in (
            (matroska([], subtitle=False), "no subtitle tracks"),
            (matroska(ticks[:20]), "too few index times"),
            (bytes.fromhex("0000001866747970") + bytes(90000), "unreadable header"),
            (b"<html>" * 20000, "unreadable header"),
            (good[:-1], "index too large"),
            (
                good.replace(bytes.fromhex("1c53bb6b") + b"\x10", bytes(5)),
                "damaged index",
            ),
        ):
            with self.subTest(cause=cause):
                index = self.read(file)
                self.assertEqual((index.refs, index.cause), ([], cause))
        # Audio samples still need the frame rate of such a file.
        rate = self.read(matroska([], subtitle=False, frame=40000000)).rate
        self.assertEqual(align.frame_rate(rate), 25)


RATIOS = {
    "1": 1.0,
    "25/23.976": 25025 / 24000,
    "25/24": 25 / 24,
    "23.976/25": 24000 / 25025,
    "24/25": 24 / 25,
    "24/23.976": 1001 / 1000,
}


def film(seed, seconds, ratio, translated=0.0, edit=0, extra=0.1):
    """Subtitle cues that need this ratio, and the index times of the same speech.

    A short form of the simulation behind the thresholds.
    """
    rng = random.Random(seed)
    base = rng.uniform(-3000, 3000)
    t = rng.uniform(30000, 90000)
    cues, ref = [], []
    while t < (seconds - 90) * 1000:
        for _ in range(rng.randint(2, 14)):
            length = rng.uniform(700, 3800)
            if rng.random() > 0.05:
                offset = base + (edit if t > seconds * 500 else 0)
                start = (t + rng.gauss(0, 120) - offset) / RATIOS[ratio]
                if start > 0:
                    cues.append((int(start), int(start + length)))
            if rng.random() > 0.2:
                moved = rng.random() < translated
                shift = rng.choice([-1, 1]) * rng.uniform(310, 950) if moved else 0
                ref.append(int(t + shift + rng.gauss(0, 80)))
                if rng.random() < extra:
                    ref.append(int(ref[-1] + rng.uniform(900, 2500)))
            t += length + rng.uniform(100, 1400)
        t += rng.expovariate(1 / 7000) + 1000
    return sorted(cues), sorted(set(ref))


class FrameRate(unittest.TestCase):
    def find(self, cues, ref, rate=None):
        first = guide.match_unscaled(cues, [ref])
        match, finished = guide.find_ratio(cues, [ref], first, rate, seconds=600)
        self.assertTrue(finished)
        return match

    def test_ratio_from_index(self):
        rates = {"25/24": 24, "23.976/25": 25, "24/25": 25}
        for n, name in enumerate(RATIOS):
            for rate in (None, rates.get(name, 23.976)):
                with self.subTest(ratio=name, rate=rate):
                    cues, ref = film(n, 2700, name, edit=1800 if n % 2 else 0)
                    match = self.find(cues, ref, rate)
                    self.assertEqual(match.ratio, RATIOS[name])
                    self.assertEqual(len(match.spans), 2 if n % 2 else 1)
                    fixed = align.scale(cues, match.ratio)
                    fixed = [
                        (
                            a
                            + next(
                                v for edge, v in reversed(match.anchors) if a >= edge
                            ),
                            b,
                        )
                        for a, b in fixed
                    ]
                    for ms in guide.index_error(fixed, ref):
                        self.assertLess(ms, 250)

    def test_ratio_one_stays(self):
        cues, ref = film(7, 2700, "1", translated=0.3, edit=1500)
        self.assertEqual(self.find(cues, ref).ratio, 1)
        # Steps already follow a 0.1 % difference when the lines are translated.
        cues, ref = film(8, 2700, "24/23.976", translated=0.3)
        match = self.find(cues, ref)
        self.assertEqual(match.ratio, 1)
        self.assertGreater(len(match.spans), 1)

    def test_unrelated_subtitle(self):
        for seed, extra in ((1, 0.1), (2, 0.8)):
            cues, _ = film(seed, 2700, "1")
            _, ref = film(seed + 100, 2700, "1", translated=0.3, extra=extra)
            self.assertIsNone(self.find(cues, ref))
            self.assertEqual(guide.index_error(cues, ref), (None, None, None))

    def test_second_index_track_can_decide(self):
        cues, ref = film(3, 1500, "25/24")
        _, other = film(103, 1500, "1")
        match, _ = guide.find_ratio(cues, [other, ref], None, 24)
        self.assertEqual((match.ratio, match.ref), (25 / 24, ref))

    def test_interrupted_search_keeps_the_first_result(self):
        cues, ref = film(6, 2700, "24/23.976")
        first = guide.match_unscaled(cues, [ref])
        self.assertGreater(len(first.spans), 3)
        self.assertEqual(
            guide.find_ratio(cues, [ref], first, seconds=0), (first, False)
        )
        for stop in (1, 500, 1000):
            active = Mock(side_effect=[True] * stop + [False] * 9000)
            self.assertEqual(
                guide.find_ratio(cues, [ref], first, active=active, seconds=600),
                (first, False),
            )

    def test_search_keeps_what_it_has(self):
        cues, ref = film(6, 2700, "24/23.976")
        index = guide.Index([ref], 23.976, "")
        for seconds, finished in ((0, False), (600, True)):
            search = guide.IndexSearch()
            with patch.object(guide, "read_index", return_value=index) as read:
                search.run("url", cues, (), lambda: True, 6, seconds)
                read.assert_called_once()
                self.assertEqual(search.finished, finished)
                self.assertEqual(search.match.ratio, 1 if seconds == 0 else 1.001)
                self.assertGreaterEqual(search.seconds, search.search_seconds)
                # A later attempt does not read again.
                again = guide.IndexSearch(search.index)
                again.run("url", cues, (), lambda: True, 6, seconds)
                read.assert_called_once()
                self.assertEqual(again.match, search.match)
        with patch.object(guide, "read_index", return_value=index):
            only_read = guide.IndexSearch()
            only_read.run("url", None, (), lambda: True, 6, 0)
        self.assertEqual((only_read.index, only_read.match), (index, None))

    def test_smallest_error(self):
        cues, ref = film(9, 2700, "1")
        _, other = film(109, 2700, "1")
        for refs in ([ref], [other, ref], [[t + 700 for t in ref], ref]):
            self.assertEqual(
                guide.smallest_error(cues, refs), guide.index_error(cues, ref)
            )

    def test_index_error(self):
        cues, ref = film(9, 2700, "1")
        cues = [(t, t + 1000) for t in ref]
        late = cues[len(cues) * 2 // 3][0]
        moved = [(a + (1200 if a >= late else 0), b) for a, b in cues]
        self.assertEqual(guide.index_error(moved, ref), (0, 0, 1200))
        self.assertEqual(guide.index_error(cues[:60], ref), (None, None, None))
        self.assertEqual(guide.index_error([], []), (None, None, None))


if __name__ == "__main__":
    unittest.main()
