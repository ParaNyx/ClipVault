#!/usr/bin/env python3
"""File-mode CLI sorter (Sort-New-Clips.cmd) -- caged, like the web spawn.

    python sort_once.py [--model ID] [--opencode-exe PATH]

Creates a per-run worker dir under the sorter worker parent, writes the
templated permission cage there (worker_cage.build_cage_config), verifies
it loads via `opencode debug config` preflight, and only then spawns the
`opencode run --auto` worker with cwd = worker dir. If the cage cannot be
written or verified this aborts plainly and NEVER spawns uncaged (there is
deliberately no env-var-only delivery fallback -- it proved unreliable).

Model selection mirrors serve_index: an explicit CLIPVAULT_SORTER_MODEL
(or --model) wins, "default"/"none"/"user" means the user's OpenCode
default (explicit user choice), otherwise the pinned free sorter model is
tried and a failure retries once with the free DEFAULT_MODEL - never with
the user's OpenCode default, which may be paid (still caged, same worker
dir). Shares no code path with --auto outside the cage.
"""
import argparse, glob, os, shutil, subprocess, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import LIBRARY, NO_WINDOW_FLAGS, PROJECT  # noqa: E402
from worker_cage import (  # noqa: E402
    SORT_WORKER_PARENT, CageError, build_cage_config, verify_worker_cage,
    worker_child_env, write_worker_cage,
)

TOOLS = PROJECT / "tools"
INBOX = LIBRARY / "_inbox"
DEFAULT_MODEL = "opencode/muse-ember-1.1-free"
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".m4v"}


def find_opencode_cli(opencode_exe=None):
    """Locate the OpenCode CLI: explicit override, PATH, then the desktop
    app's bundled CLI (same discovery as serve_index.find_opencode_cli)."""
    explicit = opencode_exe or os.environ.get("CLIPVAULT_OPENCODE_EXE") or ""
    if explicit:
        return explicit
    w = shutil.which("opencode")
    if w:
        return w
    # Desktop app layouts: current flat (ai.opencode.desktop\opencode-cli.exe)
    # and legacy nested (...\resources\opencode-cli.exe). Probe flat first.
    # (Same discovery as serve_index.find_opencode_cli.)
    base = Path.home() / r"AppData\Local\Programs\ai.opencode.desktop"
    for rel in (r"opencode-cli.exe", r"resources\opencode-cli.exe"):
        cands = sorted(glob.glob(str(base / rel)))
        if cands:
            return cands[0]
    return None


def inbox_has_clips(inbox=None):
    inbox_p = Path(inbox) if inbox else INBOX
    try:
        return any(p.is_file() and p.suffix.lower() in VIDEO_EXTS for p in inbox_p.iterdir())
    except OSError:
        return False


def _prepare_caged_job(exe, job_dir, config):
    """Write the cage, then verify it loads. (False, reason) = do not spawn."""
    try:
        write_worker_cage(job_dir, config)
    except CageError as e:
        return False, str(e)
    return verify_worker_cage(exe, job_dir, config["permissions"])


def build_run_cmd(exe, model, prompt):
    cmd = [exe, "run"]
    if model:
        cmd += ["--model", model]
    cmd += ["--auto", "--title", "Clip Sorter Worker", prompt]
    return cmd


def run_sort_once(opencode_exe=None, model=None, worker_parent=None, library=None,
                  repo=None, inbox=None, prompt=None):
    """Run one caged sort. Returns (exit_code, message).

    exit_code 0 = worker ran (and any pinned-model fallback succeeded);
    1 = pinned model failed and the free DEFAULT_MODEL retry also failed;
    2 = cage/preflight failed (worker never spawned) or CLI not found.
    """
    lib_p = Path(library) if library else LIBRARY
    repo_p = Path(repo) if repo else PROJECT
    inbox_p = Path(inbox) if inbox else (lib_p / "_inbox")
    parent = Path(worker_parent) if worker_parent else SORT_WORKER_PARENT
    exe = find_opencode_cli(opencode_exe)
    if not exe:
        return 2, ("opencode CLI not found - install the free OpenCode desktop app "
                   "from opencode.ai, open it once to sign in or configure a model "
                   "provider, then run Sort New Clips again.")
    job_id = f"cli-{os.getpid()}-{datetime.now():%H%M%S}"
    job_dir = parent / job_id
    cage = build_cage_config(repo_p, lib_p, job_dir, worker_parent=parent)
    cage_ok, cage_why = _prepare_caged_job(exe, job_dir, cage)
    if not cage_ok:
        return 2, (f"Sorter permission cage check failed - the worker was NOT "
                   f"started (uncaged runs are refused). {cage_why}")
    worker_prompt = prompt or (
        f"Process new clips in {inbox_p} by following "
        f"{repo_p / 'tools' / 'WORKER.md'} exactly. Report a short summary when done.")
    chosen = model if model is not None else (os.environ.get("CLIPVAULT_SORTER_MODEL") or "").strip()
    if chosen.lower() in ("default", "none", "user"):
        # Explicit user choice: their OpenCode default (it may be paid -
        # that is their documented decision, README "Change the model
        # yourself").
        models_to_try = [None]
    else:
        # Zero-cost rule: never retry with the OpenCode default, which may
        # be a paid model. The pin is the user's choice; DEFAULT_MODEL is
        # free. (DEFAULT_MODEL must stay in SORTER_MODEL_PREFERENCES.)
        models_to_try = [chosen] if chosen else [DEFAULT_MODEL]
        if DEFAULT_MODEL not in models_to_try:
            models_to_try.append(DEFAULT_MODEL)
    last_rc = 1
    for attempt_model in models_to_try:
        cmd = build_run_cmd(exe, attempt_model, worker_prompt)
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(job_dir), env=worker_child_env(),
                stdin=subprocess.DEVNULL,
                creationflags=NO_WINDOW_FLAGS)
            last_rc = proc.wait()
        except OSError as e:
            # Spawn failure (exe vanished/became unexecutable between the
            # cage preflight and spawn): plain one-line error, exit 2,
            # no traceback -- same contract as the other early failures.
            # The fallback model uses the same exe, so retrying it could
            # only fail the same way.
            return 2, f"sort worker could not be started: {' '.join(str(e).split())}"
        if last_rc == 0:
            return 0, f"sort worker finished (worker dir {job_dir})"
        if attempt_model is not None and len(models_to_try) > 1:
            print(f"Pinned sorter model {attempt_model} failed (exit {last_rc}) - "
                  "retrying with the free default sorter model...", file=sys.stderr)
    return 1, f"sort worker failed (exit {last_rc}, worker dir {job_dir})"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Sort new clips in _inbox with a caged OpenCode worker.")
    ap.add_argument("--model", default=None,
                    help="sorter model id; 'default' means your OpenCode default model")
    ap.add_argument("--opencode-exe", default=None, help="path to the opencode CLI executable")
    args = ap.parse_args(argv)
    INBOX.mkdir(parents=True, exist_ok=True)
    if not inbox_has_clips():
        print(f"Inbox is empty - nothing to sort ({INBOX}).")
        print("Record with OBS straight into _inbox, then run this again.")
        return 0
    print("Sorting new clips - OpenCode worker starting (caged)...")
    rc, message = run_sort_once(opencode_exe=args.opencode_exe, model=args.model)
    print(message, file=sys.stderr if rc else sys.stdout)
    return rc


if __name__ == "__main__":
    sys.exit(main())
