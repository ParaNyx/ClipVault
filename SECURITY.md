# Security Policy

## Supported versions

| Version | Supported |
| ------- | --------- |
| Latest release (1.4.x) | Yes |
| Older releases | No |

## Reporting a vulnerability

Please **do not** open a public issue with vulnerability details.

Use GitHub's private vulnerability reporting instead: on the repo page go to
**Security → Report a vulnerability**. If that option is not available, contact
the maintainer (ParaNyx) privately and keep details out of public threads
until a fix is ready.

ClipVault is local-first by design: the website only serves on `127.0.0.1`,
and nothing leaves your PC except these explicit flows:

- **Sort inbox:** contact-sheet frames (not full videos) are sent to the model provider configured in your OpenCode.
- **Share:** a remuxed copy of that one clip (first audio track only, metadata stripped) is uploaded via the chosen host, only when you click Share.
- **Update check/install:** GitHub is contacted for the latest version (and the release is downloaded from GitHub on install).

Reports involving those flows, the local server, or path handling in the
sorter are especially welcome.

Please never attach private clips, share links, or unredacted logs (absolute
paths/usernames) to any public report.
