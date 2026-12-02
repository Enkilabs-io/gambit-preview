# Gambit

Track the public signals aimed at AI crawlers and assistants on your competitors' websites, and get a weekly digest in Slack or email when that changes.

**Not a coder?** You can run Gambit without a terminal. See [No-code quick start](#no-code-quick-start): six steps, all in your web browser, free on your own GitHub account.

Gambit scans a list of domains for public signals aimed at AI crawlers and assistants (`llms.txt`, AI bot rules in `robots.txt`, structured data, sitemaps), scores each site, saves a snapshot, and every week tells you what moved: a competitor published `llms.txt`, started blocking GPTBot, added structured data, grew its sitemap, or posted a burst of new jobs.

- **Self-hosted.** Put your domains in `data/watchlist.csv`, copy `.env.example` to `.env`, then run `docker compose up -d --build` (steps below). State is plain JSON files in a folder. No database, no account, no telemetry.
- **Keyless scan.** The scanner needs no API keys. It reads a handful of public pages per domain, politely.
- **MIT licensed.** Use it, fork it, ship it.

## Get the code

```bash
git clone https://github.com/Enkilabs-io/gambit.git
cd gambit
```

Every command below runs from that folder.

## Try the demo (no config)

Render the demo with fictional data (a made-up cohort of companies from mixed industries; Gambit works for any industry). The build downloads the base image and Python packages once; the demo itself makes no network requests:

```bash
(umask 077 && mkdir -p data)   # private: only you can read what Gambit writes there
docker build -t gambit-core .
docker run --rm --security-opt no-new-privileges:true \
  --cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID \
  -v "$PWD/data:/data" gambit-core demo
```

The extra flags match what `docker-compose.yml` sets: the container gets only the three capabilities it needs to hand `data/` to a non-root user, and nothing inside it can gain new privileges. Plain `docker run` without them also works.

Create `data/` yourself first so the files stay owned by you. The container starts as root only to pick that user, and to re-own `data/` if root owns it. It then drops to the owner of `data/` before any Gambit code runs. Running without Docker (see below) never uses root. On SELinux hosts (Fedora, RHEL), change the volume line in `docker-compose.yml` to `./data:/data:Z`, and use `-v "$PWD/data:/data:Z"` with `docker run`.

Rootless Docker or Podman: the container's root is your own unprivileged user, so a `data/` you own already looks root-owned inside it. Rootless setups are usually detected automatically; set `GAMBIT_ROOTLESS=1` to force it (add `-e GAMBIT_ROOTLESS=1` to `docker run`, or put it in `.env` for Compose) and the container skips the re-owning step and keeps running as that user, so your files stay yours.

Docker's `userns-remap` setting looks like rootless inside the container, but it maps the container's root to a different host user than yours. If `data/` is owned by your normal user, the container cannot write to it and prints a warning at start. Give the remapped root access to `data/` (for example `sudo chown -R <remapped uid> data`, where the uid is the first one listed for your user in `/etc/subuid`), or use rootless Docker.

Then open `data/output/demo_watchdog/dashboard_with_history.html` and `data/output/demo_watchdog/watchdog_demo_*.html` in a browser.

Without Docker (Python 3.10+):

```bash
python3 -m venv .venv && . .venv/bin/activate   # on Debian or Ubuntu first: sudo apt install python3-venv make. Recent Debian, Ubuntu and Homebrew Python refuse a bare pip install
pip install -r requirements.txt
make demo
```

## Scan your own list now (about 2 minutes, no keys)

The demo uses fictional data. To see real results for sites you choose, without setting up Slack or email:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
(umask 077 && mkdir -p data; test -f data/watchlist.csv || cp examples/watchlist.csv data/watchlist.csv)
```

Put your own domains in `data/watchlist.csv` (replace the example rows).

```bash
make audit
```

Then open `data/output/audit/ai_readiness_audit.html` in a browser (an Excel copy sits next to it). Add your own domain to the list to see where you stand next to them. The weekly digest below adds history: its first run saves a baseline, and each later run reports what changed.

## Run the weekly digest

1. Make a watchlist: a CSV with a `domain` column and an optional `company_name` column. See `examples/watchlist.csv`. A file saved by Excel as "CSV UTF-8" works as is.

   ```bash
   (umask 077 && mkdir -p data; test -f data/watchlist.csv || cp examples/watchlist.csv data/watchlist.csv)   # private; then edit it
   ```

   Replace the example domains with the sites you actually want to watch. Each entry is scanned as written: `www.example.com` and `example.com` count as different hosts.

   Two optional columns pin a site's job board when Gambit cannot find it from the homepage (for example a board linked only from a separate jobs site):

   - `ats_provider`: one of `greenhouse`, `lever`, `ashby`, `smartrecruiters`, `recruitee`, `workable`, `bamboohr`, `breezy`, `personio`, `workday`.
   - `ats_token`: the board's name in that provider's URL, such as `acme` for `boards.greenhouse.io/acme`. For `workday` it is `host::tenant::site`.

   Both must be filled on a row for the pin to apply; leave them blank to let Gambit detect the board. A board that lists no open roles is reported as zero roles, while a board that cannot be fetched is reported as a gap and last week's count is kept.

2. Configure delivery:

   ```bash
   (umask 077 && cp .env.example .env)   # readable only by you; it will hold credentials
   ```

   If you already made `.env` another way, run `chmod 600 .env`. Set `SLACK_WEBHOOK_URL` to a Slack [Incoming Webhook](https://api.slack.com/messaging/webhooks) URL, and/or the `SMTP_*` and `DIGEST_EMAIL_*` values for email. Set `GAMBIT_USER_AGENT` so site owners can tell who is scanning.

3. Start it (needs Docker Compose 2.24 or newer; check with `docker compose version`):

   ```bash
   docker compose up -d --build
   ```

4. Save the first baseline and check delivery now (recommended; otherwise nothing arrives until the first slot, and a wrong webhook or SMTP login goes unnoticed until then):

   ```bash
   docker compose run --rm gambit run
   ```

   This posts a short "baseline saved" message to your channels, so you know delivery works, and the first scheduled digest already reports changes. The scheduled digest still goes out at the next slot.

It runs every `DIGEST_SCHEDULE` (default `MON 08:00` in `TZ`). The first run saves a baseline. Every later run posts what changed since the most recent scan from an earlier day (on the very first day, a later run compares against that day's first scan). Set `RUN_ON_START=1` to also run when the container starts. In short:

- **A missed slot is caught up.** If the host was off at the slot, or a channel failed with a temporary error, Gambit runs a catch-up scan as soon as it starts. This needs a channel that has had a digest before, or a queued one: a new install or a newly added channel waits for the next slot (or `RUN_ON_START`).
- **One digest per channel per slot.** A channel that already got the slot's digest, even before a restart, is not sent it again. A manual `run` always sends.
- **No watchlist, no scheduler.** If the watchlist file is missing, `schedule` prints that, waits a few minutes and exits with an error (Compose then restarts it), instead of failing at every slot. Create the file and it starts normally.
- **Missed digests are kept.** A digest that could not be delivered is saved to `data/output/undelivered_<name>_<date>.txt` and queued to go out with the next one. The queue holds up to 12 per channel (older ones stay only in `data/output/`), and a Slack message is cut at about 35,000 characters, with the full brief in `data/output/`.
- **Duplicates are rare but possible.** If a connection drops after Slack or the mail server got the digest but before it confirmed, Gambit retries and that recipient may get it twice.

Every rule and edge case (retries, settings errors, crash recovery, same-day reruns, queue limits) is in [`docs/DELIVERY.md`](docs/DELIVERY.md).

The digest lists classified changes, cited page changes, any sites that could not be reached, any checks that failed on a site (those keep last run's values; a check that has never succeeded starts its baseline the first time it does), and any pages that could not be checked (so a quiet week and a scan gap never look the same).

Run once by hand, or preview without sending:

```bash
docker compose run --rm gambit run --dry-run
docker compose run --rm gambit run
```

### Without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
(umask 077 && mkdir -p data; test -f data/watchlist.csv || cp examples/watchlist.csv data/watchlist.csv)
(umask 077 && cp .env.example .env)   # edit it; readable only by you
make dry-run                      # preview: delivers nothing and saves no scan or digest (it may leave an empty history folder and lock file)
make run                          # scan and deliver
```

`make run` and `make dry-run` read `.env` themselves (`--env-file .env`). It is read as plain `KEY=VALUE` lines and never run as shell code, so do not `source` it. Variables already set in your shell win over the file. A crontab line for Mondays at 08:00 (in the machine's time zone; set `TZ` in `.env` to the same zone so file and digest dates agree; it uses the `.venv` from the install step):

```cron
0 8 * * 1 umask 077 && cd /path/to/gambit && make run PYTHON=.venv/bin/python >> data/cron.log 2>&1
```

The `umask 077` comes first so `data/cron.log` (which holds the digest text) is readable only by you; if you already have one, run `chmod 600 data/cron.log`. The digest text is also printed to the log; under Docker that means `docker logs` (readable by anyone who can run Docker on the host). Or keep `.venv/bin/python gambit/digest.py --env-file .env schedule` running (Docker does all of this for you).

## No-code quick start

No terminal, no installs, no keys. Gambit runs on your own free GitHub account, and your report becomes a web page you can bookmark. Nothing is sent to EnkiLabs.

1. **Sign in to GitHub.** No account? Make one free at [github.com/signup](https://github.com/signup).
2. **Make your own copy.** On this page, click the green **Use this template** button, then **Create a new repository**. Give it any name, leave it **Public**, and click **Create repository**.
   <!-- Screenshot: the "Use this template" button and the create form -->
3. **Turn on your web page.** In your new copy, click **Settings**, then **Pages** on the left. Under **Source**, pick **GitHub Actions**.
   <!-- Screenshot: Settings, Pages, Source set to GitHub Actions -->
4. **Tell Gambit who to watch.** Click the **Actions** tab, then **Gambit (no-code)** on the left, then **Run workflow**. Type your competitors' websites, separated by commas (like `rival.com, other.io`). You can add a name, like `Payman (paymanai.com)` or `Permit.io (permit.io)`. Add your own site if you want to see how you compare. The report name is optional; leave it blank to keep the name you already chose. Click the green **Run workflow** button. When it finishes, the Pages link is a short phone-friendly report: current scores, then this week's brief.
   <!-- Screenshot: the Run workflow form filled in -->
5. **Wait a few minutes.** Refresh the page until the run shows a green check, then click it. Your report link is at the top under **Your report is live**.
   <!-- Screenshot: the finished run with the report link -->
6. **Bookmark the link.** Gambit checks the same sites again every Monday and updates the page. The first week saves a starting point, so the "what changed" brief gets interesting from week two.

Good to know:

- **Your list is public** when your copy is Public, and so is your report. That is what makes the free web page work. Want it private? Pick **Private** in step 2 and skip step 3. Each run then has a **gambit-report** download at the bottom of the run page (index.html, plus scores.html when the audit step ran and this-week.html when a weekly brief is available), not the interactive CLI dashboards.
- **Light or Dark is the viewer's choice.** Every report page has a Light / Dark switch at the top right. It remembers the choice in that browser, and starts from the device's own setting until a choice is made. Without JavaScript, the page simply follows the device setting.
- **Change who you watch** any time: run step 4 again and type the whole new list, your own site included. Leave the form empty to rescan your saved list now.
- **Get it in Slack** (optional): add a repository secret named `SLACK_WEBHOOK_URL` (Settings, then Secrets and variables, then Actions) with a Slack incoming webhook URL.
- **It is free.** Runs use GitHub Actions minutes on your account. Public copies use no paid minutes; private ones use a few minutes a week of the free monthly allowance.
- **Something went red?** Click the failed run. The message at the top says what to fix, usually a website typed wrong.
- **If the Monday runs ever stop:** GitHub pauses scheduled runs in a public repository that has had no activity for 60 days. Open **Actions**, click **Gambit (no-code)**, then click **Enable workflow**.

## What it checks

For each domain:

| Signal | Why it matters |
|---|---|
| `llms.txt` and `llms-full.txt` | An emerging convention for telling language models what a site is about |
| `robots.txt` rules for GPTBot, ChatGPT-User, OAI-SearchBot, ClaudeBot, Claude-User, Claude-SearchBot, Google-Extended, PerplexityBot, CCBot and others | Whether AI crawlers are allowed, some blocked, or all blocked. A bot counts as blocked when the whole site is disallowed for it (`Disallow: /` or `Disallow: /*`) and no Allow covers the root (for example `Allow: /`). A partial Allow such as `Allow: /llms.txt` or `Allow: /public/` still counts as blocked, adds no score points, and does not fire a newly allowed event. Path-level Disallow rules alone, such as `Disallow: /private/`, are not counted as a block |
| XML sitemap presence and size (`/sitemap.xml` first, then up to 3 sitemaps listed in `robots.txt` on the same site if it is absent; page URLs in a sitemap, or child sitemaps in a sitemap index, which Gambit does not follow; files over 5 MB are counted up to that point and shown with a `+`) | How much of the site is discoverable |
| Schema.org JSON-LD types | Structured facts a model can lift |
| Open Graph and meta description tags | How the site summarizes itself |
| HTTPS and homepage status | Basic reachability |
| Open roles from public job boards (Greenhouse, Lever, Ashby, Workday and more; the first 3 board links on a page are tried). A board that disappears keeps its last numbers for 2 scans in a row, then is reported once as dropped on the 3rd | Where a competitor is investing |
| Page text changes on up to 8 pages per run (your own site first, then any `GAMBIT_MONITOR_URLS`, then watchlist homepages) | Cited excerpts when a page moves |
| Optional: WARN Act layoff notices (`GAMBIT_WARN_FEED`) | Public, dated contraction signal |

The readiness score (a 100-point scale; the highest a site can reach today is 95) and the priority tier come from the crawler signals only: `llms.txt`, `robots.txt`, the sitemap, Schema.org, and the Open Graph and meta description tags. HTTPS and homepage status, open roles, page text changes and layoff notices add no points; they are reported as events. The weekly diff classifies every change as major, notable or info. See `docs/EVENTS.md` for every event type.

**About the score.** It is a transparent heuristic, not a ranking guarantee. Nobody outside the AI labs knows exactly how these signals are weighed. Use it to spot changes and gaps, not as a promise of traffic.

## Outputs

Everything lands in `data/` (or `GAMBIT_DATA_DIR`):

- `history/<name>/<date>.json`: full scan snapshot
- `history/<name>/events/<date>.json`: what changed since the last snapshot
- `history/<name>/events/<date>.digest.json`: the rest of that run's digest (scan gaps, page citations), so an interrupted run can be rebuilt
- `output/watchdog_<name>_<date>.html`: the weekly brief (open in a browser)
- `output/watchdog_<name>_<date>.md`: the same changes as Markdown
- `history/<name>/latest.json`: pointer to the newest snapshot
- `history/<name>/first_baseline.json`: the very first scan, so every rerun on the first day compares against it. If a first run is interrupted after that file is written but before its snapshot is saved, the next run compares against it, but its digest still says "baseline saved" (no earlier snapshot exists); the changes it found are in `history/<name>/events/<date>.json`
- `history/<name>/pages/`: text baselines for page monitoring
- `history/<name>/page_changes_latest.json`: the latest page changes
- `output/undelivered_<name>_<date>.txt`: only when a delivery failed
- `history/<name>/undelivered.json`: digests waiting to be re-sent to a channel that missed them
- `history/<name>/pending_run.json`: present only while a run is between starting its scan and queuing its digest
- `history/<name>/last_delivered.json`: which channels got a digest, and when
- `history/<name>/warn_seen.json`: WARN notices already reported
- `history/<name>/pages/.staged_for.json`: present only while a run's new page baselines wait for its snapshot
- `history/<name>/.run.lock`: keeps two runs from overlapping
- `output/audit/ai_readiness_audit.xlsx` and `.html`: only from `audit`
- `output/demo_watchdog/` and `output/ai_readiness_audit_DEMO.*`: only from `demo`

You can also run the one-off audit, which writes an Excel file and an interactive dashboard:

```bash
make audit                        # writes data/output/audit/; loads .env when that file exists
# or with Docker Compose (writes data/output/audit/):
docker compose run --rm gambit audit
```

## Configuration

All settings are environment variables. See `.env.example` for the full list with comments.

| Variable | Default | Purpose |
|---|---|---|
| `GAMBIT_WATCHLIST` | `<data dir>/watchlist.csv` | CSV of domains. In Docker this is a path inside the container: put the file under `./data` and write it as `/data/...` |
| `GAMBIT_DATA_DIR` | `data` | Snapshots and reports. Always `/data` (the mounted volume) in Docker |
| `GAMBIT_COHORT_LABEL` | `My competitors` | Name shown in the digest |
| `GAMBIT_LIST_NAME` | `mine` | Folder name for this watchlist's history (a-z, 0-9, `_`, `-`) |
| `GAMBIT_OWN_SITE` | empty | Your own site, so its page changes are tracked too |
| `GAMBIT_MONITOR_URLS` | empty | Extra public pages to monitor, comma-separated; they share the 8-page limit, after your own site |
| `GAMBIT_BRAND_LINE` | `Gambit · AI readiness watch` | Header line on the HTML brief |
| `GAMBIT_REPORT_FOOTER` | on | `0` to hide the "Powered by Gambit" footer on generated HTML reports. Default is on |
| `GAMBIT_WARN_FEED` | empty | Path or URL of a WARN Act layoff feed (JSON or CSV). In Docker a file path must be under `./data`, written as `/data/...` |
| `RUN_ON_START` | `0` | `1` to also run when the container starts |
| `GAMBIT_USER_AGENT` | `gambit-core/0.1 (...)` | Declared user agent for every request |
| `DIGEST_SCHEDULE`, `TZ` | `MON 08:00`, `America/New_York` | Weekly run time; `TZ` also sets the date used in file names |
| `SLACK_WEBHOOK_URL` | empty | Slack delivery: a classic incoming webhook, `https://hooks.slack.com/services/...`. A new webhook counts as a new channel: it starts its own delivery history and is not sent digests queued for the old one |
| `GAMBIT_SLACK_USE_PROXY` | empty | Set to `1` to send Slack through `HTTPS_PROXY`; by default Slack is posted directly |
| `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD`, `DIGEST_EMAIL_FROM`, `DIGEST_EMAIL_TO` | empty | Email delivery |
| `SMTP_PORT` | `587` | `465` uses SSL; any other port uses STARTTLS unless `SMTP_STARTTLS=0` |
| `SMTP_STARTTLS` | `1` | `0` only for a relay without TLS (port 465 always uses SSL). With `0`, Gambit refuses to send `SMTP_USER`/`SMTP_PASSWORD` unless `SMTP_HOST` is this machine (`localhost` or a loopback address such as `127.0.0.1` or `::1`) With `0` the digest text itself is also sent unencrypted, whoever the host is |
| `PUID`, `PGID` | owner of `./data` | Docker only: which user the container runs as |
| `GAMBIT_ROOTLESS` | empty | Docker only: `1` under rootless Docker or Podman, so `./data` is not re-owned. Under regular (rootful) Docker, Gambit refuses to start with it set, rather than run as root |
| `GAMBIT_ALLOW_PRIVATE_NETWORKS` | off | `1` to allow private addresses and internal names such as `.local` or `.internal` (see below). Monitored pages still need a dotted host name, not a bare IP address. Cloud metadata and link-local addresses stay blocked even with this on |

In `.env`, put any value that has spaces or special characters (such as `$`, `#`, `"`, `&`, `;` or a backtick) in single quotes. This matters most for `$`: Docker Compose expands `$name` in an unquoted or double-quoted value, while Gambit's own reader (used by `make run`) keeps it as written, so `SMTP_PASSWORD=ab$cd` would be two different passwords. Gambit prints a warning, with the line number only, when it finds a `$` outside single quotes. Single quotes read the same in both, for example `SMTP_PASSWORD='p@ss$word#1'`: Docker Compose and Gambit's own `.env` reader both take a single-quoted value exactly as written. A value that contains a backslash or a single quote should not go in `.env` at all, because Docker Compose and Gambit's reader treat a backslash differently (Compose can read one before a closing quote as an escape), and Gambit prints a warning, with the line number only, if it sees one: set it in your shell instead, for example `read -rs SMTP_PASSWORD && export SMTP_PASSWORD` before `make run` (a variable set in your shell wins over `.env`), or with Docker pass it with `-e` or the `environment:` section of `docker-compose.yml`. Never `source` `.env`: a shell would run any backtick or `$(...)` in it.

Advanced: `python3 gambit/watchdog.py --config examples/config.json` runs the diff engine directly from a JSON config (paths in it are relative to the config file, so the example reads `examples/watchlist.csv` and writes to `data/history` and `data/output`), and `python3 gambit/audit.py examples/watchlist.csv` runs a one-off audit of a CSV watchlist. Both print `--help`. Run bare, `audit.py` writes to `./output` and `watchdog.py` to `./history` and `./output` in the current directory (not `data/`) unless you pass `-o`, `--out`, or `--history`; with `--config`, the config file's paths decide, and the example config writes under `data/`. These two commands read only the shell environment, not `.env`; set `GAMBIT_USER_AGENT` and `GAMBIT_ALLOW_PRIVATE_NETWORKS` in the shell if you need them, or use `make audit` / `make run`, which load `.env` when it exists.

## Being a good citizen

Gambit only reads public pages and declares itself in the user agent. Per domain it fetches `robots.txt`, `llms.txt`, `llms-full.txt`, the homepage and the sitemap (`/sitemap.xml`, or up to 3 listed in `robots.txt`; the homepage, `robots.txt` and `llms.txt` are read up to 500 KB each and sitemaps up to 5 MB, and anything past that is not read), checks a few common careers paths and public job-board APIs, and fetches up to 8 pages per run for page monitoring. It retries on errors, and requests to the same host (scanner, job boards, page monitoring) start at least 0.75 seconds apart. Gambit reads `robots.txt` to report each site's AI crawler rules; it does not use those rules to decide its own fetches, which are limited to the handful of public pages above, much like one person visiting a site. Scan sites you have a reason to watch, keep watchlists modest, and respect any site that asks you to stop.

## Privacy and network notes

- Gambit creates its files readable only by the user running it (umask 077). To tighten an existing data folder: `chmod -R go-rwx data`.
- A manual `run` and the scheduler never overlap: a run waits for any other run on the same data folder to finish.
- No telemetry. Gambit never phones home.
- Credentials written into a watchlist entry or a monitored page URL (`user:password@`) are never used, saved or shown: Gambit drops them before fetching. A watchlist entry is reduced to its host (and port); an entry that is not a valid domain is skipped. (A `GAMBIT_WARN_FEED` URL is the exception: it is fetched as you wrote it, credentials included, but credentials are only sent over `https://`, and logs show the URL without them.) For pages you monitor, the query string is used for the fetch, but reports, digests and saved page baselines show the URL without it, so the URL's token is never shown in Slack or email. (Page-change excerpts quote the page's own text, so a page that prints its own query string back would show it; do not monitor such pages with secret tokens.) Gambit never follows a redirect from HTTPS to plain HTTP. Only a watchlist domain falls back to plain HTTP: when its homepage cannot be reached over HTTPS, that site's scan (homepage, `robots.txt`, `llms.txt`, `llms-full.txt` and sitemap) and its homepage page-monitoring check use plain HTTP, and the report shows it as not using HTTPS. A URL you give as `https://` (a monitored page, your own site, the WARN feed) is never downgraded.
- Generated HTML reports are self-contained: opening one loads nothing from the network (no web fonts, scripts or images), and a content security policy in each report blocks outside requests. Reports carry a small "Powered by Gambit" footer link by default. Set `GAMBIT_REPORT_FOOTER=0` to hide it.
- Cloud metadata and link-local addresses (`169.254.0.0/16`, `fe80::/10`, `fd00:ec2::/32`, and the Alibaba, Azure and Oracle metadata endpoints) are refused on every hop and on the connected address even when `GAMBIT_ALLOW_PRIVATE_NETWORKS=1`, so a watched site cannot redirect the scanner at an instance's credentials. That switch opens internal addresses, including private ranges such as `10.0.0.0/8` or `192.168.0.0/16` and loopback, while cloud metadata addresses stay blocked.
- The scanner refuses to fetch hosts that resolve to private, loopback, link-local or reserved addresses, checks again on every redirect, and dials only the address it validated (so DNS rebinding is refused too). To keep that check meaningful, the scanner ignores `HTTP_PROXY`/`HTTPS_PROXY` and always connects directly. Delivery is direct too: Slack posts straight to `hooks.slack.com` (set `GAMBIT_SLACK_USE_PROXY=1` only if you can reach Slack solely through `HTTPS_PROXY`), and email connects straight to your `SMTP_HOST`. If you sit behind a proxy that answers DNS with fake private IPs (some VPN and "fake-IP" proxy setups do), set `GAMBIT_ALLOW_PRIVATE_NETWORKS=1`, and only then.

## Troubleshooting

- **Every site shows `!` and a score of 0, and the run finishes in under a second.** Your network answers DNS with private or reserved addresses (common with some VPNs, "fake IP" proxies and sandboxes), and Gambit refuses those by design. Check with `python3 -c "import socket; print(socket.gethostbyname('example.com'))"`: an address starting with `10.`, `172.16` to `172.31`, `192.168.`, `198.18.` or `198.19.` points to this cause. Confirm that your VPN, proxy or sandbox is the one answering DNS that way and that you trust it before you set `GAMBIT_ALLOW_PRIVATE_NETWORKS=1` in `.env` (or your shell): the switch lets Gambit reach private and loopback addresses for every watched host. See "Privacy and network notes" above.
- **Sites show "Refused: the site or a redirect resolves to a private or reserved address".** A private answer for `example.com` usually means a fake-IP VPN, proxy or sandbox, but confirm that with your network setup first (run the `example.com` check from the bullet above). If `example.com` resolves publicly, a site or its redirect really points at a private address and you should NOT set the switch. If you do turn it on, `GAMBIT_ALLOW_PRIVATE_NETWORKS=1` lets Gambit reach private and loopback addresses for every watched host, so use it only on a network you trust. A name that does not resolve at all is retried and usually ends as "Unreachable (timeout or DNS)".
- **Every site is "Unreachable (timeout or DNS)" though `example.com` resolves on the host.** Check name resolution inside the container and connectivity separately. For resolution, for example: `docker compose run --rm --entrypoint python3 gambit -c "import socket; print(socket.gethostbyname('example.com'))"` (the service name is `gambit` in `docker-compose.yml`). If that fails or differs from the host, fix Docker DNS or networking. If resolution works but fetches still time out, the container may have no route to the internet; fix Docker networking or use the Python path on the host.
- **`pip install` says "externally managed environment".** Create and activate the virtual environment first (`python3 -m venv .venv && . .venv/bin/activate`). On Debian or Ubuntu install `python3-venv` first.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
make test
```

Tests need no network. Code lives in `gambit/`: `audit.py` (scanner and scorer), `watchdog.py` (snapshots and diff engine), `digest.py` (CLI, schedule, Slack and email), `hiring.py`, `page_monitor.py`, `layoffs.py`. See `docs/ARCHITECTURE.md`.

Contributions are welcome. See `CONTRIBUTING.md`. Please report security issues privately, as described in `SECURITY.md`.

## Support

Gambit is maintained on a best-effort basis. There is no SLA. Bug reports and pull requests through this repository's GitHub issues are the way to reach us.

## Built by EnkiLabs

Gambit is built and maintained by [EnkiLabs](https://enkilabs.io).

## License

MIT. See `LICENSE`. The EnkiLabs and Gambit names and logos are not covered by the license.
