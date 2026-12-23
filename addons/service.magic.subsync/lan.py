# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""One private, pinned TLS exchange per clip. No proxy, DNS lookup or redirects."""

import ipaddress
import json
import os
import re
import select
import socket
import ssl
import stat
import struct
import time

import status

# SUB1: token, Hz, PCM byte length, count, then pairs of milliseconds and mono s16le.
HEADER = struct.Struct("!4s64sIIH")
PAIR = struct.Struct("!II")
REPLY = struct.Struct("!4siB")  # signed delay in ms, confidence in hundredths
NAME = "subsync.home.arpa"
# A lost first packet on Wi-Fi is repeated after about 1 s.
CONNECT_TIMEOUT = 2.5
PRIVATE = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)


def configured(temp):
    """Only absence permits unpaired playback. Include broken links and unreadable files."""
    try:
        os.lstat(os.path.join(temp, "lan.json"))
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def endpoint(host, port):
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError
    address = ipaddress.IPv4Address(host)
    if str(address) != host or not any(address in net for net in PRIVATE):
        raise ValueError
    return host, port


def overrides(settings):
    host = settings.getString("lan_host")
    port = settings.getString("lan_port")
    if port and not re.fullmatch("[0-9]{1,5}", port):
        raise ValueError
    return host, int(port) if port else None


def _pairing(temp, override=("", None)):
    path = os.path.join(temp, "lan.json")
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise ValueError
    with open(path, "rb") as f:
        data = f.read(16385)
    if len(data) > 16384:
        raise ValueError
    config = json.loads(data)
    if set(config) != {"host", "port", "token", "pem"}:
        raise ValueError
    host, port = config["host"], config["port"]
    token, pem = config["token"], config["pem"]
    endpoint(host, port)
    if port != 9473:
        raise ValueError
    host = override[0] or host
    if override[1] is not None:
        port = override[1]
    endpoint(host, port)
    if (
        not re.fullmatch("[0-9a-fA-F]{64}", token)
        or pem.count("BEGIN CERTIFICATE") != 1
    ):
        raise ValueError
    leaf = ssl.PEM_cert_to_DER_cert(pem.strip())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cadata=leaf)
    return (host, port), token.encode("ascii"), ctx, leaf


def _packet(token, rate, pcm, cut):
    if type(rate) is not int or not 8000 <= rate <= 96000:
        raise ValueError
    if not isinstance(pcm, (bytes, bytearray)) or len(pcm) % 2:
        raise ValueError
    if not 16 * rate <= len(pcm) <= 240 * rate or not 8 <= len(cut) <= 512:
        raise ValueError
    pairs = bytearray()
    for begin, end in cut:
        if type(begin) is not int or type(end) is not int:
            raise ValueError
        if not 0 <= begin < end <= len(pcm) * 500 // rate:
            raise ValueError
        pairs.extend(PAIR.pack(begin, end))
    if rate > 16000 and rate % 16000 == 0:
        pcm = memoryview(pcm).cast("h")[:: rate // 16000].tobytes()
        rate = 16000
    return HEADER.pack(b"SUB1", token, rate, len(pcm), len(cut)) + pairs, pcm


def pinned(conn, address, leaf):
    sans = conn.getpeercert().get("subjectAltName", ())
    return (
        conn.getpeercert(binary_form=True) == leaf
        and ("DNS", NAME) in sans
        and ("IP Address", address) in sans
    )


def _exchange(conn, packet, active, deadline):
    # Poll the player during TLS stalls. Retrying a blocked SSL write requires
    # the same plaintext buffer, even if the socket first needs a read.
    def run(stage, operation, *args):
        while active():
            if time.monotonic() >= deadline:
                raise status.Failure("server-error", stage)
            try:
                return operation(*args)
            except ssl.SSLWantReadError:
                select.select([conn], [], [], 0.1)
            except ssl.SSLWantWriteError:
                select.select([], [conn], [], 0.1)
            except ssl.SSLCertVerificationError:
                raise status.Failure("pairing-again", stage) from None
            except OSError:
                raise status.Failure("server-error", stage) from None
        raise status.Failure("cancelled", stage)

    run("handshake", conn.do_handshake)
    address, leaf, header, pcm = packet
    if not pinned(conn, address, leaf):
        raise status.Failure("pairing-again", "handshake")
    for part in (header, pcm):
        view = memoryview(part)
        while view:
            view = view[run("send", conn.send, view[:262144]) :]
    reply = bytearray()
    while len(reply) < REPLY.size:
        chunk = run("reply", conn.recv, REPLY.size - len(reply))
        if not chunk:
            raise status.Failure("server-error", "reply")
        reply.extend(chunk)
    version, delay, grade = REPLY.unpack(reply)
    if version != b"SUB1" or abs(delay) > 8192 or grade > 100:
        raise status.Failure("server-error", "reply")
    if not active():
        raise status.Failure("cancelled", "reply")
    # Grade 0 is the server's "not reliable". Its latency correction can also move
    # a match up to 192 ms past the search range. Neither is a server failure.
    if grade < 85 or abs(delay) > 8000:
        return None
    return {
        "transform": {
            "type": "constant",
            "offset_ms": delay,
            "confidence": grade / 100,
        }
    }


def request(temp, rate, pcm, cut, active, override=("", None)):
    """Return a match, or None when the server found no reliable one.

    Raise status.Failure for a server that is unreachable, fails or needs pairing,
    and "cancelled" when active() ended the exchange.
    """
    if not active():
        raise status.Failure("cancelled", "pairing")
    deadline = time.monotonic() + 8
    try:
        address, token, ctx, leaf = _pairing(temp, override)
    except Exception:  # noqa: BLE001 - any unusable pairing or server field needs pairing
        raise status.Failure("pairing-again", "pairing") from None
    try:
        header, data = _packet(token, rate, pcm, cut)
    except ValueError:
        raise status.Failure("internal", "packet") from None
    if not active():
        raise status.Failure("cancelled", "connect")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as raw:
        try:
            raw.settimeout(CONNECT_TIMEOUT)
            raw.connect(address)
            raw.setblocking(False)
        except OSError:
            raise status.Failure("server-unreachable", "connect") from None
        try:
            tls = ctx.wrap_socket(
                raw, server_hostname=NAME, do_handshake_on_connect=False
            )
        except OSError:
            raise status.Failure("server-error", "handshake") from None
        with tls as conn:
            return _exchange(conn, (address[0], leaf, header, data), active, deadline)
