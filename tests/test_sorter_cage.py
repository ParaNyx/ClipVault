"""Tests for the sorter permission cage (tools/serve_index.py).

Covers: cage template generation, preflight parsing against fixture
`debug config` output, spawn construction (cwd = job dir, cage written
before spawn, --auto retained), and the preflight-failure abort path
(worker never spawned, no uncaged fallback).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import serve_index  # noqa: E402
from serve_index import (  # noqa: E402
    CageError, build_cage_config, cage_present_in_debug_output,
    count_permission_denials, verify_worker_cage, worker_child_env,
    write_worker_cage,
)

REPO = "C:/fake/repo"
LIB = "C:/fake/clips-library"
JOB = "C:/fake/worker/job1"
PARENT = "C:/fake/worker"


def _perms(cfg):
    return cfg["permissions"]


def _find(perms, action, resource, effect=None):
    return [p for p in perms if p["action"] == action and p["resource"] == resource
            and (effect is None or p["effect"] == effect)]


class TestCageTemplate(unittest.TestCase):
    def test_deny_all_first_and_python_c_deny_last(self):
        perms = _perms(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        self.assertEqual(perms[0], {"action": "*", "resource": "*", "effect": "deny"})
        self.assertEqual(perms[-1], {"action": "shell", "resource": "python -c *", "effect": "deny"})
        self.assertEqual(perms[-2], {"action": "shell", "resource": "python.exe -c *", "effect": "deny"})

    def test_specific_paths_templated_with_forward_slashes(self):
        perms = _perms(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        resources = [p["resource"] for p in perms]
        for expected in (f"{REPO}/tools/*", f"{LIB}/*", f"{LIB}/_inbox/*",
                         f"{PARENT}/*/decisions.json", f"{PARENT}/*/redescribe-decisions.json",
                         f"{PARENT}/*", "decisions.json", "redescribe-decisions.json"):
            self.assertIn(expected, resources, expected)
        for r in resources:
            self.assertNotIn("\\", r, r)
        # read allows present for tools, library, job dir, worker parent
        for res in (f"{REPO}/tools/*", f"{LIB}/*", JOB, PARENT):
            self.assertTrue(_find(perms, "read", res, "allow"), res)
        # external_directory allows for library + worker parent + repo tools
        for res in (f"{LIB}/*", f"{PARENT}/*", f"{REPO}/tools/*"):
            self.assertTrue(_find(perms, "external_directory", res, "allow"), res)

    def test_edit_allow_only_decisions_files(self):
        # Exact-path edit resources do not match in OpenCode's matcher
        # (probed live), so the only edit allows are the parent-wildcard
        # and cwd-relative bare forms of the two decisions filenames.
        expected = {f"{PARENT}/*/decisions.json", f"{PARENT}/*/redescribe-decisions.json",
                    "decisions.json", "redescribe-decisions.json"}
        for kwargs in ({"worker_parent": PARENT}, {}):
            perms = _perms(build_cage_config(REPO, LIB, JOB, **kwargs))
            edits = {p["resource"] for p in perms if p["action"] == "edit" and p["effect"] == "allow"}
            self.assertEqual(edits, expected, kwargs)
            # no other edit allows anywhere
            self.assertTrue(all(p["effect"] == "deny" for p in perms
                                if p["action"] == "edit" and p["resource"] not in expected))

    def test_parent_derived_from_job_dir_when_omitted(self):
        # Redescribe derives the worker parent from the job dir, so its
        # wildcard edit/read rules scope to the redescribe parent.
        perms = _perms(build_cage_config(REPO, LIB, JOB))
        resources = [p["resource"] for p in perms]
        self.assertIn(f"{PARENT}/*/decisions.json", resources)
        self.assertIn(f"{PARENT}/*", resources)

    def test_shell_allows_only_the_three_flow_scripts(self):
        perms = _perms(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        allows = {p["resource"] for p in perms if p["action"] == "shell" and p["effect"] == "allow"}
        self.assertEqual(allows, {
            "python *extract_frames.py*", "python *apply_decisions.py*", "python *redescribe.py*",
            "python.exe *extract_frames.py*", "python.exe *apply_decisions.py*", "python.exe *redescribe.py*",
        })
        for banned in ("ffmpeg", "ffprobe", "build_index"):
            self.assertFalse(any(banned in r for r in allows), banned)

    def test_no_version_probe_and_python_c_still_denied(self):
        # Lockdown rework: WORKER.md forbids environment probing, so the
        # cage must NOT allow `python --version` (subq v1.4.7 flaw e), and
        # inline python stays explicitly denied last.
        perms = _perms(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        self.assertFalse(any(p["action"] == "shell" and "--version" in p["resource"]
                             for p in perms))
        self.assertEqual(perms[-1], {"action": "shell", "resource": "python -c *", "effect": "deny"})
        self.assertEqual(perms[-2], {"action": "shell", "resource": "python.exe -c *", "effect": "deny"})

    def test_bare_reads_are_exact_json_names_only(self):
        # Lockdown rework: absolute parent-wildcard reads already cover
        # frame files; bare wildcards (c*.jpg etc.) are NOT allowed.
        perms = _perms(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        reads = {p["resource"] for p in perms if p["action"] == "read" and p["effect"] == "allow"}
        for res in ("manifest.json", "meta.json", "prepare-skipped.json",
                    "decisions.json", "redescribe-decisions.json"):
            self.assertIn(res, reads)
        for banned in ("c*.jpg", "a*.jpg", "sheet_*.jpg", "*.jpg"):
            self.assertNotIn(banned, reads)

    def test_explicit_tool_denies_and_env_denies_after_read_allows(self):
        perms = _perms(build_cage_config(REPO, LIB, JOB))
        for tool in ("webfetch", "websearch", "subagent", "skill", "question",
                     "execute", "generate_image", "generate_video"):
            self.assertTrue(_find(perms, tool, "*", "deny"), tool)
        env_denies = [i for i, p in enumerate(perms)
                      if p["action"] == "read" and p["resource"].startswith("*.env") and p["effect"] == "deny"]
        self.assertTrue(env_denies)
        first_read_allow = min(i for i, p in enumerate(perms)
                               if p["action"] == "read" and p["effect"] == "allow")
        self.assertTrue(all(i > first_read_allow for i in env_denies))

    def test_no_hardcoded_sandbox_paths(self):
        text = json.dumps(build_cage_config(REPO, LIB, JOB, worker_parent=PARENT))
        self.assertNotIn("cage-spike", text)
        self.assertNotIn("joshu", text)


def _debug_output(job_dir, perms, path_override=None):
    doc_path = path_override or str(Path(job_dir) / "opencode.json")
    return json.dumps([
        {"type": "directory", "path": "C:\\Users\\someone\\.config\\opencode"},
        {"type": "document", "path": doc_path, "info": {"permissions": perms}},
        {"type": "directory", "path": "C:\\Users\\someone\\.opencode"},
    ])


class TestPreflightParsing(unittest.TestCase):
    def setUp(self):
        self.cfg = build_cage_config(REPO, LIB, JOB, worker_parent=PARENT)

    def test_present_passes(self):
        ok, why = cage_present_in_debug_output(
            _debug_output(JOB, self.cfg["permissions"]), JOB, self.cfg["permissions"])
        self.assertTrue(ok, why)

    def test_absent_document_aborts(self):
        text = json.dumps([{"type": "directory", "path": "C:\\x\\.config\\opencode"}])
        ok, why = cage_present_in_debug_output(text, JOB, self.cfg["permissions"])
        self.assertFalse(ok)
        self.assertIn("not found", why)

    def test_garbled_output_aborts(self):
        for bad in ("not json at all", "", "{\"error\": {\"message\": \"boom\"}}", "42"):
            ok, _ = cage_present_in_debug_output(bad, JOB, self.cfg["permissions"])
            self.assertFalse(ok, bad[:30])

    def test_wrong_path_document_aborts(self):
        ok, _ = cage_present_in_debug_output(
            _debug_output(JOB, self.cfg["permissions"], path_override="C:/elsewhere/opencode.json"),
            JOB, self.cfg["permissions"])
        self.assertFalse(ok)

    def test_missing_permission_aborts(self):
        partial = self.cfg["permissions"][:-3]  # drop trailing denies
        ok, why = cage_present_in_debug_output(
            _debug_output(JOB, partial), JOB, self.cfg["permissions"])
        self.assertFalse(ok)
        self.assertIn("incomplete", why)

    def test_deny_all_not_first_aborts(self):
        shuffled = list(reversed(self.cfg["permissions"]))
        ok, why = cage_present_in_debug_output(
            _debug_output(JOB, shuffled), JOB, self.cfg["permissions"])
        self.assertFalse(ok)
        self.assertIn("first", why)

    def test_verify_runs_debug_config_in_job_dir(self):
        seen = {}

        class FakeRun:
            returncode = 0
            stdout = _debug_output(JOB, self.cfg["permissions"])
            stderr = ""

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen["kw"] = kw
            return FakeRun()

        with mock.patch.object(serve_index.subprocess, "run", fake_run):
            ok, why = verify_worker_cage("fake-opencode", JOB, self.cfg["permissions"])
        self.assertTrue(ok, why)
        self.assertEqual(seen["cmd"], ["fake-opencode", "debug", "config"])
        self.assertEqual(seen["kw"]["cwd"], JOB)
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", seen["kw"]["env"])

    def test_verify_nonzero_and_exception_abort(self):
        class Boom:
            returncode = 1
            stdout = ""
            stderr = ""

        with mock.patch.object(serve_index.subprocess, "run", return_value=Boom()):
            ok, why = verify_worker_cage("fake-opencode", JOB, self.cfg["permissions"])
        self.assertFalse(ok)
        self.assertIn("code 1", why)
        with mock.patch.object(serve_index.subprocess, "run", side_effect=OSError("no exe")):
            ok, why = verify_worker_cage("fake-opencode", JOB, self.cfg["permissions"])
        self.assertFalse(ok)


class TestWriteAndEnv(unittest.TestCase):
    def test_write_creates_job_dir_and_file(self):
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "job9"
            cfg = build_cage_config(REPO, LIB, str(job_dir))
            path = write_worker_cage(job_dir, cfg)
            self.assertTrue(path.is_file())
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["permissions"], cfg["permissions"])

    def test_write_failure_raises_cage_error(self):
        with tempfile.TemporaryDirectory() as td:
            blocker = Path(td) / "a-file"
            blocker.write_text("x", encoding="utf-8")
            with self.assertRaises(CageError):
                write_worker_cage(blocker / "job", {})

    def test_child_env_strips_config_content(self):
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": "secret", "KEEP_ME": "1"}):
            env = worker_child_env()
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", env)
        self.assertEqual(env.get("KEEP_ME"), "1")


class _FakeProc:
    def poll(self):
        return None


class TestSpawnConstruction(unittest.TestCase):
    def setUp(self):
        serve_index.JOBS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.repo = self.td / "repo"
        self.lib = self.td / "lib"
        self.tools = self.repo / "tools"
        self.tools.mkdir(parents=True)
        self.lib.mkdir()
        (self.lib / "_inbox").mkdir()
        patchers = [
            mock.patch.object(serve_index, "ROOT", self.repo),
            mock.patch.object(serve_index, "LIBRARY", self.lib),
            mock.patch.object(serve_index, "TOOLS", self.tools),
            mock.patch.object(serve_index, "SORT_WORKER_PARENT", self.td / "sort-worker"),
            mock.patch.object(serve_index, "REDESCRIBE_WORKER_PARENT", self.td / "redescribe-worker"),
            mock.patch.object(serve_index, "SORT_PROMPT", "sort prompt"),
            mock.patch.object(serve_index, "find_opencode_cli", return_value="fake-opencode"),
            mock.patch.object(serve_index, "resolve_sorter_model",
                              return_value=("opencode/some-model", "auto")),
            # Lockdown rework: start_*_job lists the catalog for the free
            # model chain and hands the job to a supervisor thread. Stub
            # both so Popen capture stays the worker spawn and no thread
            # leaks into the test process.
            mock.patch.object(serve_index, "list_available_models",
                              return_value=["opencode/some-model"]),
            mock.patch.object(serve_index, "_supervise_worker", lambda *a, **k: None),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def _capture_popen(self, store):
        def fake_popen(cmd, **kw):
            store["cmd"] = cmd
            store["kw"] = kw
            cwd = Path(kw["cwd"])
            store["cage_existed_before_spawn"] = (cwd / "opencode.json").is_file()
            store["cage_job_dir"] = cwd
            return _FakeProc()
        return fake_popen

    def test_sort_spawn_caged_in_job_dir_with_auto(self):
        store = {}
        with mock.patch.object(serve_index, "inbox_status",
                               return_value={"ready": [{"name": "a.mp4"}], "writing": []}), \
             mock.patch.object(serve_index, "verify_worker_cage", return_value=(True, "")), \
             mock.patch.object(serve_index.subprocess, "Popen", self._capture_popen(store)):
            result = serve_index.start_sort_job()
        self.assertTrue(result["started"], result)
        self.assertIn("--auto", store["cmd"])
        self.assertIn("--model", store["cmd"])
        self.assertTrue(store["cage_existed_before_spawn"])
        job_dir = store["cage_job_dir"]
        self.assertEqual(job_dir.parent, self.td / "sort-worker")
        self.assertEqual(store["kw"]["cwd"], str(job_dir))
        self.assertNotIn("OPENCODE_CONFIG_CONTENT", store["kw"].get("env") or {})
        cage = json.loads((job_dir / "opencode.json").read_text(encoding="utf-8"))
        perms = cage["permissions"]
        # sorter cage covers the extract_frames timestamp subdirs via the parent
        self.assertTrue(any(p["resource"].endswith("/*/decisions.json") for p in perms))
        self.assertTrue(any(p["resource"].startswith(f"{self.lib.as_posix()}") for p in perms))
        # Lockdown rework: exact-name bare JSON reads only - no frame
        # wildcards, no version probe, python -c still denied.
        reads = {p["resource"] for p in perms if p["action"] == "read" and p["effect"] == "allow"}
        for res in ("manifest.json", "meta.json", "prepare-skipped.json",
                    "decisions.json", "redescribe-decisions.json"):
            self.assertIn(res, reads)
        for banned in ("c*.jpg", "a*.jpg", "sheet_*.jpg"):
            self.assertNotIn(banned, reads)
        shells_allow = {p["resource"] for p in perms if p["action"] == "shell" and p["effect"] == "allow"}
        self.assertNotIn("python --version", shells_allow)
        self.assertNotIn("python.exe --version", shells_allow)
        shells_deny = {p["resource"] for p in perms if p["action"] == "shell" and p["effect"] == "deny"}
        self.assertIn("python -c *", shells_deny)
        self.assertIn("python.exe -c *", shells_deny)

    def test_sort_preflight_failure_aborts_without_spawn(self):
        store = {}
        with mock.patch.object(serve_index, "inbox_status",
                               return_value={"ready": [{"name": "a.mp4"}], "writing": []}), \
             mock.patch.object(serve_index, "verify_worker_cage",
                               return_value=(False, "cage config document not found in the merged config")), \
             mock.patch.object(serve_index.subprocess, "Popen", self._capture_popen(store)):
            result = serve_index.start_sort_job()
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("started"))
        self.assertIn("permission cage check failed", result["message"])
        self.assertNotIn("cmd", store)  # worker never spawned
        self.assertEqual(serve_index.JOBS, {})

    def test_sort_cage_write_failure_aborts_without_spawn(self):
        store = {}
        with mock.patch.object(serve_index, "inbox_status",
                               return_value={"ready": [{"name": "a.mp4"}], "writing": []}), \
             mock.patch.object(serve_index, "write_worker_cage",
                               side_effect=CageError("could not write the sorter cage config")), \
             mock.patch.object(serve_index.subprocess, "Popen", self._capture_popen(store)):
            result = serve_index.start_sort_job()
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("started"))
        self.assertNotIn("cmd", store)
        self.assertEqual(serve_index.JOBS, {})

    def test_redescribe_spawn_caged_in_workdir_with_auto(self):
        store = {}
        with mock.patch.object(serve_index, "redescribe_eligible_count", return_value=1), \
             mock.patch.object(serve_index, "verify_worker_cage", return_value=(True, "")), \
             mock.patch.object(serve_index.subprocess, "Popen", self._capture_popen(store)):
            result = serve_index.start_redescribe_job()
        self.assertTrue(result["started"], result)
        self.assertIn("--auto", store["cmd"])
        self.assertTrue(store["cage_existed_before_spawn"])
        workdir = store["cage_job_dir"]
        self.assertEqual(workdir.parent, self.td / "redescribe-worker")
        self.assertEqual(store["kw"]["cwd"], str(workdir))
        cage = json.loads((workdir / "opencode.json").read_text(encoding="utf-8"))
        # redescribe cage: decisions edits via parent-wildcard + bare forms
        # (exact-path edit resources do not match - probed live)
        parent_p = (self.td / "redescribe-worker").as_posix()
        edits = {p["resource"] for p in cage["permissions"] if p["action"] == "edit" and p["effect"] == "allow"}
        self.assertEqual(edits, {f"{parent_p}/*/decisions.json", f"{parent_p}/*/redescribe-decisions.json",
                                 "decisions.json", "redescribe-decisions.json"})
        # prompt must point at the absolute WORKER.md (cwd is the workdir now)
        self.assertIn(str(self.tools / "WORKER.md"), store["cmd"][-1])

    def test_redescribe_preflight_failure_aborts_without_spawn(self):
        store = {}
        with mock.patch.object(serve_index, "redescribe_eligible_count", return_value=1), \
             mock.patch.object(serve_index, "verify_worker_cage",
                               return_value=(False, "debug config output was not valid JSON")), \
             mock.patch.object(serve_index.subprocess, "Popen", self._capture_popen(store)):
            result = serve_index.start_redescribe_job()
        self.assertFalse(result["ok"])
        self.assertFalse(result.get("started"))
        self.assertIn("permission cage check failed", result["message"])
        self.assertNotIn("cmd", store)
        self.assertEqual(serve_index.JOBS, {})


class TestDenialCount(unittest.TestCase):
    def test_counts_permission_denied_errors(self):
        text = ("run ok\nPermission denied: shell\ndid stuff\n"
                "Permission denied: read\nPermission denied: external_directory\nclean")
        self.assertEqual(count_permission_denials(text), 3)

    def test_case_insensitive_and_clean_logs(self):
        self.assertEqual(count_permission_denials("PERMISSION DENIED: webfetch"), 1)
        self.assertEqual(count_permission_denials("all good here"), 0)
        self.assertEqual(count_permission_denials(""), 0)
        self.assertEqual(count_permission_denials(None), 0)


if __name__ == "__main__":
    unittest.main()
