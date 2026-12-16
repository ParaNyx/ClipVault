#!/usr/bin/env python3
"""Extract probe data + 4 frames per new clip in the inbox.

Usage:  python extract_frames.py [--inbox <library>\\_inbox] [--workdir DIR] [--min-age-sec 10]

Writes into the workdir: meta.json, per-clip frames cNNN_<pct>.jpg and
contact sheets sheet_*.jpg (5 clips per sheet). Prints WORKDIR=<path> last.
Files modified within --min-age-sec are skipped (still being written by OBS).
"""
import argparse, json, re, subprocess, sys, time
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from PIL import Image, ImageDraw, ImageFont

from clip_common import LIBRARY as ROOT, NO_WINDOW_FLAGS, find_tool as _shared_find_tool, pick_audio_peaks
EXTS = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".m4v", ".ts", ".mts"}
PCTS = [8, 35, 60, 87]

def find_tool(name):
    # Shared locator (PATH -> bundled -> WinGet -> known dirs -> CapCut);
    # keep this module's historical import-time SystemExit behaviour.
    try:
        return _shared_find_tool(name)
    except RuntimeError as e:
        raise SystemExit(str(e))

FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")

def duration(p):
    r = subprocess.run([FFPROBE,"-v","error","-show_entries","format=duration","-of","json",str(p)],
                       capture_output=True, text=True, timeout=30,
                       creationflags=NO_WINDOW_FLAGS)
    return float(json.loads(r.stdout)["format"]["duration"])

def audio_peak_timestamps(path, duration, limit=3, avoid=(), avoid_radius=3.0, min_separation=5.0):
    """Loudest separated audio moments (gunfire/impacts/crashes/shouting).

    Audio-only decode is cheap (~0.6s for a 1-minute clip) compared with
    video scene-detection. Returns up to `limit` timestamps (seconds),
    separated by `min_separation`, loudest first, skipping moments
    within `avoid_radius` of existing frames. Empty when no audio/errors.
    """
    try:
        r = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path), "-vn",
                            "-af", "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.Peak_level",
                            "-f", "null", "-"], capture_output=True, timeout=120,
                           creationflags=NO_WINDOW_FLAGS)
    except Exception:
        return []
    text = (r.stdout or b"").decode("utf-8", errors="replace") + (r.stderr or b"").decode("utf-8", errors="replace")
    vals = []
    cur = None
    for line in text.splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            cur = float(m.group(1))
        m = re.search(r"Peak_level=(-?[0-9.]+|-inf)", line)
        if m and cur is not None:
            vals.append((cur, -999.0 if m.group(1) == "-inf" else float(m.group(1))))
    return pick_audio_peaks(vals, duration, limit=limit, avoid=avoid,
                             avoid_radius=avoid_radius, min_separation=min_separation)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", default=str(ROOT/"_inbox"))
    ap.add_argument("--workdir", default="")
    ap.add_argument("--min-age-sec", type=int, default=10)
    ap.add_argument("--manifest", default="", help="JSON list of {path} entries; overrides --inbox")
    args = ap.parse_args()

    inbox = Path(args.inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    if args.manifest:
        entries = json.loads(Path(args.manifest).read_text(encoding="utf-8-sig"))
        files = [Path(e.get("source_path") or e.get("path")) for e in entries]
    else:
        files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in EXTS)

    now = time.time()
    ready, skipped = [], []
    for p in files:
        age = now - p.stat().st_mtime
        (ready if age >= args.min_age_sec else skipped).append(p)
    for p in skipped:
        print(f"SKIP still-writing ({p.name})")

    if args.workdir:
        work = Path(args.workdir)
    else:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        work = Path.home()/r"AppData\Local\Temp\opencode-clip-worker"/stamp
    work.mkdir(parents=True, exist_ok=True)

    meta = []
    for i, p in enumerate(ready, 1):
        st = p.stat()
        try:
            dur = duration(p)
        except Exception as e:
            print(f"SKIP unreadable {p.name}: {e}")
            continue
        meta.append({
            "temp_id": f"c{i:03d}",
            "path": str(p), "name": p.name,
            "size": st.st_size, "duration": round(dur, 3),
            "created": datetime.fromtimestamp(st.st_ctime).isoformat(timespec="seconds"),
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })

    def frame(job):
        m, label, ts = job
        seek = max(0.5, min(max(m["duration"]-0.5, 0.5), ts))
        out = work/f'{m["temp_id"]}_{label}.jpg'
        if out.exists() and out.stat().st_size > 1000:
            return True
        r = subprocess.run([FFMPEG,"-hide_banner","-loglevel","error","-ss",f"{seek:.2f}","-i",m["path"],
                            "-frames:v","1","-vf","scale=960:-1","-q:v","4","-y",str(out)],
                           capture_output=True, text=True, timeout=120,
                           creationflags=NO_WINDOW_FLAGS)
        return out.exists() and out.stat().st_size > 1000

    jobs = []
    for m in meta:
        dur = m["duration"]
        stamps = [(f"{pct:02d}", max(1.0, min(dur-1.0, dur*pct/100.0))) for pct in PCTS]
        extra = []
        # Dense pass on every clip length: extra fixed percentages plus
        # audio-peak moments, as individual frames for the worker to open
        # (base sheets still use the original four). Spacing windows scale
        # down on short clips so dedup does not swallow every extra frame;
        # long clips keep the proven 3s avoid radius / 5s separation.
        avoid_radius = min(3.0, max(0.75, dur * 0.06))
        min_separation = min(5.0, max(2.0, dur * 0.25))
        for pct in (20, 50, 65, 80, 95):
            ts = max(1.0, min(dur-1.0, dur*pct/100.0)) if dur > 1 else dur*pct/100.0
            if any(abs(ts-t0) < avoid_radius for _lab, t0 in stamps):
                continue
            lab = f"{pct:02d}"
            stamps.append((lab, ts))
            extra.append(lab)
        for ts in audio_peak_timestamps(m["path"], dur, limit=3,
                                        avoid=[t0 for _lab, t0 in stamps],
                                        avoid_radius=avoid_radius,
                                        min_separation=min_separation):
            if any(abs(ts-t0) < avoid_radius for _lab, t0 in stamps):
                continue
            lab = f"a{int(round(ts)):03d}"
            stamps.append((lab, ts))
            extra.append(lab)
        m["extra_frames"] = extra
        jobs.extend((m, lab, ts) for lab, ts in stamps)
    fails = 0
    if jobs:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for ok in ex.map(frame, jobs):
                if not ok: fails += 1
    print(f"frames: {len(jobs)} jobs, fails={fails}")
    print(f"extra dense/audio frames: {sum(len(m.get('extra_frames', [])) for m in meta)}")

    # contact sheets: 5 clips per sheet, 4 frames across
    try:
        font = ImageFont.truetype("arialbd.ttf", 26)
    except Exception:
        font = ImageFont.load_default()
    FW, FH, LH = 400, 225, 44
    PER = 5
    for s in range(0, len(meta), PER):
        chunk = meta[s:s+PER]
        sheet = Image.new("RGB", (FW*4, len(chunk)*(FH+LH)+70), (18,18,18))
        d = ImageDraw.Draw(sheet)
        d.text((8, 8), "frames left→right: 8% | 35% | 60% | 87%   (describe what happens across ALL frames)", fill=(255,255,0), font=font)
        for r, m in enumerate(chunk):
            y = 70 + r*(FH+LH)
            for c, pct in enumerate(PCTS):
                f = work/f'{m["temp_id"]}_{pct:02d}.jpg'
                try:
                    im = Image.open(f).convert("RGB").resize((FW, FH))
                except Exception:
                    im = Image.new("RGB", (FW, FH), (90, 0, 0))
                sheet.paste(im, (c*FW, y))
            d.rectangle([0, y+FH, FW*4, y+FH+LH], fill=(0,0,0))
            label = f'{m["temp_id"]}  {m["name"]}  ({m["duration"]:.0f}s)'
            d.text((8, y+FH+6), label[:80], fill=(255,255,0), font=font)
        out = work/f"sheet_{s//PER+1:02d}.jpg"
        sheet.save(out, quality=90)
        print(f"sheet -> {out}")

    (work/"meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    pointer = work.parent/"LATEST.txt"
    pointer.write_text(str(work), encoding="utf-8")
    print(f"clips ready: {len(meta)}, skipped still-writing: {len(skipped)}")
    print(f"WORKDIR={work}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
