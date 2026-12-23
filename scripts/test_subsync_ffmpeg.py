# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Layouts of FFmpeg 6 to 9, the self-test and a generated film. No Kodi, no compiler.

The self-test and the film use the FFmpeg libraries of this computer, if there are any.
An installed ffmpeg program makes the film, which has only test tones.
"""

import array
import ctypes as c
import ctypes.util
import http.server
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "addons/service.magic.subsync")
)

import audio_reader as reader

# Computed with clang and offsetof() from the headers of FFmpeg 6.0.1, 6.1.7, 7.1.5,
# 8.1.2, 9.0.2 and 9.1, for ARMv7 and ARM64 Android and for x86-64 Linux. Releases of one
# major version agree, and so do the 64-bit systems.
SAME = {  # structure and field: offset with 4-byte and with 8-byte pointers
    ("Stream", "index"): (4, 8),
    ("Stream", "par"): (12, 16),
    ("Stream", "num"): (20, 32),
    ("Stream", "den"): (24, 36),
    ("Format", "input"): (4, 8),
    ("Format", "count"): (24, 44),
    ("Format", "streams"): (28, 48),
    ("Packet", "pts"): (8, 8),
    ("Packet", "data"): (24, 24),
    ("Packet", "size"): (28, 32),
    ("Packet", "index"): (32, 36),
    ("frame", "data"): (0, 0),
    ("frame", "lines"): (32, 64),
    ("frame", "samples"): (76, 112),
    ("frame", "fmt"): (80, 116),
    ("parameters", "type"): (0, 0),
    ("parameters", "codec"): (4, 4),
    ("channels", "order"): (0, 0),
    ("channels", "count"): (4, 4),
    ("channels", "mask"): (8, 8),
}
OFFSETS = {  # by major version of libavutil
    58: {  # FFmpeg 6
        ("frame", "pts"): (104, 136),
        ("frame", "rate"): (168, 208),
        ("parameters", "channels"): (136, 144),
    },
    59: {  # FFmpeg 7
        ("frame", "pts"): (104, 136),
        ("frame", "rate"): (152, 192),
        ("parameters", "channels"): (112, 128),
    },
    60: {  # FFmpeg 8
        ("frame", "pts"): (96, 136),
        ("frame", "rate"): (132, 180),
        ("parameters", "channels"): (112, 128),
    },
    61: {  # FFmpeg 9
        ("frame", "pts"): (96, 136),
        ("frame", "rate"): (132, 180),
        ("parameters", "channels"): (112, 128),
    },
}


def with_pointer(kind, pointer):
    """The same type with integers of a chosen size in place of its pointers.

    64-bit integers keep their alignment of 8 bytes, as on 32-bit ARM.
    """
    if kind is c.c_void_p or issubclass(kind, c._Pointer):
        return pointer
    if issubclass(kind, c.Array):
        return with_pointer(kind._type_, pointer) * kind._length_
    if issubclass(kind, c.Structure):
        fields = [(name, with_pointer(t, pointer)) for name, t in kind._fields_]
        return type(kind.__name__, (c.Structure,), {"_fields_": fields})
    return kind


class Layouts(unittest.TestCase):
    def test_offsets_of_each_version_and_pointer_size(self):
        self.assertEqual(set(reader.LAYOUTS), set(OFFSETS))
        for major, layout in reader.LAYOUTS.items():
            kinds = {
                "Stream": reader.Stream,
                "Format": reader.Format,
                "Packet": reader.Packet,
                "frame": layout.frame,
                "parameters": layout.parameters,
                "channels": dict(layout.parameters._fields_)["channels"],
            }
            for i, pointer in enumerate((c.c_uint32, c.c_uint64)):
                found = {n: with_pointer(k, pointer) for n, k in kinds.items()}
                for (name, field), offsets in {**SAME, **OFFSETS[major]}.items():
                    with self.subTest(major=major, bits=32 * (i + 1), of=(name, field)):
                        offset = getattr(found[name], field).offset
                        self.assertEqual(offset, offsets[i])


def load_ffmpeg():
    """Make the functions of an installed FFmpeg visible to CDLL(None)."""
    folders = [Path("/opt/homebrew/lib"), Path("/usr/local/lib")]
    for name in ("avutil", "avcodec", "avformat"):
        files = [folder / f"lib{name}.dylib" for folder in folders]
        found = [str(file) for file in files if file.exists()]
        found.append(ctypes.util.find_library(name))
        if not found[0]:
            return "no FFmpeg library is installed here"
        try:
            c.CDLL(found[0], mode=c.RTLD_GLOBAL)
        except OSError:
            return "the installed FFmpeg library does not load"
    try:
        major = c.CDLL(None).avutil_version() >> 16
    except AttributeError:
        return "the installed FFmpeg library is not visible"
    if major not in reader.LAYOUTS:
        return f"libavutil {major} is installed, not one of {sorted(reader.LAYOUTS)}"
    return None


MISSING = load_ffmpeg()
if MISSING:
    print(f"The self-test does not run with a real library: {MISSING}")
PROGRAM = shutil.which("ffmpeg")
NO_PROGRAM = None if PROGRAM else "no ffmpeg program is installed here to make a film"
if NO_PROGRAM:
    print(f"No film is read: {NO_PROGRAM}")

# The speech of the film: a tone of 0.3 s at each multiple of BEAT seconds.
BEAT = 1.037
SPEECH = f"0.4*sin(2*PI*440*t)*lt(mod(t\\,{BEAT})\\,0.3)"
OTHER = "0.3*sin(2*PI*700*t)"  # in every channel that must not be read
TRACKS = {  # by number of the soundtrack
    0: ("5.1", f"{OTHER}|{OTHER}|{SPEECH}|{OTHER}|{OTHER}|{OTHER}", 48000, "ac3"),
    1: ("stereo", f"{SPEECH}|{OTHER}", 44100, "aac"),
    2: ("mono", SPEECH, 48000, "ac3"),
    3: ("5.1", f"{OTHER}|{OTHER}|{SPEECH}|{OTHER}|{OTHER}|{OTHER}", 48000, "truehd"),
}


def make_film(path, begin=0, seconds=40):
    """Write a film with a small picture and all TRACKS. begin: its first timestamp."""
    command = [PROGRAM, "-nostdin", "-v", "error", "-f", "lavfi"]
    command += ["-i", f"testsrc=s=64x64:r=25:d={seconds}"]
    maps = ["-map", "0:v", "-c:v", "mpeg4"]
    for number, (layout, tones, rate, codec) in TRACKS.items():
        source = f"aevalsrc={tones}:c={layout}:s={rate}:d={seconds}"
        command += ["-f", "lavfi", "-i", source]
        maps += ["-map", str(number + 1), f"-c:a:{number}", codec]
    maps += ["-strict", "-2", "-output_ts_offset", str(begin), str(path)]
    subprocess.run(command + maps, check=True)


class FilmSource(http.server.ThreadingHTTPServer):
    """Serve one file at any address, and note the addresses.

    stall: send nothing more after this many bytes of an answer, None: send all.
    """

    daemon_threads = True

    def __init__(self, data):
        self.data, self.stall = data, None
        self.asked = []
        self.stopped = threading.Event()
        super().__init__(("127.0.0.1", 0), FilmHandler)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server_port}"
        self.url = self.address + "/secret-title.mkv?key=secret"

    def handle_error(self, *_):
        pass

    def close(self):
        self.stopped.set()
        self.shutdown()
        self.server_close()


class FilmHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        source = self.server
        source.asked.append(self.path)
        size = len(source.data)
        asked = self.headers.get("Range", "bytes=0-")
        first, last = re.match(r"bytes=(\d+)-(\d*)", asked).groups()
        first, last = int(first), min(size, int(last or size) + 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {first}-{last - 1}/{size}")
        self.send_header("Content-Length", str(last - first))
        self.end_headers()
        end = last if source.stall is None else min(last, first + source.stall)
        self.wfile.write(source.data[first:end])
        if end < last:
            source.stopped.wait(20)


def beats(rate, pcm):
    """Seconds at which each tone of the speech begins."""
    found, quiet = [], 0.0
    for i, value in enumerate(array.array("h", bytes(pcm))):
        if abs(value) > 2500:
            if i - quiet > 0.4 * rate:
                found.append(i / rate)
            quiet = i
    return found


def expected_beats(start, seconds):
    """The same for a sample of the film. The first tone can begin before the sample."""
    times = [n * BEAT - start for n in range(200)]
    return [t for t in times if 0.5 < t < seconds - 0.1]


class SoundCase(unittest.TestCase):
    def assert_speech(self, sound, start, seconds):
        """Only the speech channel, all of it, and at the right time within 20 ms."""
        rate, pcm = sound
        self.assertEqual(len(pcm), 2 * rate * seconds)
        found = [t for t in beats(rate, pcm) if 0.5 < t < seconds - 0.1]
        wanted = expected_beats(start, seconds)
        self.assertEqual(len(found), len(wanted), found)
        for got, right in zip(found, wanted):
            self.assertAlmostEqual(got, right, delta=0.02)


OBJECTS = {  # function that makes an object: function that frees it
    "avformat_alloc_context": "avformat_free_context",
    "avcodec_alloc_context3": "avcodec_free_context",
    "av_packet_alloc": "av_packet_free",
    "av_frame_alloc": "av_frame_free",
}
FAILS = {  # result of a function that fails
    "avformat_alloc_context": None,
    "avformat_new_stream": None,
    "avcodec_find_decoder_by_name": None,
    "avcodec_alloc_context3": None,
    "av_dict_set": -1,
    "avcodec_open2": -1,
    "avcodec_parameters_from_context": -1,
    "av_packet_alloc": None,
    "av_frame_alloc": None,
    "av_new_packet": -1,
    "avcodec_send_packet": -1,
    "avcodec_receive_frame": -1,
    "av_get_sample_fmt_name": None,
}


class Counted:
    """A function of the library that notes each successful call."""

    def __init__(self, function, name, calls):
        self.__dict__.update(function=function, name=name, calls=calls)

    def __setattr__(self, name, value):  # restype and argtypes
        setattr(self.function, name, value)

    def __call__(self, *args):
        result = self.function(*args)
        if self.name not in OBJECTS or result:
            self.calls.append(self.name)
        return result


class Library:
    """The real library without one function, or with others in place of its own."""

    def __init__(self, missing=None, **changed):
        self.real, self.calls = c.CDLL(None), []
        self.missing, self.changed = missing, changed

    def __getattr__(self, name):
        if name == self.missing:
            raise AttributeError(name)
        if name in self.changed:
            return self.changed[name]
        return Counted(getattr(self.real, name), name, self.calls)


class Check(unittest.TestCase):
    def setUp(self):
        self.lines = []
        for name, value in (("checked_library", []), ("report", self.lines.append)):
            patch = mock.patch.object(reader, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def check(self, library):
        """Return the version and the result from the line of the log."""
        with mock.patch.object(reader, "open_library", return_value=library):
            found = reader.check_library()
        match = re.fullmatch(
            r"decoder ffmpeg (\S+) self-test (passed|failed [a-z][a-z -]*) (\d+\.\d) s",
            self.lines.pop(),
        )
        self.assertTrue(match)
        self.assertEqual(self.lines, [])
        self.assertEqual(found is library, match[2] == "passed")
        self.assertLess(float(match[3]), 1)
        return match[1], match[2]


class Refusal(Check):
    def fake(self, version=b"10.0-Kodi", major=62):
        # A plain object, so any other function is missing.
        return mock.Mock(
            spec=["av_version_info", "avutil_version"],
            av_version_info=mock.Mock(return_value=version),
            avutil_version=mock.Mock(return_value=major << 16 | 0x1234),
        )

    def test_unknown_versions_are_refused_before_any_other_call(self):
        for major in (57, 62):
            self.assertEqual(
                self.check(self.fake(major=major)), ("10.0-Kodi", "failed version")
            )

    def test_missing_functions(self):
        self.assertEqual(self.check(self.fake(major=61))[1], "failed function")
        self.assertEqual(self.check(mock.Mock(spec=[])), ("?", "failed function"))

    def test_the_version_text_is_safe_for_the_log(self):
        for text, shown in (
            (b"8.1.2-Kodi", "8.1.2-Kodi"),
            (b"7.1.5-0+deb13u1", "7.1.5-0+deb13u1"),
            (b"9 http://x/\n[B]\xff", "9httpxB"),
            (b"1" * 99, "1" * 30),
            (b"", "?"),
            (None, "?"),
        ):
            self.assertEqual(self.check(self.fake(text))[0], shown)

    def test_a_failed_check_is_kept_as_an_unsupported_reader(self):
        # The last one stands for any error that nobody thought of.
        for error, stage in (
            (OSError("x"), "library"),
            (AttributeError("x"), "function"),
            (ValueError("x"), "error"),
        ):
            reader.checked_library.clear()
            with mock.patch.object(reader, "open_library", side_effect=error) as load:
                for _ in range(2):
                    with self.assertRaises(reader.Failure) as caught:
                        reader.sample(
                            "https://source.invalid/film.mkv", 5, 1, lambda: True, 5000
                        )
                    self.assertEqual(caught.exception.reason, "reader-unsupported")
                load.assert_called_once()
            (line,) = self.lines
            self.assertRegex(line, rf"^decoder ffmpeg \? self-test failed {stage} ")
            self.lines.clear()


@unittest.skipIf(MISSING, MISSING)
class SelfTest(Check):
    def check_freed(self, library):
        for make, free in OBJECTS.items():
            self.assertEqual(library.calls.count(make), library.calls.count(free), free)
        self.assertEqual(library.calls.count("av_dict_free"), 1)

    def test_the_installed_library_passes_once(self):
        library = Library()
        with mock.patch.object(reader, "open_library", return_value=library) as load:
            self.assertIs(reader.library(), library)
            self.assertIs(reader.library(), library)
        load.assert_called_once()
        (line,) = self.lines
        self.assertRegex(line, r"^decoder ffmpeg \S+ self-test passed 0\.\d s$")
        self.check_freed(library)

    def test_each_wrong_layout_is_reported(self):
        major = c.CDLL(None).avutil_version() >> 16
        right = reader.LAYOUTS[major]
        for frame in (reader.Frame6, reader.Frame7, reader.Frame8):
            for parameters in (reader.Parameters6, reader.Parameters7):
                wrong = reader.Layout(frame, parameters)
                if wrong == right:
                    continue
                stage = "channels" if parameters != right.parameters else "frame"
                library = Library()
                changed = mock.patch.dict(reader.LAYOUTS, {major: wrong})
                with self.subTest(wrong=wrong), changed:
                    self.assertEqual(self.check(library)[1], f"failed {stage}")
                    self.check_freed(library)

    def test_a_missing_function_is_reported(self):
        for name in ("avutil_version", "av_read_frame", *FAILS):
            with self.subTest(missing=name):
                self.assertEqual(self.check(Library(name))[1], "failed function")

    def test_everything_is_freed_after_a_failure(self):
        for name, result in FAILS.items():
            library = Library(**{name: mock.Mock(return_value=result)})
            with self.subTest(fails=name):
                self.assertRegex(self.check(library)[1], "^failed ")
                self.check_freed(library)


class Platform(unittest.TestCase):
    def test_where_the_functions_are(self):
        """None stands for the running program."""
        for platform, android, opened in (
            ("android", True, ["libkodi.so"]),
            ("linux", True, ["libkodi.so"]),  # Android with Python up to 3.12
            ("linux", False, ["libkodi.so", None]),
            ("darwin", False, [None]),
        ):

            def load(name, android=android):
                if name and not android:
                    raise OSError(name)
                return name or "program"

            with self.subTest(platform=platform, android=android):
                with mock.patch.object(reader.sys, "platform", platform):
                    with mock.patch.object(reader.c, "CDLL", side_effect=load) as cdll:
                        self.assertEqual(reader.open_library(), opened[-1] or "program")
                self.assertEqual([call[0][0] for call in cdll.call_args_list], opened)


@unittest.skipIf(MISSING or NO_PROGRAM, MISSING or NO_PROGRAM)
class RealFilm(SoundCase):
    def test_each_soundtrack_from_the_running_program(self):
        with tempfile.TemporaryDirectory() as folder:
            film = Path(folder) / "film.mkv"
            make_film(film)
            source = FilmSource(film.read_bytes())
        self.addCleanup(source.close)
        with mock.patch.object(reader, "checked_library", []):
            for track in TRACKS:
                for start in (0, 17.3):
                    with self.subTest(track=TRACKS[track], start=start):
                        sound = reader.sample(
                            source.url, start, 10, lambda: True, 10**8, track
                        )
                        self.assert_speech(sound, start, 10)


if __name__ == "__main__":
    unittest.main()
