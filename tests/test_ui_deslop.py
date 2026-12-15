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

    def test_native_select_popup_is_dark(self):
        # color-scheme:dark on :root makes the native options popup (the
        # top-bar sort <select> and the review-panel <select>s) render
        # dark instead of the default light popup; the explicit option
        # rule covers browsers that take option colors from CSS. The
        # closed sort select styling is unchanged.
        root_rule = self.text.split(":root{", 1)[1].split("}", 1)[0]
        self.assertIn("color-scheme:dark", root_rule)
        self.assertIn("option{background:var(--panel2);color:var(--txt)}", self.text)
        self.assertIn("#sort{background:rgba(255,255,255,.04);color:var(--txt);", self.text)

    def test_tabular_nums_on_dynamic_counts(self):
        self.assertIn("#viscount{color:var(--dim);font-size:13px;margin-left:auto;font-variant-numeric:tabular-nums}", self.text)


    def test_font_files_ship_and_old_fonts_removed(self):
        fdir = BUILD.parent.parent / "assets" / "fonts"
        for name in ("manrope-400.woff2", "manrope-600.woff2", "manrope-800.woff2",
                     "sora-700.woff2", "jetbrainsmono-400.woff2", "jetbrainsmono-600.woff2"):
            f = fdir / name
            self.assertTrue(f.is_file() and f.stat().st_size > 3000, name)
        for name in ("inter-400.woff2", "spacegrotesk-700.woff2", "orbitron-700.woff2"):
            self.assertFalse((fdir / name).exists(), name)


if __name__ == "__main__":
    unittest.main()
