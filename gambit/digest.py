#!/usr/bin/env python3
"""
Gambit digest: run the watchdog for one watchlist and deliver the result.

Single-user by design. One watchlist, one history folder, one Slack webhook
and/or one email recipient list, all configured through environment
variables (see .env.example).

Commands:
  python3 gambit/digest.py run        scan now, diff against the last scan, deliver
  python3 gambit/digest.py schedule   stay running and do `run` every week
  python3 gambit/digest.py demo       render the offline demo (no network)
  python3 gambit/digest.py audit      one-off audit: Excel file and dashboard

The first `run` saves a baseline. Every later `run` reports what changed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import os
import shutil
import smtplib
import ssl
import sys
import tempfile
import time
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import watchdog  # noqa: E402
import clock  # noqa: E402

SEV_ORDER = {"major": 0, "notable": 1, "info": 2}
DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}
# Full names are accepted too ("MONDAY 08:00"); nothing else is, so a typo such
# as "MONXYZ" is an error instead of silently meaning Monday.
FULL_DAYS = {"MONDAY": 0, "TUESDAY": 1, "WEDNESDAY": 2, "THURSDAY": 3,
             "FRIDAY": 4, "SATURDAY": 5, "SUNDAY": 6}
MAX_SLACK_LINES = 15


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def settings() -> dict:
    data = Path(env("GAMBIT_DATA_DIR", "data"))
    recipients = [r.strip() for r in env("DIGEST_EMAIL_TO").split(",") if r.strip()]
    return {
        "watchlist": Path(env("GAMBIT_WATCHLIST") or str(data / "watchlist.csv")),
        "list_name": env("GAMBIT_LIST_NAME", "mine"),
        "cohort": env("GAMBIT_COHORT_LABEL", "My competitors"),
        "brand": env("GAMBIT_BRAND_LINE", "Gambit · AI readiness watch"),
        "own_url": env("GAMBIT_OWN_SITE"),
        "monitor_urls": [u.strip() for u in env("GAMBIT_MONITOR_URLS").split(",") if u.strip()],
        "warn_feed": env("GAMBIT_WARN_FEED") or None,
        "history": data / "history",
        "out": data / "output",
        "slack_webhook": env("SLACK_WEBHOOK_URL"),
        "email_to": recipients,
        "schedule": env("DIGEST_SCHEDULE", "MON 08:00"),
        "tz": env("TZ", clock.DEFAULT_TZ),
    }


CONFIG_ERROR_PAUSE = 300  # seconds `schedule` waits before exiting on a bad setting
DELIVERY_RETRIES = 2
RETRY_DELAY_SECONDS = 60


def valid_list_name(name: str) -> bool:
    """GAMBIT_LIST_NAME becomes a folder and file name, so keep it simple."""
    return watchdog.valid_list_name(name)


# Classic incoming webhooks only: Workflow webhooks expect named variables.
_SLACK_WEBHOOK_RE = re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+")


def valid_slack_webhook(url: str) -> bool:
    """Only https://hooks.slack.com/... is accepted, so a typo or a hostile
    value cannot turn the digest into a request to an arbitrary host."""
    # Match the whole URL, not a parse of it: parsers disagree on inputs like
    # "https://evil.example\\@hooks.slack.com/", where requests would connect
    # to evil.example while urlparse reports hooks.slack.com.
    return bool(_SLACK_WEBHOOK_RE.fullmatch(url or ""))


# ---------------------------------------------------------------------------
# Message building (pure functions, easy to test)
# ---------------------------------------------------------------------------
def load_events(history_root: Path, list_name: str, date: str) -> list[dict]:
    path = history_root / list_name / "events" / f"{date}.json"
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    events = raw.get("events", raw) if isinstance(raw, dict) else raw
    return events if isinstance(events, list) else []


def summarize(events: list[dict]) -> dict:
    counts = {"major": 0, "notable": 0, "info": 0}
    for e in events:
        sev = e.get("severity", "info")
        counts[sev] = counts.get(sev, 0) + 1
    ordered = sorted(events, key=lambda e: (SEV_ORDER.get(e.get("severity"), 9),
                                            e.get("company_name", "")))
    return {"counts": counts, "ordered": ordered}


def quoted(text: str) -> str:
    """Text scraped from a watched site, as inline code: Slack does not turn
    links or formatting inside it into anything clickable."""
    from netguard import clean_text  # drops terminal escape sequences too
    text = " ".join(clean_text(text or "").replace("`", "'").split())
    return f"`{text}`" if text else ""


def slack_escape(text: str) -> str:
    """Escape the three characters Slack treats as control syntax, so scraped
    text cannot become a channel ping or a disguised link."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def event_line(e: dict) -> str:
    from netguard import clean_text  # names come from a watchlist cell: no terminal escapes
    who = clean_text(e.get("company_name") or e.get("domain") or "unknown", 120) or "unknown"
    dom = clean_text(e.get("domain", ""), 120)
    label = e.get("label") or e.get("type", "")
    summary = (e.get("summary") or "").strip()
    if len(summary) > 200:
        summary = summary[:197].rstrip() + "..."
    text = f"[{e.get('severity', 'info').upper()}] {who}"
    if dom and dom != who:
        text += f" ({dom})"
    text += f": {label}"
    if summary:
        text += f". {quoted(summary)}"  # built from scraped values
    return text


def digest_text(cohort: str, date: str, events: list[dict], first_run: bool,
                unreachable: list[str] | None = None,
                page_citations: list[dict] | None = None,
                page_monitor: dict | None = None,
                partial: list[str] | None = None,
                warn_feed_failed: bool = False,
                dry_run: bool = False) -> str:
    unreachable = unreachable or []
    partial = partial or []
    pm = page_monitor or {}
    if pm.get("failed"):
        pm_note = "Page monitoring did not run this time, so page changes are not included."
    elif pm.get("errors"):
        pm_note = (f"Page monitoring could not fetch {pm['errors']} of {pm.get('checked', 0)} "
                   f"page(s); changes on those are not included.")
    else:
        pm_note = ""
    page_citations = page_citations or []
    coverage = (f"Not reached this run ({len(unreachable)}): {', '.join(unreachable[:10])}"
                + (" and more" if len(unreachable) > 10 else "")
                + ". No change is reported for these.") if unreachable else ""
    if warn_feed_failed:
        coverage += (("\n" if coverage else "")
                     + "The WARN feed could not be loaded, so layoff notices are not included.")
    if partial:
        coverage += (("\n" if coverage else "")
                     + f"Some checks failed this run ({len(partial)}): {', '.join(partial[:10])}"
                     + (" and more" if len(partial) > 10 else "")
                     + ". Those checks kept their last values, so changes there are not reported.")
    if first_run:
        if dry_run:
            text = (f"Gambit has no earlier scan for {cohort} ({date}). A real run would "
                    f"save this scan as the baseline; the run after it reports what changed.")
        else:
            text = (f"Gambit baseline saved for {cohort} ({date}). "
                    f"Next run will report what changed.")
        return text + "".join("\n" + n for n in (coverage, pm_note) if n)
    s = summarize(events)
    c = s["counts"]
    lines = [f"Gambit weekly digest: {cohort} ({date})",
             f"{c['major']} major · {c['notable']} notable · {c['info']} info"]
    if not events and not page_citations:
        lines.append("No material changes since the last scan"
                     + (" among the sites and pages that were checked." if (coverage or pm_note) else "."))
    for e in s["ordered"][:MAX_SLACK_LINES]:
        lines.append(f"• {event_line(e)}")
    if len(events) > MAX_SLACK_LINES:
        lines.append(f"…and {len(events) - MAX_SLACK_LINES} more in the full brief.")
    if page_citations:
        lines.append(f"Page changes ({len(page_citations)}):")
        for c in page_citations[:5]:
            who = c.get("company_name") or c.get("domain") or ""
            lines.append(f"• {who}: {c.get('url', '')}. {quoted(c.get('excerpt', ''))}".rstrip())
        if len(page_citations) > 5:
            lines.append(f"…and {len(page_citations) - 5} more in the full brief.")
    if coverage:
        lines.append(coverage)
    if pm_note:
        lines.append(pm_note)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------
SLACK_MAX_CHARS = 35_000  # Slack refuses longer messages; a refusal would read as permanent
SLACK_CUT_NOTE = "\n\n(Cut to fit Slack. The full brief and any earlier digests are in data/output/.)"


def slack_body(text: str) -> str:
    """The escaped Slack text, cut to SLACK_MAX_CHARS with a note."""
    body = slack_escape(text)
    if len(body) <= SLACK_MAX_CHARS:
        return body
    cut = body[: SLACK_MAX_CHARS - len(SLACK_CUT_NOTE)]
    amp = cut.rfind("&", max(0, len(cut) - 5))
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]  # never end in half an &amp; escape
    return cut + SLACK_CUT_NOTE


def send_slack(webhook: str, text: str, *, timeout: int = 15) -> bool | None:
    """True on success, False on a failure worth retrying, None on a
    settings problem (retrying will not help)."""
    if not valid_slack_webhook(webhook):
        print("Slack: SLACK_WEBHOOK_URL must be a classic https://hooks.slack.com/services/... incoming webhook; skipped")
        return None
    import requests
    try:
        with requests.Session() as s:
            # Direct by default, like the scanner, so no proxy sees the digest.
            # Set GAMBIT_SLACK_USE_PROXY=1 if you can only reach Slack via HTTPS_PROXY.
            s.trust_env = env("GAMBIT_SLACK_USE_PROXY").lower() in ("1", "true", "yes", "on")
            payload = {"text": slack_body(text), "unfurl_links": False, "unfurl_media": False}
            r = s.post(webhook, json=payload, timeout=timeout, allow_redirects=False, stream=True)
            r.close()  # only the status matters; never read the body
    except requests.RequestException as exc:
        print(f"Slack: delivery failed ({type(exc).__name__})")
        return False
    if r.status_code != 200:
        print(f"Slack: delivery failed (HTTP {r.status_code})")
        if 400 <= r.status_code < 500 and r.status_code != 429:
            return None  # revoked or mistyped webhook
        return False
    print("Slack: digest posted")
    return True


def smtp_port() -> int:
    raw = env("SMTP_PORT", "587") or "587"
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"SMTP_PORT must be a number, got {raw!r}") from None
    if not 0 < port < 65536:
        raise ValueError(f"SMTP_PORT out of range: {port}")
    return port


def _temporary(code) -> bool:
    try:
        return 400 <= int(code) < 500
    except (TypeError, ValueError):
        return False


def _is_loopback(host: str) -> bool:
    host = (host or "").strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        import ipaddress
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _smtp_close(server) -> None:
    """Say QUIT and close, ignoring errors: by now the outcome is decided."""
    if server is None:
        return
    try:
        server.quit()
    except Exception:
        try:
            server.close()
        except Exception:
            pass


def send_email(recipient: str, subject: str, text: str,
               attachment: Path | None = None) -> bool | None:
    """Send the digest to one recipient. Each recipient gets their own
    message, so delivery is tracked (and retried) per person. (A connection
    lost after the server took the message but before it confirmed looks like
    a timeout, so that retry can duplicate it.) True on success, False on a temporary
    failure worth retrying, None on a permanent one."""
    subject = " ".join(str(subject).split())  # no CR/LF can reach the header
    host = env("SMTP_HOST")
    sender = env("DIGEST_EMAIL_FROM") or env("SMTP_USER")
    if not (host and sender and recipient):
        print("Email: SMTP_HOST, DIGEST_EMAIL_TO and a sender (DIGEST_EMAIL_FROM, or SMTP_USER) are required; skipped")
        return None  # a settings problem: retrying will not help
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = recipient
        attach = bool(attachment and attachment.exists())
        msg.set_content(text + ("\n\nThe full interactive brief is attached (open it in a browser)."
                                if attach else ""))
        if attach:
            msg.add_attachment(attachment.read_bytes(), maintype="text", subtype="html",
                               filename=attachment.name)
    except Exception as exc:
        print(f"Email: could not build the message ({type(exc).__name__}); check DIGEST_EMAIL_FROM/TO")
        return None
    user, password = env("SMTP_USER"), os.environ.get("SMTP_PASSWORD", "")
    try:
        port = smtp_port()
    except ValueError as exc:
        print(f"Email: {exc}; skipped")
        return None
    starttls = env("SMTP_STARTTLS", "1").lower() not in ("0", "false", "no", "off")
    if not user and port != 465 and not starttls and not _is_loopback(host):
        print(f"Email: warning: sending to {host} without TLS (SMTP_STARTTLS=0); the digest crosses the "
              f"network in clear text.", flush=True)
    if user and port != 465 and not starttls and not _is_loopback(host):
        # Never send the SMTP password in clear text across a network.
        print("Email: refusing to log in without TLS; use SMTP_PORT=465, or leave SMTP_STARTTLS on "
              "(SMTP_STARTTLS=0 with a login is only allowed for a relay on this machine)")
        return None
    server = None
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30, context=ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            if starttls:
                server.starttls(context=ctx)
        if user:
            server.login(user, password)
        server.send_message(msg)
        # Accepted. Anything after this point (QUIT, closing the socket) can
        # no longer un-send the message, so it must never count as a failure
        # or trigger a retry (that would send a duplicate).
    except smtplib.SMTPAuthenticationError as exc:
        if _temporary(exc.smtp_code):
            print(f"Email: the SMTP login failed temporarily (SMTP {exc.smtp_code}); will retry")
            return False
        print("Email: the SMTP server rejected the login; check SMTP_USER and SMTP_PASSWORD")
        return None
    except smtplib.SMTPRecipientsRefused as exc:
        codes = [v[0] if isinstance(v, tuple) else None for v in (exc.recipients or {}).values()]
        if codes and all(_temporary(c) for c in codes):
            print("Email: the server temporarily refused a recipient (SMTP 4xx); will retry")
            return False
        print("Email: the server refused a recipient; check DIGEST_EMAIL_TO")
        return None
    except smtplib.SMTPSenderRefused as exc:
        if _temporary(exc.smtp_code):
            print(f"Email: the server temporarily refused the sender (SMTP {exc.smtp_code}); will retry")
            return False
        print("Email: the server refused the sender; check DIGEST_EMAIL_FROM")
        return None
    except smtplib.SMTPResponseException as exc:
        # 5xx replies are permanent; 4xx are temporary and worth a retry.
        print(f"Email: delivery failed (SMTP {exc.smtp_code})")
        return None if 500 <= int(exc.smtp_code or 0) < 600 else False
    except smtplib.SMTPNotSupportedError:
        # The server does not offer STARTTLS (or AUTH): a settings problem.
        print("Email: the server does not support what Gambit needs (STARTTLS or login); "
              "check SMTP_PORT (465 for SSL, 587 for STARTTLS) and SMTP_STARTTLS")
        return None
    except (ssl.SSLEOFError, ssl.SSLZeroReturnError) as exc:
        print(f"Email: the TLS connection dropped ({type(exc).__name__}); will retry")
        return False
    except ssl.SSLError as exc:
        # A certificate that does not verify, or TLS on a port that does not
        # speak it: retrying will not help.
        print(f"Email: TLS failed ({type(exc).__name__}); check SMTP_HOST, SMTP_PORT and SMTP_STARTTLS")
        return None
    except (OSError, smtplib.SMTPException) as exc:
        print(f"Email: delivery failed ({type(exc).__name__})")
        return False
    except Exception as exc:  # malformed headers and other settings problems
        print(f"Email: could not send ({type(exc).__name__}); check the SMTP and DIGEST_EMAIL settings")
        return None
    finally:
        _smtp_close(server)
    print("Email: digest sent to 1 recipient")
    return True


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
class LockUnavailable(RuntimeError):
    pass


def _lock_file(fh) -> None:
    """Take an exclusive lock on an open file, waiting if another process
    holds it. Uses flock on POSIX and msvcrt on Windows; raises
    LockUnavailable where neither exists, so a run never proceeds unlocked."""
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("Another Gambit run for this watchlist is in progress; waiting for it to finish...", flush=True)
            fcntl.flock(fh, fcntl.LOCK_EX)
        return
    try:
        import msvcrt
    except ImportError:
        raise LockUnavailable("no file locking (fcntl or msvcrt) on this platform") from None
    waited = False
    while True:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if not waited:
                print("Another Gambit run for this watchlist is in progress; waiting for it to finish...", flush=True)
                waited = True
            time.sleep(1)


def _run_lock(cfg: dict, create: bool = True):
    """An exclusive lock per list_name, shared by every process and container
    that mounts the same data folder, so a manual run, a preview and the
    scheduler never scan, save, copy or deliver at the same time, including
    on first use. Returns an open file (the lock is held until it is
    closed). A preview (create=False) on a data folder it cannot write gets
    None: no real run can write there either. Raises LockUnavailable where
    the OS has no file locking."""
    d = cfg["history"] / cfg["list_name"]
    try:
        d.mkdir(parents=True, exist_ok=True)
        fh = open(d / ".run.lock", "a+")
    except OSError:
        if create:
            raise
        return None
    try:
        _lock_file(fh)
    except BaseException:
        fh.close()
        raise
    return fh


def cmd_run(dry_run: bool = False, scheduled: bool = False, since: float | None = None) -> int:
    cfg = settings()
    if not valid_list_name(cfg["list_name"]):
        return _cmd_run(dry_run, scheduled, since)
    try:
        lock = _run_lock(cfg, create=not dry_run)
    except LockUnavailable as e:
        print(f"Cannot run: {e}. Gambit needs file locking so two runs never overlap.", file=sys.stderr)
        return 2
    try:
        return _cmd_run(dry_run, scheduled, since)
    finally:
        if lock is not None:
            lock.close()


def _cmd_run(dry_run: bool = False, scheduled: bool = False, since: float | None = None) -> int:
    """`scheduled` runs (the schedule loop, RUN_ON_START and the start-up
    catch-up) skip channels that already got a digest since `since` (the
    slot's start, as epoch seconds), or today when `since` is None. A manual
    `run` always sends."""
    cfg = settings()
    if not valid_list_name(cfg["list_name"]):
        print("GAMBIT_LIST_NAME must be 1 to 64 characters of a-z, 0-9, _ or -, starting with a letter or digit.")
        return 2
    if not cfg["watchlist"].exists():
        print(f"Watchlist not found: {cfg['watchlist']}. Create it (see examples/watchlist.csv) "
              f"or set GAMBIT_WATCHLIST.")
        return 2
    if cfg["email_to"]:
        try:
            smtp_port()
        except ValueError as exc:
            print(f"{exc}. Fix it before scanning so the digest is not lost.")
            return 2
    import audit
    try:
        has_domains = bool(audit.load_domains(cfg["watchlist"]))
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Could not read the watchlist {cfg['watchlist']} ({type(exc).__name__}).")
        return 2
    if not has_domains:
        print(f"No valid domains in {cfg['watchlist']}; nothing to scan. Add a 'domain' column "
              f"with one site per row (see examples/watchlist.csv).")
        return 2
    if "you@example.com" in (os.environ.get("GAMBIT_USER_AGENT") or ""):
        print("Note: GAMBIT_USER_AGENT still has the placeholder contact you@example.com; set your own "
              "so site owners can reach you.", flush=True)
    if _is_unedited_example(cfg["watchlist"]):
        print("Note: the watchlist is still the example list (example.com, example.org, example.net). "
              "Edit it to the sites you actually want to watch.", flush=True)
    history, out = cfg["history"], cfg["out"]
    scratch = None
    delivering = not dry_run and bool(cfg["slack_webhook"] or cfg["email_to"])
    if delivering:
        if not recover_pending_run(cfg, clock.today_iso()):
            print("Could not queue the digest recovered from an interrupted run; not scanning, so it is "
                  "not lost. Fix the data folder (permissions or disk space) and run again.", flush=True)
            return 1
        skip = channels_delivered_since(cfg, since) - channels_with_queued_work(cfg) if scheduled else set()
        # Mark the run as started: if it stops after the scan becomes the new
        # baseline but before the digest is queued, the next start recovers it.
        _set_pending_run(cfg, clock.today_iso(), [c for c in configured_channels(cfg) if c not in skip])
    if dry_run:
        # Work on a throwaway copy so a preview never becomes next week's baseline.
        scratch = Path(tempfile.mkdtemp(prefix="gambit-dry-run-"))
        if history.exists():
            shutil.copytree(history, scratch / "history")
        history, out = scratch / "history", scratch / "output"
    try:
        today = clock.today_iso()
        # Any earlier snapshot, including one from earlier today, is a baseline.
        first_run = watchdog.latest_snapshot(history, cfg["list_name"]) is None
        result = watchdog.run_watchdog(
            cfg["watchlist"],
            list_name=cfg["list_name"],
            history_root=history,
            out_root=out,
            cohort_label=cfg["cohort"],
            brand_line=cfg["brand"],
            warn_feed=cfg["warn_feed"],
            own_url=cfg["own_url"],
            monitor_urls=cfg["monitor_urls"] or None,
        )
        # The snapshot file is named for the day the scan started.
        date = Path(result.get("snapshot", "")).stem or clock.today_iso()
        events = load_events(history, cfg["list_name"], date)
        text = digest_text(cfg["cohort"], date, events, first_run,
                           unreachable=result.get("unreachable") or [],
                           page_citations=result.get("page_citations") or [],
                           page_monitor=result.get("page_monitor") or {},
                           partial=result.get("partial") or [],
                           warn_feed_failed=bool(result.get("warn_feed_failed")),
                           dry_run=dry_run)
        print(text)
    finally:
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)
    if dry_run:
        print("Dry run: nothing delivered and nothing saved.")
        return 0
    if not cfg["slack_webhook"] and not cfg["email_to"]:
        print("No SLACK_WEBHOOK_URL or DIGEST_EMAIL_TO set; brief saved locally only: "
              f"{result.get('briefing_html')}")
        return 0
    if skip:
        print(f"Already got this slot's digest: {', '.join(sorted(skip))}; not sending there again.")
    # Digests an earlier run could not deliver ride along with this one, per
    # channel, so a failed week is never silently skipped.
    queued = load_undelivered(cfg)
    # A same-day rerun replaces that day's digest instead of repeating it.
    extra = {ch: _earlier_text([i for i in items if i["date"] != date]) for ch, items in queued.items()
             if ch in configured_channels(cfg) and any(i["date"] != date for i in items)}
    if extra:
        print(f"Re-sending earlier undelivered digests to: {', '.join(sorted(extra))}")
    # Queue this digest for every channel about to be tried before sending:
    # the scan is already the new baseline, so a crash or restart during
    # delivery must not lose it. Delivered channels are cleared below.
    attempted = [c for c in configured_channels(cfg) if c not in skip]
    pre = dict(queued)
    for ch in attempted:
        pre[ch] = _cap_queue(cfg, ch, [i for i in queued.get(ch, []) if i.get("date") != date]
                             + [_queue_item(date, text)])
    if not attempted or save_undelivered(cfg, pre):
        _set_pending_run(cfg, None)  # the digest is safe in the queue now
    else:
        print("Warning: could not save the digest before sending; a crash now would lose it.", flush=True)
    failed: list[str] = []
    unrecorded: list[str] = []
    permanent: list[str] = []
    ok = deliver(cfg, text, date, Path(result.get("briefing_html", "")), skip=skip, failed=failed,
                 unrecorded=unrecorded, extra=extra, permanent=permanent)
    for ch in attempted:
        if ch in failed:
            # Keep what was queued, then this run's digest (newest last).
            items = [dict(i) for i in (pre.get(ch) or _cap_queue(
                cfg, ch, [i for i in queued.get(ch, []) if i.get("date") != date] + [_queue_item(date, text)]))]
            # A settings problem (revoked webhook, rejected login) waits for
            # the next scheduled run instead of a catch-up on every restart.
            items[-1]["permanent"] = ch in permanent
            queued[ch] = items
        else:
            queued.pop(ch, None)
    # A channel skipped because it already got this slot's digest still gets
    # this scan's changes: the scan is the new baseline, so they are held for
    # its next delivery instead of being lost.
    for ch in skip:
        if ch in configured_channels(cfg):
            held = {**_queue_item(date, text), "deferred": True}
            queued[ch] = _cap_queue(cfg, ch, [i for i in queued.get(ch, []) if i.get("date") != date] + [held])
    # Queues for a channel that is not configured right now are kept, so
    # turning it back on later still delivers what it missed.
    if not save_undelivered(cfg, queued):
        ok = False
    if ok:
        if unrecorded:
            # Delivered, but the record is missing: report it as a failed run
            # so the operator fixes the data folder before the next restart.
            print(f"Delivered, but could not record delivery to {', '.join(unrecorded)}; "
                  f"fix the data folder permissions or disk space.", flush=True)
            return 1
        return 0
    # Keep what could not be delivered: the scan already became the new
    # baseline, so this file is the only copy of this week's digest text.
    out.mkdir(parents=True, exist_ok=True)
    pending = out / f"undelivered_{cfg['list_name']}_{date}.txt"
    pending.write_text(f"Not delivered to: {', '.join(failed) or 'unknown'}\n\n{text}", encoding="utf-8")
    os.chmod(pending, 0o600)
    print(f"Delivery failed for {', '.join(failed) or 'a channel'}. The digest was saved to {pending}; "
          f"the full brief is {result.get('briefing_html')}.")
    return 1


MAX_QUEUED_DIGESTS = 12  # per channel (about a quarter of weekly digests); older ones stay in output/


def _queue_item(date: str, text: str) -> dict:
    # queued_at orders the item against the channel's last success, so a
    # same-day rerun that fails is kept even though its date matches.
    return {"date": date, "text": text, "queued_at": clock.now_ts()}


def _undelivered_path(cfg: dict) -> Path:
    return cfg["history"] / cfg["list_name"] / "undelivered.json"


def load_undelivered(cfg: dict) -> dict[str, list[dict]]:
    """Channel -> digests (oldest first) that an earlier run could not deliver."""
    try:
        raw = json.loads(_undelivered_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError):
        return {}
    if not isinstance(raw, dict):
        return {}
    # A digest queued before the channel's last recorded success already
    # reached it (every success carries the queued digests along), even if
    # the run stopped before it could clear the queue: never re-send it.
    last = channel_last_success(cfg)
    last_at = _last_success_at(cfg)

    def pending(ch: str, i: dict) -> bool:
        q = i.get("queued_at")
        if isinstance(q, (int, float)) and ch in last_at:
            return q > last_at[ch]
        return i["date"] > last.get(ch, "")  # items from older versions

    out: dict[str, list[dict]] = {}
    for ch, items in raw.items():
        if isinstance(ch, str) and isinstance(items, list):
            good = [i for i in items if isinstance(i, dict) and isinstance(i.get("text"), str)
                    and isinstance(i.get("date"), str) and pending(ch, i)]
            if good:
                out[ch] = good
    return out


def save_undelivered(cfg: dict, queued: dict[str, list[dict]]) -> bool:
    p = _undelivered_path(cfg)
    try:
        if not queued:
            p.unlink(missing_ok=True)
            return True
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(queued, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
        return True
    except OSError as exc:
        print(f"Error: could not update the undelivered queue ({type(exc).__name__}); "
              f"check that the data folder is writable.", flush=True)
        return False


def _cap_queue(cfg: dict, ch: str, items: list[dict]) -> list[dict]:
    """Keep the newest MAX_QUEUED_DIGESTS digests for a channel. Older ones
    stop being re-sent, with a warning, and are kept in the output folder."""
    if len(items) <= MAX_QUEUED_DIGESTS:
        return items
    dropped = items[:-MAX_QUEUED_DIGESTS]
    for i in dropped if cfg.get("out") else []:
        try:
            cfg["out"].mkdir(parents=True, exist_ok=True)
            f = cfg["out"] / f"undelivered_{cfg['list_name']}_{i.get('date', 'unknown')}.txt"
            if not f.exists():
                f.write_text(f"Not delivered to: {ch}\n\n{i.get('text', '')}", encoding="utf-8")
                os.chmod(f, 0o600)
        except OSError:
            pass
    print(f"Warning: {ch} has missed more than {MAX_QUEUED_DIGESTS} digests; no longer re-sending "
          f"{', '.join(str(i.get('date')) for i in dropped)} (saved in the output folder).", flush=True)
    return items[-MAX_QUEUED_DIGESTS:]


def _pending_run_path(cfg: dict) -> Path:
    return cfg["history"] / cfg["list_name"] / "pending_run.json"


def load_pending_run(cfg: dict) -> dict | None:
    """The run that started a scan but had not yet queued its digest when it
    stopped (crash, kill, restart), or None."""
    try:
        raw = json.loads(_pending_run_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(raw, dict) and isinstance(raw.get("date"), str)
            and re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw["date"]) and isinstance(raw.get("channels"), list)):
        started = raw.get("started")
        return {"date": raw["date"], "channels": [c for c in raw["channels"] if isinstance(c, str)],
                "started": float(started) if isinstance(started, (int, float)) and not isinstance(started, bool)
                else None}
    return None


def pending_run_saved_scan(cfg: dict, pend: dict | None) -> bool:
    """True when the interrupted run got as far as saving its scan: that day's
    snapshot and digest inputs exist and were written after the run started
    (an older snapshot from an earlier run that day does not count)."""
    if not pend:
        return False
    snap = cfg["history"] / cfg["list_name"] / f"{pend['date']}.json"
    inputs = cfg["history"] / cfg["list_name"] / "events" / f"{pend['date']}.digest.json"
    try:
        # One second of slack: file times can trail the clock slightly.
        newest_needed = (pend["started"] or 0.0) - 1.0
        return snap.stat().st_mtime >= newest_needed and inputs.stat().st_mtime >= newest_needed
    except OSError:
        return False


def _set_pending_run(cfg: dict, date: str | None, channels: list[str] = ()) -> None:
    p = _pending_run_path(cfg)
    try:
        if date is None:
            p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        body = json.dumps({"date": date, "channels": sorted(channels), "started": clock.now_ts()})
        tmp.write_text(body, encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError as exc:
        print(f"Warning: could not update {p.name} ({type(exc).__name__}); "
              f"an interrupted run might not be recovered.", flush=True)


def recover_pending_run(cfg: dict, today: str) -> bool:
    """If an earlier day's run saved its scan (the new baseline) but stopped
    before queuing its digest, rebuild that digest from the saved events and
    queue it, so the next delivery carries it. A same-day interruption needs
    nothing: today's run compares against the same earlier baseline."""
    pend = load_pending_run(cfg)
    if not pend or pend["date"] >= today:
        return True
    if not pending_run_saved_scan(cfg, pend):
        # It stopped before saving its scan (any snapshot there is from an
        # earlier run that already delivered): nothing to rebuild.
        _set_pending_run(cfg, None)
        return True
    d, name, hist = pend["date"], cfg["list_name"], cfg["history"]
    try:
        inputs = json.loads((hist / name / "events" / f"{d}.digest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        inputs = None
    if (hist / name / f"{d}.json").exists() and isinstance(inputs, dict):
        # The same inputs the interrupted run would have used, saved by the
        # watchdog before it committed the new baseline.
        text = digest_text(cfg["cohort"], d, load_events(hist, name, d), bool(inputs.get("first_run")),
                           unreachable=inputs.get("unreachable") or [],
                           page_citations=inputs.get("page_citations") or [],
                           page_monitor=inputs.get("page_monitor") or {},
                           partial=inputs.get("partial") or [],
                           warn_feed_failed=bool(inputs.get("warn_feed_failed")))
        queued = load_undelivered(cfg)
        for ch in pend["channels"]:
            items = [i for i in queued.get(ch, []) if i.get("date") != d]
            queued[ch] = _cap_queue(cfg, ch, items + [_queue_item(d, text)])
        if not save_undelivered(cfg, queued):
            return False  # keep the marker; the caller stops so it is not overwritten
        print(f"Recovered the digest from an interrupted run on {d}; it will be sent with this one.", flush=True)
    _set_pending_run(cfg, None)
    return True


def _earlier_text(items: list[dict]) -> str:
    parts = [(f"\n\n---\nChanges from a later scan on {i['date']} (this channel had already had "
              f"that week's digest):\n\n{i['text']}") if i.get("deferred") else
             f"\n\n---\nEarlier digest that could not be delivered ({i['date']}):\n\n{i['text']}"
             for i in items]
    return "".join(parts)


def _is_unedited_example(path: Path) -> bool:
    example = HERE.parent / "examples" / "watchlist.csv"
    try:
        return example.exists() and path.read_bytes() == example.read_bytes()
    except OSError:
        return False


def slack_channel(webhook: str) -> str:
    """The delivery identity of one Slack webhook: a short one-way
    fingerprint, so a replaced webhook starts its own history and never
    receives digests queued for the old one (the URL itself is a secret and
    is never stored)."""
    return "slack:" + hashlib.sha256(webhook.encode("utf-8")).hexdigest()[:12]


def configured_channels(cfg: dict) -> list[str]:
    """Delivery targets: one "slack:<fingerprint>" per webhook and one
    "email:<address>" per recipient."""
    out = [slack_channel(cfg["slack_webhook"])] if cfg.get("slack_webhook") else []
    out += [f"email:{a}" for a in cfg.get("email_to") or []]
    return out


def deliver(cfg: dict, text: str, date: str, brief: Path, skip=(), failed: list | None = None,
            unrecorded: list | None = None, extra: dict | None = None,
            permanent: list | None = None) -> bool:
    """Send to every configured channel not in `skip`, retrying failed ones.
    Each success is recorded right away (see record_channel), so a restart
    never re-sends to a channel that already got this digest. True only if
    every channel attempted succeeded. Channels that did not get it are
    appended to `failed`."""
    failed = failed if failed is not None else []
    unrecorded = unrecorded if unrecorded is not None else []
    pending = [c for c in configured_channels(cfg) if c not in skip]
    failed_for_good = False
    for attempt in range(DELIVERY_RETRIES + 1):
        if attempt:
            print(f"Retrying delivery in {RETRY_DELAY_SECONDS}s ({', '.join(pending)})", flush=True)
            time.sleep(RETRY_DELAY_SECONDS)
        still = []
        for channel in pending:
            body = text + (extra or {}).get(channel, "")
            if channel.startswith("slack:"):
                ok = send_slack(cfg["slack_webhook"], body)
            else:
                ok = send_email(channel.split(":", 1)[1], f"Gambit digest: {cfg['cohort']} ({date})",
                                body, brief)
            if ok:
                if not record_channel(cfg, channel):
                    unrecorded.append(channel)
            elif ok is None:
                failed_for_good = True
                failed.append(channel)
                if permanent is not None:
                    permanent.append(channel)
            elif not ok:
                still.append(channel)
        pending = still
        if not pending:
            return not failed_for_good
    failed.extend(pending)
    return False


def parse_schedule(spec: str) -> tuple[int, int, int]:
    """'MON 08:00' -> (weekday, hour, minute). Accepts a three-letter or full
    day name and a 24-hour HH:MM time. Raises ValueError with one friendly
    message for anything else."""
    m = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}):(\d{2})", spec.strip())
    day = m.group(1).upper() if m else ""
    if not m or (day not in DAYS and day not in FULL_DAYS):
        raise ValueError(f"DIGEST_SCHEDULE must look like 'MON 08:00', got {spec!r}")
    h, mi = int(m.group(2)), int(m.group(3))
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise ValueError(f"bad time in DIGEST_SCHEDULE (use 00:00 to 23:59): {spec!r}")
    return (DAYS[day] if day in DAYS else FULL_DAYS[day]), h, mi


def _normalize(t: dt.datetime) -> dt.datetime:
    # A slot inside a daylight-saving gap does not exist; normalizing through
    # UTC shifts it forward by the gap length (02:30 becomes 03:30 when
    # clocks jump from 02:00 to 03:00). An ambiguous
    # fall-back time runs once, at its first occurrence.
    if t.tzinfo is None:
        return t
    return t.astimezone(dt.timezone.utc).astimezone(t.tzinfo)


def next_run(now: dt.datetime, weekday: int, hour: int, minute: int) -> dt.datetime:
    # fold=0: an ambiguous fall-back slot always means its first occurrence,
    # even when the scheduler starts during the repeated hour.
    base = now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    base += dt.timedelta(days=(weekday - now.weekday()) % 7)
    # Normalize before comparing, so a start inside a skipped hour still
    # runs this week's (shifted) slot instead of jumping a week.
    target = _normalize(base)
    # Compare absolute instants (same-zone aware datetimes compare wall time).
    if (target.timestamp() <= now.timestamp()) if now.tzinfo else (target <= now):
        target = _normalize(base + dt.timedelta(days=7))
    return target


def prev_run(now: dt.datetime, weekday: int, hour: int, minute: int) -> dt.datetime:
    """The most recent scheduled slot at or before `now`, computed from its
    own wall time (not next_run minus a week, which is off by the
    daylight-saving shift when the two slots straddle a transition)."""
    base = now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    base -= dt.timedelta(days=(now.weekday() - weekday) % 7)
    target = _normalize(base)
    if (target.timestamp() > now.timestamp()) if now.tzinfo else (target > now):
        target = _normalize(base - dt.timedelta(days=7))
    return target


def _delivered_marker(cfg: dict) -> Path:
    return cfg["history"] / cfg["list_name"] / "last_delivered.json"


# Deliveries this process made today, kept in memory too, so the scheduler
# never re-sends even if the marker file could not be written.
_DELIVERED_IN_PROCESS: dict[tuple[str, str, str], set[str]] = {}
_DELIVERED_AT_IN_PROCESS: dict[tuple[str, str], dict[str, float]] = {}


def _mem_key(cfg: dict) -> tuple[str, str, str]:
    return (str(cfg.get("history", "")), str(cfg.get("list_name", "")), clock.today_iso())


def channels_delivered_today(cfg: dict) -> set[str]:
    mem = set(_DELIVERED_IN_PROCESS.get(_mem_key(cfg), set()))
    try:
        raw = json.loads(_delivered_marker(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return mem
    if not isinstance(raw, dict) or raw.get("date") != clock.today_iso():
        return mem
    return mem | {c for c in raw.get("channels") or [] if isinstance(c, str)}


def record_channel(cfg: dict, channel: str) -> bool:
    """Record a delivery. False if it could not be saved to disk."""
    if "history" not in cfg or "list_name" not in cfg:
        return True
    _DELIVERED_IN_PROCESS.setdefault(_mem_key(cfg), set()).add(channel)
    done = channels_delivered_today(cfg) | {channel}
    last = channel_last_success(cfg)
    last[channel] = clock.today_iso()
    last_at = _last_success_at(cfg)
    last_at[channel] = clock.now_ts()
    _DELIVERED_AT_IN_PROCESS.setdefault((str(cfg["history"]), str(cfg["list_name"])), {})[channel] = last_at[channel]
    p = _delivered_marker(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"date": clock.today_iso(), "channels": sorted(done),
                                 "last_success": dict(sorted(last.items())),
                                 "last_success_at": dict(sorted(last_at.items()))}))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except OSError as exc:
        print(f"Error: could not record the {channel} delivery ({type(exc).__name__}); "
              f"a restart today may send it again. Check that the data folder is writable.", flush=True)
        return False
    return True


def channels_delivered_since(cfg: dict, since: float | None) -> set[str]:
    """Channels with a delivery at or after `since` (epoch seconds), or today
    when `since` is None. A delivery recorded by an older version carries no
    time; it counts if it was today."""
    today = channels_delivered_today(cfg)
    if since is None:
        return today
    at = _last_success_at(cfg)
    return {c for c, t in at.items() if t >= since} | {c for c in today if c not in at}


def delivered_since(cfg: dict, since: float | None) -> bool:
    """True when every configured channel got a digest since `since`."""
    want = set(configured_channels(cfg))
    return bool(want) and want <= channels_delivered_since(cfg, since)


def scanned_today(cfg: dict) -> bool:
    """True when today's snapshot exists (a scan already ran today)."""
    return (cfg["history"] / cfg["list_name"] / f"{clock.today_iso()}.json").exists()


def delivered_today(cfg: dict) -> bool:
    """True when every configured channel already got today's digest."""
    want = set(configured_channels(cfg))
    return bool(want) and want <= channels_delivered_today(cfg)


def _last_success_at(cfg: dict) -> dict[str, float]:
    """Channel -> epoch seconds of its newest successful delivery (from the
    marker file, plus this process's own deliveries in case it could not be
    written)."""
    mem = dict(_DELIVERED_AT_IN_PROCESS.get((str(cfg.get("history", "")), str(cfg.get("list_name", ""))), {}))
    try:
        raw = json.loads(_delivered_marker(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return mem
    at = raw.get("last_success_at") if isinstance(raw, dict) else None
    if not isinstance(at, dict):
        return mem
    out = {c: float(t) for c, t in at.items()
           if isinstance(c, str) and isinstance(t, (int, float)) and not isinstance(t, bool)}
    for c, t in mem.items():
        out[c] = max(t, out.get(c, 0.0))
    return out


def channel_last_success(cfg: dict) -> dict[str, str]:
    """Channel -> 'YYYY-MM-DD' of its newest successful delivery."""
    try:
        raw = json.loads(_delivered_marker(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    ok = lambda d: isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)  # noqa: E731
    last = raw.get("last_success")
    if isinstance(last, dict):
        return {c: d for c, d in last.items() if isinstance(c, str) and ok(d)}
    # Older marker: only today's date and channels.
    d = raw.get("date")
    return {c: d for c in raw.get("channels") or [] if isinstance(c, str)} if ok(d) else {}


def missed_channels(cfg: dict, now: dt.datetime, weekday: int, hour: int, minute: int) -> set[str]:
    """Configured channels that are due a catch-up: their last success is
    older than the start of the most recent scheduled slot (the host was off
    at the slot, or that channel failed then), or they have a queued
    undelivered digest. A channel delivered to since the slot started is not
    due (one digest per channel per slot). Only channels with a delivery history count: a brand-new
    install, or a channel just added, waits for the next slot (or
    RUN_ON_START)."""
    last = channel_last_success(cfg)
    q = load_undelivered(cfg) if "history" in cfg and "list_name" in cfg else {}
    # A settings problem (revoked webhook, rejected login) is not due a
    # catch-up on every restart; the next scheduled run tries it again.
    broken = {ch for ch, items in q.items() if _newest_undeferred(items).get("permanent")}
    queued = {ch for ch, items in q.items() if any(not i.get("deferred") for i in items)} - broken
    pend = load_pending_run(cfg) if "history" in cfg and "list_name" in cfg else None
    if pending_run_saved_scan(cfg, pend):
        queued |= set(pend["channels"])  # an interrupted run is due like a queued digest
    if not last and not queued:
        return set()
    slot = prev_run(now, weekday, hour, minute)
    slot_day, slot_ts = slot.date().isoformat(), slot.timestamp()
    at = _last_success_at(cfg)
    done = channels_delivered_since(cfg, slot_ts)

    def late(ch: str) -> bool:
        if ch in at:
            return at[ch] < slot_ts  # a manual run earlier on the slot day does not count
        return ch in last and last[ch] < slot_day  # recorded by an older version: dates only

    # Queued or interrupted work is due even for a channel that already got
    # this slot's digest (a later run failed); the queue holds only digests
    # newer than its last success, so nothing is sent twice.
    return {ch for ch in configured_channels(cfg) if ch not in broken
            and (ch in queued or (ch not in done and late(ch)))}


def _newest_undeferred(items: list[dict]) -> dict:
    real = [i for i in items if not i.get("deferred")]
    return real[-1] if real else {}


def channels_with_queued_work(cfg: dict) -> set[str]:
    """Channels with an undelivered digest (not one held back on purpose, and
    not one stopped by a settings problem) or an interrupted run."""
    if "history" not in cfg or "list_name" not in cfg:
        return set()
    q = load_undelivered(cfg)
    out = {ch for ch, items in q.items()
           if any(not i.get("deferred") for i in items) and not _newest_undeferred(items).get("permanent")}
    pend = load_pending_run(cfg)
    # Only a run that saved its scan left work behind; one that stopped
    # earlier changed nothing, so it is not a reason to run again.
    return out | set(pend["channels"]) if pending_run_saved_scan(cfg, pend) else out


def missed_slot(cfg: dict, now: dt.datetime, weekday: int, hour: int, minute: int) -> bool:
    """True when some channel missed the most recent scheduled slot."""
    return bool(missed_channels(cfg, now, weekday, hour, minute))


def cmd_schedule() -> int:
    from zoneinfo import ZoneInfo
    cfg = settings()
    try:
        wd, h, m = parse_schedule(cfg["schedule"])
    except ValueError as exc:
        print(f"{exc}. Fix DIGEST_SCHEDULE (for example 'MON 08:00') and restart.", flush=True)
        time.sleep(CONFIG_ERROR_PAUSE)  # keep a restart policy from looping fast
        return 2
    try:
        tz = ZoneInfo(cfg["tz"])
    except Exception:
        print(f"TZ must be an IANA time zone such as America/New_York, got {cfg['tz']!r}. "
              f"Fix it and restart.", flush=True)
        time.sleep(CONFIG_ERROR_PAUSE)
        return 2
    if not cfg["watchlist"].exists():
        # Like any other bad setting: say so and stop, rather than starting a
        # scheduler whose every run would fail. Create the file and restart.
        print(f"Watchlist not found: {cfg['watchlist']}. Create it (see examples/watchlist.csv) "
              f"or set GAMBIT_WATCHLIST, then restart.", flush=True)
        time.sleep(CONFIG_ERROR_PAUSE)  # keep a restart policy from looping fast
        return 2
    # At most one digest per day: whatever delivered today (a start-up run, a
    # manual `run`, or a run before a restart) is recorded in last_delivered.json.
    # Queued or interrupted work always runs (it never re-sends what arrived).
    run_on_start = env("RUN_ON_START", "0").lower() in ("1", "true", "yes", "on")
    startup_began = time.time()
    if run_on_start and not configured_channels(cfg) and scanned_today(cfg):
        print("RUN_ON_START: already scanned today (no channel is set up); waiting for the schedule.", flush=True)
    elif (run_on_start and delivered_today(cfg) and not channels_with_queued_work(cfg)
          and not missed_channels(cfg, dt.datetime.now(tz), wd, h, m)):
        print("RUN_ON_START: a digest was already delivered today; waiting for the schedule.", flush=True)
    elif run_on_start and not (delivered_today(cfg) and not channels_with_queued_work(cfg)):
        try:
            if cmd_run(scheduled=True):
                print("Start-up run finished with errors; see the messages above.", flush=True)
        except Exception as exc:  # never crash-loop into repeated scans
            print(f"Run failed: {_safe_error(exc)}", flush=True)
    elif due := missed_channels(cfg, (now0 := dt.datetime.now(tz)), wd, h, m):
        # The host was down, or a channel failed, at the last slot: catch up
        # now rather than skip a week. The catch-up scan becomes the new
        # baseline, so it goes to every channel not yet sent since the slot
        # started (not only the late ones); otherwise the others would never
        # see the changes between the slot and now.
        print(f"The last scheduled digest did not reach {', '.join(sorted(due))}; running it now.", flush=True)
        try:
            cmd_run(scheduled=True, since=prev_run(now0, wd, h, m).timestamp())
        except Exception as exc:  # never crash-loop into repeated scans
            print(f"Run failed: {_safe_error(exc)}", flush=True)
    # Start-up work that began before a slot and ran past it would otherwise
    # make the loop below wait a week; recheck that slot once now.
    now1 = dt.datetime.now(tz)
    slot1 = prev_run(now1, wd, h, m)
    if slot1.timestamp() > startup_began and (due := missed_channels(cfg, now1, wd, h, m)):
        print(f"A scheduled slot passed during start-up and {', '.join(sorted(due))} "
              f"did not get it; running it now.", flush=True)
        try:
            cmd_run(scheduled=True, since=slot1.timestamp())
        except Exception as exc:  # never crash-loop into repeated scans
            print(f"Run failed: {_safe_error(exc)}", flush=True)
    while True:
        now = dt.datetime.now(tz)
        nxt = next_run(now, wd, h, m)
        print(f"Next digest: {nxt.isoformat()} ({cfg['tz']})", flush=True)
        # Absolute instants: same-zone aware datetimes compare by wall time,
        # which is wrong across a daylight-saving change.
        while time.time() < nxt.timestamp():
            time.sleep(min(300, max(1, nxt.timestamp() - time.time())))
        # Queued or interrupted work (for example a later manual run whose
        # digest did not go out) is checked first: a delivery since the slot
        # began must not hide it until the following week.
        if delivered_since(cfg, nxt.timestamp()) and not channels_with_queued_work(cfg):
            print("Every channel already got a digest since this slot started; skipping it.", flush=True)
            time.sleep(60)
            continue
        try:
            rc = cmd_run(scheduled=True, since=nxt.timestamp())
            if rc:
                print(f"Scheduled run finished with errors (status {rc}); see the messages above. "
                      f"Will try again at the next scheduled time.", flush=True)
        except Exception as exc:  # keep the scheduler alive; next week retries
            print(f"Run failed: {_safe_error(exc)}", flush=True)


def _safe_error(exc: BaseException) -> str:
    from netguard import safe_error
    return safe_error(exc, limit=500)


def cmd_audit() -> int:
    import audit
    cfg = settings()
    if not cfg["watchlist"].exists():
        print(f"Watchlist not found: {cfg['watchlist']}. Create it (see examples/watchlist.csv) "
              f"or set GAMBIT_WATCHLIST.")
        return 2
    if not audit.load_domains(cfg["watchlist"]):
        print(f"No valid domains in {cfg['watchlist']}; nothing to audit.")
        return 2
    saved = sys.argv
    sys.argv = ["audit", str(cfg["watchlist"]), "-o", str(cfg["out"] / "audit"), "--cohort", cfg["cohort"], "--title", cfg["cohort"]]
    try:
        audit.main()
    finally:
        sys.argv = saved
    return 0


def cmd_demo() -> int:
    import demo_generate
    import demo_watchdog
    demo_generate.main()
    demo_watchdog.main()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Gambit: weekly AI-readiness watch with a Slack or email digest")
    p.add_argument("--env-file", metavar="PATH",
                   help="read settings from this .env file without running it as shell code; "
                        "variables already set in the environment win")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="scan now and deliver the digest")
    r.add_argument("--dry-run", action="store_true", help="print the digest, deliver nothing")
    sub.add_parser("schedule", help="run every week per DIGEST_SCHEDULE")
    sub.add_parser("demo", help="render the offline demo with fictional data")
    sub.add_parser("audit", help="one-off audit of the watchlist: Excel file and dashboard in <data>/output/audit")
    a = p.parse_args(argv)
    # Watchlists, scan results and digests are private to the user running Gambit.
    os.umask(0o077)
    if a.env_file:
        from envfile import load_env_file
        try:
            load_env_file(a.env_file)
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Could not read {a.env_file} ({type(exc).__name__}).", flush=True)
            return 2
    if a.cmd == "run":
        return cmd_run(dry_run=a.dry_run)
    if a.cmd == "schedule":
        return cmd_schedule()
    if a.cmd == "audit":
        return cmd_audit()
    return cmd_demo()


if __name__ == "__main__":
    sys.exit(main())
