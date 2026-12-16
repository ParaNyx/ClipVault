"""Detached updater for Clip Vault (phase 2).

Spawned by serve_index.py's /api/update/apply endpoint after the release
zip has been downloaded and SHA-256-verified. This process outlives the
server: it waits for the port to free up, backs up the current code,
copies the staged update over the repo (excluding the personal
library.json and generated files), relaunches the server, and rolls
back if the new version does not answer its health check in time.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
import zipfile
from pathlib import Path

EXCLUDE_FILES = {"library.json", "index.html", "descriptions.csv"}
EXCLUDE_TOP_DIRS = {"thumbs", ".git"}
EXCLUDE_PREFIXES = [("tools", "runs")]
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_FILE_BYTES = 250 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 500 * 1024 * 1024


def log(msg):
    print(f"[apply-update] {msg}", flush=True)


def _is_excluded(rel):
    # Windows filesystems are case-insensitive: LIBRARY.JSON must be
    # excluded just like library.json.
    parts = tuple(p.lower() for p in rel.parts)
    if len(parts) == 1 and parts[0] in {p.lower() for p in EXCLUDE_FILES}:
        return True
    if parts and parts[0] in {p.lower() for p in EXCLUDE_TOP_DIRS}:
        return True
    if "/".join(parts) == "tools/last-sort.json":
        return True
    return any(parts[:len(p)] == tuple(x.lower() for x in p) for p in EXCLUDE_PREFIXES)


def safe_extract_zip(zip_path, dest):
    """Extract zip_path into dest, refusing entries that escape dest."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError(f"too many zip entries: {len(infos)}")
        total = sum(i.file_size for i in infos if not i.is_dir())
        if total > MAX_ZIP_TOTAL_BYTES:
            raise ValueError(f"zip expands too large: {total} bytes")
        for info in infos:
            if not info.is_dir() and info.file_size > MAX_ZIP_FILE_BYTES:
                raise ValueError(f"zip entry too large: {info.filename!r}")
            target = (dest / info.filename).resolve()
            if not target.is_relative_to(root):
                raise ValueError(f"unsafe zip entry: {info.filename!r}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    return dest


def copy_update(staged, repo, backup):
    """Copy staged files over repo, backing up overwritten files first.

    Personal/generated files (library.json, index.html, ...) are excluded
    and never touched. Returns the list of copied relative paths.
    """
    staged, repo, backup = Path(staged), Path(repo), Path(backup)
    copied = []
    for src in sorted(staged.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(staged)
        if _is_excluded(rel):
            continue
        dst = repo / rel
        if dst.is_file():
            back = backup / rel
            back.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst, back)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(rel.as_posix())
    return copied


def restore_backup(backup, repo):
    backup, repo = Path(backup), Path(repo)
    n = 0
    if backup.is_dir():
        for src in sorted(backup.rglob("*")):
            if src.is_file():
                dst = repo / src.relative_to(backup)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                n += 1
    return n


def remove_new_files(copied, backup, repo):
    """Delete files the failed update added (no backup entry = new file)."""
    backup, repo = Path(backup), Path(repo)
    n = 0
    for rel in copied:
        if not (backup / rel).is_file():
            dst = repo / rel
            if dst.is_file():
                dst.unlink()
                n += 1
    return n


def wait_for_port_free(port, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            s.close()
            return True
        except OSError:
            s.close()
            time.sleep(0.5)
    return False


def _parse_ver(text):
    if not isinstance(text, str):
        return None
    s = text.strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    parts = s.split(".")
    if not parts or any(not p.isdigit() or len(p) > 9 for p in parts):
        return None
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def wait_for_version(port, expected, timeout=90):
    want = _parse_ver(expected)
    if want is None:
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/update-status",
                headers={"User-Agent": "ClipVault-Updater/health-check"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                raw = resp.read(1024 * 1024 + 1)
                if len(raw) > 1024 * 1024:
                    raise ValueError("health response too large")
                data = json.loads(raw.decode("utf-8-sig"))
            if _parse_ver(data.get("current_version")) == want:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def launch_server(repo, port, log_path, open_browser=True):
    """Launch the Clip Vault server detached; returns the Popen handle."""
    repo = Path(repo)
    logfh = open(log_path, "ab")
    cmd = [sys.executable, str(repo / "tools" / "serve_index.py"), "--port", str(port)]
    if open_browser:
        cmd.append("--open")
    # Detached server relaunch (allowlisted in
    # test_no_window_subprocess.py): DETACHED_PROCESS has no console by
    # construction; CREATE_NO_WINDOW must NOT be stacked on it.
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    proc = subprocess.Popen(cmd, cwd=str(repo), stdin=subprocess.DEVNULL,
                            stdout=logfh, stderr=subprocess.STDOUT,
                            close_fds=True, creationflags=flags)
    logfh.close()
    return proc


def _terminate(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    except Exception:
        pass


def invalidate_generated_index(repo):
    """Remove the generated site page so the relaunched server rebuilds it
    from the updated build_index.py template instead of serving the old one."""
    idx = Path(repo) / "index.html"
    if idx.is_file():
        idx.unlink()
        return True
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="Apply a staged Clip Vault update")
    ap.add_argument("--repo", required=True)
    ap.add_argument("--staged", required=True)
    ap.add_argument("--backup", required=True)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--expected", required=True, help="expected version after update, e.g. 1.2.0")
    ap.add_argument("--no-open", action="store_true", help="do not open a browser on relaunch")
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    staged = Path(args.staged)
    backup = Path(args.backup)
    log_path = backup.parent / "update-apply.log"
    log(f"start: repo={repo} staged={staged} expected={args.expected}")
    proc = None
    copied = []
    try:
        if not (staged / "tools" / "serve_index.py").is_file():
            log("staged tree does not look like a Clip Vault install - aborting")
            return 1
        if not wait_for_port_free(args.port, timeout=60):
            log("port never freed (old server still running?) - aborting, nothing copied")
            return 1
        copied = copy_update(staged, repo, backup)
        log(f"copied {len(copied)} file(s); backup in {backup}")
        if invalidate_generated_index(repo):
            log("removed stale generated index.html (new server will rebuild it)")
        proc = launch_server(repo, args.port, log_path, open_browser=not args.no_open)
        log(f"relaunched server pid={proc.pid}; waiting for version {args.expected}")
        if wait_for_version(args.port, args.expected, timeout=90):
            log("health check passed - update complete")
            return 0
        log("health check FAILED - terminating wrong-version server and rolling back")
        _terminate(proc)
        proc = None
        wait_for_port_free(args.port, timeout=30)
        removed = remove_new_files(copied, backup, repo)
        restored = restore_backup(backup, repo)
        log(f"rollback: removed {removed} new file(s), restored {restored} file(s)")
        proc = launch_server(repo, args.port, log_path, open_browser=not args.no_open)
        log(f"rolled back; relaunched previous server pid={proc.pid}")
        return 2
    except Exception:
        log("exception during update:\n" + traceback.format_exc())
        try:
            _terminate(proc)
            wait_for_port_free(args.port, timeout=30)
            if backup.is_dir():
                removed = remove_new_files(copied, backup, repo)
                n = restore_backup(backup, repo)
                log(f"rollback after exception: removed {removed} new file(s), restored {n} file(s)")
                launch_server(repo, args.port, log_path, open_browser=not args.no_open)
        except Exception:
            log("rollback also failed:\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
