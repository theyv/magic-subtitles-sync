# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Read short, timestamped PCM excerpts of a film.

With Kodi's own FFmpeg, version 6 to 9, or on Windows with an installed ffmpeg program.
"""

import array
import contextlib
import ctypes as c
import functools
import http.server
import operator
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
from typing import NamedTuple, Optional

import audio_program
from status import Failure

P, I, L = c.c_void_p, c.c_int, c.c_int64
PP = c.POINTER(P)

MIB = 1024**2
CHUNK = 65536
# Measured on a Chromecast: 65 s of the film held up to
# 1.64 times the average data, the relay cost 11-12 % of the direct speed, a paced
# read reached 0.9 of its pace, and opening plus decoding added about 4 s.
DENSE_SCENE = 1.64
RELAY_SPEED = 0.88
PACED_SPEED = 0.9
OVERHEAD = 4
# Used only when the size or duration is unknown, about 25 Mbit/s.
UNKNOWN_BITRATE = 3 * MIB
MIN_PACE = 655360
# FFmpeg reads everything before the first cluster at each open, also attached fonts.
# Only the data limit has this room: most films have a small header.
HEADER_ROOM = 40 * MIB
# FFmpeg waits for the data of a slow source, so the relay can pass it on at once. When
# the relay is blocked for this share of the time, the device cannot keep up.
BLOCKED_SHARE = 0.25
# AV_NOPTS_VALUE of FFmpeg: a frame without a time.
NO_TIME = -(2**63)
# Matroska muxers put up to this many frames into one block, which has one time.
BLOCK_FRAMES = 8
# Formats with 1,200 frames per second. Each frame costs the slow device the same calls
# from Python as a frame of AC-3, which is 38 times longer.
SHORT_FRAMES = (b"truehd", b"mlp")
# Short frames are converted together, in blocks of at least this many samples.
BLOCK_SAMPLES = 1024
# The loop looks for a stop once in so many packets. SourceLink.watch() ends a blocked
# read within 0.1 s in any case.
CHECK_PACKETS = 8
# AV_DISPOSITION_DEFAULT and _ORIGINAL. Every other flag names a special soundtrack.
USUAL_FLAGS = 1 | 4
DISCARD_ALL = 48  # AVDISCARD_ALL


class SampleLimits(NamedTuple):
    """Limits of one audio sample. Data in bytes, pace in bytes/s, time in seconds."""

    data: int
    pace: float  # 0: as fast as possible
    expected: Optional[float]  # noqa: UP045 - Python 3.9; None: unknown, do not hold
    need: float  # data of a dense scene, without the reserve in data


def plan_sample(size, duration, speed=None, seconds=65, within=None):
    """Data limit, pace and expected time of a sample, for a dense scene of the film.

    size in bytes, duration in seconds, speed in bytes/s from probe_speed().
    within: seconds that a background sample may take; it sets the pace. None: no pace.
    """
    known = bool(size and duration and size > 0 and duration > 0)
    bitrate = size / duration if known else UNKNOWN_BITRATE
    # The seek lands on a keyframe before the sample. 4 MiB cover a normal header.
    need = bitrate * DENSE_SCENE * (seconds + 1)
    if known:
        need = min(need, size)
    need += 4 * MIB
    pace = 0
    if within:
        pace = max(MIN_PACE, need / max(1, within - OVERHEAD) / PACED_SPEED)
    expected = None
    if known and speed and speed > 0:
        real = speed * RELAY_SPEED
        if pace:
            real = min(real, pace * PACED_SPEED)
        expected = need / real + OVERHEAD
    return SampleLimits(round(need * 1.25) + HEADER_ROOM, pace, expected, need)


class WaitingTime:
    """Add up the seconds that threads spend in "with" blocks of this object."""

    def __init__(self):
        self.ended = 0.0
        self.running = {}  # thread and the time since it waits

    def __enter__(self):
        self.running[threading.get_ident()] = time.monotonic()

    def __exit__(self, *_):
        self.ended += time.monotonic() - self.running.pop(threading.get_ident())

    def total(self, now):
        return self.ended + sum(now - began for began in list(self.running.values()))


class SampleProgress:
    """Follow a running read from another thread: bytes read, seconds of audio.

    connected: seconds until the source answered a speed test, None: not yet.
    track: number of the soundtrack that is read, None: not known yet.
    """

    def __init__(self):
        self.began = None  # time.monotonic() of the start
        self.source = WaitingTime()  # of the relay, for the source or the pace
        self.decoder = WaitingTime()  # of the relay, until FFmpeg takes the data
        self.track = None
        self.data = 0
        self.connected = None
        self.audio = 0.0
        self.wanted = 0.0
        self.first = None  # time.monotonic() and audio at the first decoded audio

    def add_audio(self, audio):
        self.audio = audio
        if self.first is None and audio > 0:
            self.first = time.monotonic(), audio

    def seconds_left(self, now):
        """Project the remaining read time. None until the audio flows."""
        if self.first is None:
            return None
        began, base = self.first
        gained = self.audio - base
        if gained <= 0 or now <= began:
            return None
        return max(0, self.wanted - self.audio) * (now - began) / gained

    def device_too_slow(self, now):
        """The device limits this read, not the source."""
        if self.began is None:
            return False
        return self.decoder.total(now) >= BLOCKED_SHARE * (now - self.began)


class Stream(c.Structure):
    _fields_ = [
        ("klass", P),
        ("index", I),
        ("id", I),
        ("par", P),
        ("priv", P),
        ("num", I),
        ("den", I),
    ]


class Format(c.Structure):
    _fields_ = [
        ("klass", P),
        ("input", c.POINTER(c.c_char_p)),  # AVInputFormat starts with its name
        ("prefix", P * 3),
        ("flags", I),
        ("count", I),
        ("streams", c.POINTER(c.POINTER(Stream))),
    ]


class Packet(c.Structure):
    _fields_ = [
        ("buf", P),
        ("pts", L),
        ("dts", L),
        ("data", P),
        ("size", I),
        ("index", I),
    ]


# The structures of FFmpeg that differ between its major versions, up to the last field in
# use. ctypes aligns the fields as C does, so they fit 32-bit and 64-bit pointers.
FRAME_START = [
    ("data", P * 8),
    ("lines", I * 8),
    ("extra", P),
    ("w", I),
    ("h", I),
    ("samples", I),
    ("fmt", I),
]


class Frame6(c.Structure):
    _fields_ = [
        *FRAME_START,
        ("key", I),
        ("type", I),
        ("aspect", I * 2),
        ("pts", L),
        ("dts", L),
        ("tb", I * 2),
        ("coded_number", I),
        ("display_number", I),
        ("quality", I),
        ("opaque", P),
        ("repeat", I),
        ("interlaced", I),
        ("top_first", I),
        ("palette", I),
        ("reordered", L),
        ("rate", I),
    ]


class Frame7(c.Structure):
    _fields_ = [
        *FRAME_START,
        ("key", I),
        ("type", I),
        ("aspect", I * 2),
        ("pts", L),
        ("dts", L),
        ("tb", I * 2),
        ("quality", I),
        ("opaque", P),
        ("repeat", I),
        ("interlaced", I),
        ("top_first", I),
        ("palette", I),
        ("rate", I),
    ]


class Frame8(c.Structure):
    _fields_ = [
        *FRAME_START,
        ("type", I),
        ("aspect", I * 2),
        ("pts", L),
        ("dts", L),
        ("tb", I * 2),
        ("quality", I),
        ("opaque", P),
        ("repeat", I),
        ("rate", I),
    ]


class ChannelLayout(c.Structure):
    _fields_ = [
        ("order", I),
        ("count", I),
        ("mask", c.c_uint64),  # valid only in the native order (1)
        ("opaque", P),
    ]


class Parameters6(c.Structure):
    """AVCodecParameters"""

    _fields_ = [
        ("type", I),
        ("codec", I),
        ("tag", I),
        ("extra", P),
        ("extra_size", I),
        ("fmt", I),
        ("bitrate", L),
        ("video", I * 15),  # bits_per_coded_sample to video_delay
        ("old_mask", c.c_uint64),
        ("audio", I * 7),  # channels to seek_preroll
        ("channels", ChannelLayout),
    ]


class Parameters7(c.Structure):
    """AVCodecParameters"""

    _fields_ = [
        ("type", I),
        ("codec", I),
        ("tag", I),
        ("extra", P),
        ("extra_size", I),
        ("side_data", P),
        ("side_count", I),
        ("fmt", I),
        ("bitrate", L),
        ("video", I * 17),  # bits_per_coded_sample to video_delay
        ("channels", ChannelLayout),
    ]


class Layout(NamedTuple):
    frame: type
    parameters: type


# By the major version of libavutil: FFmpeg 6, 7, 8 and 9.
LAYOUTS = {
    58: Layout(Frame6, Parameters6),
    59: Layout(Frame7, Parameters7),
    60: Layout(Frame8, Parameters7),
    61: Layout(Frame8, Parameters7),
}


def open_library():
    """The library or program that holds Kodi's FFmpeg."""
    if sys.platform != "darwin":
        # Only Android has this file. Python names that platform "linux" before 3.13.
        with contextlib.suppress(OSError):
            return c.CDLL("libkodi.so")
    # On Linux and macOS, the running program and the libraries that it is linked with.
    return c.CDLL(None)


def bind(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = result, list(args)


def bind_functions(lib):
    """Declare every function in use. A missing one raises AttributeError."""
    S = c.c_char_p
    bind(lib, "avformat_open_input", I, PP, S, P, PP)
    bind(lib, "avformat_close_input", None, PP)
    bind(lib, "avformat_find_stream_info", I, P, P)
    bind(lib, "av_find_best_stream", I, P, I, I, I, PP, I)
    bind(lib, "avcodec_alloc_context3", P, P)
    bind(lib, "avcodec_parameters_to_context", I, P, P)
    bind(lib, "avcodec_open2", I, P, P, PP)
    bind(lib, "avcodec_free_context", None, PP)
    bind(lib, "av_dict_set", I, PP, S, S, I)
    bind(lib, "av_dict_free", None, PP)
    bind(lib, "av_packet_alloc", P)
    bind(lib, "av_frame_alloc", P)
    bind(lib, "av_packet_unref", None, P)
    bind(lib, "av_packet_free", None, PP)
    bind(lib, "av_frame_free", None, PP)
    bind(lib, "av_read_frame", I, P, P)
    bind(lib, "av_seek_frame", I, P, I, L, I)
    bind(lib, "avcodec_flush_buffers", None, P)
    bind(lib, "avcodec_send_packet", I, P, P)
    bind(lib, "avcodec_receive_frame", I, P, P)
    bind(lib, "av_get_sample_fmt_name", S, I)
    bind(lib, "av_opt_get_int", I, P, S, I, c.POINTER(L))
    bind(lib, "av_opt_set_int", I, P, S, L, I)
    bind(lib, "avcodec_get_name", S, I)
    # Only for the self-test.
    bind(lib, "avformat_alloc_context", P)
    bind(lib, "avformat_new_stream", P, P, P)
    bind(lib, "avformat_free_context", None, P)
    bind(lib, "avcodec_find_decoder_by_name", P, S)
    bind(lib, "avcodec_parameters_from_context", I, P, P)
    bind(lib, "av_new_packet", I, P, I)


def report(line):
    """Receives one line about the self-test. The service puts its log here."""


checked_library = []  # empty before the self-test, then the library or None
library_check = threading.Lock()


def library():
    """Kodi's FFmpeg with its layout. The self-test runs once, also when it fails."""
    with library_check:
        if not checked_library:
            checked_library.append(check_library())
    ensure(checked_library[0], "library", "reader-unsupported")
    return checked_library[0]


def check_library():
    """Return the library, or None when its version or its self-test does not fit."""
    began = time.monotonic()
    lib, version, result = None, "?", "passed"
    try:
        lib = open_library()
        bind(lib, "av_version_info", c.c_char_p)
        version = version_word(lib.av_version_info())
        bind(lib, "avutil_version", I)
        lib.layout = LAYOUTS.get(lib.avutil_version() >> 16)
        ensure(lib.layout, "version")
        bind_functions(lib)
        self_test(lib)
    except Failure as failure:
        result = f"failed {failure.stage}"
    except OSError:
        result = "failed library"
    except AttributeError:
        result = "failed function"
    except Exception:  # noqa: BLE001 - the film must go on without this reader
        result = "failed error"
    report_check(version, result, began)
    return lib if result == "passed" else None


def version_word(text):
    """A version of FFmpeg in a form that is safe for the log."""
    text = (text or b"").decode("ascii", "replace")
    return re.sub(r"[^0-9A-Za-z.+-]", "", text)[:30] or "?"


def report_check(version, result, began):
    seconds = time.monotonic() - began
    report(f"decoder ffmpeg {version} self-test {result} {seconds:.1f} s")


def reads_with_program():
    """Kodi for Windows has FFmpeg inside, but offers none of its functions."""
    return sys.platform == "win32"


working_programs = set()  # paths of programs that have passed their check


def check_program(path):
    """Raise Failure without a program that starts. The viewer may repair that at any
    time, so only a good result is kept."""
    began = time.monotonic()
    version, result = "?", "passed"
    try:
        ensure(path, "not found")
        version = version_word(audio_program.read_version(path))
        working_programs.add(path)
    except Failure as failure:
        result = f"failed {failure.stage}"
    report_check(version, result, began)
    ensure(result == "passed", "program", "program-missing")


def choose_reader(setting=""):
    """Return the function that reads the sound on this platform, after its self-test.

    Raise Failure when there is none. Call it before a pause for a sample, so that the
    film does not stop in vain.
    setting: path of an ffmpeg program that the viewer entered, only for Windows.
    """
    if not reads_with_program():
        return functools.partial(decode_sample, library())
    path = audio_program.find(setting)
    with library_check:
        if path not in working_programs:
            check_program(path)

    def read_sample(link, local, start, seconds, audio, _instead):
        # A PC decodes TrueHD fast enough, so no other soundtrack replaces it.
        return audio_program.read_sample(path, link, local, start, seconds, audio)

    return read_sample


def close():
    """The addon ends. Without this, a program could outlive Kodi."""
    audio_program.end_all()


def self_test(f):
    """Let FFmpeg fill its own objects and compare what the layouts read.

    Not covered, because only a real film fills them: the format name, the time base and
    the track number of a packet. Their places are the same in FFmpeg 6 to 9.
    """
    count, rate, pts = 77, 44123, 0x123456789
    # In 3.1 the mask alone tells where the center is, see speech_channel().
    channels, center = 4, 2
    signal = array.array("h", range(count * channels))
    ctx, dec, packet, frame, options = P(), P(), P(), P(), P()
    try:
        ctx = P(f.avformat_alloc_context())
        ensure(ctx, "objects")
        fmt = c.cast(ctx, c.POINTER(Format)).contents
        for i in range(3):
            ensure(fmt.count == i, "streams")
            made = f.avformat_new_stream(ctx, None)
            ensure(made and fmt.count == i + 1 and fmt.streams, "streams")
            ensure(c.cast(fmt.streams, PP)[i] == made, "streams")
            ensure(fmt.streams[i].contents.index == i, "streams")
        stream = fmt.streams[2]
        ensure(stream.contents.par, "streams")

        codec = f.avcodec_find_decoder_by_name(b"pcm_s16le")
        dec = P(f.avcodec_alloc_context3(codec) if codec else None)
        ensure(dec, "codec")
        for k, v in ((b"ar", b"%d" % rate), (b"ch_layout", b"3.1")):
            ensure(f.av_dict_set(c.byref(options), k, v, 0) >= 0, "codec")
        ensure(f.avcodec_open2(dec, codec, c.byref(options)) >= 0, "codec")
        ensure(
            f.avcodec_parameters_from_context(stream.contents.par, dec) >= 0,
            "parameters",
        )
        ensure(codec_type(stream) == 1, "parameters")
        ensure(codec_name(f, stream) == b"pcm_s16le", "parameters")
        speech = speech_channel(f.layout, stream.contents.par)
        ensure(speech == (channels, center), "channels")

        packet, frame = P(f.av_packet_alloc()), P(f.av_frame_alloc())
        ensure(packet and frame, "objects")
        size = len(signal) * signal.itemsize
        ensure(f.av_new_packet(packet, size) >= 0, "packet")
        pkt = c.cast(packet, c.POINTER(Packet)).contents
        # A new packet has no time, so this also shows that pts is safe to write.
        ensure(pkt.size == size and pkt.data and pkt.pts == NO_TIME, "packet")
        ensure(pkt.index == 0, "packet")
        c.memmove(pkt.data, signal.tobytes(), size)
        pkt.pts = pts
        ensure(f.avcodec_send_packet(dec, packet) >= 0, "decoding")
        ensure(f.avcodec_receive_frame(dec, frame) >= 0, "decoding")
        fr = c.cast(frame, c.POINTER(f.layout.frame)).contents
        ensure((fr.rate, fr.samples, fr.pts) == (rate, count, pts), "frame")
        form = sound_format(f.av_get_sample_fmt_name(fr.fmt), *speech)
        sound = pcm(frame_bytes(fr, count, form), form)
        ensure(sound == signal[center::channels].tobytes(), "sound")
    finally:
        f.av_dict_free(c.byref(options))
        if packet:
            f.av_packet_free(c.byref(packet))
        if frame:
            f.av_frame_free(c.byref(frame))
        if dec:
            f.avcodec_free_context(c.byref(dec))
        if ctx:
            f.avformat_free_context(ctx)


def ensure(ok, stage, reason="internal"):
    if not ok:
        raise Failure(reason, stage)


def connection_lost(**details):
    return Failure("connection-lost", "connection lost", **details)


class SourceLink:
    """Limits, progress and stop reason of one read, shared by all its threads."""

    def __init__(self, url, active, limit, pace=0, deadline=None, progress=None):
        self.url, self.active, self.limit = url, active, limit
        self.pace, self.deadline = pace, deadline
        self.progress = progress or SampleProgress()
        self.began = self.progress.began = time.monotonic()
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.stop = None  # "deadline" or "cancelled", whichever came first
        self.spent = False  # the data limit ended the read
        self.reserved = 0
        self.slot = self.began
        self.size = None
        self.ticket = 0
        self.trouble = None  # Failure of the newest request, None when it works
        self.sockets = set()

    def __enter__(self):
        try:
            parts = urllib.parse.urlsplit(self.url)
            good = (
                parts.scheme in ("http", "https")
                and parts.hostname
                and not parts.username
                and "|" not in self.url
                and parts.path.lower().endswith(
                    (".mkv", ".mp4", ".m4v", ".webm", ".mov")
                )
            )
        except ValueError:
            good = False
        ensure(good, "address", "source-refused")
        self.watcher = threading.Thread(target=self.watch, daemon=True)
        self.watcher.start()
        return self

    def __exit__(self, *_):
        self.close()
        self.watcher.join(1)

    def watch(self):
        # A blocked socket read cannot see the deadline or a cancellation.
        while not self.closed.wait(0.1):
            if self.halted():
                self.disconnect()
                return

    def halted(self):
        """The reason why the caller's deadline or a cancellation ended the read."""
        if self.stop is None:
            late = self.deadline is not None and time.monotonic() >= self.deadline
            if late or not self.active():
                with self.lock:
                    self.stop = self.stop or ("deadline" if late else "cancelled")
        return self.stop

    def over(self):
        return self.closed.is_set() or self.spent or bool(self.halted())

    def close(self):
        self.closed.set()
        self.disconnect()

    def disconnect(self):
        with self.lock:
            sockets = list(self.sockets)
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    @contextlib.contextmanager
    def interruptible(self, sock):
        with self.lock:
            self.sockets.add(sock)
        try:
            if self.closed.is_set() or self.stop:
                self.disconnect()
            yield
        finally:
            with self.lock:
                self.sockets.discard(sock)

    def explain(self, failure):
        """Name the limit or connection behind a failed step, with the amounts."""
        stop = self.halted()
        cause = self.trouble
        if stop == "cancelled":
            cause = Failure("cancelled", stop)
        elif stop:
            slow = self.progress.device_too_slow(time.monotonic())
            cause = Failure("device-slow" if slow else "too-heavy", stop)
        elif self.spent:
            cause = Failure("too-heavy", "data limit")
        reason, stage, details = failure.reason, failure.stage, failure.details
        if cause:
            step = "read" if stage == "short audio" else stage
            reason, stage = cause.reason, f"{step} {cause.stage}"
            details = cause.details
        return Failure(
            reason,
            stage,
            mib=round(self.progress.data / MIB, 1),
            seconds=round(time.monotonic() - self.began, 1),
            audio=round(self.progress.audio, 1),
            **details,
        )

    @contextlib.contextmanager
    def fetch(self, get, first, last=""):
        """Open one range. Yield its raw body, last byte and the size of the film."""
        left = 6
        if self.deadline is not None:
            left = min(left, max(0.1, self.deadline - time.monotonic()))
        try:
            with self.progress.source:
                response = get(
                    self.url,
                    headers={
                        "Range": f"bytes={first}-{last}",
                        "Accept-Encoding": "identity",
                    },
                    stream=True,
                    allow_redirects=False,
                    timeout=(min(4, left), left),
                )
        except ValueError:  # an address that requests cannot use
            raise Failure("source-refused", "address") from None
        except Exception:  # noqa: BLE001 - its message holds the signed URL
            raise connection_lost() from None
        with response:
            code = response.status_code
            if code in (408, 429) or code >= 500:
                raise connection_lost(status=code)
            match = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", "")
            )
            if (
                code != 206
                or not match
                or int(match[1]) != first
                or not first <= int(match[2]) < int(match[3])
                or (last != "" and int(match[2]) > last)
            ):
                raise Failure("source-refused", "refused", status=code)
            self.size = int(match[3])
            with contextlib.ExitStack() as stack:
                # The duplicate stays valid when the library closes its own socket.
                # Without it, the timeouts still end a blocked read.
                # An answer without a body is closed already and has no socket.
                with contextlib.suppress(OSError, ValueError):
                    if not response.raw.closed:
                        sock = socket.fromfd(
                            response.raw.fileno(), socket.AF_INET, socket.SOCK_STREAM
                        )
                        stack.callback(sock.close)
                        stack.enter_context(self.interruptible(sock))
                yield response.raw, int(match[2]), self.size

    def read_chunk(self, raw, remaining):
        """Read within the pace and data limit. Empty: the read is over or lost."""
        # Seeking can start a second request before the first one ends. Reserve
        # time and bytes before releasing the lock.
        with self.lock:
            count = min(CHUNK, remaining, self.limit - self.reserved)
            if count <= 0:
                self.spent = True
                return b""
            self.reserved += count
            now = time.monotonic()
            wait = max(0, self.slot - now)
            self.slot = now + wait + (count / self.pace if self.pace else 0)
        data = b""
        if wait:
            with self.progress.source:
                self.closed.wait(wait)
        try:
            if not self.over():
                with self.progress.source:
                    data = raw.read(count)
        except Exception:  # noqa: BLE001 - raw transport errors vary by Kodi build
            data = b""
        with self.lock:
            self.reserved -= count - len(data)
            self.progress.data += len(data)
        return data

    def report(self, ticket, trouble):
        # FFmpeg drops a request when it seeks. Only the newest one explains a failure.
        with self.lock:
            if ticket == self.ticket:
                self.trouble = trouble

    def forward(self, first, last, start_reply, write):
        """Copy one range of the film to FFmpeg."""
        import requests

        with self.lock:
            self.ticket += 1
            ticket = self.ticket
            # Holds if FFmpeg gives up before the source answers.
            self.trouble = connection_lost()
        try:
            with self.fetch(requests.get, first, last) as (raw, end, size):
                self.report(ticket, None)
                remaining = end - first + 1
                start_reply(f"bytes {first}-{end}/{size}", remaining)
                while remaining and not self.over():
                    data = self.read_chunk(raw, remaining)
                    if not data:
                        if not self.over():
                            self.report(ticket, connection_lost())
                        return
                    remaining -= len(data)
                    with self.progress.decoder:
                        write(data)
        except Failure as failure:
            self.report(ticket, failure)
            raise


class SourceSpeed(NamedTuple):
    speed: float  # bytes/s of a direct read, without the relay
    size: int  # bytes of the whole film


def probe_speed(
    url, fraction, active, size=None, limit=8 * MIB, seconds=2, progress=None
):
    """Speed test at a position of the film (0 to 1). Raise Failure without a result.

    Reads at most limit bytes for at most seconds, plus the time to connect.
    progress: a SampleProgress, which tells more than the speed, also after a failure.
    """
    import requests

    link = SourceLink(
        url, active, limit, deadline=time.monotonic() + 6, progress=progress
    )
    try:
        with link, requests.Session() as session:
            if not size:
                with link.fetch(session.get, 0, 0) as (raw, _, _):
                    link.progress.connected = time.monotonic() - link.began
                    raw.read(1)
                size = link.size
            first = max(0, min(int(size * fraction), size - limit))
            with link.fetch(session.get, first) as (raw, end, _):
                began = time.monotonic()
                if link.progress.connected is None:
                    link.progress.connected = began - link.began
                link.deadline = min(link.deadline, began + seconds)
                remaining = end - first + 1
                marks = [(began, 0)]
                while remaining:
                    data = link.read_chunk(raw, remaining)
                    if not data:
                        break
                    remaining -= len(data)
                    marks.append((time.monotonic(), link.progress.data))
                # A source that went silent counts with the time of the silence.
                marks.append((time.monotonic(), link.progress.data))
                if link.halted() == "cancelled" or not link.progress.data:
                    raise connection_lost()
                if remaining and not link.over():
                    raise connection_lost()
    except Failure as failure:
        link.trouble = failure
        raise link.explain(Failure(failure.reason, "probe")) from None
    return SourceSpeed(measured_speed(marks), link.size)


def measured_speed(marks):
    """Bytes/s from (time, bytes) marks. The first MiB is the start of the connection."""
    end, total = marks[-1]
    began, base = marks[0]
    for stamp, data in marks:
        if data >= MIB and total - data >= MIB / 4:
            began, base = stamp, data
            break
    return (total - base) / max(end - began, 0.001)


@contextlib.contextmanager
def relay(link):
    """Isolate signed URLs from native logging. No forwarding of arbitrary paths."""
    path = "/" + secrets.token_hex(20)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            # FFmpeg may stop reading while a slow device decodes.
            self.connection.settimeout(30)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, CHUNK)
            if self.path != path or link.over():
                self.send_error(403)
                return
            m = re.fullmatch(
                r"bytes=(\d+)-(\d*)", self.headers.get("Range", "bytes=0-")
            )
            if not m or (link.size is not None and int(m[1]) >= link.size):
                self.send_error(416)
                return
            try:
                with link.interruptible(self.connection):
                    link.forward(
                        int(m[1]),
                        int(m[2]) if m[2] else "",
                        self.start_reply,
                        self.wfile.write,
                    )
            except Failure:
                self.send_error(502)
            except Exception:  # noqa: BLE001 - do not let library errors log the signed URL
                return

        def start_reply(self, content_range, length):
            self.send_response(206)
            self.send_header("Content-Range", content_range)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()

    workers = []

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, *a):
            pass

        def process_request(self, request, client_address):
            worker = threading.Thread(
                target=self.process_request_thread,
                args=(request, client_address),
                daemon=True,
            )
            workers.append(worker)
            worker.start()

    with Server(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True).start()
        try:
            yield (f"http://127.0.0.1:{server.server_port}" + path).encode()
        finally:
            link.close()
            server.shutdown()
            # Only a request that still connects can outlive this, by its timeout.
            limit = time.monotonic() + 1
            for worker in workers:
                worker.join(max(0, limit - time.monotonic()))


class SoundFormat(NamedTuple):
    """Where decoded frames hold the speech."""

    kind: bytes  # flt, s16 or s32
    plane: int
    first: int  # position of the speech channel among the values of one sample
    step: int  # values per sample
    size: int  # bytes per sample


def sound_format(fmt, channels, idx):
    """Describe the frames of a sample format for speech in channel idx."""
    ensure(fmt in (b"flt", b"fltp", b"s16", b"s16p", b"s32", b"s32p"), "sample format")
    ensure(1 <= channels <= 8 and 0 <= idx < channels, "sample format")
    kind = fmt.rstrip(b"p")
    width = 2 if kind == b"s16" else 4
    if fmt.endswith(b"p"):
        return SoundFormat(kind, idx, 0, 1, width)
    return SoundFormat(kind, 0, idx, channels, channels * width)


def frame_bytes(frame, samples, form):
    """Copy the plane with the speech."""
    ptr = frame.data[form.plane]
    length = samples * form.size
    ensure(0 < samples <= 16384 and ptr and length <= frame.lines[0], "sample size")
    return c.string_at(ptr, length)


def pcm(data, form, first=0, stop=None, stride=1):
    """Convert only the requested samples of the speech channel to 16 bits."""
    if form.kind == b"s32":
        # The upper half of each value, on a little-endian processor. This saves a step
        # in Python for each of the million samples.
        buf = memoryview(data).cast("h")[2 * form.first + 1 :: 2 * form.step]
        return buf[first:stop:stride].tobytes()
    buf = memoryview(data).cast("f" if form.kind == b"flt" else "h")
    samples = buf[form.first :: form.step][first:stop:stride]
    if form.kind == b"s16":
        return samples.tobytes()
    # Avoid two Python min/max calls for each in-range float on ARMv7.
    values = (int(x * 28000) for x in samples)
    return array.array(
        "h", (x if -32768 <= x <= 32767 else 32767 if x > 0 else -32768 for x in values)
    ).tobytes()


def sample(
    url,
    start,
    seconds,
    active,
    limit,
    audio=-1,
    *,
    instead=None,
    pace=0,
    deadline=None,
    progress=None,
    program="",
):
    """Return (rate, PCM) of one stretch of film sound, or raise Failure.

    audio: number of the soundtrack that plays. instead: of one with the same speech, to
    read when the first one has very short frames and FFmpeg sees no reason against it.
    limit, pace and progress: see SampleLimits and SampleProgress.
    deadline: time.monotonic() of the caller, the only time limit of the whole read.
    program: see choose_reader().
    """
    ensure(start >= 0 and 0 < seconds <= 120, "window")
    link = SourceLink(url, active, limit, pace, deadline, progress)
    link.progress.wanted = seconds
    try:
        with link:
            ensure(not link.halted(), "start")
            read = choose_reader(program)
            with relay(link) as local:
                return read(link, local, start, seconds, audio, instead)
    except Failure as failure:
        raise link.explain(failure) from None


class FramePosition:
    """Join decoded frames, although the container rounds their times.

    Matroska stores whole milliseconds, but a TrueHD frame lasts 0.83 ms. So a frame
    follows the one before without a gap as long as its time agrees within a tick.
    Otherwise it goes to its time: sound is missing, or many small differences between
    the clock and the frames have added up.

    tick: samples of sound in one tick of the container's clock.
    """

    def __init__(self, tick):
        # Two rounded times differ from the truth by up to one tick together. The extra
        # sample is for a clock that was rounded before, such as 90 kHz.
        self.slack = tick + 1
        self.next = None
        self.early = []

    def place(self, stamp, samples):
        """Return the first sample of a frame, or None if nothing tells its position.

        stamp: its time in samples, None: unknown, as for later frames of a packet.
        """
        if self.next is None:
            if stamp is None:
                return None
            self.next = round(stamp)
        elif stamp is not None:
            late = stamp - self.next
            if -self.slack <= late <= self.slack:
                self.early.clear()
            elif -BLOCK_FRAMES * self.slack < late < 0:
                # FFmpeg derives the times inside a block from rounded lengths, so they
                # can be too early. The first frame of a block has the right one.
                self.early.append(late)
                if len(self.early) == BLOCK_FRAMES:
                    self.next += round(max(self.early))
                    self.early.clear()
            else:
                self.next = round(stamp)
                self.early.clear()
        first = self.next
        self.next += samples
        return first


class SampleSound:
    """The PCM of one sample. Adjacent frames are joined before the conversion.

    form: SoundFormat. start: of the sample, in seconds of the film.
    tick: samples of sound in one tick of the container's clock.
    """

    def __init__(self, form, source_rate, start, seconds, tick, progress):
        self.form, self.tick, self.progress = form, tick, progress
        self.origin = start * source_rate
        self.position = FramePosition(tick)
        self.stride = {32000: 2, 48000: 3}.get(source_rate, 1)
        self.rate = source_rate // self.stride
        self.total = round(seconds * self.rate)
        self.output = bytearray(self.total * 2)
        self.filled = self.covered_end = 0
        self.frames = []  # bytes that wait for their conversion
        self.first = self.end = 0  # their place, in source samples of the clip

    def add(self, frame, samples, pts):
        """Take a frame. True: a block of sound was converted."""
        stamp = None if pts == NO_TIME else pts * self.tick - self.origin
        first = self.position.place(stamp, samples)
        if first is None:
            return False
        converted = False
        if self.frames and first != self.end:
            self.convert()
            converted = True
        if not self.frames:
            self.first = first
        self.frames.append(frame_bytes(frame, samples, self.form))
        self.end = first + samples
        if self.end - self.first >= BLOCK_SAMPLES or self.complete():
            self.convert()
            converted = True
        return converted

    def complete(self):
        return self.end >= self.total * self.stride

    def convert(self):
        """Put the waiting frames into the output."""
        data = b"".join(self.frames)
        self.frames.clear()
        # Preserve the phase of decimating the entire timestamped clip. Each output
        # index i takes source sample i * stride.
        first, stride = self.first, self.stride
        a = max(0, (first + stride - 1) // stride)
        b = min(self.total, (self.end + stride - 1) // stride)
        if a < b:
            chunk = pcm(data, self.form, a * stride - first, b * stride - first, stride)
            ensure(len(chunk) == (b - a) * 2, "sample count")
            self.output[a * 2 : b * 2] = chunk
            # Frames overlap where the times go back.
            self.filled += max(0, b - max(a, self.covered_end))
            self.covered_end = max(self.covered_end, b)
            self.progress.add_audio(self.filled / self.rate)


# AVCodecParameters starts with two enums in every version: the type and the codec.
def codec_type(stream):
    return I.from_address(stream.contents.par).value


def codec_name(f, stream):
    return f.avcodec_get_name(I.from_address(stream.contents.par + 4).value)


def replaces(f, other, active):
    """other can stand in for active: the caller knows it has the same speech.

    Checks that active has very short frames, which also proves that Kodi and FFmpeg
    count the tracks alike, and that the file marks other as nothing special.
    """
    if codec_name(f, active) not in SHORT_FRAMES:
        return False
    if codec_name(f, other) not in (b"ac3", b"eac3"):
        return False
    flags = []
    for stream in (active, other):
        value = L()
        if f.av_opt_get_int(stream, b"disposition", 0, c.byref(value)) < 0:
            return False
        flags.append(value.value)
    special = flags[1] & ~(flags[0] | USUAL_FLAGS)
    return not special and speech_channel(f.layout, other.contents.par)[0] >= 6


def skip_short_frames(f, fmt, idx):
    """Let the demuxer drop the short frames of other tracks: 1,200 packets per second.

    Only after the seek, because FFmpeg chooses the track for a seek by this value too.
    Only in Matroska, where all data is read in any case. For MP4, FFmpeg would seek
    over the dropped data, with a new request each time.
    """
    name = fmt.input[0] if fmt.input else None
    if not name or not name.startswith(b"matroska"):
        return
    for i in range(fmt.count):
        stream = fmt.streams[i]
        known = i != idx and stream and stream.contents.par
        if known and codec_name(f, stream) in SHORT_FRAMES:
            f.av_opt_set_int(stream, b"discard", DISCARD_ALL, 0)


def decode_sample(f, link, local, start, seconds, audio, instead=None):
    ctx, dec, packet, frame, options, codec = P(), P(), P(), P(), P(), P()
    try:
        for k, v in [
            (b"protocol_whitelist", b"http,tcp"),
            (b"format_whitelist", b"matroska,webm,mov,mp4,m4a,3gp,3g2,mj2"),
            (b"seekable", b"1"),
            (b"rw_timeout", b"9000000"),
            (b"probesize", b"500000"),
            (b"analyzeduration", b"500000"),
        ]:
            ensure(f.av_dict_set(c.byref(options), k, v, 0) >= 0, "options")
        ensure(
            f.avformat_open_input(c.byref(ctx), local, None, c.byref(options)) >= 0,
            "open",
            "source-refused",
        )
        ensure(
            f.avformat_find_stream_info(ctx, None) >= 0, "stream info", "source-refused"
        )
        fmt = c.cast(ctx, c.POINTER(Format)).contents
        ensure(0 < fmt.count <= 128 and fmt.streams, "streams", "source-refused")
        wanted = -1
        if audio >= 0:
            indices = [
                i
                for i in range(fmt.count)
                if fmt.streams[i]
                and fmt.streams[i].contents.par
                and codec_type(fmt.streams[i]) == 1
            ]
            ensure(audio < len(indices), "audio index")
            wanted = indices[audio]
            link.progress.track = audio
            if instead is not None and 0 <= instead < len(indices):
                other = indices[instead]
                if replaces(f, fmt.streams[other], fmt.streams[wanted]):
                    wanted, link.progress.track = other, instead
        idx = f.av_find_best_stream(ctx, 1, wanted, -1, c.byref(codec), 0)
        ensure(0 <= idx < fmt.count and codec and fmt.streams[idx], "audio track")
        ensure(wanted < 0 or idx == wanted, "track choice")
        stream = fmt.streams[idx].contents
        ensure(
            stream.index == idx and stream.par and stream.num > 0 and stream.den > 0,
            "time base",
        )
        dec = P(f.avcodec_alloc_context3(codec))
        ensure(
            dec and f.avcodec_parameters_to_context(dec, stream.par) >= 0,
            "codec params",
        )
        ensure(f.avcodec_open2(dec, codec, None) >= 0, "codec")
        packet, frame = P(f.av_packet_alloc()), P(f.av_frame_alloc())
        ensure(packet and frame, "buffers")
        if start > 1:
            ensure(f.av_seek_frame(ctx, -1, int((start - 1) * 1000000), 1) >= 0, "seek")
            f.avcodec_flush_buffers(dec)
        skip_short_frames(f, fmt, idx)
        sound = source_rate = format_id = None
        # TrueHD has 1,200 packets per second, the most of all formats. The data
        # limit and the deadline bound the packets of the other tracks.
        packets = (seconds + 30) * 1200
        seen = 0
        pkt = c.cast(packet, c.POINTER(Packet)).contents
        fr = c.cast(frame, c.POINTER(f.layout.frame)).contents
        # This loop runs 78,000 times for a TrueHD sample, so each step counts. One
        # call gets all fields, and avcodec_receive_frame() releases the last frame.
        fields = operator.attrgetter("rate", "fmt", "samples", "pts")
        read, release = f.av_read_frame, f.av_packet_unref
        send, receive = f.avcodec_send_packet, f.avcodec_receive_frame
        while not (sound and sound.complete()):
            if seen % CHECK_PACKETS == 0:
                ensure(not link.halted(), "read")
            seen += 1
            if read(ctx, packet) < 0:
                break
            selected = pkt.index == idx
            sent = selected and send(dec, packet) >= 0
            release(packet)
            if selected:
                packets -= 1
                ensure(packets > 0, "packet limit")
            if not sent:
                continue
            while receive(dec, frame) >= 0:
                rate, fmt_id, samples, pts = fields(fr)
                if not sound:
                    ensure(8000 <= rate <= 96000, "sample rate")
                    source_rate, format_id = rate, fmt_id
                    # Audio decoder channel layout is read from the codec parameters.
                    form = sound_format(
                        f.av_get_sample_fmt_name(fmt_id),
                        *speech_channel(f.layout, stream.par),
                    )
                    tick = rate * stream.num / stream.den
                    sound = SampleSound(form, rate, start, seconds, tick, link.progress)
                ensure(rate == source_rate, "sample rate")
                ensure(fmt_id == format_id and 0 < samples <= 16384, "frame")
                if sound.add(fr, samples, pts):
                    ensure(not link.halted(), "read")
                    if sound.complete():
                        break
        if sound and sound.frames:
            sound.convert()
        ensure(link.halted() != "cancelled", "read")
        ensure(sound and sound.filled > sound.total * 0.92, "short audio", "no-match")
        return sound.rate, sound.output
    finally:
        f.av_dict_free(c.byref(options))
        if packet:
            f.av_packet_free(c.byref(packet))
        if frame:
            f.av_frame_free(c.byref(frame))
        if dec:
            f.avcodec_free_context(c.byref(dec))
        if ctx:
            f.avformat_close_input(c.byref(ctx))


def speech_channel(layout, par):
    """Channel count and the index of the front center, or of a front channel.

    par: address of AVCodecParameters.
    """
    found = layout.parameters.from_address(par).channels
    channels = found.count
    if found.order == 1:
        mask = found.mask
        if bin(mask).count("1") == channels:  # noqa: FURB161 - Python 3.9
            # The center (4) follows front left (1) and front right (2) if present.
            front = bin(mask & 3).count("1")  # noqa: FURB161 - Python 3.9
            return channels, front if mask & 4 else 0
    # Without a mask, only layouts of five and more channels surely have a center.
    return channels, 2 if channels >= 5 else 0
