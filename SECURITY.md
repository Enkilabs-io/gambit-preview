# Security

Please do not open a public issue for a security problem. The preferred way is GitHub's private vulnerability reporting on this repository: open the Security tab and choose Report a vulnerability. You can also email hello@enkilabs.io (subject: SECURITY) with a description and steps to reproduce. We aim to acknowledge reports within a few business days. This is a best-effort project with no bug bounty.

Notes for operators:

- Gambit fetches every domain in your watchlist. Only put domains you intend to scan in it, and run it on a network where outbound requests to those hosts are acceptable.
- Slack delivery only posts to `https://hooks.slack.com/...` URLs. Like the scanner, it connects directly and ignores proxy settings unless you set `GAMBIT_SLACK_USE_PROXY=1`. Email connects directly to `SMTP_HOST`, which you set yourself; it is not limited to public addresses, so a local relay works. The SMTP password is only sent over TLS (port 465, or STARTTLS), except to a relay on this machine.
- Keep `.env` out of version control. It may contain your webhook URL and SMTP password. Under Docker, those values are also visible through `docker inspect` to anyone who can run Docker on the host.
