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
from urllib.parse import quote
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

PROJECT = Path(__file__).resolve().parent.parent   # repo root (e.g. <repo>)
from clip_common import LIBRARY as ROOT, VERSION, contained_path
LIB = PROJECT/"library.json"
THUMBS = PROJECT/"thumbs"; THUMBS.mkdir(exist_ok=True)
GAME_ORDER = ["Review", "DayZ", "Rob Run", "Wardogs", "Montages", "Desktop", "Trash"]
ACCENTS = {
    "DayZ": "#ef4444", "Rob Run": "#f59e0b", "Wardogs": "#22c55e",
    "Montages": "#a855f7", "Desktop": "#94a3b8", "Review": "#eab308", "Trash": "#f87171",
    "Uploaded": "#22d3ee",
}
TRASH_DIR = ROOT/"_trash"

def purge_expired_trash(lib):
    """Permanently delete trashed clips older than 30 days."""
    now = datetime.now()
    keep, purged = [], 0
    for c in lib["clips"]:
        if c.get("status") == "trashed":
            exp = None
            f = contained_path(ROOT, c.get("rel_path"))
            try:
                exp = datetime.fromisoformat(c.get("trashed_at", ""))
            except Exception:
                if f is not None and f.is_file():
                    exp = datetime.fromtimestamp(f.stat().st_mtime)
            if exp is not None and (now - exp).days >= 30:
                try:
                    if f.is_file() and f.resolve().is_relative_to(TRASH_DIR.resolve()):
                        f.unlink()
                except Exception:
                    pass
                purged += 1
                continue
        keep.append(c)
    if purged:
        lib["clips"] = keep
        tmp = LIB.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(lib, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LIB)
        print(f"auto-purged {purged} expired trash clip(s) (>30 days)")
    return lib

def load_last_sort():
    p = PROJECT/"tools"/"last-sort.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(d["ts"])
        if (datetime.now() - ts).total_seconds() <= 24*3600:
            return set(d.get("ids") or []), d.get("ts", ""), d.get("label", "")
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


def csv_safe(v):
    """Prefix spreadsheet-formula leading characters so cells stay text."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def find_ffmpeg():
    w = shutil.which("ffmpeg")
    if w: return w
    cands = sorted(glob.glob(str(Path.home() / "AppData/Local/CapCut/Apps" / "*" / "ffmpeg.exe")), reverse=True)
    if cands: return cands[0]
    raise SystemExit("ffmpeg not found (looked on PATH and in CapCut Apps)")

def ensure_poster(clip):
    out = THUMBS/f"{Path(clip['filename']).stem}.jpg"
    if out.exists() and out.stat().st_size > 5000:
        return None
    src = contained_path(ROOT, clip.get("rel_path"))
    if src is None or not src.is_file():
        return f"missing source for {clip['filename']}"
    pct = clip.get("poster_pct", 35)
    dur = clip.get("duration") or 60
    seek = max(1.0, min(dur-1.0, dur*pct/100.0))
    r = subprocess.run([find_ffmpeg(),"-hide_banner","-loglevel","error","-ss",f"{seek:.2f}","-i",str(src),
                        "-frames:v","1","-vf","scale=640:-1","-q:v","4","-y",str(out)],
                       capture_output=True, text=True, timeout=120)
    if not (out.exists() and out.stat().st_size > 5000):
        return f"poster FAIL {clip['filename']}: {(r.stderr or '')[:160]}"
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
    for fam, weights in (("Inter", (400,600,800)), ("Space Grotesk", (500,700)), ("JetBrains Mono", (400,600))):
        for w in weights:
            f = fdir/f"{fam.lower()}-{w}.woff2"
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
        '<p class="rp-hint">Over http:// (Open Clip Vault) this applies instantly. '
        'Opened as a file, it downloads review-decisions.json — then run: '
        '<code>python <repo>\\tools\\apply_review.py --file %USERPROFILE%\\Downloads\\review-decisions.json</code></p>'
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
        lib = json.loads(LIB.read_text(encoding="utf-8"))
    else:
        lib = {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}
        LIB.write_text(json.dumps(lib, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"created fresh library skeleton: {LIB}")
    lib = purge_expired_trash(lib)
    clips = lib["clips"]
    new_ids, last_ts, last_label = load_last_sort()
    playlists = lib.get("playlists") or []
    game_colors = lib.get("game_colors") or {}
    def section_color(name):
        return game_colors.get(name) or ACCENTS.get(name) or default_color(name)
    pl_membership = {}
    for pl in playlists:
        for cid in pl.get("clip_ids", []) or []:
            pl_membership.setdefault(cid, []).append(pl.get("id"))
    fav_count = sum(1 for c in clips if c.get("favorite") and c.get("status") != "trashed")
    uploaded_count = sum(1 for c in clips if c.get("shares") and c.get("status") != "trashed")

    errors = []
    if not no_posters:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for e in ex.map(ensure_poster, clips):
                if e: errors.append(e)
        if errors:
            print("POSTER ERRORS:", errors)

    # orphan thumbnail cleanup
    valid_stems = {Path(c["filename"]).stem for c in clips}
    orphans = 0
    for t in THUMBS.glob("*.jpg"):
        if t.stem not in valid_stems:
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
        thumb = quote(f"thumbs/{Path(c['filename']).stem}.jpg")
        video = quote(c["rel_path"].replace("\\","/"))
        is_trash = c.get("status") == "trashed"
        review_badge = '<span class="rbadge">NEEDS REVIEW</span>' if c.get("status")=="review" else ""
        missing_badge = '<span class="mbadge">FILE MISSING</span>' if not c["_exists"] else ""
        new_badge = '<span class="newbadge">NEW</span>' if c.get("_new") else ""
        delbtn = '' if is_trash else '<button type="button" class="delbtn" title="Move to trash">🗑</button>'
        if c.get("status") == "review":
            panel = review_panel(c)
        elif is_trash:
            panel = trash_panel(c)
        else:
            panel = ""
        favbtn = "" if is_trash else (
            f'<button type="button" class="favbtn{" on" if c.get("favorite") else ""}" '
            f'title="Favorite">{"★" if c.get("favorite") else "☆"}</button>')
        share_url = ""
        if c.get("shares"):
            u0 = (c.get("shares") or [{}])[0].get("url") or ""
            if u0.startswith("http"):
                share_url = u0
        uploaded_badge = '<span class="upbadge">🔗 LINKED</span>' if (share_url and not is_trash) else ""
        cardlink = (f'<a class="cardlink" href="{html.escape(share_url, quote=True)}" target="_blank" '
                    f'rel="noopener" title="{html.escape(share_url, quote=True)}">🔗 Link</a>') if (share_url and not is_trash) else ""
        return (
            f'<article class="card{" review" if c.get("status")=="review" else ""}{" trashcard" if is_trash else ""}{" newclip" if c.get("_new") else ""}{"" if c["_exists"] else " missing"}" '
            f'style="--accent:{section_color(c["_section"])}" '
            f'data-id="{c["id"]}" data-game="{accent_game}" data-status="{html.escape(c.get("status","sorted"), quote=True)}" data-new="{"1" if c.get("_new") else "0"}" data-fav="{"1" if c.get("favorite") else "0"}" data-uploaded="{"1" if share_url else "0"}" data-playlists="{",".join(pl_membership.get(c["id"], []))}" data-shares="{html.escape(json.dumps(c.get("shares") or []), quote=True)}" '
            f'data-epoch="{c["_epoch"]}" data-duration="{int(c.get("duration") or 0)}" data-name="{html.escape(c["filename"].lower(), quote=True)}" '
            f'data-search="{search}" data-video="{video}" data-title="{html.escape(c["filename"], quote=True)}" '
            f'data-desc="{html.escape(c["description"], quote=True)}" '
            f'data-meta="{html.escape(c["game"]+" · "+c["date"]+" · "+fmt_dur(c.get("duration"))+" · "+fmt_size(c.get("size")), quote=True)}">'
            f'<div class="thumbwrap"><img loading="lazy" src="{thumb}" alt="">'
            f'<span class="dur">{fmt_dur(c.get("duration"))}</span><span class="play">▶</span>{review_badge}{missing_badge}{new_badge}{uploaded_badge}{delbtn}</div>'
            f'<div class="body"><div class="meta"><span class="badge">{html.escape(c["_section"])}</span><span>{html.escape(c["date"])}</span>{favbtn}{cardlink}</div>'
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
    filter_btns += (f'<button class="fbtn" data-filter="Uploaded" style="--accent:{section_color("Uploaded")}">'
                    f'☁ Uploaded ({uploaded_count})</button>')
    if trashed:
        filter_btns += nav_button("Trash")

    display_ids = {c["id"] for c in display}
    playlist_buttons = f'<button class="fbtn" data-filter="Favorites" style="--accent:#fbbf24">★ Favorites ({fav_count})</button>'
    playlist_data = []
    for pl in playlists:
        pid = pl.get("id") or ""
        pname = pl.get("name") or "Playlist"
        pcol = pl.get("color") or default_color(pname)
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
:root{--bg:#0b0d12;--panel:#14171f;--panel2:#1a1e28;--line:#262c3a;--txt:#eef1f8;--dim:#98a2b8;--dim2:#6b7488}
*{box-sizing:border-box}
html{scroll-behavior:smooth;background:#07080c}
body{margin:0;color:var(--txt);font-family:'Inter','Segoe UI',system-ui,sans-serif;background:transparent;overflow-x:hidden}
body::before{content:"";position:fixed;inset:-20%;z-index:-2;pointer-events:none;filter:blur(28px);
 background:
  radial-gradient(640px 420px at 12% 8%,rgba(124,58,237,.18),transparent 65%),
  radial-gradient(720px 460px at 86% 4%,rgba(34,211,238,.14),transparent 65%),
  radial-gradient(820px 560px at 50% 108%,rgba(249,115,22,.13),transparent 65%),
  radial-gradient(520px 380px at 78% 72%,rgba(56,189,248,.08),transparent 65%);
 animation:auradrift 26s ease-in-out infinite alternate}
#bgfx{position:fixed;inset:0;width:100%;height:100%;z-index:-1;pointer-events:none;display:block}
@keyframes auradrift{from{transform:translate3d(-2%,-1%,0) scale(1)}to{transform:translate3d(2%,2%,0) scale(1.06)}}
.wrap{position:relative}
.wrap{max-width:1440px;margin:0 auto;padding:28px 24px 60px}
h1{font-family:'Space Grotesk','Inter','Segoe UI',sans-serif;font-weight:700;font-size:clamp(36px,5.2vw,60px);letter-spacing:.02em;margin:0;text-transform:uppercase;
 background:linear-gradient(90deg,#ff5a3c,#ffb020,#ffe95a,#ff5a3c);background-size:220% auto;-webkit-background-clip:text;background-clip:text;color:transparent;
 animation:titleshift 10s linear infinite;filter:drop-shadow(0 4px 24px rgba(255,122,26,.22))}
@keyframes titleshift{to{background-position:220% center}}
.sub{color:var(--dim);margin:8px 0 18px;font-size:15px}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:8px}
.chip{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:8px 14px;font-size:13px;color:var(--dim)}
.chip b{color:var(--txt);font-size:15px}
.toolbar{position:sticky;top:0;z-index:5;display:flex;gap:8px;flex-wrap:wrap;align-items:center;
 background:rgba(10,13,20,.68);backdrop-filter:blur(16px) saturate(1.4);-webkit-backdrop-filter:blur(16px) saturate(1.4);box-shadow:0 12px 34px -18px rgba(0,0,0,.85);
 padding:12px 0;margin-top:14px;border-bottom:1px solid var(--line)}
.fbtn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:999px;padding:8px 15px;cursor:pointer;font:600 13.5px 'Inter',sans-serif;transition:.15s}
.fbtn:hover{transform:translateY(-1px);border-color:#3d465c}
.fbtn.active{background:linear-gradient(90deg,#ef4444,#f59e0b);border-color:transparent;color:#fff;box-shadow:0 4px 18px rgba(245,158,11,.35)}
.sort-btn{background:linear-gradient(90deg,#22c55e,#38bdf8);color:#06121f;border:none;font:800 13.5px 'Inter',sans-serif;border-radius:999px;padding:9px 18px;cursor:pointer;box-shadow:0 4px 18px rgba(34,197,94,.35);transition:.15s}
.sort-btn:hover{transform:translateY(-1px)}
.sort-btn:disabled{opacity:.6;cursor:wait;transform:none}
.update-btn{margin-top:8px;width:100%;background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:999px;padding:8px 12px;font:600 12.5px 'Inter',sans-serif;cursor:pointer;transition:.15s}
.update-btn:hover{border-color:#22c55e88}
.update-btn:disabled{opacity:.6;cursor:wait}
.update-link{color:#4ade80;font-weight:800;text-decoration:none}
.update-install{background:none;border:none;color:#4ade80;font:800 12.5px 'Inter',sans-serif;cursor:pointer;padding:0}
.update-install:disabled{opacity:.6;cursor:wait}
.update-close{background:none;border:none;color:var(--dim);font-size:15px;cursor:pointer;padding:0}
.update-row{display:flex;gap:9px;align-items:center}
#updatePill{flex-direction:column;align-items:stretch;max-width:360px;border-radius:18px}
#updateNotesToggle{background:none;border:none;color:var(--dim);font:600 12px 'Inter',sans-serif;cursor:pointer;padding:0;text-align:left}
#updateNotesToggle:hover{color:var(--txt)}
#updateNotes{white-space:pre-line;font-size:12.5px;line-height:1.5;color:var(--txt);max-height:190px;overflow:auto;text-align:left;border-top:1px solid var(--line);padding-top:8px}
#updateNotes[hidden],#updateNotesToggle[hidden]{display:none!important}
#search{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:999px;padding:9px 16px;font:400 14px 'Inter',sans-serif;min-width:min(320px,80vw);outline:none}
#search:focus{border-color:#f59e0b}
#sort{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:999px;padding:8px 12px;font:600 13.5px 'Inter',sans-serif;outline:none}
#viscount{color:var(--dim);font-size:13px;margin-left:auto}
section{margin-top:30px}
h2{display:flex;align-items:center;gap:10px;font-family:'Space Grotesk','Inter',sans-serif;font-weight:700;font-size:20px;letter-spacing:.08em;text-transform:uppercase;border-bottom:1px solid var(--line);padding-bottom:8px}
h2 .dot{width:12px;height:12px;border-radius:50%;box-shadow:0 0 12px currentColor;display:inline-block}
h2 small{color:var(--dim);font-family:'Inter',sans-serif;font-size:13px;letter-spacing:0}
.empty-note{color:var(--dim);border:1px dashed #3a4152;border-radius:14px;padding:16px 18px;margin-top:16px}
.day-head{display:inline-block;margin:24px 2px 12px;padding:5px 12px;background:var(--panel2);border:1px solid var(--line);border-radius:999px;font:700 12.5px 'Inter',sans-serif;letter-spacing:.08em;text-transform:uppercase;color:var(--txt)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(315px,1fr));gap:18px;margin-top:16px}
.card{background:linear-gradient(180deg,rgba(255,255,255,.055),rgba(255,255,255,.018));backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border:1px solid var(--line);border-radius:14px;overflow:hidden;cursor:pointer;box-shadow:0 10px 30px -18px rgba(0,0,0,.7);
 opacity:0;transform:translateY(14px);transition:opacity .45s ease,transform .45s ease,box-shadow .2s,border-color .2s}
.card.in{opacity:1;transform:none}
.card:hover{transform:translateY(-4px);border-color:var(--accent,#3d465c);box-shadow:0 12px 34px -10px var(--accent,#00000088)}
.card[data-game="DayZ"]{--accent:#ef4444}.card[data-game="Rob Run"]{--accent:#f59e0b}.card[data-game="Wardogs"]{--accent:#22c55e}
.card[data-game="Montages"]{--accent:#a855f7}.card[data-game="Desktop"]{--accent:#94a3b8}.card[data-game="Review"]{--accent:#eab308}
.card.review{border-style:dashed;border-color:#eab30888}
.thumbwrap{position:relative;overflow:hidden;background:#000}
.thumbwrap img{width:100%;height:auto;display:block;aspect-ratio:16/9;object-fit:cover;transition:transform .35s ease}
.card:hover .thumbwrap img{transform:scale(1.06)}
.dur{position:absolute;right:10px;bottom:10px;background:rgba(0,0,0,.72);color:#fff;font:600 12px 'Inter',sans-serif;padding:3px 9px;border-radius:999px}
.play{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;font-size:44px;color:#fff;text-shadow:0 4px 24px #000;opacity:0;transition:.2s}
.card:hover .play{opacity:.95}
.rbadge,.mbadge{position:absolute;top:10px;font:800 11px 'Inter',sans-serif;letter-spacing:.08em;padding:4px 10px;border-radius:999px}
.rbadge{left:10px;background:#eab308;color:#111}
.mbadge{left:10px;background:#ef4444;color:#fff}
.body{padding:11px 13px 13px}
.meta{display:flex;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--dim);align-items:center}
.badge{background:var(--accent,#3b82f6);color:#0b0d12;border-radius:7px;padding:2px 9px;font-weight:800}
.desc{margin:8px 0 6px;font-size:14px;line-height:1.5}
mark{background:#f59e0b;color:#111;border-radius:3px;padding:0 2px}
.file{margin:0;font-size:11px;color:var(--dim2);font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.review-panel{margin-top:10px;border:1px solid #eab30855;border-radius:10px;background:#17150d}
.review-panel summary{cursor:pointer;padding:8px 12px;font:700 13px 'Inter',sans-serif;color:#eab308}
.rp-body{padding:4px 12px 12px;display:flex;flex-direction:column;gap:8px}
.rp-body label{font-size:12px;color:var(--dim);display:flex;flex-direction:column;gap:3px}
.rp-body label[hidden]{display:none!important}
.rp-body select,.rp-body input,.rp-body textarea{background:#0d0f14;color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:7px 9px;font:400 13px 'Inter',sans-serif;outline:none}
.rp-body textarea{resize:vertical}
.rp-reason{margin:0;font-size:12px;color:#eab308}
.rp-hint{margin:0;font-size:11px;color:var(--dim2);line-height:1.5}
.rp-hint code{color:#67e8f9;font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.rp-btns{display:flex;gap:8px;flex-wrap:wrap}
.rp-apply{background:#eab308;color:#111;border:none;font:800 13px 'Inter',sans-serif;border-radius:999px;padding:8px 16px;cursor:pointer}
.rp-keep{background:transparent;color:var(--txt);border:1px solid var(--line);font:600 13px 'Inter',sans-serif;border-radius:999px;padding:8px 14px;cursor:pointer}
.rp-apply:disabled,.rp-keep:disabled{opacity:.45;cursor:wait}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(20px);background:#1d2230;border:1px solid var(--line);
 color:var(--txt);border-radius:12px;padding:12px 18px;font-size:13.5px;max-width:min(680px,92vw);opacity:0;pointer-events:none;transition:.25s;z-index:99;box-shadow:0 16px 40px rgba(0,0,0,.5)}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{border-color:#ef4444}
#noresults{display:none;color:var(--dim);padding:30px 0}
footer{color:var(--dim2);font-size:12px;margin-top:36px;border-top:1px solid var(--line);padding-top:14px}
#lightbox{position:fixed;inset:0;background:rgba(5,6,9,.92);backdrop-filter:blur(8px);z-index:50;display:none;align-items:center;justify-content:center}
#lightbox.open{display:flex}
.lb-inner{width:min(1100px,94vw);max-height:94vh;display:flex;flex-direction:column;gap:10px}
.lb-stage{position:relative;background:#000;border-radius:16px;overflow:hidden;border:1px solid var(--line);box-shadow:0 30px 80px rgba(0,0,0,.6)}
#lbvideo{width:100%;max-height:72vh;display:block;background:#000}
.lb-nav{position:absolute;top:50%;transform:translateY(-50%);background:rgba(10,12,16,.75);color:#fff;border:1px solid #ffffff33;
 width:46px;height:46px;border-radius:50%;font-size:22px;cursor:pointer}
.lb-nav:hover{background:rgba(245,158,11,.85)}
#lbprev{left:12px}#lbnext{right:12px}
#lbclose{position:absolute;top:10px;right:10px;background:rgba(10,12,16,.75);color:#fff;border:1px solid #ffffff33;width:40px;height:40px;border-radius:50%;font-size:18px;cursor:pointer;z-index:2}
.lb-meta{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px 16px}
.lb-meta h3{margin:0 0 4px;font-size:15px;font-family:'JetBrains Mono',Consolas,monospace;word-break:break-all}
.lb-meta p{margin:4px 0;color:var(--dim);font-size:13px}
.lb-actions{margin-top:8px;display:flex;gap:8px;flex-wrap:wrap}
.lb-actions button{background:transparent;color:#eab308;border:1px solid #eab30866;font:700 12.5px 'Inter',sans-serif;border-radius:999px;padding:6px 14px;cursor:pointer}
.lb-actions button:hover{background:#eab30822}
#lbfallback{display:none;padding:26px;text-align:center;color:var(--dim)}
#lbfallback a{color:#f59e0b}
.newbadge{position:absolute;top:10px;right:10px;background:linear-gradient(90deg,#22c55e,#38bdf8);color:#06121f;font:800 11px 'Inter',sans-serif;letter-spacing:.08em;padding:4px 10px;border-radius:999px;box-shadow:0 4px 14px rgba(34,197,94,.45);z-index:3}
.upbadge{position:absolute;left:10px;bottom:10px;background:#22d3ee;color:#06202b;font:800 11px 'Inter',sans-serif;letter-spacing:.08em;padding:4px 10px;border-radius:999px;z-index:3}
.cardlink{margin-left:auto;color:#67e8f9;text-decoration:none;font:700 12px 'Inter',sans-serif}
.cardlink:hover{text-decoration:underline}
.card.newclip{border-color:#22c55e;animation:newpulse 2.2s ease-in-out 3}
@keyframes newpulse{0%,100%{box-shadow:0 0 0 1px #22c55e55,0 12px 34px -12px #22c55e77}50%{box-shadow:0 0 0 3px #22c55eaa,0 16px 44px -10px #22c55ecc}}
.newcount{color:#22c55e;font-family:'Inter',sans-serif;font-size:13px;font-weight:800;letter-spacing:.06em}
.delbtn{position:absolute;left:10px;bottom:10px;z-index:4;background:rgba(10,12,16,.78);color:#fff;border:1px solid #ffffff33;width:38px;height:38px;border-radius:50%;font-size:17px;cursor:pointer;opacity:0;transition:.18s}
.card:hover .delbtn{opacity:1}
.delbtn.armed{background:#ef4444;border-color:#ef4444;width:auto;border-radius:999px;padding:0 14px;font:800 12px 'Inter',sans-serif}
@media (hover:none){.delbtn{opacity:.92}}
.trash-btn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:999px;padding:8px 14px;cursor:pointer;font:700 14px 'Inter',sans-serif;transition:transform .2s}
.trash-btn:hover{transform:translateY(-1px)}
.trash-btn.lid-open{transform:scale(1.18) rotate(-7deg)}
.trash-btn.bump{animation:bump .6s ease}
@keyframes bump{0%{transform:scale(1)}35%{transform:scale(1.28) rotate(-8deg)}70%{transform:scale(1.12) rotate(5deg)}100%{transform:scale(1)}}
.card.trashing{animation:flytrash .78s ease-in forwards;z-index:60;position:relative;pointer-events:none}
@keyframes flytrash{25%{transform:translate(calc(var(--tx,0px)*.35),calc(var(--ty,0px)*.35)) scale(.6) rotate(-3deg);opacity:.96}100%{transform:translate(var(--tx,0px),var(--ty,0px)) scale(.07) rotate(7deg);opacity:0}}
.trash-panel{margin-top:10px;border:1px solid #ef444455;border-radius:10px;background:#1c1113;padding:10px 12px;display:flex;flex-direction:column;gap:8px}
.tp-note{margin:0;font-size:12px;color:#f87171}
.trashsel{font-size:12.5px;color:var(--dim);display:flex;gap:7px;align-items:center;cursor:pointer}
.trashsel input{width:16px;height:16px;accent-color:#ef4444}
.tr-restore{background:transparent;color:#4ade80;border:1px solid #22c55e66;font:700 12.5px 'Inter',sans-serif;border-radius:999px;padding:7px 14px;cursor:pointer}
.tr-purge{background:transparent;color:#f87171;border:1px solid #ef444466;font:700 12.5px 'Inter',sans-serif;border-radius:999px;padding:7px 14px;cursor:pointer}
.tr-restore:hover{background:#22c55e22}.tr-purge:hover{background:#ef444422}
.trash-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:14px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 12px;font-size:13px;color:var(--dim)}
.trash-actions button{background:var(--panel2);color:var(--txt);border:1px solid var(--line);font:700 12.5px 'Inter',sans-serif;border-radius:999px;padding:7px 14px;cursor:pointer}
.trash-actions button.danger{color:#f87171;border-color:#ef444466}
.trash-actions button:disabled{opacity:.4;cursor:default}
.trash-note{margin-left:auto;font-size:12px;color:var(--dim2)}
.lb-actions button.danger{color:#f87171;border-color:#ef444466}
.lb-actions button.danger:hover{background:#ef444422}
.lb-actions button.armed{background:#ef4444;color:#fff;border-color:#ef4444}
#confirmModal{position:fixed;inset:0;background:rgba(5,6,9,.82);backdrop-filter:blur(6px);z-index:80;display:none;align-items:center;justify-content:center}
#confirmModal.open{display:flex}
.cm-box{background:var(--panel2);border:1px solid #ef444466;border-radius:16px;padding:22px 24px;width:min(480px,92vw);box-shadow:0 30px 80px rgba(0,0,0,.6)}
.cm-box p{margin:0 0 16px;font-size:15px;line-height:1.5}
.cm-btns{display:flex;gap:10px;justify-content:flex-end}
.cm-btns button{font:700 13px 'Inter',sans-serif;border-radius:999px;padding:9px 18px;cursor:pointer;background:transparent;color:var(--txt);border:1px solid var(--line)}
.cm-btns button.danger{background:#ef4444;border-color:#ef4444;color:#fff}
::selection{background:#fb923c;color:#111}
::-webkit-scrollbar{width:11px;height:11px}
::-webkit-scrollbar-track{background:#0b0d12}
::-webkit-scrollbar-thumb{background:#2b3346;border-radius:8px;border:2px solid #0b0d12}
::-webkit-scrollbar-thumb:hover{background:#22d3ee}
.fbtn.has-new{border-color:#22c55e;animation:catpulse 2.2s ease-in-out infinite}
.fbtn.has-new::after{content:"";display:inline-block;width:8px;height:8px;border-radius:50%;background:#4ade80;margin-left:8px;vertical-align:2px;box-shadow:0 0 10px #4ade80}
@keyframes catpulse{0%,100%{box-shadow:0 0 0 1px #22c55e55,0 0 14px #22c55e44}50%{box-shadow:0 0 0 2px #22c55eaa,0 0 26px #22c55e88}}
section.cat-new h2{border-bottom-color:#22c55e66}
section.cat-new h2 .dot{animation:catpulse 2.2s ease-in-out infinite}
.newcount{background:rgba(34,197,94,.14);border:1px solid #22c55e55;border-radius:999px;padding:2px 10px;color:#4ade80}
#topbar{position:fixed;top:0;left:0;right:0;height:3px;z-index:120;opacity:0;transition:opacity .35s;pointer-events:none}
#topbar.show{opacity:1}
#topfill{height:100%;width:0;background:linear-gradient(90deg,#22c55e,#38bdf8,#a855f7);box-shadow:0 0 14px rgba(56,189,248,.75);transition:width .7s ease;position:relative;overflow:hidden}
#topfill::after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,transparent,rgba(255,255,255,.55),transparent);transform:translateX(-100%);animation:topshim 1.4s ease-in-out infinite}
@keyframes topshim{to{transform:translateX(100%)}}
.activity-pill{position:fixed;right:18px;bottom:18px;z-index:90;display:flex;gap:9px;align-items:center;background:rgba(17,21,30,.9);backdrop-filter:blur(10px);border:1px solid #22c55e55;border-radius:999px;padding:9px 16px;font:600 12.5px 'Inter',sans-serif;color:var(--txt);box-shadow:0 12px 34px rgba(0,0,0,.5)}
.activity-pill[hidden]{display:none!important}
.activity-pill .spin{width:14px;height:14px;border-radius:50%;border:2px solid rgba(34,197,94,.3);border-top-color:#4ade80;animation:spin .8s linear infinite;flex:none}
@keyframes spin{to{transform:rotate(360deg)}}
#activityPct{color:#4ade80;font-weight:800}
.wrap{counter-reset:sec}
section{counter-increment:sec}
h2::before{content:counter(sec,decimal-leading-zero);font-family:'JetBrains Mono',monospace;font-size:11px;font-weight:600;letter-spacing:.14em;color:var(--dim2)}
.thumbwrap::before,.thumbwrap::after{content:"";position:absolute;width:18px;height:18px;z-index:3;pointer-events:none;opacity:0;transition:opacity .25s}
.thumbwrap::before{top:8px;left:8px;border-top:2px solid var(--accent,#38bdf8);border-left:2px solid var(--accent,#38bdf8);border-top-left-radius:6px}
.thumbwrap::after{bottom:8px;right:8px;border-bottom:2px solid var(--accent,#38bdf8);border-right:2px solid var(--accent,#38bdf8);border-bottom-right-radius:6px}
.card:hover .thumbwrap::before,.card:hover .thumbwrap::after{opacity:.9}
.stats b{font-variant-numeric:tabular-nums}
:focus-visible{outline:2px solid #22d3ee;outline-offset:2px}
.wrap{max-width:none;padding:0}
.layout{display:grid;grid-template-columns:274px minmax(0,1fr);gap:26px;align-items:start;max-width:1560px;margin:0 auto;padding:20px 22px 60px}
.sidebar{position:sticky;top:16px;height:calc(100vh - 32px);overflow-y:auto;display:flex;flex-direction:column;gap:14px;padding:18px;border:1px solid var(--line);border-radius:20px;background:linear-gradient(180deg,rgba(255,255,255,.05),rgba(255,255,255,.015));backdrop-filter:blur(12px);box-shadow:0 24px 60px -30px rgba(0,0,0,.8)}
.brand{display:flex;gap:12px;align-items:center}
.logo-tile{width:46px;height:46px;flex:none;border-radius:13px;background:linear-gradient(135deg,#ff5a3c,#ffb020 55%,#22d3ee);display:grid;place-items:center;font-family:'Space Grotesk',sans-serif;font-weight:700;font-size:17px;color:#0b0d12;box-shadow:0 8px 24px -8px rgba(255,140,26,.55)}
.sidebar h1{font-size:21px;letter-spacing:.03em}
.brand-sub{margin:2px 0 0;font-size:11.5px;color:var(--dim);letter-spacing:.04em}
.sidebar .sort-btn{width:100%;padding:12px 16px;font-size:14px}
.side-label{margin:4px 0 0;font-family:'JetBrains Mono',monospace;font-size:10.5px;font-weight:600;letter-spacing:.22em;text-transform:uppercase;color:var(--dim2)}
.side-nav{display:flex;flex-direction:column;gap:6px}
.side-nav .fbtn{text-align:left;border-radius:12px;padding:10px 14px;display:flex;justify-content:space-between;align-items:center}
.sidebar .trash-btn{width:100%;text-align:left;padding:10px 14px;border-radius:12px}
.side-stats{border-top:1px solid var(--line);padding-top:12px;display:grid;gap:8px}
.sstat{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;color:var(--dim)}
.sstat b{color:var(--txt);font-family:'JetBrains Mono',monospace;font-size:12px;font-variant-numeric:tabular-nums}
.side-games{margin:2px 0 0;font-family:'JetBrains Mono',monospace;font-size:11px;line-height:1.7;color:var(--dim2)}
.side-foot{margin-top:14px;font-size:11.5px;line-height:1.65;color:var(--dim2)}
.side-foot-credit{margin-top:auto;font-size:11px;line-height:1.65;color:var(--dim2)}
.side-foot-credit a{color:var(--dim);text-decoration:none}
.side-foot-credit a:hover{color:#4ade80}
.kbd{display:inline-block;border:1px solid var(--line);border-bottom-width:2px;border-radius:5px;padding:0 5px;font-family:'JetBrains Mono',monospace;font-size:10.5px;color:var(--dim);background:rgba(255,255,255,.04)}
.content{min-width:0;padding-top:4px}
.mainbar{position:sticky;top:0;z-index:6;display:flex;gap:10px;align-items:center;background:rgba(10,13,20,.68);backdrop-filter:blur(16px) saturate(1.4);-webkit-backdrop-filter:blur(16px) saturate(1.4);box-shadow:0 12px 34px -18px rgba(0,0,0,.85);padding:12px 2px;margin-bottom:4px;border-bottom:1px solid var(--line)}
.mainbar #search{flex:1;min-width:160px}
@media (max-width:980px){
 .layout{grid-template-columns:1fr;padding:14px 14px 48px}
 .sidebar{position:static;height:auto;overflow:visible}
 .side-nav{flex-direction:row;flex-wrap:wrap}
 .side-nav .fbtn{flex:1 1 auto;justify-content:center}
 .side-foot{display:none}
}
.layout.collapsed{grid-template-columns:1fr}
.layout.collapsed .sidebar{display:none}
.layout.collapsed .content .grid{grid-template-columns:repeat(auto-fill,minmax(290px,1fr))}
.icon-btn{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:10px;width:38px;height:38px;font-size:17px;cursor:pointer;flex:none;line-height:1}
.icon-btn:hover{border-color:#3d465c}
.brand .icon-btn{margin-left:auto}
.side-nav .fbtn{border-left:3px solid var(--accent,#2a3040)}
.card{--accent:#38bdf8}
.pl-list{display:flex;flex-direction:column;gap:6px}
.pl-row{display:flex;gap:6px;align-items:stretch}
.pl-row .fbtn{flex:1;min-width:0;text-align:left;border-radius:12px;padding:10px 14px;display:flex;justify-content:space-between;align-items:center;border-left:3px solid var(--accent,#38bdf8)}
.color-swatch{position:relative;width:34px;flex:none;display:grid;place-items:center;border:1px solid var(--line);border-radius:12px;cursor:pointer;background:var(--panel2)}
.color-swatch input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer}
.swdot{width:15px;height:15px;border-radius:50%;background:var(--accent,#38bdf8);box-shadow:0 0 10px var(--accent,#38bdf8);pointer-events:none}
.pl-del{background:transparent;border:1px solid var(--line);color:var(--dim);border-radius:12px;width:34px;flex:none;cursor:pointer;font-size:13px}
.pl-del:hover{color:#f87171;border-color:#ef444466}
.pl-new{display:flex;gap:6px}
.pl-new input{flex:1;min-width:0;background:#0d0f14;color:var(--txt);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font:400 12.5px 'Inter',sans-serif;outline:none}
.pl-new button{background:transparent;color:#4ade80;border:1px solid #22c55e55;font:700 12.5px 'Inter',sans-serif;border-radius:10px;padding:8px 12px;cursor:pointer}
.favbtn{background:transparent;border:none;color:var(--dim2);font-size:16px;cursor:pointer;padding:2px 4px;line-height:1}
.favbtn.on{color:#fbbf24;text-shadow:0 0 12px rgba(251,191,36,.55)}
.lb-playlists{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.lb-playlists .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px 'Inter',sans-serif;border-radius:999px;padding:5px 12px;cursor:pointer}
.lb-playlists .chipbtn.on{color:#0b0d12;background:var(--accent,#38bdf8);border-color:transparent;font-weight:800}
#lbFav.on{color:#fbbf24;border-color:#fbbf2466}
.pl-row[draggable="true"]{cursor:grab}
.pl-row.dragging{opacity:.45}
.pl-row .grip{display:grid;place-items:center;color:var(--dim2);cursor:grab;padding:0 2px;font-size:13px;flex:none}
.pl-row.drag-before{box-shadow:inset 0 3px 0 0 var(--accent,#38bdf8)}
.pl-row.drag-after{box-shadow:inset 0 -3px 0 0 var(--accent,#38bdf8)}
*{cursor:url('assets/tung-cursor.png') 30 3, auto}
input,textarea,select{cursor:auto}
.nyan-wrap{margin-top:auto;text-align:center}
.side-foot{margin-top:0}
.nyan-cat{width:100%;max-width:212px;height:auto;border-radius:12px;border:1px solid var(--line);image-rendering:pixelated;display:block;margin:0 auto;background:#0a0c14}
.lb-share{margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.lb-share[hidden]{display:none!important}
.lb-share a{color:#67e8f9;font-family:'JetBrains Mono',monospace;font-size:12px;word-break:break-all}
.lb-share .lb-share-meta{color:var(--dim2);font-size:11.5px}
.lb-share .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px 'Inter',sans-serif;border-radius:999px;padding:5px 12px;cursor:pointer}
.lb-share{margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.lb-share[hidden]{display:none!important}
.lb-share a{color:#67e8f9;font-family:'JetBrains Mono',monospace;font-size:12px;word-break:break-all}
.lb-share .lb-share-meta{color:var(--dim2);font-size:11.5px}
.lb-share .chipbtn{background:transparent;color:var(--dim);border:1px solid var(--line);font:600 12px 'Inter',sans-serif;border-radius:999px;padding:5px 12px;cursor:pointer}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}html{scroll-behavior:auto}}
</style></head><body><div id="topbar"><div id="topfill"></div></div><canvas id="bgfx" aria-hidden="true"></canvas><div class="wrap"><div class="layout">
<aside class="sidebar">
<div class="brand"><div class="logo-tile">CV</div><div><h1>CLIP VAULT</h1><p class="brand-sub">personal clip archive · sorted by game &amp; date</p></div><button id="sidebarHide" class="icon-btn" type="button" title="Collapse sidebar">‹</button></div>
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
<button id="trashBtn" class="trash-btn" type="button" title="Trash — deleted clips land here first (auto-deleted after 30 days)">🗑 Trash <span id="trashCount">__TRASHCOUNT__</span></button>
<div class="side-stats">
<div class="sstat"><span>Clips</span><b>__TOTAL__</b></div>
<div class="sstat"><span>Footage</span><b>__RUNTIME__</b></div>
<div class="sstat"><span>On disk</span><b>__SIZE__</b></div>
<div class="sstat"><span>Free space</span><b id="freeSpace">__FREE__</b></div>
<p class="side-games">__GAMES__</p>
</div>
<div class="nyan-wrap"><img class="nyan-cat" src="assets/nyan-cat.gif" alt="Nyan Cat"></div>
<p class="side-foot">OBS → _inbox → Sort button.<br>Unclear clips wait in Review.<br><span class="kbd">/</span> search · <span class="kbd">←</span><span class="kbd">→</span> in player</p>
<p class="side-foot-credit"><a href="https://github.com/ParaNyx" target="_blank" rel="noopener">Made by ParaNyx 🪵</a><br>Clip Vault v__VERSION__</p>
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
<footer>Posters are a representative frame chosen from each clip. Raw masters are untouched — playback uses the original files. Full record lives in library.json; human-readable mapping in descriptions.csv. Record OBS straight into _inbox, then hit Sort inbox in the sidebar to file new clips and refresh this page (needs the page served via the Clip Vault shortcut; Sort-New-Clips.cmd in the ClipVault root remains as an emergency fallback).</footer>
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
   <div id="lbfallback"><p>This browser can't play this file's codec directly (common for 4K HEVC montages in some browsers).</p>
   <p><a id="lbfilelink" href="#">Open / download the original file instead</a></p></div>
   <button class="lb-nav" id="lbprev" title="Previous (←)">‹</button>
   <button class="lb-nav" id="lbnext" title="Next (→)">›</button>
  </div>
  <div class="lb-meta"><h3 id="lbtitle"></h3><p id="lbmeta"></p><p id="lbdesc"></p><div id="lbPlaylists" class="lb-playlists"></div><div id="lbShareBox" class="lb-share" hidden></div>
   <div class="lb-actions"><button id="lbsendreview" type="button">Send to review</button><button id="lbFav" type="button">☆ Favorite</button><button id="lbShare" type="button">🔗 Share</button><button id="lbdelete" type="button" class="danger">🗑 Delete</button><button id="lbrestore" type="button">Restore from trash</button><button id="lbpurge" type="button" class="danger">Delete forever</button></div>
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
  const groupedView = sortMode==='grouped' && !q && (game==='All' || !(game==='Favorites'||game==='Uploaded'||game==='Review'||game==='Trash'||game.startsWith('Playlist:')));
  document.querySelectorAll('.day-head').forEach(h=>{ h.style.display = groupedView ? '' : 'none'; });
  viscount.textContent = 'Showing '+n+' of '+cards.length;
  document.getElementById('noresults').style.display = (n || placeholderShown) ? 'none' : 'block';
}
document.querySelectorAll('.fbtn').forEach(b=>b.addEventListener('click',()=>{
  document.querySelectorAll('.fbtn').forEach(x=>x.classList.remove('active'));
  b.classList.add('active'); game=b.dataset.filter; apply();
  if(game!=='All') markCategorySeen(game);
}));
const searchEl=document.getElementById('search');
searchEl.addEventListener('input',e=>{q=e.target.value.toLowerCase().trim(); apply();});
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
}
function markCategorySeen(cat){
  if(!cat || !LAST_SORT_TS) return;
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
async function submitReview(payload, btn, doneLabel, alreadyBusy){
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
    setTimeout(()=>reloadFresh(),400);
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
    const r=await fetch('/api/disk-status'); const j=await r.json();
    const el=document.getElementById('freeSpace');
    if(el && j.free_gb) el.textContent=j.free_gb;
  }catch(e){}
}
refreshDiskFree();
cards.forEach(card=>{
  const fb=card.querySelector('.favbtn');
  if(fb) fb.addEventListener('click',e=>{
    e.stopPropagation();
    submitReview({action:'favorite_toggle', id:+card.dataset.id}, fb, 'Favorite updated');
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
        setTimeout(()=>reloadFresh(), isRedescribe?4000:700);
      } else if(sj.status==='failed'){
        stopSortPolling(); setSortUI(false, 0, '');
        sortBtn.disabled=false; refreshInboxLabel();
        const _rb=document.getElementById('redescribeBtn'); if(_rb) _rb.disabled=false;
        showToast('Job failed (exit '+sj.exit_code+'). Log: _tools/runs/website-sort-*.log or website-redescribe-*.log.', true);
      }
    }catch(e){ /* keep polling */ }
  };
  tick(); sortPoll=setInterval(tick,2000);
}
async function refreshInboxLabel(){
  if(!location.protocol.startsWith('http')){ sortBtn.textContent='⇓ Sort inbox (via Clip Vault shortcut)'; return; }
  try{
    const r=await fetch('/api/inbox-status'); const j=await r.json();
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
    const r=await fetch('/api/update-status'+(force?'?force=1':''));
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
  nBox.textContent=j.whats_new||'';
  nToggle.hidden=!j.whats_new;
  nBox.hidden=true;
  nToggle.textContent="What's new ▸";
  document.getElementById('updatePill').hidden=false;
}
function pollForServerRestart(){
  let tries=0;
  const t=setInterval(async()=>{
    tries++;
    try{ const r=await fetch('/api/update-status'); if(r.ok){ clearInterval(t); try{ sessionStorage.setItem('cv_just_updated', lastUpdate ? lastUpdate.latest_version : '1'); }catch(e){} reloadFresh(); } }catch(e){}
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
      lbShare=document.getElementById('lbShare'), lbShareBox=document.getElementById('lbShareBox');
let current=null; let currentShares=[];
function mediaUrl(rel){ return location.protocol.startsWith('http') ? '/media/'+rel : '../CLIPS/'+rel; }
function renderShares(list){
  lbShareBox.innerHTML='';
  if(!list||!list.length){ lbShareBox.hidden=true; return; }
  lbShareBox.hidden=false;
  const s=list[0];
  const a=document.createElement('a'); a.href=s.url; a.target='_blank'; a.rel='noopener'; a.textContent='🔗 '+s.url;
  const cp=document.createElement('button'); cp.type='button'; cp.className='chipbtn'; cp.textContent='Copy link';
  cp.addEventListener('click',async()=>{ try{ await navigator.clipboard.writeText(s.url); showToast('Share link copied.'); }catch(e){ showToast(s.url); } });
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
            if(!current.querySelector('.upbadge')){ const b=document.createElement('span'); b.className='upbadge'; b.textContent='🔗 LINKED'; const tw=current.querySelector('.thumbwrap'); if(tw) tw.appendChild(b); }
            if(!current.querySelector('.cardlink') && job.share.url){ const a=document.createElement('a'); a.className='cardlink'; a.href=job.share.url; a.target='_blank'; a.rel='noopener'; a.title=job.share.url; a.textContent='🔗 Link'; const mt=current.querySelector('.meta'); if(mt) mt.appendChild(a); }
            if(!wasUploaded){ const upBtn=document.querySelector('.fbtn[data-filter="Uploaded"]'); if(upBtn){ const m=upBtn.textContent.match(/\\((\\d+)\\)/); if(m) upBtn.textContent='☁ Uploaded ('+(+m[1]+1)+')'; } }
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
        submitReview({action: isOn?'playlist_remove':'playlist_add', id:+card.dataset.id, playlist_id:pl.id}, chip, 'Playlist updated');
      });
      plWrap.appendChild(chip);
    });
  }
  flink.href=mediaUrl(card.dataset.video);
  vid.src=mediaUrl(card.dataset.video);
  lb.classList.add('open');
  vid.play().catch(()=>{});
}
function closeLb(){ lb.classList.remove('open'); vid.pause(); vid.removeAttribute('src'); vid.load(); current=null; }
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
  setTimeout(()=>submitReview({action:'send_to_review', id:clipId, reason:'sent to review from website'}, sendBtn, 'Moved to review'), 300);
});
lbDelete.addEventListener('click',()=>{
  if(!current) return;
  if(!armConfirm(lbDelete,'Confirm delete?')) return;
  const card=current; closeLb();
  card.scrollIntoView({block:'center'});
  setTimeout(()=>animateToTrash(card, ()=>submitReview({action:'delete', id:+card.dataset.id}, lbDelete, 'Moved to trash')),220);
});
lbRestore.addEventListener('click',()=>{
  if(!current) return;
  const clipId=+current.dataset.id;
  releaseVideo();
  setTimeout(()=>submitReview({action:'restore', id:clipId}, lbRestore, 'Restored'), 300);
});
lbPurge.addEventListener('click',async ()=>{
  if(!current) return;
  const ok=await confirmModal('Permanently delete "'+current.dataset.title+'"? This cannot be undone.','Delete forever');
  if(ok){ const clipId=+current.dataset.id; releaseVideo(); setTimeout(()=>submitReview({action:'purge', id:clipId}, lbPurge, 'Deleted forever'), 300); }
});
lbFav.addEventListener('click',()=>{
  if(!current) return;
  submitReview({action:'favorite_toggle', id:+current.dataset.id}, lbFav, 'Favorite updated');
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
lb.addEventListener('click',e=>{ if(e.target===lb) closeLb(); });
vid.addEventListener('error',()=>{ vid.style.display='none'; fb.style.display='block'; },true);
document.addEventListener('keydown',e=>{
  if(lb.classList.contains('open')){
    if(e.key==='Escape') closeLb();
    if(e.key==='ArrowLeft') step(-1);
    if(e.key==='ArrowRight') step(1);
    return;
  }
  if(e.key==='/' && document.activeElement!==searchEl){ e.preventDefault(); searchEl.focus(); }
  if(e.key==='Escape' && document.activeElement===searchEl){ searchEl.value=''; q=''; apply(); searchEl.blur(); }
});
// ---- interactive background: dot grid warped by the mouse ----
(function(){
  const cv=document.getElementById('bgfx'); if(!cv) return;
  const ctx=cv.getContext('2d');
  const reduced=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const SP=38, R=175;
  let W=0,H=0,cols=0,rows=0,pts=[],raf=null;
  const mouse={x:-9999,y:-9999};
  function resize(){
    const dpr=Math.min(window.devicePixelRatio||1,1.5);
    W=window.innerWidth; H=window.innerHeight;
    cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr);
    ctx.setTransform(dpr,0,0,dpr,0,0);
    cols=Math.ceil(W/SP)+1; rows=Math.ceil(H/SP)+1; pts=[];
    for(let y=0;y<rows;y++){ const row=[]; for(let x=0;x<cols;x++) row.push({bx:x*SP,by:y*SP,x:x*SP,y:y*SP,vx:0,vy:0}); pts.push(row); }
    step();
  }
  function step(){
    ctx.clearRect(0,0,W,H);
    if(mouse.x>-1000){
      const g=ctx.createRadialGradient(mouse.x,mouse.y,0,mouse.x,mouse.y,R);
      g.addColorStop(0,'rgba(56,189,248,0.12)'); g.addColorStop(1,'rgba(56,189,248,0)');
      ctx.fillStyle=g; ctx.beginPath(); ctx.arc(mouse.x,mouse.y,R,0,6.2832); ctx.fill();
    }
    for(let y=0;y<rows;y++) for(let x=0;x<cols;x++){
      const p=pts[y][x];
      const dx=p.x-mouse.x, dy=p.y-mouse.y, d2=dx*dx+dy*dy;
      let fx=0, fy=0;
      if(d2<R*R && d2>0.01){ const d=Math.sqrt(d2), f=(1-d/R)*1.8; fx=dx/d*f; fy=dy/d*f; }
      p.vx+=(p.bx-p.x)*0.055+fx; p.vy+=(p.by-p.y)*0.055+fy;
      p.vx*=0.82; p.vy*=0.82; p.x+=p.vx; p.y+=p.vy;
    }
    ctx.lineWidth=1;
    for(let y=0;y<rows;y++) for(let x=0;x<cols;x++){
      const p=pts[y][x];
      const disp=Math.min(1, Math.hypot(p.x-p.bx,p.y-p.by)/26);
      ctx.strokeStyle='rgba(125,230,255,'+(0.05+disp*0.38).toFixed(3)+')';
      ctx.beginPath();
      if(x+1<cols){ const q=pts[y][x+1]; ctx.moveTo(p.x,p.y); ctx.lineTo(q.x,q.y); }
      if(y+1<rows){ const q=pts[y+1][x]; ctx.moveTo(p.x,p.y); ctx.lineTo(q.x,q.y); }
      ctx.stroke();
      ctx.fillStyle='rgba(190,242,255,'+(0.32+disp*0.65).toFixed(3)+')';
      ctx.beginPath(); ctx.arc(p.x,p.y, disp>0.04?1.9:1.1, 0, 6.2832); ctx.fill();
    }
  }
  function loop(){ step(); raf=requestAnimationFrame(loop); }
  function start(){ if(raf===null && !reduced) raf=requestAnimationFrame(loop); }
  function stop(){ if(raf!==null){ cancelAnimationFrame(raf); raf=null; } }
  window.addEventListener('resize', resize);
  window.addEventListener('pointermove', e=>{ mouse.x=e.clientX; mouse.y=e.clientY; if(reduced) step(); }, {passive:true});
  document.addEventListener('pointerleave', ()=>{ mouse.x=-9999; mouse.y=-9999; });
  document.addEventListener('visibilitychange', ()=>{ if(document.hidden) stop(); else start(); });
  resize();
  start();
})();
</script></body></html>
"""

    games_label = " · ".join(f"{g} {counts[g]}" for g in present if g != "Review")
    if counts.get("Review"):
        games_label += f" · Review {counts['Review']}"
    page = (page
        .replace("__FONTFACES__", font_faces())
        .replace("__TOTAL__", str(len(display)))
        .replace("__VERSION__", VERSION)
        .replace("__RUNTIME__", runtime_txt)
        .replace("__SIZE__", fmt_size(total_size))
        .replace("__GAMES__", games_label)
        .replace("__FILTERS__", filter_btns)
        .replace("__TRASHCOUNT__", str(len(trashed)))
        .replace("__PLAYLIST_BUTTONS__", playlist_buttons)
        .replace("__PLAYLISTDATA__", json_for_html(playlist_data))
        .replace("__FREE__", f"{shutil.disk_usage(ROOT).free/1e9:.1f} GB")
        .replace("__LASTSORT__", json_for_html(last_ts))
        .replace("__LASTSORTLABEL__", json_for_html(last_label))
        .replace("__SECTIONS__", "".join(sections_html)))

    tmp_out = PROJECT/"index.html.tmp"
    out = PROJECT/"index.html"
    tmp_out.write_text(page, encoding="utf-8")
    os.replace(tmp_out, out)

    csv_path = PROJECT/"descriptions.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id","game","status","filename","rel_path","date","duration_s","size_bytes","slug","description","poster_pct","review_reason","trashed_at"])
        for c in sorted(clips, key=lambda x: x["id"]):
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
