#!/usr/bin/env python3
"""Digest checks: webhook allow-list, message text, schedule math. No network."""
from __future__ import annotations

import datetime as dt
import json
import tempfile
import sys
from pathlib import Path

import digest

PASSED: list[str] = []


def check(label: str, cond: bool) -> None:
    assert cond, label
    PASSED.append(label)
    print(f"  ok  {label}")


def test_webhook_allow_list():
    check("slack hooks host is accepted",
          digest.valid_slack_webhook("https://hooks.slack.com/services/T0/B0/x"))
    check("plain http is rejected",
          not digest.valid_slack_webhook("http://hooks.slack.com/services/T0/B0/x"))
    check("a lookalike host is rejected",
          not digest.valid_slack_webhook("https://hooks.slack.com.evil.example/x"))
    check("a different host is rejected",
          not digest.valid_slack_webhook("https://169.254.169.254/latest"))
    check("empty is rejected", not digest.valid_slack_webhook(""))


def test_send_slack_refuses_bad_url():
    check("send_slack never posts to a non-Slack host",
          digest.send_slack("https://example.com/hook", "hi") is None)


def test_digest_text():
    events = [
        {"severity": "info", "company_name": "Zed Co", "domain": "zed.example",
         "label": "Sitemap grew", "summary": ""},
        {"severity": "major", "company_name": "Acme", "domain": "acme.example",
         "label": "Published llms.txt", "summary": "New file"},
    ]
    text = digest.digest_text("Rivals", "2026-11-30", events, first_run=False)
    check("counts line is present", "1 major · 0 notable · 1 info" in text)
    check("major events sort first", text.index("Acme") < text.index("Zed Co"))
    check("no em or en dash in the digest", "\u2014" not in text and "\u2013" not in text)
    base = digest.digest_text("Rivals", "2026-11-30", [], first_run=True)
    check("first run explains the baseline", "baseline" in base)
    dry = digest.digest_text("Rivals", "2026-11-30", [], first_run=True, dry_run=True)
    check("a first-run dry run does not claim a baseline was saved",
          "baseline saved" not in dry and "A real run would save" in dry)
    base = digest.digest_text("Rivals", "2026-11-30", [], first_run=True, page_monitor={"failed": True})
    check("first run also flags a failed page monitor", "Page monitoring did not run" in base)
    gap = digest.digest_text("Rivals", "2026-11-30", [], first_run=False, partial=["a.test (robots)"])
    check("failed checks are listed as a gap", "Some checks failed" in gap and "a.test (robots)" in gap)
    check("and the quiet line is qualified", "among the sites and pages that were checked" in gap)
    quiet = digest.digest_text("Rivals", "2026-11-30", [], first_run=False)
    check("quiet week says so", "No material changes" in quiet)
    many = [dict(events[0], company_name=f"C{i}") for i in range(30)]
    long = digest.digest_text("Rivals", "2026-11-30", many, first_run=False)
    check("long digests are capped", "more in the full brief" in long)


def test_load_events():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        d = root / "mine" / "events"
        d.mkdir(parents=True)
        (d / "2026-11-30.json").write_text(json.dumps({"events": [{"severity": "major"}]}))
        check("events load from the watchdog store",
              len(digest.load_events(root, "mine", "2026-11-30")) == 1)
        check("missing day is empty", digest.load_events(root, "mine", "2026-01-01") == [])


def test_schedule():
    check("parse MON 08:00", digest.parse_schedule("MON 08:00") == (0, 8, 0))
    check("a full day name works", digest.parse_schedule("Friday 17:30") == (4, 17, 30))
    check("a lower-case short name works", digest.parse_schedule("tue 7:05") == (1, 7, 5))
    for bad in ("FUNDAY 08:00", "MON 25:00", "MON", "MONXYZ 08:00", "MON 8", "MON 08:00:00",
                "MON 08:60", "MO 08:00", "MON08:00", ""):
        try:
            digest.parse_schedule(bad)
            ok = False
        except ValueError:
            ok = True
        check(f"reject {bad!r}", ok)
    wed = dt.datetime(2026, 11, 25, 12, 0)
    check("next Monday from a Wednesday",
          digest.next_run(wed, 0, 8, 0) == dt.datetime(2026, 11, 30, 8, 0))
    mon_after = dt.datetime(2026, 11, 30, 9, 0)
    check("after the slot rolls a week",
          digest.next_run(mon_after, 0, 8, 0) == dt.datetime(2026, 12, 7, 8, 0))


def test_email_skips_without_config():
    check("email is skipped when SMTP is not configured",
          digest.send_email("", "s", "t") is None)


def test_list_name_validation():
    check("simple watchlist name ok", digest.valid_list_name("mine"))
    check("path traversal refused", not digest.valid_list_name("../x"))
    check("slash refused", not digest.valid_list_name("a/b"))
    check("empty refused", not digest.valid_list_name(""))


def _cfg(**kw):
    base = {"slack_webhook": "https://hooks.slack.com/services/T0/B0/x", "email_to": [], "cohort": "c"}
    base.update(kw)
    return base


SL = digest.slack_channel("https://hooks.slack.com/services/T0/B0/x")


def test_delivery_retries():
    orig_slack, orig_delay = digest.send_slack, digest.RETRY_DELAY_SECONDS
    digest.RETRY_DELAY_SECONDS = 0
    try:
        calls = []
        digest.send_slack = lambda w, t: calls.append(1) or len(calls) >= 2
        check("a transient failure is retried and then succeeds",
              digest.deliver(_cfg(), "t", "2026-11-30", Path("x")) is True and len(calls) == 2)
        calls.clear()
        digest.send_slack = lambda w, t: (calls.append(1), False)[1]
        check("persistent failure reports False after retries",
              digest.deliver(_cfg(), "t", "2026-11-30", Path("x")) is False
              and len(calls) == digest.DELIVERY_RETRIES + 1)
        calls.clear()
        digest.send_slack = lambda w, t: (calls.append(1), None)[1]
        check("a settings problem is not retried",
              digest.deliver(_cfg(), "t", "2026-11-30", Path("x")) is False and len(calls) == 1)
    finally:
        digest.send_slack, digest.RETRY_DELAY_SECONDS = orig_slack, orig_delay


def test_failed_delivery_keeps_digest_and_exits_nonzero():
    import os
    orig_run, orig_deliver = digest.watchdog.run_watchdog, digest.deliver
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine"})
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / "2026-11-30.json"),
                                                        "briefing_html": str(td / "b.html")}
        digest.deliver = lambda *a, **k: False
        try:
            rc = digest.cmd_run()
            check("failed delivery exits non-zero", rc == 1)
            check("undelivered digest is kept on disk",
                  (td / "output" / "undelivered_mine_2026-11-30.txt").exists())
            os.environ["GAMBIT_LIST_NAME"] = "../evil"
            check("a bad GAMBIT_LIST_NAME stops the run", digest.cmd_run() == 2)
        finally:
            digest.watchdog.run_watchdog, digest.deliver = orig_run, orig_deliver
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_same_day_rerun_and_failed_run_keep_baseline():
    import audit
    import watchdog
    orig = (audit.run_audit, audit.load_domains, watchdog.safe_page_changes, watchdog.write_changelog_md)
    today = dt.date.today().isoformat()
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        hist, out = td / "history", td / "out"
        old = audit.DomainAudit(domain="a.example", company_name="A").__dict__
        watchdog.save_snapshot(hist, "mine", "2020-01-01", [dict(old)])
        audit.load_domains = lambda p: [{"domain": "a.example", "company_name": "A"}]
        audit.run_audit = lambda rows: [audit.DomainAudit(domain="a.example", company_name="A",
                                                          has_llms_txt=True, llms_txt_valid=True,
                                                          llms_txt_size=900)]
        watchdog.safe_page_changes = lambda *a, **k: []
        try:
            def boom(*a, **k):
                raise RuntimeError("disk full")
            watchdog.write_changelog_md = boom
            try:
                watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            except RuntimeError:
                pass
            check("a run that fails mid-way does not save a new baseline",
                  not (hist / "mine" / f"{today}.json").exists())
            watchdog.write_changelog_md = orig[3]
            r1 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            r2 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            check("first run of the day reports changes", r1["events"] > 0)
            check("a same-day rerun still diffs against the earlier baseline",
                  r2["events"] == r1["events"])
        finally:
            audit.run_audit, audit.load_domains, watchdog.safe_page_changes, watchdog.write_changelog_md = orig


def test_digest_mentions_page_changes_and_coverage():
    t = digest.digest_text("c", "2026-11-30", [], False, unreachable=["down.example"],
                           page_citations=[{"company_name": "N", "url": "https://n.example/",
                                            "excerpt": "Main headline: changed"}])
    check("page changes appear even with no classified events", "Page changes (1)" in t)
    check("no false 'no material changes' line when pages changed", "No material changes" not in t)
    check("unreached sites are named", "down.example" in t)
    t = digest.digest_text("c", "2026-11-30", [], False, unreachable=["down.example"])
    check("quiet week with a gap is qualified", "that were checked" in t)
    t = digest.digest_text("c", "2026-11-30", [], False, page_monitor={"failed": True})
    check("a page monitoring failure is stated", "Page monitoring did not run" in t
          and "that were checked" in t)


def test_permanent_failure_is_not_forgotten():
    o = (digest.send_slack, digest.send_email, digest.RETRY_DELAY_SECONDS)
    digest.RETRY_DELAY_SECONDS = 0
    calls = []
    try:
        digest.send_slack = lambda w, t: None
        digest.send_email = lambda *a, **k: (calls.append(1), len(calls) >= 2)[1]
        ok = digest.deliver(_cfg(email_to=["a@b.example"]), "t", "2026-11-30", Path("x"))
        check("a channel that failed for good still makes delivery fail", ok is False)
    finally:
        digest.send_slack, digest.send_email, digest.RETRY_DELAY_SECONDS = o


def test_bad_smtp_port_is_caught_before_scanning():
    import os
    keys = ("SMTP_PORT", "SMTP_HOST", "DIGEST_EMAIL_FROM")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.update({"SMTP_PORT": "abc", "SMTP_HOST": "smtp.invalid", "DIGEST_EMAIL_FROM": "g@b.example"})
    try:
        try:
            digest.smtp_port()
            raised = False
        except ValueError:
            raised = True
        check("a non-numeric SMTP_PORT is a readable error", raised)
        check("send_email treats it as a settings problem",
              digest.send_email("a@b.example", "s", "t") is None)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_dst_gap_slot_moves_to_first_valid_time():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    n = digest.next_run(dt.datetime(2027, 3, 13, 12, 0, tzinfo=tz), 6, 2, 30)
    check("a 02:30 slot on spring-forward night runs at 03:30 local",
          (n.hour, n.minute) == (3, 30) and n.utcoffset() == dt.timedelta(hours=-4))


def test_dst_gap_start_after_missing_slot_still_runs_this_week():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    n = digest.next_run(dt.datetime(2027, 3, 14, 3, 5, tzinfo=tz), 6, 2, 30)
    check("started at 03:05 on spring-forward day, the 02:30 slot runs at 03:30 that day",
          (n.month, n.day, n.hour, n.minute) == (3, 14, 3, 30))


def test_scheduler_does_not_start_without_a_watchlist():
    import os
    import tempfile
    saved = {k: os.environ.get(k) for k in ("GAMBIT_WATCHLIST", "RUN_ON_START", "DIGEST_SCHEDULE", "TZ")}
    slept, ran = [], []
    orig_sleep, orig_run = digest.time.sleep, digest.cmd_run
    digest.time.sleep = lambda s: slept.append(s)
    digest.cmd_run = lambda *a, **k: ran.append(1) or 0
    try:
        with tempfile.TemporaryDirectory() as td:
            os.environ["GAMBIT_WATCHLIST"] = os.path.join(td, "missing.csv")
            os.environ["RUN_ON_START"] = "1"
            os.environ["DIGEST_SCHEDULE"] = "MON 08:00"
            os.environ["TZ"] = "America/New_York"
            rc = digest.cmd_schedule()
        check("without a watchlist the scheduler exits with 2", rc == 2)
        check("it never calls a run", ran == [])
        check("it pauses first, so a restart policy cannot loop fast",
              slept == [digest.CONFIG_ERROR_PAUSE])
    finally:
        digest.time.sleep, digest.cmd_run = orig_sleep, orig_run
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_bad_schedule_or_tz_exits_cleanly():
    import os
    saved = {k: os.environ.get(k) for k in ("DIGEST_SCHEDULE", "TZ")}
    slept = []
    orig_pause, orig_sleep = digest.CONFIG_ERROR_PAUSE, digest.time.sleep
    digest.time.sleep = lambda s: slept.append(s)
    try:
        os.environ["DIGEST_SCHEDULE"] = "SOMEDAY 8"
        check("a bad DIGEST_SCHEDULE exits with 2, no traceback", digest.cmd_schedule() == 2)
        os.environ["DIGEST_SCHEDULE"] = "MON 08:00"
        os.environ["TZ"] = "Mars/Olympus"
        check("a bad TZ exits with 2, no traceback", digest.cmd_schedule() == 2)
        check("a bad setting pauses before exiting, so a restart policy cannot loop fast",
              slept == [orig_pause, orig_pause] and orig_pause >= 60)
    finally:
        digest.time.sleep = orig_sleep
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_warn_feed_failure_is_a_reported_gap():
    import layoffs
    st = {}
    layoffs.load_warn_feed("/nonexistent/warn.csv", status=st)
    check("an unreadable WARN feed is flagged", st.get("failed") is True)
    t = digest.digest_text("Rivals", "2026-11-30", [], first_run=False, warn_feed_failed=True)
    check("and the digest says layoff notices are missing", "WARN feed could not be loaded" in t)


def test_monitor_urls_from_env():
    import os
    old = os.environ.get("GAMBIT_MONITOR_URLS")
    os.environ["GAMBIT_MONITOR_URLS"] = "https://a.example/pricing, https://b.example/blog"
    try:
        check("GAMBIT_MONITOR_URLS is split on commas",
              digest.settings()["monitor_urls"] == ["https://a.example/pricing", "https://b.example/blog"])
    finally:
        if old is None:
            os.environ.pop("GAMBIT_MONITOR_URLS", None)
        else:
            os.environ["GAMBIT_MONITOR_URLS"] = old


def test_email_is_tracked_per_recipient():
    orig_send, orig_delay, orig_rec = digest.send_email, digest.RETRY_DELAY_SECONDS, digest.record_channel
    digest.RETRY_DELAY_SECONDS = 0
    sent, recorded = [], []
    digest.record_channel = lambda cfg, ch: recorded.append(ch) or True
    outcomes = {"a@x.example": [True], "b@x.example": [False, True], "c@x.example": [None]}

    def fake(to, subject, text, brief):
        sent.append(to)
        return outcomes[to].pop(0)
    digest.send_email = fake
    try:
        ok = digest.deliver(_cfg(slack_webhook="", email_to=list(outcomes)), "t", "2026-11-30", Path("x"))
        check("each recipient gets one message; only the temporary failure is retried",
              sent == ["a@x.example", "b@x.example", "c@x.example", "b@x.example"])
        check("successes are recorded per recipient",
              recorded == ["email:a@x.example", "email:b@x.example"])
        check("a permanent refusal still fails the run, even after a retry succeeds", ok is False)
        failed = []
        outcomes.update({"c@x.example": [None]})
        digest.deliver(_cfg(slack_webhook="", email_to=["c@x.example"]), "t", "d", Path("x"), failed=failed)
        check("the channels that missed it are reported", failed == ["email:c@x.example"])
        sent.clear()
        ok = digest.deliver(_cfg(slack_webhook="", email_to=["a@x.example", "b@x.example"]),
                            "t", "2026-11-30", Path("x"), skip={"email:a@x.example"})
    except IndexError:
        ok = None
    finally:
        digest.send_email, digest.RETRY_DELAY_SECONDS, digest.record_channel = orig_send, orig_delay, orig_rec
    check("a recipient already delivered today is skipped", "a@x.example" not in sent)
    check("4xx is temporary, 5xx is not", digest._temporary(451) and not digest._temporary(550))


def test_runs_are_serialized_by_a_lock():
    import fcntl
    with tempfile.TemporaryDirectory() as td:
        cfg = {"history": Path(td), "list_name": "mine"}
        held = digest._run_lock(cfg)
        other = open(Path(td) / "mine" / ".run.lock", "a+")
        try:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = False
            except OSError:
                blocked = True
            check("a second run cannot take the lock while one is running", blocked)
        finally:
            other.close()
            held.close()
    with tempfile.TemporaryDirectory() as td:
        cfg = {"history": Path(td), "list_name": "mine"}
        preview = digest._run_lock(cfg, create=False)
        other = open(Path(td) / "mine" / ".run.lock", "a+")
        try:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                blocked = False
            except OSError:
                blocked = True
            check("a first-ever preview holds the lock too, so a first run waits for it",
                  preview is not None and blocked)
        finally:
            other.close()
            if preview is not None:
                preview.close()


def test_lock_falls_back_to_msvcrt_and_never_runs_unlocked():
    import types
    calls = []

    def locking(fd, mode, n):
        calls.append(mode)
        if len(calls) == 1:
            raise OSError("busy")

    fake = types.SimpleNamespace(LK_NBLCK=2, locking=locking)
    saved = {k: sys.modules.get(k, "absent") for k in ("fcntl", "msvcrt")}
    orig_sleep = digest.time.sleep
    digest.time.sleep = lambda s: None
    try:
        with tempfile.TemporaryDirectory() as td:
            cfg = {"history": Path(td), "list_name": "mine"}
            sys.modules["fcntl"] = None  # import fcntl raises ImportError
            sys.modules["msvcrt"] = fake
            fh = digest._run_lock(cfg)
            check("without fcntl the msvcrt lock is taken, waiting while busy",
                  fh is not None and calls == [2, 2])
            fh.close()
            sys.modules["msvcrt"] = None
            try:
                digest._run_lock(cfg)
                refused = False
            except digest.LockUnavailable:
                refused = True
            check("with no locking available a run refuses instead of running unlocked", refused)
            orig_settings = digest.settings
            digest.settings = lambda: _cfg(history=Path(td), list_name="mine")
            try:
                rc = digest.cmd_run()
            finally:
                digest.settings = orig_settings
            check("cmd_run exits 2 when locking is unavailable", rc == 2)
    finally:
        digest.time.sleep = orig_sleep
        for k, v in saved.items():
            if v == "absent":
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def test_missed_slot_catches_up_once():
    import tempfile
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        marker = digest._delivered_marker(cfg)
        marker.parent.mkdir(parents=True, exist_ok=True)
        now = dt.datetime(2026, 11, 30, 8, 30, tzinfo=tz)            # Monday, 30 min after the slot
        check("a new install with no delivery waits for its first slot",
              not digest.missed_slot(cfg, now, 0, 8, 0))
        marker.write_text(json.dumps({"date": "2026-11-23", "channels": [SL]}))   # last Monday
        check("a slot passed with nothing delivered since is caught up",
              digest.missed_slot(cfg, now, 0, 8, 0))
        marker.write_text(json.dumps({"date": "2026-11-30", "channels": [SL]}))
        check("a slot already delivered is not repeated", not digest.missed_slot(cfg, now, 0, 8, 0))
        marker.write_text(json.dumps({"date": "2026-11-23", "channels": [SL]}))
        early = dt.datetime(2026, 11, 30, 7, 0, tzinfo=tz)           # before this Monday's slot
        check("before this week's slot, last week's delivery is current",
              not digest.missed_slot(cfg, early, 0, 8, 0))
        wed = dt.datetime(2026, 12, 9, 12, 0, tzinfo=tz)             # last slot Dec 7 missed
        check("a slot missed days ago is still caught up", digest.missed_slot(cfg, wed, 0, 8, 0))


def test_one_digest_per_channel_per_day():
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(email_to=["a@b.example"], history=Path(td), list_name="mine")
        check("nothing delivered yet", not digest.delivered_today(cfg))
        digest.record_channel(cfg, SL)
        check("one channel done is not the whole digest", not digest.delivered_today(cfg))
        check("the done channel is remembered", digest.channels_delivered_today(cfg) == {SL})
        digest.record_channel(cfg, "email:a@b.example")
        check("both channels done counts as delivered today", digest.delivered_today(cfg))
        o = digest.send_slack
        sent = []
        digest.send_slack = lambda w, t: sent.append(1) or True
        try:
            digest.deliver(_cfg(history=Path(td), list_name="mine"), "t", "d", Path("x"), skip={SL})
        finally:
            digest.send_slack = o
        check("a skipped channel is not sent again", sent == [])


def test_first_day_reruns_all_compare_against_the_first_run():
    import audit
    import watchdog
    orig = (audit.run_audit, audit.load_domains, watchdog.safe_page_changes)
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        hist, out = td / "history", td / "out"
        audit.load_domains = lambda p: [{"domain": "a.example", "company_name": "A"}]
        watchdog.safe_page_changes = lambda *a, **k: []
        try:
            audit.run_audit = lambda rows: [audit.DomainAudit(domain="a.example", company_name="A")]
            r1 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            audit.run_audit = lambda rows: [audit.DomainAudit(domain="a.example", company_name="A",
                                                              has_llms_txt=True, llms_txt_valid=True,
                                                              llms_txt_size=900)]
            r2 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            r3 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            check("the first run saves a baseline with no events", r1["events"] == 0)
            check("a first-day rerun reports the change", r2["events"] > 0)
            check("a third first-day run still compares against the first run",
                  r3["events"] == r2["events"])
        finally:
            audit.run_audit, audit.load_domains, watchdog.safe_page_changes = orig


def test_unrecorded_delivery_fails_the_run():
    import os
    orig_run, orig_deliver = digest.watchdog.run_watchdog, digest.deliver
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine"})
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / "2026-11-30.json"),
                                                        "briefing_html": str(td / "b.html")}

        def fake_deliver(cfg, text, date, brief, skip=(), failed=None, unrecorded=None, extra=None, **kw):
            unrecorded.append(SL)
            return True
        digest.deliver = fake_deliver
        try:
            check("a delivery that could not be recorded exits nonzero", digest.cmd_run() == 1)
        finally:
            digest.watchdog.run_watchdog, digest.deliver = orig_run, orig_deliver
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_watchdog_cli_sets_private_umask():
    import inspect
    import watchdog
    check("the watchdog CLI sets umask 077 before writing", "os.umask(0o077)" in inspect.getsource(watchdog.main))


def test_undelivered_digest_is_resent_next_run():
    import os
    orig_run, orig_slack, orig_delay = digest.watchdog.run_watchdog, digest.send_slack, digest.RETRY_DELAY_SECONDS
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine"})
        day = {"d": "2026-11-23"}
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / f"{day['d']}.json"),
                                                        "briefing_html": str(td / "b.html")}
        digest.RETRY_DELAY_SECONDS = 0
        sent = []
        try:
            digest.send_slack = lambda w, t: False
            check("week 1 delivery fails", digest.cmd_run() == 1)
            q = digest.load_undelivered({"history": td / "history", "list_name": "mine"})
            check("the failed digest is queued for slack", [i["date"] for i in q.get(SL, [])] == ["2026-11-23"])
            day["d"] = "2026-11-30"
            digest.send_slack = lambda w, t: sent.append(t) or True
            check("week 2 delivery succeeds", digest.cmd_run() == 0)
            check("week 2 carries the missed week 1 digest", len(sent) == 1 and "2026-11-23" in sent[0])
            check("the queue is cleared after delivery",
                  not (td / "history" / "mine" / "undelivered.json").exists())
        finally:
            digest.watchdog.run_watchdog, digest.send_slack, digest.RETRY_DELAY_SECONDS = orig_run, orig_slack, orig_delay
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_fall_back_slot_is_first_occurrence():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    # 2026-11-01 01:30 happens twice; start in the second occurrence (fold=1).
    now = dt.datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=tz)
    nxt = digest.next_run(now, now.weekday(), 1, 30)
    check("a slot in the repeated hour is never scheduled in its second occurrence",
          nxt.fold == 0 and nxt.timestamp() > now.timestamp())


def test_audit_command_needs_a_watchlist():
    import os
    saved = os.environ.get("GAMBIT_WATCHLIST")
    os.environ["GAMBIT_WATCHLIST"] = "/nonexistent/watchlist.csv"
    try:
        check("the audit command stops cleanly without a watchlist", digest.main(["audit"]) == 2)
    finally:
        if saved is None:
            os.environ.pop("GAMBIT_WATCHLIST", None)
        else:
            os.environ["GAMBIT_WATCHLIST"] = saved


def test_queue_survives_a_channel_being_turned_off():
    import os
    orig = (digest.watchdog.run_watchdog, digest.send_slack, digest.send_email, digest.RETRY_DELAY_SECONDS)
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "DIGEST_EMAIL_TO",
            "SMTP_HOST")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine"})
        os.environ.pop("DIGEST_EMAIL_TO", None)
        day = {"d": "2026-11-23"}
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / f"{day['d']}.json"),
                                                        "briefing_html": str(td / "b.html")}
        digest.RETRY_DELAY_SECONDS = 0
        try:
            digest.send_slack = lambda w, t: False
            digest.cmd_run()
            os.environ.pop("SLACK_WEBHOOK_URL")
            os.environ.update({"DIGEST_EMAIL_TO": "a@b.example", "SMTP_HOST": "smtp.example.com"})
            digest.send_email = lambda *a, **k: True
            day["d"] = "2026-11-30"
            check("the email-only run succeeds", digest.cmd_run() == 0)
            q = digest.load_undelivered({"history": td / "history", "list_name": "mine"})
            check("slack's queue is kept while slack is turned off", SL in q)
        finally:
            (digest.watchdog.run_watchdog, digest.send_slack, digest.send_email,
             digest.RETRY_DELAY_SECONDS) = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_smtp_failure_after_acceptance_is_not_retried():
    import os
    import smtplib
    calls = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def starttls(self, **k):
            pass

        def login(self, *a):
            pass

        def send_message(self, msg):
            calls.append("sent")

        def quit(self):
            raise smtplib.SMTPServerDisconnected("dropped during QUIT")

        def close(self):
            calls.append("closed")

    saved = {k: os.environ.get(k) for k in ("SMTP_HOST", "DIGEST_EMAIL_FROM")}
    orig = smtplib.SMTP
    smtplib.SMTP = FakeSMTP
    os.environ.update({"SMTP_HOST": "smtp.example.com", "DIGEST_EMAIL_FROM": "g@example.com"})
    try:
        ok = digest.send_email("a@b.example", "s", "t")
        check("a QUIT failure after the server accepted the message counts as delivered", ok is True)
        check("the connection is still closed", calls == ["sent", "closed"])
    finally:
        smtplib.SMTP = orig
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_catch_up_is_per_channel():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    now = dt.datetime(2026, 11, 30, 8, 30, tzinfo=tz)
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(email_to=["a@b.example"], history=Path(td), list_name="mine")
        marker = digest._delivered_marker(cfg)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"date": "2026-11-30", "channels": [SL],
                                      "last_success": {SL: "2026-11-30",
                                                       "email:a@b.example": "2026-11-23"}}))
        check("a channel that failed at the slot is caught up even though another succeeded",
              digest.missed_channels(cfg, now, 0, 8, 0) == {"email:a@b.example"})
        sent = []
        o_s, o_e, o_t, o_n = digest.send_slack, digest.send_email, digest.clock.today_iso, digest.clock.now_ts
        digest.send_slack = lambda w, t: sent.append(SL) or True
        digest.send_email = lambda r, s, t, a=None: sent.append(r) or True
        digest.clock.today_iso = lambda: "2026-11-30"
        digest.clock.now_ts = lambda: now.timestamp()
        try:
            only = digest.missed_channels(cfg, now, 0, 8, 0)
            skip = digest.channels_delivered_today(cfg) | (set(digest.configured_channels(cfg)) - only)
            digest.deliver(cfg, "t", "d", Path("x"), skip=skip)
        finally:
            digest.send_slack, digest.send_email = o_s, o_e
        check("the catch-up sends only to the channel that missed", sent == ["a@b.example"])
        check("and records it, so it is not caught up again",
              digest.missed_channels(cfg, now, 0, 8, 0) == set()
              and digest.channel_last_success(cfg)[SL] == "2026-11-30")
        digest.clock.today_iso, digest.clock.now_ts = o_t, o_n
        cfg2 = _cfg(email_to=["a@b.example", "new@b.example"], history=Path(td), list_name="mine")
        check("a recipient just added waits for the next slot",
              "email:new@b.example" not in digest.missed_channels(cfg2, now, 0, 8, 0))


def test_catch_up_scan_goes_to_every_channel_not_sent_today():
    import inspect
    sched = inspect.getsource(digest.cmd_schedule)
    check("the catch-up scan is a normal scheduled run (no channel misses its diff)",
          "cmd_run(scheduled=True)" in sched and "only=due" not in sched)


def test_permanent_failure_does_not_trigger_restart_catch_up():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        digest.save_undelivered(cfg, {SL: [{"date": "2026-11-30", "text": "t", "permanent": True}]})
        marker = digest._delivered_marker(cfg)
        marker.write_text(json.dumps({"date": "2026-11-30", "channels": [], "last_success": {SL: "2026-11-30"}}))
        check("a revoked webhook waits for the next slot instead of rescanning on every restart",
              digest.missed_channels(cfg, dt.datetime(2026, 12, 2, 9, 0, tzinfo=tz), 0, 8, 0) == set())
        digest.save_undelivered(cfg, {SL: [{"date": "2026-12-07", "text": "t", "permanent": True}]})
        check("even when its last success is older than the slot",
              digest.missed_channels(cfg, dt.datetime(2026, 12, 8, 9, 0, tzinfo=tz), 0, 8, 0) == set())


def test_slack_webhook_must_match_exactly():
    for bad in ("https://evil.example\\@hooks.slack.com/services/T/B/x",
                "https://hooks.slack.com@evil.example/services/T/B/x",
                "https://hooks.slack.com:8443/services/T/B/x",
                "https://hooks.slack.com.evil.example/services/T/B/x",
                "http://hooks.slack.com/services/T/B/x",
                "https://hooks.slack.com/services/T/B/x?y=1"):
        check(f"rejected: {bad}", not digest.valid_slack_webhook(bad))
    check("a real webhook shape is accepted", digest.valid_slack_webhook("https://hooks.slack.com/services/T0/B0/abc_DEF-1"))
    check("workflow webhooks (named variables) are not accepted",
          not digest.valid_slack_webhook("https://hooks.slack.com/workflows/T0/A0/1/x"))


def _smtp_env(**extra):
    import os
    keys = ("SMTP_HOST", "DIGEST_EMAIL_FROM", "SMTP_USER", "SMTP_PASSWORD", "SMTP_PORT", "SMTP_STARTTLS")
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    os.environ.update({"SMTP_HOST": "smtp.example.com", "DIGEST_EMAIL_FROM": "g@example.com", **extra})
    return saved


def _restore(saved):
    import os
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_smtp_login_needs_tls_except_on_this_machine():
    import smtplib
    made = []

    class FakeSMTP:
        def __init__(self, host, *a, **k):
            made.append(host)

        def starttls(self, **k):
            pass

        def login(self, *a):
            made.append("login")

        def send_message(self, msg):
            pass

        def quit(self):
            pass

        def close(self):
            pass

    orig = smtplib.SMTP
    smtplib.SMTP = FakeSMTP
    saved = _smtp_env(SMTP_USER="u", SMTP_PASSWORD="p", SMTP_STARTTLS="0")
    try:
        r = digest.send_email("a@b.example", "s", "t")
        check("a login without TLS to a remote host is refused before connecting", r is None and made == [])
        import os
        for host in ("localhost", "127.0.0.1", "::1"):
            made.clear()
            os.environ["SMTP_HOST"] = host
            check(f"a login without TLS to {host} is allowed",
                  digest.send_email("a@b.example", "s", "t") is True and "login" in made)
        os.environ["SMTP_HOST"] = "relay.internal"
        os.environ.pop("SMTP_USER")
        made.clear()
        check("a relay without TLS and without a login still works",
              digest.send_email("a@b.example", "s", "t") is True)
        check("loopback detection is strict",
              digest._is_loopback("localhost") and digest._is_loopback("127.0.0.2")
              and not digest._is_loopback("relay.localhost")
              and not digest._is_loopback("localhost.example.com") and not digest._is_loopback("10.0.0.1"))
    finally:
        smtplib.SMTP = orig
        _restore(saved)


def test_smtp_settings_errors_are_permanent():
    import smtplib
    import ssl as _ssl

    def fake_with(exc):
        class FakeSMTP:
            def __init__(self, *a, **k):
                pass

            def starttls(self, **k):
                raise exc

            def close(self):
                pass
        return FakeSMTP

    orig = smtplib.SMTP
    saved = _smtp_env()
    try:
        cases = [
            ("a server without STARTTLS", smtplib.SMTPNotSupportedError("no STARTTLS"), None),
            ("a certificate that does not verify", _ssl.SSLCertVerificationError("bad cert"), None),
            ("a dropped TLS connection", _ssl.SSLEOFError("eof"), False),
        ]
        for name, exc, want in cases:
            smtplib.SMTP = fake_with(exc)
            got = digest.send_email("a@b.example", "s", "t")
            check(f"{name} is {'temporary' if want is False else 'permanent'}", got is want)
    finally:
        smtplib.SMTP = orig
        _restore(saved)


def test_readme_cron_line_is_private():
    readme = (Path(digest.__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    for line in readme.splitlines():
        if ">> data/cron.log" in line:
            check("the cron line sets umask 077 before it creates the log",
                  line.index("umask 077") < line.index(">> data/cron.log"))
        if "mkdir -p data" in line:
            check("data/ is created private", "umask 077" in line.split("mkdir -p data")[0])


def test_digest_survives_a_crash_during_delivery():
    import os
    orig_run, orig_slack, orig_delay = digest.watchdog.run_watchdog, digest.send_slack, digest.RETRY_DELAY_SECONDS
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine"})
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / "2026-11-23.json"),
                                                        "briefing_html": str(td / "b.html")}
        digest.RETRY_DELAY_SECONDS = 0

        def crash(w, t):
            raise SystemExit("killed mid-delivery")
        try:
            digest.send_slack = crash
            try:
                digest.cmd_run()
            except SystemExit:
                pass
            q = digest.load_undelivered({"history": td / "history", "list_name": "mine"})
            check("a digest whose delivery was interrupted is already queued",
                  [i["date"] for i in q.get(SL, [])] == ["2026-11-23"])
        finally:
            digest.watchdog.run_watchdog, digest.send_slack, digest.RETRY_DELAY_SECONDS = orig_run, orig_slack, orig_delay
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_prev_run_across_daylight_saving():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    # SUN 02:30 does not exist on 2026-03-08; that week's slot runs at 03:30 EDT.
    now = dt.datetime(2026, 3, 8, 3, 15, tzinfo=tz)    # before the shifted slot
    prev = digest.prev_run(now, 6, 2, 30)
    check("the previous slot is last week's real wall time",
          (prev.date().isoformat(), prev.hour, prev.minute) == ("2026-03-01", 2, 30))
    after = digest.prev_run(dt.datetime(2026, 3, 8, 4, 0, tzinfo=tz), 6, 2, 30)
    check("after the shifted slot, it is this week's", (after.date().isoformat(), after.hour) == ("2026-03-08", 3))
    mon = digest.prev_run(dt.datetime(2026, 11, 30, 8, 0, tzinfo=tz), 0, 8, 0)
    check("a slot exactly now counts as passed", mon.date().isoformat() == "2026-11-30")


def test_queued_channel_is_due_even_after_a_slot_success():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    now = dt.datetime(2026, 12, 3, 9, 0, tzinfo=tz)           # Thursday; last slot Mon Nov 30
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        marker = digest._delivered_marker(cfg)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"date": "2026-11-30", "channels": [SL],
                                      "last_success": {SL: "2026-11-30"}}))
        check("a channel delivered at the slot with nothing queued is not due",
              digest.missed_channels(cfg, now, 0, 8, 0) == set())
        digest.save_undelivered(cfg, {SL: [{"date": "2026-12-02", "text": "t"}]})
        check("a later failed run's queued digest makes the channel due on restart",
              digest.missed_channels(cfg, now, 0, 8, 0) == {SL})


def test_email_mentions_attachment_only_when_attached():
    import smtplib
    bodies = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def starttls(self, **k):
            pass

        def send_message(self, msg):
            bodies.append(msg)

        def quit(self):
            pass

        def close(self):
            pass

    orig = smtplib.SMTP
    smtplib.SMTP = FakeSMTP
    saved = _smtp_env()
    try:
        digest.send_email("a@b.example", "s", "hello", Path("/nonexistent/brief.html"))
        body = bodies[0].get_content() if not bodies[0].is_multipart() else bodies[0].get_body().get_content()
        check("no attachment, no 'is attached' line", "attached" not in body)
    finally:
        smtplib.SMTP = orig
        _restore(saved)


def test_interrupted_run_is_recovered_on_a_later_day():
    from zoneinfo import ZoneInfo
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cfg = _cfg(history=td, list_name="mine")
        cfg["cohort"] = "Rivals"
        (td / "mine" / "events").mkdir(parents=True)
        (td / "mine" / "2026-11-30.json").write_text("{}")
        (td / "mine" / "events" / "2026-11-30.json").write_text(json.dumps(
            {"events": [{"type": "llms_added", "severity": "notable", "domain": "rival.test",
                         "summary": "rival.test added llms.txt"}]}))
        (td / "mine" / "events" / "2026-11-30.digest.json").write_text(json.dumps(
            {"first_run": False, "unreachable": ["down.test"], "partial": [], "warn_feed_failed": False,
             "page_citations": [], "page_monitor": {}}))
        o_now = digest.clock.now_ts
        digest.clock.now_ts = lambda: 0.0  # the run started before it saved those files
        digest._set_pending_run(cfg, "2026-11-30", [SL])
        digest.clock.now_ts = o_now
        tz = ZoneInfo("America/New_York")
        check("an interrupted run makes its channels due on restart, even with no history",
              digest.missed_channels(cfg, dt.datetime(2026, 12, 1, 9, 0, tzinfo=tz), 0, 8, 0) == {SL})
        digest.recover_pending_run(cfg, "2026-12-01")
        q = digest.load_undelivered(cfg)
        check("its digest is rebuilt from the saved events and queued",
              [i["date"] for i in q.get(SL, [])] == ["2026-11-30"] and "rival.test" in q[SL][0]["text"])
        check("with that run's scan gaps too", "down.test" in q[SL][0]["text"])
        check("and the marker is cleared", digest.load_pending_run(cfg) is None)
        digest._set_pending_run(cfg, "2026-12-01", [SL])
        digest.recover_pending_run(cfg, "2026-12-01")
        check("a same-day marker is left for today's run to replace", digest.load_pending_run(cfg) is not None)
        digest._set_pending_run(cfg, "2026-11-29", [SL])
        digest.recover_pending_run(cfg, "2026-12-01")
        check("a run that stopped before saving its scan queues nothing",
              [i["date"] for i in digest.load_undelivered(cfg)[SL]] == ["2026-11-30"])
        digest.clock.now_ts = lambda: 0.0
        digest._set_pending_run(cfg, "2026-11-30", ["email:x@y.example"])
        digest.clock.now_ts = o_now
        o = digest.save_undelivered
        digest.save_undelivered = lambda c, q: False
        try:
            ok = digest.recover_pending_run(cfg, "2026-12-01")
        finally:
            digest.save_undelivered = o
        check("a recovery that cannot be saved reports failure and keeps the marker",
              ok is False and digest.load_pending_run(cfg) is not None)
        # A same-day rerun that stopped mid-scan: the files there are from the
        # earlier run that already delivered, written before this run started.
        digest._set_pending_run(cfg, None)
        digest.save_undelivered(cfg, {})
        import os as _os
        import time as _t
        for f in (td / "mine" / "2026-11-30.json", td / "mine" / "events" / "2026-11-30.digest.json"):
            _os.utime(f, (_t.time() - 3600, _t.time() - 3600))  # written by the earlier run
        digest._set_pending_run(cfg, "2026-11-30", [SL])
        check("a run that stopped before saving its own scan is not queued work",
              SL not in digest.channels_with_queued_work(cfg)
              and digest.missed_channels(cfg, dt.datetime(2026, 12, 1, 9, 0, tzinfo=tz), 0, 8, 0) == set())
        digest.recover_pending_run(cfg, "2026-12-01")
        check("and recovery clears its marker without re-sending the earlier digest",
              digest.load_pending_run(cfg) is None and digest.load_undelivered(cfg) == {})


def test_queue_cap_warns_and_keeps_dropped_digests():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        cfg = _cfg(history=td / "h", list_name="mine", out=td / "o")
        items = [{"date": f"2026-01-{n:02d}", "text": f"t{n}"} for n in range(1, digest.MAX_QUEUED_DIGESTS + 3)]
        kept = digest._cap_queue(cfg, SL, items)
        check("the queue keeps the newest digests", len(kept) == digest.MAX_QUEUED_DIGESTS
              and kept[-1]["date"] == items[-1]["date"])
        check("dropped digests are saved to the output folder",
              (td / "o" / "undelivered_mine_2026-01-01.txt").exists()
              and (td / "o" / "undelivered_mine_2026-01-02.txt").exists())


def test_queued_digest_already_delivered_is_not_resent():
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        digest.save_undelivered(cfg, {SL: [{"date": "2026-11-23", "text": "a"}, {"date": "2026-11-30", "text": "b"}]})
        digest._delivered_marker(cfg).write_text(json.dumps(
            {"date": "2026-11-30", "channels": [SL], "last_success": {SL: "2026-11-30"}}))
        check("a run that stopped after recording success but before clearing the queue does not re-send",
              digest.load_undelivered(cfg) == {})


def test_same_day_failed_rerun_stays_queued():
    import time as _t
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        early = digest._queue_item("2026-11-30", "before")
        _t.sleep(0.01)
        check("success is recorded", digest.record_channel(cfg, SL))
        _t.sleep(0.01)
        late = digest._queue_item(digest.clock.today_iso(), "after")
        digest.save_undelivered(cfg, {SL: [early, late]})
        got = digest.load_undelivered(cfg).get(SL, [])
        check("a digest queued after the last success is kept even on the same day",
              [i["text"] for i in got] == ["after"])


def test_manual_run_before_the_slot_does_not_cover_it():
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/New_York")
    early = dt.datetime(2026, 11, 30, 7, 0, tzinfo=tz)
    later = dt.datetime(2026, 11, 30, 9, 0, tzinfo=tz)
    slot = digest.prev_run(later, 0, 8, 0).timestamp()
    with tempfile.TemporaryDirectory() as td:
        cfg = _cfg(history=Path(td), list_name="mine")
        o_t, o_n = digest.clock.today_iso, digest.clock.now_ts
        digest.clock.today_iso = lambda: "2026-11-30"
        try:
            digest.clock.now_ts = lambda: early.timestamp()
            digest.record_channel(cfg, SL)  # a manual run at 07:00
            check("a manual run before the slot leaves the slot due",
                  digest.missed_channels(cfg, later, 0, 8, 0) == {SL})
            check("and the scheduled run does not skip that channel",
                  SL not in digest.channels_delivered_since(cfg, slot))
            digest.clock.now_ts = lambda: later.timestamp()
            digest.record_channel(cfg, SL)  # the slot's digest
            check("once the slot's digest is out, it is not due again",
                  digest.missed_channels(cfg, later, 0, 8, 0) == set()
                  and SL in digest.channels_delivered_since(cfg, slot))
        finally:
            digest.clock.today_iso, digest.clock.now_ts = o_t, o_n


def test_replaced_slack_webhook_is_a_new_destination():
    with tempfile.TemporaryDirectory() as td:
        old = _cfg(history=Path(td), list_name="mine")
        new = _cfg(history=Path(td), list_name="mine", slack_webhook="https://hooks.slack.com/services/T1/B1/y")
        check("each webhook has its own delivery identity",
              digest.configured_channels(old) != digest.configured_channels(new))
        check("the identity never contains the webhook secret",
              "B0/x" not in digest.configured_channels(old)[0])
        digest.save_undelivered(old, {SL: [digest._queue_item("2026-11-23", "for the old channel")]})
        digest.record_channel(old, SL)
        check("the new webhook inherits no delivery history",
              digest.configured_channels(new)[0] not in digest.channel_last_success(new))
        q = digest.load_undelivered(new)
        check("and is not sent the old webhook's queue",
              digest.configured_channels(new)[0] not in q)


def test_first_run_stopped_before_first_baseline_is_recovered():
    import audit
    import watchdog
    orig = (audit.run_audit, audit.load_domains, watchdog.safe_page_changes)
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        hist, out = td / "history", td / "out"
        audit.load_domains = lambda p: [{"domain": "a.example", "company_name": "A"}]
        watchdog.safe_page_changes = lambda *a, **k: []
        try:
            audit.run_audit = lambda rows: [audit.DomainAudit(domain="a.example", company_name="A")]
            watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            check("the first baseline exists after the first run", (hist / "mine" / watchdog.FIRST_BASELINE).exists())
            (hist / "mine" / watchdog.FIRST_BASELINE).unlink()  # as if it stopped before writing it
            audit.run_audit = lambda rows: [audit.DomainAudit(domain="a.example", company_name="A",
                                                              has_llms_txt=True, llms_txt_valid=True,
                                                              llms_txt_size=900)]
            r2 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            r3 = watchdog.run_watchdog(td / "w.csv", "mine", hist, out, "c", "b")
            check("a rerun after the lost first baseline still reports the change", r2["events"] > 0)
            check("and later reruns keep comparing against the first run", r3["events"] == r2["events"])
        finally:
            audit.run_audit, audit.load_domains, watchdog.safe_page_changes = orig


def test_skipped_channel_gets_catch_up_changes_later_and_failed_reruns_are_due():
    import os
    import time as _t
    orig = (digest.watchdog.run_watchdog, digest.send_slack, digest.send_email, digest.RETRY_DELAY_SECONDS)
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "DIGEST_EMAIL_TO",
            "SMTP_HOST")
    saved = {k: os.environ.get(k) for k in keys}
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine", "DIGEST_EMAIL_TO": "a@b.example",
                           "SMTP_HOST": "smtp.example"})
        day = {"d": "2026-11-23"}
        digest.watchdog.run_watchdog = lambda *a, **k: {"snapshot": str(td / f"{day['d']}.json"),
                                                        "briefing_html": str(td / "b.html")}
        digest.RETRY_DELAY_SECONDS = 0
        slack, mail = [], []
        cfg = {"history": td / "history", "list_name": "mine", "slack_webhook": "https://hooks.slack.com/services/T0/B0/x",
               "email_to": ["a@b.example"]}
        try:
            slot = _t.time() - 5
            digest.send_slack = lambda w, t: slack.append(t) or True
            digest.send_email = lambda r, sub, t, a=None: False
            digest.cmd_run(scheduled=True, since=slot)  # the slot: Slack gets it, email fails
            day["d"] = "2026-11-25"
            digest.send_email = lambda r, sub, t, a=None: mail.append(t) or True
            digest.cmd_run(scheduled=True, since=slot)  # catch-up two days later
            check("the catch-up does not send Slack the slot again", len(slack) == 1)
            q = digest.load_undelivered(cfg)
            check("but holds the catch-up's changes for Slack",
                  [(i["date"], bool(i.get("deferred"))) for i in q.get(SL, [])] == [("2026-11-25", True)])
            check("a held digest alone does not trigger a catch-up", SL not in digest.channels_with_queued_work(cfg))
            _t.sleep(0.01)
            day["d"] = "2026-11-30"
            digest.cmd_run(scheduled=True, since=_t.time())  # next week's slot
            check("Slack's next digest includes the held changes",
                  len(slack) == 2 and "later scan on 2026-11-25" in slack[1])
            # A manual run after the slot that fails is due even though Slack already had the slot.
            digest.send_slack = lambda w, t: False
            digest.cmd_run()
            check("a failed later run is queued work", SL in digest.channels_with_queued_work(cfg))
            digest.send_slack = lambda w, t: slack.append(t) or True
            digest.cmd_run(scheduled=True, since=_t.time() - 60)
            check("and the next scheduled run sends it despite the slot being covered", len(slack) == 3)
        finally:
            digest.watchdog.run_watchdog, digest.send_slack, digest.send_email, digest.RETRY_DELAY_SECONDS = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_run_on_start_runs_queued_work_even_after_a_delivery_today():
    import os
    import time as _t
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "RUN_ON_START")
    saved = {k: os.environ.get(k) for k in keys}
    orig = (digest.cmd_run, digest.next_run)

    class Stop(Exception):
        pass

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine", "RUN_ON_START": "1"})
        cfg = digest.settings()
        calls = []
        digest.cmd_run = lambda **k: calls.append(k) or 0

        def stop(*a, **k):
            raise Stop()
        digest.next_run = stop
        try:
            digest.record_channel(cfg, SL)
            for queued in (False, True):
                if queued:
                    _t.sleep(0.01)
                    digest.save_undelivered(cfg, {SL: [digest._queue_item(digest.clock.today_iso(), "later run")]})
                try:
                    digest.cmd_schedule()
                except Stop:
                    pass
            check("without queued work, RUN_ON_START waits after a delivery today, and with it, it runs",
                  len(calls) == 1)
        finally:
            digest.cmd_run, digest.next_run = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_run_on_start_does_not_hide_a_missed_slot_after_a_delivery_today():
    import os
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "RUN_ON_START")
    saved = {k: os.environ.get(k) for k in keys}
    orig = (digest.cmd_run, digest.next_run, digest.prev_run, digest.missed_channels)

    class Stop(Exception):
        pass

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine", "RUN_ON_START": "1"})
        cfg = digest.settings()
        calls = []
        digest.cmd_run = lambda **k: calls.append(k) or 0

        def stop(*a, **k):
            raise Stop()
        digest.next_run = stop
        digest.prev_run = lambda now, *a: now - dt.timedelta(days=1)  # slot long before start-up
        try:
            digest.record_channel(cfg, SL)  # delivered earlier today
            results = []
            for missed in (set(), {SL}):
                calls.clear()
                digest.missed_channels = lambda *a, _m=missed, **k: _m
                try:
                    digest.cmd_schedule()
                except Stop:
                    pass
                results.append([("since" in c) for c in calls])
            check("a delivery today still lets RUN_ON_START wait when no slot was missed", results[0] == [])
            check("a slot missed after that delivery is caught up, not hidden by it", results[1] == [True])
        finally:
            digest.cmd_run, digest.next_run, digest.prev_run, digest.missed_channels = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_scheduled_slot_runs_queued_work_even_after_a_delivery_since_it_began():
    import os
    import time as _t
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "RUN_ON_START")
    saved = {k: os.environ.get(k) for k in keys}
    orig = (digest.cmd_run, digest.next_run, digest.missed_channels, digest.time.sleep)

    class Stop(Exception):
        pass

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine", "RUN_ON_START": "0"})
        cfg = digest.settings()
        calls = []
        digest.cmd_run = lambda **k: calls.append(k) or 0
        digest.missed_channels = lambda *a, **k: set()
        digest.time.sleep = lambda *a, **k: None
        slot = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=30)
        state = {"n": 0}

        def one_slot(*a, **k):
            # Hand the loop one slot that has already begun, then stop it.
            state["n"] += 1
            if state["n"] > 1:
                raise Stop()
            return slot
        digest.next_run = one_slot
        try:
            digest.record_channel(cfg, SL)  # delivered after the slot began
            results = []
            for queued in (False, True):
                calls.clear()
                state["n"] = 0
                if queued:
                    _t.sleep(0.01)
                    # a later manual run whose digest did not go out
                    digest.save_undelivered(cfg, {SL: [digest._queue_item(digest.clock.today_iso(), "later run")]})
                try:
                    digest.cmd_schedule()
                except Stop:
                    pass
                results.append([c.get("since") for c in calls])
            check("a slot every channel already got since it began is skipped", results[0] == [])
            check("queued undelivered work runs at the slot even after a delivery since it began",
                  results[1] == [slot.timestamp()])
        finally:
            digest.cmd_run, digest.next_run, digest.missed_channels, digest.time.sleep = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_slot_passing_during_start_up_work_is_rechecked():
    import os
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "RUN_ON_START")
    saved = {k: os.environ.get(k) for k in keys}
    orig = (digest.cmd_run, digest.next_run, digest.prev_run, digest.missed_channels)

    class Stop(Exception):
        pass

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T0/B0/x",
                           "GAMBIT_LIST_NAME": "mine", "RUN_ON_START": "1"})
        calls = []
        digest.cmd_run = lambda **k: calls.append(k) or 0

        def stop(*a, **k):
            raise Stop()
        digest.next_run = stop
        digest.missed_channels = lambda *a, **k: {SL}
        try:
            results = []
            for offset in (dt.timedelta(0), dt.timedelta(days=-1)):
                calls.clear()
                # offset 0: the slot falls after start-up began (it passed mid-run)
                digest.prev_run = lambda now, *a, _o=offset: now + _o
                try:
                    digest.cmd_schedule()
                except Stop:
                    pass
                results.append([("since" in c) for c in calls])
            check("a slot that passed during start-up work is run once before waiting",
                  results[0] == [False, True])
            check("a slot from before start-up is not rerun", results[1] == [False])
        finally:
            digest.cmd_run, digest.next_run, digest.prev_run, digest.missed_channels = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def test_run_on_start_without_channels_scans_once_a_day():
    import os
    keys = ("GAMBIT_DATA_DIR", "GAMBIT_WATCHLIST", "SLACK_WEBHOOK_URL", "GAMBIT_LIST_NAME", "RUN_ON_START",
            "DIGEST_EMAIL_TO")
    saved = {k: os.environ.get(k) for k in keys}
    orig = (digest.cmd_run, digest.next_run)

    class Stop(Exception):
        pass

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        (td / "watchlist.csv").write_text("domain\nexample.com\n")
        os.environ.update({"GAMBIT_DATA_DIR": str(td), "GAMBIT_WATCHLIST": str(td / "watchlist.csv"),
                           "GAMBIT_LIST_NAME": "mine", "RUN_ON_START": "1"})
        os.environ.pop("SLACK_WEBHOOK_URL", None)
        os.environ.pop("DIGEST_EMAIL_TO", None)
        cfg = digest.settings()
        calls = []
        digest.cmd_run = lambda **k: calls.append(k) or 0

        def stop(*a, **k):
            raise Stop()
        digest.next_run = stop
        try:
            for scanned in (False, True):
                if scanned:
                    (cfg["history"] / "mine").mkdir(parents=True, exist_ok=True)
                    (cfg["history"] / "mine" / f"{digest.clock.today_iso()}.json").write_text("{}")
                try:
                    digest.cmd_schedule()
                except Stop:
                    pass
            check("with no channel set up, RUN_ON_START scans once and then waits that day", len(calls) == 1)
        finally:
            digest.cmd_run, digest.next_run = orig
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"All {len(PASSED)} digest assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
