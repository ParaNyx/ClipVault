#!/usr/bin/env python3
"""Serve the Clip Vault locally: website + review endpoint + sorter trigger.

  python serve_index.py [--port 8765] [--open]

Binds 127.0.0.1 only. GET serves files from <library> (with HTTP Range support
so <video> seeking works). POST /api/review applies human review decisions
(validated, id-based). POST /api/sort checks _inbox and, if there are finished
clips ready, spawns the OpenCode worker (same prompt as Sort-New-Clips.cmd);
GET /api/sort-status reports job progress from the run log.
"""
import argparse, json, mimetypes, re, shutil, subprocess, sys, threading, time, webbrowser, glob
import hashlib
import secrets
import os
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs
from datetime import datetime

PROJECT = Path(__file__).resolve().parent.parent
ROOT = PROJECT
TOOLS = PROJECT/"tools"
LOCK = threading.Lock()
VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".m4v", ".ts", ".mts"}
MIN_AGE_SEC = 10

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import LIBRARY, NO_WINDOW_FLAGS, VERSION, contained_path, group_release_notes, is_newer_version, parse_sha256sums, pick_release_asset, release_whats_new, safe_github_url  # noqa: E402
import apply_update as update_mod  # noqa: E402
import apply_review  # noqa: E402
import share as share_mod  # noqa: E402
import trim as trim_mod  # noqa: E402

INBOX = LIBRARY/"_inbox"
SORT_PROMPT = (f"Process new clips in {INBOX} by following "
               f"{TOOLS/'WORKER.md'} exactly. Report a short summary when done.")
REDESCRIBE_PROMPT_TEMPLATE = (
    "Redescribe existing clips in library {library} in place (descriptions only, no file moves) "
    "by following {worker_md} 'Redescribe mode' exactly. "
    "Workdir: {workdir}. Report a short summary when done.")

def inbox_status():
    INBOX.mkdir(parents=True, exist_ok=True)
    now = time.time()
    ready, writing = [], []
    for p in sorted(INBOX.iterdir()):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
            age = now - p.stat().st_mtime
            (ready if age >= MIN_AGE_SEC else writing).append(
                {"name": p.name, "size": p.stat().st_size, "age_sec": round(age, 1)})
    exe = find_opencode_cli()
    sorter_model, sorter_source = resolve_sorter_model(exe) if exe else (None, "default")
    return {"ready": ready, "writing": writing, "opencode_available": exe is not None,
            "sorter_model": sorter_model, "sorter_model_source": sorter_source}

def find_opencode_cli():
    w = shutil.which("opencode")
    if w:
        return w
    # Desktop app layouts: current flat (ai.opencode.desktop\opencode-cli.exe)
    # and legacy nested (...\resources\opencode-cli.exe). Probe flat first.
    base = Path.home()/r"AppData\Local\Programs\ai.opencode.desktop"
    for rel in (r"opencode-cli.exe", r"resources\opencode-cli.exe"):
        cands = sorted(glob.glob(str(base/rel)))
        if cands:
            return cands[0]
    return None

JOBS = {}
JOB_SEQ = [0]

UPDATE_REPO = "ParaNyx/ClipVault"
UPDATE_CACHE = {"at": 0.0, "data": None}
UPDATE_CACHE_LOCK = threading.Lock()
UPDATE_LOCK = threading.Lock()
UPDATE_TTL_SEC = 24 * 3600
# Negative cache: a failed fetch is remembered briefly so the public
# (tokenless) /api/update-status poll cannot be used to force repeated
# outbound GitHub fetches. The endpoint deliberately stays tokenless --
# the post-update restart poll relies on tokenless access with the old
# page's stale token -- so negative caching (not gating) is the fix.
# Manual checks (force=True) always bypass both caches.
UPDATE_NEG_CACHE = {"at": 0.0, "data": None}
UPDATE_NEG_TTL_SEC = 60
UPDATE_JSON_MAX_BYTES = 2 * 1024 * 1024
UPDATE_DOWNLOAD_MAX_BYTES = 500 * 1024 * 1024
CHECKSUM_MAX_BYTES = 1024 * 1024
SESSION_TOKEN = secrets.token_urlsafe(32)
SENSITIVE_GET_PATHS = {"/api/sort-status", "/api/current-job", "/api/current-share", "/api/share-status",
                       "/api/trim-keyframes", "/api/trim-status"}
MAX_POST_BODY = 1_000_000


def valid_host_header(headers, port):
    """True only for loopback Host headers for this server's port.

    Closes DNS-rebinding: a malicious site whose domain resolves to
    127.0.0.1 arrives with its own name in Host and is rejected before
    the page (and its session token) is ever served.
    """
    try:
        host = (headers.get("Host", "") or "").strip().lower()
    except AttributeError:
        return False
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}",
               "127.0.0.1", "localhost", "[::1]"}
    return host in allowed


def session_token_ok(headers, token=None):
    """True when the request carries this server launch's session token.

    The token is embedded in the served page, which a cross-origin website
    cannot read, and is sent back as an X-ClipVault-Token header. A local
    process running as the owner can also fetch it -- this stops websites,
    not same-user processes (same-user code already has full access).
    """
    try:
        supplied = headers.get("X-ClipVault-Token", "") or ""
    except AttributeError:
        return False
    expected = SESSION_TOKEN if token is None else token
    # L2: compare encoded bytes - compare_digest on str raises TypeError
    # for non-ASCII input (e.g. a latin-1 token header), dropping the
    # connection with no response.
    def _enc(v):
        return v if isinstance(v, bytes) else str(v).encode("utf-8")
    return bool(expected and supplied and secrets.compare_digest(_enc(supplied), _enc(expected)))

SORTER_MODEL_PREFERENCES = (
    # Ordered by sorter benchmark results on a fixed sandbox inbox
    # (game accuracy, description style, speed) - see README/PR notes.
    # Free + vision-capable at time of writing; intersected with the
    # user's available catalog at runtime, so retirements degrade
    # gracefully to the next candidate.
    "opencode/muse-ember-1.1-free",
    "opencode/deepseek-v4.1-flash-free",
    "opencode/subq-savant-1.4-free",
    "opencode/nemotron-3.5-super-vl-free",
    "opencode/minimax-m3-free",
    "opencode/mimo-v2.5-free",
    "opencode/qwen3.6-plus-free",
    "opencode/kimi-k2.5-free",
    "opencode/mimo-v2.6-flash-free",
    "opencode/hy4-flash-free",
)
SORTER_MODEL_CACHE = {"key": None, "value": (None, "default")}


def pick_sorter_model(env_value, available):
    """Choose the model for automatic sorting.

    Returns (model_id_or_None, source). An explicit non-empty
    CLIPVAULT_SORTER_MODEL always wins (sentinels default/none/user mean
    "use my OpenCode default"); otherwise the first preference-list model
    present in the user's available catalog wins; otherwise fall back to
    the user's configured default with no --model pin.
    """
    env_value = (env_value or "").strip()
    if env_value:
        if env_value.lower() in ("default", "none", "user"):
            return (None, "default")
        return (env_value, "env")
    avail = set(available or [])
    for cand in SORTER_MODEL_PREFERENCES:
        if cand in avail:
            return (cand, "auto")
    return (None, "default")


# --- Sorter worker supervision (lockdown rework) ------------------------------
# Zero-cost rule: when nothing is pinned, automatic selection only ever tries
# free SORTER_MODEL_PREFERENCES entries present in the catalog - NEVER the
# user's OpenCode default (it may be paid, and may be text-only like Big
# Pickle). An explicit CLIPVAULT_SORTER_MODEL pin is honored first; the
# sentinels default/none/user mean the explicit user default. Refuse to
# start rather than fall back to a paid model.
#
# Switching models mid-job is allowed ONLY before any progress marker: once
# the worker has committed work (WORKDIR=/frames:/SORTED/REVIEW markers in
# its attempt window), a respawn in the same workdir could duplicate moves
# or records, so failures after progress fail closed with a plain error.
# The 45s grace avoids killing a worker that merely mentioned a limit in
# passing. A silent worker (no log growth for 15 min) or one running past
# 60 min overall is stopped instead of hanging forever.
FREE_LIMIT_RE = re.compile(
    r"(freeusagelimit|free usage limit|rate[ .-]?limit|too many requests|"
    r"(?:http|status|error)[ :#-]*429\b|429 too many)", re.I)
MODEL_UNUSABLE_RE = re.compile(
    r"(does not support image|image input is not supported|"
    r"model is unavailable|model unavailable|invalid model|model not found)", re.I)
WORKER_PROGRESS_RE = re.compile(
    r"(WORKDIR=|frames:|redescribe.*prepare|REDESCRIBE_READY|"
    r"\bSORTED\b|\bREVIEW\b)")
SORT_RATE_LIMIT_GRACE_SEC = 45
SORT_NO_PROGRESS_SEC = 15 * 60
SORT_WORKER_MAX_SEC = 60 * 60
SORT_MAX_MODEL_ATTEMPTS = 4


def sorter_explicit_default():
    """True when CLIPVAULT_SORTER_MODEL explicitly chooses the user default."""
    return (os.environ.get("CLIPVAULT_SORTER_MODEL") or "").strip().lower() in (
        "default", "none", "user")


def sorter_model_chain(exe, primary):
    """Model attempts for a sort/redescribe job, in order.

    A pin (primary) is tried first, then free preference models present in
    the catalog. With an explicit user default, None (no --model pin) is
    tried first, then free models. Otherwise ONLY free preference models;
    empty when none is available (callers must refuse to start).
    """
    try:
        available = set(list_available_models(exe))
    except Exception:
        available = set()
    out = []
    if primary:
        out.append(primary)
    elif sorter_explicit_default():
        out.append(None)
    for m in SORTER_MODEL_PREFERENCES:
        if m in out:
            continue
        if available and m not in available:
            continue
        out.append(m)
        if not available:
            break  # catalog unknown: one free attempt is enough
    return out[:SORT_MAX_MODEL_ATTEMPTS]


def _read_log_from(path, offset, max_bytes=262144):
    """Read ONLY new bytes from offset (capped), tail-bounded.

    Returns (text, new_offset). A truncated/shrunk log resets to a tail
    window so stale offsets never stall the watch.
    """
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        return "", offset
    if size < offset:
        offset = max(0, size - max_bytes)
    if size == offset:
        return "", offset
    try:
        with open(p, "rb") as fh:
            fh.seek(offset)
            chunk = fh.read(min(max_bytes, size - offset))
    except OSError:
        return "", offset
    return chunk.decode("utf-8", errors="replace"), offset + len(chunk)


def _log_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return 0


def _kill_proc(proc):
    """Kill the worker process TREE. On Windows proc.kill() only ends the
    opencode.exe parent and orphans its child tree, so use taskkill /T
    first; fall back to proc.kill()/wait. Guarded against fake/missing pids.
    """
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    killed = False
    if os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               creationflags=NO_WINDOW_FLAGS,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=30)
            killed = (r.returncode == 0)
        except Exception:
            killed = False
    if not killed:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def _watch_worker(proc, log_path, base_offset, poll_sec=2.0):
    """Watch one attempt. Returns 'progress' | 'exit' | 'unusable' | 'timeout'.

    Only bytes written after base_offset count, so stale errors from prior
    attempts never trigger this attempt. 'progress' means a progress marker
    appeared in this attempt's window (work committed - never respawn).
    """
    started = time.time()
    offset = base_offset
    last_growth = started
    last_size = base_offset
    unusable_since = None
    while True:
        rc = proc.poll()
        size = _log_size(log_path)
        now = time.time()
        if size != last_size:
            last_size = size
            last_growth = now
        text, offset = _read_log_from(log_path, offset)
        if text and WORKER_PROGRESS_RE.search(text):
            return "progress"
        if text and (FREE_LIMIT_RE.search(text) or MODEL_UNUSABLE_RE.search(text)):
            if unusable_since is None:
                unusable_since = now
        if unusable_since is not None and now - unusable_since >= SORT_RATE_LIMIT_GRACE_SEC:
            # Re-check the attempt window: a later progress marker wins.
            window, _ = _read_log_from(log_path, base_offset)
            if WORKER_PROGRESS_RE.search(window):
                return "progress"
            return "unusable"
        if rc is not None:
            return "exit"
        if now - last_growth > SORT_NO_PROGRESS_SEC or now - started > SORT_WORKER_MAX_SEC:
            return "timeout"
        time.sleep(poll_sec)


def _spawn_worker(exe, work_dir, logf, title, prompt, model):
    cmd = [exe, "run"]
    if model:
        cmd += ["--model", model]
    cmd += ["--auto", "--archived", "--title", title, prompt]
    return subprocess.Popen(
        cmd, cwd=str(work_dir), env=worker_child_env(),
        stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
        creationflags=NO_WINDOW_FLAGS)


def _fail_job(job, message, exit_code=-1):
    with LOCK:
        job["status"] = "failed"
        job["exit_code"] = exit_code
        job["error"] = message


def _supervise_worker(jid, exe, work_dir, log_path, remaining, title, prompt):
    """Own the job after the synchronous first spawn.

    Switch models ONLY when the attempt ended unusable BEFORE any progress
    marker. Once progress commits, never respawn - wait for the worker and
    report its real exit code. Timeouts fail closed with a plain error.
    """
    job = JOBS.get(jid)
    if job is None:
        return
    try:
        while True:
            proc = job.get("proc")
            if proc is None:
                return
            outcome = _watch_worker(proc, log_path, job.get("attempt_offset", 0))
            if outcome == "progress":
                rc = proc.wait()
                with LOCK:
                    job["status"] = "done" if rc == 0 else "failed"
                    job["exit_code"] = rc
                return
            if outcome == "timeout":
                _kill_proc(proc)
                _fail_job(job, "the worker made no progress and was stopped")
                return
            if outcome == "unusable":
                _kill_proc(proc)
                if not remaining:
                    _fail_job(job, "every free sorter model hit a usage limit or was unavailable")
                    return
                model = remaining.pop(0)
                offset = _log_size(log_path)
                logf = open(log_path, "ab")
                try:
                    logf.write(f"worker attempt: switching to {model or 'your OpenCode default'}\n".encode("utf-8"))
                    logf.flush()
                    try:
                        new_proc = _spawn_worker(exe, work_dir, logf, title, prompt, model)
                    except OSError as e:
                        _fail_job(job, f"worker could not be restarted: {e}")
                        return
                finally:
                    logf.close()
                with LOCK:
                    job["proc"] = new_proc
                    job["model"] = model
                    job["attempt_offset"] = offset
                continue
            # outcome == "exit": worker ended without progress markers.
            rc = proc.wait()
            text, _ = _read_log_from(log_path, job.get("attempt_offset", 0))
            unusable = bool(FREE_LIMIT_RE.search(text) or MODEL_UNUSABLE_RE.search(text))
            if rc == 0 or not unusable or not remaining:
                with LOCK:
                    job["status"] = "done" if rc == 0 else "failed"
                    job["exit_code"] = rc
                    if rc != 0 and unusable and not remaining:
                        job["error"] = "every free sorter model hit a usage limit or was unavailable"
                return
            model = remaining.pop(0)
            offset = _log_size(log_path)
            logf = open(log_path, "ab")
            try:
                logf.write(f"worker attempt: switching to {model or 'your OpenCode default'}\n".encode("utf-8"))
                logf.flush()
                try:
                    new_proc = _spawn_worker(exe, work_dir, logf, title, prompt, model)
                except OSError as e:
                    _fail_job(job, f"worker could not be restarted: {e}")
                    return
            finally:
                logf.close()
            with LOCK:
                job["proc"] = new_proc
                job["model"] = model
                job["attempt_offset"] = offset
    finally:
        with LOCK:
            job["supervisor_alive"] = False
            if job.get("status") == "running" and job.get("proc") is not None:
                rc = job["proc"].poll()
                if rc is not None:
                    job["status"] = "done" if rc == 0 else "failed"
                    job["exit_code"] = rc


def list_available_models(exe):
    if not exe:
        return []
    try:
        r = subprocess.run([exe, "models"], capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW_FLAGS)
        return [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    except Exception:
        return []


def resolve_sorter_model(exe, force=False):
    env_value = os.environ.get("CLIPVAULT_SORTER_MODEL", "")
    key = (exe, env_value)
    if not force and SORTER_MODEL_CACHE["key"] == key:
        return SORTER_MODEL_CACHE["value"]
    available = list_available_models(exe) if not env_value.strip() else []
    result = pick_sorter_model(env_value, available)
    SORTER_MODEL_CACHE.update({"key": key, "value": result})
    return result


# --- Sorter permission cage -------------------------------------------------
# The cage machinery lives in worker_cage.py (shared with the file-mode CLI
# in sort_once.py so neither launch path can spawn an uncaged --auto worker).
# The names are re-exported here and _prepare_caged_job keeps calling this
# module's globals, preserving serve_index's behaviour and test patch points.
from worker_cage import (  # noqa: E402,F401
    CageError, REDESCRIBE_WORKER_PARENT, SORT_WORKER_PARENT,
    build_cage_config, cage_present_in_debug_output, count_permission_denials,
    verify_worker_cage, worker_child_env, write_worker_cage,
)


def _prepare_caged_job(exe, job_dir, config):
    """Write the cage, then verify it loads. Returns (True, '') to proceed
    or (False, plain-language reason) - callers must not spawn on False."""
    try:
        write_worker_cage(job_dir, config)
    except CageError as e:
        return False, str(e)
    return verify_worker_cage(exe, job_dir, config["permissions"])


def parse_vault_version(body):
    """Version string from a served Clip Vault page, or None if absent."""
    m = re.search(r"Clip Vault v([0-9]+(?:\.[0-9]+)*)", body or "")
    return m.group(1) if m else None


def vault_version_conflict(running, current=VERSION):
    """True when something responded on the port but is not this version.

    `running` None means nothing usable responded (port looks free);
    "" means an HTTP response with no recognizable version pill.
    """
    if running is None:
        return False
    return running != current


def running_vault_version(port, timeout=2.0):
    """Ask the server already on `port` what version it is serving.

    Returns its version string, "" when something responded without a
    recognizable version, or None when nothing usable responded.
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=timeout) as resp:
            body = resp.read(262144).decode("utf-8", errors="replace")
    except Exception:
        return None
    return parse_vault_version(body) or ""


def _read_bounded(resp, limit=UPDATE_JSON_MAX_BYTES):
    """Read a response body capped at `limit` bytes; raise ValueError if
    the body is larger (never buffers an unbounded upstream body)."""
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"response too large (over {limit} bytes) - aborting")
    return data


def _cache_update_failure(result, now, force):
    result.update({"ok": False})
    if not force:
        with UPDATE_CACHE_LOCK:
            UPDATE_NEG_CACHE.update({"at": now, "data": dict(result)})
    return result


def fetch_latest_release(force=False):
    """Check GitHub Releases for a newer Clip Vault (notify-only, phase 1).

    Successful results are cached for UPDATE_TTL_SEC; manual checks pass
    force=True (bypassing both caches). Failures are negative-cached for
    UPDATE_NEG_TTL_SEC on non-force calls so the public update-status
    poll cannot force repeated outbound fetches. Malformed upstream JSON
    (non-string tag/body, non-dict assets, oversized version components,
    over-cap bodies) yields a plain {ok: False, error: ...} result --
    this function never raises.
    """
    now = time.time()
    with UPDATE_CACHE_LOCK:
        cached, cached_at = UPDATE_CACHE["data"], UPDATE_CACHE["at"]
        neg, neg_at = UPDATE_NEG_CACHE["data"], UPDATE_NEG_CACHE["at"]
    if not force and cached is not None and now - cached_at < UPDATE_TTL_SEC:
        return cached
    if not force and neg is not None and now - neg_at < UPDATE_NEG_TTL_SEC:
        return dict(neg)
    result = {"ok": True, "current_version": VERSION, "update_available": False,
              "latest_version": None, "release_url": None, "asset_url": None,
              "asset_name": None, "asset_size": None, "published_at": None, "checksum_url": None, "whats_new": None,
              "whats_new_groups": None,
              "checked_at": int(now)}
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
            headers={"User-Agent": f"ClipVault-Updater/{VERSION}",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(_read_bounded(resp).decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("unexpected GitHub response (not a JSON object)")
        tag_raw = data.get("tag_name")
        if tag_raw is None:
            tag = ""
        elif isinstance(tag_raw, str):
            tag = tag_raw
        else:
            raise ValueError("unexpected GitHub response (tag_name is not a string)")
        result["latest_version"] = tag[1:] if tag[:1] in ("v", "V") else tag
        result["release_url"] = safe_github_url(data.get("html_url"), "https://github.com/ParaNyx/ClipVault/releases/")
        result["published_at"] = data.get("published_at")
        body = data.get("body")
        result["whats_new"] = release_whats_new(body if isinstance(body, str) else "") or None
        assets = data.get("assets") if isinstance(data.get("assets"), list) else []
        asset = pick_release_asset(assets)
        if asset:
            result["asset_name"] = asset.get("name")
            result["asset_url"] = safe_github_url(asset.get("browser_download_url"))
            size = asset.get("size")
            result["asset_size"] = size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None
        for a in assets:
            if isinstance(a, dict) and str(a.get("name", "")).upper() == "SHA256SUMS.TXT":
                result["checksum_url"] = safe_github_url(a.get("browser_download_url"))
                break
        result["update_available"] = is_newer_version(tag, VERSION)
    except Exception as e:
        result.update({"ok": False, "error": str(e)[:200]})
        return _cache_update_failure(result, now, force)
    if result["update_available"]:
        # Multi-version jump: also fetch the intervening stable releases so
        # the UI can group notes under version headings instead of showing
        # only the latest release's bullets. Any failure here degrades to
        # the single-release whats_new above.
        try:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{UPDATE_REPO}/releases?per_page=30",
                headers={"User-Agent": f"ClipVault-Updater/{VERSION}",
                         "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=6) as resp:
                releases = json.loads(_read_bounded(resp).decode("utf-8-sig"))
            if isinstance(releases, list):
                groups = group_release_notes(releases, VERSION, result["latest_version"])
                if groups:
                    result["whats_new_groups"] = groups
        except Exception:
            pass
    result["checked_at"] = int(now)
    with UPDATE_CACHE_LOCK:
        UPDATE_CACHE.update({"at": now, "data": result})
        UPDATE_NEG_CACHE.update({"at": 0.0, "data": None})
    return result



def _download_file(url, dest, max_bytes=None, expected_size=None):
    """Stream a download to `dest` with a hard byte cap.

    Cap: `max_bytes` when given, else the release asset's declared size
    (expected_size) when known, else UPDATE_DOWNLOAD_MAX_BYTES. The
    absolute ceiling UPDATE_DOWNLOAD_MAX_BYTES always applies. Oversize
    aborts with a plain ValueError and removes the partial file -- no
    partial download is ever left registered for the updater.
    """
    if max_bytes is not None:
        limit = int(max_bytes)
    elif isinstance(expected_size, int) and not isinstance(expected_size, bool) and expected_size > 0:
        limit = int(expected_size)
    else:
        limit = UPDATE_DOWNLOAD_MAX_BYTES
    limit = min(limit, UPDATE_DOWNLOAD_MAX_BYTES)
    dest = Path(dest)
    req = urllib.request.Request(url, headers={"User-Agent": f"ClipVault-Updater/{VERSION}"})
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"download too large (over {limit} bytes) - aborting update")
                out.write(chunk)
    except Exception:
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    return total


def _active_job_error():
    """L8: plain refusal while any sort/trim/share job is queued/running -
    applying an update exits this process shortly after spawning the
    updater, which would kill such a job mid-write."""
    try:
        registries = (("sort", JOBS), ("trim", TRIM_JOBS), ("share", SHARE_JOBS))
    except NameError:
        registries = ()
    for kind, registry in registries:
        try:
            jobs = list(registry.values())
        except Exception:
            continue
        for job in jobs:
            if isinstance(job, dict) and job.get("status") in ("queued", "running"):
                return f"cannot apply update while a {kind} job is running - wait for it to finish"
    return None


def start_update_apply(port=8765):
    active = _active_job_error()
    if active:
        return {"ok": False, "error": active}
    if not UPDATE_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "an update is already in progress"}
    try:
        return _start_update_apply_locked(port=port)
    finally:
        UPDATE_LOCK.release()


def _start_update_apply_locked(port=8765):
    """Phase 2: download + verify the latest release, then hand over to the
    detached updater (tools/apply_update.py) which swaps files and restarts
    this server. This process exits shortly after spawning the updater."""
    active = _active_job_error()
    if active:
        return {"ok": False, "error": active}
    info = fetch_latest_release(force=False)
    if not info.get("ok"):
        return {"ok": False, "error": info.get("error") or "update check failed"}
    if not info.get("update_available"):
        return {"ok": False, "error": "no update available"}
    asset_url, checksum_url = info.get("asset_url"), info.get("checksum_url")
    asset_name, latest = info.get("asset_name"), info.get("latest_version")
    if not asset_url or not checksum_url:
        return {"ok": False, "error": "latest release is missing its zip or SHA256SUMS.txt asset"}
    upd_dir = PROJECT / "_update"
    upd_dir.mkdir(exist_ok=True)
    zip_path = upd_dir / f"download-{latest}.zip"
    sums_path = upd_dir / "SHA256SUMS.txt"
    try:
        _download_file(asset_url, zip_path, expected_size=info.get("asset_size"))
        _download_file(checksum_url, sums_path, max_bytes=CHECKSUM_MAX_BYTES)
        expected = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace")).get(asset_name)
        if not expected:
            return {"ok": False, "error": f"no checksum for {asset_name} in SHA256SUMS.txt"}
        digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        if digest.lower() != expected.lower():
            return {"ok": False, "error": "checksum mismatch - aborting update"}
        staged = upd_dir / f"staged-{latest}"
        if staged.exists():
            shutil.rmtree(staged)
        update_mod.safe_extract_zip(zip_path, staged)
        if not (staged / "tools" / "serve_index.py").is_file():
            return {"ok": False, "error": "downloaded zip does not look like a Clip Vault release"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    backup = upd_dir / f"backup-{latest}-{int(time.time())}"
    logfh = open(upd_dir / "update-apply.log", "ab")
    # Detached-updater handoff (allowlisted in test_no_window_subprocess.py):
    # DETACHED_PROCESS gives the updater no console by construction;
    # CREATE_NO_WINDOW must NOT be stacked on it.
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    cmd = [sys.executable, str(TOOLS / "apply_update.py"),
           "--repo", str(PROJECT), "--staged", str(staged), "--backup", str(backup),
           "--port", str(port), "--expected", str(latest)]
    try:
        subprocess.Popen(cmd, cwd=str(PROJECT), stdin=subprocess.DEVNULL,
                         stdout=logfh, stderr=subprocess.STDOUT,
                         close_fds=True, creationflags=flags)
    finally:
        logfh.close()
    threading.Timer(1.5, os._exit, args=[0]).start()
    return {"ok": True, "started": True, "latest_version": latest,
            "message": f"Update to v{latest} verified - installing and restarting..."}


def estimate_progress(text, status):
    """Rough determinate progress from worker-log milestones."""
    if status == "done":
        return 100, "Done"
    import re as _re
    def has(pat):
        return _re.search(pat, text) is not None
    if "index ->" in text:
        return 95, "Rebuilding index"
    if "redescribe apply" in text:
        return 85, "Applying descriptions"
    if has(r"c\d{3} (SORTED|REVIEW)"):
        return 88, "Applying decisions"
    if "REDESCRIBE_READY" in text:
        return 55, "Analyzing frames"
    if "decisions.json" in text:
        return 72, "Writing decisions"
    if has(r"Read.*c\d{3}_\d+\.jpg"):
        return 58, "Analyzing frames"
    if "sheet_" in text and "Read" in text:
        return 48, "Reading contact sheets"
    if "WORKDIR=" in text:
        return 35, "Extracting frames"
    if "frames:" in text:
        return 26, "Extracting frames"
    if has(r"redescribe(\.py)? prepare") or "redescribe prepare" in text:
        return 30, "Preparing frames"
    if has(r"waiting for \d+ background job"):
        return 25, "Extracting frames"
    return 10, "Starting worker"

def start_sort_job():
    st = inbox_status()
    if not st["ready"] and not st["writing"]:
        return {"ok": True, "started": False, "message": "Inbox is empty — nothing to sort."}
    if not st["ready"]:
        names = ", ".join(w["name"] for w in st["writing"])
        return {"ok": True, "started": False,
                "message": f"Still being written by OBS ({names}) — try again in a few seconds."}
    with LOCK:
        for job in JOBS.values():
            if job["status"] == "running":
                return {"ok": True, "started": False, "running": True, "job_id": job["id"],
                        "message": "A sort is already running — showing its progress."}
        exe = find_opencode_cli()
        if not exe:
            return {"ok": False, "started": False,
                    "message": "opencode CLI not found - install the free OpenCode desktop app from opencode.ai, open it once to sign in (free console account) or configure a model provider, then restart Clip Vault. Manual Review approval works without it."}
        JOB_SEQ[0] += 1
        jid = f"job{JOB_SEQ[0]}-{datetime.now():%H%M%S}"
        runs = TOOLS/"runs"; runs.mkdir(parents=True, exist_ok=True)
        log_path = runs/f"website-sort-{jid}.log"
        sorter_model, sorter_source = resolve_sorter_model(exe)
        logf = open(log_path, "ab")
        logf.write(f"sorter model: {sorter_model or 'your OpenCode default'} ({sorter_source})\n".encode("utf-8"))
        models = sorter_model_chain(exe, sorter_model)
        if not models:
            logf.write("no free OpenCode vision model available - not starting (sorting never uses paid models)\n".encode("utf-8"))
            logf.close()
            return {"ok": False, "started": False,
                    "message": "No free OpenCode vision model is available right now - sorting never uses paid models. Open OpenCode and sign in (free account), or set CLIPVAULT_SORTER_MODEL to a model you have configured."}
        # Permission cage: spawn from a dedicated per-job dir holding the
        # generated cage config, verified via `debug config` first. If the
        # cage cannot be written or verified the job aborts here - the
        # worker is never spawned uncaged.
        job_dir = SORT_WORKER_PARENT / jid
        cage = build_cage_config(ROOT, LIBRARY, job_dir, worker_parent=SORT_WORKER_PARENT)
        cage_ok, cage_why = _prepare_caged_job(exe, job_dir, cage)
        if not cage_ok:
            logf.write(f"cage check failed - worker NOT started: {cage_why}\n".encode("utf-8"))
            logf.close()
            return {"ok": False, "started": False,
                    "message": f"Sorter permission cage check failed - the worker was not started. {cage_why}"}
        logf.write(f"cage verified: {job_dir / 'opencode.json'}\n".encode("utf-8"))
        logf.flush()
        try:
            attempt_offset = log_path.stat().st_size
        except OSError:
            attempt_offset = 0
        proc = _spawn_worker(exe, job_dir, logf, "Clip Sorter Worker", SORT_PROMPT, models[0])
        logf.close()
        JOBS[jid] = {"id": jid, "proc": proc, "log_path": str(log_path), "model": models[0], "model_source": sorter_source,
                     "worker_dir": str(job_dir), "attempt_offset": attempt_offset,
                     "supervisor_alive": True,
                     "started_at": datetime.now().isoformat(timespec="seconds"),
                     "status": "running", "exit_code": None}
        threading.Thread(target=_supervise_worker,
                         args=(jid, exe, job_dir, log_path, models[1:],
                               "Clip Sorter Worker", SORT_PROMPT),
                         daemon=True).start()
        return {"ok": True, "started": True, "job_id": jid,
                "message": f"Sorting {len(st['ready'])} clip(s) with {models[0] or 'your OpenCode default'} — the worker is looking at their frames…"}

def redescribe_eligible_count():
    try:
        lib = json.loads((PROJECT / "library.json").read_text(encoding="utf-8-sig"))
    except Exception:
        return 0
    return sum(1 for c in lib.get("clips", []) if c.get("status") in ("sorted", "review"))


def start_redescribe_job():
    """Spawn the OpenCode worker in redescribe mode (descriptions only)."""
    count = redescribe_eligible_count()
    if not count:
        return {"ok": True, "started": False, "message": "No sorted/review clips in the library to redescribe."}
    with LOCK:
        for job in JOBS.values():
            if job["status"] == "running":
                return {"ok": True, "started": False, "running": True, "job_id": job["id"],
                        "message": "A job is already running — showing its progress."}
        exe = find_opencode_cli()
        if not exe:
            return {"ok": False, "started": False,
                    "message": "opencode CLI not found - install the free OpenCode desktop app from opencode.ai, then restart Clip Vault."}
        JOB_SEQ[0] += 1
        jid = f"rjob{JOB_SEQ[0]}-{datetime.now():%H%M%S}"
        runs = TOOLS / "runs"; runs.mkdir(parents=True, exist_ok=True)
        log_path = runs / f"website-redescribe-{jid}.log"
        sorter_model, sorter_source = resolve_sorter_model(exe)
        logf = open(log_path, "ab")
        logf.write(f"redescribe model: {sorter_model or 'your OpenCode default'} ({sorter_source})\n".encode("utf-8"))
        models = sorter_model_chain(exe, sorter_model)
        if not models:
            logf.write("no free OpenCode vision model available - not starting (redescribe never uses paid models)\n".encode("utf-8"))
            logf.close()
            return {"ok": False, "started": False,
                    "message": "No free OpenCode vision model is available right now - redescribe never uses paid models. Open OpenCode and sign in (free account), or set CLIPVAULT_SORTER_MODEL to a model you have configured."}
        workdir = REDESCRIBE_WORKER_PARENT / jid
        workdir.mkdir(parents=True, exist_ok=True)
        # Same cage as the sorter, with the redescribe workdir as both the
        # spawn cwd and the decisions location. Verified before spawning;
        # on failure the job aborts and the worker never starts.
        cage = build_cage_config(ROOT, LIBRARY, workdir)
        cage_ok, cage_why = _prepare_caged_job(exe, workdir, cage)
        if not cage_ok:
            logf.write(f"cage check failed - worker NOT started: {cage_why}\n".encode("utf-8"))
            logf.close()
            return {"ok": False, "started": False,
                    "message": f"Redescribe permission cage check failed - the worker was not started. {cage_why}"}
        logf.write(f"cage verified: {workdir / 'opencode.json'}\n".encode("utf-8"))
        logf.flush()
        prompt = REDESCRIBE_PROMPT_TEMPLATE.format(library=LIBRARY, workdir=workdir,
                                                   worker_md=TOOLS / "WORKER.md")
        try:
            attempt_offset = log_path.stat().st_size
        except OSError:
            attempt_offset = 0
        proc = _spawn_worker(exe, workdir, logf, "Clip Redescribe Worker", prompt, models[0])
        logf.close()
        JOBS[jid] = {"id": jid, "proc": proc, "log_path": str(log_path), "model": models[0], "model_source": sorter_source,
                     "worker_dir": str(workdir), "attempt_offset": attempt_offset,
                     "supervisor_alive": True,
                     "started_at": datetime.now().isoformat(timespec="seconds"),
                     "status": "running", "exit_code": None}
        threading.Thread(target=_supervise_worker,
                         args=(jid, exe, workdir, log_path, models[1:],
                               "Clip Redescribe Worker", prompt),
                         daemon=True).start()
        return {"ok": True, "started": True, "job_id": jid,
                "message": f"Redescribing {count} clip(s) with {models[0] or 'your OpenCode default'} — descriptions update in place, files don't move…"}


def sort_status(jid):
    with LOCK:
        job = JOBS.get(jid or "")
    if job is None:
        return {"ok": False, "error": f"unknown job {jid!r}"}
    proc = job.get("proc")
    supervised = bool(job.get("supervisor_alive"))
    if supervised:
        # The supervisor may be mid-switch between attempts: the job is
        # still running even though the last proc already exited.
        with LOCK:
            job["status"] = "running"
        rc = None
    else:
        rc = proc.poll() if proc is not None else job.get("exit_code")
        with LOCK:
            if rc is None:
                job["status"] = "running"
            else:
                job["status"] = "done" if rc == 0 else "failed"
                job["exit_code"] = rc
    tail = ""
    markers_text = ""
    try:
        data = Path(job["log_path"]).read_bytes()
        markers_text = data[-262144:].decode("utf-8", errors="replace")
        tail = markers_text[-6000:]
    except Exception:
        pass
    with LOCK:
        status_now = job["status"]
        error_now = job.get("error")
    progress, phase = estimate_progress(markers_text, status_now)
    out = {"ok": True, "job_id": jid, "status": status_now, "exit_code": job.get("exit_code"),
           "started_at": job["started_at"], "progress": progress, "phase": phase, "log_tail": tail,
           "permission_denials": count_permission_denials(markers_text),
           "worker_dir": job.get("worker_dir"), "model": job.get("model")}
    if error_now:
        out["error"] = error_now
    return out

SHARE_JOBS = {}
SHARE_LOCK = threading.Lock()

def _share_worker(clip_id):
    # M5: hold SHARE_LOCK only around job-dict reads/writes (mirroring
    # _trim_worker), never across compression/upload or the index rebuild,
    # so share_status/current_share return promptly with live progress.
    with SHARE_LOCK:
        job = SHARE_JOBS.get(clip_id)
        if job is None:
            return
        job["status"] = "running"

    def cb(pct, phase):
        with SHARE_LOCK:
            job["progress"] = pct; job["phase"] = phase
    try:
        lib = apply_review._load_lib()
        rec = next((c for c in lib["clips"] if c["id"] == clip_id), None)
        if rec is None:
            raise ValueError(f"no such clip id {clip_id}")
        share = share_mod.share_record(rec, progress_cb=cb)
        subprocess.run([sys.executable, str(TOOLS/"build_index.py")],
                       capture_output=True, text=True, timeout=900,
                       creationflags=NO_WINDOW_FLAGS)
        with SHARE_LOCK:
            job.update(status="done", progress=100, phase="Done", url=share["url"], share=share, error=None)
    except Exception as e:
        with SHARE_LOCK:
            job.update(status="failed", phase="Failed", error=str(e))

def start_share(clip_id):
    lib = apply_review._load_lib()
    if not any(c["id"] == clip_id for c in lib["clips"]):
        return {"ok": False, "message": f"no such clip id {clip_id}"}
    with SHARE_LOCK:
        existing = SHARE_JOBS.get(clip_id)
        if existing and existing["status"] in ("queued", "running"):
            return {"ok": True, "started": False, "running": True, "clip_id": clip_id,
                    "message": "Sharing already in progress for this clip."}
        SHARE_JOBS[clip_id] = {"clip_id": clip_id, "status": "queued", "phase": "Queued", "progress": 0,
                                "started_at": datetime.now().isoformat(timespec="seconds"),
                                "url": None, "error": None, "share": None}
    threading.Thread(target=_share_worker, args=(clip_id,), daemon=True).start()
    return {"ok": True, "started": True, "clip_id": clip_id,
            "message": "Sharing started — compressing and uploading…"}

def share_status(clip_id):
    with SHARE_LOCK:
        job = SHARE_JOBS.get(clip_id)
        return {"ok": True, "job": dict(job) if job else None}

def current_share():
    with SHARE_LOCK:
        if not SHARE_JOBS:
            return {"ok": True, "job": None}
        latest = list(SHARE_JOBS.values())[-1]
        return {"ok": True, "job": dict(latest)}

TRIM_JOBS = {}
TRIM_LOCK = threading.Lock()
TRIM_SEQ = [0]


def _trim_worker(job_id, clip_id, start, end, trash_original, playlist_ids=None, new_playlist_names=None, validated_info=None):
    with TRIM_LOCK:
        job = TRIM_JOBS[job_id]
        job["status"] = "running"

    def cb(pct, phase):
        with TRIM_LOCK:
            job["progress"] = pct; job["phase"] = phase
    try:
        result = trim_mod.do_trim(clip_id, start, end, trash_original=trash_original,
                                  progress_cb=cb, rebuild=True, playlist_ids=playlist_ids,
                                  new_playlist_names=new_playlist_names,
                                  validated_info=validated_info)
        with TRIM_LOCK:
            job.update(status="done", progress=100, phase="Done", error=None, result=result)
    except Exception as e:
        with TRIM_LOCK:
            job.update(status="failed", phase="Failed", error=str(e))


def start_trim(clip_id, start, end, trash_original=False, playlist_ids=None,
               new_playlist_names=None, playlist_id=None):
    """Validate synchronously (plain-message failures), then run the cut as
    an async job like share. One trim at a time: concurrent jobs would race
    the atomic library.json write."""
    # Playlist ids/names are validated in this synchronous phase, before
    # any ffmpeg/file work (get_trim_info probes below, the worker cuts
    # later; new playlists are only created inside the worker's single
    # atomic library write): a bad id/name fails plainly, nothing touched.
    try:
        pl_lib = trim_mod._load_lib()
        _pl_recs, normalized_new_names = trim_mod.validate_playlists(
            pl_lib, playlist_ids=playlist_ids, new_playlist_names=new_playlist_names,
            playlist_id=playlist_id)
        normalized_playlist_ids = [p.get("id") for p in _pl_recs]
    except Exception as e:
        return {"ok": False, "message": str(e)}
    # One-at-a-time gate BEFORE any probing: a second trim request while
    # one runs must shed load immediately, not re-run full ffprobe scans.
    # (Re-checked atomically when the job is created below.)
    with TRIM_LOCK:
        for job in TRIM_JOBS.values():
            if job["status"] in ("queued", "running"):
                return {"ok": True, "started": False, "running": True, "job_id": job["job_id"],
                        "message": "A trim is already running - showing its progress."}
    try:
        info = trim_mod.get_trim_info(clip_id)
        snapped_start, snapped_end = trim_mod.validate_range(start, end, info["duration"], info["keyframes"])
    except (ValueError, RuntimeError) as e:
        return {"ok": False, "message": str(e)}
    with TRIM_LOCK:
        for job in TRIM_JOBS.values():
            if job["status"] in ("queued", "running"):
                return {"ok": True, "started": False, "running": True, "job_id": job["job_id"],
                        "message": "A trim is already running - showing its progress."}
        TRIM_SEQ[0] += 1
        job_id = f"tjob{TRIM_SEQ[0]}-{datetime.now():%H%M%S}"
        TRIM_JOBS[job_id] = {"job_id": job_id, "clip_id": clip_id, "status": "queued",
                             "phase": "Queued", "progress": 0, "start": snapped_start, "end": snapped_end,
                             "trash_original": bool(trash_original),
                             "playlist_ids": normalized_playlist_ids,
                             "new_playlist_names": normalized_new_names,
                             "started_at": datetime.now().isoformat(timespec="seconds"),
                             "error": None, "result": None}
    # Thread the validated (cached) probe info into the worker so the cut
    # does not re-probe media+keyframes a second/third time.
    threading.Thread(target=_trim_worker, args=(job_id, clip_id, snapped_start, snapped_end, bool(trash_original), normalized_playlist_ids, normalized_new_names, info), daemon=True).start()
    return {"ok": True, "started": True, "job_id": job_id,
            "start": snapped_start, "end": snapped_end,
            "message": "Trimming copy (stream copy, no re-encode)\u2026"}


def trim_status(job_id):
    with TRIM_LOCK:
        job = TRIM_JOBS.get(job_id or "")
        if job is None:
            return {"ok": False, "error": f"unknown trim job {job_id!r}"}
        return {"ok": True, "job": dict(job)}

def current_job():
    with LOCK:
        if not JOBS:
            return {"ok": True, "job": None}
        latest = list(JOBS.values())[-1]["id"]
    return {"ok": True, "job": sort_status(latest)}

MEDIA_EXTS = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".m4v", ".jpg", ".jpeg", ".png", ".gif", ".ico", ".woff2", ".html"}

class Handler(BaseHTTPRequestHandler):
    server_version = "ClipVault/1.0"

    def _send_security_headers(self):
        # L1: anti-framing only (no script-breaking full CSP).
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler.send_error emits its own response; flag it
        # so end_headers injects the security headers there too.
        self._in_send_error = True
        try:
            super().send_error(code, message, explain)
        finally:
            self._in_send_error = False

    def end_headers(self):
        if getattr(self, "_in_send_error", False):
            self._send_security_headers()
        super().end_headers()

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self._send_security_headers()
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _resolve(self, url_path):
        rel = unquote(url_path).lstrip("/")
        if rel in ("", "index.html"):
            rel = "index.html"
        return contained_path(ROOT, rel)

    def _serve_index(self, path):
        data = path.read_bytes().replace(b"__CLIPVAULT_SESSION_TOKEN__", SESSION_TOKEN.encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._send_security_headers()
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_file(self, path):
        if path.name.lower() == "index.html":
            self._serve_index(path)
            return
        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        range_hdr = self.headers.get("Range", "")
        start, end, partial = 0, size - 1, False
        if range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",")[0].strip()
            a, _, b = spec.partition("-")
            try:
                if a == "":
                    start = max(0, size - int(b))
                else:
                    start = int(a)
                    if b:
                        end = int(b)
                end = min(end, size - 1)
                partial = True
            except ValueError:
                partial = False
        length = end - start + 1
        if length <= 0:
            self.send_error(416, "Invalid range")
            return
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self._send_security_headers()
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if path.name.lower() == "index.html":
            self.send_header("Cache-Control", "no-cache")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(1024*1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _require_token(self):
        if session_token_ok(self.headers):
            return True
        self._send_json(403, {"ok": False, "error": "missing or invalid session token - reload the page via the desktop shortcut"})
        return False

    def _read_body(self, limit=MAX_POST_BODY):
        raw = self.headers.get("Content-Length", "0") or "0"
        try:
            n = int(raw)
        except ValueError:
            raise ValueError("bad Content-Length")
        if n < 0 or n > limit:
            raise ValueError("request body too large")
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        parsed = urlparse(self.path)
        if not valid_host_header(self.headers, self.server.server_address[1]):
            self._send_json(403, {"ok": False, "error": "invalid Host header"})
            return
        if parsed.path.startswith("/api/"):
            # Everything under /api/ needs the session token except the
            # plain (non-force) update-status read used by the updater
            # health check and the poll that detects a restarting server.
            is_public_status = (parsed.path == "/api/update-status"
                                and "force=1" not in (parsed.query or ""))
            if not is_public_status and not self._require_token():
                return
        if parsed.path == "/api/inbox-status":
            self._send_json(200, {"ok": True, **inbox_status()})
            return
        if parsed.path == "/api/disk-status":
            du = shutil.disk_usage(LIBRARY)
            self._send_json(200, {"ok": True, "free_bytes": du.free, "total_bytes": du.total,
                                  "used_bytes": du.used, "free_gb": f"{du.free/1e9:.1f} GB"})
            return
        if parsed.path == "/api/sort-status":
            jid = (parse_qs(parsed.query).get("job") or [""])[0]
            self._send_json(200, sort_status(jid))
            return
        if parsed.path == "/api/update-status":
            force = "force=1" in (parsed.query or "")
            self._send_json(200, fetch_latest_release(force=force))
            return
        if parsed.path == "/api/current-job":
            self._send_json(200, current_job())
            return
        if parsed.path == "/api/current-share":
            self._send_json(200, current_share())
            return
        if parsed.path == "/api/share-status":
            try:
                cid = int((parse_qs(parsed.query).get("id") or ["0"])[0])
            except ValueError:
                cid = 0
            self._send_json(200, share_status(cid))
            return
        if parsed.path == "/api/trim-keyframes":
            raw_id = (parse_qs(parsed.query).get("id") or [""])[0]
            cid = int(raw_id) if re.fullmatch(r"-?\d+", raw_id or "") else raw_id
            if cid == "" or cid is None:
                self._send_json(400, {"ok": False, "error": "missing clip id"})
                return
            try:
                _tinfo = trim_mod.get_trim_info(cid)
                _tinfo.pop("_probe_cache_key", None)  # internal identity binding, never serialized
                self._send_json(200, {"ok": True, **_tinfo})
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except RuntimeError as e:
                self._send_json(500, {"ok": False, "error": str(e)})
            return
        if parsed.path == "/api/trim-status":
            jid = (parse_qs(parsed.query).get("job") or [""])[0]
            self._send_json(200, trim_status(jid))
            return
        if parsed.path.startswith("/media/"):
            rel = unquote(parsed.path[len("/media/"):])
            target = contained_path(LIBRARY, rel)
            if target is None or target.suffix.lower() not in VIDEO_EXTS or not target.is_file():
                self.send_error(404, "Not found")
                return
            self._serve_file(target)
            return
        target = self._resolve(parsed.path)
        if target is None or not target.is_file():
            self.send_error(404, "Not found")
            return
        if target.suffix.lower() in MEDIA_EXTS or parsed.path in ("/", "/index.html"):
            self._serve_file(target)
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        if not valid_host_header(self.headers, self.server.server_address[1]):
            self._send_json(403, {"ok": False, "error": "invalid Host header"})
            return
        if not self._require_token():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/api/update/apply":
            try:
                self._read_body()
                result = start_update_apply(port=self.server.server_address[1])
                self._send_json(200 if result.get("ok") else 400, result)
            except Exception as e:
                self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})
            return
        if parsed.path == "/api/sort":
            try:
                self._read_body()
                result = start_sort_job()
                self._send_json(200 if result.get("ok") else 500, result)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})
            return
        if parsed.path == "/api/redescribe":
            try:
                self._read_body()
                result = start_redescribe_job()
                self._send_json(200 if result.get("ok") else 500, result)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})
            return
        if parsed.path == "/api/share":
            try:
                raw = self._read_body()
                data = json.loads(raw.decode("utf-8-sig")) if raw else {}
                if not isinstance(data, dict):
                    raise ValueError("request body must be a JSON object")
                clip_id = data.get("id")
                if not isinstance(clip_id, int):
                    raise ValueError("missing integer clip id")
                # Catbox is the only provider now. A legacy "provider" field
                # is tolerated only for "auto"/"catbox" (cached pages).
                provider = data.get("provider")
                if provider not in (None, "auto", "catbox"):
                    raise ValueError(f"unknown share provider {provider!r} (Catbox only)")
                result = start_share(clip_id)
                self._send_json(200 if result.get("ok") else 400, result)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})
            return
        if parsed.path == "/api/trim":
            try:
                raw = self._read_body()
                data = json.loads(raw.decode("utf-8-sig")) if raw else {}
                if not isinstance(data, dict):
                    raise ValueError("request body must be a JSON object")
                clip_id = data.get("id")
                if isinstance(clip_id, bool) or clip_id is None or clip_id == "":
                    raise ValueError("missing clip id")
                trash_original = data.get("trash_original", False)
                if not isinstance(trash_original, bool):
                    raise ValueError("trash_original must be true or false")
                playlist_ids = data.get("playlist_ids")
                if playlist_ids is None and "playlist_id" in data:
                    playlist_ids = data.get("playlist_id")
                if playlist_ids is not None and not isinstance(playlist_ids, list):
                    raise ValueError("playlist_ids must be a list of playlist ids")
                new_playlist_names = data.get("new_playlist_names")
                if new_playlist_names is not None and not isinstance(new_playlist_names, list):
                    raise ValueError("new_playlist_names must be a list of playlist names")
                result = start_trim(clip_id, data.get("start"), data.get("end"), trash_original,
                                    playlist_ids=playlist_ids, new_playlist_names=new_playlist_names)
                self._send_json(200 if result.get("ok") else 400, result)
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})
            return
        if parsed.path != "/api/review":
            self._send_json(404, {"ok": False, "error": "unknown endpoint"})
            return
        try:
            raw = self._read_body()
            if not raw:
                raise ValueError("bad Content-Length")
            data = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(data, dict):
                raise ValueError("request body must be a JSON object")
            decisions = data.get("decisions")
            with LOCK:
                results = apply_review.apply_decisions_list(decisions, rebuild=True)
            ok = all(r["ok"] for r in results)
            self._send_json(200 if ok else 400, {"ok": ok, "results": results})
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except Exception as e:
            self._send_json(500, {"ok": False, "error": f"unexpected: {e}"})

    def log_message(self, fmt, *args):
        sys.stderr.write("[clipvault] %s\n" % (fmt % args))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open browser at the vault URL")
    args = ap.parse_args()
    url = f"http://127.0.0.1:{args.port}/"
    # Port guard: on Windows a second bind can succeed alongside the first
    # server, after which the browser may keep hitting the stale instance
    # (e.g. launching the beta while stable is still running). Ask what is
    # already serving before binding: same version -> just open it;
    # different version -> say so plainly instead of serving confusion.
    running = running_vault_version(args.port)
    if running is not None:
        if not vault_version_conflict(running, VERSION):
            print(f"Clip Vault v{VERSION} is already running at {url}", flush=True)
            if args.open:
                webbrowser.open(url)
            return 0
        shown = f"v{running}" if running else "an unknown version"
        print(f"Another Clip Vault ({shown}) is already running at {url}. "
              f"Close its server window first, then relaunch this version (v{VERSION}).", flush=True)
        return 1
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        running = running_vault_version(args.port)
        if running is not None and not vault_version_conflict(running, VERSION):
            print(f"Clip Vault v{VERSION} is already running at {url}", flush=True)
            if args.open:
                webbrowser.open(url)
            return 0
        print(f"Could not bind {url} (port {args.port} is in use). Close the other "
              f"Clip Vault server window / program using that port, then relaunch.", flush=True)
        return 1
    try:
        idx = PROJECT/"index.html"; libf = PROJECT/"library.json"; build_src = TOOLS/"build_index.py"
        if not idx.is_file() or (libf.is_file() and idx.stat().st_mtime < libf.stat().st_mtime) or (build_src.is_file() and idx.stat().st_mtime < build_src.stat().st_mtime):
            print("Building Clip Vault site (first run / library or generator changed)…", flush=True)
            subprocess.run([sys.executable, str(TOOLS/"build_index.py")], timeout=900, creationflags=NO_WINDOW_FLAGS)
    except Exception as e:
        print(f"auto-build skipped: {e}", flush=True)
    print(f"Clip Vault serving {ROOT} at {url}  (Ctrl+C to stop)", flush=True)
    try:
        threading.Thread(target=fetch_latest_release, kwargs={"force": True}, daemon=True).start()
    except Exception:
        pass
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nserver stopped")
    return 0

if __name__ == "__main__":
    sys.exit(main())
