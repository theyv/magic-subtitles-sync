# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Build in a disposable tree or check an existing Kodi release without writing."""

import argparse
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
ADDON = "service.magic.subsync"
VERSION = "0.6.0"
PLATFORMS = ["android", "linux", "osx", "windows"]
SOURCE = ROOT / "addons" / ADDON
FILES = (
    "LICENSE.txt",
    "addon.xml",
    "align.py",
    "audio_program.py",
    "audio_reader.py",
    "badge.png",
    "badge-check.png",
    "guide.py",
    "hud.py",
    "lan.py",
    "other_addons.py",
    "pair.py",
    "panel.png",
    "resources/settings.xml",
    "resources/language/resource.language.de_de/strings.po",
    "resources/language/resource.language.en_gb/strings.po",
    "resources/language/resource.language.es_es/strings.po",
    "resources/language/resource.language.fr_fr/strings.po",
    "resources/language/resource.language.it_it/strings.po",
    "resources/language/resource.language.nl_nl/strings.po",
    "resources/language/resource.language.pl_pl/strings.po",
    "resources/language/resource.language.pt_br/strings.po",
    "sampling.py",
    "service.py",
    "status.py",
)


def verify_settings(archive):
    root = ElementTree.fromstring(archive.read(f"{ADDON}/resources/settings.xml"))
    assert root.tag == "settings" and root.get("version") == "1"
    (section,) = root.findall("section")
    assert section.get("id") == ADDON
    category = section.find("category")
    group = category.find("group")
    (toggle,) = group.findall("setting")
    assert toggle.get("id") == "allow_cloud" and toggle.get("type") == "boolean"
    assert toggle.findtext("level") == "0" and toggle.findtext("default") == "false"
    assert toggle.find("control").get("type") == "toggle"
    labels = [
        category.get("label"),
        group.get("label"),
        toggle.get("label"),
        toggle.get("help"),
    ]
    assert len(set(labels)) == 4
    fields = {item.get("id"): item for item in category.iter("setting")}
    assert set(fields) == {
        "show_sync",
        "pair_server",
        "lan_host",
        "lan_port",
        "allow_cloud",
        "cloud_fallback",
        "ffmpeg_path",
    }
    fallback = fields["cloud_fallback"]
    assert fallback.get("type") == "boolean"
    assert fallback.findtext("default") == "false"
    assert (fallback.get("label"), fallback.get("help")) == ("32018", "32019")
    assert fields["show_sync"].findtext("default") == "true"
    for key in ("lan_host", "lan_port"):
        assert fields[key].findtext("default") == ""
        assert fields[key].findtext("constraints/allowempty") == "true"
        assert fields[key].find("control").get("type") == "edit"
    assert (
        fields["pair_server"].findtext("data")
        == f"RunScript(special://home/addons/{ADDON}/pair.py)"
    )
    program = fields["ffmpeg_path"]
    assert program.get("type") == "path" and program.findtext("default") == ""
    assert (program.get("label"), program.get("help")) == ("32037", "32038")
    assert program.findtext("constraints/allowempty") == "true"
    assert program.findtext("constraints/masking") == "executable"
    # Kodi refuses the setting with any other control.
    assert program.find("control").attrib == {"type": "button", "format": "file"}
    labels.extend(str(i) for i in (*range(32004, 32021), 32037, 32038))
    assert all(
        item.get(attr) in labels
        for item in fields.values()
        for attr in ("label", "help")
    )
    original = {}
    for name in FILES:
        if not name.endswith(".po"):
            continue
        locale = name.split("/")[-2].rsplit(".", 1)[-1]
        data = archive.read(f"{ADDON}/{name}").decode()
        strings = re.findall(
            r'^#\. .+ Max \d+ characters\.\nmsgctxt "#(\d+)"\nmsgid "(.+)"\nmsgstr "(.*)"$',
            data,
            re.MULTILINE,
        )
        assert len(strings) == data.count("msgctxt"), f"Malformed entry: {name}"
        localized = {}
        for key, source, translation in strings:
            assert original.setdefault(key, source) == source
            # Kodi falls back to English for an empty translation.
            localized[key] = translation or source
            assert translation or locale != "pl_pl"
        assert set(localized) == set(original) and set(labels) <= set(localized)
        assert "65" in localized[labels[2]] and "OpenSubtitles" in localized[labels[2]]
        assert "sync.opensubtitles.com" in localized[labels[3]]


def verify_source():
    """Without this check a forgotten module would only fail on the device."""
    present = {
        path.relative_to(SOURCE).as_posix()
        for path in SOURCE.rglob("*")
        if path.suffix in (".py", ".png", ".jpg", ".po", ".txt", ".xml")
    }
    if present != set(FILES):
        raise ValueError(f"Unlisted or missing: {sorted(present ^ set(FILES))}")


def verify(path):
    with ZipFile(path) as archive:
        if sorted(archive.namelist()) != sorted(f"{ADDON}/{name}" for name in FILES):
            raise ValueError("Missing, duplicate or unexpected package entry")
        if archive.testzip() is not None:
            raise ValueError("Invalid ZIP checksum")
        for name in FILES:
            data = archive.read(f"{ADDON}/{name}")
            if data != (SOURCE / name).read_bytes():
                raise ValueError(f"Stale package entry: {name}")
            if name.endswith(".py"):
                compile(data, name, "exec")
        meta = ElementTree.fromstring(archive.read(f"{ADDON}/addon.xml"))
        if meta.get("id") != ADDON or meta.get("version") != VERSION:
            raise ValueError("Unexpected addon identity")
        if meta.findtext(".//license") != "GPL-2.0-or-later":
            raise ValueError("Unexpected licence")
        services = meta.findall("extension[@point='xbmc.service']")
        if [item.get("library") for item in services] != ["service.py"]:
            raise ValueError("Invalid service entry point")
        if sorted(meta.findtext(".//platform", "").split()) != PLATFORMS:
            raise ValueError("Unexpected platforms")
        verify_settings(archive)


def test_build(root):
    verify_source()
    src = root / "addons" / ADDON
    src.mkdir(parents=True)
    for name in FILES:
        (src / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE / name, src / name)
    for name in (
        "lan.json",
        "settings.xml",
        "sync-quota.json",
        "resources/token",
        "server.key",
        ".env",
    ):
        (src / name).write_text("private fixture")
    script = root / "scripts" / "package_magic_subsync.py"
    script.parent.mkdir()
    shutil.copyfile(ROOT / "scripts" / script.name, script)
    command = [sys.executable, "-B", str(script)]
    subprocess.run(command, cwd=root, check=True)
    path = root / "releases" / f"{ADDON}-{VERSION}.zip"
    verify(path)
    original = path.read_bytes()
    path.unlink()
    subprocess.run(command, cwd=root, check=True)
    assert path.read_bytes() == original
    (src / "lan.py").write_text("# changed source")
    retry = subprocess.run(command, cwd=root, check=False, capture_output=True)
    if retry.returncode == 0 or path.read_bytes() != original:
        raise ValueError("Builder must refuse to replace a release")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    if args.archive:
        verify(args.archive)
    else:
        with tempfile.TemporaryDirectory() as folder:
            test_build(Path(folder))
    print("Package checks passed")
