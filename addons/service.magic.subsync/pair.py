# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Interactive RunScript action. Never receive credentials through Kodi settings."""

import hashlib
import json
import os
import socket
import ssl
import tempfile
import time

import lan
import status

# Version, message words and the three functions below: keep equal to pair_server.py.
# That file is copied to the server alone, so it cannot share a module with this one.
VERSION = b"SUBPAIR2"  # never starts with "+", which 0.4.2 servers take as a match
EXCHANGE = 5  # seconds for all messages before the viewer types


class ToolOutdated(Exception):
    """pair_server.py closed the connection instead of answering our first message."""


def read(conn, size, deadline):
    data = bytearray()
    while len(data) < size:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        conn.settimeout(seconds)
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


def exchange(conn):
    """Return the five digits that the server must show for this connection."""
    # The order matters. Both sides commit to a random value, then Kodi reveals its
    # value, then the server. A relay must fix its own values before it sees ours, so it
    # cannot search for values that make both codes equal: it has one guess in 100,000.
    # The TLS binding separates the codes when a relay forwards every message unchanged.
    # Read it once, before the first reveal, so that no later handshake can change it.
    binding = conn.get_channel_binding("tls-unique")
    if not binding or conn.session_reused:
        raise ValueError
    deadline = time.monotonic() + EXCHANGE
    mine = os.urandom(32)
    conn.sendall(VERSION + commitment(b"kodi", mine))
    try:
        version = read(conn, len(VERSION), deadline)
    except socket.timeout:  # noqa: UP041 - Kodi also runs Python 3.9
        raise
    except OSError:  # TLS reports a closed connection in several ways
        raise ToolOutdated from None
    if version != VERSION:
        raise ValueError
    committed = read(conn, 32, deadline)
    conn.sendall(b"value" + mine)
    if read(conn, 5, deadline) != b"value":
        raise ValueError
    theirs = read(conn, 32, deadline)
    if commitment(b"server", theirs) != committed:
        raise ValueError
    return digits(mine, theirs, binding)


def save(profile, host, port, leaf, token):
    # Verify the actual service's chain, dates, SANs and pin before replacing anything.
    os.makedirs(profile, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=profile) as staging:
        path = os.path.join(staging, "lan.json")
        with open(
            path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)
        ) as f:
            json.dump(
                {
                    "host": host,
                    "port": 9473,
                    "token": token,
                    "pem": ssl.DER_cert_to_PEM_cert(leaf),
                },
                f,
            )
        address, _, ctx, pin = lan._pairing(staging, (host, port))
        with socket.create_connection(address, timeout=4) as raw:  # noqa: SIM117 - Python 3.9
            with ctx.wrap_socket(raw, server_hostname=lan.NAME) as conn:
                if not lan.pinned(conn, host, pin):
                    raise ValueError
        os.replace(path, os.path.join(profile, "lan.json"))


def receive(conn, ask, matched, cancelled):
    expected = exchange(conn)
    code = ask()
    if code != expected:
        conn.sendall(b"wrong")
        if not code:
            return None
        raise ValueError
    conn.sendall(b"match")
    matched()
    deadline = time.monotonic() + 120
    token = bytearray()
    while len(token) < 64 and time.monotonic() < deadline:
        if cancelled():
            return None
        conn.settimeout(0.25)
        try:
            chunk = conn.recv(64 - len(token))
        except socket.timeout:  # noqa: UP041 - Kodi also runs Python 3.9
            continue
        if not chunk:
            raise ValueError
        token.extend(chunk)
    if len(token) != 64:
        raise TimeoutError
    return None if cancelled() else token.decode("ascii")


def main():
    import xbmcaddon
    import xbmcgui
    import xbmcvfs

    addon = xbmcaddon.Addon(status.ADDON)
    dialog = xbmcgui.Dialog()
    title = status.text("pair_title")
    try:
        host, port = lan.overrides(addon.getSettings())
        lan.endpoint(host, 9473 if port is None else port)
    except Exception:  # noqa: BLE001 - malformed settings
        dialog.ok(title, status.text("pair_bad_address"))
        return
    progress = xbmcgui.DialogProgress()
    try:
        # The five digits prove this one connection before we pin its leaf.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, 9474), timeout=5) as raw:  # noqa: SIM117 - Python 3.9
            with ctx.wrap_socket(raw, server_hostname=lan.NAME) as conn:
                leaf = conn.getpeercert(binary_form=True)
                try:
                    token = receive(
                        conn,
                        lambda: dialog.input(
                            status.text("pair_enter_code"), type=xbmcgui.INPUT_NUMERIC
                        ),
                        lambda: progress.create(
                            title, status.text("pair_code_matches")
                        ),
                        progress.iscanceled,
                    )
                finally:
                    progress.close()
        if token is None:
            return
        profile = xbmcvfs.translatePath(addon.getAddonInfo("profile"))
        save(profile, host, port, leaf, token)
    except ToolOutdated:
        dialog.ok(title, status.text("pair_update_tool"))
        return
    except Exception:  # noqa: BLE001 - do not log connection or profile details
        dialog.ok(title, status.text("pair_failed"))
        return
    dialog.ok(title, status.text("pair_done"))


if __name__ == "__main__":
    main()
