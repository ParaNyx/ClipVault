#!/usr/bin/env python3
"""Share a clip: compress if needed, upload to a free host, return a link.

Providers:
  - streamable  (preferred when STREAMABLE_EMAIL + STREAMABLE_API_KEY env vars are set)
                -> https://streamable.com/<code> watch page, best Discord embeds
  - catbox.moe  (default fallback, anonymous, <=200 MB) -> direct MP4 link
  - litterbox   (fallback for larger files, <=1 GB, links expire after 72h) -> direct link

Usage:
  python share.py --id 42 [--dry-run]
  python share.py --file path/to/video.mp4 [--dry-run]

With --id, the resulting link is stored on the clip record (shares[]) in
library.json and the index is rebuilt. --dry-run compresses/measures only.
"""
import argparse, base64, http.client, json, os, re, shutil, subprocess, sys, tempfile, time, uuid, urllib.request
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import LIBRARY, PROJECT  # noqa: E402

LIB = PROJECT/"library.json"
CATBOX_LIMIT = 195 * 1024 * 1024
ZEROX_LIMIT = 500 * 1024 * 1024

def find_tool(name):
    w = shutil.which(name)
    if w: return w
    import glob
    cands = sorted(glob.glob(rf"C:\Users\*\AppData\Local\CapCut\Apps\*\ {name}.exe".replace(" ", "")), reverse=True)
    if cands: return cands[0]
    raise RuntimeError(f"{name} not found (PATH or CapCut Apps)")

def probe(path):
    ffprobe = find_tool("ffprobe")
    r = subprocess.run([ffprobe,"-v","error","-show_entries","stream=codec_type,codec_name,width,height",
                        "-show_entries","format=duration,format_name","-of","json",str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        data = json.loads(r.stdout)
    except Exception:
        raise RuntimeError(f"ffprobe failed for {path}: {(r.stderr or '')[:200]}")
    if "format" not in data:
        raise RuntimeError(f"ffprobe found no media in {path}: {(r.stderr or '')[:200]}")
    width = height = 0
    codec = ""
    for s in data.get("streams", []):
        if s.get("codec_type") == "video":
            width, height = s.get("width", 0), s.get("height", 0)
            codec = s.get("codec_name", "")
            break
    return {"duration": float(data["format"]["duration"]), "width": width, "height": height,
            "codec": codec, "format": data["format"].get("format_name", ""),
            "size": Path(path).stat().st_size}

_ENCODER = None
def pick_encoder():
    """Pick the first H.264 encoder that actually encodes (listed != usable:
    e.g. NVENC appears in CapCut's ffmpeg build even without an NVIDIA GPU)."""
    global _ENCODER
    if _ENCODER:
        return _ENCODER
    ffmpeg = find_tool("ffmpeg")
    r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=60)
    avail = r.stdout or ""
    import tempfile as _tf
    for cand in ("libx264", "h264_nvenc", "h264_amf", "h264_qsv", "h264_mf", "libopenh264", "libbytevc0"):
        if cand not in avail:
            continue
        test_out = Path(_tf.mktemp(prefix="clipvault-enctest-", suffix=".mp4"))
        try:
            t = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error",
                                "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=0.5",
                                "-c:v", cand, "-pix_fmt", "yuv420p", "-y", str(test_out)],
                               capture_output=True, text=True, timeout=60)
            if t.returncode == 0 and test_out.is_file() and test_out.stat().st_size > 1000:
                _ENCODER = cand
                return cand
        except Exception:
            pass
        finally:
            try: test_out.unlink(missing_ok=True)
            except Exception: pass
    raise RuntimeError("no working H.264 encoder found in ffmpeg (tested libx264/nvenc/amf/qsv/mf/openh264/bytevc0)")

def run_compress(src, dst, scale_w, crf, duration, progress_cb=None):
    ffmpeg = find_tool("ffmpeg")
    enc = pick_encoder()
    vf = f"scale='if(gt(iw,{scale_w}),{scale_w},iw)':-2"
    bitrate = "8M" if scale_w >= 1280 else "4M"
    if enc == "libx264":
        vargs = ["-c:v", enc, "-preset", "veryfast", "-crf", str(crf)]
    elif enc == "h264_nvenc":
        vargs = ["-c:v", enc, "-preset", "p4", "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "16M"]
    elif enc in ("h264_amf", "h264_qsv"):
        vargs = ["-c:v", enc, "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "16M"]
    else:  # h264_mf / libopenh264 / libbytevc0
        vargs = ["-c:v", enc, "-b:v", bitrate]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
           "-i", str(src), "-vf", vf] + vargs + \
          ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
           "-y", str(dst)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    from collections import deque
    tail = deque(maxlen=20)
    for line in proc.stdout:
        tail.append(line.rstrip())
        m = re.match(r"out_time_ms=(\d+)", line.strip())
        if m and progress_cb and duration:
            ms = int(m.group(1))
            pct = max(1, min(99, round(ms / 1000.0 / duration * 100)))
            progress_cb(int(pct * 0.8) + 5, "Compressing clip…")
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg compression failed (exit {rc}): {' | '.join(tail)[-400:]}")

def _multipart_upload(url, filepath, fields, file_field, progress_cb=None, auth_header=None):
    """Streaming multipart POST. progress_cb(fraction 0..1) during file send.
    Returns the response body text."""
    filepath = Path(filepath)
    parsed = urlparse(url)
    boundary = "----ClipVault" + uuid.uuid4().hex
    pre = b""
    for k, v in fields:
        pre += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    file_header = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; "
                   f"filename=\"{filepath.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    footer = f"\r\n--{boundary}--\r\n".encode()
    total = len(pre) + len(file_header) + filepath.stat().st_size + len(footer)
    conn = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=1800)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
               "Content-Length": str(total), "User-Agent": "ClipVault/1.0"}
    if auth_header:
        headers["Authorization"] = auth_header
    conn.request("POST", parsed.path or "/", body=None, headers=headers)
    sent = 0
    def send(data):
        nonlocal sent
        conn.send(data)
        sent += len(data)
        if progress_cb:
            progress_cb(min(1.0, sent / total))
    send(pre + file_header)
    with open(filepath, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            send(chunk)
    send(footer)
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace")
    conn.close()
    if resp.status not in (200, 201):
        raise RuntimeError(f"upload failed HTTP {resp.status}: {body[:300]}")
    return body.strip()

def upload_catbox(filepath, progress_cb=None):
    out = _multipart_upload("https://catbox.moe/user/api.php", filepath,
                            [("reqtype", "fileupload"), ("userhash", "")], "fileToUpload",
                            progress_cb=progress_cb)
    link = out.splitlines()[-1].strip() if out else ""
    if not link.startswith("http"):
        raise RuntimeError(f"catbox upload failed: {out[:300]}")
    return link

def upload_litterbox(filepath, progress_cb=None):
    out = _multipart_upload("https://litterbox.catbox.moe/resources/internals/api.php", filepath,
                            [("reqtype", "fileupload"), ("time", "72h")], "fileToUpload",
                            progress_cb=progress_cb)
    link = out.splitlines()[-1].strip() if out else ""
    if not link.startswith("http"):
        raise RuntimeError(f"litterbox upload failed: {out[:300]}")
    return link

def upload_streamable(filepath, progress_cb=None):
    # Streamable's legacy upload API uses HTTP Basic Auth with account
    # username + password (email/API-key pair also accepted if set).
    user = _cfg("STREAMABLE_USERNAME") or _cfg("STREAMABLE_EMAIL")
    secret = _cfg("STREAMABLE_PASSWORD") or _cfg("STREAMABLE_API_KEY")
    if not user or not secret:
        raise RuntimeError("Streamable needs STREAMABLE_USERNAME + STREAMABLE_PASSWORD "
                           "env vars (free account at streamable.com) — or use --provider auto (Catbox)")
    auth = "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()
    out = _multipart_upload("https://api.streamable.com/upload", filepath, [], "file",
                            progress_cb=progress_cb, auth_header=auth)
    try:
        code = json.loads(out)["shortcode"]
    except Exception:
        raise RuntimeError(f"streamable upload failed: {out[:300]}")
    return f"https://streamable.com/{code}"

def _cfg(name):
    """Env var lookup with registry fallback (setx vars are invisible to
    long-running parent processes like this server / the agent shell)."""
    v = os.environ.get(name)
    if v:
        return v
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            v, _ = winreg.QueryValueEx(k, name)
            return os.path.expandvars(v)
    except Exception:
        return ""

def _wait_ready(url, prov, progress_cb=None):
    """Confirm the uploaded copy is actually playable before reporting Done.
    Streamable transcodes async (poll its video status); direct-file hosts
    are checked with a range request."""
    def cb(pct, phase):
        if progress_cb: progress_cb(pct, phase)
    if prov == "streamable":
        code = url.rstrip("/").split("/")[-1]
        user = _cfg("STREAMABLE_USERNAME") or _cfg("STREAMABLE_EMAIL")
        secret = _cfg("STREAMABLE_PASSWORD") or _cfg("STREAMABLE_API_KEY")
        headers = {"User-Agent": "ClipVault/1.0"}
        if user and secret:
            headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()
        deadline = time.time() + 600
        while time.time() < deadline:
            try:
                req = urllib.request.Request(f"https://api.streamable.com/videos/{code}", headers=headers)
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode("utf-8", errors="replace"))
                status = data.get("status")
                percent = data.get("percent") or 0
                if status == 2:
                    return
                if status == 3:
                    raise RuntimeError("Streamable processing failed for the uploaded video")
                cb(92 + int(int(percent) * 0.07), f"Processing on Streamable… {int(percent)}%")
            except RuntimeError:
                raise
            except Exception:
                cb(95, "Processing on Streamable…")
            time.sleep(10)
        cb(99, "Still processing on Streamable — the link works, it may take a bit")
        return
    # catbox / litterbox: direct file, just confirm it serves bytes
    for _ in range(6):
        try:
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1023", "User-Agent": "ClipVault/1.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status in (200, 206):
                    return
        except Exception:
            pass
        time.sleep(5)

def share_file(src, progress_cb=None, provider="auto", dry_run=False):
    src = Path(src)
    info = probe(src)
    size = src.stat().st_size
    def cb(pct, phase):
        if progress_cb: progress_cb(pct, phase)
    _auto = (provider == "auto")
    # Auto = fastest playable link: Catbox serves the file instantly (no
    # server-side transcoding wait). Streamable is explicit-choice only
    # (watch page, but processing can take minutes on large clips).
    fmt = (info.get("format") or "").lower()
    browser_ready = (info.get("codec") == "h264" and ("mp4" in fmt or "mov" in fmt))
    upload_path, compressed, prov = src, False, provider
    tmpdir = None
    try:
        if provider == "streamable":
            prov = "streamable"
            if size > 900 * 1024 * 1024:
                cb(5, "Compressing clip\u2026")
                tmpdir = Path(tempfile.mkdtemp(prefix="clipvault-share-"))
                dst = tmpdir/(src.stem + "_shared.mp4")
                run_compress(src, dst, 1280, 26, info["duration"], progress_cb)
                compressed = True
                upload_path = dst
        elif size > CATBOX_LIMIT or not browser_ready:
            cb(5, "Compressing to browser-friendly MP4\u2026")
            tmpdir = Path(tempfile.mkdtemp(prefix="clipvault-share-"))
            dst = tmpdir/(src.stem + "_shared.mp4")
            run_compress(src, dst, 1280, 26, info["duration"], progress_cb)
            if provider in ("auto", "catbox") and dst.stat().st_size > CATBOX_LIMIT:
                cb(60, "Still large \u2014 recompressing smaller\u2026")
                dst2 = tmpdir/(src.stem + "_shared_small.mp4")
                run_compress(src, dst2, 854, 30, info["duration"], progress_cb)
                dst = dst2
            compressed = True
            upload_path = dst
            if provider == "auto":
                prov = "litterbox" if upload_path.stat().st_size > CATBOX_LIMIT else "catbox"
            elif provider == "catbox":
                prov = "catbox"
                if upload_path.stat().st_size > CATBOX_LIMIT:
                    raise ValueError("still over Catbox's 200 MB limit after compression \u2014 use --provider auto (litterbox fallback) or streamable")
            else:
                prov = "litterbox"
        else:
            prov = "catbox" if provider in ("auto", "catbox") else "litterbox"
        if dry_run:
            return {"url": None, "provider": prov, "compressed": compressed,
                    "size": upload_path.stat().st_size, "source_size": size,
                    "codec": info.get("codec"), "format": info.get("format"),
                    "shared_at": datetime.now().isoformat(timespec="seconds"), "dry_run": True}
        cb(88, f"Uploading to {prov}\u2026")
        def _uprog(frac):
            cb(88 + int(frac * 11), f"Uploading to {prov} {int(frac * 100)}%")
        if prov == "catbox":
            url = upload_catbox(upload_path, progress_cb=_uprog)
        elif prov == "litterbox":
            url = upload_litterbox(upload_path, progress_cb=_uprog)
        else:
            try:
                url = upload_streamable(upload_path, progress_cb=_uprog)
            except Exception:
                if not _auto:
                    raise
                # Streamable's legacy upload API may reject credentials; fall back to Catbox/Litterbox.
                if upload_path.stat().st_size <= CATBOX_LIMIT:
                    prov = "catbox"
                    url = upload_catbox(upload_path, progress_cb=_uprog)
                else:
                    prov = "litterbox"
                    url = upload_litterbox(upload_path, progress_cb=_uprog)
        _wait_ready(url, prov, progress_cb)
        cb(100, "Done")
        return {"url": url, "provider": prov, "compressed": compressed,
                "size": upload_path.stat().st_size, "source_size": size,
                "shared_at": datetime.now().isoformat(timespec="seconds")}
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)

def load_lib():
    return json.loads(LIB.read_text(encoding="utf-8"))

def save_lib(lib):
    tmp = LIB.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(lib, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(LIB)

def share_record(record, progress_cb=None, dry_run=False, provider="auto"):
    src = LIBRARY/record["rel_path"]
    if not src.is_file():
        raise FileNotFoundError(f"clip file missing: {src}")
    share = share_file(src, progress_cb=progress_cb, provider=provider, dry_run=dry_run)
    if not dry_run:
        lib = load_lib()
        for c in lib["clips"]:
            if c["id"] == record["id"]:
                shares = c.setdefault("shares", [])
                shares.insert(0, share)
                break
        save_lib(lib)
    return share

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", type=int, help="library clip id")
    ap.add_argument("--file", help="standalone file to share (no library update)")
    ap.add_argument("--provider", default="auto", choices=["auto", "catbox", "litterbox", "streamable"])
    ap.add_argument("--dry-run", action="store_true", help="compress/measure only, no upload")
    args = ap.parse_args()

    def cb(pct, phase):
        print(f"[{pct}%] {phase}", file=sys.stderr, flush=True)

    if args.id is not None:
        lib = load_lib()
        rec = next((c for c in lib["clips"] if c["id"] == args.id), None)
        if rec is None:
            raise SystemExit(f"no library record id {args.id}")
        share = share_record(rec, progress_cb=cb, dry_run=args.dry_run, provider=args.provider)
        if not args.dry_run:
            subprocess.run([sys.executable, str(PROJECT/"tools"/"build_index.py")],
                           capture_output=True, text=True, timeout=900)
    elif args.file:
        share = share_file(Path(args.file), progress_cb=cb, provider=args.provider, dry_run=args.dry_run)
    else:
        raise SystemExit("provide --id or --file")
    print(json.dumps(share, indent=2))
    if share.get("url"):
        print(share["url"])
    return 0

if __name__ == "__main__":
    sys.exit(main())
