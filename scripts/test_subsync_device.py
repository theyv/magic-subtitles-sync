# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check the installation of device.py against a fake device. No adb and no Kodi."""

import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent / "subsync_live"))

import device

FILES = {"addon.xml": b"<addon/>", "service.py": b"pass\n"}


class FakeDevice(device.Device):
    """Kodi keeps the state of an add-on, and knows it after a restart.

    enabled: this state, or None when Kodi does not know the add-on.
    """

    def __init__(self, enabled):
        super().__init__("adb", "fake", "http://192.0.2.1:8080")
        self.enabled = enabled
        self.running = True
        self.calls = []

    def adb(self, *command, timeout=120):
        if command[0] == "push" and self.running:
            raise AssertionError("copied while Kodi runs")
        text = ""
        if "sha256sum" in command[-1]:
            text = "\n".join(
                f"{hashlib.sha256(data).hexdigest()}  ./{name}"
                for name, data in FILES.items()
            )
        return text.encode()

    def quit(self):
        self.running = False

    def start(self):
        self.running = True

    def rpc(self, method, params=None):
        if not self.running:
            raise SystemExit("Kodi does not answer")
        self.calls.append(method)
        if method == "Addons.SetAddonEnabled":
            self.enabled = params["enabled"]
            return "OK"
        if self.enabled is None:
            raise SystemExit("Kodi refused Addons.GetAddonDetails: invalid params")
        state = {} if self.enabled == "unreadable" else {"enabled": self.enabled}
        return {"addon": {"addonid": params["addonid"], **state}}


class TestInstall(unittest.TestCase):
    def install(self, enabled, *options):
        """Run the command line. Return the fake, the output and the error."""
        fake, output, error = FakeDevice(enabled), io.StringIO(), None
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "addon.zip"
            with ZipFile(path, "w") as archive:
                for name, data in FILES.items():
                    archive.writestr(f"{device.SERVICE}/{name}", data)
            arguments = ["device.py", "install", str(path), *options]
            with patch.object(sys, "argv", arguments), patch.object(
                device, "connect", lambda args: fake
            ), contextlib.redirect_stdout(output):
                try:
                    device.main()
                except SystemExit as exc:
                    error = str(exc)
        self.assertTrue(fake.running)
        return fake, output.getvalue(), error

    def test_plain_installation_enables_the_addon(self):
        fake, _, error = self.install(False)
        self.assertIsNone(error)
        self.assertIs(fake.enabled, True)

    def test_leave_disabled_never_enables(self):
        for enabled, state in (
            (False, "disabled"),
            (True, "enabled"),
            ("unreadable", "unknown"),
            (None, None),
        ):
            with self.subTest(enabled=enabled):
                fake, output, error = self.install(enabled, "--leave-disabled")
                self.assertEqual(fake.calls, ["Addons.GetAddonDetails"])
                self.assertEqual(error is None, enabled is False)
                if state:
                    self.assertEqual(output, f"{device.SERVICE} is {state}\n")


if __name__ == "__main__":
    unittest.main()
