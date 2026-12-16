"""Sorter worker lockdown rework: free-model chain + pre-progress-only switch.

Adapted from the rolled-back v1.4.6/v1.4.7 hotfix (reference only), with the
known flaws fixed and pinned by tests:
- the 429 matcher requires limit/HTTP context (bare \b429\b never triggers);
- model switching happens ONLY before any progress marker - once progress
  commits, the supervisor never respawns in the same workdir;
- tree kill via taskkill /T with a proc.kill() fallback (fakes);
- log watching is incremental (per-attempt offsets, capped reads).
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import serve_index


class _FakeProc:
    def __init__(self, rc=None, pid=None):
        self.rc = rc
        self.pid = pid
        self.killed = False
        self.waited = False

    def poll(self):
        return -9 if self.killed and self.rc is None else self.rc

    def wait(self, timeout=None):
        self.waited = True
        return self.rc if self.rc is not None else -9

    def kill(self):
        self.killed = True


class TestSorterModelChain(unittest.TestCase):
    def test_auto_never_includes_opencode_default(self):
        with mock.patch.object(serve_index, "list_available_models",
                               return_value=["opencode/muse-ember-1.1-free",
                                             "opencode/big-pickle"]), \
             mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}):
            chain = serve_index.sorter_model_chain("exe", None)
        self.assertNotIn(None, chain)
        self.assertEqual(chain[0], "opencode/muse-ember-1.1-free")
        self.assertNotIn("opencode/big-pickle", chain)

    def test_auto_with_no_free_model_refuses(self):
        with mock.patch.object(serve_index, "list_available_models",
                               return_value=["opencode/big-pickle", "anthropic/claude-opus"]), \
             mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}):
            chain = serve_index.sorter_model_chain("exe", None)
        self.assertEqual(chain, [])

    def test_pin_is_first_then_free_fallback(self):
        with mock.patch.object(serve_index, "list_available_models",
                               return_value=["opencode/subq-savant-1.4-free"]), \
             mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}):
            chain = serve_index.sorter_model_chain("exe", "anthropic/claude-opus")
        self.assertEqual(chain[0], "anthropic/claude-opus")
        self.assertIn("opencode/subq-savant-1.4-free", chain)

    def test_explicit_default_still_tries_default_first(self):
        with mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": "default"}), \
             mock.patch.object(serve_index, "list_available_models",
                               return_value=["opencode/subq-savant-1.4-free"]):
            chain = serve_index.sorter_model_chain("exe", None)
        self.assertEqual(chain[0], None)
        self.assertIn("opencode/subq-savant-1.4-free", chain)

    def test_chain_capped(self):
        with mock.patch.object(serve_index, "list_available_models",
                               return_value=list(serve_index.SORTER_MODEL_PREFERENCES)), \
             mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}):
            chain = serve_index.sorter_model_chain("exe", "opencode/muse-ember-1.1-free")
        self.assertLessEqual(len(chain), serve_index.SORT_MAX_MODEL_ATTEMPTS)

    def test_every_auto_candidate_is_a_preference(self):
        with mock.patch.object(serve_index, "list_available_models", return_value=[]), \
             mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}):
            chain = serve_index.sorter_model_chain("exe", None)
        for m in chain:
            self.assertIn(m, serve_index.SORTER_MODEL_PREFERENCES)


class TestWorkerLogRegexes(unittest.TestCase):
    def test_free_limit_matches_the_real_error(self):
        for text in ("FreeUsageLimitError",
                     "Free usage limit reached. Connect a provider or subscribe to OpenCode Go",
                     "muse-ember-1.1 free usage limit reached",
                     "HTTP 429 Too Many Requests",
                     "status 429",
                     "429 Too Many Requests",
                     "error 429: too many requests",
                     "rate limit exceeded",
                     "Rate limited"):
            self.assertTrue(serve_index.FREE_LIMIT_RE.search(text), text)

    def test_bare_429_counts_never_trigger(self):
        # Regression guard (subq flaw a): a bare 429 in clip counts or
        # timestamps must not kill a healthy worker.
        for text in ("429 frames extracted",
                     "processed 1429 clips",
                     "2026-12-16 04:29:11 sorter ok",
                     "c429 SORTED DayZ/2026-12/x.mp4",
                     "429"):
            self.assertFalse(serve_index.FREE_LIMIT_RE.search(text), text)

    def test_unusable_matches_capability_and_availability(self):
        for text in ("does not support image input",
                     "Upstream request failed: Model is unavailable.",
                     "invalid model",
                     "model not found"):
            self.assertTrue(serve_index.MODEL_UNUSABLE_RE.search(text), text)

    def test_progress_markers(self):
        for text in ("WORKDIR=C:\\Temp\\abc",
                     "frames: 20 jobs, fails=0",
                     "REDESCRIBE_READY clips=1 workdir=x",
                     "c001 SORTED DayZ/2026-12/x.mp4",
                     "c002 REVIEW _review/y.mp4"):
            self.assertTrue(serve_index.WORKER_PROGRESS_RE.search(text), text)

    def test_normal_log_is_not_flagged(self):
        text = ("sorter model: opencode/subq-savant-1.4-free (auto)\n"
                "cage verified: C:\\x\\opencode.json\n"
                "429 frames extracted\n")
        self.assertFalse(serve_index.FREE_LIMIT_RE.search(text))
        self.assertFalse(serve_index.MODEL_UNUSABLE_RE.search(text))
        self.assertFalse(serve_index.WORKER_PROGRESS_RE.search(text))


class TestWatchWorker(unittest.TestCase):
    def _log(self, td, text=""):
        p = Path(td) / "w.log"
        p.write_text(text, encoding="utf-8")
        return p

    def test_stale_rate_limit_before_offset_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "Free usage limit reached\n")
            base = log.stat().st_size
            with mock.patch.object(serve_index, "SORT_NO_PROGRESS_SEC", 30), \
                 mock.patch.object(serve_index, "SORT_WORKER_MAX_SEC", 30):
                outcome = serve_index._watch_worker(_FakeProc(rc=0), log, base, poll_sec=0.01)
        self.assertEqual(outcome, "exit")

    def test_new_rate_limit_triggers_unusable_after_grace(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "")
            with open(log, "a", encoding="utf-8") as f:
                f.write("Free usage limit reached. Free models work in OpenCode")
            with mock.patch.object(serve_index, "SORT_RATE_LIMIT_GRACE_SEC", 0.05), \
                 mock.patch.object(serve_index, "SORT_NO_PROGRESS_SEC", 30), \
                 mock.patch.object(serve_index, "SORT_WORKER_MAX_SEC", 30):
                outcome = serve_index._watch_worker(_FakeProc(rc=None), log, 0, poll_sec=0.01)
        self.assertEqual(outcome, "unusable")

    def test_bare_429_does_not_trigger_unusable(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "429 frames extracted\n")
            with mock.patch.object(serve_index, "SORT_RATE_LIMIT_GRACE_SEC", 0.05), \
                 mock.patch.object(serve_index, "SORT_NO_PROGRESS_SEC", 30), \
                 mock.patch.object(serve_index, "SORT_WORKER_MAX_SEC", 30):
                outcome = serve_index._watch_worker(_FakeProc(rc=0), log, 0, poll_sec=0.01)
        self.assertEqual(outcome, "exit")

    def test_progress_text_commits(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "WORKDIR=C:\\Temp\\x\n")
            with mock.patch.object(serve_index, "SORT_NO_PROGRESS_SEC", 30), \
                 mock.patch.object(serve_index, "SORT_WORKER_MAX_SEC", 30):
                outcome = serve_index._watch_worker(_FakeProc(rc=None), log, 0, poll_sec=0.01)
        self.assertEqual(outcome, "progress")

    def test_silent_worker_times_out(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "")
            with mock.patch.object(serve_index, "SORT_NO_PROGRESS_SEC", 0.05), \
                 mock.patch.object(serve_index, "SORT_WORKER_MAX_SEC", 30):
                outcome = serve_index._watch_worker(_FakeProc(rc=None), log, 0, poll_sec=0.01)
        self.assertEqual(outcome, "timeout")

    def test_read_log_from_reads_only_new_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            log = self._log(td, "aaaaabbbbb")
            text, off = serve_index._read_log_from(log, 5)
            self.assertEqual(text, "bbbbb")
            self.assertEqual(off, 10)
            text, off = serve_index._read_log_from(log, 10)
            self.assertEqual(text, "")
            # Truncated file: offset resets to a tail window, no stall.
            log.write_text("cc", encoding="utf-8")
            text, off = serve_index._read_log_from(log, 10)
            self.assertTrue(text.endswith("cc") or text == "cc")
            self.assertLessEqual(off, 2)


class TestKillProcTree(unittest.TestCase):
    def test_windows_uses_taskkill_tree_first(self):
        proc = _FakeProc(rc=None, pid=4242)
        seen = {}

        class R:
            returncode = 0

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen["kw"] = kw
            return R()

        with mock.patch.object(serve_index.os, "name", "nt"), \
             mock.patch.object(serve_index.subprocess, "run", fake_run):
            serve_index._kill_proc(proc)
        self.assertEqual(seen["cmd"], ["taskkill", "/PID", "4242", "/T", "/F"])
        self.assertIs(seen["kw"]["creationflags"], serve_index.NO_WINDOW_FLAGS)
        self.assertFalse(proc.killed)  # tree kill sufficed - no proc.kill()
        self.assertTrue(proc.waited)

    def test_taskkill_failure_falls_back_to_kill(self):
        proc = _FakeProc(rc=None, pid=4242)

        class R:
            returncode = 1

        with mock.patch.object(serve_index.os, "name", "nt"), \
             mock.patch.object(serve_index.subprocess, "run", return_value=R()):
            serve_index._kill_proc(proc)
        self.assertTrue(proc.killed)
        self.assertTrue(proc.waited)

    def test_missing_pid_falls_back_and_never_raises(self):
        proc = _FakeProc(rc=None, pid=None)
        serve_index._kill_proc(proc)  # must not raise
        self.assertTrue(proc.killed)
        serve_index._kill_proc(None)  # must not raise


class TestStartSortRefusal(unittest.TestCase):
    def setUp(self):
        serve_index.JOBS.clear()

    def tearDown(self):
        serve_index.JOBS.clear()

    def test_refuses_when_no_free_model(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(serve_index, "TOOLS", Path(td)), \
                 mock.patch.object(serve_index, "inbox_status",
                                   return_value={"ready": [{"name": "a.mp4"}], "writing": []}), \
                 mock.patch.object(serve_index, "find_opencode_cli", return_value="fake-opencode"), \
                 mock.patch.object(serve_index, "resolve_sorter_model", return_value=(None, "default")), \
                 mock.patch.object(serve_index, "list_available_models",
                                   return_value=["opencode/big-pickle"]), \
                 mock.patch.dict(os.environ, {"CLIPVAULT_SORTER_MODEL": ""}), \
                 mock.patch.object(serve_index.subprocess, "Popen",
                                   side_effect=AssertionError("must not spawn")):
                result = serve_index.start_sort_job()
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("started"))
        self.assertIn("free", result["message"].lower())
        self.assertEqual(serve_index.JOBS, {})


class TestSortStatusSupervised(unittest.TestCase):
    def setUp(self):
        serve_index.JOBS.clear()

    def tearDown(self):
        serve_index.JOBS.clear()

    def test_exited_proc_still_reports_running_while_supervisor_alive(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "x.log"
            log.write_text("", encoding="utf-8")
            serve_index.JOBS["j1"] = {"id": "j1", "proc": _FakeProc(rc=1), "log_path": str(log),
                                      "status": "running", "supervisor_alive": True,
                                      "started_at": "x", "exit_code": None,
                                      "model": "opencode/x-free"}
            st = serve_index.sort_status("j1")
            self.assertEqual(st["status"], "running")
            self.assertEqual(st["model"], "opencode/x-free")
            serve_index.JOBS["j1"]["supervisor_alive"] = False
            st = serve_index.sort_status("j1")
            self.assertEqual(st["status"], "failed")
            self.assertEqual(st["exit_code"], 1)


class TestSupervisorSwitching(unittest.TestCase):
    def setUp(self):
        serve_index.JOBS.clear()
        self.td = tempfile.TemporaryDirectory()
        self.log = Path(self.td.name) / "w.log"
        self.log.write_text("", encoding="utf-8")

    def tearDown(self):
        serve_index.JOBS.clear()
        self.td.cleanup()

    def _job(self, proc):
        serve_index.JOBS["j"] = {"id": "j", "proc": proc, "log_path": str(self.log),
                                 "status": "running", "supervisor_alive": True,
                                 "attempt_offset": 0, "model": "opencode/a-free"}

    def test_switches_to_next_model_after_rate_limit(self):
        proc1, proc2 = _FakeProc(rc=None), _FakeProc(rc=0)
        self._job(proc1)
        spawned = []

        def fake_spawn(exe, work_dir, logf, title, prompt, model):
            spawned.append(model)
            return proc2

        def watch(proc, log_path, base, poll_sec=2.0):
            return "unusable" if proc is proc1 else "progress"

        with mock.patch.object(serve_index, "_watch_worker", watch), \
             mock.patch.object(serve_index, "_spawn_worker", fake_spawn), \
             mock.patch.object(serve_index, "_kill_proc", lambda p: None):
            serve_index._supervise_worker("j", "exe", Path(self.td.name), self.log,
                                          ["opencode/b-free"], "t", "p")
        self.assertEqual(spawned, ["opencode/b-free"])
        job = serve_index.JOBS["j"]
        self.assertEqual(job["model"], "opencode/b-free")
        self.assertEqual(job["status"], "done")
        self.assertFalse(job["supervisor_alive"])

    def test_no_switch_after_progress_commits(self):
        # Subq flaw (b): once progress commits, a failure must NOT respawn
        # in the same workdir (duplicate moves/records risk).
        proc1 = _FakeProc(rc=1)
        self._job(proc1)
        spawned = []

        def fake_spawn(exe, work_dir, logf, title, prompt, model):
            spawned.append(model)
            return _FakeProc(rc=0)

        with mock.patch.object(serve_index, "_watch_worker", return_value="progress"), \
             mock.patch.object(serve_index, "_spawn_worker", fake_spawn), \
             mock.patch.object(serve_index, "_kill_proc", lambda p: None):
            serve_index._supervise_worker("j", "exe", Path(self.td.name), self.log,
                                          ["opencode/b-free"], "t", "p")
        self.assertEqual(spawned, [])
        job = serve_index.JOBS["j"]
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["exit_code"], 1)
        self.assertFalse(job["supervisor_alive"])

    def test_exhausted_candidates_fail_with_plain_error(self):
        proc1 = _FakeProc(rc=None)
        self._job(proc1)
        with mock.patch.object(serve_index, "_watch_worker", return_value="unusable"), \
             mock.patch.object(serve_index, "_kill_proc", lambda p: None):
            serve_index._supervise_worker("j", "exe", Path(self.td.name), self.log,
                                          [], "t", "p")
        job = serve_index.JOBS["j"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("usage limit", job["error"])
        self.assertFalse(job["supervisor_alive"])

    def test_timeout_fails_closed_without_switching(self):
        proc1 = _FakeProc(rc=None)
        self._job(proc1)
        spawned = []

        def fake_spawn(exe, work_dir, logf, title, prompt, model):
            spawned.append(model)
            return _FakeProc(rc=0)

        with mock.patch.object(serve_index, "_watch_worker", return_value="timeout"), \
             mock.patch.object(serve_index, "_spawn_worker", fake_spawn), \
             mock.patch.object(serve_index, "_kill_proc", lambda p: None):
            serve_index._supervise_worker("j", "exe", Path(self.td.name), self.log,
                                          ["opencode/b-free"], "t", "p")
        self.assertEqual(spawned, [])
        job = serve_index.JOBS["j"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("no progress", job["error"])


class TestRedescribeProgress(unittest.TestCase):
    def test_redescribe_markers(self):
        ep = serve_index.estimate_progress
        self.assertEqual(ep("redescribe prepare: 3 clip(s) manifested", "running")[1],
                         "Preparing frames")
        self.assertEqual(ep('$ python Z:\\repo\\tools\\redescribe.py prepare --workdir x', "running")[1],
                         "Preparing frames")
        self.assertEqual(ep("waiting for 1 background job", "running")[1],
                         "Extracting frames")
        self.assertEqual(ep("REDESCRIBE_READY clips=3 workdir=x", "running")[1],
                         "Analyzing frames")
        self.assertEqual(ep("redescribe apply: 2 updated", "running")[1],
                         "Applying descriptions")
        self.assertEqual(ep("index -> x", "running")[1], "Rebuilding index")
        self.assertEqual(ep("", "running")[1], "Starting worker")


if __name__ == "__main__":
    unittest.main()
