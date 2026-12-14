"""Tests for release-notes excerpting (tools/clip_common.release_whats_new)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from clip_common import release_whats_new

SAMPLE = """## ClipVault v9.9.9 (beta)

Beta release — intro line here.

**What's new:**
- **Dense second pass** for long clips.
- See [the docs](https://example.com/docs) for details.

**Installing this beta:** download manually.

**Requirements:** Windows 10/11
"""


class TestReleaseWhatsNew(unittest.TestCase):
    def test_picks_bullets_under_whats_new_heading(self):
        out = release_whats_new(SAMPLE)
        self.assertIn("- Dense second pass for long clips.", out)
        self.assertNotIn("**", out)
        self.assertNotIn("Installing", out)
        self.assertNotIn("Requirements", out)

    def test_links_reduced_to_link_text(self):
        out = release_whats_new(SAMPLE)
        self.assertIn("- See the docs for details.", out)
        self.assertNotIn("example.com", out)

    def test_falls_back_to_first_bullet_list(self):
        body = "Intro paragraph.\n\n- First thing\n- Second thing\n\nTrailing text."
        out = release_whats_new(body)
        self.assertEqual(out, "- First thing\n- Second thing")

    def test_fallback_summary_lines_without_bullets(self):
        body = "# Title\n\nFirst sentence here.\nSecond sentence.\n\n**Requirements:** stuff"
        out = release_whats_new(body)
        self.assertEqual(out, "First sentence here. Second sentence.")

    def test_respects_limit(self):
        body = "**What's new:**\n" + "\n".join(f"- bullet number {i} with some text" for i in range(50))
        out = release_whats_new(body, limit=120)
        self.assertLessEqual(len(out), 121)
        self.assertTrue(out.endswith("…"))

    def test_empty_body(self):
        self.assertEqual(release_whats_new(""), "")
        self.assertEqual(release_whats_new(None), "")


if __name__ == "__main__":
    unittest.main()
