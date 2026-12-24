"""Shared routing helpers for the clip-library tools."""
import glob, json, os, re, shutil, statistics, subprocess, threading, time, uuid
from pathlib import Path

# Windows console-flash fix: console-subsystem children (python.exe,
# ffmpeg/ffprobe, opencode-cli) spawned by a server that itself has no
# console (e.g. relaunched detached by the updater) each allocate a new
# visible console window unless CREATE_NO_WINDOW is passed. Every
# subprocess.run/Popen site in tools/*.py passes
# creationflags=NO_WINDOW_FLAGS, except the two detached-updater handoffs
# (CREATE_NEW_PROCESS_GROUP|DETACHED_PROCESS), which have no console by
# construction and must not stack CREATE_NO_WINDOW. 0 elsewhere (POSIX has
# no creationflags semantics and subprocess rejects unknown flags there).
NO_WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
NO_WINDOW_KWARGS = {"creationflags": NO_WINDOW_FLAGS}

PROJECT = Path(__file__).resolve().parent.parent  # repo root (e.g. <repo>)
_sibling = PROJECT.parent/"CLIPS"
LIBRARY = Path(os.environ.get("CLIPVAULT_LIBRARY") or (_sibling if _sibling.is_dir() else PROJECT)).resolve()
ROOT = LIBRARY  # media library root (legacy alias used for clip paths)
TOOLS = PROJECT/"tools"

VERSION = "1.4.7"

# In-process library lock (1.4.4): serializes load->mutate->write sections
# of library.json between threads of ONE server process (trim registration,
# review apply, share save). It is a threading lock only -- it gives no
# protection against a separate process (CLI tools in another process do
# not share it); cross-process writers must reload-and-merge before writing
# (trim registration and the sorter merge-back do). RLock so a caller
# already holding it (e.g. serve_index's LOCK-ordered review path) may nest.
LIBRARY_LOCK = threading.RLock()


_GYAN_PKG_RE = re.compile(r"^gyan\.ffmpeg[_\-](\d+(?:\.\d+)+)(?:[_\-.]|$)", re.IGNORECASE)
# A Packages-tier candidate is only plausible when the exact exe is a
# regular file of at least this size; touched/planted stub files lose.
WINGET_PACKAGE_MIN_EXE_BYTES = 1 * 1024 * 1024


def _winget_package_version(package_name):
    """Parsed version tuple from a STRICT Gyan.FFmpeg WinGet package name.

    `Gyan.FFmpeg_7.1.1_x64...` -> (7, 1, 1). Only names of the form
    `Gyan.FFmpeg_<semver>...` parse; anything else (including the real
    Source-layout `Gyan.FFmpeg_Microsoft.Winget.Source_...` dir, and
    look-alike planted names such as `ZZZ.Attacker_9.9`) is unparseable
    and belongs to the remaining-Packages tier (see find_tool).
    """
    if not isinstance(package_name, str):
        return None
    m = _GYAN_PKG_RE.match(package_name)
    if not m:
        return None
    parts = m.group(1).split(".")
    if any(len(p) > 9 for p in parts):
        return None
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def _is_plausible_package_exe(cand):
    try:
        return cand.is_file() and cand.stat().st_size >= WINGET_PACKAGE_MIN_EXE_BYTES
    except OSError:
        return False


def find_tool(name, project=None, localappdata=None, home=None):
    """Locate an external tool (ffmpeg/ffprobe) without trusting PATH alone.

    A server launched from the desktop shortcut inherits the environment
    block of whatever launched it (e.g. a long-running Explorer), which
    can predate the PATH entry winget added for Gyan.FFmpeg - so PATH must
    not be the only place we look. Search order (1.4.5 tiers): PATH,
    WinGet Links, WinGet Packages with STRICT `Gyan.FFmpeg_<semver>`
    names sorted by parsed version descending, known install dirs
    (Program Files, C:\\ffmpeg\\bin, scoop, chocolatey), the remaining/
    unparseable Packages dirs, bundled project folders, then CapCut
    (incl. recursive) and JianyingPro installs. Packages-tier
    candidates additionally need the exact exe to be a regular file of
    plausible size (>= 1 MB), so tiny planted stubs lose to every later
    tier. The exact `<name>.exe` file must exist at a filesystem
    candidate. `project`/`localappdata`/`home` are overridable for tests.
    Raises RuntimeError with an actionable message when nothing is found.
    """
    exe = f"{name}.exe" if os.name == "nt" and not name.lower().endswith(".exe") else name
    w = shutil.which(name)
    if w:
        return w
    proj = Path(project) if project else PROJECT
    lad = Path(localappdata) if localappdata else Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
    home_p = Path(home) if home else Path.home()
    program_files = [Path(os.environ.get("ProgramFiles") or r"C:\Program Files"),
                     Path(os.environ.get("ProgramW6432") or r"C:\Program Files"),
                     Path(r"C:\Program Files (x86)")]
    dirs = []
    # WinGet shims first: the Links dir is winget-managed and beats any
    # package folder a writer to the Packages dir might plant.
    dirs.append(lad / "Microsoft/WinGet/Links" / exe)
    # WinGet packages (Gyan.FFmpeg installs under Packages\...\bin and only
    # reliably reach PATH entries of *new* process lineages). STRICT tier:
    # only `Gyan.FFmpeg_<semver>` package names, sorted by parsed version
    # descending -- never reverse-lexicographic path order, which let a
    # planted `ZZZ...` folder win over the real install. Every Packages
    # candidate needs a plausible exe size (>= 1 MB); the strict tier is
    # followed by the known dirs, and the remaining/unparseable Packages
    # dirs only after them (but still before bundled folders), so a
    # planted-only or tiny stub package can no longer beat system or
    # bundled installs.
    packages_root = lad / "Microsoft/WinGet/Packages"
    pkg_cands = []
    for pat in (str(packages_root / "*" / "*" / "bin" / exe),
                str(packages_root / "*" / "*" / exe),
                str(packages_root / "*" / exe)):
        pkg_cands.extend(Path(p) for p in glob.glob(pat))

    def _pkg_name(cand):
        try:
            return cand.relative_to(packages_root).parts[0]
        except (ValueError, IndexError):
            return cand.parent.name

    strict_pkgs = []    # (version tuple, path str, cand)
    remaining_pkgs = []
    seen_pkg = set()
    for cand in pkg_cands:
        k = str(cand).lower()
        if k in seen_pkg:
            continue
        seen_pkg.add(k)
        if not _is_plausible_package_exe(cand):
            continue
        ver = _winget_package_version(_pkg_name(cand))
        if ver:
            strict_pkgs.append((ver, str(cand), cand))
        else:
            remaining_pkgs.append(cand)

    def _ver_pad(ver):
        return tuple(ver) + (0,) * max(0, 4 - len(ver))

    for _ver, _path, cand in sorted(strict_pkgs,
                                    key=lambda t: (_ver_pad(t[0]), t[1]),
                                    reverse=True):
        dirs.append(cand)
    # Other known install locations (system-side, before bundled folders).
    for pf in program_files:
        dirs.append(pf / "ffmpeg/bin" / exe)
    dirs.append(Path(r"C:\ffmpeg\bin") / exe)
    dirs.append(lad / "Programs/ffmpeg/bin" / exe)
    dirs.append(home_p / "scoop/apps/ffmpeg/current/bin" / exe)
    dirs.append(home_p / "scoop/shims" / exe)
    dirs.append(Path(r"C:\ProgramData\chocolatey\bin") / exe)
    # Remaining/unparseable Packages dirs (incl. the real Source-layout
    # `Gyan.FFmpeg_Microsoft.Winget.Source_...` package): after the known
    # dirs, before bundled folders. Size floor already applied above.
    for cand in sorted(remaining_pkgs, key=lambda c: str(c), reverse=True):
        dirs.append(cand)
    # Bundled with the project (portable installs that ship their own
    # tools) -- only when no system-side install was found above. Bare
    # `tools/<exe>` / `_tools/<exe>` spots are deliberately not searched.
    for base in (proj / "tools" / "ffmpeg" / "bin", proj / "tools" / "ffmpeg",
                 proj / "ffmpeg" / "bin", proj / "ffmpeg",
                 proj / "_tools" / "ffmpeg" / "bin", proj / "_tools" / "ffmpeg"):
        dirs.append(base / exe)
    # CapCut (and its Chinese sibling JianyingPro): version folders directly
    # under Apps, plus a recursive pass in case the binary sits deeper.
    for root_name in ("CapCut", "JianyingPro"):
        apps = lad / root_name / "Apps"
        dirs.extend(Path(p) for p in sorted(glob.glob(str(apps / "*" / exe)), reverse=True))
        dirs.extend(Path(p) for p in sorted(glob.glob(str(apps / "**" / exe), recursive=True), reverse=True))
    seen = set()
    for cand in dirs:
        key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    raise RuntimeError(
        f"{name} not found (searched PATH, bundled tools/ffmpeg, WinGet, "
        f"known install dirs and CapCut Apps) - install ffmpeg via winget "
        f"(winget install Gyan.FFmpeg) or put {exe} on PATH, then restart "
        f"the Clip Vault server")


def parse_version(text):
    """Parse 'v1.2.3' / '1.2.3' into (1, 2, 3); return None if not numeric dotted.

    Non-string input and components longer than 9 digits are rejected
    (None) instead of raising: a hostile/malformed upstream response
    (e.g. a 5000-digit component exceeds int()'s digit limit) must never
    crash the update handler.
    """
    if not isinstance(text, str):
        return None
    s = text.strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    parts = s.split(".")
    if not parts or any(not p.isdigit() or len(p) > 9 for p in parts):
        return None
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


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
    cands = [a for a in (assets or []) if isinstance(a, dict)
             and str(a.get("name", "")).lower().startswith("clipvault-")
             and str(a.get("name", "")).lower().endswith(".zip")]
    return cands[0] if cands else None


def description_ok(desc):
    """Sorted-clip descriptions must be substantive but not rambling."""
    words = (desc or "").split()
    return len(desc or "") >= 20 and len(words) <= 35

def pick_audio_peaks(levels_by_ts, duration, limit=3, avoid=(), avoid_radius=3.0, min_separation=5.0):
    """Select standout audio moments from (timestamp, peak dB) pairs.

    Silent tracks (no finite levels, or a maximum below -60 dB) yield
    no peaks -- clips recorded without usable audio would otherwise
    get arbitrary 'loudest' frames. A peak must also stand at least
    8 dB above the clip's median level so constant hum/music does not
    produce frames. Returns up to `limit` timestamps, at least
    `min_separation` seconds apart, sorted ascending. Timestamps in
    `avoid` (existing frame times) are skipped during selection when
    within `avoid_radius` seconds, so slots are not wasted on peaks a
    base/dense frame already covers. Short clips pass smaller radii /
    separations so the fixed windows do not swallow every moment.
    """
    vals = [(t, v) for t, v in (levels_by_ts or [])
            if v is not None and v > -900 and 0 < t < duration]
    if not vals:
        return []
    levels = [v for _t, v in vals]
    if max(levels) < -60:
        return []
    floor = statistics.median(levels) + 8
    vals.sort(key=lambda kv: kv[1], reverse=True)
    picked = []
    for t, v in vals:
        if v < floor:
            continue
        if any(abs(t - a) < avoid_radius for a in avoid):
            continue
        if all(abs(t - p) >= min_separation for p in picked):
            picked.append(t)
        if len(picked) >= limit:
            break
    return sorted(picked)


def release_whats_new(body, limit=1200):
    """Plain-text 'What's new' excerpt from a GitHub release body.

    Picks the bullet list under a "What's new" heading when present,
    otherwise the first bullet list; falls back to the first summary
    lines. Markdown bold/link syntax is stripped -- the UI renders
    the result as text only.
    """
    raw_lines = (body or "").splitlines()

    def clean(s):
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        return s.replace("**", "").strip()

    def collect_bullets(start):
        picked = []
        for line in raw_lines[start:]:
            s = line.strip()
            if s.startswith("- "):
                item = clean(s[2:])
                if item:
                    picked.append(item)
            elif s and picked:
                break
        return picked

    heading = None
    for i, line in enumerate(raw_lines):
        low = line.lower()
        if "what's new" in low or "what’s new" in low:
            heading = i
            break
    bullets = collect_bullets(heading + 1) if heading is not None else []
    if not bullets:
        for i, line in enumerate(raw_lines):
            if line.strip().startswith("- "):
                bullets = collect_bullets(i)
                break
    if bullets:
        text = "\n".join(f"- {b}" for b in bullets)
    else:
        picked = []
        for line in raw_lines:
            s = clean(line)
            if not s or s.startswith("#"):
                continue
            if s.startswith(("Installing", "Verify:", "Requirements:")):
                continue
            picked.append(s)
            if len(picked) >= 3:
                break
        text = " ".join(picked)
    if len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        text = text[:cut if cut > 0 else limit].rstrip() + "…"
    return text.strip()


def group_release_notes(releases, current_version=VERSION, latest_version=None,
                        per_group_limit=600, max_groups=15):
    """Group intervening stable release notes by version for a multi-version
    jump (current -> latest). Returns [{version, notes}, ...] in ascending
    version order, including only releases newer than `current_version` and
    not newer than `latest_version` (when given). Drafts, prereleases,
    unparseable tags, duplicates and empty notes are skipped. When more
    than `max_groups` qualify, only the most recent ones are kept.
    """
    picked, seen = [], set()
    for rel in releases or []:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        version = tag[1:] if tag[:1] in ("v", "V") else tag
        parsed = parse_version(version)
        if parsed is None or version.lower() in seen:
            continue
        seen.add(version.lower())
        if not is_newer_version(version, current_version):
            continue
        if latest_version and is_newer_version(version, latest_version):
            continue
        notes = release_whats_new(rel.get("body") or "", limit=per_group_limit)
        if notes:
            picked.append((parsed, version, notes))
    if not picked:
        return []
    width = max(len(p) for p, _, _ in picked)
    picked.sort(key=lambda item: item[0] + (0,) * (width - len(item[0])))
    picked = picked[-max_groups:]
    return [{"version": version, "notes": notes} for _, version, notes in picked]


def atomic_write_json(path, data):
    """Write JSON via a temp file in the same directory, then replace.

    A crash mid-write can never leave a truncated library file behind:
    readers see either the old complete file or the new complete file.
    """
    path = Path(path)
    # Unique per call (pid + thread + random): threads in one server
    # process share the pid, so a pid-only temp name could collide when
    # concurrent writers (trim worker + review) write at the same time.
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:12]}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    # Windows: replacing a destination another thread/process has momentarily
    # open can raise PermissionError; retry briefly (as move_file does)
    # instead of failing the whole library write.
    last = None
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.05 * (attempt + 1))
    raise PermissionError(f"could not replace {path} after retries: {last}")


def contained_path(root, rel):
    """Resolve `rel` under `root`; return None if it escapes the root."""
    if rel is None:
        return None
    root_p = Path(root).resolve()
    target = (root_p / str(rel)).resolve()
    return target if target == root_p or root_p in target.parents else None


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
    if len(s) >= 5 and s.startswith("__") and s.endswith("__"):
        # Reserved: template placeholders in build_index are __NAME__-shaped;
        # a user category must never be placeholder-shaped (H2).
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
    last = None
    for _attempt in range(16):
        try:
            src.rename(dest)
            return
        except PermissionError as e:
            # Windows: file briefly locked by a player/stream/antivirus.
            # Retry for a few seconds before giving up with a clear error.
            last = e
            time.sleep(0.25)
        except OSError:
            shutil.move(str(src), str(dest))
            return
    raise PermissionError(
        f"clip file is in use by another program (video player, Explorer preview, "
        f"or antivirus scan): {src}") from last

def fingerprint(size, duration):
    return f"{size}:{round(duration)}"

def is_trimmed_record(rec):
    """True when a library record is a trimmed copy: the explicit
    `trimmed` flag stamped by trim.do_trim, or legacy detection for
    beta-era copies made before the flag (source contains
    '+trimmed-' or slug ends with '-trimmed')."""
    if not isinstance(rec, dict):
        return False
    if rec.get("trimmed"):
        return True
    if "+trimmed-" in str(rec.get("source") or ""):
        return True
    if str(rec.get("slug") or "").endswith("-trimmed"):
        return True
    return False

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

LAST_SORT_WINDOW_SEC = 24 * 3600
LAST_SORT_FUTURE_SKEW_SEC = 300
LAST_SORT_MAX_IDS = 200
_LAST_SORT_LOCK = threading.Lock()


def _valid_last_sort_ids(raw):
    if not isinstance(raw, list):
        return []
    return [i for i in raw
            if (isinstance(i, int) and not isinstance(i, bool)) or isinstance(i, str)]


def write_last_sort(ids, label):
    """Record which clips were just sorted/restored so the index can badge them NEW.

    Successive writes within the live window UNION their ids (existing
    valid ids first, then the new ones, de-duped by str(id), capped to
    the latest LAST_SORT_MAX_IDS) instead of overwriting -- so a trim
    right after a sort no longer strips that sort's NEW badges. An
    existing stamp that is expired (>24h) or future-dated beyond the
    300s skew allowance is NOT merged (it is replaced). The timestamp
    always updates to now. Written via atomic_write_json (unique
    per-call temp + replace) so a crash mid-write can never leave a
    truncated last-sort.json behind; the read-modify-write is serialized
    in-process by _LAST_SORT_LOCK.
    """
    from datetime import datetime
    new_ids = _valid_last_sort_ids(list(ids) if ids else [])
    if not new_ids:
        return
    out = TOOLS/"last-sort.json"
    with _LAST_SORT_LOCK:
        existing_ids = []
        try:
            prev = json.loads(out.read_text(encoding="utf-8-sig"))
            if isinstance(prev, dict):
                ts = datetime.fromisoformat(prev["ts"])
                age = (datetime.now() - ts).total_seconds()
                if age <= LAST_SORT_WINDOW_SEC and age >= -LAST_SORT_FUTURE_SKEW_SEC:
                    existing_ids = _valid_last_sort_ids(prev.get("ids"))
        except Exception:
            existing_ids = []
        merged, seen = [], set()
        for i in existing_ids + new_ids:
            k = str(i)
            if k not in seen:
                seen.add(k)
                merged.append(i)
        merged = merged[-LAST_SORT_MAX_IDS:]
        data = {"ts": datetime.now().isoformat(timespec="seconds"),
                "ids": merged, "label": label}
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(out, data)
