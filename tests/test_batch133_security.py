"""Tests for the 1.3.3 security-hardening batch helpers."""
import json
import sys
import tempfile
import unittest
import zipfile
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import apply_update
import build_index
import serve_index
import share
from clip_common import atomic_write_json, contained_path


class TestSessionToken(unittest.TestCase):
    def test_valid_token_accepted(self):
        headers = {"X-ClipVault-Token": "tok123"}
        self.assertTrue(serve_index.session_token_ok(headers, token="tok123"))

    def test_missing_and_wrong_tokens_rejected(self):
        self.assertFalse(serve_index.session_token_ok({}, token="tok123"))
        self.assertFalse(serve_index.session_token_ok({"X-ClipVault-Token": "nope"}, token="tok123"))
        self.assertFalse(serve_index.session_token_ok(None, token="tok123"))


class TestContainedPath(unittest.TestCase):
    def test_inside_path_resolves(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(contained_path(root, "a/b.mp4"), (root / "a/b.mp4").resolve())

    def test_parent_escape_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            self.assertIsNone(contained_path(root, "../secret.txt"))

    def test_absolute_outside_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "lib"
            root.mkdir()
            outside = Path(td) / "outside.txt"
            self.assertIsNone(contained_path(root, str(outside)))

    def test_none_rel_rejected(self):
        self.assertIsNone(contained_path(".", None))


class TestAtomicWriteJson(unittest.TestCase):
    def test_writes_and_replaces_without_temp_leftovers(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "library.json"
            atomic_write_json(p, {"clips": [1]})
            atomic_write_json(p, {"clips": [1, 2]})
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"clips": [1, 2]})
            leftovers = [x.name for x in Path(td).iterdir() if x.name != "library.json"]
            self.assertEqual(leftovers, [])


class TestJsonForHtml(unittest.TestCase):
    def test_script_breakout_escaped(self):
        out = build_index.json_for_html({"name": "</script><b>x</b>"})
        self.assertNotIn("</script>", out)
        self.assertIn(chr(92) + "u003c", out)
        # Still valid JSON for the page's JS to parse.
        self.assertEqual(json.loads(out), {"name": "</script><b>x</b>"})


class TestCsvSafe(unittest.TestCase):
    def test_formula_prefixes_neutralised(self):
        for bad in ("=cmd", "+cmd", "-cmd", "@cmd"):
            self.assertTrue(build_index.csv_safe(bad).startswith("'"), bad)

    def test_normal_values_unchanged(self):
        self.assertEqual(build_index.csv_safe("DayZ clip"), "DayZ clip")
        self.assertEqual(build_index.csv_safe(42), "42")
        self.assertEqual(build_index.csv_safe(None), "")


class TestCatboxUrl(unittest.TestCase):
    def test_allowed_hosts(self):
        self.assertTrue(share.is_catbox_url("https://catbox.moe/abc.mp4"))
        self.assertTrue(share.is_catbox_url("https://files.catbox.moe/x.mp4"))

    def test_rejected_urls(self):
        self.assertFalse(share.is_catbox_url("http://catbox.moe/x.mp4"))
        self.assertFalse(share.is_catbox_url("https://evil.example/x.mp4"))
        self.assertFalse(share.is_catbox_url("https://catbox.moe.evil.example/x.mp4"))
        self.assertFalse(share.is_catbox_url(""))


class TestUpdaterHardening(unittest.TestCase):
    def test_exclusions_are_case_insensitive(self):
        self.assertTrue(apply_update._is_excluded(Path("LIBRARY.JSON")))
        self.assertTrue(apply_update._is_excluded(Path("Library.Json")))
        self.assertTrue(apply_update._is_excluded(Path("INDEX.HTML")))
        self.assertFalse(apply_update._is_excluded(Path("tools/serve_index.py")))

    def test_zip_entry_cap(self):
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "many.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                for i in range(3):
                    zf.writestr(f"f{i}.txt", "x")
            with mock.patch.object(apply_update, "MAX_ZIP_ENTRIES", 2):
                with self.assertRaises(ValueError):
                    apply_update.safe_extract_zip(zpath, Path(td) / "out")

    def test_zip_file_size_cap(self):
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "big.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("big.txt", "x" * 100)
            with mock.patch.object(apply_update, "MAX_ZIP_FILE_BYTES", 10):
                with self.assertRaises(ValueError):
                    apply_update.safe_extract_zip(zpath, Path(td) / "out")


if __name__ == "__main__":
    unittest.main()
