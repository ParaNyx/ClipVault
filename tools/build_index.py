#!/usr/bin/env python3
"""Build index.html (project root) + posters from library.json.

Usage:  python build_index.py [--no-posters]
Run after any change to library.json / clip files. Idempotent.
Review clips (status=review) get an approve panel on their card; the panel
POSTs to the local server (serve_index.py) when served over http, or
downloads review-decisions.json when opened as a plain file.
"""
import json, re, sys, shutil, subprocess, html, glob, os, csv, hashlib, colorsys
from pathlib import Path
from urllib.parse import quote, urlparse
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

PROJECT = Path(__file__).resolve().parent.parent   # repo root (e.g. <repo>)
from clip_common import LIBRARY as ROOT, NO_WINDOW_FLAGS, VERSION, atomic_write_json, contained_path, find_tool as _shared_find_tool, is_trimmed_record
LIB = PROJECT/"library.json"
THUMBS = PROJECT/"thumbs"; THUMBS.mkdir(exist_ok=True)
GAME_ORDER = ["Review", "DayZ", "Rob Run", "Wardogs", "Montages", "Desktop", "Trash"]
ACCENTS = {
    "DayZ": "#ef4444", "Rob Run": "#f59e0b", "Wardogs": "#22c55e",
    "Montages": "#a855f7", "Desktop": "#94a3b8", "Review": "#eab308", "Trash": "#f87171",
    "Uploaded": "#22d3ee", "Trimmed": "#f59e0b",
}
TRASH_DIR = ROOT/"_trash"

def purge_expired_trash(lib):
    """Permanently delete trashed clips older than 30 days.

    Guarded (H5): if the library root does not exist or is not a directory,
    abort before any mutation and return the library unchanged (0 purged).
    A record is dropped only after its file unlink succeeds (a missing file
    counts as success; any other OSError keeps the record and reports it).
    Purged ids are also removed from every playlist in the same write
    (M4 playlist-cleanup half)."""
    if not isinstance(lib, dict):
        return lib
    try:
        root_ok = ROOT.is_dir()
    except Exception:
        root_ok = False
    if not root_ok:
        print(f"WARNING: library root {ROOT} does not exist - skipping expired-trash purge (no records dropped)")
        return lib
    now = datetime.now()
    trash_dir = ROOT / "_trash"
    keep, purged_ids, failed = [], [], 0
    for c in lib.get("clips") or []:
        if isinstance(c, dict) and c.get("status") == "trashed":
            exp = None
            f = contained_path(ROOT, c.get("rel_path"))
            try:
                exp = datetime.fromisoformat(c.get("trashed_at", ""))
            except Exception:
                try:
                    if f is not None and f.is_file():
                        exp = datetime.fromtimestamp(f.stat().st_mtime)
                except OSError:
                    exp = None
            if exp is not None and (now - exp).days >= 30:
                drop = False
                if f is None:
                    failed += 1
                    print(f"WARNING could not purge trashed clip {c.get('id')}: path escapes library - record kept")
                else:
                    try:
                        present = f.is_file()
                    except OSError:
                        present = False
                    if not present:
                        drop = True  # missing file counts as success
                    elif not f.resolve().is_relative_to(trash_dir.resolve()):
                        failed += 1
                        print(f"WARNING could not purge trashed clip {c.get('id')}: file is not inside _trash - record kept")
                    else:
                        try:
                            f.unlink()
                            drop = True
                        except OSError as e:
                            failed += 1
                            print(f"WARNING could not purge trashed clip {c.get('id')} ({c.get('filename')}): {e} - record kept")
                if drop:
                    purged_ids.append(c.get("id"))
                    continue
        keep.append(c)
    if purged_ids:
        lib["clips"] = keep
        for p in lib.get("playlists") or []:
            if isinstance(p, dict) and isinstance(p.get("clip_ids"), list):
                p["clip_ids"] = [i for i in p["clip_ids"] if i not in purged_ids]
        atomic_write_json(LIB, lib)
        print(f"auto-purged {len(purged_ids)} expired trash clip(s) (>30 days)")
    if failed:
        print(f"WARNING kept {failed} expired trash clip(s) that could not be purged")
    return lib


_CLIP_DEFAULTS = {
    "game": "Unknown", "status": "sorted", "date": "", "slug": "",
    "description": "", "poster_pct": 35, "duration": 0, "size": 0, "source": "",
}

def normalise_clips(lib):
    """Fill missing optional fields with defaults (L4); skip records missing
    identity fields (id/filename/rel_path) with a printed warning count so
    one incomplete record cannot kill the whole build."""
    if not isinstance(lib, dict):
        return lib
    clips = lib.get("clips")
    if not isinstance(clips, list):
        clips = []
        lib["clips"] = clips
    kept, skipped = [], 0
    for c in clips:
        if not isinstance(c, dict) or c.get("id") is None or c.get("id") == "" \
                or not c.get("filename") or not c.get("rel_path"):
            skipped += 1
            continue
        for key, default in _CLIP_DEFAULTS.items():
            if c.get(key) is None:
                c[key] = default
        kept.append(c)
    lib["clips"] = kept
    if skipped:
        print(f"WARNING skipped {skipped} incomplete library record(s) missing id/filename/rel_path")
    return lib

# Small clock-skew allowance for last-sort timestamps: a stamp more than
# this far in the future is treated as expired, so a future-dated
# last-sort.json can never pin NEW badges forever.
LAST_SORT_FUTURE_SKEW_SEC = 300

def load_last_sort():
    p = PROJECT/"tools"/"last-sort.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8-sig"))
        ts = datetime.fromisoformat(d["ts"])
        age = (datetime.now() - ts).total_seconds()
        if age <= 24*3600 and age >= -LAST_SORT_FUTURE_SKEW_SEC:
            raw_ids = d.get("ids")
            ids = {i for i in raw_ids if isinstance(i, (int, str))} if isinstance(raw_ids, list) else set()
            return ids, d.get("ts", ""), d.get("label", "")
    except Exception:
        pass
    return set(), "", ""
REVIEW_GAMES = ["DayZ", "Rob Run", "Wardogs", "Montages", "Desktop"]

def default_color(name):
    h = int(hashlib.md5((name or "?").encode()).hexdigest()[:6], 16)
    r, g, b = colorsys.hls_to_rgb((h % 360) / 360.0, 0.62, 0.52)
    return "#%02x%02x%02x" % (round(r*255), round(g*255), round(b*255))

def json_for_html(obj):
    """json.dumps safe to embed inside a <script> block.

    Escaping < > & ' as unicode escapes keeps user-controlled strings
    (playlist names, labels) from breaking out of the script element.
    """
    bs = chr(92)
    return (json.dumps(obj, ensure_ascii=False)
            .replace("<", bs + "u003c").replace(">", bs + "u003e")
            .replace("&", bs + "u0026").replace("'", bs + "u0027"))


_COLOR_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_COLOR_RGB_RE = re.compile(r"^rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*(?:,\s*(?:0|1|0?\.\d+|\d{1,3}%)\s*)?\)$", re.IGNORECASE)
_COLOR_HSL_RE = re.compile(r"^hsla?\(\s*\d{1,3}(?:\.\d+)?(?:deg)?\s*,\s*\d{1,3}%\s*,\s*\d{1,3}%\s*(?:,\s*(?:0|1|0?\.\d+|\d{1,3}%)\s*)?\)$", re.IGNORECASE)

def valid_css_color(value, fallback=None):
    """Return `value` only if it is a plain CSS colour (#rgb/#rrggbb,
    rgb()/rgba(), hsl()/hsla()); otherwise return `fallback`. Library
    colours are attacker-shaped in an imported library.json, so they are
    never raw-interpolated into style attributes without this check."""
    if isinstance(value, str):
        s = value.strip()
        if _COLOR_HEX_RE.match(s) or _COLOR_RGB_RE.match(s) or _COLOR_HSL_RE.match(s):
            return s
    return fallback

def safe_http_url(url):
    """Return `url` only for https URLs with a host; else "".

    Share URLs from an imported library must never reach an href with a
    `javascript:` (or similar) scheme -- and plain http is dropped too:
    all legit shares are https (Catbox), and http navigation would
    expose the click to cleartext tampering/downgrade."""
    if not isinstance(url, str):
        return ""
    u = url.strip()
    try:
        p = urlparse(u)
    except Exception:
        return ""
    return u if p.scheme.lower() == "https" and p.netloc else ""

def sanitized_shares(shares):
    """Share records safe to emit: dict entries whose URL is https."""
    out = []
    for s in shares or []:
        if not isinstance(s, dict):
            continue
        u = safe_http_url(s.get("url"))
        if u:
            out.append({**s, "url": u})
    return out


_CSV_STRIP_EXTRA = frozenset(
    "\ufeff\u200b\u200c\u200d\u2060"  # BOM / zero-width space, ZWNJ, ZWJ, word joiner
    "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u202f\u205f\u3000"              # NBSP, ogham/figure/en/em spaces, narrow NBSP, ideographic
    "\x85\x1c\x1d\x1e\x1f\x7f")


def csv_safe(v):
    """Prefix spreadsheet-formula leading characters so cells stay text.

    Leading whitespace/control characters are stripped before the test,
    so ` =cmd` cannot slip a formula past the prefix as plain text. The
    strip set covers unicode whitespace (Python str.isspace(): NBSP,
    em/ideographic spaces, NEL, ...) plus explicit BOM/zero-width
    characters, so cells like "\\ufeff=cmd" or "\\u200b+2+2" are caught
    too. When neutralised the result is `'` + the stripped cell; legit
    leading-space text that is not a formula keeps its original form
    exactly."""
    s = "" if v is None else str(v)
    i = 0
    while i < len(s) and (s[i].isspace() or s[i] in _CSV_STRIP_EXTRA or ord(s[i]) < 32):
        i += 1
    stripped = s[i:]
    return "'" + stripped if stripped[:1] in ("=", "+", "-", "@", "|", "%") else s


def find_ffmpeg():
    # Shared locator (PATH -> bundled -> WinGet -> known dirs -> CapCut) so
    # poster generation also works from a server whose inherited PATH is
    # stale (e.g. launched via desktop shortcut under an old Explorer).
    try:
        return _shared_find_tool("ffmpeg")
    except RuntimeError as e:
        raise SystemExit(str(e))

def thumb_name(clip):
    """Poster filename keyed by clip id + sanitised stem (L6): clips sharing
    a filename stem across containers (a.mp4 vs a.mkv) get distinct thumbs,
    and a clip whose file is renamed keeps a stable-enough identity via id."""
    stem = Path(str(clip.get("filename") or "clip")).stem
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem) or "clip"
    cid = clip.get("id")
    cid = re.sub(r"[^A-Za-z0-9_-]", "_", str(cid if cid is not None else "clip"))
    return f"{cid}-{stem}.jpg"

def ensure_poster(clip):
    out = THUMBS/thumb_name(clip)
    if out.exists() and out.stat().st_size > 5000:
        return None
    src = contained_path(ROOT, clip.get("rel_path"))
    if src is None or not src.is_file():
        return f"missing source for {clip.get('filename')}"
    pct = clip.get("poster_pct", 35)
    dur = clip.get("duration") or 60
    seek = max(1.0, min(dur-1.0, dur*pct/100.0))
    r = subprocess.run([find_ffmpeg(),"-hide_banner","-loglevel","error","-ss",f"{seek:.2f}","-i",str(src),
                        "-frames:v","1","-vf","scale=640:-1","-q:v","4","-y",str(out)],
                       capture_output=True, text=True, timeout=120,
                       creationflags=NO_WINDOW_FLAGS)
    if not (out.exists() and out.stat().st_size > 5000):
        return f"poster FAIL {clip.get('filename')}: {(r.stderr or '')[:160]}"
    return None

def fmt_dur(s):
    s = int(round(s or 0))
    h, rem = divmod(s, 3600); m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"

def fmt_size(b):
    b = b or 0
    return f"{b/1e9:.1f} GB" if b >= 1e9 else f"{b/1e6:.0f} MB"

def epoch(date_str):
    try:
        return int(datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S").timestamp())
    except Exception:
        return 0

def font_faces():
    fdir = PROJECT/"assets"/"fonts"
    faces = []
    for fam, weights in (("Manrope", (400,600,800)), ("Sora", (700,)), ("JetBrains Mono", (400,600))):
        for w in weights:
            f = fdir/f"{fam.lower().replace(' ', '')}-{w}.woff2"
            if f.is_file() and f.stat().st_size > 3000:
                faces.append(f"@font-face{{font-family:'{fam}';font-style:normal;font-weight:{w};src:url('assets/fonts/{f.name}') format('woff2');}}")
    return "\n".join(faces)

def review_panel(c):
    raw_game = c.get("game") or ""
    is_new_game = raw_game not in REVIEW_GAMES and raw_game not in ("", "Unknown")
    cur_game = raw_game if raw_game in REVIEW_GAMES else ""
    opts = ['<option value="">Choose game…</option>']
    for g in REVIEW_GAMES:
        sel = " selected" if g == cur_game else ""
        opts.append(f'<option value="{html.escape(g, quote=True)}"{sel}>{html.escape(g)}</option>')
    opts.append(f'<option value="__new__"{" selected" if is_new_game else ""}>＋ New category…</option>')
    new_hidden = "" if is_new_game else " hidden"
    new_val = html.escape(raw_game, quote=True) if is_new_game else ""
    popts = []
    for p in (8, 35, 60, 87, 97):
        sel = " selected" if p == c.get("poster_pct", 35) else ""
        popts.append(f'<option value="{p}"{sel}>{p}%</option>')
    montage_sel = " selected" if c.get("montage_of") == "Rob Run" else ""
    reason = html.escape(c.get("review_reason") or "flagged for review")
    slug_val = html.escape(c.get("slug") or "", quote=True)
    desc_val = html.escape(c.get("description") or "")
    return (
        '<details class="review-panel"><summary>Review &amp; sort…</summary><div class="rp-body">'
        f'<p class="rp-reason">Why: {reason}</p>'
        f'<label>Game <select class="rp-game">{"".join(opts)}</select></label>'
        f'<label class="rp-newgamerow"{new_hidden}>New category name <input class="rp-newgame" type="text" maxlength="40" value="{new_val}" placeholder="e.g. Escape from Tarkov"></label>'
        f'<label class="rp-montageof"{" hidden" if cur_game != "Montages" else ""}>Montage of '
        f'<select class="rp-mof"><option value="DayZ">DayZ</option><option value="Rob Run"{montage_sel}>Rob Run</option></select></label>'
        f'<label>Filename slug <input class="rp-slug" type="text" value="{slug_val}" placeholder="e.g. lambo-drive-to-wreck"></label>'
        f'<label>Description <textarea class="rp-desc" rows="3">{desc_val}</textarea></label>'
        f'<label>Poster frame <select class="rp-poster">{"".join(popts)}</select></label>'
        '<div class="rp-btns"><button type="button" class="rp-apply">Approve &amp; sort</button>'
        '<button type="button" class="rp-keep">Save notes, keep in review</button></div>'
        '<p class="rp-hint">Applies instantly over http:// (Open Clip Vault). '
        'Opened as a file, it downloads review-decisions.json to apply manually.</p>'
        '</div></details>'
    )

def trash_panel(c):
    try:
        dt = datetime.fromisoformat(c.get("trashed_at", ""))
        tdate = dt.strftime("%Y-%m-%d")
        exp = (dt + timedelta(days=30)).strftime("%Y-%m-%d")
        note = f"Trashed {tdate} · auto-deletes {exp}"
    except Exception:
        note = "In trash · auto-deletes 30 days after trashing"
    return (
        '<div class="trash-panel">'
        f'<p class="tp-note">{html.escape(note)}</p>'
        '<label class="trashsel"><input type="checkbox" class="trash-check"> Select</label>'
        '<div class="rp-btns"><button type="button" class="tr-restore">Restore</button>'
        '<button type="button" class="tr-purge">Delete forever</button></div>'
        '</div>'
    )

def main():
    no_posters = "--no-posters" in sys.argv
    if LIB.is_file():
        lib = json.loads(LIB.read_text(encoding="utf-8-sig"))
    else:
        lib = {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}
        LIB.write_text(json.dumps(lib, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"created fresh library skeleton: {LIB}")
    lib = normalise_clips(lib)
    lib = purge_expired_trash(lib)
    clips = lib["clips"]
    new_ids, last_ts, last_label = load_last_sort()
    playlists = lib.get("playlists") or []
    game_colors = lib.get("game_colors") or {}
    def section_color(name):
        col = valid_css_color(game_colors.get(name))
        if col:
            return col
        return ACCENTS.get(name) or default_color(name)
    pl_membership = {}
    for pl in playlists:
        for cid in pl.get("clip_ids", []) or []:
            pl_membership.setdefault(cid, []).append(pl.get("id"))
    fav_count = sum(1 for c in clips if c.get("favorite") and c.get("status") != "trashed")
    uploaded_count = sum(1 for c in clips if c.get("shares") and c.get("status") != "trashed")
    trimmed_count = sum(1 for c in clips if is_trimmed_record(c) and c.get("status") not in ("trashed", "review"))

    errors = []
    if not no_posters:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for e in ex.map(ensure_poster, clips):
                if e: errors.append(e)
        if errors:
            print("POSTER ERRORS:", errors)

    # orphan thumbnail cleanup (by full id+stem thumb name, L6: stale
    # stem-keyed thumbs and thumbs of removed clips are both orphans)
    valid_thumbs = {thumb_name(c) for c in clips}
    orphans = 0
    for t in THUMBS.glob("*.jpg"):
        if t.name not in valid_thumbs:
            t.unlink(); orphans += 1
    if orphans:
        print(f"removed {orphans} orphan thumbnail(s)")

    for c in clips:
        c["_exists"] = (ROOT/c["rel_path"]).is_file()
        if c.get("status") == "trashed":
            c["_section"] = "Trash"
        elif c.get("status") == "review":
            c["_section"] = "Review"
        else:
            c["_section"] = c["game"]
        c["_epoch"] = epoch(c.get("date",""))
        c["_new"] = c["id"] in new_ids and c.get("status") != "trashed"

    display = [c for c in clips if c.get("status") != "trashed"]
    trashed = [c for c in clips if c.get("status") == "trashed"]
    new_display_count = sum(1 for c in display if c["_new"])

    # Review section is ALWAYS present (even when empty); Trash only when non-empty.
    # Dynamic games (created via worker/review) slot in after the known five, A-Z.
    present_games = {c["_section"] for c in display if c["_section"] not in ("Review", "Trash")}
    stored_order = [g for g in (lib.get("game_order") or []) if isinstance(g, str)]
    ordered_games = []
    for g in stored_order:
        if g in present_games and g not in ordered_games:
            ordered_games.append(g)
    for g in GAME_ORDER[1:-1]:
        if g in present_games and g not in ordered_games:
            ordered_games.append(g)
    for g in sorted(present_games - set(ordered_games)):
        ordered_games.append(g)
    present = ["Review"] + ordered_games
    if trashed:
        present.append("Trash")
    counts = {g: sum(1 for c in display if c["_section"]==g) for g in present if g != "Trash"}
    if trashed:
        counts["Trash"] = len(trashed)
    total_runtime = sum(c.get("duration") or 0 for c in display)
    total_size = sum(c.get("size") or 0 for c in display)
    h = int(total_runtime//3600); m = int((total_runtime%3600)//60)
    runtime_txt = f"{h}h {m:02d}m" if h else f"{m}m"

    def card_html(c):
        accent_game = html.escape(c["_section"], quote=True)
        search = html.escape(f"{c['game']} {c['filename']} {c['description']} {c['date']} {c.get('status','')} {c.get('review_reason','')}{' uploaded shared link' if c.get('shares') else ''}".lower(), quote=True)
        thumb = quote(f"thumbs/{thumb_name(c)}")
        video = quote(c["rel_path"].replace("\\","/"))
        is_trash = c.get("status") == "trashed"
        review_badge = '<span class="rbadge">NEEDS REVIEW</span>' if c.get("status")=="review" else ""
        missing_badge = '<span class="mbadge">FILE MISSING</span>' if not c["_exists"] else ""
        new_badge = '<span class="newbadge">NEW</span>' if c.get("_new") else ""
        delbtn = '' if is_trash else '<button type="button" class="delbtn" title="Move to trash" aria-label="Move to trash">✕</button>'
        if c.get("status") == "review":
            panel = review_panel(c)
        elif is_trash:
            panel = trash_panel(c)
        else:
            panel = ""
        favbtn = "" if is_trash else (
            f'<button type="button" class="favbtn{" on" if c.get("favorite") else ""}" '
            f'title="Favorite">{"★" if c.get("favorite") else "☆"}</button>')
        safe_shares = sanitized_shares(c.get("shares"))
        share_url = safe_http_url(safe_shares[0].get("url")) if safe_shares else ""
        uploaded_badge = '<span class="upbadge">LINKED</span>' if (share_url and not is_trash) else ""
        trimmed_badge = '<span class="badge trimmedbadge">TRIMMED</span>' if is_trimmed_record(c) else ""
        cardlink = (f'<a class="cardlink" href="{html.escape(share_url, quote=True)}" target="_blank" '
                    f'rel="noopener" title="{html.escape(share_url, quote=True)}">Link</a>') if (share_url and not is_trash) else ""
        return (
            f'<article class="card{" review" if c.get("status")=="review" else ""}{" trashcard" if is_trash else ""}{" newclip" if c.get("_new") else ""}{"" if c["_exists"] else " missing"}" '
            f'style="--accent:{section_color(c["_section"])}" '
            f'data-id="{html.escape(str(c["id"]), quote=True)}" data-game="{accent_game}" data-status="{html.escape(c.get("status","sorted"), quote=True)}" data-new="{"1" if c.get("_new") else "0"}" data-fav="{"1" if c.get("favorite") else "0"}" data-uploaded="{"1" if share_url else "0"}" data-trimmed="{"1" if is_trimmed_record(c) else "0"}" data-playlists="{",".join(html.escape(str(pid), quote=True) for pid in pl_membership.get(c["id"], []))}" data-shares="{html.escape(json.dumps(safe_shares), quote=True)}" '
            f'data-epoch="{c["_epoch"]}" data-duration="{int(c.get("duration") or 0)}" data-name="{html.escape(c["filename"].lower(), quote=True)}" '
            f'data-search="{search}" data-video="{video}" data-title="{html.escape(c["filename"], quote=True)}" '
            f'data-desc="{html.escape(c["description"], quote=True)}" '
            f'data-meta="{html.escape(c["game"]+" · "+c["date"]+" · "+fmt_dur(c.get("duration"))+" · "+fmt_size(c.get("size")), quote=True)}">'
            f'<div class="thumbwrap"><img loading="lazy" src="{thumb}" alt="">'
            f'<span class="dur">{fmt_dur(c.get("duration"))}</span><span class="play">▶</span>{review_badge}{missing_badge}{new_badge}{uploaded_badge}{delbtn}</div>'
            f'<div class="body"><div class="meta"><span class="badge">{html.escape(c["_section"])}</span><span>{html.escape(c["date"])}</span>{trimmed_badge}{favbtn}{cardlink}</div>'
            f'<p class="desc">{html.escape(c["description"])}</p>'
            f'<p class="file" title="{html.escape(c["filename"], quote=True)}">{html.escape(c["filename"])}</p>'
            f'{panel}</div></article>'
        )

    sections_html = []
    for g in present:
        gc = sorted([c for c in clips if c["_section"]==g], key=lambda c: c["_epoch"], reverse=(g not in ("Review", "Trash")))
        nc = sum(1 for c in gc if c.get("_new"))
        new_span = f'<span class="newcount">• {nc} NEW</span>' if nc else ""
        if g == "Review" and not gc:
            inner = '<p class="empty-note">No files awaiting review. Unclear, low-confidence or duplicate clips from the sorter land here for a human decision.</p>'
        elif g == "Trash":
            bar = ('<div class="trash-actions"><span id="trashSelCount">0 selected</span>'
                   '<button type="button" id="trashRestoreSel" disabled>Restore selected</button>'
                   '<button type="button" id="trashDeleteSel" class="danger" disabled>Delete selected</button>'
                   '<button type="button" id="trashEmpty" class="danger">Empty trash</button>'
                   '<span class="trash-note">Trashed clips auto-delete permanently after 30 days.</span></div>')
            inner = bar + '<div class="grid">' + "".join(card_html(c) for c in gc) + "</div>"
        else:
            if g == "Review":
                inner = '<div class="grid">' + "".join(card_html(c) for c in gc) + "</div>"
            else:
                day_counts = {}
                for c in gc:
                    dk = (c.get("date") or "")[:10]
                    day_counts[dk] = day_counts.get(dk, 0) + 1
                parts = []
                cur_day = None
                for c in gc:
                    day = (c.get("date") or "")[:10]
                    if day != cur_day:
                        if cur_day is not None:
                            parts.append("</div>")
                        try:
                            dt = datetime.strptime(day, "%Y-%m-%d")
                            label = dt.strftime("%A, %b ") + str(dt.day) + dt.strftime(", %Y")
                        except Exception:
                            label = day
                        parts.append(f'<h3 class="day-head" data-day="{html.escape(day, quote=True)}">{html.escape(label)} · {day_counts.get(day, 0)} clips</h3><div class="grid" data-day="{html.escape(day, quote=True)}">')
                        cur_day = day
                    parts.append(card_html(c))
                if cur_day is not None:
                    parts.append("</div>")
                inner = "".join(parts)
        sections_html.append(
            f'<section data-section="{html.escape(g, quote=True)}"><h2><span class="dot" style="background:{section_color(g)}"></span>'
            f'{html.escape(g)} <small>{len(gc)} clips</small>{new_span}</h2>{inner}</section>'
        )

    def nav_button(g):
        col = section_color(g)
        btn = (f'<button class="fbtn" data-filter="{html.escape(g, quote=True)}" style="--accent:{col}">'
               f'{html.escape(g)} ({counts[g]})</button>')
        if g in ("Review", "Trash"):
            return btn
        return (f'<div class="pl-row" draggable="true" data-drag-type="game" data-drag-key="{html.escape(g, quote=True)}" style="--accent:{col}"><span class="grip" title="Drag to reorder">⠿</span>{btn}'
                f'<label class="color-swatch" title="Category color"><input type="color" class="game-color" '
                f'data-game="{html.escape(g, quote=True)}" value="{col}"><span class="swdot"></span></label></div>')
    filter_btns = "".join(nav_button(g) for g in present if g != "Trash")
    if trashed:
        filter_btns += nav_button("Trash")
    # Uploaded + Trimmed sit in their own separated block between the game
    # categories and PLAYLISTS: two divider lines framing the group, styled
    # like the existing .side-stats border-top separator above.
    filter_btns += '<div class="side-separator" role="separator" aria-hidden="true"></div>'
    filter_btns += '<div class="side-group">'
    filter_btns += (f'<button class="fbtn" data-filter="Uploaded" style="--accent:{section_color("Uploaded")}">'
                    f'Uploaded ({uploaded_count})</button>')
    filter_btns += (f'<button class="fbtn" data-filter="trimmed" style="--accent:{section_color("Trimmed")}">'
                    f'Trimmed ({trimmed_count})</button>')
    filter_btns += '</div>'
    filter_btns += '<div class="side-separator" role="separator" aria-hidden="true"></div>'

    display_ids = {c["id"] for c in display}
    playlist_buttons = f'<button class="fbtn" data-filter="Favorites" style="--accent:#fbbf24">★ Favorites ({fav_count})</button>'
    playlist_data = []
    for pl in playlists:
        pid = pl.get("id") or ""
        pname = pl.get("name") or "Playlist"
        pcol = valid_css_color(pl.get("color")) or default_color(pname)
        cnt = sum(1 for cid in (pl.get("clip_ids") or []) if cid in display_ids)
        playlist_data.append({"id": pid, "name": pname, "color": pcol})
        playlist_buttons += (
            f'<div class="pl-row" draggable="true" data-drag-type="playlist" data-drag-key="{html.escape(pid, quote=True)}" style="--accent:{pcol}"><span class="grip" title="Drag to reorder">⠿</span>'
            f'<button class="fbtn pl-main" data-filter="Playlist:{html.escape(pid, quote=True)}" style="--accent:{pcol}">'
            f'{html.escape(pname)} ({cnt})</button>'
            f'<label class="color-swatch" title="Playlist color"><input type="color" class="pl-color" '
            f'data-playlist="{html.escape(pid, quote=True)}" value="{pcol}"><span class="swdot"></span></label>'
            f'<button type="button" class="pl-del" data-playlist="{html.escape(pid, quote=True)}" '
            f'data-name="{html.escape(pname, quote=True)}" title="Delete playlist">✕</button></div>')

    page = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Clip Vault — Library Index</title>
<style>
__FONTFACES__
:root{--bg:#0a0c11;--panel:#12151d;--panel2:#191e29;--line:#232936;--line-strong:#33405a;--txt:#eef1f8;--dim:#9aa3b5;--dim2:#7d869b;--r-sm:8px;--r-md:12px;--r-lg:16px;--shadow-card:0 8px 24px rgba(0,0,0,.32);--shadow-pop:0 24px 64px rgba(0,0,0,.55);color-scheme:dark}
*{box-sizing:border-box}
html{scroll-behavior:smooth;background:#07080c}
body{margin:0;color:var(--txt);font-family:'Manrope','Segoe UI',system-ui,sans-serif;overflow-x:hidden;background:transparent}
body::before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;background:
 radial-gradient(115% 85% at 50% 42%,transparent 58%,rgba(0,0,0,.30) 100%),
 linear-gradient(180deg,#0d1017 0%,var(--bg) 320px)}
.vault-door{position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);width:1150px;height:1150px;z-index:-1;pointer-events:none}
.vault-door svg{display:block;width:100%;height:100%}
@media (max-width:980px){.vault-door{width:760px;height:760px;opacity:.6}}
.wrap{position:relative;max-width:none;margin:0 auto;padding:0}
h1{font-family:'Sora','Manrope','Segoe UI',sans-serif;font-weight:700;font-size:clamp(36px,5.2vw,60px);letter-spacing:.02em;margin:0;text-transform:uppercase;color:var(--txt)}
.fbtn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 16px;cursor:pointer;font:600 14px/20px 'Manrope',sans-serif;font-variant-numeric:tabular-nums;transition:border-color .15s ease,background-color .15s ease}
.fbtn:hover{border-color:var(--line-strong)}
.fbtn.active{background:var(--accent,#f59e0b);border-color:transparent;color:#0b0d12;box-shadow:none;font-weight:700}
.sort-btn{background:#22c55e;color:#06121f;border:1px solid transparent;font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer;box-shadow:0 8px 20px -8px rgba(34,197,94,.5);transition:background-color .15s ease}
.sort-btn:hover{background:#4ade80}
.sort-btn:disabled{opacity:.6;cursor:wait}
.update-btn{margin-top:8px;width:100%;background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 16px;font:600 14px/20px 'Manrope',sans-serif;cursor:pointer;transition:border-color .15s ease}
.update-btn:hover{border-color:#22c55e88}
.update-btn:disabled{opacity:.6;cursor:wait}
.update-link{color:#4ade80;font-weight:800;text-decoration:none}
.update-install{background:none;border:none;color:#4ade80;font:800 12.5px 'Manrope',sans-serif;cursor:pointer;padding:0}
.update-install:disabled{opacity:.6;cursor:wait}
.update-close{background:none;border:none;color:var(--dim);font-size:15px;cursor:pointer;padding:0}
.update-row{display:flex;gap:9px;align-items:center}
#updatePill{flex-direction:column;align-items:stretch;max-width:360px;border-radius:18px}
#updateNotesToggle{background:none;border:none;color:var(--dim);font:600 12px 'Manrope',sans-serif;cursor:pointer;padding:0;text-align:left}
#updateNotesToggle:hover{color:var(--txt)}
#updateNotes{white-space:pre-line;font-size:12.5px;line-height:1.5;color:var(--txt);max-height:190px;overflow:auto;text-align:left;border-top:1px solid var(--line);padding-top:8px}
.update-group{margin-bottom:10px}
.update-group:last-child{margin-bottom:0}
.update-group-title{font:700 11px 'Manrope',sans-serif;letter-spacing:.08em;text-transform:uppercase;color:#4ade80;margin-bottom:2px}
.update-group-notes{white-space:pre-line}
#updateNotes[hidden],#updateNotesToggle[hidden]{display:none!important}
#search{background:rgba(255,255,255,.04);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 16px;font:400 14px/20px 'Manrope',sans-serif;min-width:min(320px,80vw)}
#search:focus{border-color:var(--line-strong)}
#sort{background:rgba(255,255,255,.04);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 12px;font:600 14px/20px 'Manrope',sans-serif}
option{background:var(--panel2);color:var(--txt)}
#viscount{color:var(--dim);font-size:13px;margin-left:auto;font-variant-numeric:tabular-nums}
section{margin-top:32px}
h2{display:flex;align-items:center;gap:8px;font-family:'Sora','Manrope',sans-serif;font-weight:700;font-size:22px;line-height:28px;letter-spacing:.04em;text-transform:uppercase;border-bottom:1px solid var(--line);padding-bottom:12px}
h2 .dot{width:12px;height:12px;border-radius:50%;box-shadow:none;display:inline-block;flex:none}
h2 small{color:var(--dim);font-family:'Manrope',sans-serif;font-size:13px;letter-spacing:0}
.empty-note{color:var(--dim);border:1px dashed var(--line-strong);border-radius:var(--r-lg);padding:16px;margin-top:16px}
.day-head{display:inline-block;margin:24px 0 8px;padding:6px 12px;background:var(--panel);border:1px solid var(--line);border-radius:999px;font:600 12px/16px 'Manrope',sans-serif;letter-spacing:.02em;color:var(--dim)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(315px,1fr));gap:16px;margin-top:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);overflow:hidden;cursor:pointer;box-shadow:var(--shadow-card);
 opacity:0;transform:translateY(8px);transition:opacity .25s ease-out,transform .25s ease-out,box-shadow .2s ease,border-color .2s ease}
.card.in{opacity:1;transform:none}
.card:hover{transform:translateY(-2px);border-color:var(--accent,#3d465c);box-shadow:var(--shadow-card)}
.card[data-game="DayZ"]{--accent:#ef4444}.card[data-game="Rob Run"]{--accent:#f59e0b}.card[data-game="Wardogs"]{--accent:#22c55e}
.card[data-game="Montages"]{--accent:#a855f7}.card[data-game="Desktop"]{--accent:#94a3b8}.card[data-game="Review"]{--accent:#eab308}
.card.review{border-style:dashed;border-color:#eab30888}
.thumbwrap{position:relative;overflow:hidden;background:#000}
.thumbwrap img{width:100%;height:auto;display:block;aspect-ratio:16/9;object-fit:cover;transition:transform .25s ease-out}
.card:hover .thumbwrap img{transform:scale(1.02)}
.dur{position:absolute;right:8px;bottom:8px;background:rgba(0,0,0,.72);color:#fff;font:600 12px/16px 'Manrope',sans-serif;padding:4px 8px;border-radius:999px;font-variant-numeric:tabular-nums}
.play{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:44px;color:#fff;text-shadow:0 4px 24px #000;opacity:0;transition:.2s}
.card:hover .play{opacity:.95}
.rbadge,.mbadge{position:absolute;top:10px;font:800 11px 'Manrope',sans-serif;letter-spacing:.08em;padding:4px 10px;border-radius:999px}
.rbadge{left:10px;background:#eab308;color:#111}
.mbadge{left:10px;background:#ef4444;color:#fff}
.body{padding:12px 16px 16px}
.meta{display:flex;gap:8px;flex-wrap:wrap;font-size:12px;line-height:16px;color:var(--dim);align-items:center}
.badge{background:var(--accent,#3b82f6);color:#0b0d12;border-radius:var(--r-sm);padding:2px 8px;font-weight:800}
.trimmedbadge{background:#f59e0b;color:#111}
.desc{margin:8px 0 6px;font-size:14px;line-height:1.5}
mark{background:#f59e0b;color:#111;border-radius:4px;padding:0 2px}
.file{margin:0;font-size:12px;line-height:16px;color:var(--dim2);font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.review-panel{margin-top:12px;border:1px solid #eab30855;border-radius:var(--r-md);background:#17150d}
.review-panel summary{cursor:pointer;padding:8px 12px;font:700 13px 'Manrope',sans-serif;color:#eab308}
.rp-body{padding:4px 12px 12px;display:flex;flex-direction:column;gap:8px}
.rp-body label{font-size:12px;color:var(--dim);display:flex;flex-direction:column;gap:3px}
.rp-body label[hidden]{display:none!important}
.rp-body select,.rp-body input,.rp-body textarea{background:#0d0f14;color:var(--txt);border:1px solid var(--line);border-radius:var(--r-sm);padding:8px;font:400 14px/20px 'Manrope',sans-serif}
.rp-body textarea{resize:vertical}
.rp-reason{margin:0;font-size:12px;color:#eab308}
.rp-hint{margin:0;font-size:11px;color:var(--dim2);line-height:1.5}
.rp-hint code{color:#67e8f9;font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.rp-btns{display:flex;gap:8px;flex-wrap:wrap}
.rp-apply{background:#eab308;color:#111;border:1px solid transparent;font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer}
.rp-keep{background:transparent;color:var(--txt);border:1px solid var(--line);font:600 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer}
.rp-apply:disabled,.rp-keep:disabled{opacity:.45;cursor:wait}
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(16px);background:var(--panel2);border:1px solid var(--line-strong);
 color:var(--txt);border-radius:var(--r-lg);padding:12px 16px;font-size:14px;line-height:20px;max-width:min(680px,92vw);opacity:0;pointer-events:none;transition:opacity .2s ease,transform .2s ease;z-index:99;box-shadow:var(--shadow-pop)}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{border-color:#ef4444}
#noresults{display:none;color:var(--dim);padding:30px 0}
footer{color:var(--dim2);font-size:12px;line-height:16px;margin-top:32px;border-top:1px solid var(--line);padding-top:16px}
#lightbox{position:fixed;inset:0;background:rgba(4,5,8,.9);z-index:50;display:none;align-items:center;justify-content:center}
#lightbox.open{display:flex}
.lb-inner{width:min(1100px,94vw);max-height:94vh;display:flex;flex-direction:column;gap:10px}
.lb-stage{position:relative;background:#000;border-radius:var(--r-lg);overflow:hidden;border:1px solid var(--line-strong);box-shadow:var(--shadow-pop)}
#lbvideo{width:100%;max-height:72vh;display:block;background:#000}
#trimSavingStill{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:#000;z-index:1}
#trimSavingStill[hidden]{display:none!important}
#trimSavingLabel{position:absolute;left:50%;bottom:18px;transform:translateX(-50%);z-index:5;pointer-events:none;background:rgba(10,12,16,.82);color:#fff;border:1px solid #ffffff33;border-radius:999px;padding:7px 16px;font:700 13px/18px 'Manrope',sans-serif}
#trimSavingLabel[hidden]{display:none!important}
.lb-nav{position:absolute;top:50%;transform:translateY(-50%);background:rgba(10,12,16,.75);color:#fff;border:1px solid #ffffff33;
 width:46px;height:46px;border-radius:50%;font-size:22px;cursor:pointer}
.lb-nav:hover{background:rgba(245,158,11,.85)}
#lbprev{left:12px}#lbnext{right:12px}
#lbclose{position:absolute;top:10px;right:10px;background:rgba(10,12,16,.75);color:#fff;border:1px solid #ffffff33;width:40px;height:40px;border-radius:50%;font-size:18px;cursor:pointer;z-index:2}
.lb-meta{background:var(--panel);border:1px solid var(--line);border-radius:var(--r-lg);padding:16px}
.lb-meta h3{margin:0 0 4px;font-size:15px;font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.lb-meta p{margin:4px 0;color:var(--dim);font-size:13px}
.lb-actions{margin-top:8px;display:flex;gap:8px;flex-wrap:wrap}
.lb-actions button{background:transparent;color:#eab308;border:1px solid #eab30866;font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer}
.lb-actions button:hover{background:#eab30822}
#lbfallback{display:none;padding:26px;text-align:center;color:var(--dim)}
#lbfallback a{color:#f59e0b}
.newbadge{position:absolute;top:8px;right:8px;background:#22c55e;color:#06121f;font:800 11px/16px 'Manrope',sans-serif;letter-spacing:.08em;padding:4px 8px;border-radius:999px;z-index:3}
.upbadge{position:absolute;left:10px;bottom:10px;background:#22d3ee;color:#06202b;font:800 11px 'Manrope',sans-serif;letter-spacing:.08em;padding:4px 10px;border-radius:999px;z-index:3}
.cardlink{margin-left:auto;color:#67e8f9;text-decoration:none;font:700 12px 'Manrope',sans-serif}
.cardlink:hover{text-decoration:underline}
.card.newclip{border-color:#22c55e;box-shadow:0 0 0 1px rgba(34,197,94,.45),var(--shadow-card)}
.delbtn{position:absolute;left:10px;bottom:10px;z-index:4;background:rgba(10,12,16,.78);color:#fff;border:1px solid #ffffff33;width:38px;height:38px;border-radius:50%;font-size:17px;cursor:pointer;opacity:0;transition:.18s}
.card:hover .delbtn{opacity:1}
.delbtn.armed{background:#ef4444;border-color:#ef4444;width:auto;border-radius:999px;padding:0 14px;font:800 12px 'Manrope',sans-serif}
@media (hover:none){.delbtn{opacity:.92}}
.trash-btn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 16px;cursor:pointer;font:700 14px/20px 'Manrope',sans-serif;transition:border-color .15s ease}
.trash-btn:hover{border-color:var(--line-strong)}
.trash-btn.lid-open{transform:scale(1.18) rotate(-7deg)}
.trash-btn.bump{animation:bump .6s ease}
@keyframes bump{0%{transform:scale(1)}35%{transform:scale(1.28) rotate(-8deg)}70%{transform:scale(1.12) rotate(5deg)}100%{transform:scale(1)}}
.card.trashing{animation:flytrash .78s ease-in forwards;z-index:60;position:relative;pointer-events:none}
@keyframes flytrash{25%{transform:translate(calc(var(--tx,0px)*.35),calc(var(--ty,0px)*.35)) scale(.6) rotate(-3deg);opacity:.96}100%{transform:translate(var(--tx,0px),var(--ty,0px)) scale(.07) rotate(7deg);opacity:0}}
.trash-panel{margin-top:12px;border:1px solid #ef444455;border-radius:var(--r-md);background:#1c1113;padding:12px 16px;display:flex;flex-direction:column;gap:8px}
.tp-note{margin:0;font-size:12px;color:#f87171}
.trashsel{font-size:12.5px;color:var(--dim);display:flex;gap:7px;align-items:center;cursor:pointer}
.trashsel input{width:16px;height:16px;accent-color:#ef4444}
.tr-restore{background:transparent;color:#4ade80;border:1px solid #22c55e66;font:700 12.5px 'Manrope',sans-serif;border-radius:999px;padding:7px 14px;cursor:pointer}
.tr-purge{background:transparent;color:#f87171;border:1px solid #ef444466;font:700 12.5px 'Manrope',sans-serif;border-radius:999px;padding:7px 14px;cursor:pointer}
.tr-restore:hover{background:#22c55e22}.tr-purge:hover{background:#ef444422}
.trash-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:16px;background:var(--panel);border:1px solid var(--line);border-radius:var(--r-md);padding:12px 16px;font-size:14px;color:var(--dim)}
.trash-actions button{background:var(--panel2);color:var(--txt);border:1px solid var(--line);font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer}
.trash-actions button.danger{color:#f87171;border-color:#ef444466}
.trash-actions button:disabled{opacity:.4;cursor:default}
.trash-note{margin-left:auto;font-size:12px;color:var(--dim2)}
.lb-actions button.danger{color:#f87171;border-color:#ef444466}
.lb-actions button.danger:hover{background:#ef444422}
.lb-actions button.armed{background:#ef4444;color:#fff;border-color:#ef4444}
.lb-trim{margin-top:10px;background:var(--panel2);border:1px solid var(--line);border-radius:var(--r-md);padding:12px 14px;display:flex;flex-direction:column;gap:10px}
.lb-trim[hidden]{display:none!important}
.trim-head{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}
#trimRangeLabel{font:700 14px/20px 'Manrope',sans-serif;font-variant-numeric:tabular-nums}
.trim-coarse{color:#fbbf24;font-size:12px;line-height:16px}
.trim-row{display:flex;gap:10px;align-items:center}
#trimPlay{width:40px;height:40px;flex:none;border-radius:50%;background:#f59e0b;color:#111;border:1px solid transparent;font-size:15px;cursor:pointer}
#trimPlay:hover{background:#fbbf24}
.trim-timeline{position:relative;flex:1;min-width:0;height:28px;background:#0d0f14;border:1px solid var(--line);border-radius:999px;cursor:pointer;touch-action:none}
.trim-timeline:focus-visible{outline:2px solid #22d3ee;outline-offset:2px}
.trim-range{position:absolute;top:0;bottom:0;background:rgba(245,158,11,.35);border-radius:999px;pointer-events:none}
.trim-playhead{position:absolute;top:-3px;bottom:-3px;width:18px;margin-left:-9px;pointer-events:auto;cursor:ew-resize;z-index:3}
.trim-playhead::before{content:"";position:absolute;top:0;bottom:0;left:50%;width:2px;margin-left:-1px;background:#fff}
.trim-playhead::after{content:"";position:absolute;top:-2px;left:4px;width:10px;height:10px;border-radius:50%;background:#fff}
.trim-handle{position:absolute;top:-4px;bottom:-4px;width:14px;margin-left:-7px;background:#f59e0b;border:1px solid #92400e;border-radius:4px;cursor:ew-resize;z-index:4}
.trim-trash{display:flex;gap:8px;align-items:center;color:var(--dim);font-size:13px;line-height:18px;cursor:pointer;min-width:0}
.trim-trash input{width:16px;height:16px;accent-color:#f59e0b;flex:none}
/* Single bottom row: the former playlist row is now the left group INSIDE .trim-actions (bottom-left corner, like .lb-actions), sharing one baseline with Save copy/Back at the panel's bottom padding. flex:1+min-width:0 caps it at the space left of the buttons and lets chips wrap inside the group so Save/Back never move. */
.trim-playlist-row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;flex:1 1 auto;min-width:0}
.trim-playlist-chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center;min-width:0}
.trim-playlist-chips .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px/16px 'Manrope',sans-serif;border-radius:999px;padding:6px 12px;cursor:pointer;flex:none}
.trim-playlist-chips .chipbtn.on{color:#0b0d12;background:var(--accent,#38bdf8);border-color:transparent;font-weight:800}
.trim-playlist-new{display:flex;gap:6px;align-items:center;flex-wrap:wrap;min-width:0}
.trim-playlist-new input{background:#0d0f14;color:var(--txt);border:1px solid var(--line);border-radius:var(--r-sm);padding:6px 8px;font:400 13px/18px 'Manrope',sans-serif;width:150px}
#trimNewPlaylistName[hidden]{display:none!important}
.trim-playlist-new button{background:transparent;color:#4ade80;border:1px solid #22c55e55;font:700 12px/16px 'Manrope',sans-serif;border-radius:999px;padding:6px 12px;cursor:pointer}
.trim-hint{margin:0;color:var(--dim2);font-size:12px;line-height:16px}
.lb-meta p.trim-hint{margin-bottom:0}
.trim-actions{display:flex;gap:8px;align-items:flex-end;flex-wrap:nowrap}
.trim-actions>button{background:transparent;color:var(--txt);border:1px solid var(--line-strong);font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer;flex:none}
.trim-actions>button:hover{border-color:#f59e0b}
.trim-actions>#trimSave{background:#f59e0b;color:#111;border-color:transparent}
.trim-actions>#trimSave:hover{background:#fbbf24}
.trim-actions>button:disabled{opacity:.45;cursor:default}
#confirmModal{position:fixed;inset:0;background:rgba(4,5,8,.85);z-index:80;display:none;align-items:center;justify-content:center}
#confirmModal.open{display:flex}
.cm-box{background:var(--panel2);border:1px solid #ef444466;border-radius:var(--r-lg);padding:24px;width:min(480px,92vw);box-shadow:var(--shadow-pop)}
.cm-box p{margin:0 0 16px;font-size:15px;line-height:1.5}
.cm-btns{display:flex;gap:10px;justify-content:flex-end}
.cm-btns button{font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 16px;cursor:pointer;background:transparent;color:var(--txt);border:1px solid var(--line)}
.cm-btns button.danger{background:#ef4444;border-color:#ef4444;color:#fff}
::selection{background:#fb923c;color:#111}
::-webkit-scrollbar{width:11px;height:11px}
::-webkit-scrollbar-track{background:#0b0d12}
::-webkit-scrollbar-thumb{background:#2b3346;border-radius:8px;border:2px solid #0b0d12}
::-webkit-scrollbar-thumb:hover{background:#46536e}
.fbtn.has-new{border-color:#22c55e}
.fbtn.has-new::after{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;background:#4ade80;margin-left:8px;vertical-align:2px}
section.cat-new h2{border-bottom-color:rgba(34,197,94,.45)}
section.cat-new h2 .dot{box-shadow:0 0 0 3px rgba(34,197,94,.25)}
.newcount{background:rgba(34,197,94,.14);border:1px solid #22c55e55;border-radius:999px;padding:2px 10px;color:#4ade80;font-family:'Manrope',sans-serif;font-size:13px;font-weight:800;letter-spacing:.06em}
#topbar{position:fixed;top:0;left:0;right:0;height:3px;z-index:120;opacity:0;transition:opacity .35s;pointer-events:none}
#topbar.show{opacity:1}
#topfill{height:100%;width:0;background:#22c55e;transition:width .7s ease}
.activity-pill{position:fixed;right:16px;bottom:16px;z-index:90;display:flex;gap:8px;align-items:center;background:var(--panel2);border:1px solid rgba(34,197,94,.45);border-radius:999px;padding:8px 16px;font:600 14px/20px 'Manrope',sans-serif;color:var(--txt);box-shadow:var(--shadow-pop)}
.activity-pill[hidden]{display:none!important}
.activity-pill .spin{width:14px;height:14px;border-radius:50%;border:2px solid rgba(34,197,94,.3);border-top-color:#4ade80;animation:spin .8s linear infinite;flex:none}
@keyframes spin{to{transform:rotate(360deg)}}
#activityPct{color:#4ade80;font-weight:800}
.stats b{font-variant-numeric:tabular-nums}
:focus-visible{outline:2px solid #22d3ee;outline-offset:2px}
.layout{display:grid;grid-template-columns:274px minmax(0,1fr);gap:24px;align-items:start;max-width:1560px;margin:0 auto;padding:24px 24px 64px}
.sidebar{position:sticky;top:16px;height:calc(100svh - 32px);overflow-y:auto;display:flex;flex-direction:column;gap:16px;padding:16px;border:1px solid var(--line);border-radius:var(--r-lg);background-color:var(--panel);background-image:radial-gradient(circle at 12px 12px,rgba(216,183,142,.35) 2px,transparent 2.8px),radial-gradient(circle at calc(100% - 12px) 12px,rgba(216,183,142,.35) 2px,transparent 2.8px),radial-gradient(circle at 12px calc(100% - 12px),rgba(216,183,142,.35) 2px,transparent 2.8px),radial-gradient(circle at calc(100% - 12px) calc(100% - 12px),rgba(216,183,142,.35) 2px,transparent 2.8px);background-repeat:no-repeat;box-shadow:var(--shadow-card)}
.brand{display:flex;gap:12px;align-items:center}
.logo-tile{width:46px;height:46px;flex:none;border-radius:var(--r-sm);background:#0b0d12;border:1px solid var(--line-strong);display:grid;place-items:center;box-shadow:none}
.logo-tile svg{display:block}
.sidebar h1{font-size:20px;line-height:24px;letter-spacing:.03em}
.brand-sub{margin:4px 0 0;font-size:12px;line-height:16px;color:var(--dim)}
.sidebar .sort-btn{width:100%;padding:10px 16px}
.side-label{margin:8px 0 0;font:600 12px/16px 'Manrope',sans-serif;letter-spacing:.08em;text-transform:uppercase;color:var(--dim2)}
.side-nav{display:flex;flex-direction:column;gap:8px}
.side-nav .fbtn{text-align:left;border-radius:var(--r-md);padding:10px 16px;display:flex;justify-content:space-between;align-items:center}
.sidebar .trash-btn{width:100%;text-align:left;padding:10px 16px;border-radius:var(--r-md)}
.side-stats{border-top:1px solid var(--line);padding-top:16px;display:grid;gap:8px}
.side-separator{border-top:1px solid var(--line)}
.side-group{display:flex;flex-direction:column;gap:8px}
.sstat{display:flex;justify-content:space-between;gap:8px;font-size:12px;line-height:16px;color:var(--dim)}
.sstat b{color:var(--txt);font-family:'JetBrains Mono',monospace;font-size:12px;font-variant-numeric:tabular-nums}
.side-games{margin:16px 0 0;padding-top:12px;border-top:1px solid var(--line);font-family:'JetBrains Mono',monospace;font-size:12px;line-height:20px;color:var(--dim2)}
.side-foot-credit{margin-top:auto;font-size:12px;line-height:20px;color:var(--dim2)}
.side-foot-credit a{color:var(--dim);text-decoration:none}
.side-foot-credit a:hover{color:#4ade80}
.content{min-width:0;padding-top:4px}
.mainbar{position:sticky;top:0;z-index:6;display:flex;gap:8px;align-items:center;background:transparent;padding:12px 0;margin-bottom:16px;border-bottom:1px solid var(--line);transition:background-color .15s ease}
.mainbar.scrolled{background:rgba(11,13,18,.88)}
.mainbar #search{flex:1;min-width:160px}
@media (max-width:980px){
 .layout{grid-template-columns:1fr;padding:14px 14px 48px}
 .sidebar{position:static;height:auto;overflow:visible}
 .side-nav{flex-direction:row;flex-wrap:wrap}
 .side-nav .fbtn{flex:1 1 auto;justify-content:center}
}
.layout.collapsed{grid-template-columns:1fr}
.layout.collapsed .sidebar{display:none}
.layout.collapsed .content .grid{grid-template-columns:repeat(auto-fill,minmax(290px,1fr))}
.icon-btn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);width:40px;height:40px;font-size:16px;cursor:pointer;flex:none;line-height:1}
.icon-btn:hover{border-color:var(--line-strong)}
.brand .icon-btn{margin-left:auto}
.side-nav .fbtn{box-shadow:inset 3px 0 0 var(--accent,#2a3040)}
.card{--accent:#38bdf8}
.pl-list{display:flex;flex-direction:column;gap:6px}
.pl-row{display:flex;gap:6px;align-items:stretch}
.pl-row .fbtn{flex:1;min-width:0;text-align:left;border-radius:var(--r-md);padding:10px 16px;display:flex;justify-content:space-between;align-items:center;box-shadow:inset 3px 0 0 var(--accent,#38bdf8)}
.color-swatch{position:relative;width:36px;flex:none;display:grid;place-items:center;border:1px solid var(--line);border-radius:var(--r-md);cursor:pointer;background:var(--panel2)}
.color-swatch input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer}
.swdot{width:16px;height:16px;border-radius:50%;background:var(--accent,#38bdf8);pointer-events:none}
.pl-del{background:transparent;border:1px solid var(--line);color:var(--dim);border-radius:var(--r-md);width:36px;flex:none;cursor:pointer;font-size:14px}
.pl-del:hover{color:#f87171;border-color:#ef444466}
.pl-new{display:flex;gap:6px}
.pl-new input{flex:1;min-width:0;background:#0d0f14;color:var(--txt);border:1px solid var(--line);border-radius:var(--r-md);padding:8px 12px;font:400 14px/20px 'Manrope',sans-serif}
.pl-new button{background:transparent;color:#4ade80;border:1px solid #22c55e55;font:700 14px/20px 'Manrope',sans-serif;border-radius:var(--r-md);padding:8px 12px;cursor:pointer}
.favbtn{background:transparent;border:none;color:var(--dim2);font-size:16px;cursor:pointer;padding:2px 4px;line-height:1}
.favbtn.on{color:#fbbf24}
.lb-playlists{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.lb-playlists .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px/16px 'Manrope',sans-serif;border-radius:999px;padding:6px 12px;cursor:pointer}
.lb-playlists .chipbtn.on{color:#0b0d12;background:var(--accent,#38bdf8);border-color:transparent;font-weight:800}
#lbFav.on{color:#fbbf24;border-color:#fbbf2466}
.pl-row[draggable="true"]{cursor:grab}
.pl-row.dragging{opacity:.45}
.pl-row .grip{display:grid;place-items:center;color:var(--dim2);cursor:grab;padding:0 2px;font-size:13px;flex:none}
.pl-row.drag-before{box-shadow:inset 0 3px 0 0 var(--accent,#38bdf8)}
.pl-row.drag-after{box-shadow:inset 0 -3px 0 0 var(--accent,#38bdf8)}
input,textarea,select{cursor:auto}
.lb-share{margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.lb-share[hidden]{display:none!important}
.lb-share a{color:#67e8f9;font-family:'JetBrains Mono',monospace;font-size:12px;word-break:break-all}
.lb-share .lb-share-meta{color:var(--dim2);font-size:11.5px}
.lb-share .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px/16px 'Manrope',sans-serif;border-radius:999px;padding:6px 12px;cursor:pointer}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}html{scroll-behavior:auto}}
</style></head><body><div id="topbar"><div id="topfill"></div></div><div class="vault-door" aria-hidden="true"><svg viewBox="0 0 1000 1000" fill="none" aria-hidden="true" focusable="false"><g stroke="rgba(216,183,142,.055)" stroke-width="7" stroke-linecap="round"><path d="M812 680L500 500L188 680M188 320L500 500L812 320M500 860L500 500L500 140"/></g><circle cx="500" cy="500" r="58" stroke="rgba(216,183,142,.07)" stroke-width="3"/><circle cx="500" cy="500" r="14" fill="rgba(216,183,142,.08)"/><circle cx="500" cy="500" r="360" stroke="rgba(216,183,142,.065)" stroke-width="2"/><circle cx="500" cy="500" r="353" stroke="rgba(216,183,142,.07)" stroke-width="14" stroke-dasharray="3 89.4"/><circle cx="500" cy="500" r="455" stroke="rgba(216,183,142,.045)" stroke-width="46"/><circle cx="500" cy="500" r="478" stroke="rgba(216,183,142,.085)" stroke-width="2.5"/><circle cx="500" cy="500" r="432" stroke="rgba(216,183,142,.075)" stroke-width="2"/><g fill="rgba(216,183,142,.11)"><circle cx="955" cy="500" r="9"/><circle cx="894" cy="728" r="9"/><circle cx="728" cy="894" r="9"/><circle cx="500" cy="955" r="9"/><circle cx="273" cy="894" r="9"/><circle cx="106" cy="728" r="9"/><circle cx="45" cy="500" r="9"/><circle cx="106" cy="272" r="9"/><circle cx="272" cy="106" r="9"/><circle cx="500" cy="45" r="9"/><circle cx="728" cy="106" r="9"/><circle cx="894" cy="272" r="9"/></g><g fill="rgba(10,11,16,.35)"><circle cx="955" cy="500" r="3.5"/><circle cx="894" cy="728" r="3.5"/><circle cx="728" cy="894" r="3.5"/><circle cx="500" cy="955" r="3.5"/><circle cx="273" cy="894" r="3.5"/><circle cx="106" cy="728" r="3.5"/><circle cx="45" cy="500" r="3.5"/><circle cx="106" cy="272" r="3.5"/><circle cx="272" cy="106" r="3.5"/><circle cx="500" cy="45" r="3.5"/><circle cx="728" cy="106" r="3.5"/><circle cx="894" cy="272" r="3.5"/></g></svg></div><div class="wrap"><div class="layout">
<aside class="sidebar">
<div class="brand"><div class="logo-tile"><svg width="30" height="30" viewBox="0 0 32 32" fill="none" aria-hidden="true" focusable="false"><rect x="5" y="4" width="22" height="24" rx="4" fill="#141a24" stroke="#5b6b82" stroke-width="2"/><circle cx="16" cy="16" r="6.5" fill="#ffb020"/><path d="M16 16V9.8M16 16L21.4 19.1M16 16L10.6 19.1" stroke="#0b0d12" stroke-width="2.2" stroke-linecap="round"/><circle cx="16" cy="16" r="1.8" fill="#0b0d12"/></svg></div><div><h1>CLIP VAULT</h1><p class="brand-sub">personal clip archive · sorted by game &amp; date</p></div><button id="sidebarHide" class="icon-btn" type="button" title="Collapse sidebar">‹</button></div>
<button id="sortBtn" class="sort-btn" type="button" title="Check _inbox and sort any new OBS clips (worker identifies game + description)">⇓ Sort inbox</button>
<button id="redescribeBtn" class="update-btn" type="button" title="Re-analyze clips already in your library and refresh their descriptions/slugs/posters in place (files don't move)">⟳ Redescribe library</button>
<button id="checkUpdateBtn" class="update-btn" type="button" title="Check GitHub for a newer ClipVault version">Check for updates</button>
<p class="side-label">Library</p>
<nav class="side-nav">
<button class="fbtn active" data-filter="All">All (__TOTAL__)</button>__FILTERS__
</nav>
<p class="side-label">Playlists</p>
<div class="pl-list">__PLAYLIST_BUTTONS__</div>
<div class="pl-new"><input id="newPlName" type="text" maxlength="60" placeholder="New playlist name"><button id="createPlBtn" type="button">+ Create</button></div>
<button id="trashBtn" class="trash-btn" type="button" title="Trash — deleted clips land here first (auto-deleted after 30 days)">Trash <span id="trashCount">__TRASHCOUNT__</span></button>
<div class="side-stats">
<div class="sstat"><span>Clips</span><b>__TOTAL__</b></div>
<div class="sstat"><span>Footage</span><b>__RUNTIME__</b></div>
<div class="sstat"><span>On disk</span><b>__SIZE__</b></div>
<div class="sstat"><span>Free space</span><b id="freeSpace">__FREE__</b></div>
<p class="side-games">__GAMES__</p>
</div>
<p class="side-foot-credit"><a href="https://github.com/ParaNyx" target="_blank" rel="noopener">Made by ParaNyx</a><br>Clip Vault v__VERSION__</p>
</aside>
<main class="content">
<div class="mainbar">
<button id="sidebarToggle" class="icon-btn" type="button" title="Toggle sidebar">☰</button>
<input id="search" type="search" placeholder="Search descriptions, filenames, dates…  ( / )">
<select id="sort" title="Sort within each game">
<option value="grouped" selected>Grouped by day · newest first</option><option value="new">Flat · Newest first</option>
<option value="old">Flat · Oldest first</option><option value="long">Longest first</option><option value="name">Name A–Z</option>
</select>
<span id="viscount"></span>
</div>
<p id="noresults">No clips match that search.</p>
__SECTIONS__
<footer>Posters are a representative frame chosen from each clip. Raw masters are untouched — playback uses the original files.</footer>
</main>
</div></div>
<div id="activityPill" class="activity-pill" hidden><span class="spin"></span><span id="activityText">Sorting…</span><span id="activityPct"></span></div>
<div id="updatePill" class="activity-pill" hidden><div class="update-row"><span id="updateText"></span><button id="updateInstallBtn" type="button" class="update-install">Install update</button><a id="updateLink" class="update-link" href="#" target="_blank" rel="noopener">Release page</a><button id="updateClose" type="button" class="update-close" title="Dismiss">✕</button></div><button id="updateNotesToggle" type="button" hidden>What's new ▸</button><div id="updateNotes" hidden></div></div>
<div id="toast"></div>
<div id="confirmModal"><div class="cm-box"><p id="confirmMsg"></p><div class="cm-btns"><button id="confirmNo" type="button">Cancel</button><button id="confirmYes" type="button" class="danger">Confirm</button></div></div></div>
<div id="lightbox" role="dialog" aria-modal="true">
 <div class="lb-inner">
  <div class="lb-stage">
   <button id="lbclose" title="Close (Esc)">✕</button>
   <video id="lbvideo" controls playsinline preload="metadata"></video>
    <img id="trimSavingStill" alt="" hidden>
    <div id="trimSavingLabel" hidden>Saving trimmed copy…</div>
   <div id="lbfallback"><p>This browser can't play this file's codec directly (common for 4K HEVC montages in some browsers).</p>
   <p><a id="lbfilelink" href="#">Open / download the original file instead</a></p></div>
   <button class="lb-nav" id="lbprev" title="Previous (←)">‹</button>
   <button class="lb-nav" id="lbnext" title="Next (→)">›</button>
  </div>
  <div class="lb-meta"><h3 id="lbtitle"></h3><p id="lbmeta"></p><p id="lbdesc"></p><div id="lbPlaylists" class="lb-playlists"></div><div id="lbShareBox" class="lb-share" hidden></div>
   <div class="lb-actions" id="lbActions"><button id="lbsendreview" type="button">Send to review</button><button id="lbFav" type="button">☆ Favorite</button><button id="lbShare" type="button">Share</button><button id="lbTrim" type="button">Trim video</button><button id="lbdelete" type="button" class="danger">Delete</button><button id="lbrestore" type="button">Restore from trash</button><button id="lbpurge" type="button" class="danger">Delete forever</button></div>
   <div id="lbTrimPanel" class="lb-trim" hidden>
    <div class="trim-head"><span id="trimRangeLabel">Click the timeline to set the start</span><span id="trimCoarse" class="trim-coarse" hidden></span></div>
    <div class="trim-row"><button id="trimPlay" type="button" title="Play / pause preview">▶</button>
     <div id="trimTimeline" class="trim-timeline" tabindex="0" role="slider" aria-label="Trim timeline: click to set start and end, drag handles to adjust, drag the white playhead to scrub">
      <div id="trimRange" class="trim-range"></div>
      <div id="trimPlayhead" class="trim-playhead"></div>
      <div id="trimStartHandle" class="trim-handle" hidden></div>
      <div id="trimEndHandle" class="trim-handle" hidden></div>
     </div>
    </div>
    <p class="trim-hint">Click the timeline to set the start, click again for the end. Drag a handle to fine-tune, or drag the white playhead to scrub the preview. Cuts snap to keyframes and the label shows the snapped range; the preview loops your selection.</p>
    <div class="trim-actions">
     <div class="trim-playlist-row">
      <label class="trim-trash"><input type="checkbox" id="trimTrashOriginal"> Move original to trash after saving</label>
      <div id="trimPlaylistChips" class="trim-playlist-chips"></div>
      <span class="trim-playlist-new"><input id="trimNewPlaylistName" type="text" maxlength="60" placeholder="New playlist name" hidden><button id="trimCreatePlaylistBtn" type="button">+ New playlist</button></span>
     </div>
     <button id="trimSave" type="button">Save copy</button><button id="trimBack" type="button">Back</button></div>
   </div>
  </div>
 </div>
</div>
<script>
let game='All', q='', sortMode='grouped';
const cards=[...document.querySelectorAll('.card')];
const sections=[...document.querySelectorAll('section')];
const viscount=document.getElementById('viscount');
const toastEl=document.getElementById('toast');
let toastTimer=null;
function showToast(msg,isErr,durationMs){
  toastEl.textContent=msg;
  toastEl.classList.toggle('err', !!isErr);
  toastEl.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer=setTimeout(()=>toastEl.classList.remove('show'), durationMs||(isErr?7000:4500));
}
function visibleCards(){return cards.filter(c=>c.style.display!=='none');}
function highlight(el,query){
  if(!query) return;
  const walk=(node)=>{
    [...node.childNodes].forEach(ch=>{
      if(ch.nodeType===3){
        const t=ch.textContent; const i=t.toLowerCase().indexOf(query);
        if(i>=0){ const frag=document.createDocumentFragment();
          frag.appendChild(document.createTextNode(t.slice(0,i)));
          const mk=document.createElement('mark'); mk.textContent=t.slice(i,i+query.length); frag.appendChild(mk);
          frag.appendChild(document.createTextNode(t.slice(i+query.length)));
          ch.replaceWith(frag); }
      } else if(ch.nodeType===1 && ch.tagName!=='MARK'){ walk(ch); }
    });
  };
  walk(el);
}
function apply(){
  let n=0;
  cards.forEach(c=>{
    c.querySelectorAll('mark').forEach(m=>m.replaceWith(m.textContent));
    let okG;
    if(game==='All') okG=true;
    else if(game==='Favorites') okG=c.dataset.fav==='1';
    else if(game==='Uploaded') okG=c.dataset.uploaded==='1';
    else if(game==='trimmed') okG=c.dataset.trimmed==='1';
    else if(game.startsWith('Playlist:')) okG=(c.dataset.playlists||'').split(',').includes(game.slice(9));
    else okG=c.dataset.game===game;
    const okQ = !q || c.dataset.search.includes(q);
    const show = okG && okQ;
    c.style.display = show ? '' : 'none';
    if(show){ n++; if(q){ highlight(c.querySelector('.desc'),q); highlight(c.querySelector('.file'),q); } }
  });
  let placeholderShown=false;
  sections.forEach(s=>{
    const note=s.querySelector('.empty-note');
    if(note){
      const showNote = (game==='All' || game==='Review') && !q;
      s.style.display = showNote ? '' : 'none';
      if(showNote) placeholderShown=true;
      return;
    }
    const vis=[...s.querySelectorAll('.card')].some(c=>c.style.display!=='none');
    s.style.display = vis ? '' : 'none';
  });
  const groupedView = sortMode==='grouped' && !q && (game==='All' || !(game==='Favorites'||game==='Uploaded'||game==='trimmed'||game==='Review'||game==='Trash'||game.startsWith('Playlist:')));
  document.querySelectorAll('.day-head').forEach(h=>{ h.style.display = groupedView ? '' : 'none'; });
  viscount.textContent = 'Showing '+n+' of '+cards.length;
  const noresultsEl=document.getElementById('noresults');
  noresultsEl.textContent = (game==='trimmed' && !n) ? 'No trimmed copies yet. Trim a clip and the saved copy will appear here.' : 'No clips match that search.';
  noresultsEl.style.display = (n || placeholderShown) ? 'none' : 'block';
}
document.querySelectorAll('.fbtn').forEach(b=>b.addEventListener('click',()=>{
  document.querySelectorAll('.fbtn').forEach(x=>x.classList.remove('active'));
  b.classList.add('active'); game=b.dataset.filter; apply();
  if(game!=='All') markCategorySeen(game);
}));
const searchEl=document.getElementById('search');
searchEl.addEventListener('input',e=>{q=e.target.value.toLowerCase().trim(); apply();});
const mainbarEl=document.querySelector('.mainbar');
function syncMainbar(){ if(mainbarEl) mainbarEl.classList.toggle('scrolled', window.scrollY>8); }
window.addEventListener('scroll',syncMainbar,{passive:true});
syncMainbar();
document.getElementById('sort').addEventListener('change',e=>{
  const mode=e.target.value; sortMode=mode;
  sections.forEach(s=>{
    const grids=[...s.querySelectorAll('.grid')];
    if(!grids.length) return;
    const allCards=grids.flatMap(g=>[...g.querySelectorAll('.card')]);
    if(mode==='grouped'){
      if(s.dataset.section==='Review' || s.dataset.section==='Trash') return;
      grids.forEach(g=>{ g.style.display=''; });
      const byDay=new Map();
      allCards.forEach(c=>{
        const d=new Date(+c.dataset.epoch*1000);
        const k=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
        if(!byDay.has(k)) byDay.set(k,[]);
        byDay.get(k).push(c);
      });
      const gridByDay={};
      grids.forEach(g=>{ if(g.dataset.day) gridByDay[g.dataset.day]=g; });
      [...byDay.keys()].sort().reverse().forEach(day=>{
        const grid=gridByDay[day]||grids[0];
        byDay.get(day).sort((a,b)=>(+b.dataset.epoch)-(+a.dataset.epoch)).forEach(it=>grid.appendChild(it));
      });
    } else {
      const key=c=>{
        if(mode==='old') return +c.dataset.epoch;
        if(mode==='long') return -(+c.dataset.duration);
        if(mode==='name') return c.dataset.name;
        return -(+c.dataset.epoch);
      };
      allCards.sort((a,b)=>{ const ka=key(a),kb=key(b); return ka<kb?-1:ka>kb?1:0; });
      allCards.forEach(it=>grids[0].appendChild(it));
      grids.forEach((g,idx)=>{ g.style.display = idx===0 ? '' : 'none'; });
    }
  });
  apply();
});
const io=new IntersectionObserver(es=>es.forEach(e=>{if(e.isIntersecting){e.target.classList.add('in'); io.unobserve(e.target);}}),{threshold:.05});
cards.forEach(c=>io.observe(c));
apply();
// ---- new-clip highlighting: category glows until viewed ----
const SESSION_TOKEN="__CLIPVAULT_SESSION_TOKEN__";
const LAST_SORT_TS=__LASTSORT__;
const LAST_SORT_LABEL=__LASTSORTLABEL__;
const PLAYLISTS_DATA=__PLAYLISTDATA__;
let seenNew=new Set();
try{ seenNew=new Set(JSON.parse(localStorage.getItem('clipvault.seen.'+LAST_SORT_TS)||'[]')); }catch(e){}
function saveSeenNew(){ try{ localStorage.setItem('clipvault.seen.'+LAST_SORT_TS, JSON.stringify([...seenNew])); }catch(e){} }
// Trimmed is a virtual pseudo-category overlapping the game categories:
// its seen-set is separate so landing on Trimmed clears only the
// Trimmed glow - the copy's game category keeps glowing (and its NEW
// badge stays) until that game is visited.
let seenTrimmedNew=new Set();
try{ seenTrimmedNew=new Set(JSON.parse(localStorage.getItem('clipvault.seen.trimmed.'+LAST_SORT_TS)||'[]')); }catch(e){}
function saveSeenTrimmedNew(){ try{ localStorage.setItem('clipvault.seen.trimmed.'+LAST_SORT_TS, JSON.stringify([...seenTrimmedNew])); }catch(e){} }
function markTrimmedSeen(){
  let changed=false;
  cards.forEach(c=>{
    if(c.dataset.trimmed==='1' && c.dataset.new==='1' && !seenTrimmedNew.has(+c.dataset.id)){ seenTrimmedNew.add(+c.dataset.id); changed=true; }
  });
  if(changed) saveSeenTrimmedNew();
}
function pruneSeenNewCards(){
  cards.forEach(c=>{
    if(c.dataset.new==='1' && seenNew.has(+c.dataset.id)){
      c.dataset.new='0'; c.classList.remove('newclip');
      const b=c.querySelector('.newbadge'); if(b) b.remove();
    }
  });
}
function updateCategoryGlows(){
  sections.forEach(s=>{
    const cat=s.dataset.section;
    const has=[...s.querySelectorAll('.card')].some(c=>c.dataset.new==='1' && !seenNew.has(+c.dataset.id));
    s.classList.toggle('cat-new', has);
    const nc=s.querySelector('.newcount'); if(nc) nc.style.display=has?'':'none';
    document.querySelectorAll('.fbtn').forEach(b=>{ if(b.dataset.filter===cat) b.classList.toggle('has-new', has); });
  });
  const trimmedBtn=document.querySelector('.fbtn[data-filter="trimmed"]');
  if(trimmedBtn){
    const hasTrimmed=cards.some(c=>c.dataset.trimmed==='1' && c.dataset.new==='1' && !seenTrimmedNew.has(+c.dataset.id) && !seenNew.has(+c.dataset.id));
    trimmedBtn.classList.toggle('has-new', hasTrimmed);
  }
}
function markCategorySeen(cat){
  if(!cat || !LAST_SORT_TS) return;
  if(cat==='trimmed'){ markTrimmedSeen(); updateCategoryGlows(); return; }
  let changed=false;
  cards.forEach(c=>{
    if(c.dataset.game===cat && c.dataset.new==='1' && !seenNew.has(+c.dataset.id)){ seenNew.add(+c.dataset.id); changed=true; }
  });
  if(changed) saveSeenNew();
  updateCategoryGlows();
}
pruneSeenNewCards();
updateCategoryGlows();
try{
  const nUnseen=cards.filter(c=>c.dataset.new==='1' && !seenNew.has(+c.dataset.id)).length;
  if(nUnseen && LAST_SORT_TS && !sessionStorage.getItem('ls-'+LAST_SORT_TS)){
    sessionStorage.setItem('ls-'+LAST_SORT_TS,'1');
    showToast((LAST_SORT_LABEL?LAST_SORT_LABEL+': ':'')+nUnseen+' new clip(s) — their categories are glowing until you open them.');
  }
}catch(e){}
// ---- trim landing: consume cv_land_filter on load (never land on All after a save) ----
// Trim landing takes precedence over generic view preservation.
let trimLandingApplied=false;
function applyLandingFilter(filterValue){
  const btn=[...document.querySelectorAll('.fbtn')].find(b=>b.dataset.filter===filterValue);
  if(btn){ btn.click(); window.scrollTo(0,0); return true; }
  return false;
}
try{
  const landIntent=sessionStorage.getItem('cv_land_filter');
  if(landIntent){
    trimLandingApplied=true;
    sessionStorage.removeItem('cv_land_filter');
    sessionStorage.removeItem('cv_preserve_view');
    if(landIntent.startsWith('playlist:')){
      const pid=landIntent.slice('playlist:'.length);
      if(!applyLandingFilter('Playlist:'+pid)) applyLandingFilter('trimmed');
    } else if(landIntent==='trimmed'){
      applyLandingFilter('trimmed');
    }
    window.scrollTo(0,0);
  }
}catch(e){}
// ---- review submissions ----
function downloadDecisions(payload){
  const list=Array.isArray(payload)?payload:[payload];
  const blob=new Blob([JSON.stringify({decisions:list},null,2)],{type:'application/json'});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='review-decisions.json';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(()=>URL.revokeObjectURL(a.href),4000);
}
let actionBusy=false;
async function submitReview(payload, btn, doneLabel, alreadyBusy, viewOpts){
  if(actionBusy && !alreadyBusy) return;
  actionBusy=true;
  const payloads=Array.isArray(payload)?payload:[payload];
  const isHttp = location.protocol.startsWith('http');
  if(!isHttp){
    downloadDecisions(payloads);
    actionBusy=false;
    showToast('Saved review-decisions.json to your Downloads — apply it with: python <repo>\\\\tools\\\\apply_review.py --file %USERPROFILE%\\\\Downloads\\\\review-decisions.json');
    return;
  }
  let old=null;
  try{
    if(btn){ old=btn.textContent; btn.disabled=true; btn.textContent='Working…'; }
    const r=await fetch('/api/review',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:JSON.stringify({decisions:payloads})});
    const j=await r.json().catch(()=>({ok:false,error:'bad response (HTTP '+r.status+')'}));
    if(!r.ok || !j.ok) throw new Error((j.results&&j.results.find(x=>!x.ok)&&j.results.find(x=>!x.ok).message)||j.error||('HTTP '+r.status));
    showToast(doneLabel+' — reloading…');
    const reopenLb=(viewOpts && typeof viewOpts.reopenLb==='boolean') ? viewOpts.reopenLb : defaultReopenLbFor(payloads);
    setTimeout(()=>reloadPreservingView(reopenLb),400);
  }catch(err){
    actionBusy=false; showToast('Could not apply: '+err.message, true);
    if(btn){ btn.disabled=false; if(old!==null) btn.textContent=old; }
  }
}
function slugOk(s){ return /^[a-z0-9]+(-[a-z0-9]+)*$/.test(s); }
cards.forEach(card=>{
  const panel=card.querySelector('.review-panel');
  if(!panel) return;
  const gSel=panel.querySelector('.rp-game'), mofRow=panel.querySelector('.rp-montageof'), mofSel=panel.querySelector('.rp-mof');
  const ngRow=panel.querySelector('.rp-newgamerow');
  gSel.addEventListener('change',()=>{ mofRow.hidden = gSel.value!=='Montages'; if(ngRow) ngRow.hidden = gSel.value!=='__new__'; });
  panel.querySelector('.rp-apply').addEventListener('click',e=>{
    e.stopPropagation();
    const slug=panel.querySelector('.rp-slug').value.trim().toLowerCase();
    const desc=panel.querySelector('.rp-desc').value.trim();
    if(!gSel.value){ showToast('Pick a game first.',true); return; }
    let gameVal=gSel.value;
    if(gameVal==='__new__'){
      gameVal=(panel.querySelector('.rp-newgame').value||'').trim().replace(/\\s+/g,' ');
      if(gameVal.length<2){ showToast('Type a name for the new category.',true); return; }
    }
    if(!slugOk(slug)){ showToast('Slug must be lowercase hyphenated words, e.g. lambo-drive-to-wreck.',true); return; }
    if(desc.length<20){ showToast('Description needs at least 20 characters.',true); return; }
    submitReview({action:'apply', id:+card.dataset.id, game:gameVal,
      montage_of: gSel.value==='Montages' ? mofSel.value : null,
      slug, description:desc, poster_pct:+panel.querySelector('.rp-poster').value},
      e.currentTarget, 'Sorted');
  });
  panel.querySelector('.rp-keep').addEventListener('click',e=>{
    e.stopPropagation();
    const slug=panel.querySelector('.rp-slug').value.trim().toLowerCase();
    if(slug && !slugOk(slug)){ showToast('Slug must be lowercase hyphenated words.',true); return; }
    submitReview({action:'keep', id:+card.dataset.id, slug,
      description:panel.querySelector('.rp-desc').value.trim(),
      poster_pct:+panel.querySelector('.rp-poster').value},
      e.currentTarget, 'Notes saved');
  });
});
// ---- delete / trash helpers ----
function armConfirm(btn, armedText){
  if(btn.dataset.armed){
    clearTimeout(+btn.dataset.armed); delete btn.dataset.armed;
    btn.classList.remove('armed'); btn.textContent=btn.dataset.orig||btn.textContent;
    return true;
  }
  btn.dataset.orig=btn.textContent; btn.textContent=armedText; btn.classList.add('armed');
  btn.dataset.armed=setTimeout(()=>{ btn.textContent=btn.dataset.orig; btn.classList.remove('armed'); delete btn.dataset.armed; },4000);
  return false;
}
function animateToTrash(card, done){
  const trashBtn=document.getElementById('trashBtn');
  if(!card || !trashBtn || window.matchMedia('(prefers-reduced-motion: reduce)').matches){ if(done) done(); return; }
  const r=card.getBoundingClientRect(), tr=trashBtn.getBoundingClientRect();
  card.style.setProperty('--tx', ((tr.left+tr.width/2)-(r.left+r.width/2))+'px');
  card.style.setProperty('--ty', ((tr.top+tr.height/2)-(r.top+r.height/2))+'px');
  card.classList.add('trashing');
  trashBtn.classList.add('lid-open','bump');
  setTimeout(()=>{ trashBtn.classList.remove('lid-open','bump'); if(done) done(); },800);
}
let confirmResolve=null;
function confirmModal(msg, yesLabel){
  return new Promise(res=>{
    confirmResolve=res;
    document.getElementById('confirmMsg').textContent=msg;
    document.getElementById('confirmYes').textContent=yesLabel||'Confirm';
    document.getElementById('confirmModal').classList.add('open');
  });
}
function closeConfirm(v){
  document.getElementById('confirmModal').classList.remove('open');
  if(confirmResolve){ const r=confirmResolve; confirmResolve=null; r(v); }
}
document.getElementById('confirmYes').addEventListener('click',()=>closeConfirm(true));
document.getElementById('confirmNo').addEventListener('click',()=>closeConfirm(false));
document.getElementById('confirmModal').addEventListener('click',e=>{ if(e.target.id==='confirmModal') closeConfirm(false); });
// per-card delete (move to trash) + trash panel actions
cards.forEach(card=>{
  const del=card.querySelector('.delbtn');
  if(del) del.addEventListener('click',e=>{
    e.stopPropagation();
    if(actionBusy){ showToast('Please wait for the current action to finish…'); return; }
    if(!armConfirm(del,'Confirm?')) return;
    actionBusy=true;
    animateToTrash(card, ()=>submitReview({action:'delete', id:+card.dataset.id}, del, 'Moved to trash', true));
  });
  const tpanel=card.querySelector('.trash-panel');
  if(!tpanel) return;
  tpanel.addEventListener('click',e=>e.stopPropagation());
  const chk=tpanel.querySelector('.trash-check');
  if(chk) chk.addEventListener('change',updateTrashBar);
  tpanel.querySelector('.tr-restore').addEventListener('click',e=>{
    e.stopPropagation();
    submitReview({action:'restore', id:+card.dataset.id}, e.currentTarget, 'Restored');
  });
  tpanel.querySelector('.tr-purge').addEventListener('click',async e=>{
    e.stopPropagation();
    const btn=e.currentTarget;
    const ok=await confirmModal('Permanently delete "'+card.dataset.title+'"? This cannot be undone.','Delete forever');
    if(ok) submitReview({action:'purge', id:+card.dataset.id}, btn, 'Deleted forever');
  });
});
function selectedTrashIds(){
  return [...document.querySelectorAll('.trash-check:checked')].map(ch=>+ch.closest('.card').dataset.id);
}
function updateTrashBar(){
  const ids=selectedTrashIds();
  const lbl=document.getElementById('trashSelCount');
  if(lbl) lbl.textContent=ids.length+' selected';
  const r=document.getElementById('trashRestoreSel'), d=document.getElementById('trashDeleteSel');
  if(r) r.disabled=!ids.length;
  if(d) d.disabled=!ids.length;
}
const trashRestoreSel=document.getElementById('trashRestoreSel');
if(trashRestoreSel) trashRestoreSel.addEventListener('click',e=>{
  const ids=selectedTrashIds(); if(!ids.length) return;
  submitReview(ids.map(id=>({action:'restore',id})), e.currentTarget, 'Restored '+ids.length+' clip(s)');
});
const trashDeleteSel=document.getElementById('trashDeleteSel');
if(trashDeleteSel) trashDeleteSel.addEventListener('click',async e=>{
  const btn=e.currentTarget;
  const ids=selectedTrashIds(); if(!ids.length) return;
  const ok=await confirmModal('Permanently delete '+ids.length+' selected clip(s)? This cannot be undone.','Delete selected');
  if(ok) submitReview(ids.map(id=>({action:'purge',id})), btn, 'Deleted');
});
const trashEmpty=document.getElementById('trashEmpty');
if(trashEmpty) trashEmpty.addEventListener('click',async e=>{
  const btn=e.currentTarget;
  const n=document.querySelectorAll('.card[data-game="Trash"]').length;
  if(!n) return;
  const ok=await confirmModal('Empty the trash? '+n+' clip(s) will be permanently deleted. This cannot be undone.','Empty trash');
  if(ok) submitReview([{action:'purge_all'}], btn, 'Trash emptied');
});
const trashBtn=document.getElementById('trashBtn');
if(trashBtn) trashBtn.addEventListener('click',()=>{
  const fb=document.querySelector('[data-filter="Trash"]');
  if(fb){ fb.click(); const s=document.querySelector('[data-section="Trash"]'); if(s) s.scrollIntoView({behavior:'smooth'}); }
  else showToast('Trash is empty.');
});
// ---- sidebar toggle / disk space / favorites / playlists / colors ----
const layoutEl=document.querySelector('.layout');
function setSidebarCollapsed(collapsed){
  layoutEl.classList.toggle('collapsed', collapsed);
  try{ localStorage.setItem('clipvault.sidebar', collapsed?'1':'0'); }catch(e){}
}
try{ if(localStorage.getItem('clipvault.sidebar')==='1') layoutEl.classList.add('collapsed'); }catch(e){}
document.getElementById('sidebarToggle')?.addEventListener('click',()=>setSidebarCollapsed(!layoutEl.classList.contains('collapsed')));
document.getElementById('sidebarHide')?.addEventListener('click',()=>setSidebarCollapsed(true));
async function refreshDiskFree(){
  if(!location.protocol.startsWith('http')) return;
  try{
    const r=await fetch('/api/disk-status',{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
    const el=document.getElementById('freeSpace');
    if(el && j.free_gb) el.textContent=j.free_gb;
  }catch(e){}
}
refreshDiskFree();
cards.forEach(card=>{
  const fb=card.querySelector('.favbtn');
  if(fb) fb.addEventListener('click',e=>{
    e.stopPropagation();
    submitReview({action:'favorite_toggle', id:+card.dataset.id}, fb, 'Favorite updated', false, {reopenLb:false});
  });
});
document.querySelectorAll('.game-color').forEach(inp=>inp.addEventListener('change',e=>{
  submitReview({action:'set_game_color', game:e.target.dataset.game, color:e.target.value}, e.target, 'Color saved');
}));
document.querySelectorAll('.pl-color').forEach(inp=>inp.addEventListener('change',e=>{
  submitReview({action:'set_playlist_color', playlist_id:e.target.dataset.playlist, color:e.target.value}, e.target, 'Color saved');
}));
document.querySelectorAll('.pl-del').forEach(btn=>btn.addEventListener('click',async e=>{
  const b=e.currentTarget;
  const ok=await confirmModal('Delete playlist "'+b.dataset.name+'"? The clips themselves stay in the library.','Delete playlist');
  if(ok) submitReview({action:'playlist_delete', playlist_id:b.dataset.playlist}, b, 'Playlist deleted');
}));
const createPlBtn=document.getElementById('createPlBtn'), newPlName=document.getElementById('newPlName');
function createPlaylist(){
  const name=(newPlName.value||'').trim();
  if(!name){ showToast('Type a playlist name first.',true); return; }
  submitReview({action:'playlist_create', name}, createPlBtn, 'Playlist created');
}
createPlBtn?.addEventListener('click',createPlaylist);
newPlName?.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault(); createPlaylist(); } });
// ---- drag-to-reorder categories / playlists (sidebar) ----
let dragEl=null;
document.querySelectorAll('[data-drag-type]').forEach(row=>{
  row.addEventListener('dragstart',e=>{
    dragEl=row; row.classList.add('dragging');
    e.dataTransfer.effectAllowed='move';
    try{ e.dataTransfer.setData('text/plain', row.dataset.dragKey); }catch(err){}
  });
  row.addEventListener('dragend',()=>{
    row.classList.remove('dragging');
    document.querySelectorAll('.drag-before,.drag-after').forEach(x=>x.classList.remove('drag-before','drag-after'));
    dragEl=null;
  });
  row.addEventListener('dragover',e=>{
    if(!dragEl||dragEl===row||dragEl.dataset.dragType!==row.dataset.dragType) return;
    e.preventDefault(); e.dataTransfer.dropEffect='move';
    const rect=row.getBoundingClientRect();
    const before=(e.clientY-rect.top)<rect.height/2;
    row.classList.toggle('drag-before',before);
    row.classList.toggle('drag-after',!before);
  });
  row.addEventListener('dragleave',()=>row.classList.remove('drag-before','drag-after'));
  row.addEventListener('drop',e=>{
    e.preventDefault(); row.classList.remove('drag-before','drag-after');
    if(!dragEl||dragEl===row) return;
    const parent=row.parentElement;
    const rect=row.getBoundingClientRect();
    const before=(e.clientY-rect.top)<rect.height/2;
    parent.insertBefore(dragEl, before?row:row.nextSibling);
    const type=dragEl.dataset.dragType;
    const order=[...parent.querySelectorAll(':scope > [data-drag-type="'+type+'"]')].map(r=>r.dataset.dragKey);
    const btn=dragEl.querySelector('button');
    if(type==='game') submitReview({action:'set_game_order', order}, btn, 'Category order saved');
    else submitReview({action:'set_playlist_order', order}, btn, 'Playlist order saved');
    dragEl=null;
  });
});
// ---- sort inbox (server-triggered worker) + global progress ----
const sortBtn=document.getElementById('sortBtn');
const topbar=document.getElementById('topbar'), topfill=document.getElementById('topfill');
const pill=document.getElementById('activityPill'), activityText=document.getElementById('activityText'), activityPct=document.getElementById('activityPct');
let sortPoll=null;
function elapsedStr(startedAt){
  try{
    const s=Math.max(0,Math.round((Date.now()-new Date(startedAt).getTime())/1000));
    return Math.floor(s/60)+':'+String(s%60).padStart(2,'0');
  }catch(e){ return ''; }
}
function setSortUI(active, pct, phase, startedAt){
  topbar.classList.toggle('show', !!active);
  topfill.style.width=((pct||0)+'%');
  pill.hidden=!active;
  if(active){
    activityText.textContent=phase||'Sorting inbox…';
    activityPct.textContent=(pct||0)+'%'+(startedAt?(' · '+elapsedStr(startedAt)):'');
    sortBtn.disabled=true;
  }
}
function stopSortPolling(){ if(sortPoll){ clearInterval(sortPoll); sortPoll=null; } }
function reloadFresh(){ location.href = location.pathname + '?t=' + Date.now(); }
// ---- view preservation: a reload must not dump the user on All ----
// Stash the active filter (raw fbtn value: a game, 'trimmed',
// 'Favorites', 'Uploaded', 'Review', 'Trash', 'Playlist:<id>' or
// 'All') plus scroll, and the open lightbox clip id when reopenLb.
// Consumed at the end of the script on load (see restore block);
// a stale/gone filter simply leaves the default All view.
function preserveViewIntent(reopenLb){
  try{
    let lbId=null;
    if(reopenLb){
      const lbEl=document.getElementById('lightbox');
      if(lbEl && lbEl.classList.contains('open') && current) lbId=current.dataset.id;
    }
    sessionStorage.setItem('cv_preserve_view', JSON.stringify({filter:game||'All', lb:lbId, scroll:window.scrollY||0}));
  }catch(e){}
}
function reloadPreservingView(reopenLb){
  preserveViewIntent(reopenLb);
  reloadFresh();
}
function defaultReopenLbFor(payloads){
  try{ return (payloads||[]).some(p=>!!p && (p.action==='favorite_toggle'||p.action==='playlist_add'||p.action==='playlist_remove')); }catch(e){ return false; }
}
async function pollSortJob(jobId){
  stopSortPolling();
  const tick=async()=>{
    try{
      const r=await fetch('/api/sort-status?job='+encodeURIComponent(jobId),{headers:{'X-ClipVault-Token':SESSION_TOKEN}});
      const sj=await r.json();
      if(sj.status==='running'){
        setSortUI(true, sj.progress||0, sj.phase, sj.started_at);
      } else if(sj.status==='done'){
        stopSortPolling(); setSortUI(true, 100, 'Done', sj.started_at);
        const isRedescribe = String(jobId).startsWith('rjob');
        showToast(isRedescribe?'Redescribe finished — reloading…':'Sorting finished — reloading…', false, isRedescribe?8000:undefined);
        setTimeout(()=>reloadPreservingView(true), isRedescribe?4000:700);
      } else if(sj.status==='failed'){
        stopSortPolling(); setSortUI(false, 0, '');
        sortBtn.disabled=false; refreshInboxLabel();
        const _rb=document.getElementById('redescribeBtn'); if(_rb) _rb.disabled=false;
        showToast('Job failed (exit '+sj.exit_code+'). Log: tools/runs/website-sort-*.log or website-redescribe-*.log.', true);
      }
    }catch(e){ /* keep polling */ }
  };
  tick(); sortPoll=setInterval(tick,2000);
}
async function refreshInboxLabel(){
  if(!location.protocol.startsWith('http')){ sortBtn.textContent='⇓ Sort inbox (via Clip Vault shortcut)'; return; }
  try{
    const r=await fetch('/api/inbox-status',{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
    const n=(j.ready||[]).length, w=(j.writing||[]).length;
    sortBtn.textContent = !j.opencode_available ? ('\u21d3 Sort inbox (needs OpenCode)') : (n ? ('\u21d3 Sort inbox ('+n+' new)') : (w ? '\u21d3 Inbox: recording\u2026' : '\u21d3 Sort inbox'));
    sortBtn.title = j.sorter_model ? ('Sort using '+j.sorter_model) : 'Sort using your OpenCode default model (vision-capable model required)';
  }catch(e){ /* keep default label */ }
}
refreshInboxLabel();
async function resumeSortIndicator(){
  if(!location.protocol.startsWith('http')) return;
  try{
    const r=await fetch('/api/current-job',{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
    if(j.job && j.job.status==='running') pollSortJob(j.job.job_id);
  }catch(e){}
}
resumeSortIndicator();
async function resumeShareIndicator(){
  if(!location.protocol.startsWith('http')) return;
  try{
    const r=await fetch('/api/current-share',{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
    if(j.job && j.job.status==='running' && j.job.clip_id) pollShare(j.job.clip_id);
  }catch(e){}
}
setTimeout(resumeShareIndicator, 0);
async function checkForUpdates(force,announced){
  if(!location.protocol.startsWith('http')){
    if(announced) showToast('Open this page via the Clip Vault desktop shortcut (local server) to check for updates.', true);
    return null;
  }
  try{
    const r=await fetch('/api/update-status'+(force?'?force=1':''),{headers:{'X-ClipVault-Token':SESSION_TOKEN}});
    const j=await r.json();
    if(!j.ok) throw new Error(j.error||'check failed');
    if(j.update_available){ showUpdatePill(j); if(announced) showToast('ClipVault v'+j.latest_version+' is available - see the pill bottom-right.'); }
    else { document.getElementById('updatePill').hidden=true; if(announced) showToast('ClipVault is up to date (v'+j.current_version+').'); }
    return j;
  }catch(e){ if(announced) showToast('Update check failed: '+e.message, true); return null; }
}
let lastUpdate=null;
function showUpdatePill(j){
  if(!j.update_available || !j.latest_version || j.current_version===j.latest_version){
    document.getElementById('updatePill').hidden=true;
    return;
  }
  lastUpdate=j;
  const link=document.getElementById('updateLink');
  document.getElementById('updateText').textContent='Update available: v'+j.latest_version+' (you have v'+j.current_version+')';
  link.href=j.release_url||'#';
  const nToggle=document.getElementById('updateNotesToggle'), nBox=document.getElementById('updateNotes');
  const groups=(Array.isArray(j.whats_new_groups)?j.whats_new_groups:[]).filter(g=>g&&g.version&&g.notes);
  nBox.replaceChildren();
  if(groups.length>1){
    for(const g of groups){
      const wrap=document.createElement('div'); wrap.className='update-group';
      const title=document.createElement('div'); title.className='update-group-title'; title.textContent='v'+g.version;
      const notes=document.createElement('div'); notes.className='update-group-notes'; notes.textContent=g.notes;
      wrap.append(title,notes); nBox.appendChild(wrap);
    }
    if(!nBox.childNodes.length) nBox.textContent=j.whats_new||'';
  } else {
    nBox.textContent=j.whats_new||(groups[0]?groups[0].notes:'');
  }
  nToggle.hidden=!(j.whats_new||groups.length);
  nBox.hidden=true;
  nToggle.textContent="What's new ▸";
  document.getElementById('updatePill').hidden=false;
}
function pollForServerRestart(){
  let tries=0;
  const t=setInterval(async()=>{
    tries++;
    try{ const r=await fetch('/api/update-status'); if(r.ok){ clearInterval(t); try{ sessionStorage.setItem('cv_just_updated', lastUpdate ? lastUpdate.latest_version : '1'); }catch(e){} reloadPreservingView(false); } }catch(e){}
    if(tries>45){ clearInterval(t); showToast('Update started but the server did not come back within ~90 seconds. Check _update/update-apply.log, or relaunch via the Desktop shortcut.', true); }
  },2000);
}
document.getElementById('updateInstallBtn').addEventListener('click', async ()=>{
  if(!lastUpdate) return;
  if(!await confirmModal('Download and install ClipVault v'+lastUpdate.latest_version+'? The download is verified against the release checksum, then the server restarts itself. Your clips and library.json stay untouched.', 'Install update')) return;
  const btn=document.getElementById('updateInstallBtn');
  btn.disabled=true; btn.textContent='Installing\u2026';
  let started=false;
  try{
    const r=await fetch('/api/update/apply',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:'{}'});
    const j=await r.json().catch(()=>({}));
    if(!r.ok||!j.ok) throw new Error(j.error||('HTTP '+r.status));
    started=true;
    showToast('Update verified - installing and restarting\u2026');
  }catch(e){
    if(e instanceof TypeError){ started=true; showToast('Updater started - server restarting\u2026'); }
    else { showToast('Update failed: '+e.message, true); btn.disabled=false; btn.textContent='Install update'; }
  }
  if(started) pollForServerRestart();
});
document.getElementById('updateClose').addEventListener('click',()=>{ document.getElementById('updatePill').hidden=true; });
document.getElementById('updateNotesToggle').addEventListener('click',()=>{
  const nBox=document.getElementById('updateNotes'), nToggle=document.getElementById('updateNotesToggle');
  nBox.hidden=!nBox.hidden;
  nToggle.textContent=nBox.hidden?"What's new ▸":"What's new ▾";
});
const checkUpdateBtn=document.getElementById('checkUpdateBtn');
checkUpdateBtn.addEventListener('click', async ()=>{
  const old=checkUpdateBtn.textContent; checkUpdateBtn.disabled=true; checkUpdateBtn.textContent='Checking\u2026';
  await checkForUpdates(true,true);
  checkUpdateBtn.disabled=false; checkUpdateBtn.textContent=old;
});
let _justUpdated=false; try{ _justUpdated=!!sessionStorage.getItem('cv_just_updated'); sessionStorage.removeItem('cv_just_updated'); }catch(e){}
checkForUpdates(_justUpdated,false);
sortBtn.addEventListener('click', async ()=>{
  if(!location.protocol.startsWith('http')){
    showToast('Open this page via the Clip Vault desktop shortcut (local server) to sort from here — or run Sort-New-Clips.cmd in <repo>.', true);
    return;
  }
  try{
    const r=await fetch('/api/sort',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:'{}'});
    const j=await r.json().catch(()=>({ok:false,message:'bad response (HTTP '+r.status+')'}));
    if(!j.ok) throw new Error(j.message||j.error||('HTTP '+r.status));
    if(j.started){ showToast(j.message); pollSortJob(j.job_id); return; }
    if(j.running && j.job_id){ showToast(j.message); pollSortJob(j.job_id); return; }
    showToast(j.message); refreshInboxLabel();
  }catch(err){
    showToast('Could not start sorter: '+err.message, true);
  }
});
const redescribeBtn=document.getElementById('redescribeBtn');
redescribeBtn.addEventListener('click', async ()=>{
  if(!location.protocol.startsWith('http')){
    showToast('Open this page via the Clip Vault desktop shortcut (local server) to redescribe from here.', true);
    return;
  }
  if(!await confirmModal('Re-analyze all clips already in your library and update their descriptions, slugs and posters in place? Files, categories, favorites and playlists do not move or change. A backup of library.json is made first.', 'Redescribe library')) return;
  try{
    const r=await fetch('/api/redescribe',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:'{}'});
    const j=await r.json().catch(()=>({ok:false,message:'bad response (HTTP '+r.status+')'}));
    if(!r.ok || !j.ok) throw new Error(j.message||j.error||('HTTP '+r.status));
    if(j.started){ redescribeBtn.disabled=true; showToast(j.message); pollSortJob(j.job_id); return; }
    if(j.running && j.job_id){ pollSortJob(j.job_id); showToast(j.message); return; }
    showToast(j.message);
  }catch(err){
    redescribeBtn.disabled=false;
    showToast('Could not start redescribe: '+err.message, true);
  }
});
// ---- lightbox ----
const lb=document.getElementById('lightbox'), vid=document.getElementById('lbvideo'),
      fb=document.getElementById('lbfallback'), flink=document.getElementById('lbfilelink'),
      sendBtn=document.getElementById('lbsendreview'),
      lbDelete=document.getElementById('lbdelete'), lbRestore=document.getElementById('lbrestore'),
      lbPurge=document.getElementById('lbpurge'), lbFav=document.getElementById('lbFav'),
      lbShare=document.getElementById('lbShare'), lbShareBox=document.getElementById('lbShareBox'),
      lbTrimBtn=document.getElementById('lbTrim');
let current=null; let currentShares=[];
function mediaUrl(rel){ return location.protocol.startsWith('http') ? '/media/'+rel : '../CLIPS/'+rel; }
function renderShares(list){
  lbShareBox.innerHTML='';
  if(!list||!list.length){ lbShareBox.hidden=true; return; }
  const s=list[0];
  let safeUrl='';
  try{ const u=new URL(s.url); if(u.protocol==='https:') safeUrl=u.href; }catch(e){}
  if(!safeUrl){ lbShareBox.hidden=true; return; }
  lbShareBox.hidden=false;
  const a=document.createElement('a'); a.href=safeUrl; a.target='_blank'; a.rel='noopener'; a.textContent=safeUrl;
  const cp=document.createElement('button'); cp.type='button'; cp.className='chipbtn'; cp.textContent='Copy link';
  cp.addEventListener('click',async()=>{ try{ await navigator.clipboard.writeText(safeUrl); showToast('Share link copied.'); }catch(e){ showToast(safeUrl); } });
  const meta=document.createElement('span'); meta.className='lb-share-meta';
  const parts=[]; if(s.compressed) parts.push('compressed'); if(s.shared_at) parts.push(String(s.shared_at).slice(0,10));
  meta.textContent=parts.join(' · ');
  lbShareBox.appendChild(a); lbShareBox.appendChild(cp); lbShareBox.appendChild(meta);
}
let sharePoll=null;
async function pollShare(clipId){
  if(sharePoll) clearInterval(sharePoll);
  const tick=async()=>{
    try{
      const r=await fetch('/api/share-status?id='+clipId,{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
      const job=j.job; if(!job) return;
      if(job.status==='done'){
        clearInterval(sharePoll); sharePoll=null; setSortUI(false,0,'');
        try{ await navigator.clipboard.writeText(job.url); }catch(e){}
        showToast('Share link ready: '+job.url);
        if(job.share){
          currentShares=[job.share,...currentShares.filter(x=>x.url!==job.share.url)]; renderShares(currentShares);
          if(current && +current.dataset.id===clipId){
            current.dataset.shares=JSON.stringify(currentShares);
            const wasUploaded=current.dataset.uploaded==='1';
            current.dataset.uploaded='1';
            if(!current.querySelector('.upbadge')){ const b=document.createElement('span'); b.className='upbadge'; b.textContent='LINKED'; const tw=current.querySelector('.thumbwrap'); if(tw) tw.appendChild(b); }
            if(!current.querySelector('.cardlink') && job.share.url){ try{ const u=new URL(job.share.url); if(u.protocol==='https:'){ const a=document.createElement('a'); a.className='cardlink'; a.href=u.href; a.target='_blank'; a.rel='noopener'; a.title=u.href; a.textContent='Link'; const mt=current.querySelector('.meta'); if(mt) mt.appendChild(a); } }catch(e){} }
            if(!wasUploaded){ const upBtn=document.querySelector('.fbtn[data-filter="Uploaded"]'); if(upBtn){ const m=upBtn.textContent.match(/\\((\\d+)\\)/); if(m) upBtn.textContent='Uploaded ('+(+m[1]+1)+')'; } }
          }
        }
      } else if(job.status==='failed'){
        clearInterval(sharePoll); sharePoll=null; setSortUI(false,0,'');
        showToast('Sharing failed: '+job.error, true);
      } else {
        setSortUI(true, job.progress||0, (job.phase||'Sharing…')+' (share)', job.started_at);
      }
    }catch(e){}
  };
  tick(); sharePoll=setInterval(tick,2000);
}
function openLb(card){
  current=card;
  hideTrimSavingStill();
  if(trimMode) exitTrimMode();
  if(card.dataset.new==='1') markCategorySeen(card.dataset.game);
  vid.pause();
  vid.removeAttribute('src'); vid.load();
  fb.style.display='none'; vid.style.display='';
  document.getElementById('lbtitle').textContent=card.dataset.title;
  document.getElementById('lbmeta').textContent=card.dataset.meta;
  document.getElementById('lbdesc').textContent=card.dataset.desc;
  const st=card.dataset.status;
  sendBtn.style.display = (st==='review'||st==='trashed') ? 'none' : '';
  lbDelete.style.display = st==='trashed' ? 'none' : '';
  lbRestore.style.display = lbPurge.style.display = st==='trashed' ? '' : 'none';
  [lbDelete,lbPurge].forEach(b=>{ b.classList.remove('armed'); if(b.dataset.orig){ b.textContent=b.dataset.orig; delete b.dataset.orig; } delete b.dataset.armed; });
  lbFav.style.display = st==='trashed' ? 'none' : '';
  lbFav.textContent = card.dataset.fav==='1' ? '★ Favorited' : '☆ Favorite';
  lbFav.classList.toggle('on', card.dataset.fav==='1');
  lbShare.style.display = st==='trashed' ? 'none' : '';
  lbTrimBtn.style.display = st==='trashed' ? 'none' : '';
  try{ currentShares=JSON.parse(card.dataset.shares||'[]'); }catch(e){ currentShares=[]; }
  renderShares(currentShares);
  const plWrap=document.getElementById('lbPlaylists');
  plWrap.style.display = st==='trashed' ? 'none' : '';
  plWrap.innerHTML='';
  if(st!=='trashed'){
    const memberIds=(card.dataset.playlists||'').split(',').filter(Boolean);
    PLAYLISTS_DATA.forEach(pl=>{
      const chip=document.createElement('button');
      chip.type='button';
      const isOn=memberIds.includes(pl.id);
      chip.className='chipbtn'+(isOn?' on':'');
      chip.style.setProperty('--accent', pl.color||'#38bdf8');
      chip.textContent=(isOn?'✓ ':'+ ')+pl.name;
      chip.addEventListener('click',()=>{
        submitReview({action: isOn?'playlist_remove':'playlist_add', id:+card.dataset.id, playlist_id:pl.id}, chip, 'Playlist updated', false, {reopenLb:true});
      });
      plWrap.appendChild(chip);
    });
  }
  flink.href=mediaUrl(card.dataset.video);
  vid.src=mediaUrl(card.dataset.video);
  lb.classList.add('open');
  vid.play().catch(()=>{});
}
function closeLb(){ hideTrimSavingStill(); if(trimMode) exitTrimMode(); lb.classList.remove('open'); vid.pause(); vid.removeAttribute('src'); vid.load(); current=null; }
function step(d){
  const vis=visibleCards(); if(!vis.length) return;
  let i=vis.indexOf(current); if(i<0) i=0;
  openLb(vis[(i+d+vis.length)%vis.length]);
}
cards.forEach(c=>c.addEventListener('click',e=>{
  if(e.target.closest('.review-panel')||e.target.closest('.delbtn')||e.target.closest('.trash-panel')||e.target.closest('a')) return;
  openLb(c);
}));
document.getElementById('lbclose').addEventListener('click',closeLb);
document.getElementById('lbprev').addEventListener('click',e=>{e.stopPropagation(); step(-1);});
document.getElementById('lbnext').addEventListener('click',e=>{e.stopPropagation(); step(1);});
function releaseVideo(){
  try{ vid.pause(); }catch(e){}
  vid.removeAttribute('src');
  try{ vid.load(); }catch(e){}
}
sendBtn.addEventListener('click',()=>{
  if(!current) return;
  const clipId=+current.dataset.id;
  releaseVideo();
  setTimeout(()=>submitReview({action:'send_to_review', id:clipId, reason:'sent to review from website'}, sendBtn, 'Moved to review', false, {reopenLb:false}), 300);
});
lbDelete.addEventListener('click',()=>{
  if(!current) return;
  if(!armConfirm(lbDelete,'Confirm delete?')) return;
  const card=current; closeLb();
  card.scrollIntoView({block:'center'});
  setTimeout(()=>animateToTrash(card, ()=>submitReview({action:'delete', id:+card.dataset.id}, lbDelete, 'Moved to trash', false, {reopenLb:false})),220);
});
lbRestore.addEventListener('click',()=>{
  if(!current) return;
  const clipId=+current.dataset.id;
  releaseVideo();
  setTimeout(()=>submitReview({action:'restore', id:clipId}, lbRestore, 'Restored', false, {reopenLb:false}), 300);
});
lbPurge.addEventListener('click',async ()=>{
  if(!current) return;
  const ok=await confirmModal('Permanently delete "'+current.dataset.title+'"? This cannot be undone.','Delete forever');
  if(ok){ const clipId=+current.dataset.id; releaseVideo(); setTimeout(()=>submitReview({action:'purge', id:clipId}, lbPurge, 'Deleted forever', false, {reopenLb:false}), 300); }
});
lbFav.addEventListener('click',()=>{
  if(!current) return;
  submitReview({action:'favorite_toggle', id:+current.dataset.id}, lbFav, 'Favorite updated', false, {reopenLb:true});
});
lbShare.addEventListener('click',async ()=>{
  if(!current) return;
  const clipId=+current.dataset.id;
  if(!location.protocol.startsWith('http')){
    showToast('Open this page via the Clip Vault desktop shortcut to share clips.', true);
    return;
  }
  const ok=await confirmModal('Upload a browser-friendly MP4 copy of this clip to Catbox? Anyone with the link can watch it right in their browser (Discord embeds it too). Your original stays at home.','Share clip');
  if(!ok) return;
  try{
    setSortUI(true,5,'Starting share…',null);
    const r=await fetch('/api/share',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:JSON.stringify({id:clipId})});
    const j=await r.json().catch(()=>({ok:false,message:'bad response (HTTP '+r.status+')'}));
    if(!j.ok) throw new Error(j.message||j.error||('HTTP '+r.status));
    showToast(j.message||'Sharing started…');
    pollShare(clipId);
  }catch(err){
    setSortUI(false,0,'');
    showToast('Could not start share: '+err.message, true);
  }
});
// ---- trim video (stream-copy cut, snapped to keyframes) ----
const lbActions=document.getElementById('lbActions'), trimPanel=document.getElementById('lbTrimPanel'),
      trimTimeline=document.getElementById('trimTimeline'), trimRangeEl=document.getElementById('trimRange'),
      trimPlayheadEl=document.getElementById('trimPlayhead'), trimStartHandle=document.getElementById('trimStartHandle'),
      trimEndHandle=document.getElementById('trimEndHandle'), trimLabel=document.getElementById('trimRangeLabel'),
      trimCoarseEl=document.getElementById('trimCoarse'), trimPlayBtn=document.getElementById('trimPlay'),
      trimSaveBtn=document.getElementById('trimSave'), trimTrashChk=document.getElementById('trimTrashOriginal');
const trimSavingStillEl=document.getElementById('trimSavingStill'), trimSavingLabelEl=document.getElementById('trimSavingLabel'),
      trimPlaylistChipsEl=document.getElementById('trimPlaylistChips'),
      trimNewPlaylistInput=document.getElementById('trimNewPlaylistName'),
      trimCreatePlaylistBtn=document.getElementById('trimCreatePlaylistBtn');
let trimMode=false, trimDuration=0, trimKeyframes=[], trimCoarse=false, trimStart=null, trimEnd=null, trimDragging=null, trimPoll=null, trimWasPlaying=false;
let trimSelectedPlaylistIds=new Set(), trimNewPlaylistNames=[];
function captureTrimStill(){
  try{
    if(vid.videoWidth && vid.readyState>=2){
      const cv=document.createElement('canvas'); cv.width=vid.videoWidth; cv.height=vid.videoHeight;
      const ctx=cv.getContext('2d'); ctx.drawImage(vid,0,0,cv.width,cv.height);
      const url=cv.toDataURL('image/jpeg',0.85);
      if(url && url.length>100) return url;
    }
  }catch(e){}
  try{ if(vid.poster) return vid.poster; }catch(e){}
  try{
    const thumbImg=current? current.querySelector('.thumbwrap img') : null;
    if(thumbImg && thumbImg.src) return thumbImg.src;
  }catch(e){}
  return '';
}
function showTrimSavingStill(){
  const url=captureTrimStill();
  if(url) trimSavingStillEl.src=url; else trimSavingStillEl.removeAttribute('src');
  // Pin the stage's aspect ratio from the (still loaded) video before
  // releaseVideo() collapses it, so the still covers the full stage
  // instead of letterboxing into a short strip.
  if(trimSavingStillEl.parentElement && vid.videoWidth && vid.videoHeight)
    trimSavingStillEl.parentElement.style.aspectRatio=vid.videoWidth+' / '+vid.videoHeight;
  trimSavingStillEl.hidden=false;
  trimSavingLabelEl.hidden=false;
}
function hideTrimSavingStill(){
  trimSavingStillEl.hidden=true;
  trimSavingLabelEl.hidden=true;
  trimSavingStillEl.removeAttribute('src');
  if(trimSavingStillEl.parentElement) trimSavingStillEl.parentElement.style.aspectRatio='';
}
function renderTrimPlaylistChips(){
  trimPlaylistChipsEl.innerHTML='';
  PLAYLISTS_DATA.forEach(pl=>{
    const chip=document.createElement('button');
    chip.type='button';
    const isOn=trimSelectedPlaylistIds.has(pl.id);
    chip.className='chipbtn'+(isOn?' on':'');
    chip.style.setProperty('--accent', pl.color||'#38bdf8');
    chip.textContent=(isOn?'✓ ':'+ ')+pl.name;
    chip.addEventListener('click',()=>{
      if(trimSelectedPlaylistIds.has(pl.id)) trimSelectedPlaylistIds.delete(pl.id); else trimSelectedPlaylistIds.add(pl.id);
      renderTrimPlaylistChips();
    });
    trimPlaylistChipsEl.appendChild(chip);
  });
  trimNewPlaylistNames.forEach(name=>{
    const chip=document.createElement('button');
    chip.type='button';
    chip.className='chipbtn on';
    chip.style.setProperty('--accent','#22c55e');
    chip.textContent='✓ '+name;
    chip.title='Pending new playlist - click to remove';
    chip.addEventListener('click',()=>{
      trimNewPlaylistNames=trimNewPlaylistNames.filter(n=>n!==name);
      renderTrimPlaylistChips();
    });
    trimPlaylistChipsEl.appendChild(chip);
  });
}
function hideTrimNewPlaylistInput(){ trimNewPlaylistInput.hidden=true; trimNewPlaylistInput.value=''; }
function addTrimNewPlaylist(){
  const name=(trimNewPlaylistInput.value||'').trim();
  if(!name){ hideTrimNewPlaylistInput(); return; }
  const key=name.toLowerCase();
  if(PLAYLISTS_DATA.some(pl=>(pl.name||'').toLowerCase()===key) || trimNewPlaylistNames.some(n=>n.toLowerCase()===key)){
    showToast('A playlist named "'+name+'" already exists.', true); return;
  }
  trimNewPlaylistNames.push(name);
  hideTrimNewPlaylistInput();
  renderTrimPlaylistChips();
}
trimCreatePlaylistBtn.addEventListener('click',()=>{
  if(trimNewPlaylistInput.hidden){ trimNewPlaylistInput.hidden=false; trimNewPlaylistInput.focus(); return; }
  addTrimNewPlaylist();
});
trimNewPlaylistInput.addEventListener('keydown',e=>{ if(e.key==='Enter'){ e.preventDefault(); addTrimNewPlaylist(); } });
function trimClipId(){ const raw=current?current.dataset.id:''; return /^\\d+$/.test(raw)?+raw:raw; }
function fmtTrimTime(s){
  s=Math.max(0,Math.round(s||0));
  const h=Math.floor(s/3600), m=Math.floor((s%3600)/60), sec=s%60;
  return (h? h+':'+String(m).padStart(2,'0') : m)+':'+String(sec).padStart(2,'0');
}
function trimDurText(sec){
  sec=Math.round(sec);
  return sec<60 ? sec+'s' : Math.floor(sec/60)+'m '+String(sec%60).padStart(2,'0')+'s';
}
function trimCandidates(isEnd){
  const c=trimKeyframes.slice();
  // Only offer the clip duration as an extra end candidate when real
  // keyframes loaded. With no keyframes (e.g. ffprobe unavailable) the
  // candidate list must stay empty so trimSnap passes the raw time
  // through (the server snaps on save) - otherwise every end position
  // would snap to the duration and the END handle could never move.
  if(isEnd && c.length && trimDuration>0 && c.indexOf(trimDuration)<0) c.push(trimDuration);
  return c.sort((a,b)=>a-b);
}
function trimSnap(t,isEnd){
  t=Math.min(Math.max(t||0,0),trimDuration||0);
  const c=trimCandidates(isEnd);
  if(!c.length) return t;
  let best=c[0];
  for(const x of c){ if(Math.abs(x-t)<Math.abs(best-t)) best=x; }
  return best;
}
function trimSetStart(raw){
  trimStart=trimSnap(raw,false);
  if(trimEnd!==null && trimStart>trimEnd-1){
    const c=trimCandidates(false).filter(x=>x<=trimEnd-1);
    trimStart=c.length?c[c.length-1]:Math.max(0,trimEnd-1);
  }
  renderTrim();
}
function trimSetEnd(raw){
  trimEnd=trimSnap(raw,true);
  if(trimStart!==null && trimEnd<trimStart+1){
    const c=trimCandidates(true).filter(x=>x>=trimStart+1);
    trimEnd=c.length?c[0]:Math.min(trimDuration,trimStart+1);
  }
  renderTrim();
}
function updateTrimPlayhead(){
  const d=trimDuration||0;
  trimPlayheadEl.style.left=(d>0? Math.min(Math.max(vid.currentTime||0,0),d)/d*100 : 0)+'%';
}
function renderTrim(){
  const d=trimDuration||0;
  const pct=t=> d>0? Math.min(Math.max(t,0),d)/d*100 : 0;
  trimStartHandle.hidden = trimStart===null;
  trimEndHandle.hidden = trimEnd===null;
  if(trimStart!==null) trimStartHandle.style.left=pct(trimStart)+'%';
  if(trimEnd!==null) trimEndHandle.style.left=pct(trimEnd)+'%';
  const both = trimStart!==null && trimEnd!==null;
  trimRangeEl.style.display = both? '' : 'none';
  if(both){
    trimRangeEl.style.left=pct(trimStart)+'%';
    trimRangeEl.style.width=Math.max(0,pct(trimEnd)-pct(trimStart))+'%';
    if(d>0) trimLabel.textContent=fmtTrimTime(trimStart)+' → '+fmtTrimTime(trimEnd)+' ('+trimDurText(trimEnd-trimStart)+')';
  } else if(trimStart!==null){
    trimLabel.textContent=fmtTrimTime(trimStart)+' → …';
  } else if(trimEnd!==null){
    trimLabel.textContent='… → '+fmtTrimTime(trimEnd);
  } else {
    trimLabel.textContent='Click the timeline to set the start, then click again for the end';
  }
  trimCoarseEl.hidden=!trimCoarse;
  trimSaveBtn.disabled=!both;
  updateTrimPlayhead();
}
function trimTimeFromEvent(e){
  const r=trimTimeline.getBoundingClientRect();
  if(!r.width) return 0;
  return Math.min(Math.max((e.clientX-r.left)/r.width,0),1)*(trimDuration||0);
}
trimTimeline.addEventListener('pointerdown',e=>{
  if(!trimMode) return;
  const t=trimTimeFromEvent(e);
  if(e.target===trimPlayheadEl){
    // Scrubbing the playhead seeks the preview only: it must never spawn
    // or move the start/end handles. Pause during the drag so the
    // preview-loop/seek in timeupdate cannot fight the pointer, and
    // resume on release if it was playing.
    trimDragging='play';
    trimWasPlaying=!vid.paused;
    if(trimWasPlaying) vid.pause();
    vid.currentTime=t;
    updateTrimPlayhead();
  } else if(e.target===trimStartHandle||e.target===trimEndHandle){
    const which = e.target===trimStartHandle? 'start' : 'end';
    trimDragging=which;
    if(which==='start') trimSetStart(t); else trimSetEnd(t);
  } else {
    if(trimStart===null){ trimSetStart(t); }
    else if(trimEnd===null){ trimSetEnd(t); }
    else {
      const which = Math.abs(t-trimStart)<=Math.abs(t-trimEnd)? 'start' : 'end';
      if(which==='start') trimSetStart(t); else trimSetEnd(t);
      trimDragging=which;
    }
  }
  if(trimDragging){ try{ trimTimeline.setPointerCapture(e.pointerId); }catch(err){} e.preventDefault(); }
});
trimTimeline.addEventListener('pointermove',e=>{
  if(!trimMode||!trimDragging) return;
  const t=trimTimeFromEvent(e);
  if(trimDragging==='play'){ vid.currentTime=t; updateTrimPlayhead(); }
  else if(trimDragging==='start') trimSetStart(t); else trimSetEnd(t);
});
trimTimeline.addEventListener('pointerup',()=>{
  if(trimDragging==='play' && trimWasPlaying){ trimWasPlaying=false; vid.play().catch(()=>{}); }
  else trimWasPlaying=false;
  trimDragging=null;
});
trimTimeline.addEventListener('pointercancel',()=>{ trimWasPlaying=false; trimDragging=null; });
trimTimeline.addEventListener('keydown',e=>{
  if(e.key===' '){ e.preventDefault(); trimPlayBtn.click(); }
  else if(e.key==='ArrowLeft'){ e.preventDefault(); vid.currentTime=Math.max(0,(vid.currentTime||0)-5); }
  else if(e.key==='ArrowRight'){ e.preventDefault(); vid.currentTime=Math.min(trimDuration||vid.duration||0,(vid.currentTime||0)+5); }
});
trimPlayBtn.addEventListener('click',()=>{
  if(vid.paused){
    if(trimStart!==null && (vid.currentTime<trimStart || (trimEnd!==null&&vid.currentTime>=trimEnd))) vid.currentTime=trimStart;
    vid.play().catch(()=>{});
  } else vid.pause();
});
vid.addEventListener('play',()=>{ trimPlayBtn.textContent='❚❚'; });
vid.addEventListener('pause',()=>{ trimPlayBtn.textContent='▶'; });
vid.addEventListener('timeupdate',()=>{
  if(!trimDuration && vid.duration && isFinite(vid.duration)) trimDuration=vid.duration;
  if(!trimMode) return;
  updateTrimPlayhead();
  if(trimStart!==null && trimEnd!==null && !vid.paused && vid.currentTime>=trimEnd){
    vid.currentTime=trimStart;
    vid.play().catch(()=>{});
  }
});
async function enterTrimMode(){
  if(!current || current.dataset.status==='trashed') return;
  trimMode=true; trimStart=null; trimEnd=null; trimDragging=null; trimWasPlaying=false; trimKeyframes=[]; trimCoarse=false;
  trimDuration=+current.dataset.duration||vid.duration||0;
  ['lbtitle','lbmeta','lbdesc'].forEach(id=>{ document.getElementById(id).style.display='none'; });
  document.getElementById('lbPlaylists').style.display='none';
  lbShareBox.hidden=true;
  lbActions.style.display='none';
  document.getElementById('lbprev').style.display='none';
  document.getElementById('lbnext').style.display='none';
  trimPanel.hidden=false;
  vid.controls=false;
  trimTrashChk.checked=false;
  trimSelectedPlaylistIds=new Set(); trimNewPlaylistNames=[]; trimNewPlaylistInput.value=''; trimNewPlaylistInput.hidden=true;
  renderTrimPlaylistChips();
  trimCoarseEl.textContent='';
  trimLabel.textContent='Loading keyframes…';
  renderTrim();
  if(!location.protocol.startsWith('http')){
    trimLabel.textContent='Keyframes need the Clip Vault server (desktop shortcut) — saving snaps to keyframes there.';
    return;
  }
  try{
    const r=await fetch('/api/trim-keyframes?id='+encodeURIComponent(trimClipId()),{headers:{'X-ClipVault-Token':SESSION_TOKEN}});
    const j=await r.json().catch(()=>({ok:false,error:'bad response (HTTP '+r.status+')'}));
    if(!r.ok||!j.ok) throw new Error(j.error||('HTTP '+r.status));
    if(!trimMode) return;
    trimDuration=j.duration||trimDuration;
    trimKeyframes=Array.isArray(j.keyframes)?j.keyframes:[];
    trimCoarse=!!j.coarse;
    trimCoarseEl.textContent=trimCoarse? ('Coarse keyframes (up to '+Math.round(j.max_gap||0)+'s apart) — cuts snap to the nearest keyframe, so saved times may differ from where you clicked.') : '';
    renderTrim();
  }catch(err){
    if(trimMode) trimLabel.textContent='Could not load keyframes ('+err.message+') — the server will still snap your range on save.';
  }
}
function exitTrimMode(){
  hideTrimSavingStill();
  trimPanel.hidden=true;
  if(!trimMode) return;
  trimMode=false; trimDragging=null; trimWasPlaying=false;
  vid.controls=true;
  ['lbtitle','lbmeta','lbdesc'].forEach(id=>{ document.getElementById(id).style.display=''; });
  const plWrap=document.getElementById('lbPlaylists');
  plWrap.style.display=(current&&current.dataset.status==='trashed')?'none':'';
  renderShares(currentShares);
  lbActions.style.display='';
  document.getElementById('lbprev').style.display='';
  document.getElementById('lbnext').style.display='';
  trimSaveBtn.disabled=false; trimSaveBtn.textContent='Save copy';
}
lbTrimBtn.addEventListener('click',()=>{ enterTrimMode(); });
document.getElementById('trimBack').addEventListener('click',()=>{ exitTrimMode(); });
async function pollTrimJob(jobId){
  if(trimPoll) clearInterval(trimPoll);
  const tick=async()=>{
    try{
      const r=await fetch('/api/trim-status?job='+encodeURIComponent(jobId),{headers:{'X-ClipVault-Token':SESSION_TOKEN}}); const j=await r.json();
      const job=j.job; if(!job) return;
      if(job.status==='done'){
        if(trimPoll){ clearInterval(trimPoll); trimPoll=null; }
        setSortUI(false,0,'');
        const res=job.result||{};
        const plNames=Array.isArray(res.playlist_names)?res.playlist_names:[];
        const plIds=(Array.isArray(res.playlist_ids)&&res.playlist_ids.length)?res.playlist_ids:(res.playlist_id?[res.playlist_id]:[]);
        const plTxt=plNames.length? (' Added to playlist'+(plNames.length>1?'s':'')+': '+plNames.join(', ')+'.') : '';
        // Land on the destination after reload, never All: first
        // playlist when any were selected/created, else Trimmed.
        // Stash BEFORE reloadFresh(); failures above never stash.
        const landFilter=plIds.length? ('playlist:'+plIds[0]) : 'trimmed';
        try{ sessionStorage.setItem('cv_land_filter', landFilter); sessionStorage.removeItem('cv_preserve_view'); }catch(e){}
        const destTxt=plIds.length? (' — in '+(plNames[0]||'playlist')) : ' — in Trimmed';
        // Keep the saving still up until reloadFresh() replaces the page:
        // hiding it here would flash the released (black) player again.
        showToast('Trimmed copy saved'+(res.filename?': '+res.filename:'')+plTxt+destTxt, false, 6000);
        setTimeout(()=>reloadFresh(),700);
      } else if(job.status==='failed'){
        if(trimPoll){ clearInterval(trimPoll); trimPoll=null; }
        setSortUI(false,0,'');
        hideTrimSavingStill();
        vid.style.display=''; fb.style.display='none';
        if(current){ vid.src=mediaUrl(current.dataset.video); }
        trimSaveBtn.disabled=false; trimSaveBtn.textContent='Save copy';
        showToast('Trim failed: '+(job.error||'unknown error')+' — the original clip is untouched.', true);
      } else {
        setSortUI(true, job.progress||0, (job.phase||'Trimming…')+' (trim)', job.started_at);
      }
    }catch(e){}
  };
  tick(); trimPoll=setInterval(tick,2000);
}
trimSaveBtn.addEventListener('click',async ()=>{
  if(!trimMode||!current) return;
  if(trimStart===null||trimEnd===null){ showToast('Set both a start and an end first.',true); return; }
  if(!location.protocol.startsWith('http')){
    showToast('Open this page via the Clip Vault desktop shortcut to save a trimmed copy.', true);
    return;
  }
  const clipId=trimClipId(), s=trimStart, e2=trimEnd, trash=trimTrashChk.checked;
  const playlistIds=[...trimSelectedPlaylistIds], newPlaylistNames=trimNewPlaylistNames.slice();
  trimSaveBtn.disabled=true; trimSaveBtn.textContent='Trimming…';
  // Capture the frozen frame BEFORE releasing the video (the release
  // below is the lock-safety step and must stay): the still covers the
  // black stage while the job runs, until reload on success.
  showTrimSavingStill();
  releaseVideo();
  setTimeout(async()=>{
    try{
      const r=await fetch('/api/trim',{method:'POST',headers:{'Content-Type':'application/json','X-ClipVault-Token':SESSION_TOKEN},body:JSON.stringify({id:clipId,start:s,end:e2,trash_original:trash,playlist_ids:playlistIds,new_playlist_names:newPlaylistNames})});
      const j=await r.json().catch(()=>({ok:false,message:'bad response (HTTP '+r.status+')'}));
      if(!j.ok) throw new Error(j.message||j.error||('HTTP '+r.status));
      showToast(j.message||'Trimming started…');
      if(j.job_id) pollTrimJob(j.job_id);
    }catch(err){
      trimSaveBtn.disabled=false; trimSaveBtn.textContent='Save copy';
      hideTrimSavingStill();
      vid.style.display=''; fb.style.display='none';
      if(current){ vid.src=mediaUrl(current.dataset.video); }
      showToast('Could not trim: '+err.message+' — the original clip is untouched.', true);
    }
  },300);
});
lb.addEventListener('click',e=>{ if(e.target===lb) closeLb(); });
vid.addEventListener('error',()=>{ vid.style.display='none'; fb.style.display='block'; },true);
document.addEventListener('keydown',e=>{
  if(lb.classList.contains('open')){
    if(trimMode){
      if(e.key==='Escape') exitTrimMode();
      else if(e.key==='ArrowLeft') vid.currentTime=Math.max(0,(vid.currentTime||0)-5);
      else if(e.key==='ArrowRight') vid.currentTime=Math.min(trimDuration||vid.duration||0,(vid.currentTime||0)+5);
      return;
    }
    if(e.key==='Escape') closeLb();
    if(e.key==='ArrowLeft') step(-1);
    if(e.key==='ArrowRight') step(1);
    return;
  }
  if(e.key==='/' && document.activeElement!==searchEl){ e.preventDefault(); searchEl.focus(); }
  if(e.key==='Escape' && document.activeElement===searchEl){ searchEl.value=''; q=''; apply(); searchEl.blur(); }
});
// ---- view preservation restore (last: lightbox machinery is defined) ----
// Trim landing already applied (and cleared this intent) above; when it
// did not run, restore the preserved filter/scroll and reopen the
// lightbox on the same clip when it still exists.
try{
  if(!trimLandingApplied){
    const rawPreserve=sessionStorage.getItem('cv_preserve_view');
    if(rawPreserve){
      sessionStorage.removeItem('cv_preserve_view');
      const preserveIntent=JSON.parse(rawPreserve);
      const filterVal=preserveIntent && preserveIntent.filter;
      if(filterVal && filterVal!=='All') applyLandingFilter(filterVal);
      if(preserveIntent && preserveIntent.scroll) window.scrollTo(0, preserveIntent.scroll);
      if(preserveIntent && preserveIntent.lb){
        const lbCard=cards.find(c=>c.dataset.id===String(preserveIntent.lb));
        if(lbCard) openLb(lbCard);
      }
    }
  }
}catch(e){}
</script></body></html>
"""

    games_label = " · ".join(f"{html.escape(g)} {counts[g]}" for g in present if g != "Review")
    if counts.get("Review"):
        games_label += f" · Review {counts['Review']}"
    try:
        free_txt = f"{shutil.disk_usage(ROOT).free/1e9:.1f} GB"
    except OSError:
        free_txt = "0.0 GB"
    # Single-pass substitution (H2): one re.sub over the template with a dict
    # lookup, so user-controlled text inserted for one placeholder is never
    # rescanned for later ones (a game literally named __PLAYLISTDATA__ must
    # render as inert literal text, not trigger playlist-data substitution).
    _replacements = {
        "__FONTFACES__": font_faces(),
        "__TOTAL__": str(len(display)),
        "__VERSION__": VERSION,
        "__RUNTIME__": runtime_txt,
        "__SIZE__": fmt_size(total_size),
        "__GAMES__": games_label,
        "__FILTERS__": filter_btns,
        "__TRASHCOUNT__": str(len(trashed)),
        "__PLAYLIST_BUTTONS__": playlist_buttons,
        "__PLAYLISTDATA__": json_for_html(playlist_data),
        "__FREE__": free_txt,
        "__LASTSORT__": json_for_html(last_ts),
        "__LASTSORTLABEL__": json_for_html(last_label),
        "__SECTIONS__": "".join(sections_html),
    }
    _placeholder_re = re.compile(
        "|".join(re.escape(k) for k in sorted(_replacements, key=len, reverse=True)))
    page = _placeholder_re.sub(lambda m: _replacements[m.group(0)], page)

    tmp_out = PROJECT/"index.html.tmp"
    out = PROJECT/"index.html"
    tmp_out.write_text(page, encoding="utf-8")
    os.replace(tmp_out, out)

    csv_path = PROJECT/"descriptions.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id","game","status","filename","rel_path","date","duration_s","size_bytes","slug","description","poster_pct","review_reason","trashed_at"])
        for c in sorted(clips, key=lambda x: (0, x["id"], "") if isinstance(x.get("id"), int) else (1, 0, str(x.get("id", "")))):
            w.writerow([csv_safe(x) for x in [c["id"], c["game"], c.get("status","sorted"), c["filename"], c["rel_path"], c.get("date",""),
                        c.get("duration",""), c.get("size",""), c.get("slug",""), c.get("description",""),
                        c.get("poster_pct",""), c.get("review_reason",""), c.get("trashed_at","")]])

    missing = [c["filename"] for c in display if not c["_exists"]]
    print(f"index -> {out} ({out.stat().st_size/1024:.0f} KB), clips={len(display)}, review={counts.get('Review',0)}, trash={len(trashed)}, new={new_display_count}, runtime={runtime_txt}, size={fmt_size(total_size)}")
    print(f"descriptions csv -> {csv_path}")
    if missing:
        print("MISSING FILES:", missing)
    if errors:
        print(f"poster errors: {len(errors)}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
