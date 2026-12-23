# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Make test subtitles with a known error from a file that fits its film.

    make_subtitles.py fits.pl.srt early3.pl.srt --move -3000     expect +3.0 s
    make_subtitles.py fits.pl.srt rate.pl.srt --ratio 25/23.976  expect ratio 1.0427
    make_subtitles.py fits.pl.srt utf16.pl.srt --utf16           expect "unsupported"

Name the files NAME.LANGUAGE.srt. The probe takes the language from the name.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "addons/service.magic.subsync"))
sys.dont_write_bytecode = True

import align


def ratio(text):
    above, _, below = text.partition("/")
    return float(above) / float(below or 1)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--move", type=int, default=0, help="ms, negative is earlier")
    parser.add_argument(
        "--ratio", type=ratio, default=1.0, help="film time / subtitle time to correct"
    )
    parser.add_argument("--utf16", action="store_true", help="an unsupported encoding")
    args = parser.parse_args()
    raw = args.source.read_bytes()
    if not align.timings(raw):
        raise SystemExit("no subtitle times in the source")
    if args.move or args.ratio != 1:
        raw = align.shift(raw, [(0, args.move)], 1 / args.ratio)
    if args.utf16:
        raw = raw.decode("utf-8-sig").encode("utf-16")
    with args.target.open("xb") as f:
        f.write(raw)
    print(f"{args.target.name}: {len(align.timings(raw))} readable cues")


if __name__ == "__main__":
    main()
