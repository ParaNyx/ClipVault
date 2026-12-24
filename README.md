<p align="center">
  <img src="assets/banner.png" alt="Clip Vault - drop clips in the inbox, the vault sorts them" width="100%">
</p>
<p align="center">
  <a href="https://github.com/ParaNyx/ClipVault#requirements"><img src="https://img.shields.io/badge/Windows-10%2F11-555555?style=flat-square&amp;logo=windows11&amp;logoColor=white" alt="Windows"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.13-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python"></a>
  <a href="https://github.com/ParaNyx/ClipVault/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-success?style=flat-square" alt="License"></a>
  <a href="https://github.com/ParaNyx/ClipVault/releases/latest"><img src="https://img.shields.io/github/v/release/ParaNyx/ClipVault?style=flat-square" alt="Latest release"></a>
  <a href="https://github.com/ParaNyx/ClipVault/releases"><img src="https://img.shields.io/github/downloads/ParaNyx/ClipVault/total?style=flat-square" alt="Downloads"></a>
</p>


<p align="center"><strong>Drop clips in the inbox. The vault sorts them, names them, and writes what actually happens in them — then gets out of your way.</strong></p>

<p align="center">Clip Vault keeps your recordings organized by game and date, and gives you a fast local website to browse, play, favorite, playlist and clean them up.</p>

---

## Screenshots

<p align="center">
  <img src="docs/demo.gif" alt="Clip Vault demo: browsing a real library, scrolling through game sections, and opening a clip in the lightbox" width="100%">
</p>

<p align="center">
  <img src="docs/screenshots/library.png" alt="Clip Vault with sidebar categories, playlists and favorites" width="49%">
  <img src="docs/screenshots/lightbox.png" alt="Clip Vault lightbox playing a clip with description, favorite and share actions" width="49%">
</p>

<p align="center"><sub>Real library captures (shared with permission). Your real clips never leave your PC - the site only runs on 127.0.0.1.</sub></p>

## Clip Vault in 20 seconds

- **Launch:** the Desktop shortcut starts a small local server on your PC and opens the vault website in your browser. That website *is* the app — sorting, reviewing, favorites, playlists, colors, sharing and updates all happen there.
- **Record** however you like (OBS, Medal, ShareX, Game Bar…) into one folder: `CLIPS\_inbox`.
- **Sort:** click **⇓ Sort inbox**. Clips are filed by game with a dated, descriptive name and a short description. Clips already in your library can be refreshed anytime with **⟳ Redescribe library** (descriptions/slugs/posters only — files don't move).
- **Browse:** play, search, star favorites, build playlists, recolor/reorder categories.
- **Share:** one click makes a browser-friendly copy and uploads it to Catbox for a direct MP4 link.
- **Unsure clips never get guessed into place** — they wait in **Review** for your one-click decision.

## Install (one time, ~1 minute)

1. Download the [latest release](https://github.com/ParaNyx/ClipVault/releases/latest) zip (or the repo ZIP / `git clone`), extract it anywhere.
2. Double-click **`Install.bat`**.
3. Point your recorder at `CLIPS\_inbox` (the clips folder next to the app), launch via the Desktop shortcut, hit **Sort inbox**. Done.

```
<anywhere>\
  ClipVault\                  ← the app (this repo)
    library.json              ← your database file: descriptions, favorites,
                                playlists, share links. Back this up!
  CLIPS\                      ← your clips folder (default name)
    _inbox\                   ← record clips into here
    DayZ\2026-12\             ← sorted clips, by game, then month
    _review\ \ _trash\        ← unsure clips / deleted clips land here
```

**Clips somewhere else?** The `CLIPS` folder above is just the *default* location. If your recordings live in a different folder, tell Clip Vault where that folder is by setting the `CLIPVAULT_LIBRARY` environment variable to its full path *before* running `Install.bat` (the name is historical — in code it means "the folder that contains `_inbox` and your game folders"). Everything else stays the same.

### What the installer does for you

| Piece | Automated? |
|---|---|
| Python 3 + ffmpeg | Yes — via `winget` if missing |
| Pillow (poster frames) | Yes — via `pip` |
| OpenCode CLI | Yes — via `winget` if missing |
| `CLIPS` folders + Desktop shortcut | Yes — created automatically |
| OpenCode sign-in / model provider | **Manual, once** — see Sorting below |

### Requirements

- **Windows 10/11**, **Python 3**, **ffmpeg**, **Pillow** (installer handles all of these)
- **OpenCode** with a **vision-capable model** (image input + tool use) — only for automatic Sort inbox (see below). Free models may require signing in to OpenCode first.
- Any screen recorder that saves into `_inbox` (OBS optional)

## How sorting works — and where OpenCode fits

Sorting has two halves: local Python does **all** file operations, and a model in OpenCode only **decides** what each clip shows. The worker can never move files itself.

```
recorder → CLIPS\_inbox
             │
             ▼  you click "Sort inbox"
  extract_frames.py        local Python + ffmpeg: probes each clip and
             │             extracts 4 frames per clip (+ dense/audio-peak extras on every clip) + a contact sheet
             ▼
  OpenCode worker          a vision model looks at the contact sheets and
             │             writes one decision per clip: game, slug
             │             (short activity name), one-sentence description,
             │             poster frame, confidence
             ▼
  apply_decisions.py       local Python: validates the decisions, then
                           moves/renames confident clips into
                           CLIPS\<Game>\<YYYY-MM>\, updates library.json,
                           rebuilds the website. Low-confidence or
                           unknown clips go to _review\ untouched.
```

So OpenCode is used for exactly one thing: **looking at frames and describing them**. Everything before and after that step is plain local Python that ships in this repo.

### Which model does the sorting?

Clip Vault picks the model for you, in this order:

1. Your explicit override: `CLIPVAULT_SORTER_MODEL=provider/model` (see below).
2. The first model from Clip Vault's built-in preference list that is **present in your OpenCode catalog** — all of them are free, vision-capable (image input), and tool-capable at the time of writing:

   `opencode/muse-ember-1.1-free` → `opencode/deepseek-v4.1-flash-free` → `opencode/subq-savant-1.4-free` → `opencode/nemotron-3.5-super-vl-free` → `opencode/minimax-m3-free` → `opencode/mimo-v2.5-free` → `opencode/qwen3.6-plus-free` → `opencode/kimi-k2.5-free` → `opencode/mimo-v2.6-flash-free` → `opencode/hy4-flash-free`

3. Otherwise, your OpenCode configured default — with a warning in the job log, because it might be a text-only model.

The list is re-checked every release: if a free model is retired or changed, the sorter simply skips it and uses the next available one. The model actually used is shown in the job progress, and the Sort button's tooltip always names the resolved model. Text-only models are never selected automatically — for example, OpenCode's free Big Pickle default cannot sort clips, because it cannot see images.

### Change the model yourself

Set the `CLIPVAULT_SORTER_MODEL` environment variable to any `provider/model` your OpenCode has configured (use `/models` inside OpenCode to copy an exact ID). It must support **image input and tool use**. Examples:

```powershell
# PowerShell, current session only:
$env:CLIPVAULT_SORTER_MODEL = "anthropic/claude-sonnet-5-5"

# Persistent for your user (applies to new terminals / relaunched Clip Vault):
setx CLIPVAULT_SORTER_MODEL "anthropic/claude-sonnet-5-5"
```

Close every Clip Vault server window and relaunch after changing it. Set it to `default` to go back to using your OpenCode configured default model instead of the automatic pick.

## Day to day

1. Double-click **Clip Vault** on your Desktop. A small black window starts the local server (stay open), and your browser opens the vault website — that's where you adjust everything: sorting, Review approvals, favorites, playlists, category colors/order, sharing and updates.
2. Record clips into the `_inbox` folder inside your clips folder (`CLIPS`).
3. Hit **⇓ Sort inbox**. Sorted categories glow until you've looked at them.
4. Anything the sorter isn't sure about waits in **Review** — open its card, pick the game (or invent a new category), done.
5. Deleted clips go to **Trash** first — restore anytime, or purge for good (trash also auto-empties after 30 days).

The `.cmd` files are just the engine under the hood — you normally never touch them.

## Sharing a clip with friends

Open a clip, hit **🔗 Share**, confirm — Clip Vault makes a browser-friendly MP4 copy, uploads it to **Catbox** (no account/keys, plays instantly, embeds in Discord), shows live progress, and verifies the link before saying "Done". Reload mid-share and the progress pill picks the job back up; your original file stays untouched.

Uploaded clips collect in **☁ Uploaded** with their link on the card and in the lightbox. Oversized clips are auto-compressed to fit Catbox's 200 MB limit.

## Updating

The vault checks GitHub for a newer release when it starts (at most once a day) or when you click **Check for updates**. If one exists, a pill appears bottom-right — expand **What's new** inside it to see the headline changes before installing.

**Install update (recommended):** downloads the release zip + `SHA256SUMS.txt`, verifies the SHA-256 (mismatch aborts), backs up the current code under `_update/backup-*`, swaps in the new version excluding `library.json` (your database file in the app folder) and generated files, restarts, and health-checks — rolling back automatically on failure (details in `_update/update-apply.log`). Your `CLIPS` folder is never touched.

Manual fallback: download the zip from the [latest release](https://github.com/ParaNyx/ClipVault/releases/latest), close the server, extract to a **new folder alongside** the old one, copy your `library.json` across (back it up!), run `Install.bat` there, launch the shortcut, then delete the old folder once confirmed.

_Maintainers:_ bump `VERSION` in `tools/clip_common.py` in the same PR as the changelog entry (CI enforces it), then run `scripts/build-release.ps1 -CreateRelease -NotesFile <notes.md>` — it refuses releases without a matching checksum asset.

## Privacy, in plain words

- The website runs **only on your computer** (`127.0.0.1`). Nobody else can reach it.
- **Videos are never in this repo**, and your generated files (`index.html`, `thumbs/`, `descriptions.csv`) are rebuilt locally and gitignored. `library.json` — one file in the **app** folder, not in your clips folder — is your personal database (descriptions, favorites, playlists, share links); keep it private and backed up.
- Nothing leaves your machine except:
  - **Sort inbox:** contact-sheet frames (not full videos) to the model provider configured in your OpenCode.
  - **Share:** a compressed copy of that one clip to Catbox — only when you click Share.
  - **Update check/install:** GitHub's public Releases API (IP/User-Agent/timestamp only, like any API call; zip + checksum downloads on install).

<details>
<summary><b>Troubleshooting</b></summary>

- **Windows can't find Python after installing** — Python was installed but this window/Explorer is still using the old PATH. Close every terminal, restart Explorer (Task Manager → Windows Explorer → Restart) or sign out/in, open a fresh terminal, then re-run `Install.bat`. The installer and launcher now also look in Python's standard install folders and via the `py` launcher, so this should be rare.

- **Sort inbox says OpenCode CLI not found** — automatic sorting needs the OpenCode desktop app (or CLI on PATH) with a provider configured. Install from opencode.ai, open it once to sign in / set up a provider, close every Clip Vault server window, relaunch. Manual Review approval still works without it. If sorting puts everything in Review, your default model is probably text-only — set `CLIPVAULT_SORTER_MODEL` (see above).
- **Sort button says "open via shortcut"** — you're viewing the page as a plain file. Use the Desktop shortcut instead so the local server is running.
- **"Inbox is empty"** — no new recordings in `_inbox` yet, or OBS saved them somewhere else. Check the recording path in OBS settings.
- **A clip landed in Review** — that's on purpose. Open it, pick the right game (or invent one), approve. It'll file itself correctly.
- **Changed my mind about a delete** — Trash section → Restore. Nothing is gone for good until you purge it (or 30 days pass).
- **Buttons say "unknown endpoint" / share won't start** — an old server window is still running stale code. Close *every* Clip Vault server window and relaunch via the Desktop shortcut, then hard-refresh the page (Ctrl+F5). Launching a different version while one is already running now warns you instead of silently opening the stale page.
- **Share fails with "too long to share"** — trim the clip shorter, then share again.
- **Share seems slow** — large clips compress locally first (watch the progress %), then upload. Catbox plays instantly once the upload finishes.

</details>

<details>
<summary><b>For tinkerers</b></summary>

| Piece | What it does |
|---|---|
| `tools/serve_index.py` | Local server: website, sort trigger, review/share/update APIs |
| `tools/extract_frames.py` | Grabs frames (4 base + dense/audio-peak extras on every clip) + metadata from inbox clips |
| `tools/redescribe.py` | Refreshes descriptions/slugs/posters of existing library clips in place (backup first, no file moves) |
| `tools/WORKER.md` | Standing instructions for the sorting worker |
| `tools/apply_decisions.py` | Validates worker decisions, moves/renames files, updates `library.json` |
| `tools/apply_review.py` | Website actions: review approvals, trash/restore/purge, favorites, playlists, colors, ordering |
| `tools/build_index.py` | Regenerates `index.html`, posters and `descriptions.csv` from `library.json` |
| `tools/share.py` | Compress + upload a clip to Catbox, return a share link |
| `tools/apply_update.py` | Detached updater: swaps a verified release in and restarts (with rollback) |
| `scripts/build-release.ps1` | Maintainer release builder: clean zip + `SHA256SUMS.txt`, optional GitHub release |
| `library.json` | Your database file (in the app folder): clips, games, colors, playlists, favorites, order, share links |

Design backups live in `tools/backups/` if you ever want to roll the look back.

</details>

## What's new

- **v1.4.7** - Quick fix: Clip Vault now finds the OpenCode CLI in current desktop installs (flat layout) as well as older ones, so Sort inbox no longer reports OpenCode missing after a desktop update. Includes everything from v1.4.6.
- **v1.4.6** - Security hardening batch plus a sorter lockdown rework: trims no longer leak pre-cut frames or drop audio tracks, shares always upload a clean remuxed copy (never your original file), folder-deletion and page-injection holes are closed, and malformed batches can't leave clips half-moved. The automatic sorter now only ever uses free vision models, switches models safely only before any work is committed, kills stuck workers cleanly, and refuses to start rather than spending your money. Includes everything from v1.4.5.
- **v1.4.5** - Small hardening and reliability fixes: shared links are now https-only; trim validation is steadier when clips are edited at the same time, and repeated trim checks are faster; ffmpeg/ffprobe discovery is more reliable; and command-line sorter errors are reported cleanly instead of as a traceback. Includes everything from v1.4.4.
- **v1.4.4** - Security and reliability hardening: page generation is hardened against malicious library data; trim no longer overwrites concurrent edits; the command-line sorter now runs caged like the web sorter; steadier ffmpeg/ffprobe discovery; bounded update/share downloads; faster trim keyframe loading. Includes everything from v1.4.3.
- **v1.4.3** - Bugfix: console windows no longer flash on Windows when trimming or using other actions. Includes everything from v1.4.2.

<details>
<summary><b>Older releases</b></summary>

- **v1.4.2** (beta) - Trim gets polish: smoother drag and playhead handling, a still frame shown while saving, a Trimmed category, and playlist chips so a trimmed copy can land straight into existing or new playlists. After saving you land on the trimmed clip (marked NEW) and your current view is preserved. Also fixes finding ffmpeg/ffprobe when they aren't on the PATH, and a dark-styling fix for the sort dropdown. Under the hood, the automatic sorter now runs inside a generated permission cage — a per-job locked-down config that is verified before the worker starts, so sorting stays least-privilege by default. Includes everything from v1.4.1.
- **v1.4.1** (beta) - Trim a clip to just the moment: pick a start and end (it snaps to keyframes and copies the stream, so there's no slow re-encode), save it as a new copy — optionally moving the original to trash — then redescribe the copy afterwards. The update pill's What's new now groups notes across multiple newer versions, so jumping more than one release still shows everything in between.
- **v1.4.0** - Web UI redesign: centered vault-door background, new vault-wheel badge logo (steel + amber), Sora/Manrope type, transparent top bar with scrolled tint; brand assets re-exported (banner, social preview, logo/favicon, screenshots, demo GIF). Includes the 1.3.6 dense-for-every-length sorter, the 1.3.7 description nudge, and diff-audit hardening (Host validation, restore containment, manifest-direct redescribe, redirect allowlist).
- **v1.3.9** (beta) - Web UI redesign: calmer vault-door background (centered, static), new vault-wheel badge logo in steel + amber, Sora/Manrope type, transparent top bar with scrolled tint, and no sidebar guide text. Brand assets (banner, social preview, logo, favicon, screenshots, demo GIF) re-exported to match. No workflow changes. Includes everything from the v1.3.6/v1.3.7 betas.
- **v1.3.8** (beta) - Web UI cleanup from the ui-deslop audit: emoji icons replaced with text labels, ambient background/title animation and per-card blur removed (static brand look kept), custom cursor and Nyan Cat removed, dead CSS deleted, footer shortened, wrong log path in failure toasts fixed. No workflow changes. Includes everything from the v1.3.6/v1.3.7 betas.
- **v1.3.7** (beta) - Longer descriptions on long clips: the sorter prompt now nudges clips over ~30s toward 25-32 words in two sentences (staying under the 35-word guardrail), spending the extra words on distinctive details instead of one compressed comma-joined sentence. Prompt-only change; includes everything from the v1.3.6 beta.
- **v1.3.6** (beta) - Dense sorter frames for every clip length: the dense + audio-peak extra frames previously reserved for clips over 30s (with scaled spacing on short clips) now apply below 30s too, testing whether long-clip description quality carries over to short clips. Includes everything from the v1.3.3–v1.3.5 betas.
- **v1.3.5** (beta) - New **Redescribe library** button: re-analyzes clips already in your library and refreshes their descriptions, slugs and posters in place (with a `library.json` backup first) — files, categories, favorites and playlists don't move. Includes everything from the v1.3.3/v1.3.4 betas.
- **v1.3.4** (beta) - Hotfix: sending a clip to review (or restoring/purging from the lightbox) no longer fails with a Windows file-in-use error when the clip was just playing — the player is released first and file moves retry briefly on transient locks, with a plain-language message if still locked.
- **v1.3.3** (beta) - Security hardening batch from the baseline audit: state-changing requests now require the page's session token (websites can't press buttons), playlist-name XSS closed, library writes are atomic, release zips are staged from tracked files only, and the update pill no longer lingers after installing. Hardening throughout: contained file paths, capped request bodies and zip extraction, own-profile tool lookup, formula-safe CSV export, least-privilege CI token.
- **v1.3.2** - Launch guard: starting a different Clip Vault version while one is already running now shows a clear warning instead of silently serving the stale version; the update pill can expand a short What's new summary in place. CI gains synthetic-media tests for the frame/audio extraction pipeline.
- **v1.3.1** (beta) - Sorter accuracy polish: silent audio tracks no longer produce junk audio-peak frames (loudness gate - finite peaks only, silent-track floor, peaks must stand above the clip's median level). Clips 15-30s now also get up to 2 gated audio-peak frames; over 30s unchanged.
- **v1.3.0** (beta) - Sorter accuracy beta: clips over 30s get dense + audio-peak frames and higher-resolution frame extraction, descriptions can run a little longer on long clips, and a word-count guardrail keeps description style consistent.
- **v1.2.10** - Day subheadings inside game categories are easier to read (brighter pill styling instead of dim grey text).
- **v1.2.9** - Game categories are now grouped by recording day (newest first, with day subheadings); Review/Favorites stay flat. Fixed a race where deleting clips quickly could show a network error while the server still applied the action.
- **v1.2.8** - Fixed the website not refreshing after sorting finishes (no-cache headers + cache-busting reload, so the newly sorted library actually appears), and tuned sorter recognition/description instructions (full-size frame checks for HUD cues).
- **v1.2.7** - Fixed Python detection on fresh installs: the installer refreshes PATH after installing Python and falls back to standard install locations / the `py` launcher (the desktop launcher does the same), so a just-installed Python is no longer missed. Thanks Alite for testing the fresh install and bringing this to our attention.
- **v1.2.6** - Clean-baseline test release: version bump only, no functional changes from v1.2.5.
- **v1.2.5** - OpenCode setup notes now mention you may need to sign in (free console account) or connect a model provider before free sorter models become available.
- **v1.2.4** - Automatic sorting auto-selects a vision-capable model from your OpenCode catalog (text-only defaults such as Big Pickle are skipped); the installer installs the OpenCode CLI via winget when missing and checks sorter-model availability.
- **v1.2.3** - Sidebar footer polish: the "Made by ParaNyx" credit and version line now blend in as plain footer text instead of a separate gradient box; generated page rebuilds after updates so UI changes show up immediately.
- **v1.2.2** - Credit and version pinned to the bottom of the sidebar; fixed the generated page going stale across in-app updates.
- **v1.2.0** - Update checker: checks GitHub at startup (daily) and via the sidebar **Check for updates** button, with one-click **Install update** — downloads the release zip, verifies its SHA-256, backs up, swaps (excluding your `library.json`), restarts, and rolls back automatically if the new version fails its health check.
- **v1.1.5** — New **☁ Uploaded** category collecting every clip you've shared, with the link on the card and in the lightbox. Sharing is now Catbox-only: one host, no accounts or keys, plays instantly, still with live progress.
- **v1.1.4** — Live share progress (upload %) with resume-after-reload, one-click `Install.bat` setup.
- **v1.1.2** — Portable launchers (work from any folder), first-run auto-build of the site.
- **v1.1.1** — Encoder auto-detection for sharing (test-encodes candidates so a listed-but-broken encoder can't fail a share).
- **v1.1** — Clip sharing with playable links, favorites & custom playlists, per-category colors, drag-to-reorder, collapsible sidebar, live free-space, automatic creation of new game categories.

</details>
