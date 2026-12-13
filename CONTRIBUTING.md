# Contributing to ClipVault

Thanks for helping out! ClipVault is a small solo-team project (maintainers:
[@ParaNyx](https://github.com/ParaNyx) and [@ssttqqrr](https://github.com/ssttqqrr)),
so the workflow is deliberately simple: small PRs, quick reviews, no drama.

## Setup

1. Clone the repo anywhere, then run `Install.bat` — it installs/verifies
   Python 3, ffmpeg and Pillow, checks for OpenCode, and puts the
   **Clip Vault** shortcut on your Desktop.
2. For development you only need Python 3 and ffmpeg on your PATH
   (the installer handles both via winget), plus:

   ```powershell
   python -m pip install -r requirements.txt
   ```

3. Automatic **Sort inbox** sorting additionally needs OpenCode with a
   vision-capable model configured (see Requirements in the README).
   You can develop and test everything else without it.

Working on the sorter or the website? Use a **copy** of a library for
experiments — never test file-moving code against your real CLIPS folder.
Synthetic/demo clips only in tests and screenshots.

## Workflow

- **Branch + PR for every change** (no direct pushes to `main`, except
  maintainer release bumps). Branch names like `feat/...`, `fix/...`,
  `docs/...`.
- Keep PRs small and single-purpose. Title = short summary; body = what
  changed, why, and how you tested it. Link the issue with `Fixes #n`
  when there is one.
- Before opening, run:

  ```powershell
  python -m unittest discover -s tests -v
  python -m compileall -q tools
  ```

- CODEOWNERS auto-requests the other collaborator as reviewer. Address
  comments with follow-up commits, then **squash-merge** and delete
  the branch.
- **Never commit generated or personal artifacts:** `index.html`,
  `thumbs/`, `descriptions.csv`, anything from a real `CLIPS` library
  (clips, `_inbox` contents), your real `library.json` contents
  (the committed skeleton is fine), `_update/`, `dist/`, `__pycache__/`.

## Sorter changes

The sorting pipeline is: `extract_frames.py` → decisions → `apply_decisions.py`
(see `tools/WORKER.md` for the decision schema and hard rules). File moves
must stay inside those scripts — never move clips by hand in code paths.
If you change the decision schema, update `WORKER.md` and the tests together.

## Releases (maintainers)

Bump `VERSION` in `tools/clip_common.py` **in the same PR** as the docs changes — CI enforces that the README changelog's top entry, the bug-template example version, and `SECURITY.md`'s supported series all match `VERSION` (`tests/test_version_consistency.py`), and `build-release.ps1` re-checks before publishing. Merge, then:

```powershell
.\scripts\build-release.ps1 -CreateRelease -NotesFile .\your-notes.md
```

This builds `ClipVault-vX.Y.Z.zip` + `SHA256SUMS.txt` under `dist/`,
asserts the version inside the zip, creates the tag/release if needed,
and verifies nothing by itself — download the published assets afterwards
and compare hashes. Only the latest release is kept downloadable.

## Bugs and security

Use the bug-report template (redact paths/usernames, **never attach real
clips**). For vulnerabilities, follow `SECURITY.md` — please don't open a
public issue with exploit details.

By participating you agree to our [Code of Conduct](CODE_OF_CONDUCT.md).
