# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Offline LAN tests. Replace TLS and the model, exercise both wire endpoints and fit."""

import contextlib
import io
import json
import queue
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / "addons/service.magic.subsync"),
    str(ROOT / "subsync-server"),
]
import align
import engine
import lan
import pair
import pair_server
import server
import status

# Synthetic placeholders with no valid certificate or secret material.
PAIRING = {
    "host": "192.168.1.50",
    "port": 9473,
    "token": "a" * 64,
    "pem": "-----BEGIN CERTIFICATE-----\nVGVzdA==\n-----END CERTIFICATE-----\n",
}
TOKEN = PAIRING["token"].encode()
SANS = (("DNS", "subsync.home.arpa"), ("IP Address", PAIRING["host"]))
STARTS = (
    100,
    160,
    232,
    300,
    390,
    448,
    502,
    605,
    700,
    762,
    837,
    930,
    1002,
    1104,
    1170,
    1220,
)
CUES = [(s * 32, (s + 17 + s % 28) * 32) for s in STARTS]


def dialogue(lag, second=None):
    voice = np.zeros(1375, dtype=np.float32)
    for index, (a, b) in enumerate(CUES):
        shift = second if second is not None and index >= 10 else lag
        voice[a // 32 + shift : b // 32 + shift] = 0.94
    return voice


class TestFit(unittest.TestCase):
    def test_signed_shifts(self):
        for lag in (0, 75, -57):
            result = engine.fit(dialogue(lag), CUES)
            self.assertTrue(result["reliable"])
            self.assertEqual(result["offset_ms"], lag * 32)

    def test_authored_cues_lead_staggered_speech(self):
        # Speech starts at varying times inside each cue. The detector
        # trails the audio by another four frames, measured independently.
        attacks = (3, 5, 8, 7, 10, 12, 4, 5, 9, 9, 14, 13, 7, 12, 14, 10)
        for lag, lead, tolerance in ((-44, 0, 160), (37, 7, 400)):
            audio = dialogue(lag + lead)
            for start, attack in zip(STARTS, attacks):
                begin = start + lag + lead
                audio[begin : begin + attack] = 0
            mono = np.repeat((audio * 32767).astype("<i2"), 512).tobytes()
            detected = np.pad(audio[:-4], (4, 0))
            result = engine.fit(detected, CUES)
            self.assertTrue(result["reliable"])
            delay = result["offset_ms"] - engine.onset_latency(mono, detected)
            # The unadjusted score peaks were 224 and 448 ms late.
            self.assertLessEqual(abs(delay - lag * 32), tolerance)

    def test_reject_weak_and_conflicting(self):
        repeated = np.zeros(1500)
        repeated.reshape(-1, 60)[:, :20] = 1
        periodic = [(i * 32, (i + 20) * 32) for i in range(0, 1500, 60)]
        # Unrelated irregular speech can still produce a high absolute peak.
        rng = np.random.default_rng(42)
        unrelated = np.zeros(1375)
        starts = np.cumsum(rng.integers(43, 96, 23))
        for start, length in zip(starts, rng.integers(21, 46, len(starts))):
            unrelated[start : start + length] = 0.95
        for speech, cues in (
            (np.zeros(1375), CUES),
            (dialogue(0), CUES[:7]),
            (dialogue(0) * 0.02, CUES),
            (dialogue(0), CUES[:4] * 4),
            (dialogue(-38, 42), CUES),
            (repeated, periodic),
            (unrelated, CUES),
        ):
            result = engine.fit(speech, cues)
            self.assertFalse(result and result["reliable"])

    def test_single_burst_cannot_shift_a_segment(self):
        voice = np.zeros(2032)
        voice[1094:1188] = 0.94
        cues = [
            (s * 1000, (s + (3 if s == 30 else 1)) * 1000)
            for s in (2, 7, 10, 14, 25, 30, 39, 45, 54, 60)
        ]
        result = engine.fit(voice, cues)
        self.assertFalse(result and result["reliable"])

    def test_detector_cancels(self):
        detector = engine.Detector.__new__(engine.Detector)
        detector.model = Mock()
        with self.assertRaises(ConnectionAbortedError):
            detector.speech(bytes(32000), lambda: False)
        detector.model.run.assert_not_called()

    def test_onset_latency_needs_consistent_acoustic_evidence(self):
        mono = np.repeat((dialogue(0) * 32767).astype("<i2"), 512).tobytes()
        self.assertEqual(engine.onset_latency(mono, dialogue(4)), 128)
        self.assertEqual(engine.onset_latency(mono, dialogue(8)), 192)
        self.assertEqual(engine.onset_latency(mono, dialogue(0)), 0)
        self.assertEqual(engine.onset_latency(bytes(len(mono)), dialogue(4)), 0)


class SyntheticModel:
    """The tone fills a 32 ms speech frame. Ignore Silero's 64-sample context."""

    def run(self, outputs, feed):
        return feed["input"][0, 64:].mean(), feed["state"]


class TestExchange(unittest.TestCase):
    def setUp(self):
        self.pairing = dict(PAIRING)
        self.start(patch("os.lstat", return_value=Mock(st_mode=stat.S_IFREG)))
        self.open = self.start(
            patch("builtins.open", mock_open(read_data=json.dumps(self.pairing)))
        )
        self.socket = self.start(patch.object(lan.socket, "socket"))
        self.raw = self.socket.return_value.__enter__.return_value
        self.tls = self.start(patch.object(lan.ssl, "SSLContext"))
        self.ctx = self.tls.return_value
        self.conn = self.ctx.wrap_socket.return_value.__enter__.return_value
        self.conn.getpeercert.side_effect = lambda binary_form=False: (
            b"Test" if binary_form else {"subjectAltName": SANS}
        )
        self.wire = io.BytesIO()
        self.conn.send.side_effect = self.wire.write
        self.detector = engine.Detector.__new__(engine.Detector)
        self.detector.model = SyntheticModel()

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def reply(self, length):
        self.wire.seek(0)
        incoming = Mock(recv_into=self.wire.readinto)
        incoming.pending.return_value = 0
        with patch.object(server.select, "select", return_value=([], [], [])):
            server.handle(incoming, TOKEN, self.detector, time.monotonic() + 8)
        return incoming.sendall.call_args.args[0]

    def request(self, active=lambda: True, rate=16000, pcm=None, cut=CUES):
        if pcm is None:
            pcm = bytes(rate * 44 * 2)
        return lan.request("profile", rate, pcm, cut, active)

    def fails(self, reason, *args, **kwargs):
        with self.assertRaises(status.Failure) as caught:
            self.request(*args, **kwargs)
        self.assertEqual(caught.exception.reason, reason)

    def test_end_to_end_signed_delay_and_silence(self):
        self.conn.recv.side_effect = self.reply
        for rate, lag in ((48000, 50), (44100, -40), (16000, 0)):
            self.wire.seek(0)
            self.wire.truncate()
            mono = np.repeat((dialogue(lag) * 32767).astype("<i2"), 512)
            samples = mono[np.arange(rate * 44) * 16000 // rate]
            result = self.request(rate=rate, pcm=bytearray(samples.tobytes()))
            self.assertEqual(align.offset(result, 44), lag * 32)
            sent_rate = rate if rate == 44100 else 16000
            payload = samples.tobytes() if rate == 44100 else mono.tobytes()
            header = server.HEADER.pack(
                b"SUB1", TOKEN, sent_rate, len(payload), len(CUES)
            )
            times = b"".join(server.PAIR.pack(*cue) for cue in CUES)
            self.assertEqual(self.wire.getvalue(), header + times + payload)
        self.wire.seek(0)
        self.wire.truncate()
        self.assertIsNone(self.request())
        self.raw.connect.assert_called_with((PAIRING["host"], 9473))
        self.tls.assert_called_with(ssl.PROTOCOL_TLS_CLIENT)
        self.ctx.load_verify_locations.assert_called_with(cadata=b"Test")
        self.ctx.wrap_socket.assert_called_with(
            self.raw, server_hostname="subsync.home.arpa", do_handshake_on_connect=False
        )

    def test_overrides_preserve_pin_and_require_private_ip(self):
        for host, port in [
            ("8.8.8.8", 9473),
            ("", 0),
            ("", 65536),
            ("localhost", None),
        ]:
            with self.assertRaises(ValueError):
                lan._pairing("profile", (host, port))
        settings = Mock()
        settings.getString.side_effect = ["", "invalid"]
        with self.assertRaises(ValueError):
            lan.overrides(settings)
        self.assertEqual(
            lan._pairing("profile", ("", 9999))[0], (PAIRING["host"], 9999)
        )
        with self.assertRaises(status.Failure) as caught:
            lan.request(
                "profile",
                16000,
                bytes(16000 * 44 * 2),
                CUES,
                lambda: True,
                ("10.0.0.2", 9999),
            )
        self.assertEqual(caught.exception.reason, "pairing-again")
        self.raw.connect.assert_called_with(("10.0.0.2", 9999))
        self.conn.send.assert_not_called()

    def test_malformed_pairing_needs_pairing_again(self):
        for change in (
            {"host": "8.8.8.8"},
            {"host": "localhost"},
            {"host": "::1"},
            {"host": "127.0.0.1"},
            {"host": "169.254.1.1"},
            {"host": "172.32.0.1"},
            {"port": "9473"},
            {"port": 443},
            {"token": "bad"},
            {"pem": "invalid"},
            {"pem": PAIRING["pem"] * 2},
        ):
            self.open.return_value.read.return_value = json.dumps({**PAIRING, **change})
            self.assertTrue(lan.configured("profile"))
            self.fails("pairing-again")
        self.open.return_value.read.return_value = "{"
        self.assertTrue(lan.configured("profile"))
        self.fails("pairing-again")
        with patch("os.lstat", side_effect=PermissionError):
            self.assertTrue(lan.configured("profile"))
        with patch("os.lstat", side_effect=FileNotFoundError):
            self.assertFalse(lan.configured("profile"))
        self.socket.assert_not_called()

    def test_no_payload_on_wrong_identity_or_failure(self):
        for der, names in ((b"other", SANS), (b"Test", SANS[:1]), (b"Test", SANS[1:])):
            self.conn.getpeercert.side_effect = [{"subjectAltName": names}, der]
            self.fails("pairing-again")
        self.conn.send.assert_not_called()

    def test_timeout_and_cancellation_during_tls(self):
        self.fails("cancelled", lambda: False)
        self.socket.assert_not_called()
        self.conn.do_handshake.side_effect = ssl.SSLWantReadError
        with patch.object(lan.select, "select", return_value=([], [], [])) as wait:
            self.fails("cancelled", Mock(side_effect=[True, True, True, False]))
            wait.assert_called_once()
            with patch.object(lan.time, "monotonic", side_effect=[0, 1, 8.1]):
                self.fails("server-error")
            self.assertEqual(wait.call_count, 2)
        self.conn.send.assert_not_called()

    def test_reject_bad_frames(self):
        for opts in ({"rate": 0}, {"pcm": b"odd"}, {"cut": [(1, 90000)] * 8}):
            self.fails("internal", **opts)
        self.socket.assert_not_called()
        for reply in (
            b"",
            lan.REPLY.pack(b"SUB1", 9000, 90),
            lan.REPLY.pack(b"SUB1", 250, 101),
            lan.REPLY.pack(b"SUB2", 250, 92),
        ):
            self.conn.recv.return_value = reply
            self.fails("server-error")
        # A working server without a usable match. The latency correction can
        # move a reliable delay just past 8 s.
        for delay, grade in ((0, 0), (250, 84), (-8128, 90)):
            self.conn.recv.return_value = lan.REPLY.pack(b"SUB1", delay, grade)
            self.assertIsNone(self.request())


class TestServerFailures(unittest.TestCase):
    """A real TLS server on this machine. Its address counts as private only here."""

    HOST = "127.0.0.1"

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name)
        for name, dates in (
            ("good", ["-days", "1"]),
            ("other", ["-days", "1"]),
            # Needs OpenSSL 3.4 or later.
            (
                "expired",
                ["-not_before", "20200101000000Z", "-not_after", "20200102000000Z"],
            ),
        ):
            command = [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
            ]
            command += [cls.folder / f"{name}.key", "-out", cls.folder / f"{name}.pem"]
            command += ["-subj", "/CN=" + lan.NAME, "-addext"]
            command += [f"subjectAltName=DNS:{lan.NAME},IP:{cls.HOST}", *dates]
            subprocess.run(command, check=True, capture_output=True)

    def setUp(self):
        network = lan.ipaddress.IPv4Network("127.0.0.0/8")
        private = patch.object(lan, "PRIVATE", (*lan.PRIVATE, network))
        private.start()
        self.addCleanup(private.stop)
        self.listener = socket.create_server((self.HOST, 0))
        self.addCleanup(self.listener.close)
        self.pair("good")

    def pair(self, name):
        pairing = {
            "host": self.HOST,
            "port": 9473,
            "token": PAIRING["token"],
            "pem": (self.folder / f"{name}.pem").read_text(),
        }
        (self.folder / "lan.json").write_text(json.dumps(pairing))

    def request(self, override=None, active=lambda: True):
        port = self.listener.getsockname()[1]
        pcm = bytes(16000 * 44 * 2)
        return lan.request(
            self.folder, 16000, pcm, CUES, active, override or ("", port)
        )

    def fails(self, reason, stage, **kwargs):
        with self.assertRaises(status.Failure) as caught:
            self.request(**kwargs)
        self.assertEqual(
            (caught.exception.reason, caught.exception.stage), (reason, stage)
        )

    def serve(self, name, action):
        """Answer one connection. Return what the server read before its action."""

        def run():
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(
                self.folder / f"{name}.pem", self.folder / f"{name}.key"
            )
            raw, _ = self.listener.accept()
            raw.settimeout(4)
            data = bytearray()
            with raw:
                with contextlib.suppress(OSError):
                    with ctx.wrap_socket(raw, server_side=True) as conn:
                        size = 16000 * 44 * 2 + lan.HEADER.size
                        size += lan.PAIR.size * len(CUES)
                        while len(data) < size:
                            chunk = conn.recv(65536)
                            if not chunk:
                                break
                            data += chunk
                        action(conn)
            return len(data)

        pool = ThreadPoolExecutor(1)
        self.addCleanup(pool.shutdown)
        return pool.submit(run)

    def test_answers_of_a_working_server(self):
        for delay, grade, expected in ((-1500, 92, -1500), (0, 0, None)):
            reply = lan.REPLY.pack(b"SUB1", delay, grade)
            self.serve("good", lambda conn, reply=reply: conn.sendall(reply))
            self.assertEqual(align.offset(self.request(), 44), expected)

    def test_closed_port_and_connection_timeout(self):
        with socket.create_server((self.HOST, 0)) as closed:
            port = closed.getsockname()[1]
        self.fails("server-unreachable", "connect", override=("", port))
        # A full queue of waiting connections drops the next one silently.
        with socket.socket() as full, patch.object(lan, "CONNECT_TIMEOUT", 0.3):
            full.bind((self.HOST, 0))
            full.listen(1)
            waiting = []
            for _ in range(8):
                conn = socket.socket()
                conn.setblocking(False)
                conn.connect_ex(full.getsockname())
                waiting.append(conn)
            time.sleep(0.05)
            began = time.monotonic()
            self.fails(
                "server-unreachable", "connect", override=("", full.getsockname()[1])
            )
            self.assertGreaterEqual(time.monotonic() - began, 0.25)
            for conn in waiting:
                conn.close()

    def test_wrong_and_expired_certificate(self):
        for served, paired in (("other", "good"), ("expired", "expired")):
            with self.subTest(served=served):
                self.pair(paired)
                received = self.serve(served, Mock())
                self.fails("pairing-again", "handshake")
                self.assertEqual(received.result(), 0)

    def test_malformed_pairing_file_and_server_field(self):
        port = self.listener.getsockname()[1]
        for override in (None, ("localhost", port), ("8.8.8.8", port), ("", 0)):
            with self.subTest(override=override):
                with self.assertRaises(status.Failure) as caught:
                    lan.request(
                        self.folder, 16000, bytes(1408000), CUES, lambda: True, override
                    )
            self.assertEqual(caught.exception.reason, "pairing-again")
        (self.folder / "lan.json").write_text("{")
        self.fails("pairing-again", "pairing")
        (self.folder / "lan.json").unlink()
        self.fails("pairing-again", "pairing")

    def test_close_without_reply_and_broken_reply(self):
        for reply in (b"", b"SUB", lan.REPLY.pack(b"HTTP", 250, 92)):
            with self.subTest(reply=reply):
                self.serve("good", lambda conn, reply=reply: conn.sendall(reply))
                self.fails("server-error", "reply")

    def test_viewer_cancels_while_the_server_works(self):
        stopped = threading.Event()

        def stop(conn):
            stopped.set()
            conn.recv(1)

        self.serve("good", stop)
        self.fails("cancelled", "reply", active=lambda: not stopped.is_set())


class TestServer(unittest.TestCase):
    def test_reject_unauthorized_and_oversized_before_audio(self):
        def frame(token=TOKEN, rate=16000, size=640000, count=8):
            return server.HEADER.pack(b"SUB1", token, rate, size, count)

        for data in (
            frame(b""),
            frame(b"b" * 64),
            frame(size=4000000),
            frame(size=639999),
            frame(rate=0),
            frame(count=513),
            frame() + server.PAIR.pack(10, 9) * 8,
        ):
            detector = Mock()
            conn = Mock(recv_into=io.BytesIO(data).readinto)
            server.handle(conn, TOKEN, detector, time.monotonic() + 8)
            detector.speech.assert_not_called()
            conn.sendall.assert_not_called()
        with self.assertRaises(TimeoutError):
            server.handle(Mock(), TOKEN, Mock(), time.monotonic() - 1)
        with self.assertRaises(ConnectionError):
            server.handle(
                Mock(recv_into=io.BytesIO(b"").readinto),
                TOKEN,
                Mock(),
                time.monotonic() + 1,
            )

    def test_private_interfaces(self):
        for public in (
            "0.0.0.0",
            "127.0.0.1",
            "169.254.1.1",
            "198.51.100.40",
            "100.64.0.1",
        ):
            self.assertFalse(server.private(public))
        for private in ("10.0.0.15", "172.31.0.8", "192.168.0.20"):
            self.assertTrue(server.private(private))
        with patch.object(server.socket, "if_nameindex", return_value=[(1, "eth0")]):
            with patch.object(server.fcntl, "ioctl") as ioctl:
                ioctl.return_value = bytes(20) + server.socket.inet_aton("203.0.113.1")
                with self.assertRaises(RuntimeError):
                    server.local_address()
                address = server.socket.inet_aton(PAIRING["host"])
                ioctl.return_value = bytes(20) + address
                self.assertEqual(server.local_address(), PAIRING["host"])


def receive_or_end(conn, size=99):
    """OpenSSL may report a closed connection as EOF or as a broken pipe."""
    try:
        return conn.recv(size)
    except ConnectionError:
        return b""


class TestPairing(unittest.TestCase):
    """Run pair.main() and offer() over local TLS. Only Kodi and the network are faked."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.identity = Path(folder.name)
        cls.server_ctx = cls.context("server")
        cls.relay_ctx = cls.context("relay")

    @classmethod
    def context(cls, name):
        cert, key = cls.identity / f"{name}.pem", cls.identity / f"{name}.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                key,
                "-out",
                cert,
                "-days",
                "1",
                "-subj",
                "/CN=" + lan.NAME,
                "-addext",
                f"subjectAltName=DNS:{lan.NAME},IP:{PAIRING['host']}",
                "-addext",
                "basicConstraints=critical,CA:FALSE",
            ],
            check=True,
            capture_output=True,
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        return ctx

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.profile = Path(folder.name)
        self.config = self.profile / "lan.json"
        self.config.write_text("original")
        self.pool = ThreadPoolExecutor(4)
        self.addCleanup(self.pool.shutdown)
        self.codes = queue.Queue()
        self.ask = Mock(side_effect=lambda *_, **__: self.codes.get(timeout=3))
        self.progress = Mock()
        self.progress.iscanceled.return_value = False
        # The operator waits for Kodi's screen and presses Enter only after a match.
        screen = queue.Queue()
        self.progress.create.side_effect = lambda *_: screen.put(True)
        self.progress.close.side_effect = lambda: screen.put(False)
        self.approve = Mock(side_effect=lambda _: screen.get(timeout=3))

    def accept(self, action, ctx=None):
        """Serve one TLS connection in a thread. Return Kodi's end and the future."""
        raw, peer = socket.socketpair()

        def serve():
            peer.settimeout(4)
            with (ctx or self.server_ctx).wrap_socket(peer, server_side=True) as conn:
                return action(conn)

        return raw, self.pool.submit(serve)

    def offer(self, conn, seconds=4):
        pair_server.offer(
            conn, TOKEN, time.monotonic() + seconds, self.codes.put, self.approve
        )

    def connect(self, raw):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx.wrap_socket(raw, server_hostname=lan.NAME)

    def kodi(self, *ends):
        """Run the addon action. Return the ID of the text it ends with, if any."""
        addon, gui, vfs = Mock(), Mock(), Mock()
        kodi_addon = addon.Addon.return_value
        kodi_addon.getLocalizedString.side_effect = lambda number: number
        kodi_addon.getSettings.return_value.getString.side_effect = {
            "lan_host": PAIRING["host"],
            "lan_port": "",
        }.get
        vfs.translatePath.return_value = str(self.profile)
        dialog = gui.Dialog.return_value
        dialog.input = self.ask
        gui.DialogProgress.return_value = self.progress
        modules = {"xbmcaddon": addon, "xbmcgui": gui, "xbmcvfs": vfs}
        with patch.dict(sys.modules, modules):
            with patch.object(socket, "create_connection", side_effect=ends):
                pair.main()
        self.assertLessEqual(dialog.ok.call_count, 1)
        return dialog.ok.call_args.args[1] if dialog.ok.called else None

    def assert_failed(self, shown, text="pair_failed"):
        self.assertEqual(shown, status.TEXTS[text])
        self.assertEqual(self.config.read_text(), "original")

    def test_single_attempt_and_atomic_replacement(self):
        def wrong(*_, **__):
            return f"{(int(self.codes.get(timeout=3)) + 1) % 100000:05d}"

        for mode in ("wrong", "cancel", "declined", "aborted", "service", "paired"):
            with self.subTest(mode):
                self.setUp()
                if mode == "wrong":
                    self.ask.side_effect = wrong
                elif mode == "cancel":
                    self.ask.side_effect = [""]
                elif mode == "declined":
                    self.approve.side_effect = [False]
                self.progress.iscanceled.return_value = mode == "aborted"
                raw, server = self.accept(self.offer)
                ends = [raw, TimeoutError()]
                if mode == "paired":
                    ends[1], service = self.accept(lambda conn: None)
                shown = self.kodi(*ends)
                if mode != "aborted":  # there the token may meet a closed connection
                    server.result()
                server.exception()
                self.assertEqual(self.ask.call_count, 1)
                self.assertEqual(self.approve.called, mode not in ("wrong", "cancel"))
                if mode in ("cancel", "aborted"):
                    self.assertIsNone(shown)
                    self.assertEqual(self.config.read_text(), "original")
                elif mode != "paired":
                    self.assert_failed(shown)
                else:
                    service.result()
                    self.assertEqual(shown, status.TEXTS["pair_done"])
                    self.assertEqual(lan._pairing(self.profile)[1], TOKEN)
                    self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)

    def test_timeouts(self):
        raw, server = self.accept(partial(self.offer, seconds=-1))
        self.kodi(raw)
        with self.assertRaises(TimeoutError):
            server.result()
        self.assertEqual(self.config.read_text(), "original")

        # The viewer types nothing until the server gives up. The server's clock jumps
        # once the code is shown, so a busy machine cannot end the exchange before that.
        ahead = []
        clock = Mock(monotonic=lambda: time.monotonic() + sum(ahead))
        deadline = time.monotonic() + 30

        def show(code):
            self.codes.put(code)
            ahead.append(deadline - time.monotonic() - 0.3)  # 0.3 s are left

        self.ask.side_effect = lambda *_, **__: server.exception(timeout=3) and "00000"
        with patch.object(pair_server, "time", clock):
            raw, server = self.accept(
                lambda conn: pair_server.offer(
                    conn, TOKEN, deadline, show, self.approve
                )
            )
            self.assert_failed(self.kodi(raw))
            self.assertIsInstance(server.exception(), TimeoutError)
        self.approve.assert_not_called()

        # A peer that takes our first message and stays silent never reaches the viewer.
        self.ask.reset_mock()
        with patch.object(pair, "EXCHANGE", 0.2):
            raw, server = self.accept(lambda conn: [conn.recv(99), conn.recv(1)])
            self.assert_failed(self.kodi(raw))
        self.ask.assert_not_called()

    def test_repeated_missing_or_foreign_messages(self):
        value = b"v" * 32
        for side in ("kodi", "server"):
            first = pair.VERSION + pair.commitment(side.encode(), value)
            # Reuse of the peer's own commitment must fail as well.
            other = b"server" if side == "kodi" else b"kodi"
            mirrored = pair.VERSION + pair.commitment(other, value)
            for name, sent in {
                "repeated": (first, first),
                "missing": (first, b""),
                "short": (first, b"value" + value[:9]),
                "changed": (first, b"value" + b"w" * 32),
                "mirrored": (mirrored, b"value" + value),
                "newer": (b"SUBPAIR3" + first[8:], b"value" + value),
            }.items():
                with self.subTest(side=side, name=name):

                    def play(conn, sent=sent):
                        for message in sent:
                            conn.sendall(message)
                            if not conn.recv(99):
                                return

                    if side == "server":
                        raw, server = self.accept(play)
                        self.assert_failed(self.kodi(raw))
                        server.exception()  # it may see the closed socket first
                    else:
                        raw, server = self.accept(self.offer)
                        with self.connect(raw) as conn:
                            # The tool may reject a message and close before the next.
                            with contextlib.suppress(OSError):
                                for message in sent:
                                    conn.sendall(message)
                                # End our messages, but let the tool still send its own.
                                conn.shutdown(socket.SHUT_WR)
                            error = server.exception()
                        cut_off = name in ("missing", "short")
                        expected = ConnectionError if cut_off else ValueError
                        self.assertIsInstance(error, expected)
        self.ask.assert_not_called()
        self.assertTrue(self.codes.empty())

    def test_version_mismatch(self):
        def old_tool(conn):
            self.codes.put("12345")
            return conn.recv(1)

        raw, server = self.accept(old_tool)
        self.assert_failed(self.kodi(raw), "pair_update_tool")
        self.assertNotEqual(server.result(), b"+")
        self.ask.assert_not_called()

        self.codes.get_nowait()
        for sent in (b"+", b"-", b""):  # an old addon also stays silent while it asks
            with self.subTest(sent):
                with patch.object(pair_server, "EXCHANGE", 3 if sent else 0.2):
                    raw, server = self.accept(self.offer)
                    with self.connect(raw) as conn:
                        conn.sendall(sent)
                        with self.assertRaisesRegex(
                            SystemExit, "Update Magic Subtitles"
                        ):
                            server.result()
                        self.assertEqual(receive_or_end(conn), b"")
        self.assertTrue(self.codes.empty())
        self.approve.assert_not_called()

    def test_relay_that_forwards_every_message(self):
        """Fails about once in 100,000 runs, when both codes are equal by chance."""
        seen = []
        far, server = self.accept(self.offer)

        def relay(near):
            with self.connect(far) as conn:
                # Each entry: from, to, length. The last one is the hoped-for token.
                for source, target, size in (
                    (near, conn, 40),
                    (conn, near, 40),
                    (near, conn, 37),
                    (conn, near, 37),
                    (near, conn, 5),
                    (conn, near, 64),
                ):
                    message = receive_or_end(source, size)
                    seen.append(message)
                    # It hides that Kodi refused the code.
                    target.sendall(b"match" if message == b"wrong" else message)

        raw, relayed = self.accept(relay, self.relay_ctx)
        self.assert_failed(self.kodi(raw))
        server.result()
        relayed.exception()
        # Both sides took the same values, and still the viewer's code did not fit.
        self.assertEqual([len(m) for m in seen], [40, 40, 37, 37, 5, 0])
        self.assertEqual(seen[4], b"wrong")
        self.ask.assert_called_once()
        self.approve.assert_called_once()
        self.progress.create.assert_not_called()

    def test_relay_that_searches_values(self):
        """The relay finishes one side, then searches for a value that fits the other."""

        def search(wanted, code):
            for number in range(3_000_000):
                value = number.to_bytes(32, "big")
                if code(value) == wanted:
                    return value
            self.fail("no value found")

        first = b"r" * 32
        with patch.object(pair, "EXCHANGE", 30):
            with patch.object(pair_server, "EXCHANGE", 30):
                # Server first. The relay then knows the code that the viewer will type.
                far, server = self.accept(partial(self.offer, seconds=30))
                with self.connect(far) as conn:
                    conn.sendall(pair.VERSION + pair.commitment(b"kodi", first))
                    conn.recv(40)
                    conn.sendall(b"value" + first)
                    conn.recv(37)
                    shown = self.codes.get(timeout=3)

                    def relay(near):
                        binding = near.get_channel_binding("tls-unique")
                        near.recv(40)
                        near.sendall(pair.VERSION + pair.commitment(b"server", first))
                        value = near.recv(37)[5:]
                        found = search(shown, lambda v: pair.digits(value, v, binding))
                        near.sendall(b"value" + found)

                    raw, relayed = self.accept(relay, self.relay_ctx)
                    self.assert_failed(self.kodi(raw))
                    relayed.result()
                self.assertIsInstance(server.exception(), ConnectionError)
                self.ask.assert_not_called()

                # Kodi first. The server reveals its value only for the committed one.
                far, server = self.accept(partial(self.offer, seconds=30))
                with self.connect(far) as conn:
                    binding = conn.get_channel_binding("tls-unique")
                    conn.sendall(pair.VERSION + pair.commitment(b"kodi", first))
                    guess = conn.recv(40)[8:]
                    found = search("12345", lambda v: pair.digits(v, guess, binding))
                    conn.sendall(b"value" + found)
                    self.assertEqual(receive_or_end(conn), b"")
                self.assertIsInstance(server.exception(), ValueError)
        self.assertTrue(self.codes.empty())
        self.approve.assert_not_called()

    def test_relay_that_tries_many_handshakes(self):
        """One run of the tool serves one connection, also when the relay gives up."""
        (self.identity / "token").write_bytes(TOKEN)
        listener = socket.create_server(("127.0.0.1", 0), backlog=1)
        address = listener.getsockname()
        console = Mock()
        console.isatty.return_value = True
        with patch.multiple(
            pair_server,
            ROOT=self.identity,
            local_address=Mock(return_value=address[0]),
            private=Mock(return_value=True),
        ), patch.multiple(pair_server.sys, stdin=console, stdout=console):
            with patch.object(socket, "create_server", return_value=listener):
                tool = self.pool.submit(pair_server.main)
                value = b"r" * 32
                with self.connect(socket.create_connection(address, timeout=3)) as conn:
                    conn.sendall(pair.VERSION + pair.commitment(b"kodi", value))
                    conn.recv(40)
                    conn.sendall(b"value" + value)
                    self.assertEqual(len(conn.recv(37)), 37)
                    with self.assertRaises(ConnectionRefusedError):
                        socket.create_connection(address, timeout=3)
                self.assertIsInstance(tool.exception(timeout=3), ConnectionError)
                with self.assertRaises(ConnectionRefusedError):
                    socket.create_connection(address, timeout=3)


if __name__ == "__main__":
    unittest.main()
