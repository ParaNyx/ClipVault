"""Regression tests for the 1.4.4 security fix batch.

Fix 1 (F2) imported-library XSS escaping, Fix 2 (N2/N6) trim stale-snapshot
reload + last-sort atomicity/future-ts, Fix 3 (N3) caged CLI sorter,
Fix 4 (N4) find_tool hardening + share migration, Fix 5 (F5/F6/N7/NV6)
bounded reads + parse guard + negative cache + CSV hardening,
Fix 6 (N5) trim probe cache + validated-info threading.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import build_index  # noqa: E402
import clip_common  # noqa: E402
import serve_index  # noqa: E402
import share  # noqa: E402
import sort_once  # noqa: E402
import trim as trim_mod  # noqa: E402
import worker_cage  # noqa: E402

EXE = ".exe" if os.name == "nt" else ""


def _reset_update_caches():
    serve_index.UPDATE_CACHE.update({"at": 0.0, "data": None})
    serve_index.UPDATE_NEG_CACHE.update({"at": 0.0, "data": None})


# ---------------------------------------------------------------- Fix 1
class TestXssEscapingHelpers(unittest.TestCase):
    def test_valid_css_color_accepts_plain_colours(self):
        for good in ("#ef4444", "#abc", "#ABCDEF", "rgb(10, 20, 30)",
                     "rgba(10,20,30,0.5)", "hsl(120, 50%, 50%)"):
            self.assertEqual(build_index.valid_css_color(good), good, good)

    def test_valid_css_color_rejects_payloads(self):
        for bad in ('"><svg onload=alert(1)>', "red; background:url(x)",
                    "#ef4444} </style><script>", "url(javascript:alert(1))",
                    "", None, 42):
            self.assertIsNone(build_index.valid_css_color(bad), bad)
            self.assertEqual(build_index.valid_css_color(bad, "#123456"), "#123456", bad)

    def test_safe_http_url_allowlist(self):
        self.assertEqual(build_index.safe_http_url("https://files.catbox.moe/x.mp4"),
                         "https://files.catbox.moe/x.mp4")
        # 1.4.5 (D144-1): https-only -- plain http is dropped like javascript:
        self.assertEqual(build_index.safe_http_url("http://example.test/x"), "")
        for bad in ("javascript:alert(4)", "data:text/html,hi", "//example.test/x",
                    "http://files.catbox.moe/x.mp4", "https://", "", None, 7):
            self.assertEqual(build_index.safe_http_url(bad), "", bad)

    def test_csv_safe_whitespace_and_control_formulas(self):
        for bad in (" =cmd", "\t+cmd", "  @cmd", "\r=cmd", "|cmd", "%cmd", "\x01=cmd"):
            out = build_index.csv_safe(bad)
            self.assertTrue(out.startswith("'"), (bad, out))
            self.assertEqual(out[1], bad.lstrip(" \t\r\n\x01")[0], (bad, out))
        self.assertEqual(build_index.csv_safe("DayZ clip"), "DayZ clip")
        self.assertEqual(build_index.csv_safe(" leading space kept"), " leading space kept")
        self.assertEqual(build_index.csv_safe(42), "42")


class TestBuildIndexXssFixture(unittest.TestCase):
    """Crafted library.json must render escaped/neutralised, valid data intact."""

    def _build(self, td):
        root = Path(td)
        lib_root = root / "CLIPS"
        lib_root.mkdir()
        clip_id = '"><svg onload=alert(1)>'
        game_payload = "<script>alert(2)</script>"
        lib = {
            "version": 1,
            "clips": [
                {"id": clip_id, "game": game_payload, "status": "sorted",
                 "filename": "evil-clip.mp4", "rel_path": "evil-clip.mp4",
                 "date": "2026-01-01 10:00:00", "duration": 30, "size": 1000,
                 "slug": "evil-clip", "description": "A perfectly normal description for testing.",
                 "source": "tester",
                 "shares": [{"url": "javascript:alert(4)"},
                            {"url": "https://files.catbox.moe/ok.mp4"}]},
                {"id": 8, "game": "DayZ", "status": "sorted",
                 "filename": "normal-clip.mp4", "rel_path": "normal-clip.mp4",
                 "date": "2026-01-02 10:00:00", "duration": 42, "size": 2000,
                 "slug": "normal-clip", "description": "Another normal clip description here.",
                 "source": "tester"},
                {"id": 9, "game": "RgbGame", "status": "sorted",
                 "filename": "rgb-clip.mp4", "rel_path": "rgb-clip.mp4",
                 "date": "2026-01-03 10:00:00", "duration": 10, "size": 500,
                 "slug": "rgb-clip", "description": "Colourful clip with an rgb game colour.",
                 "source": "tester"},
            ],
            "playlists": [
                {"id": 'pl"><svg onload=alert(5)>', "name": "My List", "kind": "custom",
                 "clip_ids": [clip_id], "color": 'red"/><svg onload=alert(6)>'},
            ],
            "game_colors": {
                game_payload: '"><svg onload=alert(3)>',
                "DayZ": "#ef4444",
                "RgbGame": "rgb(10, 20, 30)",
            },
            "game_order": [],
        }
        lib_path = root / "library.json"
        lib_path.write_text(json.dumps(lib), encoding="utf-8")
        thumbs = root / "thumbs"
        thumbs.mkdir()
        patches = [
            mock.patch.object(build_index, "LIB", lib_path),
            mock.patch.object(build_index, "PROJECT", root),
            mock.patch.object(build_index, "ROOT", lib_root),
            mock.patch.object(build_index, "THUMBS", thumbs),
            mock.patch.object(sys, "argv", ["build_index.py", "--no-posters"]),
        ]
        for p in patches:
            p.start()
        try:
            self.assertEqual(build_index.main(), 0)
        finally:
            for p in reversed(patches):
                p.stop()
        return (root / "index.html").read_text(encoding="utf-8"), lib

    def test_crafted_library_renders_escaped(self):
        with tempfile.TemporaryDirectory() as td:
            html, lib = self._build(td)
        # Raw payloads absent everywhere.
        for payload in ('<svg onload=alert(1)>', '<svg onload=alert(3)>',
                        '<svg onload=alert(5)>', '<svg onload=alert(6)>',
                        '<script>alert(2)</script>', 'javascript:alert(4)'):
            self.assertNotIn(payload, html, payload)
        # Escaped forms present (attribute-breakout quotes neutralised).
        self.assertIn('data-id="&quot;&gt;&lt;svg onload=alert(1)&gt;"', html)
        self.assertIn("&lt;script&gt;alert(2)&lt;/script&gt;", html)
        # Valid share survives; the javascript: share is omitted entirely.
        self.assertIn("https://files.catbox.moe/ok.mp4", html)
        self.assertNotIn("javascript:", html.split("data-shares")[1].split(">")[0]
                         if "data-shares" in html else "javascript:")
        # Normal colours render byte-identically in behaviour.
        self.assertIn('style="--accent:#ef4444"', html)
        self.assertIn("background:rgb(10, 20, 30)", html)
        # Invalid playlist colour falls back to the deterministic default.
        self.assertIn(f'--accent:{build_index.default_color("My List")}', html)
        # Normal names/labels still displayed.
        self.assertIn("DayZ 1", html)
        self.assertIn("My List (1)", html)


# ---------------------------------------------------------------- Fix 2
class TestLastSort(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="cv-lastsort-")
        self.saved_tools = clip_common.TOOLS
        clip_common.TOOLS = Path(self.td) / "tools"
        clip_common.TOOLS.mkdir(parents=True)

    def tearDown(self):
        clip_common.TOOLS = self.saved_tools
        shutil.rmtree(self.td, ignore_errors=True)

    def test_write_last_sort_atomic_no_temp_leftovers(self):
        clip_common.write_last_sort([1, 2], "test")
        p = clip_common.TOOLS / "last-sort.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["ids"], [1, 2])
        self.assertEqual(data["label"], "test")
        leftovers = list(clip_common.TOOLS.glob("*.tmp.*"))
        self.assertEqual(leftovers, [])

    def test_concurrent_atomic_writes_never_torn(self):
        path = Path(self.td) / "library.json"
        errors = []

        def writer(n):
            try:
                for _ in range(5):
                    atomic_path = path
                    clip_common.atomic_write_json(atomic_path, {"n": n, "pad": "x" * 200})
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        data = json.loads(path.read_text(encoding="utf-8"))  # valid JSON, never torn
        self.assertIn(data["n"], range(6))
        self.assertEqual(list(Path(self.td).glob("*.tmp.*")), [])


class TestLoadLastSortFuture(unittest.TestCase):
    def _load_with_ts(self, td, ts):
        p = Path(td) / "tools" / "last-sort.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"ts": ts, "ids": [5], "label": "x"}), encoding="utf-8")
        with mock.patch.object(build_index, "PROJECT", Path(td)):
            return build_index.load_last_sort()

    def test_future_ts_expired(self):
        with tempfile.TemporaryDirectory() as td:
            future = (datetime.now() + timedelta(days=7)).isoformat(timespec="seconds")
            ids, _, _ = self._load_with_ts(td, future)
            self.assertEqual(ids, set())

    def test_recent_ts_accepted_and_old_expired(self):
        with tempfile.TemporaryDirectory() as td:
            recent = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
            ids, _, _ = self._load_with_ts(td, recent)
            self.assertEqual(ids, {5})
            old = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
            ids, _, _ = self._load_with_ts(td, old)
            self.assertEqual(ids, set())


class _TrimSandbox:
    """Sandbox trim library with probe/cut fakes (no ffmpeg needed)."""

    def make(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-trim144-"))
        self.root = self.td / "CLIPS"
        self.clip_dir = self.root / "DayZ" / "2026-01"
        self.clip_dir.mkdir(parents=True)
        self.src = self.clip_dir / "orig-clip.mp4"
        self.src.write_bytes(b"fake-video-bytes")
        self.lib_path = self.td / "library.json"
        self.lib = {"version": 1, "clips": [{
            "id": 7, "filename": self.src.name,
            "rel_path": "DayZ/2026-01/" + self.src.name,
            "game": "DayZ", "date": "2026-01-01 10:00:00", "duration": 12,
            "size": self.src.stat().st_size,
            "description": "Original description of the source clip here.",
            "status": "sorted", "favorite": False, "slug": "orig-clip",
            "source": "tester",
        }], "playlists": [
            {"id": "pl-one", "name": "Existing List", "kind": "custom", "clip_ids": [], "color": None},
        ], "game_colors": {}, "game_order": []}
        self.lib_path.write_text(json.dumps(self.lib), encoding="utf-8")
        self.saved = (trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS)
        trim_mod.ROOT = self.root
        trim_mod.LIB = self.lib_path
        trim_mod.TRASH_DIR = self.root / "_trash"
        clip_common.TOOLS = self.td / "tools"
        clip_common.TOOLS.mkdir(parents=True, exist_ok=True)
        trim_mod.clear_probe_cache()

    def cleanup(self):
        trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS = self.saved
        trim_mod.clear_probe_cache()
        shutil.rmtree(self.td, ignore_errors=True)

    def lib_on_disk(self):
        return json.loads(self.lib_path.read_text(encoding="utf-8"))

    def fake_probes(self, counts=None):
        def fake_media(path):
            if counts is not None:
                counts["media"] = counts.get("media", 0) + 1
            dur = 12.0 if Path(path).name == self.src.name else 6.0
            return {"duration": dur, "codec": "h264", "format": "mp4",
                    "size": Path(path).stat().st_size if Path(path).is_file() else 10}

        def fake_keyframes(path):
            if counts is not None:
                counts["keyframes"] = counts.get("keyframes", 0) + 1
            return [float(x) for x in range(0, 13, 2)]

        return fake_media, fake_keyframes


class TestTrimConcurrentEdit(unittest.TestCase):
    def setUp(self):
        self.sb = _TrimSandbox()
        self.sb.make()

    def tearDown(self):
        self.sb.cleanup()

    def test_concurrent_edit_survives_trim_registration(self):
        sb = self.sb
        media, keyframes = sb.fake_probes()

        def fake_run(src, dst, start, length, progress_cb=None):
            # Concurrent review edit landing while the cut runs: favourite
            # the ORIGINAL and create a new playlist on disk.
            lib = sb.lib_on_disk()
            lib["clips"][0]["favorite"] = True
            lib["clips"][0]["description"] = "Concurrently edited description wins."
            lib["playlists"].append({"id": "pl-concurrent", "name": "Concurrent List",
                                     "kind": "custom", "clip_ids": [], "color": "#123456"})
            sb.lib_path.write_text(json.dumps(lib), encoding="utf-8")
            Path(dst).write_bytes(b"trimmed-bytes")

        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            result = trim_mod.do_trim(
                7, 2.0, 8.0, trash_original=True, rebuild=False,
                playlist_ids=["pl-one"], new_playlist_names=["Trim Picks"])
        lib = sb.lib_on_disk()
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        new = [c for c in lib["clips"] if c["id"] == result["new_id"]][0]
        # Concurrent edit survived (not reverted by a stale snapshot).
        self.assertTrue(orig["favorite"])
        self.assertEqual(orig["description"], "Concurrently edited description wins.")
        self.assertEqual(orig["status"], "trashed")
        # New record cloned from the FRESH original.
        self.assertTrue(new["favorite"])
        self.assertEqual(new["description"], "Concurrently edited description wins.")
        self.assertTrue(new["trimmed"])
        # Concurrent playlist survived AND trim playlists applied.
        by_name = {p["name"]: p for p in lib["playlists"]}
        self.assertIn("Concurrent List", by_name)
        self.assertEqual(by_name["Existing List"]["clip_ids"], [result["new_id"]])
        self.assertEqual(by_name["Trim Picks"]["clip_ids"], [result["new_id"]])
        self.assertTrue((sb.clip_dir / result["filename"]).is_file())
        self.assertTrue((sb.root / "_trash" / sb.src.name).is_file())

    def test_clip_vanishing_during_cut_fails_and_rolls_back(self):
        sb = self.sb
        media, keyframes = sb.fake_probes()

        def fake_run(src, dst, start, length, progress_cb=None):
            lib = sb.lib_on_disk()
            lib["clips"] = []  # original removed concurrently
            sb.lib_path.write_text(json.dumps(lib), encoding="utf-8")
            Path(dst).write_bytes(b"trimmed-bytes")

        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            with self.assertRaises(ValueError) as cm:
                trim_mod.do_trim(7, 2.0, 8.0, trash_original=False, rebuild=False)
        self.assertIn("removed while trimming", str(cm.exception))
        # Trimmed file rolled back; original untouched; no record registered.
        self.assertEqual(sorted(p.name for p in sb.clip_dir.iterdir()), [sb.src.name])
        self.assertEqual(sb.lib_on_disk()["clips"], [])

    def test_clip_trashed_during_cut_fails_and_rolls_back(self):
        sb = self.sb
        mf, kf = sb.fake_probes()

        def fake_run(src, dst, start, length, progress_cb=None):
            lib = sb.lib_on_disk()
            lib["clips"][0]["status"] = "trashed"
            sb.lib_path.write_text(json.dumps(lib), encoding="utf-8")
            Path(dst).write_bytes(b"trimmed-bytes")

        with mock.patch.object(trim_mod, "probe_media", mf), \
                mock.patch.object(trim_mod, "probe_keyframes", kf), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            with self.assertRaises(ValueError):
                trim_mod.do_trim(7, 2.0, 8.0, trash_original=True, rebuild=False)
        self.assertEqual(sorted(p.name for p in sb.clip_dir.iterdir()), [sb.src.name])
        self.assertFalse((sb.root / "_trash" / sb.src.name).exists())


# ---------------------------------------------------------------- Fix 6
class TestTrimProbeCache(unittest.TestCase):
    def setUp(self):
        self.sb = _TrimSandbox()
        self.sb.make()

    def tearDown(self):
        self.sb.cleanup()

    def test_repeated_get_trim_info_probes_once_then_reprobes_on_change(self):
        sb = self.sb
        counts = {}
        media, keyframes = sb.fake_probes(counts)
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes):
            trim_mod.get_trim_info(7)
            trim_mod.get_trim_info(7)
            self.assertEqual(counts.get("media"), 1)
            self.assertEqual(counts.get("keyframes"), 1)
            with open(sb.src, "ab") as f:
                f.write(b"more")
            os.utime(sb.src, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            trim_mod.get_trim_info(7)
            self.assertEqual(counts.get("media"), 2)
            self.assertEqual(counts.get("keyframes"), 2)

    def test_validated_info_skips_src_probes_in_do_trim(self):
        sb = self.sb
        counts = {}
        media, keyframes = sb.fake_probes(counts)

        def fake_run(src, dst, start, length, progress_cb=None):
            Path(dst).write_bytes(b"trimmed")

        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            # 1.4.5 (D144-2): the trusted path is the identity-bound info
            # from get_trim_info (probe-cache key attached internally).
            info = trim_mod.get_trim_info(7)
            counts.clear()
            trim_mod.do_trim(7, 2.0, 8.0, rebuild=False, validated_info=info)
        # No keyframe probe at all; media probed once (the output verify).
        self.assertEqual(counts.get("keyframes", 0), 0)
        self.assertEqual(counts.get("media"), 1)


class TestStartTrimGateBeforeProbe(unittest.TestCase):
    def test_busy_gate_returns_without_probing(self):
        sb = _TrimSandbox()
        sb.make()
        saved_jobs = dict(serve_index.TRIM_JOBS)
        serve_index.TRIM_JOBS.clear()
        serve_index.TRIM_JOBS["tjobX"] = {"job_id": "tjobX", "status": "running"}
        try:
            with mock.patch.object(trim_mod, "get_trim_info",
                                   side_effect=AssertionError("must not probe")) as probe:
                result = serve_index.start_trim(7, 2.0, 8.0, False)
            self.assertTrue(result["running"])
            self.assertFalse(result["started"])
            probe.assert_not_called()
        finally:
            serve_index.TRIM_JOBS.clear()
            serve_index.TRIM_JOBS.update(saved_jobs)
            sb.cleanup()


# ---------------------------------------------------------------- Fix 3
class _FakeProc:
    def __init__(self, rc=0):
        self.rc = rc

    def wait(self):
        return self.rc

    def poll(self):
        return self.rc


class TestSortOnceCage(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-sortonce-"))
        self.repo = self.td / "repo"
        self.lib = self.td / "CLIPS"
        (self.repo / "tools").mkdir(parents=True)
        (self.lib / "_inbox").mkdir(parents=True)
        (self.lib / "_inbox" / "clip.mp4").write_bytes(b"x")
        self.parent = self.td / "worker-parent"

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def _run(self, verify_ok=True, rc=0, model="opencode/test-model", store=None, fake_run=None):
        store = store if store is not None else {}

        def fake_popen(cmd, **kw):
            store["cmd"] = cmd
            store["kw"] = kw
            cwd = Path(kw["cwd"])
            store["cwd"] = cwd
            store["cage_existed"] = (cwd / "opencode.json").is_file()
            if fake_run:
                fake_run(cmd, kw, cwd)
            return _FakeProc(rc)

        with mock.patch.object(sort_once, "verify_worker_cage",
                               return_value=(verify_ok, "" if verify_ok else "cage missing")), \
                mock.patch.object(sort_once.subprocess, "Popen", fake_popen):
            with mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}, clear=False):
                rc_out, msg = sort_once.run_sort_once(
                    opencode_exe="fake-opencode", model=model,
                    worker_parent=self.parent, library=self.lib, repo=self.repo)
        return rc_out, msg, store

    def test_cli_spawn_caged_in_worker_dir(self):
        rc, msg, store = self._run()
        self.assertEqual(rc, 0, msg)
        self.assertIn("--auto", store["cmd"])
        self.assertEqual(store["cmd"][0], "fake-opencode")
        self.assertTrue(store["cage_existed"])
        self.assertEqual(store["cwd"].parent, self.parent)
        self.assertEqual(store["kw"]["cwd"], str(store["cwd"]))
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", store["kw"].get("env") or {})

    def test_cli_preflight_failure_never_spawns(self):
        rc, msg, store = self._run(verify_ok=False)
        self.assertEqual(rc, 2)
        self.assertIn("NOT", msg)
        self.assertNotIn("cmd", store)  # Popen never called

    def test_cli_crafted_filename_creates_no_marker(self):
        crafted = self.lib / "_inbox" / "evil-$(touch-pwned).mp4"
        crafted.write_bytes(b"x")
        marker = self.td / "pwned"

        def fake_worker(cmd, kw, cwd):
            # Simulated worker: records what it was spawned with, inside cwd.
            (cwd / "evidence.json").write_text(
                json.dumps({"cmd": cmd, "files": sorted(p.name for p in (self.lib / "_inbox").iterdir())}),
                encoding="utf-8")

        rc, msg, store = self._run(fake_run=fake_worker)
        self.assertEqual(rc, 0, msg)
        self.assertFalse(marker.exists())
        self.assertTrue((store["cwd"] / "opencode.json").is_file())
        evidence = json.loads((store["cwd"] / "evidence.json").read_text(encoding="utf-8"))
        self.assertIn(crafted.name, evidence["files"])

    def test_cmd_launcher_has_no_bare_auto_spawn(self):
        cmd_text = (Path(__file__).resolve().parent.parent / "Sort-New-Clips.cmd").read_text(encoding="utf-8")
        self.assertIn("sort_once.py", cmd_text)
        self.assertNotIn("--auto", cmd_text)
        self.assertNotIn("opencode run", cmd_text.lower())

    def test_shared_cage_machinery_identity(self):
        self.assertIs(serve_index.build_cage_config, worker_cage.build_cage_config)
        self.assertIs(sort_once.build_cage_config, worker_cage.build_cage_config)
        self.assertIs(serve_index.verify_worker_cage, worker_cage.verify_worker_cage)


# ---------------------------------------------------------------- Fix 4
class TestFindToolHardening(unittest.TestCase):
    def _exe(self, base, size=2 * 1024 * 1024):
        """Fixture exe at `base`. 1.4.5: Packages-tier candidates need a
        plausible size (>= 1 MB), so the default fixture is a sparse
        real-sized file; pass a tiny size for planted-stub cases."""
        p = Path(base) / f"ffprobe{EXE}"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            f.seek(max(0, size - 1))
            f.write(b"x")
        return p

    def _call(self, td, proj=None, lad=None, home=None):
        env = {"ProgramFiles": str(Path(td) / "pf-empty"),
               "ProgramW6432": str(Path(td) / "pf-empty")}
        with mock.patch.object(clip_common.shutil, "which", return_value=None), \
                mock.patch.dict(os.environ, env):
            return clip_common.find_tool(
                "ffprobe", project=proj or (Path(td) / "proj"),
                localappdata=lad or (Path(td) / "lad"),
                home=home or (Path(td) / "home"))

    def test_gyan_version_wins_over_attacker_and_older(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            old = self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_6.0_x64/bin")
            new = self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_7.1.1_x64/bin")
            self._exe(td / "lad/Microsoft/WinGet/Packages/ZZZ.Attacker_9.9/bin")
            got = self._call(td, lad=td / "lad")
            self.assertEqual(Path(got), new)
            self.assertNotEqual(Path(got), old)

    def test_tiny_fake_gyan_999_loses_to_real_gyan(self):
        # 1.4.5 (N4): a tiny planted Gyan.FFmpeg_999.0 stub fails the
        # Packages size floor and loses to the real-sized 7.1 install.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_999.0_x64/bin",
                      size=4)
            real = self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_7.1.1_x64/bin")
            self.assertEqual(Path(self._call(td, lad=td / "lad")), real)

    def test_tiny_zzz_only_loses_to_bundled(self):
        # 1.4.5 (N4): a planted-only tiny package no longer beats the
        # bundled project folders.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "lad/Microsoft/WinGet/Packages/ZZZ.Attacker_9.9/bin",
                      size=4)
            bundled = self._exe(td / "proj/tools/ffmpeg/bin")
            self.assertEqual(Path(self._call(td, proj=td / "proj", lad=td / "lad")),
                             bundled)

    def test_large_unparseable_package_loses_to_program_files(self):
        # 1.4.5 (N4 tier order): strict Gyan Packages sit before the known
        # dirs, but remaining/unparseable Packages sit after them -- a
        # real-sized ZZZ package beats bundled yet loses to Program Files.
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "lad/Microsoft/WinGet/Packages/ZZZ.Attacker_9.9/bin")
            pf_exe = self._exe(td / "pf/ffmpeg/bin")
            with mock.patch.object(clip_common.shutil, "which", return_value=None), \
                    mock.patch.dict(os.environ, {"ProgramFiles": str(td / "pf"),
                                                  "ProgramW6432": str(td / "pf-empty")}):
                got = clip_common.find_tool("ffprobe", project=td / "proj",
                                            localappdata=td / "lad", home=td / "home")
            self.assertEqual(Path(got), pf_exe)

    def test_links_beats_packages(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            link = self._exe(td / "lad/Microsoft/WinGet/Links")
            self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_7.1.1_x64/bin")
            self.assertEqual(Path(self._call(td, lad=td / "lad")), link)

    def test_bundled_only_when_no_system_side(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bundled = self._exe(td / "proj/tools/ffmpeg/bin")
            self.assertEqual(Path(self._call(td, proj=td / "proj", lad=td / "lad")), bundled)

    def test_system_side_beats_bundled(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "proj/tools/ffmpeg/bin")
            gyan = self._exe(td / "lad/Microsoft/WinGet/Packages/Gyan.FFmpeg_7.1.1_x64/bin")
            self.assertEqual(Path(self._call(td, proj=td / "proj", lad=td / "lad")), gyan)

    def test_program_files_beats_bundled(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "proj/tools/ffmpeg/bin")
            pf_exe = self._exe(td / "pf/ffmpeg/bin")
            with mock.patch.object(clip_common.shutil, "which", return_value=None), \
                    mock.patch.dict(os.environ, {"ProgramFiles": str(td / "pf"),
                                                  "ProgramW6432": str(td / "pf-empty")}):
                got = clip_common.find_tool("ffprobe", project=td / "proj",
                                            localappdata=td / "lad", home=td / "home")
            self.assertEqual(Path(got), pf_exe)

    def test_bare_bundled_file_and_not_found_shape(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            self._exe(td / "proj/tools")  # bare tools/<exe>: not searched
            with self.assertRaises(RuntimeError) as cm:
                self._call(td, proj=td / "proj", lad=td / "lad")
            self.assertIn("not found", str(cm.exception))
            self.assertIn("winget", str(cm.exception))

    def test_share_uses_shared_find_tool(self):
        self.assertIs(share.find_tool, clip_common.find_tool)


# ---------------------------------------------------------------- Fix 5
class _FakeResp:
    def __init__(self, data):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        if n is None or n < 0:
            return self._data
        return self._data[:n]


class TestParseVersionGuard(unittest.TestCase):
    def test_giant_component_rejected(self):
        self.assertIsNone(clip_common.parse_version("v" + "9" * 5000))
        self.assertIsNone(clip_common.parse_version("1." + "9" * 10))
        self.assertEqual(clip_common.parse_version("123456789.1"), (123456789, 1))

    def test_non_string_and_garbage_survive(self):
        self.assertIsNone(clip_common.parse_version(123))
        self.assertIsNone(clip_common.parse_version(None))
        self.assertFalse(clip_common.is_newer_version("v" + "9" * 5000))
        groups = clip_common.group_release_notes(
            [{"tag_name": "v" + "9" * 5000, "body": "- x"}, "junk",
             {"tag_name": 5, "body": "- y"}, {"tag_name": "v9.9.9", "body": "- z"}])
        self.assertTrue(all(isinstance(g, dict) for g in groups))


class TestUpdateFetchHardening(unittest.TestCase):
    def setUp(self):
        _reset_update_caches()

    def tearDown(self):
        _reset_update_caches()

    def test_read_bounded_cap(self):
        with self.assertRaises(ValueError):
            serve_index._read_bounded(_FakeResp(b"x" * 11), limit=10)
        self.assertEqual(serve_index._read_bounded(_FakeResp(b"x" * 10), limit=10), b"x" * 10)

    def test_malformed_release_json_fails_plainly(self):
        payload = json.dumps({"tag_name": 123, "assets": ["x"]}).encode()

        def fake_urlopen(req, timeout=6):
            return _FakeResp(payload)

        with mock.patch.object(serve_index.urllib.request, "urlopen", fake_urlopen):
            result = serve_index.fetch_latest_release(force=True)
        self.assertFalse(result["ok"])
        self.assertIn("error", result)

    def test_giant_version_tag_fails_plainly_no_crash(self):
        payload = json.dumps({"tag_name": "v" + "9" * 5000, "assets": []}).encode()

        def fake_urlopen(req, timeout=6):
            return _FakeResp(payload)

        with mock.patch.object(serve_index.urllib.request, "urlopen", fake_urlopen):
            result = serve_index.fetch_latest_release(force=True)
        # Parses as a release envelope but is never "newer" -- no crash.
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["update_available"])

    def test_oversize_release_json_fails_plainly(self):
        payload = b"x" * (serve_index.UPDATE_JSON_MAX_BYTES + 1)

        def fake_urlopen(req, timeout=6):
            return _FakeResp(payload)

        with mock.patch.object(serve_index.urllib.request, "urlopen", fake_urlopen):
            result = serve_index.fetch_latest_release(force=True)
        self.assertFalse(result["ok"])
        self.assertIn("too large", result["error"])

    def test_negative_cache_one_fetch_then_force_bypass(self):
        calls = []

        def boom(req, timeout=6):
            calls.append(1)
            raise OSError("offline")

        with mock.patch.object(serve_index.urllib.request, "urlopen", boom):
            r1 = serve_index.fetch_latest_release()
            r2 = serve_index.fetch_latest_release()
            self.assertEqual(len(calls), 1)  # second call served by negative cache
            self.assertFalse(r1["ok"])
            self.assertFalse(r2["ok"])
            serve_index.fetch_latest_release(force=True)
            self.assertEqual(len(calls), 2)  # force bypasses

    def test_download_cap_by_declared_size(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "big.zip"
            calls = []

            class ChunkResp:
                def __init__(self):
                    self._chunks = [b"x" * 8, b"y" * 8]

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, n=-1):
                    return self._chunks.pop(0) if self._chunks else b""

            def fake_urlopen(req, timeout=120):
                calls.append(1)
                return ChunkResp()

            with mock.patch.object(serve_index.urllib.request, "urlopen", fake_urlopen):
                with self.assertRaises(ValueError):
                    serve_index._download_file("https://example.test/a.zip", dest, expected_size=10)
            self.assertFalse(dest.exists())  # no partial file left behind

            with mock.patch.object(serve_index.urllib.request, "urlopen", fake_urlopen):
                with self.assertRaises(ValueError):
                    serve_index._download_file("https://example.test/a.zip", dest, max_bytes=4)
            self.assertFalse(dest.exists())


class TestShareBoundedResponse(unittest.TestCase):
    def test_oversize_catbox_response_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            fpath = Path(td) / "clip.mp4"
            fpath.write_bytes(b"x" * 100)

            class FakeResp:
                status = 200

                def read(self, n=-1):
                    return b"y" * 11

            class FakeConn:
                def request(self, *a, **k):
                    pass

                def send(self, data):
                    pass

                def getresponse(self):
                    return FakeResp()

                def close(self):
                    pass

            with mock.patch.object(share, "RESPONSE_MAX_BYTES", 10), \
                    mock.patch.object(share.http.client, "HTTPSConnection", lambda *a, **k: FakeConn()):
                with self.assertRaises(RuntimeError) as cm:
                    share._multipart_upload("https://catbox.moe/user/api.php", fpath, [], "fileToUpload")
            self.assertIn("too large", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
