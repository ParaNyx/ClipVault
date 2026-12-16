"""Version surfaces must stay in sync with clip_common.VERSION.

Anything that mentions the current version — the README changelog's top
entry, the bug-report template example, and SECURITY.md's supported
series — must match VERSION, so a version bump that forgets a docs
update fails CI instead of shipping stale text. The README changelog
shows the latest five versions above its "Older releases" fold, plus
v1.4.0 grandfathered visible after them; a bump must push entries down
into that fold rather than grow the visible list.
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
        text = _read("README.md")
        m = re.search(r"^- \*\*v(\d+\.\d+\.\d+)\*\*", text, re.M)
        self.assertIsNotNone(m, "README changelog has no version entry")
        self.assertEqual(m.group(1), VERSION)
        # Exactly six entries sit above the "Older releases" fold: the
        # latest five versions, plus v1.4.0 pinned visible after them.
        # v1.4.0 is grandfathered visible by owner decision (the big
        # redesign stable), and the fold should start at v1.3.9 until
        # that decision changes -- so a bump pushes entries down into
        # the fold instead of growing the visible list. Scope the fold
        # split to the "What's new" section (the README has other
        # <details> blocks earlier in the file).
        whats_new = text.split("## What's new", 1)[1]
        visible, fold = whats_new.split("<details>", 1)
        fold = fold.split("</details>", 1)[0]
        visible_versions = re.findall(r"^- \*\*v(\d+\.\d+\.\d+)\*\*", visible, re.M)
        fold_versions = re.findall(r"^- \*\*v(\d+\.\d+\.\d+)\*\*", fold, re.M)
        self.assertEqual(len(visible_versions), 6,
                         f"expected exactly 6 visible changelog entries, got {visible_versions}")
        self.assertEqual(visible_versions[0], VERSION)
        self.assertEqual(visible_versions[-1], "1.4.0",
                         "last visible changelog entry must be grandfathered v1.4.0")
        self.assertTrue(fold_versions, "Older releases fold has no version entry")
        self.assertEqual(fold_versions[0], "1.3.9",
                         "first entry inside the Older releases fold must be v1.3.9")

    def test_bug_template_example_matches_version(self):
        m = re.search(r"e\.g\. v(\d+\.\d+\.\d+)", _read(".github/ISSUE_TEMPLATE/bug_report.md"))
        self.assertIsNotNone(m, "bug template has no version example")
        self.assertEqual(m.group(1), VERSION)

    def test_security_supported_series_matches_version(self):
        major, minor, _patch = VERSION.split(".")
        self.assertIn(f"({major}.{minor}.x)", _read("SECURITY.md"))


if __name__ == "__main__":
    unittest.main()
