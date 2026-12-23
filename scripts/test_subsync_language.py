# Copyright (C) 2026 theyv. SPDX-License-Identifier: GPL-2.0-or-later
"""Check that every language file is complete and that the addon uses only existing texts."""

import ast
import importlib.util
import re
import unittest
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/service.magic.subsync"
LANGUAGES = ADDON / "resources/language"
LOCALES = {"en_gb", "pl_pl", "de_de", "es_es", "fr_fr", "it_it", "pt_br", "nl_nl"}
spec = importlib.util.spec_from_file_location("status", ADDON / "status.py")
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


def entries(locale):
    """Return {id: (limit, source, translation)}. A malformed or repeated entry fails."""
    path = LANGUAGES / f"resource.language.{locale}/strings.po"
    data = path.read_text("utf-8")
    found = re.findall(
        r'^#\. .+ Max (\d+) characters\.\nmsgctxt "#(\d+)"\nmsgid "(.+)"\nmsgstr "(.*)"$',
        data,
        re.MULTILINE,
    )
    result = {int(key): (int(limit), *texts) for limit, key, *texts in found}
    if not len(result) == len(found) == data.count("msgctxt"):
        raise ValueError(f"Malformed or repeated entry: {locale}")
    return result


def placeholders(text):
    return sorted(re.findall(r"\{[^{}]*\}", text))


class TestLanguage(unittest.TestCase):
    def test_every_language_is_complete(self):
        folders = {path.name.rsplit(".", 1)[-1] for path in LANGUAGES.iterdir()}
        self.assertEqual(folders, LOCALES)
        english = entries("en_gb")
        for locale in sorted(LOCALES):
            texts = entries(locale)
            self.assertEqual(set(texts), set(english), locale)
            for key, (limit, source, translation) in texts.items():
                with self.subTest(locale=locale, key=key):
                    self.assertEqual((limit, source), english[key][:2])
                    # Kodi shows the source of an empty English text.
                    if locale != "en_gb":
                        self.assertTrue(translation.strip())
                    shown = translation or source
                    self.assertLessEqual(len(shown), limit)
                    self.assertEqual(placeholders(shown), placeholders(source))

    def test_every_used_text_exists(self):
        settings = ElementTree.parse(ADDON / "resources/settings.xml")
        used = {
            int(value)
            for item in settings.iter()
            for name, value in item.items()
            if name in ("label", "help")
        }
        used |= set(status.TEXTS.values())
        self.assertLessEqual(used, set(entries("en_gb")))

    def test_every_text_name_in_code_exists(self):
        for path in sorted(ADDON.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text("utf-8"))):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "text"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "status"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                ):
                    self.assertIn(node.args[0].value, status.TEXTS, path.name)


if __name__ == "__main__":
    unittest.main()
