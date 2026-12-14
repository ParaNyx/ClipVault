"""Tests for diff-audit follow-up fixes (Host check, restore containment, redirects)."""
import json
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import apply_review
import serve_index
import share


class TestValidHostHeader(unittest.TestCase):
    def test_loopback_hosts_accepted(self):
        for host in ("127.0.0.1:8765", "localhost:8765", "[::1]:8765", "127.0.0.1"):
            self.assertTrue(serve_index.valid_host_header({"Host": host}, 8765), host)

    def test_rebinding_and_wrong_port_rejected(self):
        for host in ("evil.example:8765", "127.0.0.1:9999", "localhost:9999", ""):
            self.assertFalse(serve_index.valid_host_header({"Host": host}, 8765), host)
        self.assertFalse(serve_index.valid_host_header({}, 8765))


class TestRestoreRootEscape(unittest.TestCase):
    def test_restore_to_library_root_itself_refused(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            root = td / "CLIPS"
            trash = root / "_trash"
            trash.mkdir(parents=True)
            clip = trash / "clip.mp4"
            clip.write_bytes(b"x")
            lib = {"version": 1, "clips": [{
                "id": 1, "game": "DayZ", "status": "trashed", "filename": "clip.mp4",
                "rel_path": "_trash/clip.mp4", "trashed_from": "DayZ/..",
                "date": "2026-01-01 00:00:00", "duration": 10, "size": 1,
                "slug": "clip", "description": "x" * 25, "poster_pct": 35,
                "pre_trash_status": "sorted",
            }], "playlists": [], "game_colors": {}, "game_order": []}
            lib_path = td / "library.json"
            lib_path.write_text(json.dumps(lib), encoding="utf-8")
            with mock.patch.object(apply_review, "ROOT", root), \
                 mock.patch.object(apply_review, "TRASH_DIR", trash), \
                 mock.patch.object(apply_review, "LIB", lib_path):
                results = apply_review.apply_decisions_list(
                    [{"action": "restore", "id": 1}], rebuild=False)
            self.assertFalse(results[0]["ok"])
            self.assertIn("escapes library", results[0]["message"])
            self.assertTrue(clip.is_file())


class TestCatboxRedirectAllowlist(unittest.TestCase):
    def test_redirect_to_catbox_allowed_other_blocked(self):
        handler = share._CatboxRedirectHandler()
        req = urllib.request.Request("https://catbox.moe/old.mp4")
        ok = handler.redirect_request(req, None, 302, "Found", {}, "https://files.catbox.moe/new.mp4")
        self.assertIsNotNone(ok)
        self.assertEqual(ok.full_url, "https://files.catbox.moe/new.mp4")
        blocked = handler.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1:8765/api/review")
        self.assertIsNone(blocked)


if __name__ == "__main__":
    unittest.main()
