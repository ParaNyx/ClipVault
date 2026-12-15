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
    cands = sorted(glob.glob(str(Path.home()/r"AppData\Local\Programs\ai.opencode.desktop\resources\opencode-cli.exe")))
    return cands[0] if cands else None

JOBS = {}
JOB_SEQ = [0]

UPDATE_REPO = "ParaNyx/ClipVault"
UPDATE_CACHE = {"at": 0.0, "data": None}
UPDATE_CACHE_LOCK = threading.Lock()
UPDATE_LOCK = threading.Lock()
UPDATE_TTL_SEC = 24 * 3600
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
    return bool(expected and supplied and secrets.compare_digest(str(supplied), str(expected)))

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
# The OpenCode sorter/redescribe workers run with --auto (no human approving
# tool calls), so each job spawns in a dedicated per-job directory holding a
# generated opencode.json "cage": deny-all by default, with narrow
# read/edit/shell allows for exactly the files and scripts the worker flow
# needs. Before spawning, `opencode debug config` (cwd = job dir) must show
# the cage document loaded with every expected permission; otherwise the job
# aborts instead of spawning uncaged. The env-var config channel proved
# unreliable through the background service, so there is deliberately no
# fallback anywhere here - a failed cage check is a plain, visible error.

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


def _prepare_caged_job(exe, job_dir, config):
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


def fetch_latest_release(force=False):
    """Check GitHub Releases for a newer Clip Vault (notify-only, phase 1).

    Successful results are cached for UPDATE_TTL_SEC; manual checks pass
    force=True. Errors are returned (not cached) so the UI can report them.
    """
    now = time.time()
    with UPDATE_CACHE_LOCK:
        cached, cached_at = UPDATE_CACHE["data"], UPDATE_CACHE["at"]
    if not force and cached is not None and now - cached_at < UPDATE_TTL_SEC:
        return cached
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
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("unexpected GitHub response (not a JSON object)")
    except Exception as e:
        result.update({"ok": False, "error": str(e)[:200]})
        return result
    tag = data.get("tag_name") or ""
    result["latest_version"] = tag[1:] if tag[:1] in ("v", "V") else tag
    result["release_url"] = safe_github_url(data.get("html_url"), "https://github.com/ParaNyx/ClipVault/releases/")
    result["published_at"] = data.get("published_at")
    result["whats_new"] = release_whats_new(data.get("body") or "") or None
    assets = data.get("assets") or []
    asset = pick_release_asset(assets)
    if asset:
        result["asset_name"] = asset.get("name")
        result["asset_url"] = safe_github_url(asset.get("browser_download_url"))
        result["asset_size"] = asset.get("size")
    for a in assets:
        if str(a.get("name", "")).upper() == "SHA256SUMS.TXT":
            result["checksum_url"] = safe_github_url(a.get("browser_download_url"))
            break
    result["update_available"] = is_newer_version(tag, VERSION)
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
                releases = json.loads(resp.read().decode("utf-8"))
            if isinstance(releases, list):
                groups = group_release_notes(releases, VERSION, result["latest_version"])
                if groups:
                    result["whats_new_groups"] = groups
        except Exception:
            pass
    result["checked_at"] = int(now)
    with UPDATE_CACHE_LOCK:
        UPDATE_CACHE.update({"at": now, "data": result})
    return result



def _download_file(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": f"ClipVault-Updater/{VERSION}"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out)


def start_update_apply(port=8765):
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
        _download_file(asset_url, zip_path)
        _download_file(checksum_url, sums_path)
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
    if has(r"c\d{3} (SORTED|REVIEW)"):
        return 88, "Applying decisions"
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
        cmd = [exe, "run"]
        if sorter_model:
            cmd += ["--model", sorter_model]
        cmd += ["--auto", "--archived", "--title", "Clip Sorter Worker", SORT_PROMPT]
        proc = subprocess.Popen(
            cmd, cwd=str(job_dir), env=worker_child_env(),
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW_FLAGS)
        logf.close()
        JOBS[jid] = {"id": jid, "proc": proc, "log_path": str(log_path), "model": sorter_model, "model_source": sorter_source,
                     "worker_dir": str(job_dir),
                     "started_at": datetime.now().isoformat(timespec="seconds"),
                     "status": "running", "exit_code": None}
        return {"ok": True, "started": True, "job_id": jid,
                "message": f"Sorting {len(st['ready'])} clip(s) with {sorter_model or 'your OpenCode default'} — the worker is looking at their frames…"}

def redescribe_eligible_count():
    try:
        lib = json.loads((PROJECT / "library.json").read_text(encoding="utf-8"))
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
        cmd = [exe, "run"]
        if sorter_model:
            cmd += ["--model", sorter_model]
        cmd += ["--auto", "--archived", "--title", "Clip Redescribe Worker", prompt]
        proc = subprocess.Popen(
            cmd, cwd=str(workdir), env=worker_child_env(),
            stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW_FLAGS)
        logf.close()
        JOBS[jid] = {"id": jid, "proc": proc, "log_path": str(log_path), "model": sorter_model, "model_source": sorter_source,
                     "worker_dir": str(workdir),
                     "started_at": datetime.now().isoformat(timespec="seconds"),
                     "status": "running", "exit_code": None}
        return {"ok": True, "started": True, "job_id": jid,
                "message": f"Redescribing {count} clip(s) with {sorter_model or 'your OpenCode default'} — descriptions update in place, files don't move…"}


def sort_status(jid):
    with LOCK:
        job = JOBS.get(jid or "")
    if job is None:
        return {"ok": False, "error": f"unknown job {jid!r}"}
    rc = job["proc"].poll()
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
    progress, phase = estimate_progress(markers_text, job["status"])
    return {"ok": True, "job_id": jid, "status": job["status"], "exit_code": job["exit_code"],
            "started_at": job["started_at"], "progress": progress, "phase": phase, "log_tail": tail,
            "permission_denials": count_permission_denials(markers_text),
            "worker_dir": job.get("worker_dir")}

SHARE_JOBS = {}
SHARE_LOCK = threading.Lock()

def _share_worker(clip_id):
    with SHARE_LOCK:
        job = SHARE_JOBS[clip_id]
        job["status"] = "running"
        def cb(pct, phase):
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
            job.update(status="done", progress=100, phase="Done", url=share["url"], share=share, error=None)
        except Exception as e:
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


def _trim_worker(job_id, clip_id, start, end, trash_original, playlist_ids=None, new_playlist_names=None):
    with TRIM_LOCK:
        job = TRIM_JOBS[job_id]
        job["status"] = "running"

    def cb(pct, phase):
        with TRIM_LOCK:
            job["progress"] = pct; job["phase"] = phase
    try:
        result = trim_mod.do_trim(clip_id, start, end, trash_original=trash_original,
                                  progress_cb=cb, rebuild=True, playlist_ids=playlist_ids,
                                  new_playlist_names=new_playlist_names)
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
    threading.Thread(target=_trim_worker, args=(job_id, clip_id, snapped_start, snapped_end, bool(trash_original), normalized_playlist_ids, normalized_new_names), daemon=True).start()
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

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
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
                self._send_json(200, {"ok": True, **trim_mod.get_trim_info(cid)})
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
                data = json.loads(raw.decode("utf-8")) if raw else {}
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
                data = json.loads(raw.decode("utf-8")) if raw else {}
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
            data = json.loads(raw.decode("utf-8"))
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
