# Security Policy

## Supported versions

| Version | Supported |
| ------- | --------- |
| Latest stable release (1.2.x) | Yes |
| Beta (1.3.x) | Yes |
| Older releases | No |

## Reporting a vulnerability

Please **do not** open a public issue with vulnerability details.

Use GitHub's private vulnerability reporting instead: on the repo page go to
**Security → Report a vulnerability**. If that option is not available, contact
the maintainer (ParaNyx) privately and keep details out of public threads
until a fix is ready.

ClipVault is local-first by design: the website only serves on `127.0.0.1`,
your clips never leave your PC, and the only upload that ever happens is the
explicit **Share** action (copy sent to Catbox). Reports involving that flow,
the local server, or path handling in the sorter are especially welcome.

Please never attach private clips, share links, or unredacted logs (absolute
paths/usernames) to any public report.
