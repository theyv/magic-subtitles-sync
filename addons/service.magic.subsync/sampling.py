# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Decide when a pause can succeed, how fast to read and what a measurement proves.

No Kodi and no player state. Times are time.monotonic() values unless a name says film.
"""

import itertools
import re
from typing import NamedTuple

import align
from audio_reader import HEADER_ROOM, MIB, PACED_SPEED, plan_sample
from status import REASONS

LENGTH = 65  # seconds of sound in one sample

# One pause of the film, with everything in it.
HOLD_TIME = 60
# A hold starts at most this many seconds of film after the start or the seek.
HOLD_WINDOW = 25
# After a start or a seek Kodi can keep the device so busy that the reading thread gets
# little CPU. Then a speed test shows much less than the source gives. On a Chromecast
# this ended after 17 to 29 s. So a hold is refused as too slow only after several tests,
# with a wait after each, it may start later when none of them has worked, and no such
# value sets the pace of a sample.
LATE_HOLD_WINDOW = 40
SPEED_TESTS = 6
SPEED_TEST_PAUSE = 4
# From one start to the next, also after a quick failure: the last one has to come after
# the busy time.
SPEED_TEST_INTERVAL = 6.5
EARLY_TIME = LATE_HOLD_WINDOW
# A later value that is too low for a hold can be a bad moment too, so it expires.
LOW_SPEED_TIME = 600
# The end of a hold belongs to one switch of the subtitles, its checks and the resume.
SWITCH_ROOM = 6
# Time kept free for the analysis. The home server gives up after 8 s.
ANALYSIS_TIME = {"paired": 8, "energy": 8, "cloud": 25}
# After the pause, or in the background, a server, the cloud and the device may
# work on the same sound one after another.
ANALYSIS_LIMIT = 75

# The average data of the film can be less than a place needs. With this reserve the
# estimate for a second sample refuses and accepts what a Chromecast has shown.
AVERAGE_RESERVE = 1.08

# Seconds that a background sample takes at its pace. It never uses more than half
# of the measured speed as long as the longest time allows that.
BACKGROUND_TIME = 60, 120
BACKGROUND_LIMIT = 240
# Wait after each failed reading in a row, in seconds.
RETRY_PAUSES = 8, 30, 60, 120, 240

# Differences from the times in force, in ms.
SMALL_CHANGE = 250
INDEX_CHANGE = 850  # what one sample may correct in subtitles timed from the index
LARGE_CHANGE = 2000
# The home server is off by 165 ms on average, so two right results can differ more.
AGREEMENT = 400
# Two results support each other up to this distance in the film, also with samples
# without a match between them. A wrong match is rare, but each further one that may
# support it makes an accident more likely.
SUPPORT_RANGE = 900

# Words in the title of a soundtrack that describe only its format.
FORMAT_WORD = re.compile(
    r"e?ac|ddp?|dts|truehd|hd|dolby|digital|plus|atmos|surround|stereo|core|main"
    r"|lossy|lossless|compatib(?:le|ility)|track|audio|sound|ch|channels?"
    r"|k?hz|[km]b(?:ps)?|s|db|dn|bits?"
)


class FilmAccess:
    """What one film allows. It stays when the viewer chooses other subtitles.

    size, speed: bytes and bytes/s of the last speed test, None: unknown.
    since: time of the start or the last seek. seek_id: of Player at that time.
    probed: a speed test has begun since then, however it ended.
    trusted_until: until then the speed counts without a new test, see trusted().
    refused: the permanent reason why its sound cannot be read.
    banned: pairs of a subtitle file, or "film", without further holds and the cause.
    index: the guide.Index of its last reading that needs no other one, or None.
    rate: frames per second in the header of the file, None: unknown.
    described: the log has the line about the film.
    """

    def __init__(self, now=0, seek_id=0):
        self.since, self.seek_id = now, seek_id
        self.probed = False
        self.trusted_until = 0
        self.described = False
        self.size = self.speed = self.refused = None
        self.index = self.rate = None
        self.banned = set()

    def sought(self, seek_id, now):
        """Take note of a seek, once."""
        if seek_id != self.seek_id:
            self.since, self.seek_id = now, seek_id
            self.probed = False

    def tested(self, speed, size, now, *, low, held=False):
        """Take the result of a speed test. low: too low for a hold. held: made for one."""
        self.speed, self.size = speed, size
        if held or now - self.since < EARLY_TIME:
            self.trusted_until = now
        else:
            self.trusted_until = now + LOW_SPEED_TIME if low else float("inf")

    def trusted(self, now):
        """Return the speed as long as it counts without a new test, else None."""
        return self.speed if now < self.trusted_until else None

    def may_hold(self, file):
        return not any(scope in ("film", file) for scope, _ in self.banned)

    def ban(self, file, cause):
        self.banned.add((file, cause))

    def lift(self, file, causes):
        """End the bans that these causes alone have brought."""
        self.banned -= {(file, cause) for cause in causes}

    def failed(self, reason, file):
        """A failed hold or a declared failure ends the holds in the scope of its reason."""
        rule = REASONS[reason]
        if rule.text:
            self.ban("film" if rule.scope == "film" else file, reason)
            if rule.permanent and rule.scope == "film":
                self.refused = reason


class Sample:
    """One sample. The worker fills progress, seconds, setbacks, probing and local.

    instead: number of a soundtrack to read instead of the active one, or None.
    program: path of an ffmpeg program from the settings, or "".
    cuts: the subtitle cues of this place under each ratio to try, in that order.
    limits, read_until: SampleLimits, and when the reading must end.
    kind: the analysis that comes first: paired, cloud or energy.
    consent: the viewer allows the cloud, for a paired sample only after a failure.
    held: it was planned for a hold.
    at: the planned place that it covers. None: a refinement or a confirmation.
    seconds: how long the reading took. None: it has not ended well.
    setbacks: failures that a retry or another analysis made up for.
    probing: the first ratio did not match, so others are tried now.
    local: the device analyzes what is left, after a failure or a cloud job.
    """

    def __init__(
        self, start, cuts, limits, read_until, kind, consent, reserve, held, at=None
    ):
        self.start, self.cuts = start, cuts
        self.limits, self.read_until = limits, read_until
        self.kind, self.consent, self.reserve = kind, consent, reserve
        self.held, self.at = held, at
        self.instead = None
        self.program = ""
        self.progress = None
        self.seconds = None
        self.setbacks = []
        self.probing = self.local = False

    @property
    def center(self):
        """Film time of its middle in ms."""
        return int((self.start + LENGTH / 2) * 1000)

    @property
    def mib(self):
        return round(self.progress.data / MIB, 1) if self.progress else 0

    @property
    def source(self):
        """For the log: the soundtrack that was read, and what the reading waited for."""
        progress = self.progress
        if not progress or progress.track is None:
            return "track ? source ? s decoder ? s"
        return (
            f"track {progress.track} source {progress.source.ended:.1f} s "
            f"decoder {progress.decoder.ended:.1f} s"
        )


def hold_read_time(kind):
    """Seconds from the start of a hold until the sound must be there."""
    return HOLD_TIME - SWITCH_ROOM - ANALYSIS_TIME[kind]


def average_data(size, duration):
    """Bytes for one sample, for a place whose data is not known."""
    return size / duration * LENGTH * AVERAGE_RESERVE


def confirming_time(need, data, seconds, analysis):
    """Seconds of a hold that a second sample needs, with the switch after it.

    need: bytes of its place. data, seconds: of the reading of the first sample, which
    include opening the film. analysis: seconds that the first one took after that.
    """
    return need * seconds / max(1, data) + analysis + SWITCH_ROOM


def hold_window(tests):
    """Seconds of film in which a hold may start.

    tests: results since the start or the seek: "low" (too low for a hold), "failed"
    or "good". Only a busy device is a reason to wait longer.
    """
    return LATE_HOLD_WINDOW if tests and "good" not in tests else HOLD_WINDOW


def hold_problem(limits, kind):
    """Why a sample does not fit into a hold, or None."""
    if limits.expected is None:
        return "unknown bitrate"
    if limits.expected > hold_read_time(kind):
        return "too slow"


def too_late(progress, now, end):
    """Project the end of a running read. Its first seconds are a poor measure."""
    left = progress.seconds_left(now) if progress else None
    if left is None:
        # Also while FFmpeg reads a large file header. Only the end counts then.
        return False
    measured = now - progress.first[0]
    return measured >= 3 and now + left > end + max(0, 10 - measured)


def background_limits(size, speed, duration, ahead, *, slow=False):
    """Return SampleLimits and the seconds for reading, or None if it cannot succeed.

    speed: bytes/s, None: unknown or no longer trusted.
    ahead: seconds until playback reaches the sample. slow: the last one ran out of time.
    """
    fastest = plan_sample(size, duration, speed).expected
    if fastest and fastest > BACKGROUND_LIMIT:
        return None
    shortest, longest = BACKGROUND_TIME
    # The result and the switch need some time as well.
    within = max(shortest, min(longest, ahead - 20))
    if fastest:
        within = max(within, 2 * fastest)
    if slow:
        within = BACKGROUND_LIMIT
    limits = plan_sample(size, duration, speed, within=min(within, BACKGROUND_LIMIT))
    # The pace leaves out a large file header, which FFmpeg reads for each sample.
    header = HEADER_ROOM / (limits.pace * PACED_SPEED)
    return limits, min(within, BACKGROUND_LIMIT) + header


class Waiting(NamedTuple):
    """A measurement that changes nothing until a second one agrees."""

    center: int  # film time in ms
    delta: int
    kind: str
    start: int  # film time in s
    ratio: float = 1.0  # delta is what remains under this ratio
    misses: int = 0  # samples near it without a result or with a different one


def supporting(earlier, new):
    """Return the newest of the earlier Waiting measurements that agrees with new."""
    for old in reversed(earlier):
        if (
            old.ratio == new.ratio
            and LENGTH <= abs(old.start - new.start) <= SUPPORT_RANGE
            and abs(old.delta - new.delta) <= AGREEMENT
        ):
            return old


def same_speech(tracks, active, language=""):
    """Number of a soundtrack that can replace one with very short frames, or None.

    Films with TrueHD usually have the same mix as AC-3, which costs far less time to
    decode. Any doubt gives None: another language, fewer channels than 5.1, a title that
    says more than the format, or two such tracks.
    tracks: audiostreams of Kodi. active: number of the one that plays.
    language: English name of its language, which a title may contain.
    """
    by_number = {track.get("index"): track for track in tracks}
    own = by_number.get(active) or {}
    spoken = own.get("language")
    if not str(own.get("codec")).startswith(("truehd", "mlp")):
        return None
    if not spoken or spoken == "und":
        return None

    def words(text):
        # Letters of any script. The rest are numbers, such as 5.1 or 640.
        found = re.findall(r"[^\W\d_]+", str(text or "").lower())
        return {word for word in found if not FORMAT_WORD.fullmatch(word)}

    usual = words(own.get("name")) | words(language)
    found = [
        number
        for number, track in by_number.items()
        if str(track.get("codec")).startswith(("ac3", "eac3"))
        and track.get("language") == spoken
        and (track.get("channels") or 0) >= 6
        and not track.get("isimpaired")
        and words(track.get("name")) <= usual
    ]
    return found[0] if len(found) == 1 else None


def start_of(center):
    """Return Sample.start for its center."""
    return round(center / 1000 - LENGTH / 2)


def time_in_force(anchors, center):
    """The correction in ms that applies at a film position in ms."""
    return next((v for a, v in reversed(anchors) if a <= center), 0)


def movement(position, before, after):
    """How far a new correction moves the subtitle that shows now, in ms.

    position: film time in ms. before, after: corrections with ratio and anchors.
    """
    own = (position - time_in_force(before.anchors, position)) / before.ratio
    scaled = own * after.ratio
    return round(scaled + time_in_force(after.anchors, scaled) - position)


def similar(anchors, others):
    """Both corrections move every cue by about the same time."""
    return all(
        abs(time_in_force(anchors, at) - time_in_force(others, at)) < SMALL_CHANGE
        for at, _ in anchors + others
    )


def needs_second(change, kind, *, guided, strong):
    """One measurement is not enough for this change of the times in force.

    guided: the times come from the index. strong: a server or cloud result is in force.
    """
    if abs(change) < SMALL_CHANGE:
        return False
    if guided:
        return abs(change) > INDEX_CHANGE
    # The device analysis is weaker, so alone it does not overrule the others.
    return abs(change) > LARGE_CHANGE or (kind == "energy" and strong)


def usable(cut):
    return 10 <= len(cut) <= 512


def has_dialogue(cues):
    """Some place of the film has enough cues for a sample."""
    cues = sorted(cues)
    first = 0
    for last, (_, end) in enumerate(cues):
        while cues[first][0] < end - LENGTH * 1000:
            first += 1
        if usable(cues[first : last + 1]):
            return True
    return False


def usual_samples(cues, at, duration, step, until=None):
    """Yield the start of each usual sample from this place to the end of the film.

    step: seconds from one place to the next one, also when the first has no dialogue.
    until: end before this place instead.
    """
    while at < (duration if until is None else until):
        start, cut = align.window(cues, at, LENGTH, duration)
        if usable(cut):
            yield start
        at += step


def usable_places(cues, target, duration, step, enough, before=None):
    """How many places the usual samples can reach in the whole film, at most enough.

    target: the next place. The others lie in steps before and after it, so a film that
    was sampled from its beginning to its end has had exactly these.
    before: the step between the places so far, when it was another one.
    """
    before = before or step
    first = (target - step) % before
    if first >= LENGTH:
        # There is room for one more before it, which a late start has left out.
        first -= before
    count = free = 0
    for start in itertools.chain(
        usual_samples(cues, first, duration, before, min(target, duration)),
        usual_samples(cues, target, duration, step),
    ):
        if start >= free:
            count, free = count + 1, start + LENGTH
        if count >= enough:
            break
    return count


def ratio_cuts(cues, start, ratios):
    """Cues of one place under each ratio that has enough of them there.

    cues: with the times of the subtitle file.
    """
    cuts = {r: align.cut(align.scale(cues, r), start, LENGTH) for r in ratios}
    return {ratio: cut for ratio, cut in cuts.items() if usable(cut)}


def repeated(start, attempted):
    return any(abs(start - other) < 15 for other in attempted)


def confirming_window(cues, waiting, duration, attempted):
    """Return (start, cut) close to the first sample and without its sound, or None."""
    after = waiting.start + LENGTH
    before = max(0, waiting.start - LENGTH - 80)
    for at, ahead in (
        (after, 80),
        (after + 80, 160),
        (before, waiting.start - LENGTH - before),
    ):
        if ahead < 0:
            continue
        start, cut = align.window(cues, at, LENGTH, duration, ahead)
        if (
            usable(cut)
            and abs(start - waiting.start) >= LENGTH
            and not repeated(start, attempted)
        ):
            return start, cut
