# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
"""Language-independent dialogue timing. Input is mono 16 kHz PCM and relative cue times."""

import numpy as np
import onnxruntime as ort


class Detector:
    def __init__(self, path):
        settings = ort.SessionOptions()
        settings.intra_op_num_threads = 1
        settings.inter_op_num_threads = 1
        settings.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.model = ort.InferenceSession(
            str(path), settings, providers=["CPUExecutionProvider"]
        )

    def speech(self, pcm, active=None):
        audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
        audio = np.pad(audio, (64, -len(audio) % 512))
        state = np.zeros((2, 1, 128), dtype=np.float32)
        sr = np.array(16000, dtype=np.int64)
        out = []
        for pos in range(0, len(audio) - 64, 512):
            if active and pos % (64 * 512) == 0 and not active():
                raise ConnectionAbortedError
            prob, state = self.model.run(
                None, {"input": audio[None, pos : pos + 576], "state": state, "sr": sr}
            )
            out.append(prob.item())
        return np.array(out, dtype=np.float32)


def onset_latency(pcm, speech):
    """Measure how far isolated speech detections trail acoustic attacks."""
    samples = np.frombuffer(pcm, dtype="<i2")
    frames = samples[: len(samples) // 512 * 512].reshape(-1, 512)
    if len(frames) < 20:
        return 0
    power = np.mean(np.square(frames, dtype=np.float32), axis=1)
    # Median-filter the envelope to reject single-frame pops. Compare
    # average power over the 96 ms either side of each candidate attack.
    level = np.median([power[:-2], power[1:-1], power[2:]], axis=0)
    level = (level[:-2] + level[1:-1] + level[2:]) / 3
    rise = (level[3:] + 1) / (level[:-3] + 1)
    delays = []
    for frame in np.flatnonzero((speech[:-1] < 0.5) & (speech[1:] >= 0.5)) + 1:
        if frame < 12 or frame + 6 > len(frames):
            continue
        if (
            speech[frame - 9 : frame].mean() > 0.2
            or speech[frame : frame + 6].mean() < 0.7
        ):
            continue
        # rise[k] straddles frame k+4. Include coincident and slightly later
        # attacks so the search does not force an advance in clean clips.
        nearby = rise[frame - 12 : frame - 1]
        best = int(np.argmax(nearby))
        if nearby[best] >= 4:
            delays.append(8 - best)
    if len(delays) < 5:
        return 0
    middle = np.median(delays)
    if middle <= 0 or np.median(np.abs(delays - middle)) > 2:
        return 0
    return int(min(middle, 6) * 32)


def corroborated(voice, shifted_starts):
    """Match three distinct speech bursts to three cue starts at the winning lag."""
    shifted_starts = shifted_starts[
        (shifted_starts >= 0) & (shifted_starts < len(voice))
    ]
    voiced = np.flatnonzero(voice >= 0.5)
    if not len(voiced):
        return False
    # Bridge dropouts shorter than the 288 ms onset window. Ignore brief spikes.
    bursts = np.split(voiced, np.flatnonzero(np.diff(voiced) > 9) + 1)
    supported = 0
    for burst in bursts:
        if len(burst) < 5:
            continue
        nearby = shifted_starts[np.abs(shifted_starts - burst[0]) <= 9]
        if len(nearby):
            supported += 1
            if supported == 3:
                return True
            # Consume the earliest matching cue so it cannot support two bursts.
            shifted_starts = shifted_starts[shifted_starts > nearby[0]]
    return False


def fit(speech, cues, radius=8000):
    """Measure overlap and speech onsets, rejecting ties and incompatible cuts."""
    voice = np.asarray(speech, dtype=float)
    if voice.ndim != 1 or len(voice) < 250 or len(cues) < 8:
        return None
    if not np.isfinite(voice).all() or voice.std() < 0.09:
        return None
    # A speech frame covers 32 ms. Use only actual overlap for each lag.
    n = len(voice)
    w = min(round(radius / 32), n // 2)
    if w < 18:
        return None
    offsets = np.arange(-w, w + 1)
    voice = np.clip(voice, 0, 1)
    mask = np.zeros(n)
    starts = np.zeros(n)
    for begin, end in cues:
        a, b = round(begin / 32), round(end / 32)
        if 0 <= a < b <= n:
            mask[a:b] = 1
            starts[a] = 1
    indices = np.flatnonzero(starts)
    if mask.std() < 0.14 or len(indices) < 8:
        return None
    curve = np.r_[0, np.cumsum(voice)]
    x = np.arange(n)
    rises = (
        curve[np.minimum(x + 9, n)] - 2 * curve[x] + curve[np.maximum(x - 9, 0)]
    ) / 9
    ones = np.ones(n)

    def corr(audio, times):
        return np.correlate(np.pad(audio, (w, w)), times, "valid")

    def scores(region):
        intervals = mask * region
        events = starts * region
        size = np.maximum(1, corr(ones, region))
        s1 = corr(voice, region)
        s2 = corr(ones, intervals)
        var1 = corr(voice**2, region) - s1**2 / size
        var2 = s2 - s2**2 / size
        occupancy = (corr(voice, intervals) - s1 * s2 / size) / np.sqrt(
            np.maximum(1, var1 * var2)
        )
        count = corr(ones, events)
        onset = corr(rises, events) / np.maximum(1, count)
        return 0.67 * occupancy + 0.33 * onset, occupancy, onset, count

    combined, occupancy, onset, count = scores(ones)
    halves = []

    def quality(i):
        peak = float(combined[i])
        away = np.abs(offsets - offsets[i]) >= 18
        gap = peak - float(np.max(combined[away]))

        def distinctive(values):
            # A peak among many noisy lags can clear an absolute threshold by
            # chance. Require a clear outlier in overlap or in the speech rises.
            background = values[away]
            return values[i] > background.mean() + 4 * background.std()

        reliable = (
            peak >= 0.23
            and gap >= 0.07
            and abs(offsets[i]) < w - 2
            and count[i] >= max(8, len(indices) * 0.65)
            and occupancy[i] >= 0.14
            and onset[i] >= 0.04
            and (distinctive(combined) or distinctive(onset) or peak >= 0.60)
            and corroborated(voice, indices + offsets[i])
        )
        if not reliable:
            return peak, gap, False
        if not halves:
            # Cache the two curves for checking both the peak and its shoulder.
            split = indices[len(indices) // 2]
            for half in (x < split, x >= split):
                part, _, _, support = scores(half)
                part[support < max(4, starts[half].sum() * 0.65)] = -1
                halves.append(part)

        # A long run on one side of an edit can dominate a short but equally
        # clear run on the other. Veto only strong contradictory evidence.
        for part in halves:
            best = int(np.argmax(part))
            near = np.max(part[np.abs(offsets - offsets[i]) <= 8])
            if abs(best - i) >= 18 and part[best] >= 0.32 and part[best] > near + 0.13:
                return peak, gap, False
        return peak, gap, True

    i = int(np.argmax(combined))
    peak, gap, reliable = quality(i)
    if reliable:
        # Speech can start after a cue. On a broad peak prefer the first
        # plausible placement in the same contiguous shoulder. Allow at
        # most 10% score loss and spend at most half the separation margin.
        floor = peak - min(peak * 0.10, gap / 2)
        edge = i
        while edge > max(2, i - 6) and combined[edge - 1] >= floor:
            edge -= 1
        # Keep sharp peaks. Require at least 96 ms of support, cap the
        # advance at 192 ms, and recheck all gates at the proposed lag.
        for candidate in range(edge, i - 2):
            score, margin, supported = quality(candidate)
            if supported:
                i, peak, gap = candidate, score, margin
                break
    return {
        "offset_ms": int(offsets[i] * 32),
        "score": round(peak, 4),
        "margin": round(gap, 4),
        "occupancy": round(float(occupancy[i]), 4),
        "onset": round(float(onset[i]), 4),
        "reliable": bool(reliable),
    }
