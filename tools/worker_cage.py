#!/usr/bin/env python3
"""Shared OpenCode worker permission cage (extracted from serve_index.py).

The OpenCode sorter/redescribe workers run with --auto (no human approving
tool calls), so each job spawns in a dedicated per-job directory holding a
generated opencode.json "cage": deny-all by default, with narrow
read/edit/shell allows for exactly the files and scripts the worker flow
needs. Before spawning, `opencode debug config` (cwd = job dir) must show
the cage document loaded with every expected permission; otherwise the job
aborts instead of spawning uncaged. The env-var config channel proved
unreliable through the background service, so there is deliberately no
fallback anywhere here - a failed cage check is a plain, visible error.

Used by both launch paths: serve_index.py (web sort/redescribe spawns) and
sort_once.py (the Sort-New-Clips.cmd file-mode CLI), so neither can spawn
an uncaged --auto worker.
"""
import json, os, re, subprocess
from pathlib import Path

from clip_common import NO_WINDOW_FLAGS  # noqa: E402

SORT_WORKER_PARENT = Path.home() / "AppData" / "Local" / "Temp" / "opencode-clip-worker"
REDESCRIBE_WORKER_PARENT = Path.home() / "AppData" / "Local" / "Temp" / "opencode-clip-redescribe"
_DENY_ALL = {"action": "*", "resource": "*", "effect": "deny"}
_CAGE_SHELL_SCRIPTS = ("extract_frames.py", "apply_decisions.py", "redescribe.py")
_CAGE_DENIED_TOOLS = ("webfetch", "websearch", "subagent", "skill", "question",
                      "execute", "generate_image", "generate_video", "doom_loop")
_DENIAL_RE = re.compile(r"(?i)permission denied:")


class CageError(RuntimeError):
    """The worker cage could not be written; the job must abort."""


def _cage_posix(path):
    return Path(path).as_posix()


def build_cage_config(repo, library, job_dir, worker_parent=None):
    """Permission cage (last-match-wins) for one sorter/redescribe job.

    Order matters: deny-all first, then narrow allows, explicit tool denies,
    *.env read denies, and the `python -c` shell deny very last (so a payload
    merely mentioning an allowed script name cannot sneak through).
    `worker_parent` defaults to the job dir's parent. The sorter needs it
    explicitly: extract_frames.py creates its frames workdir as a fresh
    timestamped subdir of the worker parent, so read/edit/external allows
    must cover `<parent>/*` as well as the job dir.
    All paths are templated from the real repo/library/job locations.
    """
    repo_p, lib_p, job_p = _cage_posix(repo), _cage_posix(library), _cage_posix(job_dir)
    parent_p = _cage_posix(worker_parent) if worker_parent else _cage_posix(Path(job_p).parent)

    def perm(action, resource, effect):
        return {"action": action, "resource": resource, "effect": effect}

    perms = [dict(_DENY_ALL)]
    for res in (f"{repo_p}/tools/*", f"{repo_p}/tools", repo_p,
                f"{lib_p}/*", lib_p,
                f"{job_p}/*", job_p,
                f"{parent_p}/*", parent_p):
        perms.append(perm("read", res, "allow"))
    for res in (f"{lib_p}/*", f"{lib_p}/_inbox/*", f"{lib_p}/_review/*", f"{lib_p}/_trash/*",
                f"{repo_p}/tools/*", f"{parent_p}/*"):
        perms.append(perm("external_directory", res, "allow"))
    # Edits: decisions files only. NOTE: exact-path edit resources do not
    # match in OpenCode's permission matcher (probed live against the CLI:
    # an exact `<job>/decisions.json` allow denied the write, while the
    # parent-wildcard and cwd-relative bare forms below both matched), so
    # job-dir scoping is expressed with those two forms - cwd IS the job
    # dir. The sorter frames workdirs (timestamped subdirs of the same
    # parent) are covered by the wildcard.
    perms.append(perm("edit", f"{parent_p}/*/decisions.json", "allow"))
    perms.append(perm("edit", f"{parent_p}/*/redescribe-decisions.json", "allow"))
    perms.append(perm("edit", "decisions.json", "allow"))
    perms.append(perm("edit", "redescribe-decisions.json", "allow"))
    # Reads: the matcher does not resolve relative resources against cwd
    # (same quirk as the exact-path edit allows above), so allow the five
    # exact bare JSON filenames the flow reads. Bare FRAME wildcards
    # (c*.jpg/a*.jpg/sheet_*.jpg) are deliberately NOT added: the prompt
    # gives absolute paths and the parent-wildcard read allows above cover
    # absolute frame reads. Exact names only.
    for res in ("manifest.json", "meta.json", "prepare-skipped.json",
                "decisions.json", "redescribe-decisions.json"):
        perms.append(perm("read", res, "allow"))
    # Shell: only the three flow scripts. extract_frames.py launches
    # ffmpeg/ffprobe itself as a subprocess of the allowed python command,
    # and apply_decisions.py runs build_index.py the same way, so neither
    # needs (or gets) a direct shell allow.
    for exe_name in ("python", "python.exe"):
        for script in _CAGE_SHELL_SCRIPTS:
            perms.append(perm("shell", f"{exe_name} *{script}*", "allow"))
    for tool in _CAGE_DENIED_TOOLS:
        perms.append(perm(tool, "*", "deny"))
    perms.append(perm("read", "*.env", "deny"))
    perms.append(perm("read", "*.env.*", "deny"))
    perms.append(perm("shell", "python.exe -c *", "deny"))
    perms.append(perm("shell", "python -c *", "deny"))
    return {"$schema": "https://opencode.ai/config.json", "permissions": perms}


def worker_child_env():
    """Environment for cage preflight and the worker spawn: the inherited
    environment minus OPENCODE_CONFIG_CONTENT, so the file cage in the job
    dir is the single config source (the env channel silently failed
    through the background service in testing)."""
    env = dict(os.environ)
    env.pop("OPENCODE_CONFIG_CONTENT", None)
    return env


def write_worker_cage(job_dir, config):
    """Create the job dir and write its cage opencode.json. Raises CageError."""
    job_dir = Path(job_dir)
    try:
        job_dir.mkdir(parents=True, exist_ok=True)
        path = job_dir / "opencode.json"
        path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        raise CageError(f"could not write the sorter cage config in {job_dir}: {e}") from e
    return path


def _norm_cage_path(p):
    return os.path.normpath(str(p or "")).casefold()


def cage_present_in_debug_output(text, job_dir, expected_permissions):
    """(ok, reason): does `opencode debug config` output contain OUR cage
    document (exact path match) carrying every expected permission, with
    the deny-all rule first? Pure parser - unit-tested with fixtures."""
    try:
        sources = json.loads(text)
    except Exception:
        return False, "debug config output was not valid JSON"
    if not isinstance(sources, list):
        return False, "debug config output was not a source list"
    cage_path = _norm_cage_path(Path(job_dir) / "opencode.json")
    doc = None
    for entry in sources:
        if isinstance(entry, dict) and entry.get("type") == "document" \
                and _norm_cage_path(entry.get("path")) == cage_path:
            doc = entry
            break
    if doc is None:
        return False, "cage config document not found in the merged config"
    actual = (doc.get("info") or {}).get("permissions")
    if not isinstance(actual, list) or not actual:
        return False, "cage document carries no permissions"

    def key(p):
        return (p.get("action"), p.get("resource"), p.get("effect")) if isinstance(p, dict) else None

    if key(actual[0]) != ("*", "*", "deny"):
        return False, "cage deny-all rule is not first in the loaded permissions"
    actual_keys = {key(p) for p in actual}
    missing = [p for p in expected_permissions if key(p) not in actual_keys]
    if missing:
        return False, f"cage permissions incomplete after load ({len(missing)} missing, first: {missing[0]})"
    return True, ""


def verify_worker_cage(exe, job_dir, expected_permissions, timeout=30):
    """Load-bearing preflight: run `opencode debug config` in the job dir
    and confirm the cage document/permissions are actually present."""
    try:
        r = subprocess.run([exe, "debug", "config"], cwd=str(job_dir),
                           env=worker_child_env(), capture_output=True,
                           text=True, timeout=timeout,
                           creationflags=NO_WINDOW_FLAGS)
    except Exception as e:
        return False, f"debug config could not run: {e}"
    if r.returncode != 0:
        return False, f"debug config exited with code {r.returncode}"
    return cage_present_in_debug_output(r.stdout or "", job_dir, expected_permissions)


def prepare_caged_job(exe, job_dir, config):
    """Write the cage, then verify it loads. Returns (True, '') to proceed
    or (False, plain-language reason) - callers must not spawn on False."""
    try:
        write_worker_cage(job_dir, config)
    except CageError as e:
        return False, str(e)
    return verify_worker_cage(exe, job_dir, config["permissions"])


def count_permission_denials(text):
    """Best-effort count of cage denials ('Permission denied: ...' tool
    errors) in a worker log. Informational only - never gates anything."""
    return len(_DENIAL_RE.findall(text or ""))
