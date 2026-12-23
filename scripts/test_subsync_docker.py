# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check the host-side publication guard without starting Docker."""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "subsync-server"))

from provision import provision
from start import override

for invalid in (
    "",
    "0.0.0.0",
    "127.0.0.1",
    "172.32.0.1",
    "203.0.113.1",
    "::",
    "10.0.0.1:80",
):
    try:
        override(invalid)
    except ValueError:
        continue
    raise AssertionError(invalid)

for host in ("10.0.0.2", "172.31.0.2", "192.168.0.2"):
    service = json.loads(override(host))["services"]["speech"]
    assert service["environment"]["LAN_IP"] == host
    assert service["ports"] == [
        {"host_ip": host, "target": port, "published": str(port)}
        for port in (9473, 9474)
    ]

# Inside the image, check restart safety using OpenSSL 3 and disposable state.
if __name__ == "__main__" and "--identity" in sys.argv:
    import subprocess

    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory)
        provision(host, state)
        files = list((state / "identity").iterdir())
        assert {file.name for file in files} == {"server.pem", "server.key", "token"}
        before = [file.read_bytes() for file in files]
        provision(host, state)
        try:
            provision("10.0.0.2", state)
        except subprocess.CalledProcessError:
            pass
        else:
            raise AssertionError("Certificate accepted a different address")
        assert before == [file.read_bytes() for file in files]
