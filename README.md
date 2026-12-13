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

<p align="center">Clip Vault keeps your recordings organized by game and date, and gives you a fast local website to browse, play, favorite, playlist and clean them up. Tung Tung approved. 🪵</p>

---

## Screenshots

<p align="center">
  <img src="docs/demo.gif" alt="Clip Vault demo: browsing a demo library, scrolling through game sections, and opening a clip in the lightbox" width="100%">
</p>

<p align="center">
  <img src="docs/screenshots/library.png" alt="Clip Vault library with sidebar categories, playlists and favorites" width="49%">
  <img src="docs/screenshots/lightbox.png" alt="Clip Vault lightbox playing a clip with description, favorite and share actions" width="49%">
</p>

<p align="center"><sub>Demo library with synthetic clips. Your real clips never leave your PC - the site only runs on 127.0.0.1.</sub></p>

## Use it (the 10-second version)

1. Double-click **Clip Vault** on your Desktop. Your browser opens the vault.
   *(Leave the little black window open — that's the local server doing the work behind the scenes.)*
2. Record clips into the `_inbox` folder inside your `CLIPS` library (OBS recording path, or wherever your replays land).
3. Back on the website, hit **⇓ Sort inbox**. New clips get filed into the right game folder with a dated, descriptive name, and their category glows until you've looked at it.
4. Anything the sorter isn't sure about waits in **Review** — open its card, pick the game (you can even invent a new category), done.
5. Star the bangers (**★ Favorites**), build **playlists**, recolor categories, drag them into your preferred order. Clips you've already shared gather in **☁ Uploaded**, each with its link ready to open or copy. Deleted clips go to **Trash** first — restore them anytime, or purge them for good (trash also auto-empties after 30 days).

That's it. The `.cmd` files are just the engine under the hood — you normally never touch them.

## One-time setup on a new PC (the 1-minute version)

1. Download the [latest release](https://github.com/ParaNyx/ClipVault/releases/latest) zip, the repo ZIP (green **Code** button above), *or* `git clone` it, anywhere you like. **OpenCode** is only needed for the automatic sorter worker; OBS is optional — any recorder that saves into `_inbox` works.
2. **Double-click `Install.bat`** — that's the whole setup. It:
   - installs **Python 3** and **ffmpeg** via `winget` if they're missing,
   - installs Pillow (`python -m pip install Pillow`),
   - creates your media library next to the repo (below),
   - puts the **Clip Vault** shortcut (CV icon) on your Desktop.
3. Point your recorder at `<library>\_inbox`, double-click the **Clip Vault** shortcut, hit **Sort inbox**. Done forever.

Your clips live in a sibling folder next to the repo:

```
<anywhere>\
  ClipVault\        ← this repo
  CLIPS\            ← your clips: game folders + _inbox \ _review \ _trash
```

(Different library location? Set the `CLIPVAULT_LIBRARY` environment variable to its path before running the installer.)

## Requirements

- **Windows 10/11**
- **Python 3** and **ffmpeg** - `Install.bat` installs both via winget if missing
- **Pillow** - installed by `Install.bat` (also listed in `requirements.txt`)
- **OpenCode** (desktop app or CLI from opencode.ai) - **required for automatic Sort inbox sorting only**, with a **vision-capable model** (image input + tool use) configured in it. Text-only models cannot sort clips (for example OpenCode's free Big Pickle default is text-only), so the sorter automatically picks a free vision-capable model from your OpenCode catalog when one is available; set `CLIPVAULT_SORTER_MODEL=provider/model` to pin your own. Browsing, manual Review approval, sharing and updates all work without OpenCode; the installer installs the OpenCode CLI via winget if it's missing and warns you if no suitable sorter model is available after that, and the Sort button shows "(needs OpenCode)" when it is missing. Free models may require signing in to OpenCode (a free OpenCode Console account) or connecting a model provider first — if sorting reports no available sorter model, open OpenCode once, sign in / connect a provider, then restart Clip Vault.
- Any screen recorder that saves into `_inbox` (OBS optional)

## Sharing a clip with friends

Open a clip, hit **🔗 Share**, confirm — the vault makes a browser-friendly MP4 copy, uploads it to **Catbox**, and gives you a direct MP4 link that plays right in the browser and embeds in Discord. Catbox is the only host: no account, no keys, and no server-side processing wait — the link plays the instant the upload finishes. You'll see live progress the whole way (compressing → uploading %), and it verifies the returned link responds before saying "Done". Reload the page mid-share and the progress pill picks the job back up. Your original file stays untouched at home; only the copy leaves the machine, and only when you click Share.

Once a clip has been uploaded, its link is saved on the clip: it shows in the lightbox (**Copy link**), as a **🔗 Link** chip on the card, and the clip collects in the **☁ Uploaded** category in the sidebar — everything you've ever shared, in one place. Oversized clips are automatically compressed smaller until they fit Catbox's 200 MB limit.

## Updating

When the vault starts, Clip Vault checks GitHub once (at most once a day) for a newer release — or click **Check for updates** in the sidebar any time. If a new version exists, a pill appears bottom-right.

**Install update (recommended):** click **Install update** in the pill. Clip Vault downloads the release zip and its `SHA256SUMS.txt` from GitHub, verifies the zip's SHA-256 (a mismatch aborts before anything is written), backs up the current code under `_update/backup-*`, swaps in the new version — excluding your `library.json` and generated files — restarts itself, and health-checks the new version. If the new version doesn't come up, it rolls back automatically. Details land in `_update/update-apply.log`. Your clips live in the sibling `CLIPS` folder and are never touched by an update.

Manual fallback, if you'd rather do it by hand:

1. Open the [latest release](https://github.com/ParaNyx/ClipVault/releases/latest) and download the zip asset.
2. Close the Clip Vault server window if it's running.
3. Extract the zip to a **new folder alongside** your current one (e.g. `ClipVault-next`) — don't extract over your current folder.
4. Copy your `library.json` from the old folder into the new one — that's your personal database (descriptions, favorites, playlists, share links). Back it up!
5. Run `Install.bat` in the new folder. It sets up Python/ffmpeg/Pillow if needed and repoints the Desktop shortcut at the new folder.
6. Double-click the **Clip Vault** shortcut. Delete the old folder once you've confirmed the new one works.

_Maintainers:_ bump `VERSION` in `tools/clip_common.py`, tag `vX.Y.Z`, and attach both `ClipVault-vX.Y.Z.zip` and a `SHA256SUMS.txt` (the zip's SHA-256) to the release — the in-app installer refuses releases without a matching checksum.

## Privacy, in plain words

- The website runs **only on your computer** (`127.0.0.1`). Nobody else can reach it.
- **Videos are never in this repo.** The generated website (`index.html`), posters (`thumbs/`) and `descriptions.csv` are rebuilt locally on first run and are gitignored — your `CLIPS` folder stays yours. `library.json` is your local personal database (descriptions, favorites, playlists, saved share links): keep your own copy private and backed up; a fresh clone starts from an empty skeleton.
- Nothing is uploaded anywhere except when you explicitly use **Share** on a clip, or when you click **Sort inbox** (extracted contact-sheet frames — not full videos — are sent to the model provider configured in your OpenCode for analysis). The only other network traffic is the optional update check: when the vault starts (at most once a day) or when you click **Check for updates**, the local server asks GitHub's public Releases API whether a newer Clip Vault exists. No clip data or personal info is sent — GitHub only sees the request itself (IP, User-Agent, timestamp), like any API call. If you click **Install update**, it additionally downloads that release's zip and checksum file from GitHub, verifies them, and restarts the local server.

## Troubleshooting

- **Sort inbox says OpenCode CLI not found** - automatic sorting needs the OpenCode desktop app (or its CLI on PATH) with a model provider configured. Install it from opencode.ai, open it once to set up a provider, then close every Clip Vault server window and relaunch. Manual Review approval still works without it. If sorting puts everything in Review or the worker cannot see frames, your OpenCode default model is probably text-only — set `CLIPVAULT_SORTER_MODEL` to a vision-capable provider/model (see Requirements).

- **Sort button says "open via shortcut"** — you're viewing the page as a plain file. Use the Desktop shortcut instead so the local server is running.
- **"Inbox is empty"** — no new recordings in `_inbox` yet, or OBS saved them somewhere else. Check the recording path in OBS settings.
- **A clip landed in Review** — that's on purpose. Open it, pick the right game (or invent one), approve. It'll file itself correctly.
- **Changed my mind about a delete** — Trash section → Restore. Nothing is gone for good until you purge it (or 30 days pass).
- **Buttons say "unknown endpoint" / share won't start** — an old server window is still running stale code. Close *every* Clip Vault server window and relaunch via the Desktop shortcut, then hard-refresh the page (Ctrl+F5).
- **Share fails with "too long to share"** — even after recompressing smaller, the clip exceeds Catbox's 200 MB limit. Trim the clip shorter first, then share again.
- **Share seems slow** — large clips compress locally first (watch the progress %), then upload. Catbox plays instantly once the upload finishes; there's no processing stage to wait on.

## For tinkerers

| Piece | What it does |
|---|---|
| `tools/serve_index.py` | Local server: website, sort trigger, review/share APIs |
| `tools/extract_frames.py` | Grabs 4 frames + metadata from inbox clips |
| `tools/WORKER.md` | Standing instructions for the sorting worker |
| `tools/apply_decisions.py` | Validates worker decisions, moves/renames files, updates the library |
| `tools/apply_review.py` | Website actions: review approvals, trash/restore/purge, favorites, playlists, colors, ordering |
| `tools/build_index.py` | Regenerates `index.html`, posters and `descriptions.csv` from `library.json` |
| `tools/share.py` | Compress + upload a clip to Catbox, return a share link |
| `library.json` | Source of truth: clips, games, colors, playlists, favorites, order, share links |

Design backups live in `tools/backups/` if you ever want to roll the look back.

## What's new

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
