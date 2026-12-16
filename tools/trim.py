#!/usr/bin/env python3
"""Trim a clip to a new copy by stream copy (no re-encode).

The cut points snap to keyframes, so `-ss <start>` (input seeking) plus
`-c copy` lands exactly on packets the file already has: lossless and
near-instant even for large clips. Trade-off: a cut can only start/end on
a keyframe, so what the trim UI shows (snapped times) is what ffmpeg gets.
Clips with sparse keyframes (>5s gaps) are flagged coarse by
get_trim_info() so the UI can say so honestly. Matroska is the exception
to "lands exactly": an exact-keyframe `-ss` there can land on the
previous GOP (with B-frames), so Matroska trims seek safely inside the
target GOP instead (see effective_trim_seek) and streams are mapped
explicitly (0:v + 0:a) so no audio track is silently dropped.

Used by serve_index.py (POST /api/trim, GET /api/trim-keyframes):
  python trim.py --id 42 --start 12 --end 47 [--trash-original]
"""
import argparse, copy, json, math, os, re, subprocess, sys, tempfile, threading
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clip_common import (LIBRARY, LIBRARY_LOCK, NO_WINDOW_FLAGS, PROJECT, atomic_write_json, contained_path,  # noqa: E402
                         find_tool, fingerprint, move_file, sanitize_text, unique_dest,
                         write_last_sort)

ROOT = LIBRARY
TOOLS = PROJECT / "tools"
LIB = PROJECT / "library.json"
TRASH_DIR = ROOT / "_trash"
MIN_TRIM_SEC = 1.0
COARSE_GAP_SEC = 5.0
# Stream copy at exact keyframes should land within a packet or two of the
# requested length; anything beyond this means the copy is not what was asked.
# Tightened from 2.5s (C2): with the Matroska interior seek, the colour
# regression matrix (MKV/MP4 x B-frames/no-B-frames x 2s/4s GOPs) lands
# within 0.2s of the requested length in every case (worst observed was
# MKV+B-frames at +0.200s), so 0.5s leaves >2x headroom for container /
# audio-priming overhead while a leaked extra GOP of >=1s fails closed.
DURATION_TOLERANCE_SEC = 0.5


def probe_media(path):
    """{duration, codec, format, size} for a media file; needs a video stream."""
    ffprobe = find_tool("ffprobe")
    r = subprocess.run([ffprobe, "-v", "error",
                        "-show_entries", "stream=codec_type,codec_name",
                        "-show_entries", "format=duration,format_name",
                        "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=120,
                       creationflags=NO_WINDOW_FLAGS)
    try:
        data = json.loads(r.stdout)
    except Exception:
        raise RuntimeError(f"could not read media info from {Path(path).name}: {(r.stderr or '')[:200]}")
    fmt = data.get("format") or {}
    if not fmt.get("duration"):
        raise RuntimeError(f"ffprobe found no media in {Path(path).name}")
    codec = ""
    video_streams = 0
    audio_streams = 0
    for s in data.get("streams", []):
        if s.get("codec_type") == "video":
            video_streams += 1
            if not codec:
                codec = s.get("codec_name", "")
        elif s.get("codec_type") == "audio":
            audio_streams += 1
    if not codec:
        raise RuntimeError(f"{Path(path).name} has no video stream to trim")
    return {"duration": float(fmt["duration"]), "codec": codec,
            "format": fmt.get("format_name", ""), "size": Path(path).stat().st_size,
            "video_streams": video_streams, "audio_streams": audio_streams}


def probe_keyframes(path):
    """Keyframe timestamps (seconds) via ffprobe -skip_frame nokey."""
    ffprobe = find_tool("ffprobe")
    r = subprocess.run([ffprobe, "-v", "error", "-skip_frame", "nokey",
                        "-select_streams", "v:0",
                        "-show_entries", "frame=pts_time,best_effort_timestamp_time",
                        "-of", "json", str(path)],
                       capture_output=True, text=True, timeout=300,
                       creationflags=NO_WINDOW_FLAGS)
    if r.returncode != 0:
        raise RuntimeError(f"could not read keyframes from {Path(path).name}: {(r.stderr or '')[:200]}")
    try:
        frames = (json.loads(r.stdout) or {}).get("frames", [])
    except Exception:
        raise RuntimeError(f"could not read keyframes from {Path(path).name}")
    times = set()
    for fr in frames:
        raw = fr.get("pts_time") or fr.get("best_effort_timestamp_time")
        try:
            t = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(t) and t >= 0:
            times.add(round(t, 3))
    return sorted(times)


# --- Probe cache (1.4.4) -------------------------------------------------
# Media-info and keyframe probes are the expensive part of every trim
# request (up to 300s for probe_keyframes). The trim UI probes on open,
# start_trim validates, and do_trim used to probe a third time -- 3x full
# ffprobe scans per UI trim. Results are cached in-process keyed by
# (resolved path, size, mtime_ns), so an unchanged file probes once and a
# changed file (size or mtime differs) re-probes. Bounded: the cache is
# cleared wholesale when it would exceed PROBE_CACHE_MAX entries.
PROBE_CACHE_MAX = 32
_PROBE_CACHE = {}
_PROBE_CACHE_LOCK = threading.Lock()
# Per-(key, kind) single-flight state (1.4.5): concurrent same-file probes
# coalesce onto one underlying probe round -- waiters block on the flight
# lock, then re-check the cache and hit. Entries are refcounted and removed
# when the last holder/waiter leaves, so the dict stays bounded by live
# concurrency. clear_probe_cache() deliberately does NOT clear flight
# locks: dropping one mid-flight would let a second probe round start
# alongside the running one.
_PROBE_FLIGHT_LOCKS = {}
_PROBE_FLIGHT_REFS = {}


@contextmanager
def _single_flight(flight_key):
    with _PROBE_CACHE_LOCK:
        lock = _PROBE_FLIGHT_LOCKS.get(flight_key)
        if lock is None:
            lock = threading.Lock()
            _PROBE_FLIGHT_LOCKS[flight_key] = lock
        _PROBE_FLIGHT_REFS[flight_key] = _PROBE_FLIGHT_REFS.get(flight_key, 0) + 1
    lock.acquire()
    try:
        yield
    finally:
        with _PROBE_CACHE_LOCK:
            refs = _PROBE_FLIGHT_REFS.get(flight_key, 1) - 1
            if refs <= 0:
                _PROBE_FLIGHT_REFS.pop(flight_key, None)
                # Remove only our own lock object; the probe/cache work is
                # already finished by the time we get here, so a racing
                # newcomer creating a fresh lock can only hit the cache
                # (or, after a failed probe, retry -- never overlap).
                if _PROBE_FLIGHT_LOCKS.get(flight_key) is lock:
                    del _PROBE_FLIGHT_LOCKS[flight_key]
            else:
                _PROBE_FLIGHT_REFS[flight_key] = refs
        lock.release()


def _probe_cache_key(path):
    p = Path(path).resolve()
    st = p.stat()
    return (str(p), st.st_size, st.st_mtime_ns)


def clear_probe_cache():
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def _probe_cache_get(key, kind):
    with _PROBE_CACHE_LOCK:
        entry = _PROBE_CACHE.get(key)
        if entry is not None and kind in entry:
            return copy.deepcopy(entry[kind])
    return None


def _probe_cache_put(key, kind, value):
    with _PROBE_CACHE_LOCK:
        if len(_PROBE_CACHE) >= PROBE_CACHE_MAX and key not in _PROBE_CACHE:
            _PROBE_CACHE.clear()
        entry = _PROBE_CACHE.setdefault(key, {})
        entry[kind] = copy.deepcopy(value)


def probe_media_cached(path):
    """probe_media with the in-process cache (unchanged files probe once).

    Single-flight per cache key: N concurrent same-file callers coalesce
    into ONE underlying probe; different files probe independently."""
    try:
        key = _probe_cache_key(path)
    except OSError:
        return probe_media(path)
    hit = _probe_cache_get(key, "media")
    if hit is not None:
        return hit
    with _single_flight((key, "media")):
        hit = _probe_cache_get(key, "media")
        if hit is not None:
            return hit
        info = probe_media(path)
        _probe_cache_put(key, "media", info)
        return info


def probe_keyframes_cached(path):
    """probe_keyframes with the in-process cache (unchanged files probe once).

    Single-flight per cache key, as probe_media_cached."""
    try:
        key = _probe_cache_key(path)
    except OSError:
        return probe_keyframes(path)
    hit = _probe_cache_get(key, "keyframes")
    if hit is not None:
        return hit
    with _single_flight((key, "keyframes")):
        hit = _probe_cache_get(key, "keyframes")
        if hit is not None:
            return hit
        keyframes = probe_keyframes(path)
        _probe_cache_put(key, "keyframes", keyframes)
        return keyframes


def _normalize_probe_cache_key(raw):
    """(path, size, mtime_ns) tuple from a supplied key (tuple or JSON list)."""
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        try:
            return (str(raw[0]), int(raw[1]), int(raw[2]))
        except (TypeError, ValueError):
            return None
    return None


def _trusted_validated_info(validated_info, src):
    """(duration, keyframes) from caller-supplied validated_info, but ONLY
    when it is bound to this source file's identity: its attached probe-
    cache key must equal the file's current key (resolved path + size +
    mtime_ns) AND its duration/keyframes must match the authoritative
    cached probe for that key (cache lookup only -- no new probe). Any
    bogus/stale/key-less shape returns None and the caller probes
    authoritatively itself, so a smuggled 999s validation on a 12s clip
    can never register an out-of-range trim."""
    if not isinstance(validated_info, dict):
        return None
    try:
        _vdur_raw = validated_info["duration"]
        _vkf_raw = validated_info["keyframes"]
    except (KeyError, TypeError):
        return None
    if isinstance(_vdur_raw, bool) or not isinstance(_vdur_raw, (int, float)):
        return None
    _vdur = float(_vdur_raw)
    if not math.isfinite(_vdur) or _vdur < 0:
        return None
    if not isinstance(_vkf_raw, (list, tuple)):
        return None
    _vkf = []
    for _k in _vkf_raw:
        if isinstance(_k, bool) or not isinstance(_k, (int, float)):
            return None
        _f = float(_k)
        if not math.isfinite(_f) or _f < 0:
            return None
        _vkf.append(_f)
    supplied_key = _normalize_probe_cache_key(
        validated_info.get("_probe_cache_key", validated_info.get("probe_cache_key")))
    if supplied_key is None:
        return None
    try:
        current_key = _probe_cache_key(src)
    except OSError:
        return None
    if supplied_key != current_key:
        return None
    cached_media = _probe_cache_get(current_key, "media")
    cached_kf = _probe_cache_get(current_key, "keyframes")
    if cached_media is None or cached_kf is None:
        return None
    try:
        if abs(float(cached_media["duration"]) - _vdur) > 0.01:
            return None
    except (TypeError, ValueError, KeyError):
        return None
    if len(cached_kf) != len(_vkf):
        return None
    if any(abs(float(a) - b) > 0.01 for a, b in zip(cached_kf, _vkf)):
        return None
    # Third element: the authoritative cached media dict (format + stream
    # counts), so the trusted path needs no extra probe in do_trim. It is
    # a deepcopy from _probe_cache_get, safe for the caller to keep.
    return _vdur, _vkf, cached_media


def max_keyframe_gap(keyframes, duration):
    pts = sorted(keyframes or [])
    if duration and pts and pts[-1] < duration:
        pts = pts + [duration]
    if len(pts) < 2:
        return float(duration or 0)
    return max(b - a for a, b in zip(pts, pts[1:]))


def is_coarse(keyframes, duration):
    return max_keyframe_gap(keyframes, duration) > COARSE_GAP_SEC


def _nearest(t, candidates):
    return min(candidates, key=lambda c: (abs(c - t), c))


def snap_range(start, end, keyframes, duration):
    """Snap [start, end] to keyframes. The end may also snap to the clip
    duration itself (the file's final packets run to EOF under stream
    copy). Returns (snapped_start, snapped_end) clamped to the clip."""
    duration = float(duration)
    kf = sorted({round(float(k), 3) for k in (keyframes or []) if 0 <= float(k) <= duration}) or [0.0]
    snapped_start = _nearest(min(max(float(start), 0.0), duration), kf)
    end_candidates = sorted(set(kf) | {round(duration, 3)})
    snapped_end = _nearest(min(max(float(end), 0.0), duration), end_candidates)
    return round(snapped_start, 3), round(snapped_end, 3)


def validate_range(start, end, duration, keyframes):
    """Validate a trim request and return its keyframe-snapped (start, end).
    Raises ValueError with a plain message; callers must not trust that the
    client already snapped/clamped, so everything is re-checked here."""
    for label, v in (("start", start), ("end", end)):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"trim {label} must be a number of seconds")
    duration = float(duration)
    if start < 0 or end > duration + 1e-6:
        raise ValueError(f"trim range is outside the clip (0 to {duration:.1f}s)")
    if not start < end:
        raise ValueError("trim start must be before trim end")
    snapped_start, snapped_end = snap_range(start, end, keyframes, duration)
    if snapped_end - snapped_start < MIN_TRIM_SEC - 1e-9:
        raise ValueError("trimmed range is too short (minimum 1 second after snapping to keyframes)")
    return snapped_start, snapped_end


def effective_trim_seek(start, length, keyframes, duration, format_name):
    """(seek, -t length) for a stream-copy trim of [start, start+length].

    Non-Matroska containers keep the exact keyframe seek, which already
    lands on the snapped keyframe. For Matroska, ffmpeg's input seek to
    an exact keyframe timestamp can land on the *previous* GOP (with
    B-frames, a whole extra GOP of footage the user cut out -- C2), so
    seek to a point safely inside the target GOP instead and shorten -t
    by the same margin: ffmpeg then copies from the snapped keyframe
    with timestamps shifted by the margin, and -t still cuts at the
    snapped end. Margin is half the distance to the next keyframe
    (or to EOF for the last GOP), with a 0.25s floor -- at 30fps on
    ffmpeg 9.1 a 0.1s margin still landed on the previous GOP while
    0.2s+ landed correctly -- capped at half the requested length so
    -t stays positive for short trims from long GOPs.
    """
    start = float(start)
    length = float(length)
    if "matroska" not in str(format_name or "").lower():
        return round(start, 3), round(length, 3)
    nxt = None
    for k in sorted({round(float(k), 3) for k in (keyframes or [])
                     if isinstance(k, (int, float)) and not isinstance(k, bool)
                     and math.isfinite(float(k)) and float(k) >= 0}):
        if k > start + 1e-6:
            nxt = k
            break
    if nxt is None and duration:
        try:
            dur = float(duration)
        except (TypeError, ValueError):
            dur = 0.0
        if dur > start:
            nxt = dur
    if nxt is None or length <= 0:
        return round(start, 3), round(length, 3)
    gap = nxt - start
    if gap <= 0:
        return round(start, 3), round(length, 3)
    margin = max(gap / 2.0, 0.25)
    margin = min(margin, length / 2.0)
    if margin <= 0:
        return round(start, 3), round(length, 3)
    return round(start + margin, 3), round(length - margin, 3)


def _stream_count_mismatch(expected_info, out_info):
    """Plain mismatch message, or None when the copy matches (or when a
    probe double supplied no counts -- real probe_media always supplies
    video_streams/audio_streams, so real trims are checked and fail
    closed before anything is registered or the original trashed)."""
    try:
        exp_v = (expected_info or {}).get("video_streams")
        exp_a = (expected_info or {}).get("audio_streams")
        out_v = (out_info or {}).get("video_streams")
        out_a = (out_info or {}).get("audio_streams")
        if exp_v is None or exp_a is None or out_v is None or out_a is None:
            return None
        exp_v, exp_a, out_v, out_a = int(exp_v), int(exp_a), int(out_v), int(out_a)
    except (TypeError, ValueError, AttributeError):
        return None
    if (exp_v, exp_a) != (out_v, out_a):
        return (f"trimmed copy has {out_v} video and {out_a} audio stream(s) "
                f"but the original has {exp_v} video and {exp_a} audio stream(s) "
                f"- nothing was saved")
    return None


def _load_lib():
    if LIB.is_file():
        return json.loads(LIB.read_text(encoding="utf-8-sig"))
    return {"version": 1, "clips": [], "playlists": [], "game_colors": {}, "game_order": []}


def _find_clip(lib, clip_id):
    if clip_id is None or clip_id == "" or isinstance(clip_id, bool):
        return None
    for c in lib.get("clips", []):
        if str(c.get("id")) == str(clip_id):
            return c
    return None


def _find_playlist(lib, playlist_id):
    """Playlist record matching str(id), or None."""
    if playlist_id is None or playlist_id == "" or isinstance(playlist_id, bool):
        return None
    for pl in lib.get("playlists", []) or []:
        if isinstance(pl, dict) and str(pl.get("id")) == str(playlist_id):
            return pl
    return None


def _normalize_playlist_ids(playlist_id=None, playlist_ids=None):
    """Dedupe (by str) an optional id list; a lone `playlist_id` is kept
    as a backward-compatible alias. Empty entries mean 'not selected'."""
    if playlist_ids is not None:
        raw = playlist_ids
    elif playlist_id is not None:
        raw = [playlist_id]
    else:
        return []
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("playlist_ids must be a list of playlist ids")
    out, seen = [], set()
    for pid in raw:
        if pid is None or pid == "":
            continue
        if isinstance(pid, bool) or not isinstance(pid, (str, int)):
            raise ValueError("playlist_ids must be a list of playlist ids")
        if str(pid) in seen:
            continue
        seen.add(str(pid))
        out.append(pid)
    return out


def _normalize_new_playlist_names(new_playlist_names):
    """Trim/sanitize pending new-playlist names (mirroring
    apply_review's playlist_create rules). Raises ValueError plain."""
    if new_playlist_names is None:
        return []
    raw = [new_playlist_names] if isinstance(new_playlist_names, str) else new_playlist_names
    if not isinstance(raw, (list, tuple)):
        raise ValueError("new_playlist_names must be a list of playlist names")
    out = []
    for n in raw:
        if not isinstance(n, str):
            raise ValueError("new playlist name must be text")
        name = sanitize_text(n.strip())[:60]
        if not (1 <= len(name) <= 60):
            raise ValueError("new playlist name must not be empty")
        if any(ord(ch) < 32 or ch in "<>" for ch in name):
            raise ValueError(f"invalid new playlist name: {name!r}")
        out.append(name)
    return out


def validate_playlists(lib, playlist_ids=None, new_playlist_names=None, playlist_id=None):
    """Synchronous validation BEFORE any file/ffmpeg work: every
    selected playlist id must exist (str match), and every pending new
    name must be non-empty and not duplicate an existing playlist name
    (case-insensitive) or another pending name. Returns (existing
    playlist records in selection order, normalized new names).
    Raises ValueError with a plain message; touches nothing."""
    ids = _normalize_playlist_ids(playlist_id=playlist_id, playlist_ids=playlist_ids)
    recs = []
    for pid in ids:
        rec = _find_playlist(lib, pid)
        if rec is None:
            raise ValueError(f"no such playlist id {pid}")
        recs.append(rec)
    names = _normalize_new_playlist_names(new_playlist_names)
    existing = {str(p.get("name") or "").strip().casefold()
                for p in (lib.get("playlists", []) or []) if isinstance(p, dict)}
    seen = set()
    for name in names:
        key = name.casefold()
        if key in existing:
            raise ValueError(f"playlist already exists: {name!r}")
        if key in seen:
            raise ValueError(f"duplicate new playlist name: {name!r}")
        seen.add(key)
    return recs, names


def _next_id(lib):
    """Next clip id in the library's existing style: ints stay ints
    (max + 1); string-id libraries (e.g. c001, c002) get the next
    string in the same pattern, so one library never mixes id types
    (build_index sorts records by id)."""
    ids = [c.get("id") for c in lib.get("clips", [])]
    taken = {str(i) for i in ids}
    int_ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    str_ids = [i for i in ids if isinstance(i, str)]
    if str_ids and not int_ids:
        groups = {}
        for s in str_ids:
            m = re.fullmatch(r"(.*?)(\d+)", s)
            if m:
                prefix, num = m.group(1), m.group(2)
                g = groups.setdefault(prefix, {"max": 0, "width": 0, "count": 0})
                g["max"] = max(g["max"], int(num)); g["width"] = max(g["width"], len(num)); g["count"] += 1
        if groups:
            prefix, g = max(groups.items(), key=lambda kv: (kv[1]["count"], kv[1]["max"]))
            n = g["max"] + 1
            while f"{prefix}{n:0{g['width']}d}" in taken:
                n += 1
            return f"{prefix}{n:0{g['width']}d}"
        n = 1
        while str(n) in taken:
            n += 1
        return str(n)
    candidate = (max(int_ids) + 1) if int_ids else 1
    while str(candidate) in taken:
        candidate += 1
    return candidate


def _rel_to_root(path):
    root = Path(ROOT).resolve()
    try:
        return Path(path).resolve().relative_to(root).as_posix()
    except Exception:
        return os.path.relpath(str(path), str(root)).replace("\\", "/")


def _clip_src(rec):
    src = contained_path(ROOT, rec.get("rel_path"))
    if src is None:
        raise ValueError(f"record path escapes library: {rec.get('rel_path')!r}")
    if not src.is_file():
        raise ValueError(f"clip file missing on disk: {rec.get('rel_path')}")
    return src


def get_trim_info(clip_id):
    """Duration + keyframes + coarse flag for the trim UI. Raises ValueError
    (plain message) for unknown/trashed/missing clips."""
    lib = _load_lib()
    rec = _find_clip(lib, clip_id)
    if rec is None:
        raise ValueError(f"no such clip id {clip_id}")
    if rec.get("status") == "trashed":
        raise ValueError("clip is in trash - restore it before trimming")
    src = _clip_src(rec)
    info = probe_media_cached(src)
    keyframes = probe_keyframes_cached(src)
    gap = max_keyframe_gap(keyframes, info["duration"])
    result = {"id": rec.get("id"), "duration": round(info["duration"], 3),
              "keyframes": keyframes, "coarse": gap > COARSE_GAP_SEC,
              "max_gap": round(gap, 3)}
    # Bind this validation to the source file's probe-cache identity so
    # do_trim can verify a threaded validated_info against the CURRENT
    # file (see _trusted_validated_info). Internal only: HTTP handlers
    # strip underscore keys before serializing (serve_index).
    try:
        result["_probe_cache_key"] = _probe_cache_key(src)
    except OSError:
        pass
    return result


def run_ffmpeg_trim(src, dst, start, length, progress_cb=None, *,
                    keyframes=None, format_name=None, duration=None,
                    video_streams=None, audio_streams=None):
    """Stream-copy [start, start+length] of src into dst (same container).

    `start` is the snapped keyframe (see validate_range). Layout facts
    not supplied by the caller are derived here via the cached probes --
    in the do_trim flow those are cache hits on the probes do_trim just
    ran. Matroska seeks inside the target GOP (effective_trim_seek);
    every other container keeps the exact keyframe seek. Streams are
    mapped explicitly: all video plus ALL audio (game/mic/discord tracks
    must survive -- H4), and nothing else. Subtitle, data and attachment
    streams are deliberately excluded: subtitle codecs such as ASS/SSA
    cannot be stream-copied into MP4/MOV targets and would jeopardise
    the whole copy, and attachments/data have no place in a trimmed
    clip. When the audio count is unknown (probe unavailable) the
    optional `0:a?` specifier keeps a video-only file working.
    """
    ffmpeg = find_tool("ffmpeg")
    if format_name is None or duration is None \
            or video_streams is None or audio_streams is None:
        try:
            info = probe_media_cached(src)
        except Exception:
            info = None
        if info:
            if format_name is None:
                format_name = info.get("format", "")
            if duration is None:
                duration = info.get("duration")
            if video_streams is None:
                video_streams = info.get("video_streams")
            if audio_streams is None:
                audio_streams = info.get("audio_streams")
    if keyframes is None:
        try:
            keyframes = probe_keyframes_cached(src)
        except Exception:
            keyframes = []
    seek_start, seek_length = effective_trim_seek(
        start, length, keyframes or [], duration, format_name)
    map_args = ["-map", "0:v"]
    if audio_streams is None:
        map_args += ["-map", "0:a?"]
    elif int(audio_streams) > 0:
        map_args += ["-map", "0:a"]
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
           "-ss", f"{seek_start:.3f}", "-i", str(src),
           "-t", f"{seek_length:.3f}"] + map_args + [
           "-c", "copy",
           "-avoid_negative_ts", "make_zero",
           "-progress", "pipe:1", "-nostats", "-y", str(dst)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            creationflags=NO_WINDOW_FLAGS)
    tail = deque(maxlen=20)
    for line in proc.stdout:
        tail.append(line.rstrip())
        m = re.match(r"out_time_ms=(\d+)", line.strip())
        if m and progress_cb and length:
            pct = max(1, min(99, round(int(m.group(1)) / 1000.0 / length * 100)))
            progress_cb(10 + int(pct * 0.75), "Trimming copy (stream copy, no re-encode)\u2026")
    rc = proc.wait()
    try:
        proc.stdout.close()
    except Exception:
        pass
    if rc != 0:
        raise RuntimeError(f"ffmpeg trim failed (exit {rc}): {' | '.join(tail)[-400:]}")
    if not Path(dst).is_file() or Path(dst).stat().st_size == 0:
        raise RuntimeError("ffmpeg trim produced no output file")


def _slug_for_trim(rec, src):
    base = (rec.get("slug") or "").strip()
    if not base or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", base):
        base = re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", src.stem.lower())).strip("-") or "trimmed-clip"
    return base if base.endswith("-trimmed") else base + "-trimmed"


def do_trim(clip_id, start, end, trash_original=False, progress_cb=None, rebuild=True,
            playlist_id=None, playlist_ids=None, new_playlist_names=None,
            validated_info=None):
    """Cut a verified copy of a clip, register it, optionally trash the
    original, and optionally add the copy to selected playlists (creating
    any pending new playlists in the same atomic library write - never a
    separate create, so a failed trim leaves no orphan empty playlist).
    Any failure before the library write leaves the original file and
    record untouched (the trimmed temp/final file is rolled back).

    The registration phase re-loads library.json fresh under the shared
    in-process LIBRARY_LOCK (see clip_common) immediately before writing,
    so concurrent edits made during probing/cutting are preserved.
    `validated_info` (server path) threads start_trim's probe results in
    so media+keyframes are not re-probed -- but it is honoured ONLY when
    bound to this file's probe-cache key and matching the authoritative
    cached probe for that key (see _trusted_validated_info); anything
    else (bogus, stale, key-less) falls back to the cached probes below,
    which validate against the real file. Direct CLI calls probe via
    the cache instead."""
    def cb(pct, phase):
        if progress_cb:
            progress_cb(pct, phase)

    lib = _load_lib()
    rec = _find_clip(lib, clip_id)
    if rec is None:
        raise ValueError(f"no such clip id {clip_id}")
    # Validate playlists during this synchronous phase, before any
    # ffmpeg/file work: unknown id / duplicate or empty new name is a
    # plain error and nothing (file, library, original) is touched.
    playlist_recs, new_names = validate_playlists(
        lib, playlist_ids=playlist_ids, new_playlist_names=new_playlist_names,
        playlist_id=playlist_id)
    if rec.get("status") == "trashed":
        raise ValueError("clip is in trash - restore it before trimming")
    src = _clip_src(rec)
    cb(5, "Checking clip\u2026")
    trusted = _trusted_validated_info(validated_info, src) if validated_info is not None else None
    if trusted is not None:
        # Server path: start_trim's probe is bound to this file's cache
        # key and matches the authoritative cached probe, so thread it
        # through instead of re-probing media+keyframes (cache/CPU win
        # preserved). Untrusted values never reach validate_range.
        info = {"duration": trusted[0]}
        if len(trusted) > 2 and isinstance(trusted[2], dict):
            # cached media (format/stream counts) rides along -- no probe.
            info = {**trusted[2], "duration": trusted[0]}
        keyframes = trusted[1]
    else:
        info = probe_media_cached(src)
        keyframes = probe_keyframes_cached(src)
    snapped_start, snapped_end = validate_range(start, end, info["duration"], keyframes)
    length = round(snapped_end - snapped_start, 3)

    dest_dir = src.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now()
    final_name = f"{src.stem}-trimmed-{stamp:%H%M%S}{src.suffix.lower()}"
    fd, tmp_name = tempfile.mkstemp(prefix=".clipvault-trim-", suffix=src.suffix.lower(), dir=str(dest_dir))
    os.close(fd)
    tmp = Path(tmp_name)
    dest = None
    try:
        run_ffmpeg_trim(src, tmp, snapped_start, length, progress_cb)
        cb(88, "Verifying trimmed copy\u2026")
        out_info = probe_media(tmp)
        if abs(out_info["duration"] - length) > DURATION_TOLERANCE_SEC:
            raise ValueError(
                f"trimmed copy is {out_info['duration']:.1f}s but the selected range is "
                f"{length:.1f}s - nothing was saved")
        # H4/C2 fail-closed: video+audio stream counts must match the
        # original's mapped counts before anything is registered or the
        # original is trashed (existing rollback above handles both).
        mismatch = _stream_count_mismatch(info, out_info)
        if mismatch:
            raise ValueError(mismatch)
        dest = unique_dest(dest_dir / final_name)
        tmp.rename(dest)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise

    # Register the copy (and optionally trash the original) in one atomic
    # library write. The probe/cut above may have taken minutes, during
    # which concurrent Favorite/playlist/review edits may have landed in
    # library.json -- so registration RE-LOADS the library fresh under the
    # shared in-process library lock and merges the trim mutations (new
    # record cloned from the FRESH original, playlist memberships/creations,
    # trash-original fields) into that fresh snapshot immediately before
    # the single atomic write. If the original clip vanished or was
    # trashed concurrently, fail plainly and roll back the trimmed file.
    new_rec = None
    trashed_dest = None
    fresh_src = src
    applied_playlists = []
    try:
        with LIBRARY_LOCK:
            fresh_lib = _load_lib()
            fresh_rec = _find_clip(fresh_lib, clip_id)
            if fresh_rec is None:
                raise ValueError(f"no such clip id {clip_id} (it was removed while trimming - nothing was saved)")
            if fresh_rec.get("status") == "trashed":
                raise ValueError("clip was trashed while trimming - nothing was saved")
            fresh_src = _clip_src(fresh_rec)
            fresh_playlist_recs, fresh_new_names = validate_playlists(
                fresh_lib, playlist_ids=playlist_ids,
                new_playlist_names=new_playlist_names, playlist_id=playlist_id)
            # Clone from the FRESH original record, before it mutates.
            new_rec = copy.deepcopy(fresh_rec)
            orig_rel = fresh_rec.get("rel_path")
            orig_status = fresh_rec.get("status", "sorted")
            if trash_original:
                cb(92, "Moving original to trash\u2026")
                TRASH_DIR.mkdir(parents=True, exist_ok=True)
                trashed_dest = unique_dest(TRASH_DIR / fresh_src.name)
                move_file(fresh_src, trashed_dest)
            size = dest.stat().st_size
            duration = int(round(out_info["duration"]))
            new_rec.update({
                "id": _next_id(fresh_lib),
                "filename": dest.name,
                "rel_path": _rel_to_root(dest),
                "slug": _slug_for_trim(fresh_rec, fresh_src),
                "size": size,
                "duration": duration,
                "fingerprint": fingerprint(size, duration),
                "status": orig_status,
                "trimmed": True,
                "trimmed_from": fresh_rec.get("id"),
                "source": sanitize_text(f"{fresh_rec.get('source', '')} +trimmed-{stamp:%Y%m%d-%H%M%S}").strip(),
            })
            for k in ("shares", "pre_trash_status", "trashed_from", "trashed_at"):
                new_rec.pop(k, None)
            fresh_lib.setdefault("clips", []).append(new_rec)
            # Playlists, in the SAME single atomic write as the copy
            # registration (and any trash-original mutation below): add the
            # new id to every selected playlist (no duplicate memberships),
            # then create pending new playlists already containing the copy.
            pls = fresh_lib.setdefault("playlists", [])
            for pl in fresh_playlist_recs:
                clip_ids = pl.setdefault("clip_ids", []) or []
                pl["clip_ids"] = clip_ids
                if not any(str(cid) == str(new_rec["id"]) for cid in clip_ids):
                    clip_ids.append(new_rec["id"])
                applied_playlists.append({"id": pl.get("id"), "name": pl.get("name")})
            for name in fresh_new_names:
                pid = f"pl-{int(datetime.now().timestamp() * 1000)}"
                while any(isinstance(pp, dict) and str(pp.get("id")) == pid for pp in pls):
                    pid += "x"
                new_pl = {"id": pid, "name": name, "kind": "custom",
                          "clip_ids": [new_rec["id"]], "color": None,
                          "created": datetime.now().isoformat(timespec="seconds")}
                pls.append(new_pl)
                applied_playlists.append({"id": pid, "name": name})
            if trash_original:
                fresh_rec["pre_trash_status"] = orig_status
                fresh_rec["trashed_from"] = orig_rel
                fresh_rec["status"] = "trashed"
                fresh_rec["trashed_at"] = stamp.isoformat(timespec="seconds")
                fresh_rec["rel_path"] = _rel_to_root(trashed_dest)
                fresh_rec["filename"] = trashed_dest.name
                fresh_rec["source"] = sanitize_text(f"{fresh_rec.get('source', '')} +trashed-{stamp:%Y%m%d-%H%M%S}").strip()
            cb(95, "Saving to library\u2026")
            atomic_write_json(LIB, fresh_lib)
            rec = fresh_rec
    except Exception:
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass
        if trashed_dest is not None and not fresh_src.is_file() and trashed_dest.is_file():
            try:
                move_file(trashed_dest, fresh_src)
            except Exception:
                pass
        raise

    # Registration has succeeded (atomic library write above): badge the
    # copy NEW exactly like a freshly sorted clip, before the rebuild
    # that follows reads last-sort.json. Failure/rollback paths above
    # never reach here, so no stale entry can point at a missing copy.
    write_last_sort([new_rec["id"]], "trimmed copy")

    if rebuild:
        cb(97, "Rebuilding index\u2026")
        proc = subprocess.run([sys.executable, str(TOOLS / "build_index.py")],
                              capture_output=True, text=True, timeout=900,
                              creationflags=NO_WINDOW_FLAGS)
        if proc.returncode != 0:
            raise RuntimeError(f"index rebuild failed: {(proc.stderr or '')[-400:]}")
    cb(100, "Done")
    result = {"ok": True, "clip_id": rec.get("id"), "new_id": new_rec["id"],
              "filename": dest.name, "rel_path": new_rec["rel_path"],
              "start": snapped_start, "end": snapped_end,
              "duration": out_info["duration"], "codec": out_info["codec"],
              "size": dest.stat().st_size, "trashed_original": bool(trash_original)}
    # Ordered playlist ids/names always ride along (existing selections
    # in user order, then newly created playlists in creation order -
    # the order applied_playlists was built in above); empty when none.
    result["playlist_ids"] = [p["id"] for p in applied_playlists]
    result["playlist_names"] = [p["name"] for p in applied_playlists]
    if applied_playlists:
        result["playlists"] = applied_playlists
        result["playlist_id"] = applied_playlists[0]["id"]
        result["playlist_name"] = applied_playlists[0]["name"]
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", required=True, help="library clip id")
    ap.add_argument("--start", type=float, required=True)
    ap.add_argument("--end", type=float, required=True)
    ap.add_argument("--trash-original", action="store_true")
    ap.add_argument("--playlist-id", default=None, help="also add the trimmed copy to this playlist id")
    ap.add_argument("--playlist-ids", default=None, help="comma-separated playlist ids to also add the trimmed copy to")
    ap.add_argument("--new-playlist-name", action="append", default=None, help="create this playlist (with the trimmed copy in it) in the same library write; repeatable")

    def cb(pct, phase):
        print(f"[{pct}%] {phase}", file=sys.stderr, flush=True)

    args = ap.parse_args()
    clip_id = int(args.id) if re.fullmatch(r"-?\d+", args.id or "") else args.id
    try:
        result = do_trim(clip_id, args.start, args.end,
                         trash_original=args.trash_original, progress_cb=cb,
                         playlist_id=args.playlist_id,
                         playlist_ids=([p for p in args.playlist_ids.split(",") if p] if args.playlist_ids else None),
                         new_playlist_names=args.new_playlist_name)
    except (ValueError, RuntimeError) as e:
        print(f"trim failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
