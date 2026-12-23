# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
"""One private connection per invocation. Run it by hand on the server."""

import hashlib
import os
import re
import select
import socket
import ssl
import sys
import time

from server import ROOT, local_address, private

# Version, message words, commitment() and digits(): keep equal to pair.py in the addon.
VERSION = b"SUBPAIR2"
EXCHANGE = 5  # seconds for all messages before the code appears
ADDON_OUTDATED = (
    "Pairing stopped. Kodi did not start the current pairing. Update Magic "
    "Subtitles Sync in Kodi, then restart this tool. No token was sent."
)


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def read(conn, size, deadline):
    data = bytearray()
    while len(data) < size:
        conn.settimeout(remaining(deadline))
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


def commitment(side, value):
    return hashlib.sha256(b"subsync pairing " + side + value).digest()


def digits(kodi, server, binding):
    digest = hashlib.sha256(b"subsync pairing code" + kodi + server + binding).digest()
    return f"{int.from_bytes(digest, 'big') % 100000:05d}"


def exchange(conn, deadline):
    """Return the five digits for this connection. pair.py explains the order."""
    binding = conn.get_channel_binding("tls-unique")
    if not binding or conn.session_reused:
        raise ValueError
    remaining(deadline)
    limit = min(deadline, time.monotonic() + EXCHANGE)
    # Addons before 0.4.3 send nothing until the viewer types, then "+" or "-".
    try:
        first = read(conn, 1, limit)
    except TimeoutError:
        first = b""
    if first != VERSION[:1]:
        raise SystemExit(ADDON_OUTDATED)
    if first + read(conn, len(VERSION) - 1, limit) != VERSION:
        raise ValueError
    committed = read(conn, 32, limit)
    mine = os.urandom(32)
    conn.sendall(VERSION + commitment(b"server", mine))
    if read(conn, 5, limit) != b"value":
        raise ValueError
    theirs = read(conn, 32, limit)
    if commitment(b"kodi", theirs) != committed:
        raise ValueError
    conn.sendall(b"value" + mine)
    return digits(theirs, mine, binding)


def confirm(deadline):
    print("Only when Kodi reports a match, press Enter. Otherwise Ctrl-C.", flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], remaining(deadline))
    return bool(ready) and sys.stdin.readline() == "\n"


def offer(conn, token, deadline, display=print, approve=confirm):
    display(exchange(conn, deadline))
    if read(conn, 5, deadline) != b"match" or not approve(deadline):
        return
    conn.settimeout(remaining(deadline))
    conn.sendall(token)


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError
    token = (ROOT / "token").read_bytes().strip()
    if not re.fullmatch(rb"[0-9a-fA-F]{64}", token):
        raise ValueError
    host = local_address()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(ROOT / "server.pem", ROOT / "server.key", password=b"")
    deadline = time.monotonic() + 120
    with socket.create_server((host, 9474), backlog=1) as listener:
        print(f"Pair from Kodi at {os.environ.get('LAN_IP', host)} within two minutes.")
        listener.settimeout(remaining(deadline))
        raw, peer = listener.accept()
    with raw:
        if not private(peer[0]):
            return
        raw.settimeout(min(5, remaining(deadline)))
        with ctx.wrap_socket(raw, server_side=True) as conn:
            offer(conn, token, deadline)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyboardInterrupt):
        sys.exit("Pairing stopped. Check the setup and restart for another attempt.")
