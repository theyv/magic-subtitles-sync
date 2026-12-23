# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
"""Create the container identity once, keeping the key out of image layers."""

import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from start import lan_ip


def provision(host, state):
    host = lan_ip(host)
    identity = state / "identity"
    if not identity.exists():
        with tempfile.TemporaryDirectory(dir=state) as directory:
            tmp = Path(directory)
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:3072",
                    "-noenc",
                    "-days",
                    "365",
                    "-sha256",
                    "-keyout",
                    "server.key",
                    "-out",
                    "server.pem",
                    "-subj",
                    "/CN=subsync.home.arpa",
                    "-addext",
                    f"subjectAltName=DNS:subsync.home.arpa,IP:{host}",
                    "-addext",
                    "basicConstraints=critical,CA:FALSE",
                    "-addext",
                    "extendedKeyUsage=serverAuth",
                ],
                cwd=tmp,
                check=True,
                stderr=subprocess.DEVNULL,
            )
            (tmp / "token").write_text(secrets.token_hex(32))
            tmp.rename(identity)
    subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            "server.pem",
            "-verify_ip",
            host,
            "server.pem",
        ],
        cwd=identity,
        check=True,
        stdout=subprocess.DEVNULL,
    )


if __name__ == "__main__":
    os.umask(0o077)
    try:
        provision(os.environ.get("LAN_IP", ""), Path("/state"))
    except (OSError, ValueError, subprocess.CalledProcessError):
        sys.exit("Check LAN_IP, identity volume permissions and certificate validity.")
    os.execl(sys.executable, sys.executable, "server.py")
