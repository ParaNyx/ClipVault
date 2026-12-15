"""Tests for release-notes excerpting (tools/clip_common.release_whats_new)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from clip_common import group_release_notes, release_whats_new

BUILD = Path(__file__).resolve().parent.parent / "tools" / "build_index.py"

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


def _rel(tag, note, **kw):
    rel = {"tag_name": tag, "body": f"**What's new:**\n- {note}\n"}
    rel.update(kw)
    return rel


class TestGroupReleaseNotes(unittest.TestCase):
    def test_groups_intervening_versions_ascending(self):
        releases = [_rel("v1.4.0", "newest thing"), _rel("v1.3.7", "middle thing"),
                    _rel("v1.3.6", "oldest thing")]
        groups = group_release_notes(releases, "1.3.5", "1.4.0")
        self.assertEqual([g["version"] for g in groups], ["1.3.6", "1.3.7", "1.4.0"])
        self.assertEqual(groups[0]["notes"], "- oldest thing")
        self.assertIn("middle", groups[1]["notes"])

    def test_excludes_current_older_prerelease_draft_and_above_latest(self):
        releases = [_rel("v1.5.0", "future"), _rel("v1.4.0", "stable latest"),
                    _rel("v1.3.9", "beta", prerelease=True), _rel("v1.3.8", "draft", draft=True),
                    _rel("v1.3.5", "same as current"), _rel("v1.3.4", "older")]
        groups = group_release_notes(releases, "1.3.5", "1.4.0")
        self.assertEqual([g["version"] for g in groups], ["1.4.0"])

    def test_skips_empty_notes_duplicates_and_garbage(self):
        releases = [_rel("v1.4.0", "real"), _rel("v1.4.0", "duplicate"),
                    {"tag_name": "nightly", "body": "- junk"}, {"tag_name": "v1.3.9", "body": ""},
                    "not-a-dict", None]
        groups = group_release_notes(releases, "1.3.5", "1.4.0")
        self.assertEqual(groups, [{"version": "1.4.0", "notes": "- real"}])

    def test_empty_input(self):
        self.assertEqual(group_release_notes([], "1.3.5", "1.4.0"), [])
        self.assertEqual(group_release_notes(None, "1.3.5", "1.4.0"), [])

    def test_numeric_version_order_and_latest_cap(self):
        releases = [_rel(f"v1.0.{i}", f"note {i}") for i in range(20)]
        groups = group_release_notes(releases, "0.9.0", "1.0.19")
        self.assertEqual(len(groups), 15)
        self.assertEqual(groups[0]["version"], "1.0.5")
        self.assertEqual(groups[-1]["version"], "1.0.19")


class TestUpdatePillGroupingUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = BUILD.read_text(encoding="utf-8")

    def test_pill_renders_grouped_sections_as_text_only(self):
        self.assertIn("whats_new_groups", self.text)
        self.assertIn("update-group-title", self.text)
        self.assertIn("groups.length>1", self.text)
        # Notes are rendered via textContent/createElement, never innerHTML.
        pill = self.text.split("function showUpdatePill", 1)[1].split("function pollForServerRestart", 1)[0]
        self.assertNotIn("innerHTML", pill)


if __name__ == "__main__":
    unittest.main()
