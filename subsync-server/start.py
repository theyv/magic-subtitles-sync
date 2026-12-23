# Copyright (C) 2026 theyv. SPDX-License-Identifier: AGPL-3.0-or-later
"""Publish only after validating the host address, before Docker creates ports."""

import argparse
import ipaddress
import json
import subprocess
from pathlib import Path


def lan_ip(value):
    address = ipaddress.IPv4Address(value)
    if not any(
        address in ipaddress.IPv4Network(net)
        for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    ):
        raise ValueError("Expected a private IPv4 address")
    return str(address)


def override(value):
    host = lan_ip(value)
    return json.dumps(
        {
            "services": {
                "speech": {
                    "environment": {"LAN_IP": host},
                    "ports": [
                        {"host_ip": host, "target": port, "published": str(port)}
                        for port in (9473, 9474)
                    ],
                }
            }
        }
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "address", type=lan_ip, help="Docker host's private IPv4 address"
    )
    args = parser.parse_args()
    subprocess.run(
        ["docker", "compose", "-f", "compose.yaml", "-f", "-", "up", "--build", "-d"],
        cwd=Path(__file__).resolve().parents[1],
        input=override(args.address),
        text=True,
        check=True,
    )
