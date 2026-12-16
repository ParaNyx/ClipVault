#!/usr/bin/env python3
"""Apply human review decisions for clips in _review (and send-to-review).

Decision format (JSON):
  {"decisions": [
     {"action": "apply", "id": 108, "game": "DayZ", "montage_of": null,
      "slug": "red-sky-field", "description": "...at least 20 chars...",
      "poster_pct": 35},
     {"action": "keep", "id": 108, "slug": "...", "description": "...", "poster_pct": 60},
     {"action": "send_to_review", "id": 42, "reason": "optional note"}
  ]}

- "apply":            move _review file into the game folder with dated+slugged
                      name, mark record sorted.
- "keep":             stay in review; only notes/slug/poster are updated.
- "send_to_review":   move a sorted clip back to _review, mark record review.
- "delete":           move file to _trash (recoverable), mark record trashed.
- "restore":          move a trashed file back to its previous location.
- "purge":            permanently delete one trashed file + record.
- "purge_all":        permanently delete everything in _trash + records.
- "favorite_toggle":  star/unstar a clip (Favorites playlist).
- "playlist_create" / "playlist_delete" / "playlist_add" / "playlist_remove":
                      manage custom playlists (clip_ids stored on the playlist).
- "set_game_color" / "set_playlist_color": category accent colors (#rrggbb).
- "apply" game may also be a NEW category name (valid_game_name) — that
  creates the category folder on sort.
Trash auto-expires after 30 days (build_index.py purges expired records).

Used by the website (via serve_index.py) and by the CLI fallback:
  python apply_review.py --file review-decisions.json [--no-index]

Raises ValueError with a human-readable message on any validation problem;
nothing is applied for a decision that fails validation (other decisions in
the same batch still apply, and are reported individually).
"""
import argparse, json, re, subprocess, sys
from pathlib import Path
from datetime import datetime

from clip_common import LIBRARY_LOCK, NO_WINDOW_FLAGS, atomic_write_json, contained_path, dest_for, unique_dest, move_file, SLUG_RE, GAMES, sanitize_text, write_last_sort, canonical_game, valid_game_name, PROJECT, LIBRARY
ROOT = LIBRARY
TOOLS = PROJECT/"tools"
LIB = PROJECT/"library.json"
REVIEW_DIR = ROOT/"_review"
TRASH_DIR = ROOT/"_trash"

def _load_lib():
    if LIB.is_file():
        return json.loads(LIB.read_text(encoding="utf-8-sig"))
    return {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}

def _save_lib(lib):
    atomic_write_json(LIB, lib)

def _by_id(lib, rid):
    for c in lib["clips"]:
        if c["id"] == rid:
            return c
    return None

def _validate_poster(p):
    return p if isinstance(p, int) and p in (8, 35, 60, 87, 97) else 35

def apply_decisions_list(decisions, rebuild=True):
    """Apply a list of review decisions. Returns list of result dicts.
    Raises ValueError only for whole-batch problems (e.g. malformed input).

    The whole load->mutate->write batch runs under the shared in-process
    LIBRARY_LOCK (clip_common), so it cannot interleave with trim
    registration or a share save in the same server process. Cross-process
    CLI writers are outside this lock (see clip_common.LIBRARY_LOCK).
    """
    with LIBRARY_LOCK:
        return _apply_decisions_list_locked(decisions, rebuild=rebuild)


_NO_ID_ACTIONS = {"purge_all", "playlist_create", "playlist_delete",
                  "set_game_color", "set_playlist_color", "set_game_order",
                  "set_playlist_order"}


def _validate_decisions_shape(decisions):
    """M2: validate the WHOLE batch shape before the first file side effect.
    Every item must be a dict with a string action; clip actions must carry
    an integer id. One malformed item -> ValueError, zero moves."""
    for i, d in enumerate(decisions):
        if not isinstance(d, dict):
            raise ValueError(f"decision {i} must be an object")
        action = d.get("action")
        if not isinstance(action, str) or not action:
            raise ValueError(f"decision {i} missing string action")
        if action not in _NO_ID_ACTIONS:
            rid = d.get("id")
            if isinstance(rid, bool) or not isinstance(rid, int):
                raise ValueError(f"decision {i} missing integer id")


def _apply_decisions_list_locked(decisions, rebuild=True):
    if not isinstance(decisions, list) or not decisions:
        raise ValueError("decisions must be a non-empty list")
    _validate_decisions_shape(decisions)
    lib = _load_lib()
    lib.setdefault("playlists", [])
    lib.setdefault("game_colors", {})
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    TRASH_DIR.mkdir(parents=True, exist_ok=True)
    results = []
    changed = False
    purged_ids = set()
    highlight_ids = []

    _persisted = False

    def _persist():
        nonlocal _persisted
        if _persisted or not changed:
            return
        _persisted = True
        if purged_ids:
            lib["clips"] = [c for c in lib["clips"] if c.get("id") not in purged_ids]
            for p in lib.get("playlists", []):
                p["clip_ids"] = [i for i in p.get("clip_ids", []) if i not in purged_ids]
        _save_lib(lib)
        if highlight_ids:
            write_last_sort([i for i in highlight_ids if i not in purged_ids], "review")
        try:
            stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
            runs = TOOLS/"runs"; runs.mkdir(parents=True, exist_ok=True)
            (runs/f"{stamp}-review.json").write_text(
                json.dumps({"decisions": decisions, "results": results}, indent=2), encoding="utf-8")
            with open(TOOLS/"worker.log", "a", encoding="utf-8") as log:
                log.write(f"\n=== review run {stamp} ===\n")
                for r in results:
                    log.write(f"id={r['id']} {r['action']} ok={r['ok']} {r['message']}\n")
        except Exception:
            pass  # audit trail is best-effort once the library is saved

    try:
        for d in decisions:
            try:
                action = d.get("action")
                if action == "purge_all":
                    n = 0
                    for rec in list(lib["clips"]):
                        if rec["status"] == "trashed":
                            f = contained_path(ROOT, rec.get("rel_path"))
                            if f is not None and f.is_file() and f.resolve().is_relative_to(TRASH_DIR.resolve()):
                                f.unlink()
                            purged_ids.add(rec["id"]); n += 1
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"purged {n} trashed clip(s) permanently"})
                    continue
                if action == "playlist_create":
                    name = sanitize_text(d.get("name") or "")[:60]
                    if not (1 <= len(name) <= 60) or any(ord(ch) < 32 or ch in "<>" for ch in name):
                        raise ValueError("invalid playlist name")
                    pls = lib.setdefault("playlists", [])
                    if any((p.get("name") or "").lower() == name.lower() for p in pls):
                        raise ValueError(f"playlist already exists: {name!r}")
                    pid = f"pl-{int(datetime.now().timestamp() * 1000)}"
                    while any(p.get("id") == pid for p in pls):
                        pid += "x"
                    pls.append({"id": pid, "name": name, "kind": "custom", "clip_ids": [],
                                "color": None, "created": datetime.now().isoformat(timespec="seconds")})
                    changed = True
                    results.append({"id": None, "ok": True, "action": action, "message": f"playlist created: {name}"})
                    continue
                if action == "playlist_delete":
                    pid = d.get("playlist_id") or ""
                    pls = lib.setdefault("playlists", [])
                    target = [p for p in pls if p.get("id") == pid]
                    if not target:
                        raise ValueError(f"no such playlist: {pid!r}")
                    lib["playlists"] = [p for p in pls if p.get("id") != pid]
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"playlist deleted: {target[0].get('name')}"})
                    continue
                if action == "set_game_color":
                    gname = canonical_game(d.get("game") or "")
                    color = (d.get("color") or "").lower()
                    if not valid_game_name(gname) and gname not in GAMES:
                        raise ValueError(f"invalid game: {gname!r}")
                    if not re.fullmatch(r"#[0-9a-f]{6}", color):
                        raise ValueError(f"invalid color: {color!r}")
                    lib.setdefault("game_colors", {})[gname] = color
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"color for {gname} set to {color}"})
                    continue
                if action == "set_playlist_color":
                    pid = d.get("playlist_id") or ""
                    color = (d.get("color") or "").lower()
                    if not re.fullmatch(r"#[0-9a-f]{6}", color):
                        raise ValueError(f"invalid color: {color!r}")
                    target = [p for p in lib.setdefault("playlists", []) if p.get("id") == pid]
                    if not target:
                        raise ValueError(f"no such playlist: {pid!r}")
                    target[0]["color"] = color
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"color for playlist {target[0].get('name')} set to {color}"})
                    continue
                if action == "set_game_order":
                    raw_order = d.get("order") or []
                    cleaned, seen = [], set()
                    for item in raw_order:
                        g = canonical_game(item or "")
                        if (g in GAMES or valid_game_name(g)) and g not in seen:
                            seen.add(g); cleaned.append(g)
                    lib["game_order"] = cleaned
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"category order saved ({len(cleaned)} categories)"})
                    continue
                if action == "set_playlist_order":
                    pls = lib.setdefault("playlists", [])
                    by_id = {p.get("id"): p for p in pls}
                    ordered, seen = [], set()
                    for pid in (d.get("order") or []):
                        if pid in by_id and pid not in seen:
                            seen.add(pid); ordered.append(by_id[pid])
                    ordered.extend(p for p in pls if p.get("id") not in seen)
                    lib["playlists"] = ordered
                    changed = True
                    results.append({"id": None, "ok": True, "action": action,
                                    "message": f"playlist order saved ({len(ordered)} playlists)"})
                    continue
                rid = d.get("id")
                if not isinstance(rid, int):
                    raise ValueError("decision missing integer id")
                rec = _by_id(lib, rid)
                if rec is None:
                    raise ValueError(f"no library record with id {rid}")
                src = contained_path(ROOT, rec.get("rel_path"))
                if src is None:
                    raise ValueError(f"record path escapes library: {rec.get('rel_path')!r}")
                if not src.is_file():
                    raise ValueError(f"file missing on disk: {rec['rel_path']}")

                if action == "delete":
                    if rec["status"] == "trashed":
                        raise ValueError("already in trash")
                    if src.resolve().is_relative_to(TRASH_DIR.resolve()):
                        raise ValueError("already in trash")
                    dest = unique_dest(TRASH_DIR/src.name)
                    move_file(src, dest)
                    rec["pre_trash_status"] = rec["status"]
                    rec["trashed_from"] = rec["rel_path"]
                    rec["status"] = "trashed"
                    rec["trashed_at"] = datetime.now().isoformat(timespec="seconds")
                    rec["rel_path"] = dest.relative_to(ROOT).as_posix()
                    rec["filename"] = dest.name
                    rec["source"] = f"{rec.get('source','')} +trashed-{datetime.now():%Y%m%d-%H%M%S}"
                    changed = True
                    results.append({"id": rid, "ok": True, "action": action,
                                    "message": f"moved to _trash/{dest.name} (auto-deletes after 30 days)"})
                    continue

                if action == "restore":
                    if rec["status"] != "trashed":
                        raise ValueError("record is not in trash")
                    if not src.resolve().is_relative_to(TRASH_DIR.resolve()):
                        raise ValueError("trashed file is not inside _trash")
                    _dest = contained_path(ROOT, rec.get("trashed_from", rec["rel_path"]))
                    if _dest is None or _dest == ROOT.resolve():
                        raise ValueError("restore path escapes library")
                    dest = unique_dest(_dest)
                    move_file(src, dest)
                    rec["status"] = rec.get("pre_trash_status", "sorted")
                    rec["rel_path"] = dest.relative_to(ROOT).as_posix()
                    rec["filename"] = dest.name
                    for k in ("trashed_from", "pre_trash_status", "trashed_at"):
                        rec.pop(k, None)
                    rec["source"] = f"{rec.get('source','')} +restored-{datetime.now():%Y%m%d-%H%M%S}"
                    changed = True
                    highlight_ids.append(rid)
                    results.append({"id": rid, "ok": True, "action": action,
                                    "message": f"restored to {dest.relative_to(ROOT)}"})
                    continue

                if action == "purge":
                    if rec["status"] != "trashed":
                        raise ValueError("only trashed clips can be purged")
                    if not src.resolve().is_relative_to(TRASH_DIR.resolve()):
                        raise ValueError("purge refused: file is not inside _trash")
                    src.unlink()
                    purged_ids.add(rid)
                    changed = True
                    results.append({"id": rid, "ok": True, "action": action,
                                    "message": "permanently deleted"})
                    continue

                if action in ("favorite_toggle", "playlist_add", "playlist_remove"):
                    if rec["status"] == "trashed":
                        raise ValueError("clip is in trash")
                    if action == "favorite_toggle":
                        rec["favorite"] = not bool(rec.get("favorite"))
                        changed = True
                        results.append({"id": rid, "ok": True, "action": action,
                                        "message": f"favorite={'on' if rec['favorite'] else 'off'}"})
                        continue
                    pid = d.get("playlist_id") or ""
                    target = [p for p in lib.setdefault("playlists", []) if p.get("id") == pid]
                    if not target:
                        raise ValueError(f"no such playlist: {pid!r}")
                    ids = target[0].setdefault("clip_ids", [])
                    if action == "playlist_add":
                        if rid not in ids:
                            ids.append(rid)
                        msg = f"added to playlist {target[0].get('name')!r}"
                    else:
                        if rid in ids:
                            ids.remove(rid)
                        msg = f"removed from playlist {target[0].get('name')!r}"
                    changed = True
                    results.append({"id": rid, "ok": True, "action": action, "message": msg})
                    continue

                if action == "send_to_review":
                    if rec["status"] in ("review", "trashed"):
                        raise ValueError("already in review/trash")
                    dest = unique_dest(REVIEW_DIR/src.name)
                    move_file(src, dest)
                    rec["status"] = "review"
                    rec["rel_path"] = dest.relative_to(ROOT).as_posix()
                    rec["filename"] = dest.name
                    rec["review_reason"] = (d.get("reason") or "sent to review from website").strip() \
                        or "sent to review from website"
                    rec["source"] = f"{rec.get('source','')} +review-{datetime.now():%Y%m%d-%H%M%S}"
                    changed = True
                    results.append({"id": rid, "ok": True, "action": action,
                                    "message": f"moved to _review/{dest.name}"})
                    continue

                if rec["status"] != "review":
                    raise ValueError("record is not in review")

                slug = (d.get("slug") or "").strip()
                desc = sanitize_text(d.get("description") or "")
                poster = _validate_poster(d.get("poster_pct", rec.get("poster_pct", 35)))

                if action == "keep":
                    if slug and not SLUG_RE.match(slug):
                        raise ValueError(f"invalid slug: {slug!r}")
                    if slug: rec["slug"] = slug
                    if desc: rec["description"] = desc
                    rec["poster_pct"] = poster
                    changed = True
                    results.append({"id": rid, "ok": True, "action": action, "message": "kept in review (notes saved)"})
                    continue

                if action != "apply":
                    raise ValueError(f"unknown action: {action!r}")

                game = canonical_game(d.get("game") or "")
                montage_of = canonical_game(d.get("montage_of") or "") or None
                if not ((game in GAMES) or valid_game_name(game)):
                    raise ValueError(f"invalid game: {game!r}")
                if game == "Montages" and not ((montage_of in GAMES) or valid_game_name(montage_of or "")):
                    raise ValueError("Montages needs a valid montage_of game")
                if not SLUG_RE.match(slug):
                    raise ValueError(f"invalid slug (lowercase-hyphen words): {slug!r}")
                if len(desc) < 20:
                    raise ValueError("description too short (min 20 characters)")
                if not src.resolve().is_relative_to(REVIEW_DIR.resolve()):
                    raise ValueError("review file is not inside _review")

                try:
                    dt = datetime.strptime(rec["date"], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    dt = datetime.now()
                dest = dest_for(game, montage_of, dt, slug, src.suffix.lower())
                if dest is None:
                    raise ValueError("could not build destination name")
                dest = unique_dest(dest)
                move_file(src, dest)
                rec.update({
                    "game": game, "status": "sorted",
                    "filename": dest.name,
                    "rel_path": dest.relative_to(ROOT).as_posix(),
                    "slug": slug, "description": desc, "poster_pct": poster,
                    "source": f"{rec.get('source','')} +reviewed-{datetime.now():%Y%m%d-%H%M%S}",
                })
                if game == "Montages":
                    rec["montage_of"] = montage_of
                rec.pop("review_reason", None)
                changed = True
                highlight_ids.append(rid)
                results.append({"id": rid, "ok": True, "action": action,
                                "message": f"sorted to {dest.relative_to(ROOT)}"})
            except PermissionError as e:
                _d = d if isinstance(d, dict) else {}
                results.append({"id": _d.get("id"), "ok": False, "action": _d.get("action"), "message": str(e)})
            except ValueError as e:
                _d = d if isinstance(d, dict) else {}
                results.append({"id": _d.get("id"), "ok": False, "action": _d.get("action"), "message": str(e)})
            except Exception as e:
                _d = d if isinstance(d, dict) else {}
                results.append({"id": _d.get("id"), "ok": False, "action": _d.get("action"), "message": f"unexpected: {e}"})
    finally:
        _persist()
    if changed and rebuild:
        proc = subprocess.run([sys.executable, str(TOOLS/"build_index.py")],
                              capture_output=True, text=True, timeout=900,
                              creationflags=NO_WINDOW_FLAGS)
        if proc.returncode != 0:
            raise ValueError(f"index rebuild failed: {(proc.stderr or '')[-800:]}")
    return results

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True, help="JSON file with {\"decisions\": [...]}")
    ap.add_argument("--no-index", action="store_true")
    args = ap.parse_args()
    data = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
    decisions = data["decisions"] if isinstance(data, dict) else data
    results = apply_decisions_list(decisions, rebuild=not args.no_index)
    for r in results:
        print(f"id={r['id']} {r['action']} {'OK' if r['ok'] else 'FAIL'}: {r['message']}")
    return 0 if all(r["ok"] for r in results) else 4

if __name__ == "__main__":
    sys.exit(main())
