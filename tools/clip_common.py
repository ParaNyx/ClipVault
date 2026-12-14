"""Shared routing helpers for the clip-library tools."""
import os, re, shutil
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent  # repo root (e.g. <repo>)
_sibling = PROJECT.parent/"CLIPS"
LIBRARY = Path(os.environ.get("CLIPVAULT_LIBRARY") or (_sibling if _sibling.is_dir() else PROJECT)).resolve()
ROOT = LIBRARY  # media library root (legacy alias used for clip paths)
TOOLS = PROJECT/"tools"

VERSION = "1.3.0"


def parse_version(text):
    """Parse 'v1.2.3' / '1.2.3' into (1, 2, 3); return None if not numeric dotted."""
    s = (text or "").strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    parts = s.split(".")
    if not parts or any(not p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def is_newer_version(latest, current=VERSION):
    a, b = parse_version(latest), parse_version(current)
    if a is None or b is None:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def pick_release_asset(assets):
    """Pick the downloadable ClipVault zip asset from a release's assets list."""
    cands = [a for a in (assets or [])
             if str(a.get("name", "")).lower().startswith("clipvault-")
             and str(a.get("name", "")).lower().endswith(".zip")]
    return cands[0] if cands else None


def description_ok(desc):
    """Sorted-clip descriptions must be substantive but not rambling."""
    words = (desc or "").split()
    return len(desc or "") >= 20 and len(words) <= 35


def parse_sha256sums(text):
    """Parse SHA256SUMS.txt content into {filename: hexdigest}."""
    out = {}
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and len(parts[0]) == 64:
            digest, name = parts[0].lower(), parts[-1].lstrip("*")
            out[name] = digest
    return out


def safe_github_url(url, prefix="https://github.com/"):
    """Return url only if it is an https GitHub URL with the given prefix."""
    if isinstance(url, str) and url.startswith(prefix):
        return url
    return None
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
GAMES = {"DayZ", "Rob Run", "Wardogs", "Montages", "Desktop"}

RESERVED_GAMES = {"unknown", "review", "trash", "new", "favorites", "all",
                  "_inbox", "_review", "_trash", "_tools", "_thumbs", "_assets",
                  "tools", "thumbs", "assets"}
_CANONICAL = {"dayz": "DayZ", "rob run": "Rob Run", "rob-run": "Rob Run", "robrun": "Rob Run",
              "wardogs": "Wardogs", "montages": "Montages", "desktop": "Desktop"}

def sanitize_game_name(name):
    if not isinstance(name, str):
        return ""
    s = re.sub(r"\s+", " ", name).strip().rstrip(".").strip()
    return s[:40].strip()

def canonical_game(name):
    s = sanitize_game_name(name)
    return _CANONICAL.get(s.lower(), s)

def valid_game_name(name):
    s = sanitize_game_name(name)
    if not (2 <= len(s) <= 40):
        return False
    if s.lower() in RESERVED_GAMES:
        return False
    if any(ord(ch) < 32 for ch in s):
        return False
    if any(ch in '<>:"/\\|?*' for ch in s):
        return False
    return any(ch.isalpha() for ch in s)

def game_prefix(name):
    return re.sub(r"[^A-Za-z0-9]", "", name or "") or "Clip"

def dest_for(game, montage_of, dt, slug, ext):
    stamp = dt.strftime("%Y-%m-%d_%H-%M-%S")
    month = dt.strftime("%Y-%m")
    game = canonical_game(game) if game else game
    if game == "DayZ":
        folder, name = "DayZ", f"DayZ_{stamp}_{slug}{ext}"
    elif game == "Rob Run":
        folder, name = "Rob Run", f"RobRun_{stamp}_{slug}{ext}"
    elif game == "Wardogs":
        folder, name = "Wardogs", f"Wardogs_{stamp}_{slug}{ext}"
    elif game == "Montages":
        mof = canonical_game(montage_of) if montage_of else ""
        if not mof:
            return None
        folder, name = "Montages", f"Montage-{game_prefix(mof)}_{stamp}_{slug}{ext}"
    elif game == "Desktop":
        folder, name = "Desktop", f"Desktop_{stamp}_{slug}{ext}"
    elif game and valid_game_name(game):
        folder, name = game, f"{game_prefix(game)}_{stamp}_{slug}{ext}"
    else:
        return None
    return ROOT/folder/month/name

def unique_dest(dest):
    if not dest.exists():
        return dest
    i = 2
    while True:
        cand = dest.with_name(f"{dest.stem}-{i}{dest.suffix}")
        if not cand.exists():
            return cand
        i += 1

def move_file(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        src.rename(dest)
    except OSError:
        shutil.move(str(src), str(dest))

def fingerprint(size, duration):
    return f"{size}:{round(duration)}"

def sanitize_text(s):
    """Normalize free text to plain ASCII so it displays correctly everywhere
    (browsers, Excel, consoles): em/en dashes -> hyphen, smart quotes -> straight,
    ellipsis -> ..., replacement chars -> -, collapse whitespace."""
    if not s:
        return s or ""
    # repair mojibake first (UTF-8 punctuation mis-decoded as cp1252, e.g. â€”)
    s = (s.replace("\u00e2\u20ac\u201d", " - ").replace("\u00e2\u20ac\u201c", "-")
           .replace("\u00e2\u20ac\u00a6", "...").replace("\u00e2\u20ac\u2122", "'")
           .replace("\u00e2\u20ac\u00b9", ","))
    s = (s.replace("\u2014", " - ").replace("\u2013", "-")
           .replace("\u2018", "'").replace("\u2019", "'")
           .replace("\u201c", '"').replace("\u201d", '"')
           .replace("\u2026", "...").replace("\ufffd", "-"))
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+-\s+", " - ", s)
    s = re.sub(r"-\s+-\s+", "- ", s)
    return s

def write_last_sort(ids, label):
    """Record which clips were just sorted/restored so the index can badge them NEW."""
    import json
    from datetime import datetime
    if not ids:
        return
    data = {"ts": datetime.now().isoformat(timespec="seconds"), "ids": list(ids), "label": label}
    out = TOOLS/"last-sort.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
