#!/usr/bin/env python3
"""Share a clip: compress if needed, upload to Catbox, return a direct MP4 link.

Catbox is the only provider: anonymous upload, no account, and the file
plays in the browser the instant the upload finishes (no server-side
transcoding wait). Files over the limit are recompressed smaller until
they fit.

Usage:
  python share.py --id 42 [--dry-run]
  python share.py --file path/to/video.mp4 [--dry-run]

With --id, the resulting link is stored on the clip record (shares[]) in
library.json and the index is rebuilt. --dry-run compresses/measures only.
"""
import argparse, http.client, json, re, shutil, subprocess, sys, tempfile, time, uuid, urllib.request
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import LIBRARY, LIBRARY_LOCK, NO_WINDOW_FLAGS, PROJECT, atomic_write_json, contained_path, find_tool  # noqa: E402,F401

LIB = PROJECT/"library.json"
CATBOX_LIMIT = 195 * 1024 * 1024  # Catbox's limit is 200 MB; keep a safety margin
RESPONSE_MAX_BYTES = 1024 * 1024  # Catbox upload reply is a short URL; cap the read

def probe(path):
    ffprobe = find_tool("ffprobe")
    r = subprocess.run([ffprobe,"-v","error","-show_entries","stream=codec_type,codec_name,width,height",
                        "-show_entries","format=duration,format_name","-of","json",str(path)],
                       capture_output=True, text=True, timeout=60,
                       creationflags=NO_WINDOW_FLAGS)
    try:
        data = json.loads(r.stdout)
    except Exception:
        raise RuntimeError(f"ffprobe failed for {path}: {(r.stderr or '')[:200]}")
    if "format" not in data:
        raise RuntimeError(f"ffprobe found no media in {path}: {(r.stderr or '')[:200]}")
    width = height = 0
    codec = ""
    video_streams = 0
    audio_streams = 0
    for s in data.get("streams", []):
        if s.get("codec_type") == "video":
            video_streams += 1
            if not codec:
                width, height = s.get("width", 0), s.get("height", 0)
                codec = s.get("codec_name", "")
        elif s.get("codec_type") == "audio":
            audio_streams += 1
    return {"duration": float(data["format"]["duration"]), "width": width, "height": height,
            "codec": codec, "format": data["format"].get("format_name", ""),
            "size": Path(path).stat().st_size,
            "video_streams": video_streams, "audio_streams": audio_streams}

_ENCODER = None
def pick_encoder():
    """Pick the first H.264 encoder that actually encodes (listed != usable:
    e.g. NVENC appears in CapCut's ffmpeg build even without an NVIDIA GPU)."""
    global _ENCODER
    if _ENCODER:
        return _ENCODER
    ffmpeg = find_tool("ffmpeg")
    r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=60, creationflags=NO_WINDOW_FLAGS)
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
                               capture_output=True, text=True, timeout=60,
                               creationflags=NO_WINDOW_FLAGS)
            if t.returncode == 0 and test_out.is_file() and test_out.stat().st_size > 1000:
                _ENCODER = cand
                return cand
        except Exception:
            pass
        finally:
            try: test_out.unlink(missing_ok=True)
            except Exception: pass
    raise RuntimeError("no working H.264 encoder found in ffmpeg (tested libx264/nvenc/amf/qsv/mf/openh264/bytevc0)")

def run_remux(src, dst, audio_streams=None):
    """Stream-copy src to dst (MP4) keeping ONLY the first video stream
    and the FIRST audio stream, with no metadata carried over (H3).

    First-audio-only is deliberate: uploading track 2+ (a separate mic
    or Discord track in OBS recordings) must never happen silently.
    NOTE for the share confirm dialog (build_index.py, mother integrates):
    it must say only the first audio track is uploaded -- and that in
    OBS that track is often a full mix. A video-only source remuxes
    video-only. Raises RuntimeError on failure; callers must not fall
    back to uploading the original.
    """
    ffmpeg = find_tool("ffmpeg")
    if audio_streams is None:
        try:
            audio_streams = probe(src).get("audio_streams")
        except Exception:
            audio_streams = None
    map_args = ["-map", "0:v:0"]
    if audio_streams is None:
        map_args += ["-map", "0:a:0?"]  # probe unavailable: optional, never required
    elif int(audio_streams) > 0:
        map_args += ["-map", "0:a:0"]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
           "-i", str(src)] + map_args + \
          ["-c", "copy", "-map_metadata", "-1",
           "-movflags", "+faststart", "-y", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                       creationflags=NO_WINDOW_FLAGS)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg remux failed (exit {r.returncode}): {(r.stderr or '')[-400:]}")
    if not Path(dst).is_file() or Path(dst).stat().st_size == 0:
        raise RuntimeError("ffmpeg remux produced no output file")

def run_compress(src, dst, scale_w, crf, duration, progress_cb=None):
    ffmpeg = find_tool("ffmpeg")
    enc = pick_encoder()
    vf = f"scale='if(gt(iw,{scale_w}),{scale_w},iw)':-2"
    bitrate = "8M" if scale_w >= 1280 else ("4M" if scale_w >= 854 else ("2M" if scale_w >= 640 else "1M"))
    if enc == "libx264":
        vargs = ["-c:v", enc, "-preset", "veryfast", "-crf", str(crf)]
    elif enc == "h264_nvenc":
        vargs = ["-c:v", enc, "-preset", "p4", "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "16M"]
    elif enc in ("h264_amf", "h264_qsv"):
        vargs = ["-c:v", enc, "-b:v", bitrate, "-maxrate", bitrate, "-bufsize", "16M"]
    else:  # h264_mf / libopenh264 / libbytevc0
        vargs = ["-c:v", enc, "-b:v", bitrate]
    # Explicit first-video + first-audio selection (0:a:0? keeps
    # video-only sources working) and no metadata carry-over (H3): the
    # compressed upload must not leak format/stream tags either.
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats",
           "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf] + vargs + \
          ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-map_metadata", "-1",
           "-movflags", "+faststart", "-y", str(dst)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            creationflags=NO_WINDOW_FLAGS)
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

def _multipart_upload(url, filepath, fields, file_field, progress_cb=None):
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
    raw = resp.read(RESPONSE_MAX_BYTES + 1)
    if len(raw) > RESPONSE_MAX_BYTES:
        conn.close()
        raise RuntimeError(f"upload failed: response too large (over {RESPONSE_MAX_BYTES} bytes)")
    body = raw.decode("utf-8", errors="replace")
    conn.close()
    if resp.status not in (200, 201):
        raise RuntimeError(f"upload failed HTTP {resp.status}: {body[:300]}")
    return body.strip()

def upload_catbox(filepath, progress_cb=None):
    out = _multipart_upload("https://catbox.moe/user/api.php", filepath,
                            [("reqtype", "fileupload"), ("userhash", "")], "fileToUpload",
                            progress_cb=progress_cb)
    link = out.splitlines()[-1].strip() if out else ""
    if not is_catbox_url(link):
        raise RuntimeError(f"catbox upload failed: {out[:300]}")
    return link

def is_catbox_url(url):
    """True only for https URLs on catbox.moe or a subdomain of it."""
    try:
        from urllib.parse import urlparse
        p = urlparse(str(url or ""))
    except Exception:
        return False
    host = (p.hostname or "").lower()
    return p.scheme == "https" and (host == "catbox.moe" or host.endswith(".catbox.moe"))


class _CatboxRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to other Catbox URLs (confirm fetch)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_catbox_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _confirm_serves(url, progress_cb=None):
    """Catbox serves files directly (no transcoding) — confirm the returned
    link actually answers before reporting Done."""
    if not is_catbox_url(url):
        return False
    for _ in range(6):
        try:
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1023", "User-Agent": "ClipVault/1.0"})
            opener = urllib.request.build_opener(_CatboxRedirectHandler())
            with opener.open(req, timeout=30) as r:
                if r.status in (200, 206):
                    return True
        except Exception:
            pass
        if progress_cb:
            progress_cb(99, "Verifying Catbox link\u2026")
        time.sleep(5)
    return False

def share_file(src, progress_cb=None, dry_run=False):
    """Compress (only if needed) and upload to Catbox; return the share record.

    H3: NEVER upload the original file. A browser-ready h264 MP4 is
    stream-copied to a temp remux (first video + first audio track only,
    all metadata stripped) and the COPY is uploaded, with no fallback to
    the original if the remux fails."""
    src = Path(src)
    info = probe(src)
    size = src.stat().st_size
    def cb(pct, phase):
        if progress_cb: progress_cb(pct, phase)
    fmt = (info.get("format") or "").lower()
    browser_ready = (info.get("codec") == "h264" and ("mp4" in fmt or "mov" in fmt))
    upload_path, compressed = src, False
    tmpdir = None
    try:
        if browser_ready and size <= CATBOX_LIMIT:
            cb(5, "Preparing a clean copy to share…")
            tmpdir = Path(tempfile.mkdtemp(prefix="clipvault-share-"))
            dst = tmpdir/(src.stem + "_shared.mp4")
            run_remux(src, dst, audio_streams=info.get("audio_streams"))
            upload_path = dst
        elif size > CATBOX_LIMIT or not browser_ready:
            cb(5, "Compressing to browser-friendly MP4\u2026")
            tmpdir = Path(tempfile.mkdtemp(prefix="clipvault-share-"))
            dst = tmpdir/(src.stem + "_shared.mp4")
            # Escalate to smaller targets until the file fits Catbox's limit.
            for i, (scale_w, crf) in enumerate(((1280, 26), (854, 30), (640, 36), (480, 42))):
                if i:
                    cb(60, "Still large \u2014 recompressing smaller\u2026")
                    dst = tmpdir/(src.stem + f"_shared_{i}.mp4")
                run_compress(src, dst, scale_w, crf, info["duration"], progress_cb)
                compressed = True
                upload_path = dst
                if dst.stat().st_size <= CATBOX_LIMIT:
                    break
            if upload_path.stat().st_size > CATBOX_LIMIT:
                raise ValueError(
                    f"still over Catbox's 200 MB limit after compression "
                    f"({upload_path.stat().st_size} bytes) \u2014 clip is too long to share this way")
        if dry_run:
            return {"url": None, "provider": "catbox", "compressed": compressed,
                    "size": upload_path.stat().st_size, "source_size": size,
                    "codec": info.get("codec"), "format": info.get("format"),
                    "shared_at": datetime.now().isoformat(timespec="seconds"), "dry_run": True}
        cb(88, "Uploading to Catbox\u2026")
        def _uprog(frac):
            cb(88 + int(frac * 11), f"Uploading to Catbox {int(frac * 100)}%")
        url = upload_catbox(upload_path, progress_cb=_uprog)
        if not _confirm_serves(url, progress_cb):
            cb(99, "Uploaded \u2014 Catbox link may take a moment to respond")
        cb(100, "Done")
        return {"url": url, "provider": "catbox", "compressed": compressed,
                "size": upload_path.stat().st_size, "source_size": size,
                "shared_at": datetime.now().isoformat(timespec="seconds")}
    finally:
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)

def load_lib():
    return json.loads(LIB.read_text(encoding="utf-8-sig"))

def save_lib(lib):
    atomic_write_json(LIB, lib)

def share_record(record, progress_cb=None, dry_run=False):
    src = contained_path(LIBRARY, record.get("rel_path"))
    if src is None:
        raise ValueError(f"record path escapes library: {record.get('rel_path')!r}")
    if not src.is_file():
        raise FileNotFoundError(f"clip file missing: {src}")
    share = share_file(src, progress_cb=progress_cb, dry_run=dry_run)
    if not dry_run:
        # Reload + mutate + save under the shared in-process library lock
        # (fresh load here, after the long upload, so concurrent edits land).
        with LIBRARY_LOCK:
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
    ap.add_argument("--dry-run", action="store_true", help="compress/measure only, no upload")
    args = ap.parse_args()

    def cb(pct, phase):
        print(f"[{pct}%] {phase}", file=sys.stderr, flush=True)

    if args.id is not None:
        lib = load_lib()
        rec = next((c for c in lib["clips"] if c["id"] == args.id), None)
        if rec is None:
            raise SystemExit(f"no library record id {args.id}")
        share = share_record(rec, progress_cb=cb, dry_run=args.dry_run)
        if not args.dry_run:
            subprocess.run([sys.executable, str(PROJECT/"tools"/"build_index.py")],
                           capture_output=True, text=True, timeout=900,
                           creationflags=NO_WINDOW_FLAGS)
    elif args.file:
        share = share_file(Path(args.file), progress_cb=cb, dry_run=args.dry_run)
    else:
        raise SystemExit("provide --id or --file")
    print(json.dumps(share, indent=2))
    if share.get("url"):
        print(share["url"])
    return 0

if __name__ == "__main__":
    sys.exit(main())
