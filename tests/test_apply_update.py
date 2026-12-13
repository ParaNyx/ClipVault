"""Tests for tools/apply_update.py (safe extract + preserving copy)."""
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import apply_update
from clip_common import parse_sha256sums, safe_github_url


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestSafeExtract(unittest.TestCase):
    def test_extracts_good_zip(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            z = td / "good.zip"
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("tools/new.py", "x = 1\n")
                zf.writestr("assets/a.txt", "hi")
            dest = td / "out"
            apply_update.safe_extract_zip(z, dest)
            self.assertEqual((dest / "tools/new.py").read_text(), "x = 1\n")
            self.assertEqual((dest / "assets/a.txt").read_text(), "hi")

    def test_zip_slip_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            z = td / "evil.zip"
            with zipfile.ZipFile(z, "w") as zf:
                zf.writestr("../evil.txt", "pwned")
            with self.assertRaises(ValueError):
                apply_update.safe_extract_zip(z, td / "out")
            self.assertFalse((td / "evil.txt").exists())


class TestCopyUpdate(unittest.TestCase):
    def test_preserves_personal_files_and_backs_up(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            repo, staged, backup = td / "repo", td / "staged", td / "backup"
            write(repo / "library.json", '{"personal": true}')
            write(repo / "index.html", "old page")
            write(repo / "tools/a.py", "old code")
            write(repo / "tools/runs/run.log", "old log")
            write(staged / "library.json", '{"version": 1, "clips": []}')
            write(staged / "index.html", "new page")
            write(staged / "tools/a.py", "new code")
            write(staged / "tools/b.py", "brand new")
            write(staged / "assets/new.txt", "asset")
            copied = apply_update.copy_update(staged, repo, backup)
            # personal + generated files untouched
            self.assertEqual((repo / "library.json").read_text(), '{"personal": true}')
            self.assertEqual((repo / "index.html").read_text(), "old page")
            # updated + new files copied
            self.assertEqual((repo / "tools/a.py").read_text(), "new code")
            self.assertEqual((repo / "tools/b.py").read_text(), "brand new")
            self.assertEqual((repo / "assets/new.txt").read_text(), "asset")
            # overwritten file backed up with old contents
            self.assertEqual((backup / "tools/a.py").read_text(), "old code")
            self.assertIn("tools/a.py", copied)
            self.assertNotIn("library.json", copied)


class TestChecksumAndUrlHelpers(unittest.TestCase):
    def test_parse_sha256sums(self):
        text = (
            "abc123  ClipVault-v1.2.0.zip\n"
            + "def456 *SHA256SUMS.txt\n"
            + "garbage line\n"
            + ("e" * 64)
            + "  ClipVault-v1.2.0.zip\n"
        )
        parsed = parse_sha256sums(text)
        self.assertEqual(parsed["ClipVault-v1.2.0.zip"], "e" * 64)
        self.assertNotIn("garbage line", parsed)

    def test_safe_github_url(self):
        good = "https://github.com/ParaNyx/ClipVault/releases/download/v1.2.0/ClipVault-v1.2.0.zip"
        self.assertEqual(safe_github_url(good), good)
        self.assertIsNone(safe_github_url("http://github.com/ParaNyx/ClipVault/x.zip"))
        self.assertIsNone(safe_github_url("https://evil.example/ClipVault-v1.2.0.zip"))
        self.assertIsNone(safe_github_url(None))
        self.assertIsNone(safe_github_url("https://github.com/other/repo/releases/download/x.zip", "https://github.com/ParaNyx/ClipVault/releases/"))


class TestMainEntryAndRollbackHelpers(unittest.TestCase):
    def test_main_missing_staged_returns_1_without_crashing(self):
        # Regression: main() once referenced Path(backup) before assignment
        # (UnboundLocalError) — the detached updater died instantly.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            rc = apply_update.main([
                "--repo", str(td / "repo"),
                "--staged", str(td / "missing-staged"),
                "--backup", str(td / "backup"),
                "--port", "8799",
                "--expected", "9.9.9",
                "--no-open",
            ])
            self.assertEqual(rc, 1)

    def test_remove_new_files_only_removes_unbacked_files(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            repo, backup = td / "repo", td / "backup"
            write(repo / "tools/old.py", "restored")
            write(repo / "tools/new.py", "added by bad update")
            write(backup / "tools/old.py", "restored")
            removed = apply_update.remove_new_files(
                ["tools/old.py", "tools/new.py"], backup, repo)
            self.assertEqual(removed, 1)
            self.assertTrue((repo / "tools/old.py").is_file())
            self.assertFalse((repo / "tools/new.py").is_file())


class TestInvalidateIndex(unittest.TestCase):
    def test_removes_generated_index_only(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "index.html").write_text("stale", encoding="utf-8")
            (repo / "library.json").write_text("keep", encoding="utf-8")
            self.assertTrue(apply_update.invalidate_generated_index(repo))
            self.assertFalse((repo / "index.html").exists())
            self.assertTrue((repo / "library.json").exists())
            self.assertFalse(apply_update.invalidate_generated_index(repo))


class TestInboxStatus(unittest.TestCase):
    def test_reports_opencode_availability(self):
        import serve_index
        status = serve_index.inbox_status()
        self.assertIn("opencode_available", status)
        self.assertIsInstance(status["opencode_available"], bool)


if __name__ == "__main__":
    unittest.main()
