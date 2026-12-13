# Clip Vault

**Drop clips in the inbox. The vault sorts them, names them, and writes what actually happens in them — then gets out of your way.**

Clip Vault keeps your recordings organized by game and date, and gives you a fast local website to browse, play, favorite, playlist and clean them up. Tung Tung approved. 🪵

## Use it (the 10-second version)

1. Double-click **Clip Vault** on your Desktop. Your browser opens the vault.
   *(Leave the little black window open — that's the local server doing the work behind the scenes.)*
2. Record clips into the `_inbox` folder inside your `CLIPS` library (OBS recording path, or wherever your replays land).
3. Back on the website, hit **⇓ Sort inbox**. New clips get filed into the right game folder with a dated, descriptive name, and their category glows until you've looked at it.
4. Anything the sorter isn't sure about waits in **Review** — open its card, pick the game (you can even invent a new category), done.
5. Star the bangers (**★ Favorites**), build **playlists**, recolor categories, drag them into your preferred order. Deleted clips go to **Trash** first — restore them anytime, or purge them for good (trash also auto-empties after 30 days).

That's it. The `.cmd` files are just the engine under the hood — you normally never touch them.

## One-time setup on a new PC (the 1-minute version)

1. Download this repo as a ZIP (green **Code** button above) *or* `git clone` it, anywhere you like. **OpenCode** is only needed for the automatic sorter worker; OBS is optional — any recorder that saves into `_inbox` works.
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

## Sharing a clip with friends

Open a clip, hit **🔗 Share**, confirm — the vault makes a browser-friendly MP4 copy, uploads it to a free host, and gives you a link that plays right in the browser and embeds in Discord. You'll see live progress the whole way (compressing → uploading % → processing on the host), and it only says "Done" once the link actually plays. Reload the page mid-share and the progress pill picks the job back up. Your original file stays untouched at home; only the copy leaves the machine, and only when you click Share.

The share dialog lets you pick the host: **Auto/Catbox** is the default — the file plays the instant the upload finishes, with no server-side processing wait. **Streamable** gives you a proper watch page with slick embeds, but its server transcodes after upload, so large clips can sit in "processing" for minutes before the link plays; pick it in the dialog when you want that watch page. For Streamable, create a free account and set two environment variables (their upload API uses HTTP Basic Auth):

```powershell
setx STREAMABLE_USERNAME "your-username-or-email"
setx STREAMABLE_PASSWORD "your-password"
```

Then restart the server (close its window, relaunch via the shortcut) and choose Streamable in the share dialog. If Streamable ever rejects the upload, sharing falls back to Catbox automatically. Never put these credentials in git or share them anywhere; env vars only.

## Privacy, in plain words

- The website runs **only on your computer** (`127.0.0.1`). Nobody else can reach it.
- **Videos are never in this repo.** The generated website (`index.html`), posters (`thumbs/`) and `descriptions.csv` are rebuilt locally on first run and are gitignored — your `CLIPS` folder stays yours. `library.json` is your local personal database (descriptions, favorites, playlists): keep your own copy private and backed up; a fresh clone starts from an empty skeleton.
- Nothing is uploaded anywhere except when you explicitly use **Share** on a clip.

## Troubleshooting

- **Sort button says "open via shortcut"** — you're viewing the page as a plain file. Use the Desktop shortcut instead so the local server is running.
- **"Inbox is empty"** — no new recordings in `_inbox` yet, or OBS saved them somewhere else. Check the recording path in OBS settings.
- **A clip landed in Review** — that's on purpose. Open it, pick the right game (or invent one), approve. It'll file itself correctly.
- **Changed my mind about a delete** — Trash section → Restore. Nothing is gone for good until you purge it (or 30 days pass).
- **Buttons say "unknown endpoint" / share won't start** — an old server window is still running stale code. Close *every* Clip Vault server window and relaunch via the Desktop shortcut, then hard-refresh the page (Ctrl+F5).
- **Share seems stuck at "Processing…"** — the host is transcoding the copy server-side. Wait for it to flip to Done (the link plays once processing finishes); very large clips can take a few minutes.

## For tinkerers

| Piece | What it does |
|---|---|
| `tools/serve_index.py` | Local server: website, sort trigger, review/share APIs |
| `tools/extract_frames.py` | Grabs 4 frames + metadata from inbox clips |
| `tools/WORKER.md` | Standing instructions for the sorting worker |
| `tools/apply_decisions.py` | Validates worker decisions, moves/renames files, updates the library |
| `tools/apply_review.py` | Website actions: review approvals, trash/restore/purge, favorites, playlists, colors, ordering |
| `tools/build_index.py` | Regenerates `index.html`, posters and `descriptions.csv` from `library.json` |
| `tools/share.py` | Compress + upload a clip, return a share link |
| `library.json` | Source of truth: clips, games, colors, playlists, favorites, order |

Design backups live in `tools/backups/` if you ever want to roll the look back.

## What's new

- **v1.1.2** — Portable launchers (work from any folder), first-run auto-build of the site, Streamable auto-fallback to Catbox.
- **v1.1.1** — Streamable username/password auth, encoder auto-detection for sharing.
- **v1.1** — Clip sharing with playable links, favorites & custom playlists, per-category colors, drag-to-reorder, collapsible sidebar, live free-space, automatic creation of new game categories.
