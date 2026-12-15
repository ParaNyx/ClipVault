#!/usr/bin/env python3
"""Validate model decisions for inbox clips and apply them.

Reads meta.json + decisions.json from a workdir (see WORKER.md for schema).
- high/medium confidence + known game  -> sorted into CLIPS\\<Game>\\<YYYY-MM>\\ with dated+slugged name
- low confidence / unknown / duplicate fingerprint -> _review\\ (original name kept)
Never deletes anything. Updates _library.json, writes a run record to
_tools\\runs\\, appends to _tools\\worker.log, then rebuilds index.html.

Usage:  python apply_decisions.py [--workdir DIR] [--no-index]
"""
import argparse, json, re, shutil, subprocess, sys
from pathlib import Path
from datetime import datetime

from clip_common import NO_WINDOW_FLAGS, atomic_write_json, dest_for, unique_dest, move_file as move, SLUG_RE, GAMES, sanitize_text, description_ok, write_last_sort, canonical_game, valid_game_name, PROJECT, LIBRARY
ROOT = LIBRARY
TOOLS = PROJECT/"tools"
LIB = PROJECT/"library.json"
INBOX = ROOT/"_inbox"
REVIEW_DIR = ROOT/"_review"

def load_workdir(arg):
    if arg:
        return Path(arg)
    pointer = Path.home()/r"AppData\Local\Temp\opencode-clip-worker\LATEST.txt"
    if pointer.is_file():
        return Path(pointer.read_text(encoding="utf-8").strip())
    raise SystemExit("no workdir given and no LATEST.txt pointer found")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="")
    ap.add_argument("--no-index", action="store_true")
    args = ap.parse_args()

    work = load_workdir(args.workdir)
    meta = {m["temp_id"]: m for m in json.loads((work/"meta.json").read_text(encoding="utf-8"))}
    decisions = json.loads((work/"decisions.json").read_text(encoding="utf-8"))["decisions"]

    lib = json.loads(LIB.read_text(encoding="utf-8")) if LIB.is_file() else {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}
    seen_fp = {c["fingerprint"]: c for c in lib["clips"]}
    next_id = (max((c["id"] for c in lib["clips"]), default=0) + 1)

    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    INBOX.mkdir(parents=True, exist_ok=True)

    decided_ids = [d.get("temp_id") for d in decisions]
    problems = []
    for tid in decided_ids:
        if tid not in meta:
            problems.append(f"unknown temp_id {tid}")
    if len(set(decided_ids)) != len(decided_ids):
        problems.append("duplicate temp_id in decisions")
    uncovered = sorted(set(meta) - set(decided_ids))
    if uncovered:
        print(f"WARNING uncovered clips (left in inbox): {uncovered}")
    if problems:
        print("HARD ERRORS, nothing applied:", problems)
        return 2

    results = []
    new_ids = []
    for d in decisions:
        tid = d["temp_id"]; m = meta[tid]
        src = Path(m["path"])
        fp = f'{m["size"]}:{round(m["duration"])}'
        game = canonical_game(d.get("game") or ""); conf = (d.get("confidence") or "").lower()
        game_ok = (game in GAMES) or valid_game_name(game)
        slug = (d.get("slug") or "").strip()
        desc = sanitize_text(d.get("description") or "")
        poster = d.get("poster_pct", 35)
        if not isinstance(poster, int) or poster not in (8, 35, 60, 87, 97):
            poster = 35
        reason = (d.get("reason") or "").strip()

        # safety: only ever touch files that live in the inbox
        if ROOT not in src.parents and src.parent != INBOX:
            results.append((tid, "ERROR", f"source outside inbox refused: {src}"))
            continue
        if src.parent.resolve() != INBOX.resolve():
            results.append((tid, "ERROR", f"source not directly in inbox refused: {src}"))
            continue
        is_junction = getattr(src, "is_junction", lambda: False)()
        if src.is_symlink() or is_junction or src.resolve().parent != INBOX.resolve():
            results.append((tid, "ERROR", f"linked source refused (must be a regular file in inbox): {src}"))
            continue
        if not src.is_file():
            results.append((tid, "ERROR", f"source missing: {src}"))
            continue

        dt = None
        for key in ("created", "mtime"):
            try:
                dt = datetime.fromisoformat(m[key]); break
            except Exception:
                continue
        if dt is None:
            dt = datetime.now()

        dup_of = seen_fp.get(fp)
        slug_ok = bool(SLUG_RE.match(slug))
        sort_ok = (conf in ("high", "medium") and game_ok and slug_ok and description_ok(desc)
                   and dup_of is None)
        ext = src.suffix.lower()

        if sort_ok:
            dest = dest_for(game, d.get("montage_of"), dt, slug, ext)
            if dest is None:
                sort_ok = False
                reason = (reason + " [bad game/montage_of]").strip()
            else:
                dest = unique_dest(dest)
                move(src, dest)
                rec = {
                    "id": next_id, "game": game, "status": "sorted",
                    "filename": dest.name, "rel_path": dest.relative_to(ROOT).as_posix(),
                    "date": dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "duration": round(m["duration"], 3), "size": m["size"],
                    "slug": slug, "description": desc, "poster_pct": poster,
                    "fingerprint": fp, "source": f"worker-{datetime.now():%Y%m%d-%H%M%S}",
                }
                if game == "Montages":
                    rec["montage_of"] = d.get("montage_of")
                lib["clips"].append(rec); seen_fp[fp] = rec; new_ids.append(rec["id"]); next_id += 1
                results.append((tid, "SORTED", f"{dest.relative_to(ROOT)}"))
                continue

        # review path
        why = d.get("review_reason") or reason or "unclear content"
        if dup_of is not None:
            why = f"duplicate of library id {dup_of['id']} ({dup_of['filename']}); " + why
        elif conf == "low":
            why = f"low confidence; " + why
        elif not game_ok and game != "Unknown":
            why = f"unknown game '{game}'; " + why
        dest = unique_dest(REVIEW_DIR/src.name)
        move(src, dest)
        rec = {
            "id": next_id, "game": game if game_ok else "Unknown", "status": "review",
            "filename": dest.name, "rel_path": dest.relative_to(ROOT).as_posix(),
            "date": dt.strftime("%Y-%m-%d %H:%M:%S"),
            "duration": round(m["duration"], 3), "size": m["size"],
            "slug": slug if slug_ok else "", "description": desc or "Needs review - see reason.",
            "poster_pct": poster, "fingerprint": fp,
            "review_reason": why,
            "source": f"worker-{datetime.now():%Y%m%d-%H%M%S}",
        }
        lib["clips"].append(rec); seen_fp[fp] = rec; new_ids.append(rec["id"]); next_id += 1
        results.append((tid, "REVIEW", f"_review/{dest.name} — {why}"))

    # Merge back into the freshest on-disk library so edits made via the
    # website during the sort are not clobbered, then write atomically.
    try:
        disk_lib = json.loads(LIB.read_text(encoding="utf-8")) if LIB.is_file() else None
    except Exception:
        disk_lib = None
    if isinstance(disk_lib, dict) and isinstance(disk_lib.get("clips"), list):
        disk_fps = {c.get("fingerprint") for c in disk_lib["clips"]}
        next_disk_id = (max((c["id"] for c in disk_lib["clips"]), default=0) + 1)
        remap = {}
        for rec in lib["clips"]:
            if rec["id"] in new_ids and rec.get("fingerprint") not in disk_fps:
                old_id = rec["id"]
                rec["id"] = next_disk_id
                next_disk_id += 1
                remap[old_id] = rec["id"]
                disk_lib["clips"].append(rec)
        if remap:
            new_ids = [remap.get(i, i) for i in new_ids]
        lib = disk_lib
    atomic_write_json(LIB, lib)
    if new_ids:
        write_last_sort(new_ids, "inbox sort")

    # audit trail
    runs = TOOLS/"runs"; runs.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    (runs/f"{stamp}-decisions.json").write_text(json.dumps({"workdir": str(work), "decisions": decisions, "results": results}, indent=2), encoding="utf-8")
    with open(TOOLS/"worker.log", "a", encoding="utf-8") as log:
        log.write(f"\n=== run {stamp} workdir={work} ===\n")
        for tid, st, msg in results:
            log.write(f"{tid} {st} {' '.join(str(msg).splitlines())}\n")

    for tid, st, msg in results:
        print(f"{tid} {st:7s} {msg}")
    n_sorted = sum(1 for _, s, _ in results if s == "SORTED")
    n_review = sum(1 for _, s, _ in results if s == "REVIEW")
    n_err = sum(1 for _, s, _ in results if s == "ERROR")
    print(f"done: {n_sorted} sorted, {n_review} to review, {n_err} errors, library now {len(lib['clips'])} clips")

    if not args.no_index and n_err == 0:
        r = subprocess.run([sys.executable, str(TOOLS/"build_index.py")], capture_output=True, text=True, timeout=900, creationflags=NO_WINDOW_FLAGS)
        print((r.stdout or "").strip()[-500:])
        if r.returncode != 0:
            print("INDEX BUILD FAILED:", (r.stderr or "")[-1000:])
            return 3
    elif n_err:
        print("index NOT rebuilt due to errors — fix and re-run build_index.py")
        return 4
    return 0

if __name__ == "__main__":
    sys.exit(main())
