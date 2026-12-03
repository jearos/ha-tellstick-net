"""Every translation has the same keys and placeholders as strings.json."""

import json
import re
import unittest
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent.parent / "custom_components" / "tellstick_local"
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def flatten(tree, prefix=""):
    for key, value in tree.items():
        if isinstance(value, dict):
            yield from flatten(value, f"{prefix}{key}.")
        else:
            yield f"{prefix}{key}", value


def load(path):
    return dict(flatten(json.loads(path.read_text(encoding="utf-8"))))


class TranslationTests(unittest.TestCase):
    def test_translations_match_strings(self):
        source = load(PKG_DIR / "strings.json")
        for path in sorted((PKG_DIR / "translations").glob("*.json")):
            with self.subTest(path.name):
                strings = load(path)
                self.assertEqual(sorted(strings), sorted(source))
                for key, text in strings.items():
                    self.assertEqual(
                        set(PLACEHOLDER.findall(text)),
                        set(PLACEHOLDER.findall(source[key])),
                        key,
                    )


if __name__ == "__main__":
    unittest.main()
