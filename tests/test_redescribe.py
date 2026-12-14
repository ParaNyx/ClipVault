"""Tests for in-place redescribe (tools/redescribe.py)."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import redescribe

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _lib():
    return {
        "version": 1,
        "clips": [
            {"id": 1, "game": "Wardogs", "status": "sorted", "filename": "a.mp4",
             "rel_path": "Wardogs/a.mp4", "slug": "old-slug",
             "description": "Helicopter flies over a valley in cloudy weather today.",
             "poster_pct": 35, "favorite": True},
            {"id": 2, "game": "DayZ", "status": "review", "filename": "b.mp4",
             "rel_path": "_review/b.mp4", "slug": "old-two",
             "description": "Needs review - see reason.", "poster_pct": 35},
            {"id": 3, "game": "DayZ", "status": "trashed", "filename": "c.mp4",
             "rel_path": "_trash/c.mp4", "slug": "old-three",
             "description": "Trashed clip description stays untouched here.",
             "poster_pct": 35},
        ],
        "playlists": [{"id": "pl-1", "name": "Keep Me", "clip_ids": [1]}],
        "game_colors": {}, "game_order": [],
    }


class TestApplyDecisionsToLib(unittest.TestCase):
    def test_valid_updates_in_place_and_preserves_everything_else(self):
        lib = _lib()
        decisions = [{
            "id": 1, "slug": "helicopter-hit-windshield-crash",
            "description": "Helicopter takes fire, its windshield spider-cracks, then it crashes into the trees below.",
            "poster_pct": 87, "confidence": "high", "reason": "dense frames",
        }]
        report = redescribe.apply_decisions_to_lib(lib, decisions)
        clip = lib["clips"][0]
        self.assertEqual(report[0]["action"], "updated")
        self.assertEqual(clip["slug"], "helicopter-hit-windshield-crash")
        self.assertIn("windshield", clip["description"])
        self.assertEqual(clip["poster_pct"], 87)
        # Untouched fields:
        self.assertEqual(clip["filename"], "a.mp4")
        self.assertEqual(clip["rel_path"], "Wardogs/a.mp4")
        self.assertEqual(clip["game"], "Wardogs")
        self.assertEqual(clip["status"], "sorted")
        self.assertTrue(clip["favorite"])
        self.assertEqual(lib["playlists"][0]["name"], "Keep Me")

    def test_low_confidence_and_overlong_keep_old(self):
        lib = _lib()
        long_desc = " ".join(["word"] * 41)
        decisions = [
            {"id": 1, "slug": "new-slug", "description": "A perfectly fine new description here ok.",
             "confidence": "low"},
            {"id": 2, "slug": "new-two", "description": long_desc, "confidence": "high"},
        ]
        report = redescribe.apply_decisions_to_lib(lib, decisions)
        self.assertEqual([r["action"] for r in report], ["kept-old", "kept-old"])
        self.assertEqual(lib["clips"][0]["slug"], "old-slug")
        self.assertEqual(lib["clips"][1]["slug"], "old-two")

    def test_invalid_slug_and_trashed_and_unknown_skipped(self):
        lib = _lib()
        decisions = [
            {"id": 1, "slug": "Bad Slug!", "description": "A perfectly fine new description here ok.",
             "confidence": "high"},
            {"id": 3, "slug": "nice-slug", "description": "A perfectly fine new description here ok.",
             "confidence": "high"},
            {"id": 99, "slug": "nice-slug", "description": "A perfectly fine new description here ok.",
             "confidence": "high"},
        ]
        report = redescribe.apply_decisions_to_lib(lib, decisions)
        self.assertEqual([r["action"] for r in report], ["kept-old", "skipped", "skipped"])
        self.assertEqual(lib["clips"][0]["slug"], "old-slug")
        self.assertEqual(lib["clips"][2]["slug"], "old-three")

    def test_manifest_restriction_skips_unprepared_ids(self):
        lib = _lib()
        decisions = [{"id": 1, "slug": "new-slug",
                      "description": "A perfectly fine new description here ok.",
                      "confidence": "high"}]
        report = redescribe.apply_decisions_to_lib(lib, decisions, allowed_ids={2})
        self.assertEqual(report[0]["action"], "skipped")
        self.assertEqual(report[0]["reason"], "not in prepared manifest")
        self.assertEqual(lib["clips"][0]["slug"], "old-slug")

    def test_link_name_roundtrip(self):
        clip = {"id": 42, "rel_path": "Wardogs/2026-10/some clip.mp4"}
        name = redescribe.link_name_for(clip)
        self.assertEqual(name, "00042__some clip.mp4")
        self.assertEqual(redescribe.clip_id_from_link_name(name), 42)


class TestApplyFileIntegration(unittest.TestCase):
    def test_apply_backs_up_and_writes_atomically(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            lib_path = td / "library.json"
            lib_path.write_text(json.dumps(_lib()), encoding="utf-8")
            workdir = td / "work"
            workdir.mkdir()
            (workdir / "manifest.json").write_text(json.dumps(
                [{"id": 2, "link_name": "00002__b.mp4"}]), encoding="utf-8")
            (workdir / "redescribe-decisions.json").write_text(json.dumps({"decisions": [{
                "id": 2, "slug": "prone-binoculars-road",
                "description": "Player lies prone beside a fallen teammate, scanning the forest road with binoculars.",
                "poster_pct": 60, "confidence": "medium", "reason": "frames",
            }]}), encoding="utf-8")
            with mock.patch.object(redescribe, "LIB", lib_path):
                summary = redescribe.apply(workdir)
            self.assertEqual(summary["updated"], 1)
            backups = list(td.glob("library.json.bak-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(json.loads(backups[0].read_text(encoding="utf-8"))["clips"][1]["slug"], "old-two")
            new_lib = json.loads(lib_path.read_text(encoding="utf-8"))
            self.assertEqual(new_lib["clips"][1]["slug"], "prone-binoculars-road")
            self.assertEqual([p.name for p in td.iterdir() if ".tmp." in p.name], [])


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not on PATH")
@unittest.skipUnless(__import__("importlib.util", fromlist=["util"]).find_spec("PIL"), "Pillow not installed")
class TestPrepareIntegration(unittest.TestCase):
    def test_prepare_links_and_extracts(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            clips_root = td / "CLIPS"
            clip_file = clips_root / "Wardogs" / "2026-10" / "test-clip.mp4"
            clip_file.parent.mkdir(parents=True)
            subprocess.run([FFMPEG, "-y", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=10:d=6",
                            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                            "-shortest", "-c:v", "libx264", "-preset", "ultrafast",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip_file)],
                           capture_output=True, timeout=120, check=True)
            lib = _lib()
            lib["clips"] = [dict(lib["clips"][0], rel_path="Wardogs/2026-10/test-clip.mp4",
                                 filename="test-clip.mp4")]
            lib_path = td / "library.json"
            lib_path.write_text(json.dumps(lib), encoding="utf-8")
            workdir = td / "work"
            with mock.patch.object(redescribe, "LIB", lib_path), \
                 mock.patch.object(redescribe, "ROOT", clips_root):
                manifest = redescribe.prepare(workdir)
            self.assertEqual(len(manifest), 1)
            self.assertEqual(manifest[0]["id"], 1)
            # Manifest-direct: no linked/copied files — extraction reads originals.
            self.assertTrue(Path(manifest[0]["source_path"]).is_file())
            self.assertFalse((workdir / "inbox").exists())
            self.assertTrue((workdir / "meta.json").is_file())
            # Original untouched, still in place.
            self.assertTrue(clip_file.is_file())


if __name__ == "__main__":
    unittest.main()
