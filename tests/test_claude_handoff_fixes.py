"""Regression tests for the Claude-handoff easy-fix batch (Scope B).

Covers H2 (placeholder substitution XSS + reserved game names), M1
(duplicates must register), M2 (review batch pre-validation), M3
(decisions pre-validation), M5 (share lock granularity), H5 guard half +
M4 playlist-cleanup half (auto-purge), and L1-L8. Adapted from the
repro-143/B evidence drivers.
"""
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import contextlib
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import apply_decisions  # noqa: E402
import apply_review  # noqa: E402
import build_index  # noqa: E402
import clip_common  # noqa: E402
import serve_index  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def rec(rid, game="DayZ", status="sorted", filename="one.mp4", rel_path="DayZ/one.mp4",
        date="2026-12-01 10:00:00", duration=12, size=10, slug="one-clip",
        description="A perfectly ordinary test clip description here.",
        poster_pct=35, fingerprint=None, **extra):
    r = {"id": rid, "game": game, "status": status, "filename": filename,
         "rel_path": rel_path, "date": date, "duration": duration, "size": size,
         "slug": slug, "description": description, "poster_pct": poster_pct,
         "fingerprint": fingerprint if fingerprint is not None else f"{size}:{round(duration)}",
         "source": "handoff-test"}
    r.update(extra)
    return r


def lib_dict(clips, playlists=None):
    return {"version": 1, "clips": clips, "playlists": playlists or [],
            "game_colors": {}, "game_order": []}


class _AttrCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []  # (tag, dict(attrs)) attribute names are lowercased by parser

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    handle_startendtag = handle_starttag


def _parse_attrs(html_text):
    p = _AttrCollector()
    p.feed(html_text)
    return p.tags


class BuildSandbox:
    """Run build_index.main() against a throwaway project/library layout."""

    def __init__(self, test):
        self.td = Path(tempfile.mkdtemp(prefix="cv-handoff-build-"))
        test.addCleanup(shutil.rmtree, self.td, True)
        self.proj = self.td / "proj"
        self.lib_root = self.td / "CLIPS"
        (self.proj / "tools").mkdir(parents=True)
        self.lib_root.mkdir(parents=True)
        self.thumbs = self.proj / "thumbs"
        self.thumbs.mkdir()
        self.lib_path = self.proj / "library.json"

    def write_lib(self, lib, bom=False):
        if bom:
            self.lib_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(lib).encode("utf-8"))
        else:
            self.lib_path.write_text(json.dumps(lib), encoding="utf-8")

    def run_main(self, argv=("--no-posters",)):
        patches = [
            mock.patch.object(build_index, "LIB", self.lib_path),
            mock.patch.object(build_index, "PROJECT", self.proj),
            mock.patch.object(build_index, "ROOT", self.lib_root),
            mock.patch.object(build_index, "TRASH_DIR", self.lib_root / "_trash"),
            mock.patch.object(build_index, "THUMBS", self.thumbs),
            mock.patch.object(sys, "argv", ["build_index.py", *argv]),
        ]
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with redirect_stdout(out):
                rc = build_index.main()
        html = ""
        idx = self.proj / "index.html"
        if idx.is_file():
            html = idx.read_text(encoding="utf-8")
        return rc, out.getvalue(), html


# ------------------------------------------------------------------- H2
class TestH2PlaceholderXss(unittest.TestCase):
    def test_valid_game_name_reserves_placeholder_shape(self):
        for bad in ("__PLAYLISTDATA__", "__FOO__", "__SECTIONS__", "__x__"):
            self.assertFalse(clip_common.valid_game_name(bad), bad)
        for good in ("DayZ", "Escape from Tarkov", "Rob Run"):
            self.assertTrue(clip_common.valid_game_name(good), good)

    def test_placeholder_game_and_crafted_playlist_render_inert(self):
        sb = BuildSandbox(self)
        (sb.lib_root / "DayZ").mkdir(parents=True)
        (sb.lib_root / "DayZ" / "one.mp4").write_bytes(b"one-clip")
        payload = "x autofocus onfocus=window.pwned=SESSION_TOKEN y"
        sb.write_lib(lib_dict(
            [rec(1, game="__PLAYLISTDATA__", filename="one.mp4", rel_path="DayZ/one.mp4")],
            playlists=[{"id": "pl-1", "name": payload, "kind": "custom",
                        "clip_ids": [1], "color": None, "created": "2026-12-01T10:00:00"}]))
        rc, _out, html = sb.run_main()
        self.assertEqual(rc, 0)
        # No parsed onfocus/autofocus attribute may come from the payload.
        for tag, attrs in _parse_attrs(html):
            self.assertNotIn("onfocus", attrs, f"onfocus parsed on <{tag}> from payload")
            self.assertNotIn("autofocus", attrs, f"autofocus parsed on <{tag}> from payload")
        # The placeholder text survives only as an escaped literal value.
        self.assertIn('data-filter="__PLAYLISTDATA__"', html)
        self.assertIn('data-game="__PLAYLISTDATA__"', html)
        # Playlist JSON appears once, inside the script const, as JSON.
        self.assertIn('const PLAYLISTS_DATA=[{"id": "pl-1"', html)
        self.assertEqual(html.count('"name": "x autofocus onfocus='), 1)

    def test_normal_page_placeholders_substituted(self):
        sb = BuildSandbox(self)
        (sb.lib_root / "DayZ").mkdir(parents=True)
        (sb.lib_root / "DayZ" / "one.mp4").write_bytes(b"one-clip")
        sb.write_lib(lib_dict(
            [rec(1)],
            playlists=[{"id": "pl-1", "name": "Favourites", "kind": "custom",
                        "clip_ids": [1], "color": None, "created": "2026-12-01T10:00:00"}]))
        rc, _out, html = sb.run_main()
        self.assertEqual(rc, 0)
        self.assertIn('data-filter="DayZ"', html)
        self.assertIn('const PLAYLISTS_DATA=[{"id": "pl-1", "name": "Favourites"', html)
        for leftover in ("__PLAYLISTDATA__", "__FILTERS__", "__SECTIONS__",
                         "__PLAYLIST_BUTTONS__", "__FONTFACES__"):
            self.assertNotIn(leftover, html, leftover)
        # The session-token placeholder is left for the server to fill.
        self.assertIn("__CLIPVAULT_SESSION_TOKEN__", html)


# ------------------------------------------------------------------- L4/L5
class TestL4IncompleteRecords(unittest.TestCase):
    def test_missing_optional_defaulted_missing_identity_skipped(self):
        sb = BuildSandbox(self)
        (sb.lib_root / "DayZ").mkdir(parents=True)
        (sb.lib_root / "DayZ" / "one.mp4").write_bytes(b"one")
        (sb.lib_root / "DayZ" / "two.mp4").write_bytes(b"two")
        good = rec(1, filename="one.mp4", rel_path="DayZ/one.mp4")
        del good["description"]
        bad = rec(2, filename="two.mp4", slug="two-clip")
        del bad["rel_path"]
        sb.write_lib(lib_dict([good, bad]))
        rc, out, html = sb.run_main()
        self.assertEqual(rc, 0)
        self.assertIn("one.mp4", html)
        self.assertNotIn("two.mp4", html)
        self.assertIn("skipped 1", out.lower())
        self.assertIn("incomplete", out.lower())


class TestL5BomTolerance(unittest.TestCase):
    def test_bom_prefixed_library_builds(self):
        sb = BuildSandbox(self)
        (sb.lib_root / "DayZ").mkdir(parents=True)
        (sb.lib_root / "DayZ" / "one.mp4").write_bytes(b"one")
        sb.write_lib(lib_dict([rec(1)]), bom=True)
        rc, _out, html = sb.run_main()
        self.assertEqual(rc, 0)
        self.assertIn("one.mp4", html)

    def test_installer_writes_skeleton_without_bom(self):
        text = (REPO / "Install-ClipVault.ps1").read_text(encoding="utf-8")
        self.assertIn("[System.IO.File]::WriteAllText", text)
        self.assertIn("UTF8Encoding($false)", text)
        self.assertNotIn("Set-Content -LiteralPath $libJson -Encoding UTF8", text)


# ------------------------------------------------------------------- H5/M4
class TestPurgeExpiredTrash(unittest.TestCase):
    def _sandbox(self, clips, playlists=None):
        td = Path(tempfile.mkdtemp(prefix="cv-purge-"))
        self.addCleanup(shutil.rmtree, td, True)
        root = td / "CLIPS"
        (root / "_trash").mkdir(parents=True)
        lib_path = td / "library.json"
        lib = lib_dict(clips, playlists)
        lib_path.write_text(json.dumps(lib, indent=2), encoding="utf-8")
        return td, root, lib_path, lib

    def _expired(self):
        return (datetime.now() - timedelta(days=45)).isoformat(timespec="seconds")

    def test_missing_root_aborts_before_mutation(self):
        clips = [rec(1), rec(2, filename="two.mp4", rel_path="_trash/two.mp4",
                         status="trashed", slug="two-clip", trashed_at=self._expired())]
        playlists = [{"id": "pl-1", "name": "Send to mom", "kind": "custom",
                      "clip_ids": [2], "color": None, "created": "2026-12-01T10:00:00"}]
        _td, root, lib_path, lib = self._sandbox(clips, playlists)
        before = lib_path.read_bytes()
        missing_root = root.parent / "NOPE-not-here"
        out = io.StringIO()
        with mock.patch.object(build_index, "LIB", lib_path), \
                mock.patch.object(build_index, "ROOT", missing_root), \
                mock.patch.object(build_index, "TRASH_DIR", missing_root / "_trash"), \
                redirect_stdout(out):
            result = build_index.purge_expired_trash(json.loads(json.dumps(lib)))
        self.assertEqual(lib_path.read_bytes(), before)
        self.assertNotIn("auto-purged", out.getvalue())
        self.assertIn("skip", out.getvalue().lower())
        self.assertEqual([c["id"] for c in result["clips"]], [1, 2])

    def test_unlink_failure_keeps_record(self):
        clips = [rec(1), rec(2, filename="two.mp4", rel_path="_trash/two.mp4",
                         status="trashed", slug="two-clip", trashed_at=self._expired())]
        _td, root, lib_path, lib = self._sandbox(clips)
        (root / "_trash" / "two.mp4").write_bytes(b"trash-bytes")
        out = io.StringIO()
        with mock.patch.object(build_index, "LIB", lib_path), \
                mock.patch.object(build_index, "ROOT", root), \
                mock.patch.object(build_index, "TRASH_DIR", root / "_trash"), \
                mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")), \
                redirect_stdout(out):
            result = build_index.purge_expired_trash(json.loads(json.dumps(lib)))
        self.assertEqual([c["id"] for c in result["clips"]], [1, 2])
        self.assertTrue((root / "_trash" / "two.mp4").is_file())
        self.assertEqual([c["id"] for c in json.loads(lib_path.read_text(encoding="utf-8"))["clips"]], [1, 2])
        text = out.getvalue().lower()
        self.assertTrue("could not" in text or "kept" in text or "fail" in text, out.getvalue())

    def test_successful_purge_cleans_playlists_and_missing_file_counts(self):
        clips = [rec(1),
                 rec(2, filename="two.mp4", rel_path="_trash/two.mp4", status="trashed",
                     slug="two-clip", trashed_at=self._expired()),
                 rec(3, filename="three.mp4", rel_path="_trash/three.mp4", status="trashed",
                     slug="three-clip", trashed_at=self._expired())]
        playlists = [{"id": "pl-1", "name": "Send to mom", "kind": "custom",
                      "clip_ids": [2, 1, 3], "color": None, "created": "2026-12-01T10:00:00"}]
        _td, root, lib_path, lib = self._sandbox(clips, playlists)
        (root / "_trash" / "two.mp4").write_bytes(b"trash-bytes")  # three.mp4 intentionally absent
        out = io.StringIO()
        with mock.patch.object(build_index, "LIB", lib_path), \
                mock.patch.object(build_index, "ROOT", root), \
                mock.patch.object(build_index, "TRASH_DIR", root / "_trash"), \
                redirect_stdout(out):
            result = build_index.purge_expired_trash(json.loads(json.dumps(lib)))
        self.assertEqual([c["id"] for c in result["clips"]], [1])
        self.assertFalse((root / "_trash" / "two.mp4").exists())
        on_disk = json.loads(lib_path.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in on_disk["clips"]], [1])
        self.assertEqual(on_disk["playlists"][0]["clip_ids"], [1])
        self.assertIn("auto-purged 2", out.getvalue())


# ------------------------------------------------------------------- L6
def _find_ffmpeg():
    try:
        return clip_common.find_tool("ffmpeg")
    except Exception:
        return shutil.which("ffmpeg")


@unittest.skipUnless(_find_ffmpeg(), "ffmpeg not available")
class TestL6ThumbnailKeying(unittest.TestCase):
    def test_same_stem_different_containers_get_distinct_thumbs(self):
        sb = BuildSandbox(self)
        review = sb.lib_root / "_review"
        review.mkdir(parents=True)
        ffmpeg = _find_ffmpeg()
        for color, name in (("red", "a.mp4"), ("blue", "a.mkv")):
            r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                                "-i", f"color={color}:s=320x180:d=2:r=30",
                                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-y", str(review / name)],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])
        sb.write_lib(lib_dict([
            rec(1, status="review", filename="a.mp4", rel_path="_review/a.mp4",
                slug="a-mp4", description="Red mp4 review clip for thumb test.",
                fingerprint="1000:2", size=1000, duration=2),
            rec(2, status="review", filename="a.mkv", rel_path="_review/a.mkv",
                slug="a-mkv", description="Blue mkv review clip for thumb test.",
                fingerprint="2000:2", size=2000, duration=2),
        ]))
        # Stale thumbs from the old keying scheme must be cleaned, not kept.
        (sb.thumbs / "a.jpg").write_bytes(b"stale")
        (sb.thumbs / "99-gone.jpg").write_bytes(b"stale")
        rc, _out, html = sb.run_main(argv=())
        self.assertEqual(rc, 0)
        self.assertFalse((sb.thumbs / "a.jpg").exists())
        self.assertFalse((sb.thumbs / "99-gone.jpg").exists())

        def thumb_src_for(cid):
            m = re.search(rf'data-id="{cid}"[^>]*>.*?<img[^>]*src="([^"]+)"', html, re.S)
            return m.group(1) if m else None

        src1, src2 = thumb_src_for(1), thumb_src_for(2)
        self.assertIsNotNone(src1)
        self.assertIsNotNone(src2)
        self.assertNotEqual(src1, src2)
        p1 = sb.proj / src1.replace("thumbs/", "thumbs/")
        p2 = sb.proj / src2.replace("thumbs/", "thumbs/")
        self.assertTrue(p1.is_file(), src1)
        self.assertTrue(p2.is_file(), src2)
        try:
            from PIL import Image
        except ImportError:
            Image = None
        if Image is not None:
            def center(path):
                im = Image.open(path).convert("RGB")
                return im.getpixel((im.size[0] // 2, im.size[1] // 2))
            c1, c2 = center(p1), center(p2)
            self.assertGreater(c1[0], 100, f"clip1 thumb should be red-ish, got {c1}")
            self.assertLess(c1[2], 100, f"clip1 thumb should not be blue, got {c1}")
            self.assertGreater(c2[2], 100, f"clip2 thumb should be blue-ish, got {c2}")
            self.assertLess(c2[0], 100, f"clip2 thumb should not be red, got {c2}")


# ------------------------------------------------------------------- M2
class TestM2ReviewBatchPrevalidation(unittest.TestCase):
    def _sandbox(self, clips):
        td = Path(tempfile.mkdtemp(prefix="cv-m2-"))
        self.addCleanup(shutil.rmtree, td, True)
        root = td / "CLIPS"
        (root / "DayZ").mkdir(parents=True)
        lib_path = td / "library.json"
        lib = lib_dict(clips)
        lib_path.write_text(json.dumps(lib, indent=2), encoding="utf-8")
        patches = [
            mock.patch.object(apply_review, "ROOT", root),
            mock.patch.object(apply_review, "REVIEW_DIR", root / "_review"),
            mock.patch.object(apply_review, "TRASH_DIR", root / "_trash"),
            mock.patch.object(apply_review, "LIB", lib_path),
            mock.patch.object(apply_review, "TOOLS", td / "tools"),
            mock.patch.object(clip_common, "ROOT", root),
            mock.patch.object(clip_common, "LIBRARY", root),
            mock.patch.object(clip_common, "TOOLS", td / "tools"),
        ]
        for p in patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])
        (td / "tools").mkdir(parents=True, exist_ok=True)
        return td, root, lib_path

    def test_malformed_item_zero_moves_and_untouched_library(self):
        _td, root, lib_path = self._sandbox([rec(1)])
        (root / "DayZ" / "one.mp4").write_bytes(b"one-clip-bytes")
        before = lib_path.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            apply_review.apply_decisions_list(
                [{"action": "delete", "id": 1}, "junk"], rebuild=False)
        self.assertTrue((root / "DayZ" / "one.mp4").is_file())
        self.assertFalse((root / "_trash" / "one.mp4").exists())
        self.assertEqual(lib_path.read_text(encoding="utf-8"), before)

    def test_bad_action_shape_zero_moves(self):
        _td, root, _lp = self._sandbox([rec(1)])
        (root / "DayZ" / "one.mp4").write_bytes(b"one-clip-bytes")
        with self.assertRaises(ValueError):
            apply_review.apply_decisions_list(
                [{"action": "delete", "id": 1}, {"action": 42, "id": 1}], rebuild=False)
        self.assertTrue((root / "DayZ" / "one.mp4").is_file())

    def test_completed_mutations_persisted_even_if_batch_aborts(self):
        _td, root, lib_path = self._sandbox([
            rec(1), rec(2, filename="two.mp4", rel_path="DayZ/two.mp4", slug="two-clip")])
        (root / "DayZ" / "one.mp4").write_bytes(b"one")
        (root / "DayZ" / "two.mp4").write_bytes(b"two")
        real_move = apply_review.move_file
        calls = {"n": 0}

        def flaky(src, dest):
            calls["n"] += 1
            if calls["n"] == 2:
                raise KeyboardInterrupt()
            return real_move(src, dest)

        with mock.patch.object(apply_review, "move_file", flaky):
            with self.assertRaises(KeyboardInterrupt):
                apply_review.apply_decisions_list(
                    [{"action": "delete", "id": 1}, {"action": "delete", "id": 2}],
                    rebuild=False)
        on_disk = {c["id"]: c for c in json.loads(lib_path.read_text(encoding="utf-8"))["clips"]}
        self.assertEqual(on_disk[1]["status"], "trashed")
        self.assertEqual(on_disk[1]["rel_path"], "_trash/one.mp4")
        self.assertEqual(on_disk[2]["status"], "sorted")


# ------------------------------------------------------------------- M1/M3
class DecisionsSandbox:
    def __init__(self, test):
        self.td = Path(tempfile.mkdtemp(prefix="cv-dec-"))
        test.addCleanup(shutil.rmtree, self.td, True)
        self.root = self.td / "CLIPS"
        self.inbox = self.root / "_inbox"
        self.inbox.mkdir(parents=True)
        self.proj = self.td / "proj"
        (self.proj / "tools").mkdir(parents=True)
        self.lib_path = self.proj / "library.json"
        self.work = self.td / "work"
        self.work.mkdir()
        patches = [
            mock.patch.object(apply_decisions, "ROOT", self.root),
            mock.patch.object(apply_decisions, "LIBRARY", self.root),
            mock.patch.object(apply_decisions, "LIB", self.lib_path),
            mock.patch.object(apply_decisions, "INBOX", self.inbox),
            mock.patch.object(apply_decisions, "REVIEW_DIR", self.root / "_review"),
            mock.patch.object(apply_decisions, "TOOLS", self.td / "tools"),
            mock.patch.object(clip_common, "ROOT", self.root),
            mock.patch.object(clip_common, "LIBRARY", self.root),
            mock.patch.object(clip_common, "TOOLS", self.td / "tools"),
        ]
        for p in patches:
            p.start()
        test.addCleanup(lambda: [p.stop() for p in reversed(patches)])

    def write_lib(self, clips, playlists=None):
        self.lib_path.write_text(json.dumps(lib_dict(clips, playlists), indent=2), encoding="utf-8")

    def read_lib(self):
        return json.loads(self.lib_path.read_text(encoding="utf-8"))

    def run(self, meta, decisions):
        (self.work / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (self.work / "decisions.json").write_text(
            json.dumps({"decisions": decisions}), encoding="utf-8")
        out = io.StringIO()
        with mock.patch.object(sys, "argv",
                               ["apply_decisions.py", "--workdir", str(self.work), "--no-index"]), \
                redirect_stdout(out):
            rc = apply_decisions.main()
        return rc, out.getvalue()


def _meta(sb, temp_id, name, size, duration):
    return {"temp_id": temp_id, "path": str(sb.inbox / name), "size": size,
            "duration": duration, "created": "2026-12-01T10:00:00",
            "mtime": "2026-12-01T10:00:00"}


class TestM3DecisionsPrevalidation(unittest.TestCase):
    def test_bad_slug_type_second_clip_zero_moves(self):
        sb = DecisionsSandbox(self)
        (sb.inbox / "first.mp4").write_bytes(b"first")
        (sb.inbox / "second.mp4").write_bytes(b"second")
        sb.write_lib([])
        before = sb.lib_path.read_bytes()
        rc, out = sb.run(
            [_meta(sb, "c001", "first.mp4", 111, 20), _meta(sb, "c002", "second.mp4", 222, 30)],
            [{"temp_id": "c001", "game": "DayZ", "confidence": "high", "slug": "first-clip",
              "description": "The first clip is a perfectly valid sorted clip.", "poster_pct": 35},
             {"temp_id": "c002", "game": "DayZ", "confidence": "high", "slug": 123,
              "description": "The second clip has a numeric slug field here.", "poster_pct": 35}])
        self.assertEqual(rc, 2)
        self.assertIn("HARD ERRORS", out)
        self.assertTrue((sb.inbox / "first.mp4").is_file())
        self.assertTrue((sb.inbox / "second.mp4").is_file())
        self.assertEqual(sb.lib_path.read_bytes(), before)
        self.assertEqual(sb.read_lib()["clips"], [])


class TestM1DuplicateRegistration(unittest.TestCase):
    def test_duplicate_moved_and_registered(self):
        sb = DecisionsSandbox(self)
        (sb.root / "DayZ").mkdir(parents=True, exist_ok=True)
        (sb.root / "DayZ" / "one.mp4").write_bytes(b"existing")
        (sb.inbox / "dupe.mp4").write_bytes(b"dupe")
        sb.write_lib([rec(1, filename="one.mp4", rel_path="DayZ/one.mp4",
                          size=10, duration=12, fingerprint="10:12")])
        rc, _out = sb.run(
            [_meta(sb, "c001", "dupe.mp4", 10, 12)],
            [{"temp_id": "c001", "game": "DayZ", "confidence": "high", "slug": "dupe-clip",
              "description": "A duplicate of the existing test clip.", "poster_pct": 35}])
        self.assertEqual(rc, 0)
        self.assertFalse((sb.inbox / "dupe.mp4").exists())
        self.assertTrue((sb.root / "_review" / "dupe.mp4").is_file())
        clips = sb.read_lib()["clips"]
        self.assertEqual(len(clips), 2)
        review = [c for c in clips if c["status"] == "review"]
        self.assertEqual(len(review), 1)
        self.assertEqual(review[0]["rel_path"], "_review/dupe.mp4")
        self.assertIn("duplicate", review[0]["review_reason"])
        self.assertNotEqual(review[0]["id"], 1)

    def test_non_duplicate_path_unchanged(self):
        sb = DecisionsSandbox(self)
        (sb.inbox / "new.mp4").write_bytes(b"new")
        sb.write_lib([])
        rc, _out = sb.run(
            [_meta(sb, "c001", "new.mp4", 999, 33)],
            [{"temp_id": "c001", "game": "DayZ", "confidence": "high", "slug": "new-clip",
              "description": "An unrelated brand new sorted clip here.", "poster_pct": 35}])
        self.assertEqual(rc, 0)
        clips = sb.read_lib()["clips"]
        self.assertEqual(len(clips), 1)
        self.assertEqual(clips[0]["status"], "sorted")


# ------------------------------------------------------------------- server tests (L1/L2/L3/L8/M5)
class ServerSandbox:
    def __init__(self, test):
        self.td = Path(tempfile.mkdtemp(prefix="cv-handoff-srv-"))
        test.addCleanup(shutil.rmtree, self.td, True)
        self.proj = self.td / "proj"
        self.proj.mkdir(parents=True)
        (self.proj / "index.html").write_text(
            '<html><head><title>Clip Vault</title></head><body>'
            '<script>const SESSION_TOKEN="__CLIPVAULT_SESSION_TOKEN__";</script>'
            '</body></html>', encoding="utf-8")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), serve_index.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._root_patch = mock.patch.object(serve_index, "ROOT", self.proj)
        self._root_patch.start()
        test.addCleanup(self._stop)

    def _stop(self):
        self._root_patch.stop()
        self.server.shutdown()
        self.server.server_close()

    def start(self):
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def post(self, path, body_bytes):
        # Bounded retry on connect errors only: on some Windows hosts
        # rapid loopback connects intermittently fail WinError 10048
        # (ephemeral port reuse) even against a plain stdlib server.
        last = None
        for _attempt in range(40):
            req = urllib.request.Request(
                self.base + path, data=body_bytes, method="POST",
                headers={"Content-Type": "application/json",
                         "X-ClipVault-Token": serve_index.SESSION_TOKEN})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode("utf-8", "replace")
            except urllib.error.URLError as e:
                last = e
                time.sleep(0.2)
        raise last


class TestL1FramingHeaders(unittest.TestCase):
    def test_get_root_carries_framing_headers(self):
        sb = ServerSandbox(self)
        sb.start()
        r = None
        for _attempt in range(40):
            try:
                r = urllib.request.urlopen(sb.base + "/", timeout=10)
                break
            except urllib.error.URLError:
                time.sleep(0.2)
        self.assertIsNotNone(r)
        with r:
            headers = {k.lower(): v for k, v in r.headers.items()}
            self.assertEqual(r.status, 200)
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("content-security-policy"), "frame-ancestors 'none'")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")


class TestL2NonAsciiToken(unittest.TestCase):
    def test_non_ascii_token_false_not_exception(self):
        class H:
            def get(self, name, default=""):
                return "ÿ" if name == "X-ClipVault-Token" else default
        self.assertFalse(serve_index.session_token_ok(H()))

    def test_matching_token_still_true(self):
        class H:
            def get(self, name, default=""):
                return "tok123" if name == "X-ClipVault-Token" else default
        self.assertTrue(serve_index.session_token_ok(H(), token="tok123"))
        self.assertFalse(serve_index.session_token_ok(H(), token="other"))


class TestL3NonObjectJson(unittest.TestCase):
    def test_array_and_string_bodies_are_400_not_500(self):
        sb = ServerSandbox(self)
        sb.start()
        for path in ("/api/review", "/api/share", "/api/trim"):
            for body in (b"[]", b'"just a string"'):
                with self.subTest(path=path, body=body):
                    status, text = sb.post(path, body)
                    self.assertEqual(status, 400, f"{path} {body!r} -> {status} {text}")


class TestL8UpdateApplyRefusal(unittest.TestCase):
    def _with_registry(self, which):
        saved = (dict(serve_index.JOBS), dict(serve_index.TRIM_JOBS), dict(serve_index.SHARE_JOBS))
        serve_index.JOBS.clear(); serve_index.TRIM_JOBS.clear(); serve_index.SHARE_JOBS.clear()
        if which == "sort":
            serve_index.JOBS["jobX"] = {"id": "jobX", "status": "running"}
        elif which == "trim":
            serve_index.TRIM_JOBS["tjobX"] = {"job_id": "tjobX", "status": "queued"}
        elif which == "share":
            serve_index.SHARE_JOBS[1] = {"clip_id": 1, "status": "running"}
        return saved

    def _restore(self, saved):
        serve_index.JOBS.clear(); serve_index.JOBS.update(saved[0])
        serve_index.TRIM_JOBS.clear(); serve_index.TRIM_JOBS.update(saved[1])
        serve_index.SHARE_JOBS.clear(); serve_index.SHARE_JOBS.update(saved[2])

    def test_refuses_while_any_job_active(self):
        for which in ("sort", "trim", "share"):
            with self.subTest(which=which):
                saved = self._with_registry(which)
                try:
                    fetch = mock.Mock(side_effect=AssertionError("download path taken"))
                    with mock.patch.object(serve_index, "fetch_latest_release", fetch):
                        result = serve_index.start_update_apply(port=8765)
                    self.assertFalse(result.get("ok"))
                    self.assertIn("job", result.get("error", "").lower())
                    fetch.assert_not_called()
                finally:
                    self._restore(saved)


class TestM5ShareLockGranularity(unittest.TestCase):
    def test_status_returns_promptly_mid_share_with_progress(self):
        td = Path(tempfile.mkdtemp(prefix="cv-m5-"))
        self.addCleanup(shutil.rmtree, td, True)
        root = td / "CLIPS"
        (root / "DayZ").mkdir(parents=True)
        (root / "DayZ" / "one.mp4").write_bytes(b"one")
        lib_path = td / "library.json"
        lib_path.write_text(json.dumps(lib_dict([rec(1)])), encoding="utf-8")

        saved_jobs = dict(serve_index.SHARE_JOBS)
        serve_index.SHARE_JOBS.clear()
        self.addCleanup(lambda: (serve_index.SHARE_JOBS.clear(), serve_index.SHARE_JOBS.update(saved_jobs)))

        entered = threading.Event()
        release = threading.Event()

        def fake_share(rec_, progress_cb=None):
            if progress_cb:
                progress_cb(40, "Uploading (stub)")
            entered.set()
            release.wait(timeout=30)
            return {"url": "https://example.invalid/stub.mp4", "id": "stub", "provider": "catbox-stub"}

        with mock.patch.object(apply_review, "LIB", lib_path), \
                mock.patch.object(serve_index.share_mod, "share_record", fake_share), \
                mock.patch.object(serve_index.subprocess, "run", return_value=mock.Mock(returncode=0)):
            started = serve_index.start_share(1)
            self.assertTrue(started.get("ok"), started)
            self.assertTrue(entered.wait(timeout=10), "share worker never entered stub")

            outcome = {}

            def call_status():
                outcome["result"] = serve_index.share_status(1)

            t = threading.Thread(target=call_status, daemon=True)
            t0 = threading.Event()
            t.start()
            t.join(timeout=3)
            prompt = not t.is_alive()
            elapsed_ok = prompt
            mid = outcome.get("result")
            release.set()
            t.join(timeout=10)
            self.assertTrue(elapsed_ok, "share_status blocked behind in-flight share")
            self.assertEqual(mid["job"]["progress"], 40)
            self.assertEqual(mid["job"]["status"], "running")

            deadline = threading.Event()
            for _ in range(100):
                if serve_index.share_status(1)["job"]["status"] == "done":
                    break
                deadline.wait(0.05)
            self.assertEqual(serve_index.share_status(1)["job"]["status"], "done")


# ------------------------------------------------------------------- L7
class TestL7SecurityDoc(unittest.TestCase):
    def test_security_md_matches_data_flow(self):
        text = (REPO / "SECURITY.md").read_text(encoding="utf-8")
        self.assertNotIn("your clips never leave your PC", text)
        self.assertNotIn("the only upload that ever happens", text)
        low = text.lower()
        self.assertIn("contact-sheet frames", low)
        self.assertIn("not full videos", low)
        self.assertIn("model provider", low)
        self.assertIn("github", low)
        self.assertIn("latest version", low)
        self.assertIn("remuxed", low)
        self.assertIn("chosen host", low)
        # Share is described in one line.
        share_lines = [ln for ln in text.splitlines() if "remuxed" in ln.lower()]
        self.assertEqual(len(share_lines), 1)
        # Rest of the file intact.
        self.assertIn("Supported versions", text)
        self.assertIn("Report a vulnerability", text)
        self.assertIn("never attach private clips", text)


if __name__ == "__main__":
    unittest.main()
