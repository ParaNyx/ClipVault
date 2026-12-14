"""Tests for the description guardrail (tools/clip_common.py)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from clip_common import description_ok


class TestDescriptionOk(unittest.TestCase):
    def test_empty_and_missing_rejected(self):
        self.assertFalse(description_ok(""))
        self.assertFalse(description_ok(None))

    def test_too_short_rejected(self):
        self.assertFalse(description_ok("Too short."))
        self.assertFalse(description_ok("a" * 19))

    def test_normal_description_accepted(self):
        self.assertTrue(description_ok(
            "Player crosses open ground toward a compound as shots ring out nearby."))

    def test_exactly_35_words_accepted(self):
        desc = " ".join(["word"] * 35)
        self.assertTrue(description_ok(desc))

    def test_36_words_rejected(self):
        desc = " ".join(["word"] * 36)
        self.assertFalse(description_ok(desc))


if __name__ == "__main__":
    unittest.main()
