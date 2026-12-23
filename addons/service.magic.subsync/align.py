# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Find a local offset on sampled dialogue. Never send URLs, titles, IDs or subtitle text."""

import hashlib
import io
import json
import math
import os
import re
import tempfile
import threading
import time
import wave
from email.utils import parsedate_to_datetime
from itertools import combinations
from typing import NamedTuple, Optional

BASE = "https://sync.opensubtitles.com/v1/jobs"
TIMING = re.compile(
    rb"(?im)^((?:\xef\xbb\xbf)?[ \t]*(?:Dialogue:[^,\r\n]*,)?)((?:\d{1,2}:)?\d\d:\d\d[.,]\d{2,3})([ \t]*-->[ \t]*|,)((?:\d{1,2}:)?\d\d:\d\d[.,]\d{2,3})"
)


def millis(t):
    parts = t.replace(b",", b".").split(b":")
    return (
        round(float(parts[-1]) * 1000)
        + int(parts[-2]) * 60000
        + (int(parts[-3]) * 3600000 if len(parts) > 2 else 0)
    )


def stamp(ms, pattern=b"00:00:00,000"):
    ms = max(0, ms)
    digits = len(re.split(rb"[,.]", pattern)[-1])
    if digits == 2:
        ms = (ms + 5) // 10 * 10
    h, r = divmod(ms, 3600000)
    m, r = divmod(r, 60000)
    s, r = divmod(r, 1000)
    prefix = (
        (str(h) if pattern.find(b":") == 1 else f"{h:02d}") + ":"
        if h or pattern.count(b":") == 2
        else ""
    )
    return (
        prefix
        + f"{m:02d}:{s:02d}"
        + ("," if b"," in pattern else ".")
        + f"{r:03d}"[:digits]
    ).encode()


def timings(raw):
    times = ((millis(m[2]), millis(m[4])) for m in TIMING.finditer(raw))
    return sorted((a, b) for a, b in times if b > a)


def cut(cues, start, length):
    """Cues inside these seconds of the film, with times from its start."""
    return [
        (a - start * 1000, b - start * 1000)
        for a, b in cues
        if start * 1000 <= a < b <= (start + length) * 1000
    ]


def window(cues, at, length, limit, ahead=80):
    # Prefer dialogue-rich regions near the playhead.
    best = (0, 0, [])
    latest = int(limit) - length
    at = max(0, min(int(at), latest))
    for start in range(at, min(at + ahead, latest) + 1, 5):
        found = cut(cues, start, length)
        if len(found) < 10:
            continue
        score = len(found) - 0.055 * (start - at)
        if score > best[0]:
            best = (score, start, found)
    return best[1:]


HOUR = 3600
LIMIT = 30
MAX_DELAY = 86400


def _integer(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value.strip()):
        return int(value)


def _date(value):
    if isinstance(value, str) and len(value) <= 80:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo:
                return date.timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            pass


def _delay(value, now, reset=False):
    seconds = _integer(value)
    if seconds is None:
        date = _date(value)
        if date is None:
            return None
        seconds = date - now
    elif reset and seconds >= 1000000000:
        seconds -= now
    # Ignore stale absolute dates. Never let a malformed hint disable sync forever.
    if seconds >= 0:
        return min(MAX_DELAY, max(1, seconds))


def _number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


# Seconds after a job until the next one may start. After a match it is shorter.
JOB_PAUSE = 60


def _error_pause(failures):
    """Seconds without a job after so many in a row that failed or found no match."""
    return min(600, 30 * 2 ** (failures - 1))


class SyncBudget:
    """One Kodi service, one submitter. Only counters and clocks survive a restart.

    resume: no job starts before then. usual: when the normal pause after the last job
    ends, see long_pause().
    """

    def __init__(self, profile=None):
        self.path = os.path.join(profile, "sync-quota.json") if profile else None
        self.jobs = []
        self.resume = self.usual = 0
        self.hints = []
        self.failures = 0
        self.recent = {}
        self.origin = time.time() - time.monotonic()
        if self.path:
            self._load(profile)

    def now(self):
        # Clock corrections during playback must not release slots or cooldowns.
        return self.origin + time.monotonic()

    def _load(self, profile):
        now = self.now()
        try:
            with open(self.path, "rb") as saved:
                raw = saved.read(8193)
            if len(raw) > 8192:
                raise ValueError
            state = json.loads(raw)
            wall, mono = state["wall"], state["mono"]
            jobs, hints = state["jobs"], state["hints"]
            wait, failures = state["wait"], state["failures"]
            if not (
                _number(wall, 0, 1e11)
                and _number(mono, 0, 1e11)
                and _number(wait, 0, MAX_DELAY)
                and type(failures) is int
                and 0 <= failures <= 6
                and isinstance(jobs, list)
                and len(jobs) <= LIMIT
                and all(_number(age, 0, HOUR) for age in jobs)
                and isinstance(hints, list)
                and len(hints) <= LIMIT
                and all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and type(pair[0]) is int
                    and 0 <= pair[0] < LIMIT
                    and _number(pair[1], 0, MAX_DELAY)
                    for pair in hints
                )
            ):
                raise ValueError
            # A reboot or backwards clock may leave elapsed time uncertain.
            # Conservatively keep the recorded ages if either clock went back.
            elapsed = max(0, min(time.time() - wall, time.monotonic() - mono))
            stamp = now - elapsed
            self.jobs = [stamp - age for age in jobs if age + elapsed < HOUR]
            self.hints = [(n, stamp + delay) for n, delay in hints if delay > elapsed]
            self.resume = stamp + wait
            self.failures = failures
            if _error_pause(failures) <= JOB_PAUSE:
                # What is left may belong to the normal pause.
                self.usual = now + JOB_PAUSE
            if time.monotonic() < mono or time.time() < wall:
                # Restart the elapsed-time measurement on this boot.
                self._save(now)
        except FileNotFoundError:
            # Upgrade from the old player, which saved only the last 429.
            try:
                with open(os.path.join(profile, "retry_after"), "rb") as old:
                    self.resume = min(now + MAX_DELAY, int(old.read(13)))
            except (OSError, ValueError):
                pass
        except OSError:
            # Do not overwrite an unreadable quota file.
            self.resume = math.inf
        except (ValueError, TypeError, KeyError, RecursionError):
            # Unknown consumption. Start with one full window and persist it
            # so repeated Kodi restarts do not keep extending the quarantine.
            self.resume = now + HOUR
            self._save(now)

    def _save(self, now):
        if not self.path:
            return True
        state = {
            "wall": time.time(),
            "mono": time.monotonic(),
            "jobs": [now - t for t in self.jobs if t > now - HOUR],
            "wait": max(0, self.resume - now),
            "failures": self.failures,
            "hints": [[n, end - now] for n, end in self.hints if end > now],
        }
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", dir=os.path.dirname(self.path), delete=False
            ) as saved:
                tmp = saved.name
                json.dump(state, saved, allow_nan=False)
                saved.flush()
                os.fsync(saved.fileno())
            os.replace(tmp, self.path)
            return True
        except (OSError, ValueError):
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            self.resume = max(self.resume, now + 60)
            return False

    def available(self, now, reserve=0):
        return now >= self.resume and not self.spent(now, reserve)

    def spent(self, now, reserve=0):
        """The limit of the service leaves no job beyond the reserve."""
        reserve = max(0, reserve)
        left = LIMIT - sum(t > now - HOUR for t in self.jobs)
        return left <= reserve or any(
            end > now and n <= reserve for n, end in self.hints
        )

    def long_pause(self, now):
        """Seconds left of a pause that is longer than the normal one, else 0.

        Errors, results without a match and Retry-After lengthen the same pause.
        """
        return max(0, self.resume - now) if self.resume > self.usual else 0

    def _charge(self, now):
        self.jobs = [t for t in self.jobs if t > now - HOUR] + [now]
        self.hints = [(max(0, n - 1), end) for n, end in self.hints if end > now]

    def claim(self, now, reserve, digest):
        self.recent = {d: end for d, end in self.recent.items() if end > now}
        if digest in self.recent or not self.available(now, reserve):
            return False
        self._charge(now)
        self.recent[digest] = now + 180
        # A crash, cancellation or lost response may leave a job running.
        self.resume = self.usual = now + JOB_PAUSE
        return self._save(now)

    def fail(self, now):
        self.failures = min(6, self.failures + 1)
        self.resume = max(self.resume, now + _error_pause(self.failures))
        self.usual = now + JOB_PAUSE
        self._save(now)

    def success(self, now, digest):
        self.failures = 0
        self.resume = self.usual = now + 15
        self.recent[digest] = now + HOUR
        self._save(now)

    def observe(self, now, status, headers, *, charged=False):
        """Apply server hints to both POST and poll. Charge legacy calls once."""
        if not charged and status in (200, 202):
            self._charge(now)
        fields = {k.lower(): v for k, v in headers.items()}
        reference = _date(fields.get("date")) or (time.time() if charged else now)
        retry = _delay(fields.get("retry-after"), reference)
        reset = _delay(fields.get("x-ratelimit-reset"), reference, reset=True)
        remaining = _integer(fields.get("x-ratelimit-remaining"))
        # Only an explicit zero on a 429 can use Retry-After in place of
        # a missing reset. Keep the full window for inferred tier limits.
        horizon = reset or (retry if status == 429 and remaining == 0 else None)
        limit = _integer(fields.get("x-ratelimit-limit"))
        if limit is not None:
            left = max(0, limit - len(self.jobs))
            remaining = left if remaining is None else min(remaining, left)
        previous = self.hints
        # Each outstanding restriction expires independently. A later
        # missing or more permissive header cannot waive an earlier one.
        ends = {n: end for n, end in sorted(previous) if end > now}
        if remaining is not None and remaining < LIMIT:
            ends[remaining] = max(ends.get(remaining, 0), now + (horizon or HOUR))
            self.hints = sorted(ends.items())
        if status == 429:
            pause = now + (max(retry or 0, reset or 0) or 180)
            self.resume = max(self.resume, pause)
            # So spent() knows that the limit is the reason for this pause.
            ends[0] = max(ends.get(0, 0), pause)
            self.hints = sorted(ends.items())
        elif status not in (200, 202) and retry:
            self.resume = max(self.resume, now + retry)
        if not charged or self.hints != previous or status not in (200, 202):
            self._save(now)
        # A local debit may use the last slot. Only an explicit zero from
        # the service should interrupt polling an already accepted job.
        return None if remaining == 0 else (retry or 1)


class CloudFailure(Exception):
    """A cloud job ended without a verdict on the sample. Other analysis may follow.

    reason: "limit" (OpenSubtitles allows no more jobs), "refused" (our own quota
    rules), "stopped" (active() said no), "http-<status>", "connection", "reply"
    (unreadable), "job" (the service gave up) or "timeout". Safe for the log.
    """

    stage = "cloud"

    def __init__(self, reason):
        self.reason = reason
        self.details = {}
        super().__init__(reason)


budget = SyncBudget()
_submitting = threading.Lock()


def request(rate, pcm, cut, active, reserve=0):
    """Return a reliable transform, or None when the finished job found no match.

    Raise CloudFailure for every other end. Never queue another upload.
    """
    if not _submitting.acquire(blocking=False):
        raise CloudFailure("refused")
    try:
        if not active():
            raise CloudFailure("stopped")
        if not budget.available(budget.now(), reserve):
            raise CloudFailure("refused")
        return _submit(rate, pcm, cut, active, reserve)
    finally:
        _submitting.release()


def _submit(rate, pcm, cut, active, reserve):
    import requests

    # Decimate 48k/32k audio to reduce upload; retain exact timing.
    factor = rate // 16000 if rate in (32000, 48000) else 1
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, rate // factor, 0, "NONE", "not compressed"))
        w.writeframes(memoryview(pcm).cast("h")[::factor].tobytes())
    sub = b"".join(
        b"%d\n%s --> %s\nDialogue.\n\n" % (i, stamp(a), stamp(b))
        for i, (a, b) in enumerate(cut, 1)
    )
    opts = json.dumps({"engine": "correlate", "max_offset_s": 8, "allow_splits": False})
    audio = buf.getvalue()
    fingerprint = hashlib.sha256(audio)
    fingerprint.update(sub)
    digest = fingerprint.digest()
    if not active():
        raise CloudFailure("stopped")
    if not budget.claim(budget.now(), reserve, digest):
        raise CloudFailure("refused")
    if not active():
        raise CloudFailure("stopped")
    failure = None
    matched = False
    try:
        response = requests.post(
            BASE,
            files={
                "audio": ("clip.wav", audio, "audio/wav"),
                "subtitle": ("clip.srt", sub, "text/plain"),
            },
            data={"options": opts},
            timeout=(5, 25),
            allow_redirects=False,
        )
        result = _poll(requests, response, active)
        matched = offset(result, len(pcm) / (2 * rate)) is not None
    except CloudFailure as exc:
        failure = exc
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        # Network and decode exceptions can contain request or response data.
        # A decode error of requests is an OSError and a ValueError.
        network = isinstance(exc, OSError) and not isinstance(exc, ValueError)
        failure = CloudFailure("connection" if network else "reply")
    if matched:
        budget.success(budget.now(), digest)
        if not active():
            raise CloudFailure("stopped")
        return result
    budget.fail(budget.now())
    if failure:
        raise failure
    return None


def _poll(requests, response, active):
    """Return the result of the finished job. Raise CloudFailure when there is none."""
    job = None
    deadline = time.monotonic() + 25
    for polls in range(26):
        status = response.status_code
        delay = budget.observe(budget.now(), status, response.headers, charged=True)
        if status not in (200, 202):
            spent = status == 429 or delay is None
            raise CloudFailure("limit" if spent else f"http-{status}")
        if not active():
            raise CloudFailure("stopped")
        state = response.json()
        if job is None:
            job = state.get("job_id", "")
            if not isinstance(job, str) or not re.fullmatch(
                "[a-zA-Z0-9_-]{1,120}", job
            ):
                raise CloudFailure("reply")
        elif state.get("job_id", job) != job:
            raise CloudFailure("reply")
        elif state.get("status") == "done":
            result = state.get("result")
            if result is not None and not isinstance(result, dict):
                raise CloudFailure("reply")
            return result
        elif state.get("status") not in ("queued", "pending", "running", "processing"):
            raise CloudFailure("job")
        if delay is None:
            raise CloudFailure("limit")
        if polls == 25 or time.monotonic() + delay > deadline:
            break
        for _second in range(math.ceil(delay)):
            if not active():
                raise CloudFailure("stopped")
            time.sleep(1)
        if not active():
            raise CloudFailure("stopped")
        if time.monotonic() > deadline:
            break
        response = requests.get(BASE + "/" + job, timeout=(4, 6), allow_redirects=False)
    raise CloudFailure("timeout")


def shift(raw, anchors, ratio=1.0):
    """Scale all times, then apply each offset from its boundary onward.

    The boundaries are scaled times. Derive every revision from the original.
    """

    def edit(m):
        (a, b), *_ = scale([(millis(m[2]), millis(m[4]))], ratio)
        delta = next((v for boundary, v in reversed(anchors) if a >= boundary), 0)
        if not delta and ratio == 1:
            return m[0]
        delta = max(-a, delta)
        return m[1] + stamp(a + delta, m[2]) + m[3] + stamp(b + delta, m[4])

    return TIMING.sub(edit, raw)


def offset(result, length):
    if not isinstance(result, dict):
        return None
    t = result.get("transform", {})
    if (
        not isinstance(t, dict)
        or t.get("type") not in ("linear", "constant")
        or t.get("reliable", True) is not True
        or not all(type(t.get(k)) in (int, float) for k in ("confidence", "offset_ms"))
        or not 0.85 <= float(t.get("confidence", 0)) <= 1
    ):
        return None
    if not isinstance(result.get("warnings", []), list) or any(
        not isinstance(w, dict)
        or w.get("code") in ("low_confidence", "different_cut_suspected")
        for w in result.get("warnings", [])
    ):
        return None
    scale = t.get("scale", 1)
    if type(scale) not in (int, float):
        return None
    value = float(t["offset_ms"]) + (scale - 1) * length * 500
    if abs(scale - 1) <= 0.005 and abs(value) <= 8000:
        return round(value)


def local_fit(rate, pcm, cut):
    # 20 ms RMS bins. Maximize normalized energy in captioned intervals;
    # reject broad/multiple peaks and verify stability across both halves.
    data = memoryview(pcm).cast("h")
    step = rate // 50
    power = [
        math.log(1 + sum(v * v for v in data[i : i + step : 6]))
        for i in range(0, len(data) - step + 1, step)
    ]
    return fit_power(power, cut)


def onsets(power, cut, distribution):
    """Compare short rises in audio energy with unmerged subtitle starts."""
    starts = [round(a / 20) for a, _ in cut]
    n = len(power)
    if len(starts) < 16 or n < 100:
        return None
    low, high = distribution[n // 10], distribution[9 * n // 10]
    if high - low < 1:
        return None
    prefix = [0.0]
    for p in power:
        prefix.append(prefix[-1] + max(0, min(1, (p - low) / (high - low))))
    rise = [0.0] * n
    for i in range(17, n - 16):
        rise[i] = (prefix[i + 16] - prefix[i]) / 16 - (prefix[i] - prefix[i - 12]) / 12

    def score(lag, group):
        values = [rise[x + lag] for x in group if 16 < x + lag < n - 16]
        return sum(values) / len(values) if len(values) >= 0.65 * len(group) else 0

    scores = [(score(i, starts), i) for i in range(-400, 401)]
    best, lag = max(scores)
    other = max(v for v, i in scores if abs(i - lag) >= 24)
    mid = len(starts) // 2
    halves = [
        max((score(i, group), i) for i in range(-400, 401, 2))[1]
        for group in (starts[:mid], starts[mid:])
    ]
    return lag * 20, best, best - other, max(abs(h - lag) * 20 for h in halves)


def fit_power(power, cut):
    if not power:
        return None
    distribution = sorted(power)
    edge = onsets(power, cut, distribution)
    if edge and edge[1] >= 0.17 and edge[2] >= 0.065 and edge[3] <= 200:
        return edge[0]
    low = distribution[len(power) // 6]
    high = distribution[5 * len(power) // 6]
    if high - low < 1:
        return None
    power = [max(0, min(1, (p - low) / (high - low))) for p in power]
    mean = sum(power) / len(power)
    prefix = [0.0]
    for p in power:
        prefix.append(prefix[-1] + p - mean)
    variance = sum((p - mean) ** 2 for p in power)
    cues = []
    for a, b in cut:
        a, b = round(a / 20), round(b / 20)
        if cues and a <= cues[-1][1]:
            cues[-1] = (cues[-1][0], max(b, cues[-1][1]))
        elif b > a:
            cues.append((a, b))
    n = len(power)

    def score(lag, group):
        spans = [
            (max(0, a + lag), min(n, b + lag))
            for a, b in group
            if b + lag > 0 and a + lag < n
        ]
        covered = sum(b - a for a, b in spans)
        if not 0 < covered < n:
            return 0
        return sum(prefix[b] - prefix[a] for a, b in spans) / math.sqrt(
            variance * covered * (1 - covered / n)
        )

    if len(cues) < 7 or variance < 1:
        return None
    scores = [(score(i, cues), i) for i in range(-400, 401)]
    best, lag = max(scores)
    other = max(v for v, i in scores if abs(i - lag) > 30)
    mid = len(cues) // 2
    halves = [
        max((score(i, part), i) for i in range(-400, 401, 2))[1]
        for part in (cues[:mid], cues[mid:])
    ]
    stable = max(abs(h - lag) * 20 for h in halves) <= 220
    if best > 0.48 and best - other > 0.13 and stable:
        return lag * 20
    # A busy soundtrack may defeat either method alone. Require agreement
    # between subtitle onsets and interval coverage, plus a distinctive peak.
    if (
        edge
        and abs(edge[0] - lag * 20) <= 240
        and best >= 0.21
        and edge[1] >= 0.16
        and (edge[2] >= 0.075 or (stable and best - other >= 0.085))
    ):
        return round((edge[0] + lag * 20) / 2)


def boundary(cues, previous, center, delta, old):
    """Estimate a cut between reliable dialogue windows, preferring a nearby pause."""
    mid = (previous + center) // 2
    candidates = []
    for (_, end), (start, _) in zip(cues, cues[1:]):  # noqa: RUF007 - Kodi also ships Python 3.9
        gap = start - end
        if gap < max(700, old - delta + 100) or not previous <= start <= center:
            continue
        distance = abs((start + end) // 2 - mid)
        if distance <= 35000:
            candidates.append((min(gap, 9000) - distance * 0.18, start))
    return max(candidates)[1] if candidates else mid


def timeline(cues, points):
    """Keep earlier segments when a future sample detects an edit."""
    anchors = [(0, 0)]
    previous = None
    for center, delay in sorted(points.items()):
        old = anchors[-1][1]
        if abs(delay - old) >= 250:
            if previous is None:
                anchors = [(0, delay)]
            else:
                start = boundary(cues, previous, center, delay, old)
                anchors.append((start, delay))
        previous = center
    return anchors


# A frame rate ratio is film time divided by subtitle time: frame rate of the
# subtitle / frame rate of the film. Members of one family differ by 0.1 %, which
# one sample cannot separate.
NTSC = 24000 / 1001
FILM_RATES = (NTSC, 24.0, 25.0)
RATIO_FAMILIES = (
    (1.0, 24 / NTSC, NTSC / 24),
    (25 / NTSC, 25 / 24),
    (NTSC / 25, 24 / 25),
)
# Residual offsets of two samples under the right ratio: 99 % differ by < 190 ms.
RATIO_AGREEMENT = 400
RATIO_OVERRUN = 30000


def frame_rate(value):
    """Return 24000/1001, 24.0 or 25.0 for any usual spelling, otherwise None."""
    match = re.fullmatch(
        r"([0-9]{1,6}(?:[.,][0-9]{1,20})?)(?:\s*/\s*([0-9]{1,6}))?\s*(?:fps)?",
        str(value).strip().lower(),
    )
    if not match or not int(match[2] or 1):
        return None
    rate = float(match[1].replace(",", ".")) / int(match[2] or 1)
    # Wide enough for 23.97 and 23.98, far too narrow to reach the next rate.
    return next((r for r in FILM_RATES if abs(r - rate) < 0.01), None)


def agreed_rate(*values):
    """The film rate that all readable values name. None: unknown or contradictory."""
    found = {frame_rate(value) for value in values} - {None}
    return found.pop() if len(found) == 1 else None


def ratio_candidates(rate=None):
    """List the possible ratios for the film's frame rate, 1 first. Unknown: all."""
    film = frame_rate(rate)
    return tuple(
        ratio
        for family in RATIO_FAMILIES
        for ratio in family
        if film is None or any(abs(film * ratio - r) < 0.001 for r in FILM_RATES)
    )


def ratio_probes(rate=None):
    """One ratio per possible 4 % family. decide_ratio() derives the other member."""
    allowed = ratio_candidates(rate)
    members = ([r for r in family if r in allowed] for family in RATIO_FAMILIES[1:])
    return tuple(found[0] for found in members if found)


def scale(cues, ratio):
    if ratio == 1:
        return cues
    return [(round(a * ratio), round(b * ratio)) for a, b in cues]


class RatioSample(NamedTuple):
    """A reliable match of one audio sample against scaled cues. Film time in ms."""

    start: int
    end: int
    ratio: float  # a value from ratio_candidates()
    offset: int  # remaining offset after scaling

    @property
    def center(self):
        return (self.start + self.end) // 2

    def offset_at(self, ratio):
        """Remaining offset under another ratio of the same family."""
        spoken = (self.center - self.offset) / self.ratio
        return round(self.center - spoken * ratio)


class RatioVerdict(NamedTuple):
    ratio: Optional[float]  # noqa: UP045 - Python 3.9; None: not confirmed
    points: dict  # sample center: remaining offset, as timeline() takes it
    refused: bool  # contradictory evidence: do not scale


def _agreeing(samples, ratio):
    found = set()
    for one, two in combinations(samples, 2):
        apart = one.end <= two.start or two.end <= one.start
        if (
            apart
            and abs(one.offset_at(ratio) - two.offset_at(ratio)) <= RATIO_AGREEMENT
        ):
            found |= {one, two}
    return found


def decide_ratio(samples, rate=None, cues=(), duration=None):
    """Confirm a ratio from two separate samples. One sample alone proves nothing.

    About 1 % of the samples match under a wrong ratio, but no two of them agree.
    cues: the original, unscaled cues. duration: length of the film in ms.
    """
    allowed = ratio_candidates(rate)
    confirmed = []
    for family in RATIO_FAMILIES:
        members = [r for r in family if r in allowed]
        if not members:
            continue
        own = [s for s in samples if s.ratio in family]
        agreeing = {r: _agreeing(own, r) for r in family}
        agreed = set().union(*agreeing.values())
        if not agreed:
            continue
        if family[0] == 1:
            # Never take a 0.1 % ratio from audio. Stepped offsets follow it.
            ratio = 1.0
        else:
            # Without a frame rate, a member that keeps two samples together is
            # better proof than a small offset.
            options = [r for r in members if agreeing[r]] or members
            ratio = min(options, key=lambda r: max(abs(s.offset_at(r)) for s in agreed))
        confirmed.append((ratio, {s.center: s.offset_at(ratio) for s in agreed}))
    if not confirmed:
        return RatioVerdict(None, {}, False)
    ratio, points = confirmed[0]
    # One or two stray cues, such as an advert, do not count as an overrun.
    overrun = (
        duration
        and ratio != 1
        and (sum(a * ratio > duration + RATIO_OVERRUN for a, _ in cues) > 2)
    )
    if len(confirmed) > 1 or overrun:
        return RatioVerdict(None, {}, True)
    return RatioVerdict(ratio, points, False)
