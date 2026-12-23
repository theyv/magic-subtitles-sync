# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Package an explicit set of source files. Never package Kodi account or cache data."""

from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
src = root / "addons" / "service.magic.subsync"
meta = ElementTree.parse(src / "addon.xml").getroot()
assert meta.get("id") == src.name
target = root / "releases" / f"{src.name}-{meta.get('version')}.zip"
target.parent.mkdir(exist_ok=True)
files = [
    "LICENSE.txt",
    "addon.xml",
    "service.py",
    "align.py",
    "audio_program.py",
    "audio_reader.py",
    "guide.py",
    "hud.py",
    "lan.py",
    "other_addons.py",
    "pair.py",
    "sampling.py",
    "status.py",
    "badge.png",
    "badge-check.png",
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
]
buffer = BytesIO()
with ZipFile(buffer, "w") as archive:
    for name in files:
        data = (src / name).read_bytes()
        if name.endswith(".py"):
            compile(data, name, "exec")
        info = ZipInfo(f"{src.name}/{name}")
        info.external_attr = 0o100644 << 16
        archive.writestr(info, data, compress_type=ZIP_DEFLATED)
with ZipFile(buffer) as archive:
    if archive.testzip() or archive.namelist() != [
        f"{src.name}/{name}" for name in files
    ]:
        raise ValueError("Invalid addon archive")
with target.open("xb") as release:
    release.write(buffer.getbuffer())
print(target.relative_to(root))
