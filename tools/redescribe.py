#!/usr/bin/env python3
"""Redescribe existing library clips in place (descriptions only).

Two modes, driven by the sorter worker (see WORKER.md "Redescribe mode"):

  prepare --workdir DIR
      Select sorted/review clips, link their files into DIR/inbox with
      id-prefixed names, write DIR/manifest.json, then run
      extract_frames.py over them (frames + contact sheets + meta.json).
      Original files are never moved or modified.

  apply --workdir DIR
      Read DIR/redescribe-decisions.json (written by the model from the
      frames), validate each entry, back up library.json, and update
      slug/description/poster_pct in place. Clips with low confidence or
      invalid entries keep their old values. Files never move; game,
      status and filenames are untouched.

Usage:
  python redescribe.py prepare --workdir DIR
  python redescribe.py apply   --workdir DIR
"""
import argparse, json, os, shutil, subprocess, sys
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import (LIBRARY as ROOT, NO_WINDOW_FLAGS, PROJECT, SLUG_RE, atomic_write_json,
                         contained_path, description_ok, sanitize_text)

LIB = PROJECT / "library.json"
TOOLS = PROJECT / "tools"
ELIGIBLE_STATUSES = ("sorted", "review")


def load_lib():
    if LIB.is_file():
        return json.loads(LIB.read_text(encoding="utf-8"))
    return {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}


def eligible_clips(lib):
    return [c for c in lib.get("clips", [])
            if c.get("status") in ELIGIBLE_STATUSES and isinstance(c.get("id"), int)]


def link_name_for(clip):
    name = Path(clip.get("rel_path") or clip.get("filename") or "clip.mp4").name
    return f"{clip['id']:05d}__{name}"


def clip_id_from_link_name(name):
    try:
        return int(str(name).split("__", 1)[0])
    except Exception:
        return None


def _prune_old_workdirs(parent, days=7):
    """Remove stale redescribe workdirs (frames/sheets) older than `days`."""
    import time as _time
    cutoff = _time.time() - days * 86400
    try:
        siblings = list(Path(parent).iterdir())
    except Exception:
        return
    for sibling in siblings:
        try:
            if sibling.is_dir() and sibling.stat().st_mtime < cutoff:
                shutil.rmtree(sibling, ignore_errors=True)
        except OSError:
            continue


def prepare(workdir):
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    _prune_old_workdirs(workdir.parent)
    lib = load_lib()
    manifest = []
    skipped = []
    for clip in sorted(eligible_clips(lib), key=lambda c: c["id"]):
        src = contained_path(ROOT, clip.get("rel_path"))
        if src is None or not src.is_file():
            skipped.append({"id": clip["id"], "reason": "file missing or path escapes library"})
            continue
        manifest.append({
            "id": clip["id"],
            "rel_path": clip.get("rel_path"),
            "filename": clip.get("filename"),
            "source_path": str(src),
            "temp_id": f"c{len(manifest) + 1:03d}",
            "status": clip.get("status"),
            "old_slug": clip.get("slug", ""),
            "old_description": clip.get("description", ""),
        })
    (workdir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (workdir / "prepare-skipped.json").write_text(json.dumps(skipped, indent=2), encoding="utf-8")
    print(f"redescribe prepare: {len(manifest)} clip(s) manifested, {len(skipped)} skipped")
    if manifest:
        r = subprocess.run([sys.executable, str(TOOLS / "extract_frames.py"),
                            "--manifest", str(workdir / "manifest.json"),
                            "--workdir", str(workdir),
                            "--min-age-sec", "0"],
                           creationflags=NO_WINDOW_FLAGS)
        if r.returncode != 0:
            raise SystemExit(f"extract_frames failed with exit code {r.returncode}")
    print(f"REDESCRIBE_READY clips={len(manifest)} workdir={workdir}")
    return manifest


def apply_decisions_to_lib(lib, decisions, allowed_ids=None):
    """Validate model decisions against lib (in place). Returns report rows.

    When `allowed_ids` is given (the prepared manifest), decisions for
    any other clip are skipped even if the id exists in the library.
    """
    by_id = {c["id"]: c for c in lib.get("clips", []) if isinstance(c.get("id"), int)}
    report = []
    for d in decisions or []:
        cid = d.get("id")
        if allowed_ids is not None and cid not in allowed_ids:
            report.append({"id": cid, "action": "skipped", "reason": "not in prepared manifest"})
            continue
        rec = by_id.get(cid) if isinstance(cid, int) else None
        if rec is None:
            report.append({"id": cid, "action": "skipped", "reason": "unknown clip id"})
            continue
        if rec.get("status") not in ELIGIBLE_STATUSES:
            report.append({"id": cid, "action": "skipped", "reason": f"status is {rec.get('status')!r}"})
            continue
        conf = (d.get("confidence") or "").lower()
        if conf not in ("high", "medium"):
            report.append({"id": cid, "action": "kept-old", "reason": f"confidence {conf or 'missing'}"})
            continue
        slug = (d.get("slug") or "").strip()
        if not SLUG_RE.match(slug):
            report.append({"id": cid, "action": "kept-old", "reason": "invalid slug"})
            continue
        desc = sanitize_text(d.get("description") or "")
        if not description_ok(desc):
            report.append({"id": cid, "action": "kept-old", "reason": "description failed length/word guardrail"})
            continue
        poster = d.get("poster_pct", 35)
        if not isinstance(poster, int) or poster not in (8, 35, 60, 87, 97):
            poster = 35
        old = {"slug": rec.get("slug", ""), "description": rec.get("description", ""),
               "poster_pct": rec.get("poster_pct", 35)}
        rec["slug"] = slug
        rec["description"] = desc
        rec["poster_pct"] = poster
        rec["source"] = f"{rec.get('source','')} +redescribed-{datetime.now():%Y%m%d-%H%M%S}"
        report.append({"id": cid, "action": "updated", "old": old,
                       "new": {"slug": slug, "description": desc, "poster_pct": poster},
                       "reason": sanitize_text(d.get("reason") or "")})
    return report


def apply(workdir):
    workdir = Path(workdir)
    decisions = json.loads((workdir / "redescribe-decisions.json").read_text(encoding="utf-8")).get("decisions", [])
    lib = load_lib()
    backup = None
    if LIB.is_file():
        backup = LIB.with_name(f"library.json.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(LIB, backup)
    manifest_path = workdir / "manifest.json"
    allowed_ids = None
    if manifest_path.is_file():
        allowed_ids = {m["id"] for m in json.loads(manifest_path.read_text(encoding="utf-8"))}
    report = apply_decisions_to_lib(lib, decisions, allowed_ids=allowed_ids)
    atomic_write_json(LIB, lib)
    summary = {
        "updated": sum(1 for r in report if r["action"] == "updated"),
        "kept_old": sum(1 for r in report if r["action"] == "kept-old"),
        "skipped": sum(1 for r in report if r["action"] == "skipped"),
        "backup": str(backup) if backup else None,
        "report": report,
    }
    (workdir / "redescribe-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    for r in report:
        if r["action"] == "updated":
            print(f"id={r['id']} UPDATED slug={r['new']['slug']!r}")
            print(f"  old: {r['old']['description']}")
            print(f"  new: {r['new']['description']}")
        else:
            print(f"id={r['id']} {r['action'].upper()} ({r.get('reason')})")
    print(f"redescribe apply: {summary['updated']} updated, {summary['kept_old']} kept old, "
          f"{summary['skipped']} skipped; backup={backup}")
    return summary


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="mode", required=True)
    for name in ("prepare", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--workdir", required=True)
    args = ap.parse_args()
    if args.mode == "prepare":
        prepare(args.workdir)
    else:
        apply(args.workdir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
