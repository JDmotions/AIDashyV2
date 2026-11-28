"""Parity tests for the i18n dictionaries in the repo root (i18n/de.json and i18n/en.json).

Both files must expose exactly the same key set, and every {placeholder} in a de value must appear
with the same name in the matching en value (the UI formats both languages with the same template).
"""
import json
import os
import re
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLACEHOLDER = re.compile(r"\{[^{}]*\}")


def load(name):
    path = os.path.join(REPO, "i18n", name)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


DE = load("de.json")
EN = load("en.json")


class I18nParityTests(unittest.TestCase):
    def test_both_files_are_objects(self):
        self.assertIsInstance(DE, dict)
        self.assertIsInstance(EN, dict)

    def test_same_key_set(self):
        only_de = sorted(set(DE) - set(EN))
        only_en = sorted(set(EN) - set(DE))
        self.assertFalse(only_de, f"keys only in de.json: {only_de}")
        self.assertFalse(only_en, f"keys only in en.json: {only_en}")

    def test_same_placeholders(self):
        bad = []
        for key in sorted(set(DE) & set(EN)):
            a = set(PLACEHOLDER.findall(str(DE[key])))
            b = set(PLACEHOLDER.findall(str(EN[key])))
            if a != b:
                bad.append((key, sorted(a), sorted(b)))
        self.assertFalse(bad, f"placeholder mismatch: {bad[:10]}")

    def test_no_empty_values(self):
        empty = sorted(k for k in DE if str(DE[k]).strip() == "")
        self.assertFalse(empty, f"empty de values: {empty[:10]}")


if __name__ == "__main__":
    unittest.main()
