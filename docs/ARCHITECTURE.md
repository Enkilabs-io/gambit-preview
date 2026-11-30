# Architecture

```
watchlist.csv -> audit.py (scan + score) -> watchdog.py (snapshot + diff) -> digest.py (Slack / email)
                    |                          |
                 hiring.py                 page_monitor.py, layoffs.py (optional signals)
```

- `audit.py`: loads the CSV, fetches `llms.txt`, `llms-full.txt`, `robots.txt`, the homepage and the sitemap for each domain in a small thread pool with a per-host politeness delay, parses signals into a `DomainAudit` record, and scores it. `write_xlsx()` and `write_html()` render the one-off audit using `dashboard_template.html`.
- `hiring.py`: open roles from public, keyless job-board feeds, then schema.org `JobPosting`, then a careers page fallback.
- `watchdog.py`: saves a dated snapshot under `history/<name>/`, loads the previous one, and `diff_snapshots()` emits classified events (catalog in `EVENT_CATALOG`, documented in `EVENTS.md`). Writes the HTML brief (`briefing_template.html`) and a Markdown changelog.
- `page_monitor.py`: capped (8 URL) text diff that adds cited excerpts to the brief.
- `layoffs.py`: optional WARN Act feed matcher.
- `netguard.py`: the outbound-request guard. Every fetch goes through it: it refuses private, loopback and reserved addresses, checks every redirect, dials only the address it validated, and caps body size and download time.
- `clock.py`: today's date and the current time in `TZ`, in one place.
- `digest.py`: the single-user CLI. `run` does one scan and delivers; `schedule` loops weekly; `demo` renders fictional data with no network; `audit` writes a one-off Excel file and dashboard.

Templates are standalone HTML files with `__PLACEHOLDER__` tokens replaced by JSON, so they need no build step or framework.

To add an event type: add a row to `EVENT_CATALOG`, emit it from `diff_records()`, document it in `EVENTS.md`, and add a test.
