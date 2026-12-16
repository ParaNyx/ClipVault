"""Regression tests for the 1.4.5 micro-hardening batch (diff-review leftovers).

D144-1 https-only share URLs, D144-2 validated_info identity binding,
D144-3 probe-cache single-flight, N4 find_tool tier refinement (fixtures
in test_fix144_security.TestFindToolHardening), N6 last-sort union merge,
NV144-1 csv_safe unicode formula neutralisation, D144-4 sort_once spawn
errors plain, plus the apply_update._parse_ver giant-digit guard test.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import apply_update  # noqa: E402
import build_index  # noqa: E402
import clip_common  # noqa: E402
import sort_once  # noqa: E402
import trim as trim_mod  # noqa: E402


# ---------------------------------------------------------------- D144-1
class TestHttpsOnlyShares(unittest.TestCase):
    def test_safe_http_url_https_only(self):
        self.assertEqual(build_index.safe_http_url("https://files.catbox.moe/x.mp4"),
                         "https://files.catbox.moe/x.mp4")
        for bad in ("http://files.catbox.moe/x.mp4", "http://example.test/x",
                    "HTTP://example.test/x", "javascript:alert(1)",
                    "data:text/html,hi", "//example.test/x", "https://", "", None, 7):
            self.assertEqual(build_index.safe_http_url(bad), "", bad)

    def test_sanitized_shares_drops_http_keeps_https(self):
        out = build_index.sanitized_shares([
            {"url": "http://files.catbox.moe/dropped.mp4"},
            {"url": "javascript:alert(1)"},
            {"url": "https://files.catbox.moe/kept.mp4", "compressed": True},
            "not-a-dict",
        ])
        self.assertEqual([s["url"] for s in out], ["https://files.catbox.moe/kept.mp4"])
        self.assertTrue(out[0]["compressed"])

    def test_js_share_sinks_https_only(self):
        text = (Path(__file__).resolve().parent.parent / "tools" / "build_index.py"
                ).read_text(encoding="utf-8")
        render_block = text.split("function renderShares", 1)[1].split("let sharePoll", 1)[0]
        poll_block = text.split("async function pollShare", 1)[1].split("function openLb", 1)[0]
        for block, label in ((render_block, "renderShares"), (poll_block, "pollShare")):
            self.assertIn("u.protocol==='https:'", block, label)
            self.assertNotIn("http:", block.replace("https:", ""), label)

    def test_generated_html_drops_http_share_keeps_https(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_root = root / "CLIPS"
            lib_root.mkdir()
            lib = {
                "version": 1,
                "clips": [
                    {"id": 1, "game": "DayZ", "status": "sorted",
                     "filename": "http-clip.mp4", "rel_path": "http-clip.mp4",
                     "date": "2026-01-01 10:00:00", "duration": 30, "size": 1000,
                     "slug": "http-clip", "description": "A perfectly normal description for testing.",
                     "source": "tester",
                     "shares": [{"url": "http://files.catbox.moe/http-only.mp4"}]},
                    {"id": 2, "game": "DayZ", "status": "sorted",
                     "filename": "https-clip.mp4", "rel_path": "https-clip.mp4",
                     "date": "2026-01-02 10:00:00", "duration": 30, "size": 1000,
                     "slug": "https-clip", "description": "Another perfectly normal description here.",
                     "source": "tester",
                     "shares": [{"url": "http://files.catbox.moe/dropped.mp4"},
                                {"url": "https://files.catbox.moe/kept.mp4"}]},
                ],
                "playlists": [], "game_colors": {}, "game_order": [],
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
            html = (root / "index.html").read_text(encoding="utf-8")
        self.assertIn("https://files.catbox.moe/kept.mp4", html)
        self.assertNotIn("http-only.mp4", html)
        self.assertNotIn("dropped.mp4", html)
        # Exactly one rendered cardlink (the https clip); http-only clip has none.
        self.assertEqual(html.count('class="cardlink"'), 1)
        self.assertIn('class="cardlink" href="https://files.catbox.moe/kept.mp4"', html)


# ---------------------------------------------------------------- NV144-1
class TestCsvSafeUnicode(unittest.TestCase):
    def test_unicode_prefix_formulas_neutralised(self):
        cases = {
            "\ufeff=cmd": "'=cmd",
            "\u200b+2+2": "'+2+2",
            "\u00a0=cmd": "'=cmd",
            "\u3000=cmd": "'=cmd",
            "\u2003@cmd": "'@cmd",
            "\x85=cmd": "'=cmd",
            "\ufeff\u200b -note": "'-note",
        }
        for bad, expected in cases.items():
            self.assertEqual(build_index.csv_safe(bad), expected, repr(bad))

    def test_legit_leading_space_text_preserved_exactly(self):
        for good in (" leading space kept", "\u00a0hello there", "\ufeffDayZ clip",
                     "DayZ clip", "\u200bplain text", "", "  indented note - dash inside"):
            self.assertEqual(build_index.csv_safe(good), good, repr(good))
        self.assertEqual(build_index.csv_safe(None), "")
        self.assertEqual(build_index.csv_safe(42), "42")


# ---------------------------------------------------------------- N6 union
class TestLastSortUnion(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="cv-lastsort145-")
        self.saved_tools = clip_common.TOOLS
        clip_common.TOOLS = Path(self.td) / "tools"
        clip_common.TOOLS.mkdir(parents=True)
        self.path = clip_common.TOOLS / "last-sort.json"

    def tearDown(self):
        clip_common.TOOLS = self.saved_tools
        shutil.rmtree(self.td, ignore_errors=True)

    def _seed(self, ids, ts):
        self.path.write_text(json.dumps(
            {"ts": ts.isoformat(timespec="seconds"), "ids": ids, "label": "seed"}),
            encoding="utf-8")

    def _read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_successive_writes_union_existing_first_deduped(self):
        clip_common.write_last_sort([1, 2], "sort")
        clip_common.write_last_sort([2, 3], "trimmed copy")
        data = self._read()
        self.assertEqual(data["ids"], [1, 2, 3])
        self.assertEqual(data["label"], "trimmed copy")
        self.assertEqual(list(clip_common.TOOLS.glob("*.tmp.*")), [])

    def test_expired_existing_replaced_not_merged(self):
        self._seed([9, 10], datetime.now() - timedelta(hours=25))
        clip_common.write_last_sort([3], "trimmed copy")
        self.assertEqual(self._read()["ids"], [3])

    def test_future_dated_existing_replaced_not_merged(self):
        self._seed([9, 10], datetime.now() + timedelta(days=7))
        clip_common.write_last_sort([3], "trimmed copy")
        self.assertEqual(self._read()["ids"], [3])

    def test_within_skew_existing_merges_and_ts_updates_to_now(self):
        self._seed([9], datetime.now() - timedelta(hours=1))
        clip_common.write_last_sort([3], "trimmed copy")
        data = self._read()
        self.assertEqual(data["ids"], [9, 3])
        age = (datetime.now() - datetime.fromisoformat(data["ts"])).total_seconds()
        self.assertLess(abs(age), 10)

    def test_cap_keeps_latest_200(self):
        self._seed(list(range(1, 151)), datetime.now())
        clip_common.write_last_sort(list(range(151, 251)), "trimmed copy")
        ids = self._read()["ids"]
        self.assertEqual(len(ids), 200)
        self.assertEqual(ids[0], 51)
        self.assertEqual(ids[-1], 250)


# ---------------------------------------------------------------- trim sandbox
class _TrimSandbox:
    def make(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-trim145-"))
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
        }], "playlists": [], "game_colors": {}, "game_order": []}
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

    def fake_probes(self, counts=None, delay=0.0):
        lock = threading.Lock()

        def bump(kind):
            if counts is not None:
                with lock:
                    counts[kind] = counts.get(kind, 0) + 1
            if delay:
                time.sleep(delay)

        def fake_media(path):
            bump("media")
            dur = 12.0 if Path(path).name == self.src.name else 6.0
            return {"duration": dur, "codec": "h264", "format": "mp4",
                    "size": Path(path).stat().st_size if Path(path).is_file() else 10}

        def fake_keyframes(path):
            bump("keyframes")
            return [float(x) for x in range(0, 13, 2)]

        return fake_media, fake_keyframes


def _fake_run_factory(calls):
    def fake_run(src, dst, start, length, progress_cb=None):
        calls.append((start, length))
        Path(dst).write_bytes(b"trimmed")
    return fake_run


# ---------------------------------------------------------------- D144-2
class TestValidatedInfoIdentity(unittest.TestCase):
    def setUp(self):
        self.sb = _TrimSandbox()
        self.sb.make()

    def tearDown(self):
        self.sb.cleanup()

    def test_bogus_999_validated_info_cannot_register_out_of_range(self):
        sb = self.sb
        counts, calls = {}, []
        media, keyframes = sb.fake_probes(counts)
        bogus = {"duration": 999.0,
                 "keyframes": [float(x) for x in range(0, 1000, 2)]}
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", _fake_run_factory(calls)):
            with self.assertRaises(ValueError) as cm:
                trim_mod.do_trim(7, 500.0, 600.0, rebuild=False, validated_info=bogus)
        self.assertIn("outside the clip", str(cm.exception))
        self.assertEqual(calls, [])  # ffmpeg never ran
        self.assertEqual(len(sb.lib_on_disk()["clips"]), 1)
        self.assertEqual(sorted(p.name for p in sb.clip_dir.iterdir()), [sb.src.name])

    def test_tampered_duration_with_real_key_still_rejected(self):
        sb = self.sb
        counts, calls = {}, []
        media, keyframes = sb.fake_probes(counts)
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", _fake_run_factory(calls)):
            info = trim_mod.get_trim_info(7)
            tampered = {**info, "duration": 999.0,
                        "keyframes": [float(x) for x in range(0, 1000, 2)]}
            with self.assertRaises(ValueError) as cm:
                trim_mod.do_trim(7, 500.0, 600.0, rebuild=False, validated_info=tampered)
        self.assertIn("outside the clip", str(cm.exception))
        self.assertEqual(calls, [])
        self.assertEqual(len(sb.lib_on_disk()["clips"]), 1)

    def test_matching_validated_info_zero_keyframe_probes(self):
        sb = self.sb
        counts, calls = {}, []
        media, keyframes = sb.fake_probes(counts)
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", _fake_run_factory(calls)):
            info = trim_mod.get_trim_info(7)
            self.assertIn("_probe_cache_key", info)
            counts.clear()
            result = trim_mod.do_trim(7, 2.0, 8.0, rebuild=False, validated_info=info)
        self.assertTrue(result["ok"])
        self.assertEqual(counts.get("keyframes", 0), 0)
        self.assertEqual(counts.get("media"), 1)  # output verify only

    def test_stale_key_after_file_change_reprobes_authoritatively(self):
        sb = self.sb
        counts, calls = {}, []
        media, keyframes = sb.fake_probes(counts)
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", _fake_run_factory(calls)):
            info = trim_mod.get_trim_info(7)
            with open(sb.src, "ab") as f:
                f.write(b"changed")
            os.utime(sb.src, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            counts.clear()
            result = trim_mod.do_trim(7, 2.0, 8.0, rebuild=False, validated_info=info)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(counts.get("keyframes", 0), 1)  # re-probed, not trusted

    def test_cache_cleared_matching_key_reprobes_authoritatively(self):
        sb = self.sb
        counts, calls = {}, []
        media, keyframes = sb.fake_probes(counts)
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes), \
                mock.patch.object(trim_mod, "run_ffmpeg_trim", _fake_run_factory(calls)):
            info = trim_mod.get_trim_info(7)
            trim_mod.clear_probe_cache()
            counts.clear()
            result = trim_mod.do_trim(7, 2.0, 8.0, rebuild=False, validated_info=info)
        self.assertTrue(result["ok"])
        self.assertEqual(counts.get("keyframes"), 1)


# ---------------------------------------------------------------- D144-3
class TestProbeSingleFlight(unittest.TestCase):
    def setUp(self):
        self.sb = _TrimSandbox()
        self.sb.make()

    def tearDown(self):
        self.sb.cleanup()

    def test_concurrent_same_file_coalesces_to_one_probe_round(self):
        sb = self.sb
        counts = {}
        media, keyframes = sb.fake_probes(counts, delay=0.3)
        barrier = threading.Barrier(5)
        results, errors = [], []

        def worker():
            try:
                barrier.wait(timeout=10)
                results.append(trim_mod.get_trim_info(7))
            except Exception as e:  # pragma: no cover
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        with mock.patch.object(trim_mod, "probe_media", media), \
                mock.patch.object(trim_mod, "probe_keyframes", keyframes):
            for t in threads:
                t.start()
            barrier.wait(timeout=10)
            for t in threads:
                t.join(timeout=20)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r["duration"] == 12.0 for r in results))
        self.assertEqual(counts.get("media"), 1)
        self.assertEqual(counts.get("keyframes"), 1)

    def test_different_files_probe_independently(self):
        sb = self.sb
        counts = {}
        media, _kf = sb.fake_probes(counts)
        other = sb.clip_dir / "other-clip.mp4"
        other.write_bytes(b"other-bytes")
        per_path = {}

        def counting_media(path):
            per_path[str(path)] = per_path.get(str(path), 0) + 1
            return media(path)

        with mock.patch.object(trim_mod, "probe_media", counting_media):
            trim_mod.probe_media_cached(sb.src)
            trim_mod.probe_media_cached(other)
            trim_mod.probe_media_cached(sb.src)
            trim_mod.probe_media_cached(other)
        self.assertEqual(per_path[str(sb.src.resolve())], 1)
        self.assertEqual(per_path[str(other.resolve())], 1)


# ---------------------------------------------------------------- D144-4
class TestSortOnceSpawnErrors(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-sortonce145-"))
        self.repo = self.td / "repo"
        self.lib = self.td / "CLIPS"
        (self.repo / "tools").mkdir(parents=True)
        (self.lib / "_inbox").mkdir(parents=True)
        (self.lib / "_inbox" / "clip.mp4").write_bytes(b"x")
        self.parent = self.td / "worker-parent"

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def test_spawn_oserror_plain_rc2_no_traceback(self):
        calls = []

        def boom_popen(cmd, **kw):
            calls.append(cmd)
            raise FileNotFoundError(2, "No such file or directory", "bogus-opencode")

        with mock.patch.object(sort_once, "verify_worker_cage",
                               return_value=(True, "")), \
                mock.patch.object(sort_once.subprocess, "Popen", boom_popen):
            rc, msg = sort_once.run_sort_once(
                opencode_exe="bogus-opencode", model="opencode/test-model",
                worker_parent=self.parent, library=self.lib, repo=self.repo)
        self.assertEqual(rc, 2)
        self.assertIn("could not be started", msg)
        self.assertNotIn("Traceback", msg)
        self.assertNotIn("\n", msg)
        self.assertEqual(len(calls), 1)  # same exe would fail the fallback too

    def test_main_spawn_oserror_plain_stderr_rc2(self):
        def boom_popen(cmd, **kw):
            raise OSError("bogus CLI vanished")

        err = io.StringIO()
        with mock.patch.object(sort_once, "verify_worker_cage",
                               return_value=(True, "")), \
                mock.patch.object(sort_once.subprocess, "Popen", boom_popen), \
                mock.patch.object(sort_once, "INBOX", self.lib / "_inbox"), \
                mock.patch.object(sort_once, "LIBRARY", self.lib), \
                mock.patch.object(sort_once, "PROJECT", self.repo), \
                mock.patch.object(sort_once, "SORT_WORKER_PARENT", self.parent):
            with redirect_stderr(err):
                rc = sort_once.main(["--opencode-exe", "bogus-opencode",
                                     "--model", "default"])
        out = err.getvalue()
        self.assertEqual(rc, 2)
        self.assertIn("could not be started", out)
        self.assertNotIn("Traceback", out)


# ---------------------------------------------------------------- test-gap fill
class TestApplyUpdateParseVerGuard(unittest.TestCase):
    def test_giant_digit_and_non_string_rejected_no_crash(self):
        self.assertIsNone(apply_update._parse_ver("v" + "9" * 5000))
        self.assertIsNone(apply_update._parse_ver("1." + "9" * 10))
        self.assertIsNone(apply_update._parse_ver(None))
        self.assertIsNone(apply_update._parse_ver(123))
        self.assertIsNone(apply_update._parse_ver("\u00b2.3"))
        self.assertEqual(apply_update._parse_ver("v1.4.4"), (1, 4, 4))
        self.assertEqual(apply_update._parse_ver("123456789.1"), (123456789, 1))


if __name__ == "__main__":
    unittest.main()
