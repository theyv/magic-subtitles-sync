# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Synthetic buffers, stubs and local sockets only. No Kodi, media or native decoder."""

import array
import ast
import contextlib
import ctypes as c
import http.client
import http.server
import importlib.util
import io
import logging
import re
import sys
import threading
import time
import timeit
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

path = (
    Path(__file__).resolve().parents[1] / "addons/service.magic.subsync/audio_reader.py"
)
sys.path.insert(0, str(path.parent))
spec = importlib.util.spec_from_file_location("audio_reader", path)
reader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reader)
Failure = reader.Failure
LAYOUT = reader.LAYOUTS[60]  # FFmpeg 8, as in Kodi on a Chromecast

LAYOUTS = {  # channel mask, count, index of the speech channel
    "mono": (0x4, 1, 0),
    "stereo": (0x3, 2, 0),
    "2.1": (0xB, 3, 0),
    "3.0": (0x7, 3, 2),
    "quad": (0x33, 4, 0),
    "5.1": (0x3F, 6, 2),
    "5.1 side": (0x60F, 6, 2),
    "7.1": (0x63F, 8, 2),
}


def codec_parameters(kind=1, mask=0x4, channels=1, order=1, codec=0):
    par = LAYOUT.parameters(type=kind, codec=codec)
    par.channels = reader.ChannelLayout(order, channels, mask)
    return par


FILM = "https://source.invalid/video.mkv?private"


def frame_at(pts, samples, rate=48000, plane=0, channels=1):
    frame = LAYOUT.frame(pts=pts, samples=len(samples) // channels, rate=rate)
    frame.storage = samples  # Keep the borrowed pointer valid through conversion.
    frame.data[plane] = samples.buffer_info()[0]
    frame.lines[0] = len(samples) * samples.itemsize
    return frame


def convert(frame, fmt, channels, idx, *part):
    form = reader.sound_format(fmt, channels, idx)
    return reader.pcm(reader.frame_bytes(frame, frame.samples, form), form, *part)


class Conversion(unittest.TestCase):
    def test_speech_channel_of_each_layout(self):
        for name, (mask, channels, index) in LAYOUTS.items():
            with self.subTest(name=name):
                par = codec_parameters(1, mask, channels)
                self.assertEqual(
                    reader.speech_channel(LAYOUT, c.addressof(par)), (channels, index)
                )
        # No usable mask: order unknown or custom, or a mask of other channels.
        for order, mask, channels, index in [
            (0, 0, 1, 0),
            (0, 0, 2, 0),
            (0, 0, 4, 0),
            (0, 0, 6, 2),
            (2, 0x33, 8, 2),
            (1, 0x7, 4, 0),
        ]:
            par = codec_parameters(1, mask, channels, order)
            self.assertEqual(
                reader.speech_channel(LAYOUT, c.addressof(par)), (channels, index)
            )

    def test_speech_channel_and_clipping(self):
        floats = array.array("f", [-2, 0.25, 0, 0.5, 2])
        for planar in (True, False):
            with self.subTest(planar=planar):
                if planar:
                    frame = frame_at(0, floats, plane=2)
                    fmt = b"fltp"
                else:
                    packed = array.array("f")
                    for x in floats:
                        packed.extend([0, 0, x, 0, 0, 0])
                    frame = frame_at(0, packed, channels=6)
                    fmt = b"flt"
                pcm = convert(frame, fmt, 6, 2, 0, 5, 2)
                self.assertEqual(array.array("h", pcm).tolist(), [-32768, 0, 32767])
                pcm = convert(frame, fmt, 6, 2, 1, 4, 2)
                self.assertEqual(array.array("h", pcm).tolist(), [7000, 14000])

        stereo = array.array("i", [-(2**31), 0, -65536, 0, 2**31 - 1, 0])
        for channel, expected in ((0, [-32768, -1, 32767]), (1, [0, 0, 0])):
            frame = frame_at(0, stereo, channels=2)
            pcm = convert(frame, b"s32", 2, channel)
            self.assertEqual(array.array("h", pcm).tolist(), expected)

    def test_invalid_buffers_are_never_read(self):
        frame = frame_at(0, array.array("h", [1, 2]))
        with mock.patch.object(c, "string_at") as read:
            for fmt, channels, index in [
                (None, 1, 0),
                (b"s16pp", 1, 0),
                (b"dbl", 1, 0),
                (b"s16", 0, 0),
                (b"s16", 9, 2),
                (b"s16", 1, 1),
                (b"s16p", 3, 2),  # absent center plane
                (b"s16", 2, 0),  # undersized interleaved buffer
            ]:
                with self.assertRaises(Failure):
                    convert(frame, fmt, channels, index)
            for count in (0, -1, 16385):
                frame.samples = count
                with self.assertRaises(Failure):
                    convert(frame, b"s16", 1, 0)
            read.assert_not_called()

    def test_decimation_matches_full_conversion(self):
        # Record both times for comparison. Host speed is not an ARMv7 gate.
        samples = array.array("f", ((i - 768) / 512 for i in range(1536)))
        frame = frame_at(0, samples, plane=2)

        def full():
            raw = convert(frame, b"fltp", 6, 2)
            return memoryview(raw).cast("h")[::3].tobytes()

        def stepped():
            return convert(frame, b"fltp", 6, 2, 0, None, 3)

        self.assertEqual(stepped(), full())
        for fn in (full, stepped):
            elapsed = min(timeit.repeat(fn, repeat=3, number=200))
            print(
                f"Host synthetic 200 x 1536 float samples, {fn.__name__} {elapsed:.4f}s"
            )


class Decoder(unittest.TestCase):
    def decode(
        self,
        frames,
        rate=48000,
        selected=None,
        active=lambda: True,
        layout=(0x4, 1),
        fmt=b"s16p",
        packets=(2,),
        clock=None,
        seconds=1,
        codecs=(0, 0, 0),
        flags=(0, 0, 0),
        container=None,
        **options,
    ):
        """codecs, flags: position in CODECS and disposition of each stream."""
        # Two audio tracks after a video stream. The player chose audio ordinal 1.
        sample_fmt = fmt
        params = [
            codec_parameters(int(i > 0), *layout, codec=codec)
            for i, codec in enumerate(codecs)
        ]
        num, den = clock or (1, rate)
        streams = (c.POINTER(reader.Stream) * 3)()
        for i, par in enumerate(params):
            streams[i] = c.pointer(
                reader.Stream(index=i, par=c.addressof(par), num=num, den=den)
            )
        name = c.pointer(c.c_char_p(container)) if container else None
        fmt = reader.Format(count=3, streams=streams, input=name)
        packet = reader.Packet(index=2)
        frame = LAYOUT.frame()
        self.ff = ff = mock.Mock(layout=LAYOUT)
        for name in (
            "av_dict_set",
            "avformat_find_stream_info",
            "avcodec_parameters_to_context",
            "avcodec_open2",
            "av_seek_frame",
            "avcodec_send_packet",
        ):
            getattr(ff, name).return_value = 0

        def open_input(ctx, *_):
            c.cast(ctx, reader.PP)[0] = c.addressof(fmt)
            return 0

        def find_stream(ctx, kind, wanted, related, codec, flags):
            self.assertEqual(kind, 1)
            if options.get("instead") is None:
                self.assertEqual(wanted, 2)
            c.cast(codec, reader.PP)[0] = 1
            return wanted if selected is None else selected

        def number(stream):
            return next(
                i
                for i in range(3)
                if c.addressof(streams[i].contents) == c.cast(stream, reader.P).value
            )

        def get_option(stream, name, search, value):
            self.assertEqual(name, b"disposition")
            c.cast(value, c.POINTER(reader.L))[0] = flags[number(stream)]
            return 0

        self.discarded = set()

        def set_option(stream, name, value, search):
            self.assertEqual((name, value), (b"discard", 48))
            # FFmpeg would choose another track for the seek.
            ff.av_seek_frame.assert_called_once()
            self.discarded.add(number(stream))
            return 0

        ff.avcodec_get_name.side_effect = lambda codec: self.CODECS[codec]
        ff.av_opt_get_int.side_effect = get_option
        ff.av_opt_set_int.side_effect = set_option

        pending = iter(frames)

        def receive(decoder, output):
            current = next(pending, None)
            if current is None:
                return -1
            c.memmove(output, c.byref(current), c.sizeof(current))
            return 0

        ff.avformat_open_input.side_effect = open_input
        ff.av_find_best_stream.side_effect = find_stream
        ff.avcodec_alloc_context3.return_value = 1
        ff.av_packet_alloc.return_value = c.addressof(packet)
        ff.av_frame_alloc.return_value = c.addressof(frame)
        tracks = iter(packets)
        self.reads = 0

        def read(ctx, output):
            self.reads += 1
            packet.index = next((t for t in tracks if t not in self.discarded), -1)
            return 0 if packet.index >= 0 else -1

        # Plain functions: a mock would record tens of thousands of calls.
        ff.av_read_frame = read
        self.unrefs = 0

        def unref(_):
            self.unrefs += 1

        ff.av_packet_unref = unref
        ff.avcodec_receive_frame.side_effect = receive
        ff.av_get_sample_fmt_name.return_value = sample_fmt
        with mock.patch.object(reader, "library", return_value=ff):
            with mock.patch.object(
                reader, "relay", return_value=contextlib.nullcontext(b"local")
            ):
                return reader.sample(FILM, 5, seconds, active, 5000, audio=1, **options)

    def test_formats_layouts_and_rates_of_common_codecs(self):
        # AC-3, E-AC-3, AAC and Opus: fltp. DTS: also s32p. TrueHD: s32. FLAC, PCM: s16.
        for fmt, code, scale in [
            (b"fltp", "f", 1 / 32768),
            (b"s32p", "i", 65536),
            (b"s32", "i", 65536),
            (b"s16", "h", 1),
        ]:
            for rate, stride in [(44100, 1), (48000, 3), (96000, 1)]:
                signal = [i % 20000 - 10000 for i in range(rate)]
                voice = array.array(code, [x * scale for x in signal])
                gain = 28000 / 32768 if code == "f" else 1
                expected = array.array("h", [int(x * gain) for x in signal[::stride]])
                for name, (mask, channels, speech) in LAYOUTS.items():
                    frames = []
                    for i in range(0, rate, 16000):
                        samples = voice[i : i + 16000]
                        if fmt.endswith(b"p"):
                            frame = frame_at(rate * 5 + i, samples, rate, speech)
                        else:
                            mixed = samples * channels  # wrong order, except speech
                            mixed[speech::channels] = samples
                            frame = frame_at(
                                rate * 5 + i, mixed, rate, channels=channels
                            )
                        frames.append(frame)
                    with self.subTest(fmt=fmt, rate=rate, layout=name):
                        got, pcm = self.decode(
                            frames, rate, layout=(mask, channels), fmt=fmt
                        )
                        self.assertEqual(got, rate // stride)
                        self.assertEqual(pcm, expected.tobytes())

    CODECS = (b"h264", b"truehd", b"ac3", b"dts", b"mlp", b"eac3")

    def test_short_frames_cost_little(self):
        """65 s of TrueHD are 78,000 frames, and the device is slow."""
        count = 2 * 1200
        voice = array.array("i", ((i % 30011) << 16 for i in range(count * 40)))
        frames = []
        for i in range(count):
            samples = voice[i * 40 : i * 40 + 40]
            # One frame per packet.
            frames += [frame_at(240000 + i * 40, samples), None]
        with mock.patch.object(reader, "pcm", wraps=reader.pcm) as convert:
            _, pcm = self.decode(frames, fmt=b"s32", packets=[2] * count)
        self.assertEqual(
            memoryview(pcm).cast("h").tolist(), [i % 30011 for i in range(0, 48000, 3)]
        )
        used = 1200
        self.assertLessEqual(convert.call_count, used / 25)
        counts = [call[0] for call in self.ff.mock_calls]
        calls = {name: counts.count(name) for name in set(counts)}
        calls = sum(n for n in calls.values() if n > 100) + self.reads + self.unrefs
        self.assertLessEqual(calls, 5 * used)

    def test_other_soundtrack_instead_of_short_frames(self):
        """The player chose TrueHD, and the track before it has the same speech."""
        surround = (0x3F, 6)
        usual = {"codecs": (0, 2, 1), "layout": surround, "container": b"matroska,webm"}
        for change, used, dropped in (
            ({}, 0, {2}),
            ({"codecs": (0, 5, 4)}, 0, {2}),
            ({"flags": (0, 0, 1)}, 0, {2}),  # default
            ({"flags": (0, 4, 1)}, 0, {2}),  # original
            ({"container": b"mov,mp4,m4a"}, 0, set()),
            ({"instead": None}, 1, set()),
            ({"instead": 7}, 1, set()),
            ({"codecs": (0, 3, 1)}, 1, set()),
            ({"codecs": (0, 2, 3)}, 1, set()),  # no short frames
            ({"layout": (0x3, 2)}, 1, set()),
            ({"flags": (0, 8, 0)}, 1, set()),  # commentary
            ({"flags": (0, 1 << 8, 1)}, 1, set()),  # for impaired viewers
            ({"flags": (0, 2, 4)}, 1, set()),  # dubbed
        ):
            with self.subTest(**change):
                progress = reader.SampleProgress()
                plane = array.array("h", [7]) * 1536
                frames = []
                for i in range(33):
                    frame = frame_at(240000 + i * 1536, plane, plane=2)
                    frame.data[0] = frame.data[2]  # for the layout without a center
                    frames += [frame, None]
                options = {"instead": 0, **usual, **change}
                packets = [
                    p for _ in range(33) for p in (0, *[2 - used] * 38, 1 + used)
                ]
                _, pcm = self.decode(
                    frames, packets=packets, progress=progress, **options
                )
                self.assertEqual(pcm, array.array("h", [7] * 16000).tobytes())
                self.assertEqual(progress.track, used)
                self.assertEqual(self.discarded, dropped)
                if dropped:
                    self.assertLess(self.reads, 70)

    def test_packets_of_other_tracks_do_not_end_a_sample(self):
        data = array.array("h", [1]) * 15000
        frames = [frame_at(240000 + i * 15000, data) for i in range(4)]
        # 65 s next to a TrueHD track: 78,000 packets before the selected one.
        rate, pcm = self.decode(frames, packets=[1] * 78000 + [2])
        self.assertEqual((rate, len(pcm)), (16000, 32000))
        # The selected track itself stays bounded when it gives no audio.
        with self.assertRaises(Failure) as caught:
            self.decode([], packets=[2] * 50000)
        self.assertEqual(caught.exception.stage, "packet limit")

    def test_progress_projects_the_end(self):
        progress = reader.SampleProgress()
        self.assertIsNone(progress.seconds_left(1))
        progress.wanted = 65
        with mock.patch.object(reader.time, "monotonic", return_value=10):
            progress.add_audio(1)
        self.assertIsNone(progress.seconds_left(12))
        progress.add_audio(17)
        self.assertAlmostEqual(progress.seconds_left(14), 12)
        self.assertAlmostEqual(progress.seconds_left(18), 24)  # stalled
        progress.add_audio(65)
        self.assertEqual(progress.seconds_left(20), 0)

        progress = reader.SampleProgress()
        data = array.array("h", [1]) * 15000
        self.decode(
            [frame_at(240000 + i * 15000, data) for i in range(4)], progress=progress
        )
        self.assertEqual((progress.wanted, progress.audio), (1, 1))

    def test_timestamped_joins_preroll_and_partial_last_frame(self):
        for rate in (32000, 48000, 16000, 44100, 96000):
            with self.subTest(rate=rate):
                stride = {32000: 2, 48000: 3}.get(rate, 1)
                signal = array.array("h", (i % 30000 for i in range(rate + 2000)))
                frames = [
                    frame_at(rate * 5 + i - 17, signal[i : i + 1021], rate)
                    for i in range(0, rate + 17, 1021)
                ]
                actual_rate, pcm = self.decode(frames, rate)
                self.assertEqual(actual_rate, rate // stride)
                self.assertEqual(len(pcm), 2 * actual_rate)
                self.assertEqual(pcm, signal[17 : rate + 17 : stride].tobytes())
                self.ff.av_seek_frame.assert_called_once_with(mock.ANY, -1, 4000000, 1)
                self.ff.avcodec_flush_buffers.assert_called_once()

    def test_missing_and_overlapping_samples(self):
        data = array.array("h", [17]) * 15000
        frames = [frame_at(240000 + offset, data) for offset in (0, 15000, 33000)]
        _, pcm = self.decode(frames)
        self.assertEqual(pcm[20000:22000], bytes(2000))
        self.assertEqual(pcm[22000:], data[::3].tobytes())
        # Counts must exclude duplicates even if the decoder emits enough frames.
        for short in (frames[:1], frames[:2] * 2, []):
            with self.assertRaisesRegex(Failure, "^short audio no-match"):
                self.decode(short)

    # Name, samples per frame, sample rate. TrueHD: 40 at 48 kHz.
    FRAMES = (
        ("truehd", 40, 48000),
        ("truehd", 80, 96000),
        ("opus", 120, 48000),
        ("opus", 960, 48000),
        ("aac", 1024, 48000),
        ("aac", 1024, 44100),
        ("he-aac", 2048, 48000),
        ("dts", 512, 48000),
        ("dts", 512, 44100),
        ("ac3", 1536, 48000),
        ("ac3", 1536, 44100),
        ("mp2", 1152, 48000),
        ("mp3", 1152, 44100),
        ("flac", 4096, 48000),
        ("flac", 4608, 44100),
    )

    def film(self, size, rate, tick, seconds, *, change=lambda i, at: at, begin=4.0):
        """Yield frames of a sawtooth of 100 Hz steps, with times in whole ticks.

        change(i, at): the exact time in seconds that the container has for frame i.
        """
        voice = array.array("h", (i % 30011 for i in range(30011 + size)))
        first = round(begin * rate)
        for i in range(int((seconds + 6 - begin) * rate / size)):
            at = first + i * size
            samples = voice[at % 30011 : at % 30011 + size]
            when = change(i, at / rate)
            if when is not None:
                yield frame_at(tick(when), samples, rate)

    def shifts(self, pcm, rate):
        """Map each sample to the difference from its place in the film, in samples."""
        stride = {32000: 2, 48000: 3}.get(rate, 1)
        found = memoryview(pcm).cast("h")
        out = []
        for i in range(len(found)):
            at = 5 * rate + i * stride
            out.append((found[i] - at + 15005) % 30011 - 15005)
        return out

    def test_frames_with_rounded_times_join_without_gaps(self):
        rounded = {
            "nearest": lambda at: round(at * 1000),
            "down": lambda at: int(at * 1000 + 1e-6),
        }
        for codec, size, rate in self.FRAMES:
            for clock, ms in (*rounded.items(), ("exact", None)):
                num, den = (1, 1000) if ms else (1, rate)
                tick = ms or (lambda at, rate=rate: round(at * rate))
                with self.subTest(codec=codec, rate=rate, clock=clock):
                    progress = reader.SampleProgress()
                    _, pcm = self.decode(
                        self.film(size, rate, tick, 1),
                        rate,
                        clock=(num, den),
                        progress=progress,
                    )
                    self.assertGreater(progress.audio, 0.99)
                    shift = set(self.shifts(pcm, rate))
                    self.assertEqual(len(shift), 1)
                    self.assertLessEqual(abs(shift.pop()), rate / 1000 if ms else 0)

    def test_frames_of_one_block_have_early_times(self):
        """A Matroska block of 8 frames has one time. FFmpeg derives the others."""
        for codec, size, rate in self.FRAMES:
            length = size / rate
            for block in ("whole ms", "same time", "no time"):
                if block == "same time" and codec != "truehd":
                    continue  # only its frames are shorter than a tick

                def stored(at, length=length, rate=rate, size=size, block=block):
                    number = round((at - 4) / length)
                    inside = number % 8
                    base = round((at - inside * length) * 1000)
                    if block == "no time":
                        return base if not inside else reader.NO_TIME
                    if block == "same time":
                        return base
                    return base + int(length * 8 * 1000) * inside // 8

                with self.subTest(codec=codec, rate=rate, block=block):
                    _, pcm = self.decode(
                        self.film(size, rate, stored, 1), rate, clock=(1, 1000)
                    )
                    shift = set(self.shifts(pcm, rate))
                    self.assertEqual(len(shift), 1)
                    self.assertLessEqual(abs(shift.pop()), rate / 1000)

    def test_real_jumps_stay_at_their_place(self):
        def ms(at):
            return round(at * 1000)

        for codec, size, rate in self.FRAMES:
            stride = {32000: 2, 48000: 3}.get(rate, 1)
            out = rate // stride
            missing = max(1, round(0.05 * rate / size))
            index = round(1.5 * rate / size)  # near the middle of the sample
            begin = 4 + index * size / rate - 5
            end = begin + missing * size / rate

            def lost(i, at, index=index, missing=missing):
                return None if index <= i < index + missing else at

            def later(i, at, index=index):
                return at + 0.05 if i >= index else at

            def earlier(i, at, index=index):
                return at - 0.05 if i >= index else at

            with self.subTest(codec=codec, rate=rate, jump="lost frames"):
                _, pcm = self.decode(
                    self.film(size, rate, ms, 2, change=lost),
                    rate,
                    clock=(1, 1000),
                    seconds=2,
                )
                hole = pcm[round((begin + 0.002) * out) * 2 :]
                hole = hole[: int((end - begin - 0.004) * out) * 2]
                self.assertEqual(hole, bytes(len(hole)))
                shift = self.shifts(pcm, rate)
                for part in (shift[: int((begin - 0.002) * out)], shift[-out // 9 :]):
                    self.assertLessEqual(max(map(abs, part)), rate / 1000)
            for name, change, moved in (
                ("edit", later, 0.05),
                ("back", earlier, -0.05),
            ):
                with self.subTest(codec=codec, rate=rate, jump=name):
                    _, pcm = self.decode(
                        self.film(size, rate, ms, 1.2, change=change),
                        rate,
                        clock=(1, 1000),
                    )
                    for shift in self.shifts(pcm, rate)[-out // 9 :]:
                        self.assertLessEqual(abs(shift + moved * rate), rate / 1000)
        # A long gap is no sound.
        frames = self.film(
            40, 48000, ms, 1, change=lambda i, at: None if 5.4 < at < 5.5 else at
        )
        with self.assertRaisesRegex(Failure, "^short audio no-match"):
            self.decode(frames, clock=(1, 1000))

    def test_small_differences_of_the_clock_do_not_add_up(self):
        """65 s whose frames are a little longer or shorter than their times say."""
        for codec, size, rate, speeds in (
            ("truehd", 40, 48000, (0.999, 1.001)),
            ("aac", 1024, 48000, (0.999, 0.9999, 1.0001, 1.001)),
            ("flac", 4608, 44100, (0.9999, 1.0001)),
        ):
            for speed in speeds:
                with self.subTest(codec=codec, speed=speed):
                    _, pcm = self.decode(
                        self.film(
                            size,
                            rate,
                            lambda at: round(at * 1000),
                            65.5,
                            change=lambda i, at, speed=speed: 5 + (at - 5) * speed,
                        ),
                        rate,
                        clock=(1, 1000),
                        seconds=65,
                    )
                    stride = {48000: 3}.get(rate, 1)
                    last = memoryview(pcm).cast("h")[-rate // stride :]
                    for i in range(0, len(last), 97):
                        # The film time at which the container puts this sound.
                        shown = 5 + 64 + i * stride / rate
                        right = 5 + (shown - 5) / speed
                        off = (last[i] - round(right * rate) + 15005) % 30011 - 15005
                        self.assertLessEqual(abs(off), 0.002 * rate)

    def test_invalid_stream_or_format(self):
        data = array.array("h", [1]) * 15000
        first = frame_at(240000, data)
        second = frame_at(255000, data)
        with self.assertRaisesRegex(Failure, "^track choice"):
            self.decode([first], selected=1)
        self.ff.avformat_close_input.assert_called_once()
        second.fmt = 1
        with self.assertRaisesRegex(Failure, "^frame"):
            self.decode([first, second])
        second.rate = 44100
        with self.assertRaisesRegex(Failure, "^sample rate"):
            self.decode([first, second])

    def test_cancel_during_one_packet_and_release_all_handles(self):
        data = array.array("h", [1]) * 15000
        frames = [
            frame_at(240000 + offset, data) for offset in (0, 15000, 30000, 45000)
        ]
        # Cancellation wins even if enough audio has arrived to pass the 92% check.
        with self.assertRaisesRegex(Failure, "^read cancelled cancelled"):
            self.decode(
                frames, active=lambda: self.ff.avcodec_receive_frame.call_count < 4
            )
        for name in (
            "av_packet_free",
            "av_frame_free",
            "avcodec_free_context",
            "avformat_close_input",
            "av_dict_free",
        ):
            getattr(self.ff, name).assert_called_once()
        self.assertEqual(self.unrefs, 1)


class Plan(unittest.TestCase):
    def test_measured_film(self):
        # Close to a film measured on a Chromecast, 9.5 MiB/s read directly.
        size = 13800 * reader.MIB
        hold = reader.plan_sample(size, 6200, 9.5 * reader.MIB)
        self.assertGreater(hold.data, 239 * reader.MIB)  # its densest 65 s
        self.assertEqual(hold.pace, 0)
        self.assertTrue(28.1 < hold.expected < 45, hold)  # slowest measured read
        slow = reader.plan_sample(size, 6200, 2.5 * reader.MIB)
        self.assertGreater(slow.expected, 60)
        # The pace alone lets a background sample finish in the given time.
        back = reader.plan_sample(size, 6200, 9.5 * reader.MIB, within=180)
        self.assertEqual(back.data, hold.data)
        self.assertTrue(reader.MIN_PACE < back.pace < 2 * reader.MIB, back)
        self.assertAlmostEqual(back.expected, 180)

    def test_bitrates(self):
        plans = {}
        for mbit in (2, 19, 45, 80):
            rate = mbit * 1e6 / 8
            plans[mbit] = plan = reader.plan_sample(rate * 5400, 5400, 9.5 * reader.MIB)
            self.assertGreater(plan.data, rate * 66 * reader.DENSE_SCENE)
            self.assertLess(plan.data, rate * 66 * 2.1 + 46 * reader.MIB)
        self.assertLess(plans[2].expected, 10)
        self.assertLess(plans[19].expected, 45)
        self.assertGreater(plans[45].expected, 60)

    def test_every_plan_leaves_room_for_a_large_header(self):
        for mbit in (1, 1.5, 2, 4, 19, None):
            with self.subTest(mbit=mbit):
                rate = mbit * 1e6 / 8 if mbit else reader.UNKNOWN_BITRATE
                size = rate * 2700 if mbit else None
                plan = reader.plan_sample(size, 2700, 9.5 * reader.MIB)
                sound = rate * 66 * reader.DENSE_SCENE
                self.assertGreater(plan.data - sound, 40 * reader.MIB)
                if mbit:  # the room is no expected data
                    real = 9.5 * reader.MIB * reader.RELAY_SPEED
                    expected = (sound + 4 * reader.MIB) / real + reader.OVERHEAD
                    self.assertAlmostEqual(plan.expected, expected)

    def test_unknown_values_give_limits_but_no_time(self):
        for size, duration, speed in [
            (None, 100, 1e6),
            (0, 100, 1e6),
            (1e9, 0, 1e6),
            (1e9, None, 1e6),
            (1e9, 100, None),
            (1e9, 100, 0),
        ]:
            plan = reader.plan_sample(size, duration, speed, within=180)
            self.assertIsNone(plan.expected)
            self.assertGreaterEqual(plan.pace, reader.MIN_PACE)
            self.assertGreater(plan.data, 100 * reader.MIB)


class Stages(unittest.TestCase):
    def test_every_step_and_cause_fits_the_log(self):
        steps = {"library", "probe"}
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "ensure":
                steps.add(node.args[1].value)
        self.assertIn("track choice", steps)
        for step in sorted(steps):
            for cause in (
                None,
                "deadline",
                "cancelled",
                "data limit",
                "connection lost",
                "refused",
                "address",
            ):
                link = reader.SourceLink(FILM, lambda: True, 1)
                if cause in ("deadline", "cancelled"):
                    link.stop = cause
                elif cause == "data limit":
                    link.spent = True
                elif cause == "connection lost":
                    link.trouble = reader.connection_lost()
                elif cause:
                    link.trouble = Failure("source-refused", cause)
                shown = "read" if cause and step == "short audio" else step
                with self.subTest(step=step, cause=cause):
                    self.assertEqual(
                        link.explain(Failure("internal", step)).stage,
                        f"{shown} {cause}" if cause else shown,
                    )


class Source(http.server.ThreadingHTTPServer):
    """A film of any size on a local socket, sent at a chosen speed."""

    daemon_threads = True
    size = 10**10
    speed = 100 * 1024**2
    status = 206
    cut = None  # close the connection after this many bytes
    stall = None  # send nothing more after this many bytes, -1: not even an answer
    silent = None  # time.monotonic() when that began

    def __init__(self):
        self.ranges = []
        self.sent = 0
        self.stopped = threading.Event()
        super().__init__(("127.0.0.1", 0), SourceHandler)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_port}/secret-title.mkv?key=secret"

    def handle_error(self, *_):
        pass

    def close(self):
        self.stopped.set()
        self.shutdown()
        self.server_close()


class SourceHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    block = bytes(65536)

    def log_message(self, *_):
        pass

    def fall_silent(self):
        self.server.silent = time.monotonic()
        self.server.stopped.wait(20)
        self.close_connection = True

    def do_GET(self):
        film = self.server
        first, last = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers["Range"]).groups()
        first, last = int(first), int(last or film.size - 1)
        film.ranges.append((first, last))
        if film.stall == -1:
            self.fall_silent()
            return
        length = last - first + 1
        self.send_response(film.status)
        if film.status == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{film.size}")
        if film.status == 302:
            self.send_header("Location", film.url + "&moved")
        if film.status not in (200, 206):
            length = 0
        self.send_header("Content-Length", str(length))
        self.end_headers()
        sent, began = 0, time.monotonic()
        while sent < length:
            if film.cut is not None and sent >= film.cut:
                self.close_connection = True
                return
            if film.stall is not None and sent >= film.stall:
                self.fall_silent()
                return
            count = min(len(self.block), length - sent)
            self.wfile.write(self.block[:count])
            sent += count
            film.sent += count
            time.sleep(max(0, sent / film.speed - (time.monotonic() - began)))


class StreamFFmpeg:
    """Stands in for FFmpeg: reads the film from the relay, one packet per 32 ms."""

    def __init__(self, bitrate, dense=1.0, header=500000):
        self.layout = LAYOUT
        self.step = max(1, int(bitrate * dense * 0.032))
        self.bitrate = bitrate
        self.header = header  # read at every open, with attached fonts
        self.par = codec_parameters()
        self.stream = reader.Stream(
            index=0, par=c.addressof(self.par), num=1, den=48000
        )
        self.streams = (c.POINTER(reader.Stream) * 1)(c.pointer(self.stream))
        self.format = reader.Format(count=1, streams=self.streams)
        self.packet, self.frame = reader.Packet(), LAYOUT.frame()
        self.sound = array.array("h", [5]) * 1536
        self.position = 0
        self.ready = False
        self.connection = self.reply = None
        self.closed = 0
        self.made, self.reading = time.monotonic(), None

    def clock(self):
        """A clock that stands still until the first packet has arrived.

        A busy computer can take long to start threads and to connect. With this clock
        that time is no part of a deadline for the reading.
        """
        if self.reading is None:
            return self.made
        return self.made + time.monotonic() - self.reading

    def __getattr__(self, name):
        if not name.startswith("av"):
            raise AttributeError(name)
        return lambda *_: 0

    def request(self, first):
        self.disconnect()
        host, path = self.local.decode()[7:].split("/", 1)
        self.connection = http.client.HTTPConnection(host, timeout=9)
        headers = {"Range": f"bytes={first}-"}
        try:
            self.connection.request("GET", "/" + path, headers=headers)
            self.reply = self.connection.getresponse()
        except (OSError, http.client.HTTPException):
            return -1
        return 0 if self.reply.status == 206 else -1

    def read(self, count):
        try:
            while count:
                got = len(self.reply.read(min(count, 65536)))
                if not got:
                    return -1
                count -= got
        except (OSError, http.client.HTTPException):
            return -1
        return 0

    def avformat_open_input(self, ctx, local, *_):
        self.local = local
        c.cast(ctx, reader.PP)[0] = c.addressof(self.format)
        return self.request(0) or self.read(self.header)

    def disconnect(self):
        if self.reply:
            self.reply.close()
        if self.connection:
            self.connection.close()

    def avformat_close_input(self, _):
        self.disconnect()
        self.closed += 1

    def av_find_best_stream(self, ctx, kind, wanted, related, codec, flags):
        c.cast(codec, reader.PP)[0] = 1
        return 0

    def avcodec_alloc_context3(self, _):
        return 1

    def av_packet_alloc(self):
        return c.addressof(self.packet)

    def av_frame_alloc(self):
        return c.addressof(self.frame)

    def av_seek_frame(self, ctx, stream, stamp, flags):
        self.position = stamp / 1e6
        return self.request(self.header + int(self.position * self.bitrate))

    def av_read_frame(self, *_):
        if self.read(self.step):
            return -1
        if self.reading is None:
            self.reading = time.monotonic()
        self.ready = True
        return 0

    def avcodec_receive_frame(self, *_):
        if not self.ready:
            return -1
        self.ready = False
        # Work of the processor, which gives way to the other threads now and then.
        busy = time.monotonic() + self.decoding
        while time.monotonic() < busy:
            sum(range(1000))
        self.frame.pts = round(self.position * 48000)
        self.frame.samples, self.frame.rate = 1536, 48000
        self.frame.data[0] = self.sound.buffer_info()[0]
        self.frame.lines[0] = 3072
        self.position += 0.032
        return 0

    def av_get_sample_fmt_name(self, _):
        return b"s16p"


class Network(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # The addon loads this module at its first request. That can take more than a
        # second, and then a short deadline of a test ends before the request begins.
        importlib.import_module("requests")

    def setUp(self):
        self.source = Source()
        self.addCleanup(self.source.close)
        self.threads = set(threading.enumerate())
        self.output = io.StringIO()
        handler = logging.StreamHandler(self.output)
        root = logging.getLogger()
        level = root.level
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
        self.addCleanup(root.setLevel, level)
        self.addCleanup(root.removeHandler, handler)

    def own_threads(self):
        # The source keeps its handler threads until it notices a closed client.
        return [
            t
            for t in set(threading.enumerate()) - self.threads
            if t.is_alive()
            and "SourceLink" in repr(getattr(t, "_target", ""))
            or "audio_reader" in repr(getattr(t, "_target", ""))
        ]

    def sample(
        self,
        bitrate,
        limit,
        seconds=3,
        dense=1.0,
        active=lambda: True,
        header=500000,
        decoding=0,
        reading=None,
        **more,
    ):
        """reading: a deadline this many seconds after the first packet."""
        self.ffmpeg = StreamFFmpeg(bitrate, dense, header)
        self.ffmpeg.decoding = decoding
        clock = time
        if reading is not None:
            clock = SimpleNamespace(monotonic=self.ffmpeg.clock)
            more["deadline"] = self.ffmpeg.made + reading
        with mock.patch.object(
            reader, "library", return_value=self.ffmpeg
        ), mock.patch.object(reader, "time", clock):
            try:
                return reader.sample(
                    self.source.url, 100, seconds, active, limit, **more
                )
            finally:
                self.assertEqual(self.ffmpeg.closed, 1)
                self.assertEqual(self.own_threads(), [])

    def failure(self, *args, **more):
        with self.assertRaises(Failure) as caught:
            self.sample(*args, **more)
        for text in (str(caught.exception), self.output.getvalue()):
            self.assertNotIn("secret", text)
            self.assertNotIn("127.0.0.1", text)
        return caught.exception

    def test_planned_limits_at_each_bitrate(self):
        self.source.speed = 24 * reader.MIB
        peaks = []
        for mbit in (2, 19, 45):
            with self.subTest(mbit=mbit):
                rate = mbit * 1e6 / 8
                self.source.size = int(rate * 5400)
                plan = reader.plan_sample(
                    self.source.size, 5400, self.source.speed, seconds=3
                )
                progress = reader.SampleProgress()
                began = time.monotonic()
                tracemalloc.start()
                got, pcm = self.sample(
                    rate,
                    plan.data,
                    dense=reader.DENSE_SCENE,
                    pace=plan.pace,
                    deadline=began + plan.expected,
                    progress=progress,
                )
                peaks.append(tracemalloc.get_traced_memory()[1])
                tracemalloc.stop()
                self.assertEqual((got, len(pcm)), (16000, 96000))
                self.assertGreater(progress.audio, 2.99)
                self.assertGreater(progress.data, rate * 3 * reader.DENSE_SCENE)
                # The old constant limits stop the same read early and say why.
                failure = self.failure(rate, int(rate * 2))
                self.assertEqual(failure.reason, "too-heavy")
                self.assertRegex(failure.stage, "^(seek|read) data limit$")
                self.assertAlmostEqual(
                    failure.details["mib"], rate * 2 / reader.MIB, delta=0.1
                )
        self.assertLess(max(peaks) - min(peaks), 2 * reader.MIB)

    def test_small_film_with_a_large_header(self):
        self.source.speed = 1000 * reader.MIB
        header = 25 * reader.MIB
        for mbit in (1, 1.5, 2, 4):
            with self.subTest(mbit=mbit):
                rate = mbit * 1e6 / 8
                self.source.size = int(header + rate * 2700)
                plan = reader.plan_sample(self.source.size, 2700)
                got, pcm = self.sample(
                    rate, plan.data, 65, dense=reader.DENSE_SCENE, header=header
                )
                self.assertEqual((got, len(pcm)), (16000, 65 * 32000))

    def test_pace_and_deadline_belong_to_the_caller(self):
        began = time.monotonic()
        self.sample(250000, 10**8, pace=2 * reader.MIB)
        self.assertGreater(time.monotonic() - began, 0.6)
        progress = reader.SampleProgress()
        failure = self.failure(
            2500000,
            10**9,
            pace=reader.MIN_PACE,
            header=1000,
            reading=1,
            progress=progress,
        )
        self.assertEqual(
            (failure.reason, failure.stage), ("too-heavy", "read deadline")
        )
        # The whole sample has 7.5 MB. The pace allows a tenth of it in this time.
        self.assertLess(progress.data, 2 * reader.MIN_PACE)
        self.assertEqual(failure.details["mib"], round(progress.data / reader.MIB, 1))

    def test_cancel_and_deadline_interrupt_a_silent_source(self):
        """Without an interruption, a silent source holds the read for 9 s or longer."""
        source, silence = self.source, 3 * reader.MIB
        for stall, cancel, reason, stage in [
            (silence, False, "too-heavy", "read deadline"),
            (silence, True, "cancelled", "read cancelled"),
            (-1, False, "too-heavy", "open deadline"),
        ]:
            with self.subTest(stall=stall, cancel=cancel):
                source.stall, source.silent, source.sent = stall, None, 0
                end = time.monotonic() + 2
                if cancel:
                    more = {}
                elif stall == silence:
                    more = {"reading": 1}
                else:  # nothing arrives at all, so only the real time counts
                    more = {"deadline": end}

                def active(cancel=cancel):
                    silent = source.silent
                    return not (cancel and silent and time.monotonic() > silent + 0.3)

                failure = self.failure(2500000, 10**9, active=active, **more)
                self.assertEqual((failure.reason, failure.stage), (reason, stage))
                due = end if stall == -1 else source.silent + 1
                self.assertLess(time.monotonic() - due, 3)

    def test_which_part_is_too_slow(self):
        """A fast source on a slow device, a slow source, and both fast but paced."""
        for speed, decoding, pace, reason in (
            (1000, 0.03, 0, "device-slow"),
            (0.5, 0, 0, "too-heavy"),
            (1000, 0, reader.MIN_PACE, "too-heavy"),
        ):
            with self.subTest(speed=speed, decoding=decoding, pace=pace):
                self.source.speed = speed * reader.MIB
                failure = self.failure(
                    2500000,
                    10**9,
                    6,
                    header=1000,
                    decoding=decoding,
                    pace=pace,
                    reading=2,
                )
                self.assertEqual(
                    (failure.reason, failure.stage[-8:]), (reason, "deadline")
                )

    def test_refused_and_lost_sources(self):
        for status, reason, stage in [
            (403, "source-refused", "open refused"),
            (416, "source-refused", "open refused"),
            (200, "source-refused", "open refused"),
            (302, "source-refused", "open refused"),
            (503, "connection-lost", "open connection lost"),
        ]:
            with self.subTest(status=status):
                self.source.status = status
                self.source.ranges.clear()
                failure = self.failure(250000, 10**8)
                self.assertEqual((failure.reason, failure.stage), (reason, stage))
                self.assertEqual(failure.details["status"], status)
                self.assertEqual(len(self.source.ranges), 1)  # no redirect followed
        self.source.status = 206
        self.source.cut = 600000
        failure = self.failure(250000, 10**8)
        self.assertEqual(
            (failure.reason, failure.stage), ("connection-lost", "read connection lost")
        )
        for url in (
            "ftp://source.invalid/secret.mkv",
            "https://source.invalid/secret",
            "https://source.invalid/secret.mkv|User-Agent=x",
            "https://user:secret@source.invalid/a.mkv",
            "https://[secret/a.mkv",
        ):
            for read in (
                lambda url=url: reader.sample(url, 5, 1, lambda: True, 5000),
                lambda url=url: reader.probe_speed(url, 0.5, lambda: True),
            ):
                with self.assertRaises(Failure) as caught:
                    read()
                self.assertEqual(caught.exception.reason, "source-refused")
                self.assertNotIn("secret", str(caught.exception))

    def probe_at(self, speed, *args, **more):
        """Test a source of this many bytes/s. Return the speed, the size and the time.

        The clock moves only with the data that arrives, so a busy computer cannot
        change what the test measures.
        """
        received, read_chunk = [0], reader.SourceLink.read_chunk

        def counted(link, raw, remaining):
            data = read_chunk(link, raw, remaining)
            received[0] += len(data)
            return data

        clock = SimpleNamespace(monotonic=lambda: 100 + received[0] / speed)
        with mock.patch.object(reader, "time", clock), mock.patch.object(
            reader.SourceLink, "read_chunk", counted
        ):
            found = reader.probe_speed(self.source.url, *args, **more)
        return found.speed, found.size, clock.monotonic() - 100

    def test_speed_test(self):
        self.source.size = 10**9
        speed, size, _ = self.probe_at(20 * reader.MIB, 0.5, lambda: True)
        self.assertEqual(size, 10**9)
        self.assertEqual(self.source.ranges, [(0, 0), (5 * 10**8, 10**9 - 1)])
        self.assertAlmostEqual(speed / reader.MIB, 20, delta=0.1)
        # A slow line ends the test by time, near the end of the film too.
        speed, _, seconds = self.probe_at(
            reader.MIB, 1, lambda: True, size=10**9, seconds=0.5
        )
        self.assertAlmostEqual(seconds, 0.5, delta=0.1)
        self.assertEqual(self.source.ranges[-1][0], 10**9 - 8 * reader.MIB)
        self.assertAlmostEqual(speed / reader.MIB, 1, delta=0.1)
        # A fast start followed by silence is not a fast source.
        self.source.speed, self.source.stall = 100 * reader.MIB, 65536
        speed, _ = reader.probe_speed(
            self.source.url, 0.5, lambda: True, size=10**9, seconds=0.5
        )
        self.assertLess(speed / reader.MIB, 0.2)
        self.assertEqual(self.own_threads(), [])

    def test_speed_test_failures(self):
        self.source.stall = 0

        def viewer_stops():
            silent = self.source.silent
            return not silent or time.monotonic() < silent + 0.3

        for active, seconds, reason, stage in [
            (lambda: True, 0.3, "too-heavy", "probe deadline"),
            (viewer_stops, 6, "cancelled", "probe cancelled"),
        ]:
            self.source.silent = None
            with self.assertRaises(Failure) as caught:
                reader.probe_speed(self.source.url, 0, active, 10**9, seconds=seconds)
            failure = caught.exception
            self.assertEqual((failure.reason, failure.stage), (reason, stage))
            # Without an interruption the source stays silent for 6 s.
            self.assertLess(time.monotonic() - self.source.silent, 3)
        self.source.stall, self.source.status = None, 403
        with self.assertRaises(Failure) as caught:
            reader.probe_speed(self.source.url, 0, lambda: True)
        self.assertEqual(caught.exception.stage, "probe refused")
        self.source.status, self.source.cut = 206, 65536
        with self.assertRaises(Failure) as caught:
            reader.probe_speed(self.source.url, 0, lambda: True, 10**9)
        self.assertEqual(caught.exception.stage, "probe connection lost")
        self.assertEqual(caught.exception.reason, "connection-lost")

    def test_relay_serves_only_its_own_path_and_range(self):
        with reader.SourceLink(self.source.url, lambda: True, 10**6) as link:
            with reader.relay(link) as local:
                self.assertRegex(local, rb"^http://127\.0\.0\.1:\d+/[0-9a-f]{40}$")
                host, path = local.decode()[7:].split("/", 1)

                def ask(path, wanted):
                    connection = http.client.HTTPConnection(host, timeout=5)
                    connection.request("GET", path, headers={"Range": wanted})
                    with contextlib.closing(connection):
                        reply = connection.getresponse()
                        return reply.status, reply.read()

                self.assertEqual(ask("/other", "bytes=0-")[0], 403)
                self.assertEqual(ask("/" + path, "bytes=x")[0], 416)
                self.assertEqual(self.source.ranges, [])
                self.assertEqual(ask("/" + path, "bytes=5-9"), (206, bytes(5)))
                self.assertEqual(self.source.ranges, [(5, 9)])
                end = f"bytes={self.source.size}-"
                self.assertEqual(ask("/" + path, end)[0], 416)
                self.assertIsNone(link.trouble)
                link.stop = "cancelled"
                self.assertEqual(ask("/" + path, "bytes=5-9")[0], 403)
                self.assertEqual(len(self.source.ranges), 1)


if __name__ == "__main__":
    unittest.main()
