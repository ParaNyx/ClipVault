"""Guard tests for the ui-deslop cleanup (tools/build_index.py template)."""
import unittest
from pathlib import Path

BUILD = Path(__file__).resolve().parent.parent / "tools" / "build_index.py"


class TestUiDeslop(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = BUILD.read_text(encoding="utf-8")

    def test_no_emoji_icons(self):
        for ch in ("🗑", "🔗", "☁", "🪵"):
            self.assertNotIn(ch, self.text)

    def test_no_custom_cursor_or_nyan(self):
        self.assertNotIn("cursor:url", self.text)
        self.assertNotIn("nyan-cat", self.text)

    def test_no_ambient_animation_loops(self):
        self.assertNotIn("auradrift", self.text)
        self.assertNotIn("titleshift", self.text)
        self.assertNotIn("requestAnimationFrame", self.text)

    def test_no_per_card_backdrop_blur(self):
        card_rule = self.text.split(".card{", 1)[1].split("}", 1)[0]
        self.assertNotIn("backdrop-filter", card_rule)

    def test_no_dead_css_classes(self):
        for sel in (".toolbar{", ".stats{", ".chip{", ".sub{"):
            self.assertNotIn(sel, self.text)

    def test_no_decorative_section_counter(self):
        self.assertNotIn("counter-reset:sec", self.text)
        self.assertNotIn("decimal-leading-zero", self.text)

    def test_footer_shortened_and_log_path_fixed(self):
        self.assertNotIn("Sort-New-Clips.cmd in the ClipVault root remains", self.text)
        self.assertNotIn("_tools/runs/", self.text)
        self.assertIn("tools/runs/website-sort-", self.text)

    def test_tabular_nums_on_dynamic_counts(self):
        self.assertIn("#viscount{color:var(--dim);font-size:13px;margin-left:auto;font-variant-numeric:tabular-nums}", self.text)


if __name__ == "__main__":
    unittest.main()
