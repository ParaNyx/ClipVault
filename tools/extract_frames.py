#!/usr/bin/env python3
"""Extract probe data + 4 frames per new clip in the inbox.

Usage:  python extract_frames.py [--inbox <library>\\_inbox] [--workdir DIR] [--min-age-sec 10]

Writes into the workdir: meta.json, per-clip frames cNNN_<pct>.jpg and
contact sheets sheet_*.jpg (5 clips per sheet). Prints WORKDIR=<path> last.
Files modified within --min-age-sec are skipped (still being written by OBS).
"""
import argparse, json, shutil, subprocess, glob, sys, time
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from PIL import Image, ImageDraw, ImageFont

from clip_common import LIBRARY as ROOT
EXTS = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".m4v", ".ts", ".mts"}
PCTS = [8, 35, 60, 87]

def find_tool(name):
    w = shutil.which(name)
    if w: return w
    cands = sorted(glob.glob(rf"C:\Users\*\AppData\Local\CapCut\Apps\*\ {name}.exe".replace(" ", "")), reverse=True)
    if cands: return cands[0]
    raise SystemExit(f"{name} not found (PATH or CapCut Apps)")

FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")

def duration(p):
    r = subprocess.run([FFPROBE,"-v","error","-show_entries","format=duration","-of","json",str(p)],
                       capture_output=True, text=True, timeout=30)
    return float(json.loads(r.stdout)["format"]["duration"])

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--inbox", default=str(ROOT/"_inbox"))
    ap.add_argument("--workdir", default="")
    ap.add_argument("--min-age-sec", type=int, default=10)
    args = ap.parse_args()

    inbox = Path(args.inbox)
    inbox.mkdir(parents=True, exist_ok=True)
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
        m, pct = job
        seek = max(1.0, min(m["duration"]-1.0, m["duration"]*pct/100.0))
        out = work/f'{m["temp_id"]}_{pct:02d}.jpg'
        if out.exists() and out.stat().st_size > 1000:
            return True
        r = subprocess.run([FFMPEG,"-hide_banner","-loglevel","error","-ss",f"{seek:.2f}","-i",m["path"],
                            "-frames:v","1","-vf","scale=640:-1","-q:v","4","-y",str(out)],
                           capture_output=True, text=True, timeout=120)
        return out.exists() and out.stat().st_size > 1000

    jobs = [(m, pct) for m in meta for pct in PCTS]
    fails = 0
    if jobs:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for ok in ex.map(frame, jobs):
                if not ok: fails += 1
    print(f"frames: {len(jobs)} jobs, fails={fails}")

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
