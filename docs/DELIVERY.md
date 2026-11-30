# Delivery rules

How `gambit/digest.py` decides when to scan, whom to send to, and what happens when something fails. The short version is in the README.

## Schedule and baselines

- `schedule` runs every `DIGEST_SCHEDULE` (default `MON 08:00` in `TZ`).
- The first run saves a baseline and posts a short "baseline saved" message. Every later run posts what changed since the last scan from an earlier day.
- Gambit keeps one snapshot per day. Running again on the same day replaces that day's results and still compares against the previous day's baseline. On the very first day, a rerun compares against that day's first run.
- `RUN_ON_START=1` also runs when the container starts, at most once per day: it waits if every channel already got a digest today, or, with no channel set up, if a scan already ran today. Queued or interrupted work still runs.

## Catch-up after a missed slot

- If a channel missed the last scheduled slot (the host was off or restarting, or that channel failed with a temporary error), or has a queued undelivered digest, Gambit runs a catch-up scan as soon as `schedule` starts.
- A channel whose last attempt failed for a reason a retry cannot fix (a revoked webhook, a rejected login) is not caught up on every restart; it waits for the next scheduled run, after you fix the setting.
- The catch-up goes to every channel that has not had a digest since that slot started, and to any channel with a queued digest.
- A channel that already got the slot's digest is not sent the catch-up right away. The catch-up's changes are held and included in that channel's next digest, so no channel misses them.
- A brand-new install, or a channel you just added, waits for the next slot.

## One digest per channel per slot

- Scheduled sending delivers at most one digest per channel per slot. A channel that already got a digest since the slot started, from any run including one before a restart, is not sent to again.
- A manual run earlier that day, before the slot time, does not count: the slot's digest still goes out.
- A manual `run` always sends.
- Each email recipient is a separate channel. A new `SLACK_WEBHOOK_URL` is a new channel too: it starts its own history and is not sent digests queued for the old one.

## Retries and failures

- A temporary error (network, timeout, 5xx, 429, a temporary 4xx SMTP refusal) is retried twice.
- Problems a retry cannot fix are not retried: a bad or revoked webhook, missing SMTP settings, a rejected SMTP login, a permanent 5xx SMTP reply, a permanently refused sender or recipient.
- The run is reported as failed if any channel is left out: `run` exits with status 1; `schedule` logs it and keeps running.
- One case is ambiguous: if the connection drops or times out after Slack or the mail server received the digest but before it confirmed, Gambit cannot tell that it arrived, so it retries, and that recipient may get a duplicate.
- A Slack message longer than about 35,000 characters (for example after many missed weeks) is cut, with a note pointing to `data/output/`.

## Queue and crash recovery

- Each digest is queued before it is sent, so a crash or restart in the middle of delivery does not lose it. The next run sends it.
- If Gambit stops after a scan is saved but before its digest is queued, the next run rebuilds that digest from the saved changes and sends it.
- An undelivered digest is saved to `data/output/undelivered_<name>_<date>.txt` and queued in `data/history/<name>/undelivered.json`. The next run (scheduled or manual) sends it to each channel that missed it, together with the new digest.
- Up to 12 missed digests per channel are queued. Past that, the oldest stop being re-sent (Gambit logs a warning) but stay in `data/output/`.
- A same-day rerun replaces that day's queued digest with the rerun's, which compares against the same earlier baseline.
- If you turn a channel off, its queue is kept and sent when you turn it back on. Delete `undelivered.json` to drop it.
