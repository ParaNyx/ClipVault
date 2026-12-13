"""Version surfaces must stay in sync with clip_common.VERSION.

Anything that mentions the current version — the README changelog's top
entry, the bug-report template example, and SECURITY.md's supported
series — must match VERSION, so a version bump that forgets a docs
update fails CI instead of shipping stale text.
"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from clip_common import VERSION


def _read(rel):
    return (ROOT / rel).read_text(encoding="utf-8")


class TestVersionConsistency(unittest.TestCase):
    def test_version_format(self):
        self.assertRegex(VERSION, r"^\d+\.\d+\.\d+$")

    def test_changelog_top_matches_version(self):
        m = re.search(r"^- \*\*v(\d+\.\d+\.\d+)\*\*", _read("README.md"), re.M)
        self.assertIsNotNone(m, "README changelog has no version entry")
        self.assertEqual(m.group(1), VERSION)

    def test_bug_template_example_matches_version(self):
        m = re.search(r"e\.g\. v(\d+\.\d+\.\d+)", _read(".github/ISSUE_TEMPLATE/bug_report.md"))
        self.assertIsNotNone(m, "bug template has no version example")
        self.assertEqual(m.group(1), VERSION)

    def test_security_supported_series_matches_version(self):
        major, minor, _patch = VERSION.split(".")
        self.assertIn(f"({major}.{minor}.x)", _read("SECURITY.md"))


if __name__ == "__main__":
    unittest.main()
