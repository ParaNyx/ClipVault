"""Tests for stream-copy trim (tools/trim.py + serve_index trim jobs).

Unit tests cover snap/clamp/validation math; integration tests generate a
real clip with ffmpeg (2s GOP) and run a real trim against a temp library,
asserting the copy, its new record, the trash-original path, and that
failures leave the original file and library.json untouched.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import trim as trim_mod
import serve_index

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
KF_2S = [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]


class TestSnapValidate(unittest.TestCase):
    def test_snaps_to_nearest_keyframe(self):
        self.assertEqual(trim_mod.validate_range(2.3, 7.6, 12.0, KF_2S), (2.0, 8.0))
        self.assertEqual(trim_mod.validate_range(0.1, 11.9, 12.0, KF_2S), (0.0, 12.0))

    def test_end_may_snap_to_duration(self):
        self.assertEqual(trim_mod.validate_range(4.0, 12.0, 12.0, KF_2S), (4.0, 12.0))

    def test_rejects_bad_ranges(self):
        for start, end in ((5, 5), (8, 2), (-1, 4), (0, 13), ("2", 6), (2, None), (True, 6)):
            with self.assertRaises(ValueError, msg=f"{start!r}-{end!r}"):
                trim_mod.validate_range(start, end, 12.0, KF_2S)

    def test_rejects_range_too_short_after_snapping(self):
        with self.assertRaises(ValueError):
            trim_mod.validate_range(1.9, 2.1, 12.0, KF_2S)

    def test_next_id_matches_library_style(self):
        self.assertEqual(trim_mod._next_id({"clips": [{"id": 1}, {"id": 7}]}), 8)
        self.assertEqual(trim_mod._next_id({"clips": []}), 1)
        self.assertEqual(trim_mod._next_id({"clips": [{"id": "c001"}, {"id": "c009"}]}), "c010")
        self.assertEqual(trim_mod._next_id({"clips": [{"id": "c001"}]}), "c002")

    def test_coarse_keyframe_flag(self):
        self.assertTrue(trim_mod.is_coarse([0.0, 10.0, 20.0], 30.0))
        self.assertEqual(trim_mod.max_keyframe_gap([0.0, 10.0, 20.0], 30.0), 10.0)
        self.assertFalse(trim_mod.is_coarse(KF_2S, 12.0))
        self.assertTrue(trim_mod.is_coarse([0.0, 2.0], 40.0))  # long tail counts


class TestTrimTemplate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (Path(__file__).resolve().parent.parent / "tools" / "build_index.py").read_text(encoding="utf-8")

    def test_trim_layer_present(self):
        for needle in ('id="lbTrim"', 'id="lbTrimPanel"', 'id="trimTimeline"',
                       'id="trimSetStart"', 'id="trimSetEnd"', 'id="trimSave"',
                       'id="trimBack"', 'id="trimTrashOriginal"',
                       "Move original to trash after saving", "Trim video"):
            self.assertIn(needle, self.text)

    def test_trim_js_hooks(self):
        for needle in ("vid.controls=false", "vid.controls=true",
                       "/api/trim-keyframes", "/api/trim-status", "releaseVideo();"):
            self.assertIn(needle, self.text)
        save_block = self.text.split("trimSaveBtn.addEventListener", 1)[1].split("lb.addEventListener", 1)[0]
        self.assertIn("releaseVideo();", save_block)


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not on PATH")
class TestTrimRealFfmpeg(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-trim-"))
        self.root = self.td / "CLIPS"
        self.clip_dir = self.root / "DayZ" / "2026-12"
        self.clip_dir.mkdir(parents=True)
        self.src = self.clip_dir / "DayZ_2026-12-02_20-03-11_bunker-ambush.mp4"
        r = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=12",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                            "-map", "0:v", "-map", "1:a",
                            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                            "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
                            "-c:a", "aac", "-shortest", str(self.src)],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"test clip generation failed: {r.stderr[-400:]}")
        self.lib_path = self.td / "library.json"
        self.lib = {"version": 1, "clips": [{
            "id": 7, "filename": self.src.name,
            "rel_path": "DayZ/2026-12/" + self.src.name,
            "game": "DayZ", "date": "2026-12-02 20:03:11", "duration": 12,
            "size": self.src.stat().st_size,
            "description": "Sneaks through pine forest, spots a geared player by the bunker and drops him.",
            "status": "sorted", "favorite": True, "slug": "bunker-ambush", "poster_pct": 35,
            "source": "tester",
            "shares": [{"url": "https://files.catbox.moe/old.mp4"}],
        }], "playlists": [], "game_colors": {}, "game_order": []}
        self.lib_path.write_text(json.dumps(self.lib), encoding="utf-8")
        self.saved = (trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR)
        trim_mod.ROOT = self.root
        trim_mod.LIB = self.lib_path
        trim_mod.TRASH_DIR = self.root / "_trash"

    def tearDown(self):
        trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR = self.saved
        shutil.rmtree(self.td, ignore_errors=True)

    def _lib_on_disk(self):
        return json.loads(self.lib_path.read_text(encoding="utf-8"))

    def _dir_files(self):
        return sorted(p.name for p in self.clip_dir.iterdir())

    def test_keyframes_endpoint_data(self):
        info = trim_mod.get_trim_info(7)
        self.assertAlmostEqual(info["duration"], 12.0, delta=0.5)
        self.assertIn(0.0, info["keyframes"])
        self.assertLessEqual(info["max_gap"], 2.5)
        self.assertFalse(info["coarse"])

    def test_real_trim_copy_and_record(self):
        result = trim_mod.do_trim(7, 2.3, 7.6, rebuild=False)
        self.assertEqual((result["start"], result["end"]), (2.0, 8.0))
        out = self.clip_dir / result["filename"]
        self.assertTrue(out.is_file())
        self.assertIn("-trimmed-", out.name)
        probed = trim_mod.probe_media(out)
        self.assertAlmostEqual(probed["duration"], 6.0, delta=1.0)
        self.assertEqual(probed["codec"], "h264")
        lib = self._lib_on_disk()
        self.assertEqual(len(lib["clips"]), 2)
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        new = [c for c in lib["clips"] if c["id"] != 7][0]
        self.assertEqual(orig["filename"], self.src.name)
        self.assertTrue(self.src.is_file())
        self.assertEqual(new["filename"], out.name)
        self.assertEqual(new["rel_path"], "DayZ/2026-12/" + out.name)
        self.assertTrue(new["slug"].endswith("-trimmed"))
        self.assertEqual(new["size"], out.stat().st_size)
        self.assertAlmostEqual(new["duration"], 6, delta=1)
        self.assertEqual(new["fingerprint"], f"{new['size']}:{round(new['duration'])}")
        self.assertIn("+trimmed-", new["source"])
        self.assertNotIn("shares", new)
        self.assertEqual(new["status"], "sorted")

    def test_trim_with_string_clip_id(self):
        self.lib["clips"][0]["id"] = "c007"
        self.lib_path.write_text(json.dumps(self.lib), encoding="utf-8")
        result = trim_mod.do_trim("c007", 2, 8, rebuild=False)
        self.assertEqual(result["clip_id"], "c007")
        self.assertEqual(result["new_id"], "c008")
        lib = self._lib_on_disk()
        self.assertEqual(sorted(str(c["id"]) for c in lib["clips"]), ["c007", "c008"])

    def test_trim_trash_original(self):
        result = trim_mod.do_trim(7, 2.0, 8.0, trash_original=True, rebuild=False)
        self.assertTrue((self.clip_dir / result["filename"]).is_file())
        self.assertFalse(self.src.exists())
        trashed_file = self.root / "_trash" / self.src.name
        self.assertTrue(trashed_file.is_file())
        lib = self._lib_on_disk()
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        self.assertEqual(orig["status"], "trashed")
        self.assertEqual(orig["pre_trash_status"], "sorted")
        self.assertEqual(orig["trashed_from"], "DayZ/2026-12/" + self.src.name)
        self.assertTrue(orig["trashed_at"])
        new = [c for c in lib["clips"] if c["id"] != 7][0]
        self.assertEqual(new["status"], "sorted")

    def test_failures_leave_library_and_files_untouched(self):
        before_lib = self.lib_path.read_bytes()
        before_files = self._dir_files()
        for args in ((7, 9, 2), (7, -1, 4), (7, 0, 99), (999, 2, 8), (7, 1.9, 2.1)):
            with self.assertRaises(ValueError, msg=str(args)):
                trim_mod.do_trim(*args, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), before_files)
        self.assertTrue(self.src.is_file())

    def test_missing_source_file_fails_cleanly(self):
        self.src.unlink()
        before_lib = self.lib_path.read_bytes()
        with self.assertRaises(ValueError):
            trim_mod.do_trim(7, 2, 8, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), [])

    def test_unverifiable_output_registers_nothing(self):
        before_lib = self.lib_path.read_bytes()

        def fake_run(src, dst, start, length, progress_cb=None):
            Path(dst).write_bytes(b"this is not a video")

        with mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            with self.assertRaises(RuntimeError):
                trim_mod.do_trim(7, 2, 8, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), [self.src.name])

    def test_serve_start_trim_job_completes(self):
        real_run = subprocess.run

        def fake_run(cmd, *a, **k):
            if any("build_index.py" in str(c) for c in cmd):
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *a, **k)

        saved_jobs = {k: serve_index.TRIM_JOBS.pop(k) for k in list(serve_index.TRIM_JOBS)}
        try:
            with mock.patch.object(trim_mod.subprocess, "run", fake_run):
                started = serve_index.start_trim(7, 2.3, 7.6, False)
                self.assertTrue(started["ok"], started)
                self.assertTrue(started["started"])
                job_id = started["job_id"]
                job = None
                for _ in range(150):
                    job = serve_index.trim_status(job_id).get("job") or {}
                    if job.get("status") in ("done", "failed"):
                        break
                    time.sleep(0.2)
                self.assertEqual(job.get("status"), "done", job)
                self.assertIn("-trimmed-", job["result"]["filename"])
                self.assertFalse(serve_index.trim_status("tjob-nope")["ok"])
                bad = serve_index.start_trim(999, 2, 8, False)
                self.assertFalse(bad["ok"])
                self.assertIn("no such clip", bad["message"])
        finally:
            serve_index.TRIM_JOBS.clear()
            serve_index.TRIM_JOBS.update(saved_jobs)


if __name__ == "__main__":
    unittest.main()
