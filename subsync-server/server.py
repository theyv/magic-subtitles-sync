# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
"""One authenticated clip per connection. Never log the wire data or retain audio."""

import fcntl
import hmac
import ipaddress
import re
import select
import socket
import ssl
import struct
import sys
import time
from pathlib import Path

import numpy as np
from engine import Detector, fit, onset_latency

ROOT = Path(__file__).resolve().parent
PRIVATE = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)
# Matches lan.py. No variable-length strings or application-level compression.
HEADER = struct.Struct("!4s64sIIH")
PAIR = struct.Struct("!II")
REPLY = struct.Struct("!4siB")


def private(host):
    address = ipaddress.IPv4Address(host)
    return any(address in net for net in PRIVATE)


def local_address():
    """The server has one private DHCP interface."""
    addresses = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                # Linux SIOCGIFADDR, sockaddr_in.sin_addr starts at byte 20.
                info = fcntl.ioctl(sock, 0x8915, struct.pack("256s", name.encode()))
            except OSError:
                continue  # no IPv4 lease on this interface
            address = socket.inet_ntoa(info[20:24])
            if private(address):
                addresses.append(address)
    if len(addresses) != 1:
        raise RuntimeError
    return addresses[0]


def receive(conn, length, deadline):
    buf = bytearray(length)
    remaining = memoryview(buf)
    while remaining:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        conn.settimeout(min(2, left))
        size = conn.recv_into(remaining)
        if not size:
            raise ConnectionError
        remaining = remaining[size:]
    return buf


def to_16k(pcm, rate):
    if rate == 16000:
        return pcm
    source = np.frombuffer(pcm, dtype="<i2")
    # Keep one original time base across chunks, including fractional ratios.
    dest = np.empty((len(source) * 16000 + rate - 1) // rate, dtype="<i2")
    for start in range(0, len(dest), 16000):
        block = dest[start : start + 16000]
        pos = np.arange(start, start + len(block)) * (rate / 16000)
        i = pos.astype(np.int64)
        frac = pos - i
        block[:] = (
            source[i] * (1 - frac) + source[np.minimum(i + 1, len(source) - 1)] * frac
        )
    return dest.tobytes()


def handle(conn, token, detector, deadline):
    header = receive(conn, HEADER.size, deadline)
    version, supplied, rate, size, count = HEADER.unpack(header)
    if version != b"SUB1" or not hmac.compare_digest(token, supplied):
        return
    if not 8000 <= rate <= 96000 or not 8 <= count <= 512:
        return
    if size % 2 or not 16 * rate <= size <= 240 * rate:
        return
    cues = list(PAIR.iter_unpack(receive(conn, PAIR.size * count, deadline)))
    if any(not a < b <= size * 500 // rate for a, b in cues):
        return
    pcm = receive(conn, size, deadline)

    def active():
        # A client sends nothing after its clip. Readability implies a
        # disconnect or unexpected extra input, so stop stale inference.
        return (
            time.monotonic() < deadline
            and not conn.pending()
            and not select.select([conn], [], [], 0)[0]
        )

    if not active():
        return
    mono = to_16k(pcm, rate)
    speech = detector.speech(mono, active)
    result = fit(speech, cues)
    if not active():
        return
    delay = grade = 0
    if result and result["reliable"]:
        delay = result["offset_ms"] - onset_latency(mono, speech)
        # Ordinal quality, not a probability. A weak margin caps the grade.
        strength = min(result["score"] - 0.23, result["margin"] - 0.07)
        grade = 85 + min(14, max(0, round(70 * strength)))
    conn.settimeout(0.5)
    conn.sendall(REPLY.pack(b"SUB1", delay, grade))


def serve():
    token = (ROOT / "token").read_bytes().strip()
    if not re.fullmatch(rb"[0-9a-fA-F]{64}", token):
        raise ValueError
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(ROOT / "server.pem", ROOT / "server.key", password=b"")
    detector = Detector(ROOT / "vad.onnx")
    # Serial acceptance bounds TLS, inference and PCM allocations together.
    with socket.create_server((local_address(), 9473), backlog=2) as listener:
        while True:
            raw, peer = listener.accept()
            with raw:
                if not private(peer[0]):
                    continue
                try:
                    deadline = time.monotonic() + 8
                    raw.settimeout(2)
                    with ctx.wrap_socket(raw, server_side=True) as conn:
                        handle(conn, token, detector, deadline)
                except (OSError, ValueError):
                    continue


if __name__ == "__main__":
    try:
        serve()
    except Exception:  # noqa: BLE001 - keep configuration and tracebacks out of the journal
        sys.exit("Speech service failed. Check network, provisioning and runtime.")
