# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Show what the home server's matcher finds in sound that the probe has saved.

Use it when the log says "no reliable match". It tells silence, wrong subtitles and a
weak place apart. "places" in the probe saves the sound as sound_SECONDS.raw:

    match_sound.py --model vad.onnx film.pl.srt 300:sound_300.raw 900:sound_900.raw

Needs numpy and onnxruntime in the versions of subsync-server/requirements.txt, and the
model file that the server uses.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(ROOT / "addons/service.magic.subsync"),
    str(ROOT / "subsync-server"),
]
sys.dont_write_bytecode = True

LENGTH = 65  # seconds of a sample
RADII = 8, 60  # seconds; the server uses the first one
SILENT = -55  # dB


def place(text):
    second, _, path = text.partition(":")
    if not second.isdigit() or not Path(path).is_file():
        raise argparse.ArgumentTypeError("expected SECONDS:FILE")
    return int(second), Path(path)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model", type=Path, required=True, help="vad.onnx")
    parser.add_argument("subtitles", type=Path)
    parser.add_argument("sound", type=place, nargs="+", metavar="SECONDS:FILE")
    args = parser.parse_args()
    if not args.model.is_file():
        parser.error("no model file at this path")
    try:
        import numpy as np
        from engine import Detector, fit
    except ImportError as e:
        raise SystemExit(f"missing Python package: {e.name}") from None
    import align

    detector = Detector(args.model)
    cues = align.timings(args.subtitles.read_bytes())
    for second, path in args.sound:
        raw = path.read_bytes()
        speech = detector.speech(raw)
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
        seconds = samples[: len(samples) // 16000 * 16000].reshape(-1, 16000)
        level = 20 * np.log10(np.sqrt((seconds**2).mean(axis=1)) + 1e-9)
        print(
            f"at {second} s: speech {100 * np.mean(speech > 0.5):.0f} %, "
            f"silent {np.sum(level < SILENT)} of {len(level)} s"
        )
        for ratio in align.ratio_candidates():
            cut = align.cut(align.scale(cues, ratio), second, LENGTH)
            for radius in RADII:
                found = fit(speech, cut, radius * 1000)
                if found and (found["reliable"] or ratio == 1):
                    print(
                        f"  ratio {ratio:.4f} within {radius} s: {len(cut)} cues, "
                        f"{found['offset_ms']} ms, score {found['score']:.2f}"
                        f"{', reliable' if found['reliable'] else ''}"
                    )


if __name__ == "__main__":
    main()
