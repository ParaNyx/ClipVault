"""Tests for stream-copy trim (tools/trim.py + serve_index trim jobs).

Unit tests cover snap/clamp/validation math; integration tests generate a
real clip with ffmpeg (2s GOP) and run a real trim against a temp library,
asserting the copy, its new record, the trash-original path, and that
failures leave the original file and library.json untouched.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import trim as trim_mod
import clip_common
import serve_index

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
KF_2S = [0.0, 2.0, 4.0, 6.0, 8.0, 10.0]


def _tool_or_none(name):
    """shutil.which first, then clip_common.find_tool (WinGet tier).

    The colour-frame regression tests must actually run on a Windows dev
    box whose PATH predates the WinGet ffmpeg install, so `which`-only
    gating would silently skip the very evidence they exist to produce.
    """
    found = shutil.which(name)
    if found:
        return found
    try:
        return clip_common.find_tool(name)
    except Exception:
        return None


TOOL_FFMPEG = _tool_or_none("ffmpeg")
TOOL_FFPROBE = _tool_or_none("ffprobe")


class TestSnapValidate(unittest.TestCase):
    def test_snaps_to_nearest_keyframe(self):
        self.assertEqual(trim_mod.validate_range(2.3, 7.6, 12.0, KF_2S), (2.0, 8.0))
        self.assertEqual(trim_mod.validate_range(0.1, 11.9, 12.0, KF_2S), (0.0, 12.0))

    def test_end_may_snap_to_duration(self):
        self.assertEqual(trim_mod.validate_range(4.0, 12.0, 12.0, KF_2S), (4.0, 12.0))

    def test_rejects_bad_ranges(self):
        for start, end in ((5, 5), (8, 2), (-1, 4), (0, 13), ("2", 6), (2, None), (True, 6)):
            with self.assertRaises(ValueError, msg=f"{start!r}-{end!r}"):
                trim_mod.validate_range(start, end, 12.0, KF_2S)

    def test_rejects_range_too_short_after_snapping(self):
        with self.assertRaises(ValueError):
            trim_mod.validate_range(1.9, 2.1, 12.0, KF_2S)

    def test_next_id_matches_library_style(self):
        self.assertEqual(trim_mod._next_id({"clips": [{"id": 1}, {"id": 7}]}), 8)
        self.assertEqual(trim_mod._next_id({"clips": []}), 1)
        self.assertEqual(trim_mod._next_id({"clips": [{"id": "c001"}, {"id": "c009"}]}), "c010")
        self.assertEqual(trim_mod._next_id({"clips": [{"id": "c001"}]}), "c002")

    def test_coarse_keyframe_flag(self):
        self.assertTrue(trim_mod.is_coarse([0.0, 10.0, 20.0], 30.0))
        self.assertEqual(trim_mod.max_keyframe_gap([0.0, 10.0, 20.0], 30.0), 10.0)
        self.assertFalse(trim_mod.is_coarse(KF_2S, 12.0))
        self.assertTrue(trim_mod.is_coarse([0.0, 2.0], 40.0))  # long tail counts


class TestTrimTemplate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (Path(__file__).resolve().parent.parent / "tools" / "build_index.py").read_text(encoding="utf-8")

    def test_trim_layer_present(self):
        for needle in ('id="lbTrim"', 'id="lbTrimPanel"', 'id="trimTimeline"',
                       'id="trimSave"',
                       'id="trimBack"', 'id="trimTrashOriginal"',
                       "Move original to trash after saving", "Trim video"):
            self.assertIn(needle, self.text)

    def test_no_set_start_end_buttons(self):
        # Redesigned trim UI: handles are set by clicking/dragging the
        # timeline; the redundant Set start/Set end buttons are gone
        # entirely (no HTML, no listeners).
        self.assertNotIn('id="trimSetStart"', self.text)
        self.assertNotIn('id="trimSetEnd"', self.text)
        self.assertNotIn("getElementById('trimSetStart')", self.text)
        self.assertNotIn("getElementById('trimSetEnd')", self.text)
        self.assertNotIn(">Set start<", self.text)
        self.assertNotIn(">Set end<", self.text)
        # The panel action row carries the options group on the left and
        # only Save copy / Back as its direct buttons on the right.
        actions_html = self.text.split('<div class="trim-actions">', 1)[1].split("\n    </div>", 1)[0]
        self.assertIn('class="trim-playlist-row"', actions_html)
        self.assertIn('id="trimSave"', actions_html)
        self.assertIn(">Save copy<", actions_html)
        self.assertIn('id="trimBack"', actions_html)
        self.assertIn(">Back<", actions_html)
        self.assertLess(actions_html.index('id="trimCreatePlaylistBtn"'),
                        actions_html.index('id="trimSave"'))

    def test_playhead_is_draggable_handle(self):
        self.assertIn('id="trimPlayhead"', self.text)
        # Wide hit area that can actually receive pointer events, with a
        # resize cursor; the old 2px pointer-events:none playhead could
        # never be grabbed (presses fell through to the timeline).
        playhead_css = self.text.split(".trim-playhead{", 1)[1].split("}", 1)[0]
        self.assertIn("pointer-events:auto", playhead_css)
        self.assertIn("cursor:ew-resize", playhead_css)
        self.assertIn("width:18px", playhead_css)
        # pointerdown on the playhead seeks without touching the handles,
        # and pointermove drags the playback position.
        for needle in ("e.target===trimPlayheadEl", "trimDragging='play'",
                       "trimDragging==='play'", "vid.currentTime=t"):
            self.assertIn(needle, self.text)

    def test_end_snap_without_keyframes_is_not_locked_to_duration(self):
        # Regression: with no keyframes loaded (ffprobe unavailable),
        # trimCandidates(true) used to return [duration] alone, so every
        # end click/drag snapped to the clip end and the END handle was
        #immovable, while START (empty candidates) worked. The duration
        # may only join the candidate list when keyframes actually loaded.
        self.assertIn("if(isEnd && c.length && trimDuration>0", self.text)
        self.assertNotIn("if(isEnd && trimDuration>0 && c.indexOf(trimDuration)<0) c.push(trimDuration);", self.text)

    def test_saving_still_overlay_and_capture_before_release(self):
        for needle in ('id="trimSavingStill"', 'id="trimSavingLabel"',
                       "Saving trimmed copy…", "document.createElement('canvas')",
                       "drawImage(vid", "toDataURL('image/jpeg'", "vid.poster",
                       "function showTrimSavingStill", "function hideTrimSavingStill",
                       "style.aspectRatio=vid.videoWidth"):
            self.assertIn(needle, self.text)
        save_block = self.text.split("trimSaveBtn.addEventListener", 1)[1].split("lb.addEventListener", 1)[0]
        # Freeze-frame is captured (and shown) strictly BEFORE the
        # lock-safety releaseVideo() call in the save handler.
        self.assertLess(save_block.index("showTrimSavingStill();"),
                        save_block.index("releaseVideo();"))
        # Hide paths: open-a-new-clip, close, exit-trim (Back), poll
        # failure, and save-submission failure all hide the still.
        open_block = self.text.split("function openLb(card){", 1)[1].split("function closeLb", 1)[0]
        self.assertIn("hideTrimSavingStill();", open_block)
        close_line = self.text.split("function closeLb(){", 1)[1].split("\n", 1)[0]
        self.assertIn("hideTrimSavingStill();", close_line)
        exit_block = self.text.split("function exitTrimMode(){", 1)[1].split("lbTrimBtn.addEventListener", 1)[0]
        self.assertIn("hideTrimSavingStill();", exit_block)
        self.assertGreaterEqual(self.text.count("hideTrimSavingStill();"), 5)

    def test_trimmed_filter_badge_and_separators(self):
        for needle in ("data-trimmed=", '<span class="badge trimmedbadge">TRIMMED</span>',
                       'data-filter="trimmed"', "Trimmed ({trimmed_count})",
                       "game==='trimmed'", "c.dataset.trimmed==='1'",
                       "No trimmed copies yet", 'class="side-group"',
                       "is_trimmed_record(c)"):
            self.assertIn(needle, self.text)
        # TWO side-separator dividers framing the Uploaded/Trimmed group,
        # one above and one below it, in that order in the nav building.
        sep = '<div class="side-separator" role="separator" aria-hidden="true"></div>'
        self.assertEqual(self.text.count(sep), 2)
        seg = self.text.split("# Uploaded + Trimmed sit", 1)[1].split("display_ids =", 1)[0]
        self.assertLess(seg.index(sep), seg.index('class="side-group"'))
        self.assertLess(seg.index("Uploaded ({uploaded_count})"), seg.index('data-filter="trimmed"'))
        self.assertLess(seg.index('data-filter="trimmed"'), seg.index(sep, seg.index('data-filter="trimmed"')))
        # Separator styled exactly like the existing .side-stats top border.
        self.assertIn(".side-stats{border-top:1px solid var(--line);", self.text)
        self.assertIn(".side-separator{border-top:1px solid var(--line)}", self.text)

    def test_trimmed_copy_glow_and_landing_wiring(self):
        # NEW/glow for the virtual Trimmed category: its own seen key,
        # toggled on the trimmed fbtn, without touching per-game seenNew.
        for needle in ("clipvault.seen.trimmed.", "seenTrimmedNew",
                       "function markTrimmedSeen", "saveSeenTrimmedNew",
                       "c.dataset.trimmed==='1' && c.dataset.new==='1'",
                       "if(cat==='trimmed'){ markTrimmedSeen();",
                       "document.querySelector('.fbtn[data-filter=\"trimmed\"]')",
                       "trimmedBtn.classList.toggle('has-new', hasTrimmed)"):
            self.assertIn(needle, self.text)
        # Landing: stash before reload, consume+clear on load, playlist
        # priority over trimmed, trimmed fallback for a gone playlist.
        for needle in ("sessionStorage.setItem('cv_land_filter', landFilter)",
                       "sessionStorage.getItem('cv_land_filter')",
                       "sessionStorage.removeItem('cv_land_filter')",
                       "function applyLandingFilter",
                       "applyLandingFilter('Playlist:'+pid)",
                       "applyLandingFilter('trimmed')",
                       "window.scrollTo(0,0)"):
            self.assertIn(needle, self.text)
        poll_block = self.text.split("async function pollTrimJob", 1)[1].split("trimSaveBtn.addEventListener", 1)[0]
        self.assertLess(poll_block.index("sessionStorage.setItem('cv_land_filter'"),
                        poll_block.index("setTimeout(()=>reloadFresh(),700)"))
        self.assertIn("plIds.length? ('playlist:'+plIds[0]) : 'trimmed'", poll_block)
        # Landing consume runs after the glow/seen init on page load.
        self.assertGreater(self.text.index("sessionStorage.getItem('cv_land_filter')"),
                           self.text.index("updateCategoryGlows();\ntry{"))
        # Failures stash nothing: the only setItem is in the done branch.
        self.assertEqual(self.text.count("setItem('cv_land_filter'"), 1)

    def test_view_preservation_wiring(self):
        # One preservation mechanism: stash filter+scroll (+lb clip when
        # reopening), restore at end of script, consumed+cleared.
        for needle in ("cv_preserve_view", "function preserveViewIntent",
                       "function reloadPreservingView", "function defaultReopenLbFor",
                       "sessionStorage.setItem('cv_preserve_view'",
                       "sessionStorage.getItem('cv_preserve_view')",
                       "sessionStorage.removeItem('cv_preserve_view')",
                       "if(!trimLandingApplied)", "openLb(lbCard)",
                       "cards.find(c=>c.dataset.id===String(preserveIntent.lb))",
                       "window.scrollTo(0, preserveIntent.scroll)"):
            self.assertIn(needle, self.text)
        # Central submitReview reload preserves; no bare reload there.
        sr_block = self.text.split("async function submitReview", 1)[1].split("function slugOk", 1)[0]
        self.assertIn("reloadPreservingView(reopenLb)", sr_block)
        self.assertNotIn("setTimeout(()=>reloadFresh()", sr_block)
        self.assertIn("defaultReopenLbFor(payloads)", sr_block)
        # Favorite/playlist lightbox toggles reopen; hover favorite and
        # the clip-leaves-view lightbox actions explicitly do not.
        self.assertEqual(self.text.count("{reopenLb:true}"), 2)
        self.assertGreaterEqual(self.text.count("{reopenLb:false}"), 5)
        lb_fav = self.text.split("lbFav.addEventListener", 1)[1].split("lbShare.addEventListener", 1)[0]
        self.assertIn("{reopenLb:true}", lb_fav)
        hover_fav = self.text.split("const fb=card.querySelector('.favbtn')", 1)[1].split("});", 1)[0]
        self.assertIn("{reopenLb:false", hover_fav)
        for anchor in ("sendBtn.addEventListener", "lbRestore.addEventListener", "lbPurge.addEventListener"):
            blk = self.text.split(anchor, 1)[1].split("});", 1)[0]
            self.assertIn("{reopenLb:false", blk, anchor)
        # Sort/redescribe + update-restart reloads preserve too.
        sort_block = self.text.split("async function pollSortJob", 1)[1].split("async function refreshInboxLabel", 1)[0]
        self.assertIn("reloadPreservingView(true)", sort_block)
        upd_block = self.text.split("function pollForServerRestart", 1)[1].split("document.getElementById('updateInstallBtn')", 1)[0]
        self.assertIn("reloadPreservingView(false)", upd_block)
        # Share create updates in place (no reload at all): view+lb stay.
        share_block = self.text.split("async function pollShare", 1)[1].split("function openLb", 1)[0]
        self.assertNotIn("reloadFresh", share_block)
        self.assertIn("renderShares(currentShares)", share_block)
        # The ONLY remaining bare reload site is the trim poll, which is
        # allowlisted because trim landing (cv_land_filter) takes
        # precedence over preservation and clears the preserve intent.
        self.assertEqual(self.text.count("setTimeout(()=>reloadFresh()"), 1)
        trim_block = self.text.split("async function pollTrimJob", 1)[1].split("trimSaveBtn.addEventListener", 1)[0]
        self.assertIn("setTimeout(()=>reloadFresh(),700)", trim_block)
        self.assertIn("sessionStorage.removeItem('cv_preserve_view')", trim_block)
        self.assertIn("trimLandingApplied=true", self.text)

    def test_trim_playlist_chips_and_inline_create(self):
        for needle in ('id="trimPlaylistChips"', 'id="trimNewPlaylistName"',
                       'id="trimCreatePlaylistBtn"', "renderTrimPlaylistChips",
                       "trimSelectedPlaylistIds", "trimNewPlaylistNames",
                       "addTrimNewPlaylist"):
            self.assertIn(needle, self.text)
        # The superseded checkbox+<select> design is gone entirely.
        self.assertNotIn('id="trimAddToPlaylist"', self.text)
        self.assertNotIn('id="trimPlaylistSelect"', self.text)
        self.assertNotIn("trimAddToPlaylist", self.text)
        self.assertNotIn("trimPlaylistSelect", self.text)
        # Chips render from the same PLAYLISTS_DATA the lightbox uses and
        # are (re)populated when trim mode is entered.
        chips_block = self.text.split("function renderTrimPlaylistChips(){", 1)[1].split("function addTrimNewPlaylist", 1)[0]
        self.assertIn("PLAYLISTS_DATA.forEach", chips_block)
        self.assertIn("trimSelectedPlaylistIds.has(pl.id)", chips_block)
        enter_block = self.text.split("async function enterTrimMode(){", 1)[1].split("function exitTrimMode(){", 1)[0]
        self.assertIn("renderTrimPlaylistChips();", enter_block)
        # Save POSTs both arrays, and never creates a playlist via a
        # separate endpoint mid-flow (creation rides the trim write).
        save_block = self.text.split("trimSaveBtn.addEventListener", 1)[1].split("lb.addEventListener", 1)[0]
        self.assertIn("playlist_ids:playlistIds", save_block)
        self.assertIn("new_playlist_names:newPlaylistNames", save_block)
        self.assertNotIn("playlist_create", save_block)
        # Success toast mentions the applied playlist names.
        self.assertIn("res.playlist_names", self.text)
        # The name input is hidden by default (revealed by "+ New
        # playlist"); it is never an always-visible field. The trash
        # checkbox and the chips row stay always visible.
        self.assertIn('id="trimNewPlaylistName" type="text" maxlength="60" '
                      'placeholder="New playlist name" hidden', self.text)
        self.assertIn("#trimNewPlaylistName[hidden]{display:none!important}", self.text)
        row = self.text.split('<div class="trim-playlist-row">', 1)[1].split('<button id="trimSave"', 1)[0]
        self.assertIn('id="trimTrashOriginal"', row)
        self.assertIn('id="trimPlaylistChips"', row)
        self.assertIn('id="trimNewPlaylistName"', row)
        self.assertIn('id="trimCreatePlaylistBtn"', row)
        # First click reveals + focuses; a second click (or Enter) with a
        # non-empty name creates the pending chip exactly as before
        # (dedupe/validation unchanged); clicking with an empty input
        # hides it again (cancel). The button no longer calls
        # addTrimNewPlaylist directly.
        self.assertNotIn("trimCreatePlaylistBtn.addEventListener('click',addTrimNewPlaylist)", self.text)
        self.assertIn("if(trimNewPlaylistInput.hidden){", self.text)
        self.assertIn("trimNewPlaylistInput.hidden=false; trimNewPlaylistInput.focus();", self.text)
        self.assertIn("function hideTrimNewPlaylistInput(){ trimNewPlaylistInput.hidden=true; "
                      "trimNewPlaylistInput.value=''; }", self.text)
        add_block = self.text.split("function addTrimNewPlaylist(){", 1)[1].split(
            "trimCreatePlaylistBtn.addEventListener", 1)[0]
        self.assertIn("if(!name){ hideTrimNewPlaylistInput(); return; }", add_block)
        self.assertIn("trimNewPlaylistNames.push(name);", add_block)
        self.assertIn("hideTrimNewPlaylistInput();", add_block)
        # Enter in the revealed input still creates via the same path.
        self.assertIn("trimNewPlaylistInput.addEventListener('keydown',e=>{ "
                      "if(e.key==='Enter'){ e.preventDefault(); addTrimNewPlaylist(); } });", self.text)
        # Entering trim mode resets the input to hidden/empty.
        self.assertIn("trimNewPlaylistInput.hidden=true;", enter_block)

    def test_trim_options_share_single_bottom_row(self):
        # ONE bottom row: the playlist/options group (trash checkbox +
        # chips + "+ New playlist"/hidden input) is the left group INSIDE
        # .trim-actions, and Save copy/Back are its direct right buttons.
        # The row is the panel's last child, so its bottom sits at the
        # panel's 12px bottom padding like .lb-actions in the normal
        # lightbox — no dead band, no margin nudges. The old separate
        # .trim-playlist-row sibling, .trim-spacer and -6px margins are gone.
        actions_html = self.text.split('<div class="trim-actions">', 1)[1].split("\n    </div>", 1)[0]
        for needle in ('class="trim-playlist-row"', 'id="trimTrashOriginal"',
                       'id="trimPlaylistChips"', 'id="trimNewPlaylistName"',
                       'id="trimCreatePlaylistBtn"', 'id="trimSave"', 'id="trimBack"'):
            self.assertIn(needle, actions_html)
        order = [actions_html.index(n) for n in (
            'class="trim-playlist-row"', 'id="trimTrashOriginal"',
            'id="trimPlaylistChips"', 'id="trimNewPlaylistName"',
            'id="trimCreatePlaylistBtn"', 'id="trimSave"', 'id="trimBack"')]
        self.assertEqual(order, sorted(order))
        # The group opens the action row, before any direct button.
        self.assertTrue(actions_html.lstrip().startswith('<div class="trim-playlist-row">'))
        self.assertNotIn("trim-spacer", self.text)
        # Mechanism: flex-end aligns Save/Back bottoms with the (possibly
        # wrapped) left group; nowrap keeps buttons on that row. The left
        # group flexes (1 1 auto, min-width:0) in the space left of the
        # buttons and wraps internally, so Save/Back stay put.
        self.assertIn(".trim-actions{display:flex;gap:8px;align-items:flex-end;"
                      "flex-wrap:nowrap}", self.text)
        playlist_css = self.text.split(".trim-playlist-row{", 1)[1].split("}", 1)[0]
        self.assertIn("flex:1 1 auto;min-width:0", playlist_css)
        self.assertNotIn("margin-top", playlist_css)
        actions_css = self.text.split(".trim-actions{", 1)[1].split("}", 1)[0]
        self.assertNotIn("margin-top", actions_css)
        self.assertIn(".lb-meta p.trim-hint{margin-bottom:0}", self.text)
        self.assertIn(".lb-trim{margin-top:10px;background:var(--panel2);"
                      "border:1px solid var(--line);border-radius:var(--r-md);"
                      "padding:12px 14px;", self.text)
        # Save/Back styles are direct-child scoped now, so nesting the
        # options group inside .trim-actions cannot restyle chips or the
        # "+ New playlist" button/input.
        self.assertIn(".trim-actions>button{", self.text)
        self.assertIn(".trim-actions>#trimSave{", self.text)
        self.assertNotIn(".trim-actions button{", self.text)
        self.assertNotIn(".trim-actions button:hover", self.text)
        # Name input still hidden by default; reveal flow unchanged
        # (asserted in detail by test_trim_playlist_chips_and_inline_create).
        self.assertIn('id="trimNewPlaylistName" type="text" maxlength="60" '
                      'placeholder="New playlist name" hidden', self.text)
        self.assertIn("#trimNewPlaylistName[hidden]{display:none!important}", self.text)

    def test_trim_action_button_styles_scoped_to_direct_children(self):
        # Nesting the options group inside .trim-actions must not leak
        # Save/Back styling onto chips / "+ New playlist": every action
        # button rule is a direct-child selector, none is a descendant one.
        for needle in (".trim-actions>button{background:transparent;",
                       ".trim-actions>button:hover{border-color:#f59e0b}",
                       ".trim-actions>#trimSave{background:#f59e0b;",
                       ".trim-actions>#trimSave:hover{background:#fbbf24}",
                       ".trim-actions>button:disabled{opacity:.45;cursor:default}"):
            self.assertIn(needle, self.text)
        for leaked in (".trim-actions button{", ".trim-actions button:hover",
                       ".trim-actions button:disabled", ".trim-actions #trimSave{",
                       ".trim-actions #trimSave:hover"):
            self.assertNotIn(leaked, self.text)

    def test_trim_js_hooks(self):
        for needle in ("vid.controls=false", "vid.controls=true",
                       "/api/trim-keyframes", "/api/trim-status", "releaseVideo();"):
            self.assertIn(needle, self.text)
        save_block = self.text.split("trimSaveBtn.addEventListener", 1)[1].split("lb.addEventListener", 1)[0]
        self.assertIn("releaseVideo();", save_block)


class TestIsTrimmedRecord(unittest.TestCase):
    def test_flag_true(self):
        self.assertTrue(clip_common.is_trimmed_record({"trimmed": True, "slug": "plain", "source": "tester"}))
        self.assertTrue(clip_common.is_trimmed_record({"trimmed": True}))

    def test_legacy_source_and_slug(self):
        self.assertTrue(clip_common.is_trimmed_record(
            {"source": "tester +trimmed-20261202-120000", "slug": "plain"}))
        self.assertTrue(clip_common.is_trimmed_record(
            {"source": "tester", "slug": "bunker-ambush-trimmed"}))
        self.assertTrue(clip_common.is_trimmed_record(
            {"trimmed": False, "source": "x +trimmed-20260101-000000", "slug": "plain"}))

    def test_negatives(self):
        self.assertFalse(clip_common.is_trimmed_record({}))
        self.assertFalse(clip_common.is_trimmed_record(
            {"trimmed": False, "slug": "bunker-ambush", "source": "tester"}))
        self.assertFalse(clip_common.is_trimmed_record({"slug": "trimmed-clip", "source": "tester"}))
        self.assertFalse(clip_common.is_trimmed_record({"slug": "plain", "source": "trimmed-2026 note"}))
        self.assertFalse(clip_common.is_trimmed_record(None))
        self.assertFalse(clip_common.is_trimmed_record("bunker-ambush-trimmed"))

    def test_validate_playlists_unit(self):
        lib = {"playlists": [{"id": "pl-one", "name": "Existing List", "clip_ids": []},
                             {"id": 42, "name": "Second", "clip_ids": []}]}
        recs, names = trim_mod.validate_playlists(
            lib, playlist_ids=["pl-one", 42, "pl-one"], new_playlist_names=["  Fresh Picks "])
        self.assertEqual([r.get("id") for r in recs], ["pl-one", 42])
        self.assertEqual(names, ["Fresh Picks"])
        for kwargs, needle in (
                ({"playlist_ids": ["nope"]}, "no such playlist"),
                ({"new_playlist_names": ["existing list"]}, "already exists"),
                ({"new_playlist_names": ["Dup", "dup"]}, "duplicate"),
                ({"new_playlist_names": ["   "]}, "must not be empty"),
                ({"new_playlist_names": ["Bad<Name"]}, "invalid")):
            with self.assertRaises(ValueError, msg=str(kwargs)) as cm:
                trim_mod.validate_playlists(lib, **kwargs)
            self.assertIn(needle, str(cm.exception))


class TestFindTool(unittest.TestCase):
    """clip_common.find_tool: PATH first, then bundled / WinGet / known
    dirs / CapCut - a server launched with a stale PATH (desktop shortcut
    under a long-running Explorer) must still find winget ffmpeg."""

    def test_path_wins_first(self):
        with mock.patch.object(clip_common.shutil, "which", return_value=r"C:\fake\ffprobe.exe"):
            self.assertEqual(clip_common.find_tool("ffprobe"), r"C:\fake\ffprobe.exe")

    def test_bundled_tools_candidate(self):
        td = Path(tempfile.mkdtemp(prefix="cv-findtool-"))
        try:
            exe = td / "tools" / "ffmpeg" / "bin" / ("ffprobe.exe" if sys.platform == "win32" else "ffprobe")
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"fake")
            with mock.patch.object(clip_common.shutil, "which", return_value=None):
                got = clip_common.find_tool("ffprobe", project=td,
                                            localappdata=td / "lad", home=td / "home")
            self.assertEqual(Path(got), exe)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_winget_package_candidate(self):
        td = Path(tempfile.mkdtemp(prefix="cv-findtool-"))
        try:
            exe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
            exe = (td / "lad" / "Microsoft/WinGet/Packages"
                   / "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe"
                   / "ffmpeg-9.1-full_build" / "bin" / exe_name)
            exe.parent.mkdir(parents=True)
            # 1.4.5: Packages-tier candidates need a plausible size (>= 1 MB).
            with open(exe, "wb") as f:
                f.seek(2 * 1024 * 1024 - 1)
                f.write(b"x")
            with mock.patch.object(clip_common.shutil, "which", return_value=None):
                got = clip_common.find_tool("ffprobe", project=td / "proj",
                                            localappdata=td / "lad", home=td / "home")
            self.assertEqual(Path(got), exe)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_not_found_anywhere_raises_actionable(self):
        td = Path(tempfile.mkdtemp(prefix="cv-findtool-"))
        try:
            with mock.patch.object(clip_common.shutil, "which", return_value=None):
                with self.assertRaises(RuntimeError) as cm:
                    clip_common.find_tool("ffprobe", project=td / "proj",
                                          localappdata=td / "lad", home=td / "home")
            self.assertIn("not found", str(cm.exception))
            self.assertIn("winget", str(cm.exception))
        finally:
            shutil.rmtree(td, ignore_errors=True)


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe not on PATH")
class TestTrimRealFfmpeg(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="cv-trim-"))
        self.root = self.td / "CLIPS"
        self.clip_dir = self.root / "DayZ" / "2026-12"
        self.clip_dir.mkdir(parents=True)
        self.src = self.clip_dir / "DayZ_2026-12-02_20-03-11_bunker-ambush.mp4"
        r = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=12",
                            "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                            "-map", "0:v", "-map", "1:a",
                            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                            "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
                            "-c:a", "aac", "-shortest", str(self.src)],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"test clip generation failed: {r.stderr[-400:]}")
        self.lib_path = self.td / "library.json"
        self.lib = {"version": 1, "clips": [{
            "id": 7, "filename": self.src.name,
            "rel_path": "DayZ/2026-12/" + self.src.name,
            "game": "DayZ", "date": "2026-12-02 20:03:11", "duration": 12,
            "size": self.src.stat().st_size,
            "description": "Sneaks through pine forest, spots a geared player by the bunker and drops him.",
            "status": "sorted", "favorite": True, "slug": "bunker-ambush", "poster_pct": 35,
            "source": "tester",
            "shares": [{"url": "https://files.catbox.moe/old.mp4"}],
        }], "playlists": [
            {"id": "pl-one", "name": "Existing List", "kind": "custom", "clip_ids": [], "color": None},
            {"id": 42, "name": "Second List", "kind": "custom", "clip_ids": [], "color": None},
        ], "game_colors": {}, "game_order": []}
        self.lib_path.write_text(json.dumps(self.lib), encoding="utf-8")
        self.saved = (trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS)
        trim_mod.ROOT = self.root
        trim_mod.LIB = self.lib_path
        trim_mod.TRASH_DIR = self.root / "_trash"
        # write_last_sort lands in clip_common.TOOLS - point it at the
        # temp tree so a real trim never pollutes the real last-sort.json.
        clip_common.TOOLS = self.td / "tools"
        clip_common.TOOLS.mkdir(parents=True, exist_ok=True)
        self.last_sort_path = clip_common.TOOLS / "last-sort.json"

    def tearDown(self):
        trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS = self.saved
        shutil.rmtree(self.td, ignore_errors=True)

    def _lib_on_disk(self):
        return json.loads(self.lib_path.read_text(encoding="utf-8"))

    def _dir_files(self):
        return sorted(p.name for p in self.clip_dir.iterdir())

    def test_keyframes_endpoint_data(self):
        info = trim_mod.get_trim_info(7)
        self.assertAlmostEqual(info["duration"], 12.0, delta=0.5)
        self.assertIn(0.0, info["keyframes"])
        self.assertLessEqual(info["max_gap"], 2.5)
        self.assertFalse(info["coarse"])

    def test_real_trim_copy_and_record(self):
        result = trim_mod.do_trim(7, 2.3, 7.6, rebuild=False)
        self.assertEqual((result["start"], result["end"]), (2.0, 8.0))
        out = self.clip_dir / result["filename"]
        self.assertTrue(out.is_file())
        self.assertIn("-trimmed-", out.name)
        probed = trim_mod.probe_media(out)
        self.assertAlmostEqual(probed["duration"], 6.0, delta=1.0)
        self.assertEqual(probed["codec"], "h264")
        lib = self._lib_on_disk()
        self.assertEqual(len(lib["clips"]), 2)
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        new = [c for c in lib["clips"] if c["id"] != 7][0]
        self.assertEqual(orig["filename"], self.src.name)
        self.assertTrue(self.src.is_file())
        self.assertEqual(new["filename"], out.name)
        self.assertEqual(new["rel_path"], "DayZ/2026-12/" + out.name)
        self.assertTrue(new["slug"].endswith("-trimmed"))
        self.assertEqual(new["size"], out.stat().st_size)
        self.assertAlmostEqual(new["duration"], 6, delta=1)
        self.assertEqual(new["fingerprint"], f"{new['size']}:{round(new['duration'])}")
        self.assertIn("+trimmed-", new["source"])
        self.assertNotIn("shares", new)
        self.assertEqual(new["status"], "sorted")

    def test_trim_with_string_clip_id(self):
        self.lib["clips"][0]["id"] = "c007"
        self.lib_path.write_text(json.dumps(self.lib), encoding="utf-8")
        result = trim_mod.do_trim("c007", 2, 8, rebuild=False)
        self.assertEqual(result["clip_id"], "c007")
        self.assertEqual(result["new_id"], "c008")
        lib = self._lib_on_disk()
        self.assertEqual(sorted(str(c["id"]) for c in lib["clips"]), ["c007", "c008"])

    def test_trim_trash_original(self):
        result = trim_mod.do_trim(7, 2.0, 8.0, trash_original=True, rebuild=False)
        self.assertTrue((self.clip_dir / result["filename"]).is_file())
        self.assertFalse(self.src.exists())
        trashed_file = self.root / "_trash" / self.src.name
        self.assertTrue(trashed_file.is_file())
        lib = self._lib_on_disk()
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        self.assertEqual(orig["status"], "trashed")
        self.assertEqual(orig["pre_trash_status"], "sorted")
        self.assertEqual(orig["trashed_from"], "DayZ/2026-12/" + self.src.name)
        self.assertTrue(orig["trashed_at"])
        new = [c for c in lib["clips"] if c["id"] != 7][0]
        self.assertEqual(new["status"], "sorted")

    def test_failures_leave_library_and_files_untouched(self):
        before_lib = self.lib_path.read_bytes()
        before_files = self._dir_files()
        for args in ((7, 9, 2), (7, -1, 4), (7, 0, 99), (999, 2, 8), (7, 1.9, 2.1)):
            with self.assertRaises(ValueError, msg=str(args)):
                trim_mod.do_trim(*args, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), before_files)
        self.assertTrue(self.src.is_file())

    def test_missing_source_file_fails_cleanly(self):
        self.src.unlink()
        before_lib = self.lib_path.read_bytes()
        with self.assertRaises(ValueError):
            trim_mod.do_trim(7, 2, 8, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), [])

    def test_unverifiable_output_registers_nothing(self):
        before_lib = self.lib_path.read_bytes()

        def fake_run(src, dst, start, length, progress_cb=None):
            Path(dst).write_bytes(b"this is not a video")

        with mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
            with self.assertRaises(RuntimeError):
                trim_mod.do_trim(7, 2, 8, rebuild=False)
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), [self.src.name])

    def test_real_trim_stamps_trimmed_flag(self):
        result = trim_mod.do_trim(7, 2.0, 8.0, rebuild=False)
        lib = self._lib_on_disk()
        new = [c for c in lib["clips"] if c["id"] == result["new_id"]][0]
        self.assertIs(new["trimmed"], True)
        self.assertEqual(new["trimmed_from"], 7)
        self.assertTrue(clip_common.is_trimmed_record(new))

    def test_trim_registers_new_copy_in_last_sort(self):
        result = trim_mod.do_trim(7, 2.0, 8.0, rebuild=False)
        data = json.loads(self.last_sort_path.read_text(encoding="utf-8"))
        self.assertEqual(data["ids"], [result["new_id"]])
        self.assertEqual(data["label"], "trimmed copy")
        # No playlists selected/created: ordered lists ride along empty.
        self.assertEqual(result["playlist_ids"], [])
        self.assertEqual(result["playlist_names"], [])

    def test_failed_trim_writes_no_last_sort(self):
        with self.assertRaises(ValueError):
            trim_mod.do_trim(7, 9, 2, rebuild=False)
        self.assertFalse(self.last_sort_path.exists())

    def test_trim_with_existing_and_new_playlists_and_trash_original(self):
        result = trim_mod.do_trim(
            7, 2.0, 8.0, trash_original=True, rebuild=False,
            playlist_ids=["pl-one", 42],
            new_playlist_names=["  Fresh Trim Picks  "])
        self.assertEqual(result["playlist_names"],
                         ["Existing List", "Second List", "Fresh Trim Picks"])
        self.assertEqual(result["playlist_ids"][:2], ["pl-one", 42])
        self.assertEqual(len(result["playlist_ids"]), 3)
        lib = self._lib_on_disk()
        self.assertEqual(len(lib["clips"]), 2)
        by_name = {p["name"]: p for p in lib["playlists"]}
        for name in ("Existing List", "Second List", "Fresh Trim Picks"):
            self.assertEqual(by_name[name]["clip_ids"].count(result["new_id"]), 1, name)
        created = by_name["Fresh Trim Picks"]
        # Ordered ids: existing selections in user order, then the
        # newly created playlist in creation order.
        self.assertEqual(result["playlist_ids"][2], created["id"])
        self.assertEqual(created["kind"], "custom")
        self.assertTrue(str(created["id"]).startswith("pl-"))
        new = [c for c in lib["clips"] if c["id"] == result["new_id"]][0]
        self.assertIs(new["trimmed"], True)
        self.assertEqual(new["trimmed_from"], 7)
        orig = [c for c in lib["clips"] if c["id"] == 7][0]
        self.assertEqual(orig["status"], "trashed")
        self.assertFalse(self.src.exists())
        self.assertTrue((self.root / "_trash" / self.src.name).is_file())

    def test_invalid_playlist_target_leaves_library_and_files_untouched(self):
        before_lib = self.lib_path.read_bytes()
        before_files = self._dir_files()
        cases = [
            ({"playlist_ids": ["no-such-playlist"]}, "no such playlist"),
            ({"new_playlist_names": ["existing list"]}, "already exists"),
            ({"new_playlist_names": ["Dup Name", "dup name"]}, "duplicate"),
            ({"new_playlist_names": ["   "]}, "must not be empty"),
            ({"playlist_ids": ["pl-one"], "new_playlist_names": ["SECOND LIST"]}, "already exists"),
        ]
        for kwargs, needle in cases:
            with self.assertRaises(ValueError, msg=str(kwargs)) as cm:
                trim_mod.do_trim(7, 2.0, 8.0, rebuild=False, **kwargs)
            self.assertIn(needle, str(cm.exception))
        self.assertEqual(self.lib_path.read_bytes(), before_lib)
        self.assertEqual(self._dir_files(), before_files)
        self.assertTrue(self.src.is_file())

    def test_serve_start_trim_with_playlists(self):
        real_run = subprocess.run

        def fake_run(cmd, *a, **k):
            if any("build_index.py" in str(c) for c in cmd):
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *a, **k)

        saved_jobs = {k: serve_index.TRIM_JOBS.pop(k) for k in list(serve_index.TRIM_JOBS)}
        try:
            with mock.patch.object(trim_mod.subprocess, "run", fake_run):
                bad_id = serve_index.start_trim(7, 2.0, 8.0, False, playlist_ids=["nope"])
                self.assertFalse(bad_id["ok"])
                self.assertIn("no such playlist", bad_id["message"])
                bad_name = serve_index.start_trim(7, 2.0, 8.0, False, new_playlist_names=["Existing List"])
                self.assertFalse(bad_name["ok"])
                self.assertIn("already exists", bad_name["message"])
                self.assertEqual(len(self._lib_on_disk()["clips"]), 1)
                started = serve_index.start_trim(
                    7, 2.0, 8.0, False, playlist_ids=["pl-one"],
                    new_playlist_names=["Serve Created"])
                self.assertTrue(started["ok"], started)
                job_id = started["job_id"]
                job = None
                for _ in range(150):
                    job = serve_index.trim_status(job_id).get("job") or {}
                    if job.get("status") in ("done", "failed"):
                        break
                    time.sleep(0.2)
                self.assertEqual(job.get("status"), "done", job)
                self.assertEqual(job["result"]["playlist_names"],
                                 ["Existing List", "Serve Created"])
                lib = self._lib_on_disk()
                by_name = {p["name"]: p for p in lib["playlists"]}
                self.assertEqual(by_name["Existing List"]["clip_ids"].count(job["result"]["new_id"]), 1)
                self.assertEqual(by_name["Serve Created"]["clip_ids"], [job["result"]["new_id"]])
        finally:
            serve_index.TRIM_JOBS.clear()
            serve_index.TRIM_JOBS.update(saved_jobs)

    def test_serve_start_trim_job_completes(self):
        real_run = subprocess.run

        def fake_run(cmd, *a, **k):
            if any("build_index.py" in str(c) for c in cmd):
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(cmd, *a, **k)

        saved_jobs = {k: serve_index.TRIM_JOBS.pop(k) for k in list(serve_index.TRIM_JOBS)}
        try:
            with mock.patch.object(trim_mod.subprocess, "run", fake_run):
                started = serve_index.start_trim(7, 2.3, 7.6, False)
                self.assertTrue(started["ok"], started)
                self.assertTrue(started["started"])
                job_id = started["job_id"]
                job = None
                for _ in range(150):
                    job = serve_index.trim_status(job_id).get("job") or {}
                    if job.get("status") in ("done", "failed"):
                        break
                    time.sleep(0.2)
                self.assertEqual(job.get("status"), "done", job)
                self.assertIn("-trimmed-", job["result"]["filename"])
                self.assertFalse(serve_index.trim_status("tjob-nope")["ok"])
                bad = serve_index.start_trim(999, 2, 8, False)
                self.assertFalse(bad["ok"])
                self.assertIn("no such clip", bad["message"])
        finally:
            serve_index.TRIM_JOBS.clear()
            serve_index.TRIM_JOBS.update(saved_jobs)


class TestEffectiveTrimSeek(unittest.TestCase):
    """C2 unit math: Matroska interior seek (pure helper, no ffmpeg)."""

    def test_matroska_halfway_into_gop(self):
        # GOP 2s: halfway 4.0 -> 6.0 is a 1.0s margin; -t shrinks by the same.
        self.assertEqual(
            trim_mod.effective_trim_seek(4.0, 6.0, KF_2S, 12.0, "matroska,webm"), (5.0, 5.0))
        # GOP 4s: halfway 4.0 -> 8.0 is a 2.0s margin.
        self.assertEqual(
            trim_mod.effective_trim_seek(4.0, 6.0, [0.0, 4.0, 8.0], 12.0, "matroska,webm"), (6.0, 4.0))

    def test_matroska_margin_capped_so_output_length_stays_positive(self):
        # Short trim from a long GOP: margin is capped at half the length.
        self.assertEqual(
            trim_mod.effective_trim_seek(4.0, 2.0, [0.0, 4.0, 8.0], 12.0, "matroska,webm"), (5.0, 1.0))

    def test_matroska_tiny_gop_floor(self):
        kf = [round(x * 0.2, 3) for x in range(0, 61)]
        self.assertEqual(
            trim_mod.effective_trim_seek(4.0, 6.0, kf, 12.0, "matroska,webm"), (4.25, 5.75))

    def test_matroska_no_next_keyframe_uses_duration(self):
        self.assertEqual(
            trim_mod.effective_trim_seek(4.0, 2.0, [0.0, 2.0, 4.0], 12.0, "matroska,webm"), (5.0, 1.0))

    def test_non_matroska_keeps_exact_keyframe_seek(self):
        for fmt in ("mov,mp4,m4a,3gp,3g2,mj2", "mp4", "", None):
            with self.subTest(fmt=fmt):
                self.assertEqual(
                    trim_mod.effective_trim_seek(4.0, 6.0, KF_2S, 12.0, fmt), (4.0, 6.0))

    def test_duration_tolerance_tightened(self):
        # Observed post-fix drift on the colour matrix is <= 0.2s (see the
        # colour tests below); 2.5s let a whole extra GOP through.
        self.assertLessEqual(trim_mod.DURATION_TOLERANCE_SEC, 0.5)
        self.assertGreater(trim_mod.DURATION_TOLERANCE_SEC, 0)


@unittest.skipUnless(TOOL_FFMPEG and TOOL_FFPROBE, "ffmpeg/ffprobe not found (PATH or find_tool)")
@unittest.skipUnless(__import__("importlib.util", fromlist=["util"]).find_spec("PIL"), "Pillow not installed")
class TestTrimColourFrames(unittest.TestCase):
    """C2+H4 regression: colour-segment clips through real do_trim.

    Adapted from repro-143/A/drivers/c2_h4_media.py: red segment is the
    "private" footage before the cut, blue is what must survive. Frames of
    the output are extracted and classified by dominant channel (resized
    1x1 mean colour, same R-vs-B rule as the driver).
    """

    @classmethod
    def _build(cls, src, segments, gop_frames, bf, audio_count=3):
        total = sum(d for _c, d in segments)
        cmd = [TOOL_FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
        for colour, dur in segments:
            cmd += ["-f", "lavfi", "-i", f"color={colour}:s=160x90:r=30:d={dur}"]
        freqs = (440, 880, 1320)
        for i in range(audio_count):
            cmd += ["-f", "lavfi", "-i", f"sine=frequency={freqs[i % len(freqs)]}:duration={total}"]
        nseg = len(segments)
        if nseg > 1:
            filt = "".join(f"[{i}:v]" for i in range(nseg)) + f"concat=n={nseg}:v=1:a=0[v]"
            cmd += ["-filter_complex", filt, "-map", "[v]"]
        else:
            cmd += ["-map", "0:v"]
        titles = ("game", "mic", "discord")
        for i in range(audio_count):
            cmd += ["-map", f"{nseg + i}:a"]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", str(bf),
                "-g", str(gop_frames), "-keyint_min", str(gop_frames), "-sc_threshold", "0",
                "-c:a", "aac"]
        for i in range(audio_count):
            cmd += [f"-metadata:s:a:{i}", f"title={titles[i]}"]
        cmd += [str(src)]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"colour clip build failed: {r.stderr[-400:]}")
        return total

    @classmethod
    def _probe_counts(cls, path):
        r = subprocess.run([TOOL_FFPROBE, "-v", "error", "-show_entries",
                            "stream=codec_type,codec_name:format=duration,format_name",
                            "-of", "json", str(path)],
                           capture_output=True, text=True, timeout=120)
        data = json.loads(r.stdout)
        counts = {"video": 0, "audio": 0}
        for s in data.get("streams", []):
            if s.get("codec_type") in counts:
                counts[s["codec_type"]] += 1
        return counts, float(data["format"]["duration"]), data["format"].get("format_name", "")

    @classmethod
    def _frame_classes(cls, path, frames_dir):
        from PIL import Image
        frames_dir.mkdir(parents=True, exist_ok=True)
        r = subprocess.run([TOOL_FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                            "-i", str(path), str(frames_dir / "f%04d.png")],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"frame extraction failed: {r.stderr[-400:]}")
        classes = []
        for p in sorted(frames_dir.glob("*.png")):
            red, _g, blue = Image.open(p).convert("RGB").resize((1, 1)).getpixel((0, 0))
            classes.append("R" if red > blue + 20 else ("B" if blue > red + 20 else "?"))
        return classes

    def _run_case(self, ext, gop_frames, bf, start, end, segments,
                  audio_count=3, trash_original=False):
        with tempfile.TemporaryDirectory(prefix="cv-colour-") as td_s:
            td = Path(td_s)
            root = td / "CLIPS"
            clip_dir = root / "DayZ" / "2026-12"
            clip_dir.mkdir(parents=True)
            src = clip_dir / f"colour.{ext}"
            total = self._build(src, segments, gop_frames, bf, audio_count=audio_count)
            in_counts, _in_dur, _in_fmt = self._probe_counts(src)
            lib_path = td / "library.json"
            lib = {"version": 1, "clips": [{
                "id": 1, "filename": src.name, "rel_path": f"DayZ/2026-12/{src.name}",
                "game": "DayZ", "date": "2026-12-02 20:03:11", "duration": total,
                "size": src.stat().st_size,
                "description": "Synthetic colour trim regression clip here.",
                "status": "sorted", "favorite": False, "slug": "colour-test",
                "poster_pct": 35, "source": "tester",
            }], "playlists": [], "game_colors": {}, "game_order": []}
            lib_path.write_text(json.dumps(lib), encoding="utf-8")
            saved = (trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS)
            trim_mod.ROOT = root
            trim_mod.LIB = lib_path
            trim_mod.TRASH_DIR = root / "_trash"
            clip_common.TOOLS = td / "tools"
            clip_common.TOOLS.mkdir(parents=True, exist_ok=True)
            trim_mod.clear_probe_cache()
            try:
                result = trim_mod.do_trim(1, start, end, trash_original=trash_original,
                                          rebuild=False)
                out = clip_dir / result["filename"]
                out_counts, out_dur, _out_fmt = self._probe_counts(out)
                classes = self._frame_classes(out, td / "frames")
                lib_after = json.loads(lib_path.read_text(encoding="utf-8"))
                return {
                    "result": result, "in_counts": in_counts, "out_counts": out_counts,
                    "out_duration": out_dur, "classes": classes,
                    "src_exists": src.is_file(),
                    "trashed_exists": (root / "_trash" / src.name).is_file(),
                    "lib_clips": lib_after["clips"],
                }
            finally:
                trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS = saved
                trim_mod.clear_probe_cache()

    def test_colour_trim_matrix_zero_precut_duration_and_all_audio(self):
        # (container, gop_frames, bf, requested_end, snapped_end)
        # GOP 120 (4s): end 10 would snap equidistantly to 8/12, so the
        # matrix trims 4-8 there (length 4) instead of 4-10 (length 6).
        combos = [(ext, gop, bf, end)
                  for ext in ("mkv", "mp4")
                  for gop, end in ((60, 10), (120, 8))
                  for bf in (2, 0)]
        for ext, gop, bf, end in combos:
            with self.subTest(container=ext, gop_frames=gop, bf=bf):
                data = self._run_case(ext, gop, bf, 4, end, [("red", 4), ("blue", 8)])
                self.assertEqual((data["result"]["start"], data["result"]["end"]),
                                 (4.0, float(end)))
                self.assertEqual(data["classes"].count("R"), 0,
                                 f"pre-cut red frames leaked into {ext} bf={bf} gop={gop}: "
                                 f"{''.join(data['classes'][:95])}")
                self.assertGreater(data["classes"].count("B"), 0)
                self.assertAlmostEqual(data["out_duration"], float(end) - 4.0, delta=0.5)
                self.assertEqual(data["in_counts"], {"video": 1, "audio": 3})
                self.assertEqual(data["out_counts"], {"video": 1, "audio": 3})

    def test_mkv_trim_from_zero_preserves_all_audio_and_trashes(self):
        data = self._run_case("mkv", 60, 2, 0, 4, [("blue", 8)], trash_original=True)
        self.assertEqual(data["classes"].count("R"), 0)
        self.assertGreater(data["classes"].count("B"), 0)
        self.assertAlmostEqual(data["out_duration"], 4.0, delta=0.5)
        self.assertEqual(data["out_counts"], {"video": 1, "audio": 3})
        self.assertFalse(data["src_exists"])
        self.assertTrue(data["trashed_exists"])
        orig = [c for c in data["lib_clips"] if c["id"] == 1][0]
        self.assertEqual(orig["status"], "trashed")

    def test_output_stream_count_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="cv-colour-fake-") as td_s:
            td = Path(td_s)
            root = td / "CLIPS"
            clip_dir = root / "DayZ" / "2026-12"
            clip_dir.mkdir(parents=True)
            src = clip_dir / "multi.mp4"
            self._build(src, [("blue", 8)], 60, 0, audio_count=3)
            donor = td / "donor.mp4"
            self._build(donor, [("blue", 8)], 60, 0, audio_count=1)
            lib_path = td / "library.json"
            lib = {"version": 1, "clips": [{
                "id": 1, "filename": src.name, "rel_path": f"DayZ/2026-12/{src.name}",
                "game": "DayZ", "date": "2026-12-02 20:03:11", "duration": 8,
                "size": src.stat().st_size,
                "description": "Synthetic colour trim regression clip here.",
                "status": "sorted", "favorite": False, "slug": "colour-test",
                "poster_pct": 35, "source": "tester",
            }], "playlists": [], "game_colors": {}, "game_order": []}
            lib_path.write_text(json.dumps(lib), encoding="utf-8")
            before_lib = lib_path.read_bytes()
            saved = (trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS)
            trim_mod.ROOT = root
            trim_mod.LIB = lib_path
            trim_mod.TRASH_DIR = root / "_trash"
            clip_common.TOOLS = td / "tools"
            clip_common.TOOLS.mkdir(parents=True, exist_ok=True)
            trim_mod.clear_probe_cache()

            def fake_run(_src, dst, _start, _length, progress_cb=None):
                shutil.copyfile(donor, dst)

            try:
                with mock.patch.object(trim_mod, "run_ffmpeg_trim", fake_run):
                    with self.assertRaises(ValueError) as cm:
                        trim_mod.do_trim(1, 0, 8, trash_original=True, rebuild=False)
            finally:
                trim_mod.ROOT, trim_mod.LIB, trim_mod.TRASH_DIR, clip_common.TOOLS = saved
                trim_mod.clear_probe_cache()
            self.assertIn("audio", str(cm.exception).lower())
            self.assertEqual(lib_path.read_bytes(), before_lib)
            self.assertTrue(src.is_file())
            self.assertEqual(sorted(p.name for p in clip_dir.iterdir()), [src.name])
            self.assertFalse((root / "_trash" / src.name).exists())


if __name__ == "__main__":
    unittest.main()
