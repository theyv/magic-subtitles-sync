# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Play random films on the fake Kodi and check what no film may do.

Each seed is one film: its format, index, speed, subtitles, failures and what the
viewer does. Without arguments a fixed set runs in less than a minute.

    python3 -B scripts/test_subsync_random_films.py
    python3 -B scripts/test_subsync_random_films.py --films 2000 --seed 5000
    python3 -B scripts/test_subsync_random_films.py --films 1 --seed 5123 --log

A failure prints the seed that repeats it.
"""

import argparse
import collections
import random
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import test_subsync_player as fake

FILMS = 120  # in the fixed set
DURATION = 3000
EVENTS_END = 500  # the viewer does nothing later than this
FILM_END = 1500  # a message can need three failed samples, 4 minutes apart
LOW_CACHE = 20  # percent; below this only the first speed test may run
EVENTS = (
    "seek",
    "near seek",
    "pause",
    "play",
    "soundtrack",
    "slow source",
    "lost connections",
    "unreadable player",
    "new download",
    "new download",
    "empty download",
    "missing download",
    "deleted download",
    "deleted download",
    "manual download",
    "manual download",
    "failed track",
)
CHOICES = "off", "track", "delay"


class RandomFilm(fake.TestStatusFlow, fake.TestRatio):
    """One film. The inherited tests do not run here, only the fake Kodi is used."""

    def __init__(self, seed):
        super().__init__("runTest")
        self.seed = seed
        self.facts = {}
        self.wrong_hint = None
        self.story = []

    def tearDown(self):
        """The check of SimulatedCase does not fit films that the viewer disturbs."""

    def runTest(self):
        r = self.random = random.Random(self.seed)
        self.start_film(r)
        for playback in range(r.choice((1, 1, 1, 2))):
            if playback:
                self.play_again()
            self.load_first_subtitles(r)
            self.watch_film(r)
            self.check_film()

    # The film

    def start_film(self, r):
        fail, reader = self.service.status.Failure, self.audio_reader
        ratio = r.choice((1, 1, 1, 1, fake.RATIOS[0][0], fake.RATIOS[1][0]))
        need = r.choice((0, 400, 1200, 3200, -2500, None))
        index = r.choice(("none", "none", "good", "ignored"))
        mbit = r.choice((3, 8, 19, 30, 45))
        speed = r.choice((1.2, 2.5, 7, 9.5, 9.5))
        steps = ((0, need or 0), (r.randrange(300, 1500), r.randrange(-2000, 2000)))
        k = self.play_ratio(
            ratio,
            steps[: r.choice((1, 1, 2))],
            index=index == "good" and need is not None,
            label=r.choice(("", "23.976")),
            mbit=mbit,
            speed=speed,
            duration=DURATION,
        )
        if index == "ignored":
            k.props["magic_subsync.audio_only"] = "1"
        # The log names the time of the index search. With the real clock it would differ
        # from run to run, and a busy computer could end the search too early.
        self.service.guide.time = SimpleNamespace(monotonic=lambda: k.clock)
        self.kind = r.choices(("srt", "vtt", "ass", "sub"), (6, 2, 2, 1))[0]
        self.show_sync = r.random() < 0.8
        k.cache, k.fill = r.choice((5, 20, 60, 95)), r.choice((1, 4))
        k.drain = r.choice((None, None, -2, -6, -12))
        tests = (1.4, 2.1, 4.5, None, "deadline", "lost")
        self.film.tests = [
            {
                "deadline": fail("too-heavy", "reading deadline"),
                "lost": reader.connection_lost(),
            }.get(test, test)
            for test in r.choices(tests, k=r.randrange(7))
        ]
        self.film.drops = r.choice((0, 0, 0, 1, 4))
        self.told = []  # time of each message
        self.follows = None  # the film and file on the screen, and its first log line
        self.feedback.failure.side_effect = self.check_message
        self.refused = r.random() < 0.1
        if self.refused:
            self.refuse_copies(k)
        self.late = r.choice((0, 0, 0, 0.3))
        k.after_add = self.hold_back
        self.held = []
        self.set_analysis(r, fail, need)
        self.set_soundtracks(k)
        self.unreadable = 0
        for name in ("getTime", "getTotalTime", "getPlayingFile"):
            self.make_unreadable(name)
        self.facts.update(
            ratio=round(ratio, 4),
            need=need,
            index=index,
            mbit=mbit,
            speed=speed,
            kind=self.kind,
            drain=k.drain,
            late=self.late,
            refused=self.refused,
            show_sync=self.show_sync,
        )

    def set_analysis(self, r, fail, need):
        """The home server, the cloud and the device, with failures and misses."""
        paired = r.random() < 0.7
        self.pair_only(
            paired, allow_cloud=r.random() < 0.3, cloud_fallback=r.random() < 0.3
        )
        reason = r.choice(
            (None, None, "server-unreachable", "server-error", "pairing-again")
        )
        share = r.choice((0.5, 1)) if reason else 0
        misses = r.choice((0, 0, 0.3))
        known = self.truth

        def truth(start):
            if need is None or r.random() < misses:
                return None
            return known(start)

        def server(*args):
            if r.random() < share:
                raise fail(reason, "connect")
            return self.server(*args)

        def cloud(rate, pcm, cut, active, reserve):
            delta = self.fit(cut)
            return None if delta is None else fake.result(delta)

        self.truth = truth
        self.lan.request.side_effect = server
        self.align.budget.available = Mock(return_value=True)
        self.align.request = cloud
        self.facts.update(paired=paired, server=reason, share=share, misses=misses)

    def set_soundtracks(self, k):
        """Half of the films have TrueHD, which this device decodes slowly."""
        r = random.Random(f"sound {self.seed}")  # leaves the rest of the film as it is
        sound = r.choice(
            ("other", "other", "truehd", "truehd and ac3", "truehd and other speech")
        )
        self.facts.update(sound=sound)
        if sound == "other":
            return
        k.tracks = [
            {"index": 2, "codec": "truehd", "channels": 8, "language": "eng"},
            {"index": 1, "codec": "ac3", "channels": 6, "language": "eng"},
        ][: 1 if sound == "truehd" else 2]
        self.film.decoding = {2: r.choice((0.8, 1.6, 2.4)), 1: 4}
        self.film.refuses = r.random() < 0.2
        self.facts.update(decoding=self.film.decoding[2], refuses=self.film.refuses)
        if sound == "truehd and other speech":
            known = self.truth
            self.truth = lambda start: None if self.film.read[-1] == 1 else known(start)

    def make_unreadable(self, name):
        read = getattr(self.service.player, name)

        def reading():
            if self.k.clock < self.unreadable:
                raise RuntimeError("Kodi is not playing any media file")
            return read()

        setattr(self.service.player, name, reading)

    def hold_back(self):
        """Kodi lists a track of the addon later than it says."""
        k = self.k
        if self.random.random() < self.late:
            track = k.subs.pop()
            due = k.clock + self.random.uniform(1, 40)
            self.held.append((due, track, k.files.pop(track["index"])))

    def list_late_tracks(self):
        k = self.k
        while self.held and k.clock >= self.held[0][0]:
            _, track, path = self.held.pop(0)
            track["index"] = len(k.subs)
            k.files[track["index"]] = path
            k.subs.append(track)

    # What happens in it

    def load_first_subtitles(self, r):
        self.begin()
        manual = r.random() < 0.3
        self.load_subtitles(self.kind, r.choice(("pl", "en")), manual=manual)
        self.story.append(("manual" if manual else "automatic", self.kind))

    def begin(self):
        k = self.k
        self.shown = len(self.views())
        self.playback_shown = self.shown
        self.playback_paused = len(k.paused)
        self.playback_stalled = len(k.stalls)
        self.playback_logged = len(self.logs)
        self.tested = len(self.film.tested)
        self.begun = k.clock
        self.starts = [k.clock]
        self.choice = None
        self.deleted = None

    def play_again(self):
        """Stop the film and play it again. Kodi forgets the tracks."""
        k = self.k
        k.watch = None
        k.playing = False
        self.service.player.onPlayBackStopped()
        self.run_for(self.random.choice((1, 60)))
        self.held.clear()
        k.subs, k.files = k.subs[:1], {}
        k.playing, k.position, k.sub, k.speed = True, 0, 0, 1
        k.enabled, k.delay, k.audio = True, "0.000 s", 2
        k.cache, k.caching = self.random.choice((5, 60)), False
        self.service.player.onPlayBackStarted()
        self.story.append("replay")

    def watch_film(self, r):
        k = self.k
        end = k.clock + FILM_END
        names = r.choices(EVENTS, k=r.randrange(5))
        if r.random() < 0.15:
            names.append(r.choice(CHOICES))
        # A choice of the viewer that ends the corrections comes last.
        times = sorted(k.clock + r.uniform(3, EVENTS_END) for _ in names)
        events = list(zip(times, names))
        self.resume_at = None

        def watch():
            self.follow_file()
            self.list_late_tracks()
            if k.sub < 0:
                self.deleted = None  # what follows is about a closed track
            if self.resume_at and k.clock >= self.resume_at:
                self.press_play()
            while events and k.clock >= events[0][0]:
                _, name = events.pop(0)
                self.story.append((round(k.clock - self.begun), name))
                self.act(name, r)

        k.watch = watch
        self.run_for(end - k.clock)
        k.watch = None

    def press_play(self):
        """The viewer's Play, also during a pause of the addon."""
        k = self.k
        self.resume_at = None
        if k.speed:
            return
        k.speed = 1
        if k.paused and k.paused[-1][1] is None:
            k.paused[-1][1] = k.clock
        self.service.player.onPlayBackResumed()

    def act(self, name, r):
        k = self.k
        if name in ("seek", "near seek"):
            near = max(0, k.position - 10)
            self.seek(near if name == "near seek" else r.uniform(20, 1200))
            k.cache = min(k.cache, r.choice((5, 20, 95)))
            self.starts.append(k.clock)
        elif name == "pause":
            if k.speed:
                k.speed = 0
                self.resume_at = k.clock + r.choice((3, 20, 200))
        elif name == "play":
            self.press_play()
        elif name == "soundtrack":
            k.audio = r.choice((1, 3))
        elif name == "slow source":
            self.film.speed = r.choice((0.5, 2, 9.5))
        elif name == "lost connections":
            self.film.drops += r.randrange(1, 5)
        elif name == "unreadable player":
            self.unreadable = k.clock + r.uniform(0.2, 3)
        elif name == "failed track":
            k.files[k.sub] = Path(self.service.temp) / "missing"
            k.settle(-1)
        elif name == "deleted download":
            session = self.playback.session
            if session and not session.disabled and session.file[0] == str(k.path):
                k.path.unlink(missing_ok=True)
                # Without copies of the addon the subtitles cannot be corrected.
                self.deleted = None if self.refused else len(self.logs)
        elif name in CHOICES:
            self.interrupt(name)
            self.choice = k.clock, k.sub, k.enabled, len(self.views())
        else:
            self.download(name, r)

    def download(self, name, r):
        """A new subtitle file, with the same times and another text."""
        k = self.k
        self.shown = len(self.views())
        self.deleted = None
        self.raw = self.raw.replace(b"Line", b"Line ")
        if name == "manual download":
            self.pick(r.choice(("English", "Polish")), opens=r.random() < 0.8)
        elif name == "new download":
            self.new_file(self.raw, listed=r.random() < 0.8)
        else:
            folder = Path(self.service.temp)
            k.path = folder / f"os_auto_{900 + len(self.story)}.pl.srt"
            if name == "empty download":
                k.path.write_bytes(b"")
            k.props["os_com:last_loaded_subtitle"] = str(k.path)

    # What no film may do

    def follow_file(self):
        film = self.playback.film
        if self.follows is None or self.follows[:2] != (film, film.file):
            self.follows = film, film.file, len(self.logs)

    def check_message(self, reason, outlook):
        """The hint about another file needs four places without a result, see the log."""
        now, before = self.k.clock, self.told[-1:]
        self.told.append(now)
        if reason != "reason_wrong_file":
            return
        try:
            self.assertFalse(before and now - before[0] < 12, "a message cut short")
            film, session = self.playback.film, self.playback.session
            self.assertEqual(self.follows[:2], (film, film.file))
            self.assertFalse(session.points or session.guided, "a hint after a result")
            starts, start = set(), None
            for line in self.logs[self.follows[2] :]:
                words = line[9:].split()
                self.assertNotIn(
                    " ".join(words[:2]),
                    ("index segments", "confirm agreed", "planned segments"),
                    "a hint after a result",
                )
                if words[:2] == ["sample", "at"]:
                    start = int(words[2])
                elif words[:3] == ["no", "reliable", "match"]:
                    starts.add(start)
            places, end = 0, 0
            for start in sorted(starts):
                if start >= end:
                    places, end = places + 1, start + 65
            # These films have dialogue everywhere, so they never have fewer places.
            self.assertGreaterEqual(places, 4, "a hint after too few places")
        except AssertionError as error:
            # The addon catches what the screen raises.
            self.wrong_hint = self.wrong_hint or str(error)

    def check_film(self):
        k, session = self.k, self.playback.session
        logs = [line[9:] for line in self.logs[self.playback_logged :]]
        errors = [line for line in logs if line.startswith("error")]
        self.assertFalse(errors, "an error line")

        for begin, end in k.paused[self.playback_paused :]:
            self.assertLessEqual((end or k.clock) - begin, 60, "a pause above 60 s")
        holding = bool(session and session.holding)
        self.assertTrue(k.speed == 1 or holding, "playback is left paused")

        if self.deleted is not None:
            after = " ".join(self.logs[self.deleted :])
            for reason in ("not-loaded", "unsupported"):
                message = "a message about a deleted file that Kodi still shows"
                self.assertNotIn(f"failure {reason}", after, message)

        stalls = k.stalls[self.playback_stalled :]
        self.assertLessEqual(
            len(stalls), len(self.starts), f"more stalls than starts and seeks {stalls}"
        )
        tests = zip(self.film.tested[self.tested :], self.film.levels[self.tested :])
        first = set()
        for at, level in tests:
            start = max(t for t in self.starts if t <= at)
            self.assertFalse(
                start in first and level < LOW_CACHE,
                f"a repeated speed test at {at - self.begun:.0f} s, cache {level:.0f} %",
            )
            first.add(start)

        self.assertIsNone(self.wrong_hint)
        views = self.views()
        if self.choice:
            _, sub, enabled, shown = self.choice
            self.assertEqual(len(views), shown, "a sign after the viewer's choice")
            self.assertEqual((k.sub, k.enabled), (sub, enabled), "choice overridden")
        else:
            self.check_sign(session, views)
        try:
            self.check_log()
        except AssertionError as error:
            line = str(error).rpartition(" not found in ")[2]
            self.fail(f"an unknown or private log line: {line}")

    def check_sign(self, session, views):
        """The last subtitles end with a badge or with a reason on the screen."""
        reasons = self.service.status.REASONS.values()
        of_film = {reason.text for reason in reasons if reason.scope == "film"}
        told = [v for v in views[self.playback_shown :] if v[0] in of_film]
        signs = views[self.shown :] + told
        aligned = bool(session and session.aligned())
        if aligned:
            self.assertTrue(signs or not self.show_sync, "aligned without a sign")
        else:
            messages = [v for v in signs if v[0].startswith("reason_")]
            self.assertTrue(messages, "not aligned and without a message")

    def ending(self):
        """How the film ended, for the summary."""
        if self.choice:
            return "viewer's choice"
        views = self.views()[self.playback_shown :]
        return views[-1][0] if views else "badge switched off"


def play(seed):
    """Play one film. Return it and the last line of the error, or None."""
    film, result = RandomFilm(seed), unittest.TestResult()
    film.run(result)
    problems = result.failures + result.errors
    return film, problems[0][1].strip().splitlines()[-1] if problems else None


def report(film, problem, log):
    print(f"  film: {film.facts}\n  story: {film.story}")
    print("  " + "\n  ".join(film.logs if log else film.logs[-12:]))
    command = f"python3 -B scripts/{Path(__file__).name} --films 1 --seed {film.seed}"
    print(f"  repeat with: {command} --log")


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--films", type=int, default=FILMS, help="number of films")
    parser.add_argument("--seed", type=int, default=0, help="seed of the first film")
    parser.add_argument("--log", action="store_true", help="print the whole log")
    args = parser.parse_args()
    if args.films < 1:
        parser.error("--films must be at least 1")

    began, endings, failed = time.monotonic(), collections.Counter(), []
    for seed in range(args.seed, args.seed + args.films):
        film, problem = play(seed)
        if problem:
            failed.append(seed)
            print(f"\nseed {seed}: {problem}")
            if len(failed) <= 5:
                report(film, problem, args.log)
        else:
            endings[film.ending()] += 1
            if args.log:
                print("\n".join(film.logs))
        if seed == args.seed:
            again, _ = play(seed)
            same = (again.facts, again.story, again.logs)
            if same != (film.facts, film.story, film.logs):
                sys.exit(f"seed {seed} gave two different films")

    print(", ".join(f"{name} {n}" for name, n in endings.most_common()))
    print(f"{args.films} films, {len(failed)} failed, {time.monotonic() - began:.0f} s")
    if failed:
        sys.exit(f"failed seeds: {' '.join(map(str, failed))}")


if __name__ == "__main__":
    main()
