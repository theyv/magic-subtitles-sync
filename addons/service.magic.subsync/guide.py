# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Small Matroska index used to locate likely edits before playback reaches them."""

import re
import time
from bisect import bisect_left, bisect_right
from statistics import median
from typing import NamedTuple, Optional, Sequence


def _vint(data, pos, raw=False):
    first = data[pos]
    if not first:
        raise ValueError("invalid EBML marker")
    width = 9 - first.bit_length()
    if pos + width > len(data):
        raise ValueError("short EBML integer")
    value = int.from_bytes(data[pos : pos + width], "big")
    return (value if raw else value & ((1 << (7 * width)) - 1)), pos + width


def elements(data, partial=False):
    pos = 0
    while pos < len(data):
        tag, pos = _vint(data, pos, True)
        size, pos = _vint(data, pos)
        end = pos + size
        if end > len(data) and not partial:
            raise ValueError("incomplete EBML element")
        yield tag, pos, data[pos:end]
        pos = end


def number(data):
    if len(data) > 8:
        raise ValueError("invalid EBML number")
    return int.from_bytes(data, "big")


def tracks(head):
    segment = next(
        ((pos, body) for tag, pos, body in elements(head, True) if tag == 0x18538067),
        None,
    )
    if segment is None:
        return None
    base, body = segment
    scale, offset, subs, rate = 1000000, None, {}, None
    for tag, _, data in elements(body, True):
        if tag == 0x114D9B74:
            for t, _, entry in elements(data):
                if t == 0x4DBB:
                    seek = {k: v for k, _, v in elements(entry)}
                    if number(seek.get(0x53AB, b"")) == 0x1C53BB6B:
                        offset = base + number(seek[0x53AC])
        elif tag == 0x1549A966:
            for t, _, value in elements(data):
                if t == 0x2AD7B1:
                    scale = number(value)
        elif tag == 0x1654AE6B:
            for t, _, entry in elements(data):
                if t != 0xAE:
                    continue
                params = {k: v for k, _, v in elements(entry)}
                kind = number(params.get(0x83, b""))
                frame = number(params.get(0x23E383, b""))
                if kind == 1 and frame and rate is None:
                    rate = 1e9 / frame
                if kind == 17 and not number(params.get(0x55AA, b"")):
                    subs[number(params[0xD7])] = params.get(0x22B59C, b"eng")
        elif tag == 0x1F43B675:
            break
    return offset, scale, subs, rate


def cue_times(body, scale, subs):
    """Return the times of each subtitle track, and the clusters for Index."""
    out = {k: [] for k in subs}
    clusters = {}
    for t, _, entry in elements(body):
        if t != 0xBB:
            continue
        fields = list(elements(entry))
        stamp = next(number(v) for k, _, v in fields if k == 0xB3)
        ms = round(stamp * scale / 1000000)
        for k, _, data in fields:
            if k == 0xB7:
                place = {key: v for key, _, v in elements(data)}
                track = number(place[0xF7])
                if track in out:
                    out[track].append(ms)
                if 0xF1 in place:
                    at = number(place[0xF1])
                    clusters[at] = min(ms, clusters.get(at, ms))
    return out, sorted((ms, at) for at, ms in clusters.items())


class Index(NamedTuple):
    refs: list  # start times in ms, one list per usable subtitle track
    rate: Optional[float]  # noqa: UP045 - Python 3.9; frames per second in the header
    cause: str  # why refs is empty; no later read can change it
    # (first known time in ms, byte position) of the clusters, for all tracks
    clusters: Sequence = ()

    def data_between(self, start, end):
        """Bytes of the file for this part of the film, in ms. None: unknown.

        Reading begins at the entry before the start, as FFmpeg does after a seek.
        """
        first = bisect_right(self.clusters, (start, float("inf"))) - 1
        last = bisect_left(self.clusters, (end,))
        if first < 0 or last == len(self.clusters):
            return None
        (begun, begin), (ended, stop) = self.clusters[first], self.clusters[last]
        # With few entries the parts around this one would count too much.
        if stop <= begin or ended - begun > 2 * (end - start):
            return None
        return stop - begin


class _Unusable(Exception):
    pass


def _range_reader(url, active, seconds):
    """Return get(start, size). All its calls share one deadline and one reconnect."""
    import requests

    # Not at the top: the tests replace this module, as they do with requests.
    from status import Failure

    deadline = time.monotonic() + seconds
    patience = min(8, max(4, seconds / 2))
    total = None
    retried = False

    def again(cause):
        return Failure("cancelled", cause)

    def remaining():
        left = deadline - time.monotonic()
        if not active():
            raise again("stopped")
        if left <= 0:
            raise again("timed out")
        return left

    def lost():
        remaining()
        return again("connection lost")

    def connect(start, stop):
        timeout = min(patience, remaining())
        try:
            return requests.get(
                url,
                headers={
                    "Range": f"bytes={start}-{stop - 1}",
                    "Accept-Encoding": "identity",
                },
                stream=True,
                allow_redirects=False,
                timeout=(timeout, timeout),
            )
        except ValueError:
            # requests refuses the address itself. Its text would hold the URL.
            raise _Unusable("bad address") from None
        except Exception:  # noqa: BLE001 - transport errors vary by Kodi build
            raise lost() from None

    def get(start, size):
        nonlocal total, retried
        stop = start + size
        if total is not None:
            if start >= total:
                raise _Unusable("damaged index")
            stop = min(stop, total)
        data = bytearray()
        while start < stop:
            with connect(start, stop) as r:
                if r.status_code in (408, 425, 429) or r.status_code >= 500:
                    raise again("source busy")
                if r.status_code not in (200, 206):
                    raise _Unusable("source refused")
                match = re.fullmatch(
                    r"bytes ([0-9]+)-([0-9]+)/([0-9]+)",
                    r.headers.get("Content-Range", ""),
                )
                if r.status_code != 206 or not match:
                    raise _Unusable("no range support")
                first, last, length = map(int, match.groups())
                stop = min(stop, length)
                if (
                    first != start
                    or start >= stop
                    or last != stop - 1
                    or total not in (None, length)
                    or r.headers.get("Content-Length", str(stop - start))
                    != str(stop - start)
                    or r.headers.get("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise _Unusable("no range support")
                total = length
                while start < stop:
                    remaining()
                    count = min(stop - start, 32768)
                    try:
                        chunk = r.raw.read(count)
                    except Exception:  # noqa: BLE001 - raw transport errors vary by Kodi build
                        if retried:
                            raise lost() from None
                        # Reopen only the unread suffix, once across both ranges.
                        retried = True
                        break
                    if not chunk or len(chunk) > count:
                        raise lost()
                    data.extend(chunk)
                    start += len(chunk)
        remaining()
        return bytes(data)

    return get


def read_index(url, active=lambda: True, seconds=6):
    """Read the subtitle times and the video frame rate from a remote MKV file.

    A file without a usable index gives an Index with a cause. That is final.
    A read that may succeed later raises Failure. Its stage says why ("timed out",
    "connection lost", "source busy" or "stopped"); details["rate"] holds a frame
    rate that was already read. Its reason has no viewer text, because audio samples
    can still align the film.
    """
    from status import Failure

    rate = None
    clusters = ()
    broken = (ValueError, IndexError, KeyError, StopIteration)
    try:
        if "|" in url or ".mkv" not in url.lower():
            raise _Unusable("not mkv")
        get = _range_reader(url, active, seconds)
        head = get(0, 65536)
        try:
            info = tracks(head)
        except broken:
            info = None
        if not info:
            raise _Unusable("unreadable header")
        off, scale, subs, rate = info
        if not subs:
            raise _Unusable("no subtitle tracks")
        if not off:
            raise _Unusable("no index")
        if len(subs) > 80:
            raise _Unusable("too many tracks")
        raw = get(off, 512 * 1024)
        try:
            tag, pos = _vint(raw, 0, True)
            size, pos = _vint(raw, pos)
            if tag != 0x1C53BB6B:
                raise _Unusable("no index")
            if pos + size > len(raw):
                raise _Unusable("index too large")
            streams, clusters = cue_times(raw[pos : pos + size], scale, subs)
        except broken:
            raise _Unusable("damaged index") from None
        preference = {b"pol": 0, b"eng": 1}
        refs = [
            sorted(set(streams[i]))
            for i in sorted(subs, key=lambda i: preference.get(subs[i], 2))
            if len(streams[i]) >= 50
        ][:2]
        if not refs:
            raise _Unusable("too few index times")
        return Index(refs, rate, "", clusters)
    except _Unusable as exc:
        return Index([], rate, str(exc), clusters)
    except Failure as exc:
        if rate:
            exc.details["rate"] = rate
        raise


def _competing_lag(offsets, required):
    offsets.sort()
    lo = 0
    for hi, value in enumerate(offsets):
        while value - offsets[lo] > 450:
            lo += 1
        if hi - lo + 1 >= required:
            return True
    return False


def _conflicting_scene(window, ref, guess, hits):
    # A short edit may not repay two switch penalties. Require at least
    # nine of ten distinct pairs and four more than the fitted shift.
    required = max(9, hits + 4)
    if required > len(window):
        return False
    offsets = []
    for cue in window:
        # Look beyond the +/-8 s fit, but bound work on crowded indexes.
        start = bisect_left(ref, cue - 16000)
        end = bisect_right(ref, cue + 16000)
        if end - start > 128:
            return True
        offsets.extend(
            t - cue for t in ref[start:end] if abs(t - cue - guess) >= 450
        )
    offsets.sort()
    for i in range(len(offsets) - required + 1):
        low = offsets[i]
        high = min(low + 450, guess - 450 if low < guess else 16000)
        if offsets[i + required - 1] > high or (i and low == offsets[i - 1]):
            continue
        # The earliest available reference leaves the most options for
        # later cues. Split lines cannot vote twice for the same shift.
        cursor = pairs = 0
        for cue in window:
            j = bisect_left(ref, cue + low, cursor)
            if j < len(ref) and ref[j] <= cue + high:
                cursor = j + 1
                pairs += 1
                if pairs >= required:
                    return True
    return False


def segments(cues, ref, active=lambda: True):
    # Dynamic programming over shifts in 50 ms steps. Penalty for changing
    # timing prevents a single missing/translated line creating a new segment.
    times = sorted({a for a, b in cues if b > a})
    if (
        not ref
        or not 60 <= len(times) <= 3500
        or not 0.42 < len(times) / len(ref) < 1.9
    ):
        return []
    width = 321
    scores = [0.0] * width
    transitions = []
    for a in times:
        peak = max(scores)
        switch = peak - 6.5
        row = bytearray(width)
        best = scores.index(peak)
        for i, v in enumerate(scores):
            if v < switch:
                scores[i] = switch
                row[i] = 1
        values = {}
        nearby = ref[bisect_left(ref, a - 8300) : bisect_right(ref, a + 8300)]
        if len(nearby) > 64 or not active():
            return []
        for t in nearby:
            distance = t - a
            mid = round(distance / 50) + 160
            for i in range(max(0, mid - 6), min(width, mid + 7)):
                val = 1 - abs(distance - (i - 160) * 50) / 300
                if val > values.get(i, 0):
                    values[i] = val
        for i, v in values.items():
            scores[i] += v
        transitions.append((best, row))
    idx = scores.index(max(scores))
    ends = [(len(times), idx)]
    for n in range(len(times) - 1, 0, -1):
        prev, row = transitions[n]
        if row[idx]:
            idx = prev
            ends.append((n, idx))
    result = []
    left = 0
    unsupported = 0
    for right, idx in reversed(ends):
        span = times[left:right]
        guess = (idx - 160) * 50
        diffs = []
        alternatives = []
        counts = [0]
        matched = set()
        for n, a in enumerate(span, left):
            if not active():
                return []
            j = bisect_left(ref, a + guess)
            nearest = min(ref[max(0, j - 1) : j + 1], key=lambda t: abs(t - a - guess))
            if abs(nearest - a - guess) <= 225 and nearest not in matched:
                diffs.append(nearest - a)
                matched.add(nearest)
                unsupported = 0
            else:
                unsupported += 1
                if unsupported >= 10:
                    # Translated lines can split or merge. Require reference
                    # activity throughout the gap and limit extrapolation.
                    begin = bisect_left(ref, times[n - 9] + guess - 225)
                    end = bisect_right(ref, a + guess + 225)
                    if (
                        end - begin < 3
                        or unsupported >= 25
                        or a - times[n - unsupported + 1] > 90000
                    ):
                        return []
            for t in ref[bisect_left(ref, a - 8000) : bisect_right(ref, a + 8000)]:
                if abs(t - a - guess) >= 450:
                    alternatives.append(t - a)
            if len(counts) >= 10 and _conflicting_scene(
                times[n - 9 : n + 1], ref, guess, len(diffs) - counts[-10]
            ):
                return []
            counts.append(len(diffs))
        if len(diffs) < 12 or len(diffs) < 0.36 * len(span):
            return []
        # A periodic track can match almost every line at several different lags.
        if _competing_lag(alternatives, max(0.85 * len(diffs), 0.70 * len(span))):
            return []
        delta = round(median(diffs))
        result.append((times[left] if left else 0, delta, len(diffs), len(span)))
        left = right
    return result


class Match(NamedTuple):
    """Subtitle cues that fit one index track."""

    ratio: float
    spans: list  # (scaled start, offset, matched cues, all cues) per segment
    ref: list

    @property
    def share(self):
        return sum(x[2] for x in self.spans) / sum(x[3] for x in self.spans)

    @property
    def anchors(self):
        """Offsets for align.shift(). Small ones are not worth a subtitle switch."""
        anchors = [(a, v if abs(v) >= 250 else 0) for a, v, _, _ in self.spans]
        return anchors if any(v for _, v in anchors) else [(0, 0)]


def _fit(cues, ref, ratio, active):
    from align import scale

    spans = segments(scale(cues, ratio), ref, active)
    match = Match(ratio, spans, ref)
    if spans and len(spans) <= 10 and match.share >= 0.45:
        return match


def match_unscaled(cues, refs, active=lambda: True):
    """First index track that the cues fit at ratio 1, or None."""
    for ref in refs:
        match = _fit(cues, ref, 1.0, active)
        if match:
            return match


def find_ratio(cues, refs, unscaled, rate=None, active=lambda: True, seconds=10):
    """Look for a better frame rate ratio than the result of match_unscaled().

    Returns (match or None, finished). Out of time or cancelled: (unscaled, False).
    One _fit() is the unit of cost: 50 to 100 ms on a Mac, far longer on the device.
    """
    from align import RATIO_FAMILIES, ratio_candidates

    deadline = time.monotonic() + seconds
    allowed = ratio_candidates(rate)

    def running():
        return active() and time.monotonic() < deadline

    def search(ref):
        families = [[r for r in f if r in allowed] for f in RATIO_FAMILIES]
        if unscaled is None:
            scores = [
                max((_screen(cues, ref, r, running) for r in f), default=0)
                for f in families
            ]
            best = max(range(len(families)), key=scores.__getitem__)
            # Unrelated cues reach 0.35, the right 4 % family at least 0.41.
            if best and scores[best] >= 0.38 and scores[best] >= 1.3 * scores[0]:
                found = [_fit(cues, ref, r, running) for r in families[best]]
                return min(
                    (m for m in found if m),
                    key=lambda m: (len(m.spans), -m.share),
                    default=None,
                )
        # Steps follow a 0.1 % ratio too. Prefer it only when it is clearly better.
        for ratio in families[0][1:]:
            match = _fit(cues, ref, ratio, running)
            if (
                match
                and len(match.spans) <= 3
                and match.share >= 0.6
                and (unscaled is None or len(unscaled.spans) >= len(match.spans) + 3)
            ):
                return match

    # A 4 % ratio drifts out of the +/-8 s range within minutes, so cues that fit
    # at ratio 1 can only need a 0.1 % ratio.
    if unscaled and len(unscaled.spans) <= 3:
        return unscaled, True
    for ref in [unscaled.ref] if unscaled else refs:
        match = search(ref)
        # An interrupted fit looks like a refusal. Do not draw conclusions from it.
        if not running():
            return unscaled, False
        if match:
            return match, True
    return unscaled, True


class IndexSearch:
    """One attempt to time the subtitles from the index. A worker runs it.

    index: None until a reading ended well, or that of an earlier attempt.
    match: the best Match so far. The search for a ratio starts from the one for
        ratio 1, so that one stays when the time runs out.
    finished: every ratio was compared. seconds, search_seconds: all, only the ratios.
    """

    def __init__(self, index=None):
        self.index = index
        self.match = None
        self.finished = False
        self.seconds = self.search_seconds = 0

    def run(self, url, cues, rates, active, read_time, search_time):
        """cues: with the times of the file, None: only read.

        rates: every film rate known before this reading, not combined.
        """
        from align import agreed_rate

        began = time.monotonic()
        if self.index is None:
            self.index = read_index(url, active, read_time)
        if cues is None:
            return
        self.match = match_unscaled(cues, self.index.refs, active)
        started = time.monotonic()
        self.match, self.finished = find_ratio(
            cues,
            self.index.refs,
            self.match,
            agreed_rate(*rates, self.index.rate),
            active,
            search_time,
        )
        self.seconds = time.monotonic() - began
        self.search_seconds = time.monotonic() - started


def _common_lag(times, ref):
    """Largest group of cues that agree on one lag: (number of cues, their lags)."""
    lags = sorted(
        (t - a, n)
        for n, a in enumerate(times)
        for t in ref[bisect_left(ref, a - 8000) : bisect_right(ref, a + 8000)]
    )
    votes = [0] * len(times)
    low = distinct = best = 0
    group = (0, 0)
    for high, (lag, n) in enumerate(lags):
        distinct += votes[n] == 0
        votes[n] += 1
        while lag - lags[low][0] > 450:
            dropped = lags[low][1]
            votes[dropped] -= 1
            distinct -= votes[dropped] == 0
            low += 1
        if distinct > best:
            best, group = distinct, (low, high + 1)
    return best, [lag for lag, _ in lags[slice(*group)]]


def _screen(cues, ref, ratio, active):
    """Share of cues that agree on one lag inside their own block of 40."""
    times = [round(a * ratio) for a, _ in cues]
    blocks = [times[i : i + 40] for i in range(0, len(times) - 39, 40)]
    total = 0
    for block in blocks:
        if not active():
            return 0
        total += _common_lag(block, ref)[0]
    return total / (40 * len(blocks)) if blocks else 0


def index_error(cues, ref):
    """Typical distance in ms between corrected cues and index times.

    Returns one value each for the early, middle and late third of the cues. None:
    unknown, because too few cues have a counterpart in the index.
    """
    times = sorted({a for a, _ in cues})
    result = []
    for part in range(3):
        third = times[len(times) * part // 3 : len(times) * (part + 1) // 3]
        count = max(1, len(third) // 40)
        blocks = [
            third[len(third) * i // count : len(third) * (i + 1) // count]
            for i in range(count)
        ]
        paired = []
        distances = []
        for block in blocks:
            size, lags = _common_lag(block, ref)
            # Below this share the lag can be an accident, as in _screen().
            if len(block) >= 30 and size >= 0.38 * len(block):
                paired.append(block)
                distances += [abs(lag) for lag in lags]
        known = 2 * len(paired) > len(blocks)
        result.append(round(median(distances)) if known else None)
    return tuple(result)


def smallest_error(cues, refs):
    """index_error() for the index track that says the most and fits best."""
    return min(
        (index_error(cues, ref) for ref in refs),
        key=lambda error: (error.count(None), sum(ms or 0 for ms in error)),
    )
