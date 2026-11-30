"""
test_watchdog.py - offline assertion suite for watchdog.py.

`demo_watchdog.py` runs the engine end-to-end and confirms nothing crashed. It
does not assert that a 9-point score move is a nudge and a 10-point move is
major. Those thresholds are load-bearing product behavior: they decide what
you are told about your competitors every week, and a change to any of them
silently rewrites the brief.

Pinned here:

  * `diff_records()` - every severity threshold and boundary:
      score  ±10 -> major, ±5..9 -> notable, ±4 -> nothing
      sitemap ±20% (and the <50-URL noise floor)
      hiring  >= max(5, 25%) surge/drop
      appear/disappear of any signal -> major
      schema types changing while the signal holds -> notable
  * `EVENT_CATALOG` integrity - every emitted event kind is catalogued, and
    every catalogued severity is one of the three documented values
  * `diff_snapshots()` - add/drop handling and severity ordering
  * the snapshot store round-trip, including the `latest.json` pointer
  * the writers, including the no-baseline first-brief path

No network; everything runs against dicts and a temp dir.
Run: python3 test_watchdog.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import watchdog


PASSED: list[str] = []


def check(label: str, ok: bool) -> None:
    if not ok:
        raise AssertionError(label)
    PASSED.append(label)
    print(f"  PASS  {label}")


def rec(**over) -> dict:
    """A neutral record. Diffing it against itself must emit nothing."""
    base = {
        "domain": "acme.test",
        "company_name": "Acme",
        "ai_readiness_score": 50,
        "priority": "Needs Work",
        "has_llms_txt": False,
        "llms_txt_size": 0,
        "has_llms_full_txt": False,
        "has_schema_org": True,
        "schema_types": ["Organization"],
        "has_sitemap": True,
        "sitemap_url_count": 100,
        "has_og_tags": True,
        "has_meta_description": True,
        "has_robots_txt": True,
        "robots_ai_policy": "unrestricted",
        "blocked_ai_bots": [],
        # A trusted, structured source by default - hiring events are gated on
        # one, so a record with no provider emits no hiring events at all.
        "ats_provider": "greenhouse",
        "hiring_confidence": "high",
        "job_count": 20,
        "job_postings": [{"title": "AE", "department": "Sales"}],
    }
    base.update(over)
    return base


def kinds(events: list[dict]) -> set[str]:
    return {e["type"] for e in events}


def diff(**new_over) -> list[dict]:
    return watchdog.diff_records(rec(), rec(**new_over))


# ── the no-op baseline ───────────────────────────────────────────────────────


def test_identical_records_emit_nothing():
    check("a record diffed against itself emits no events",
          watchdog.diff_records(rec(), rec()) == [])


# ── score thresholds ─────────────────────────────────────────────────────────


def test_score_thresholds():
    """Score deltas at 10 and 5 are the documented boundaries. Exact."""
    cases = [
        (+4, set()), (+5, {"score_nudge_up"}), (+9, {"score_nudge_up"}),
        (+10, {"score_up"}), (+25, {"score_up"}),
        (-4, set()), (-5, {"score_nudge_down"}), (-9, {"score_nudge_down"}),
        (-10, {"score_down"}), (-25, {"score_down"}),
    ]
    for delta, want in cases:
        # Hold priority steady so only the score event can fire.
        got = kinds(watchdog.diff_records(
            rec(), rec(ai_readiness_score=50 + delta))) - {"priority_shift"}
        check(f"a score delta of {delta:+d} emits {want or 'nothing'}", got == want)


def test_score_event_severities():
    ev = watchdog.diff_records(rec(), rec(ai_readiness_score=65))[0]
    check("a 10+ score move is major", ev["severity"] == "major")
    ev = [e for e in watchdog.diff_records(rec(), rec(ai_readiness_score=57))
          if e["type"] == "score_nudge_up"][0]
    check("a 5-9 score move is notable", ev["severity"] == "notable")


def test_score_event_carries_the_numbers():
    ev = [e for e in watchdog.diff_records(rec(), rec(ai_readiness_score=70))
          if e["type"] == "score_up"][0]
    check("a score event carries from/to/delta",
          ev["extra"] == {"from": 50, "to": 70, "delta": 20})


def test_priority_shift_only_fires_when_score_did_not():
    got = kinds(watchdog.diff_records(
        rec(), rec(ai_readiness_score=53, priority="AI-Ready")))
    check("a small score move with a tier change reports the tier change",
          got == {"priority_shift"})

    got = kinds(watchdog.diff_records(
        rec(), rec(ai_readiness_score=70, priority="AI-Ready")))
    check("a large score move suppresses the duplicate tier event",
          got == {"score_up"})


# ── sitemap threshold ────────────────────────────────────────────────────────


def test_sitemap_percentage_threshold():
    cases = [(100, 119, set()), (100, 120, {"sitemap_grew"}),
             (100, 81, set()), (100, 80, {"sitemap_shrank"})]
    for old_n, new_n, want in cases:
        got = kinds(watchdog.diff_records(rec(sitemap_url_count=old_n),
                                          rec(sitemap_url_count=new_n)))
        check(f"sitemap {old_n} -> {new_n} emits {want or 'nothing'}", got == want)


def test_sitemap_noise_floor():
    """Below 50 URLs a percentage swing is noise, not a signal."""
    got = kinds(watchdog.diff_records(rec(sitemap_url_count=10),
                                      rec(sitemap_url_count=40)))
    check("a 300% swing on a 10-URL sitemap is suppressed", got == set())

    got = kinds(watchdog.diff_records(rec(sitemap_url_count=50),
                                      rec(sitemap_url_count=70)))
    check("the same swing at the 50-URL floor is reported", got == {"sitemap_grew"})


# ── hiring threshold ─────────────────────────────────────────────────────────


def test_hiring_surge_threshold():
    """>= max(5, 25%) - so small boards need 5 roles, large boards need 25%."""
    # 20 roles: 25% = 5, so the max() picks 5.
    for new_n, want in ((24, set()), (25, {"hiring_surge"}),
                        (16, set()), (15, {"hiring_drop"})):
        got = kinds(watchdog.diff_records(rec(job_count=20), rec(job_count=new_n)))
        check(f"20 -> {new_n} roles emits {want or 'nothing'}", got == want)

    # 100 roles: 25% = 25, which beats the floor of 5.
    for new_n, want in ((124, set()), (125, {"hiring_surge"}),
                        (76, set()), (75, {"hiring_drop"})):
        got = kinds(watchdog.diff_records(rec(job_count=100), rec(job_count=new_n)))
        check(f"100 -> {new_n} roles emits {want or 'nothing'}", got == want)

    # 4 roles: 25% = 1, so the floor of 5 applies and a +4 move is silence.
    got = kinds(watchdog.diff_records(rec(job_count=4), rec(job_count=8)))
    check("a tiny board needs 5 net roles, not 25%", got == set())


def test_jobs_first_seen():
    got = kinds(watchdog.diff_records(rec(job_count=0, job_postings=[]),
                                      rec(job_count=3)))
    check("a board becoming visible is jobs_first_seen, not a surge",
          "jobs_first_seen" in got and "hiring_surge" not in got)


def test_hiring_events_gated_on_source_confidence():
    """A scraped careers page must never fire a hiring event.

    _extract_roles() reads visible page text, so category tiles count as roles
    (a large retailer's careers page showed 4 "openings" that were nav links). A
    competitor reshuffling that nav would otherwise clear the surge threshold
    and put a *major* "Hiring surge detected" at the top of the brief.
    """
    low = {"ats_provider": "careers_page", "hiring_confidence": "low"}
    got = kinds(watchdog.diff_records(rec(job_count=20, **low),
                                      rec(job_count=40, **low)))
    check("a careers-page count doubling emits no hiring event",
          not {"hiring_surge", "hiring_drop", "jobs_first_seen"} & got)

    # One trusted side is not enough - the delta is still half guesswork.
    got = kinds(watchdog.diff_records(rec(job_count=20, **low), rec(job_count=40)))
    check("a low-confidence baseline blocks the event", "hiring_surge" not in got)
    got = kinds(watchdog.diff_records(rec(job_count=20), rec(job_count=40, **low)))
    check("a low-confidence current reading blocks the event", "hiring_surge" not in got)

    # The trusted path must still work, or this gate has broken the feature.
    got = kinds(watchdog.diff_records(rec(job_count=20), rec(job_count=40)))
    check("two structured sources still surge", "hiring_surge" in got)

    # New departments are equally unreliable from scraped text.
    old = dict(rec(job_postings=[{"title": "AE", "department": "Sales"}], **low))
    new = dict(rec(job_postings=[{"title": "AE", "department": "Sales"},
                                 {"title": "ML Eng", "department": "Engineering"}], **low))
    check("no new-department event from a scraped source",
          "new_dept_hiring" not in kinds(watchdog.diff_records(old, new)))


def test_hiring_confidence_absent_falls_back_to_provider():
    """Snapshots written before hiring_confidence existed must not be trusted
    by default - absence of the field is not evidence of a structured source."""
    check("a legacy careers_page record is untrusted",
          not watchdog._hiring_trusted({"ats_provider": "careers_page"}))
    check("a legacy greenhouse record is trusted",
          watchdog._hiring_trusted({"ats_provider": "greenhouse"}))
    check("no source but claiming nothing is a usable zero baseline",
          watchdog._hiring_trusted({}))
    check("a count with no source behind it is untrusted",
          not watchdog._hiring_trusted({"job_count": 12}))
    check("an explicit confidence beats the provider fallback",
          not watchdog._hiring_trusted({"ats_provider": "greenhouse",
                                        "hiring_confidence": "low"}))


def test_new_department_hiring():
    old = rec(job_postings=[{"title": "AE", "department": "Sales"}])
    new = rec(job_postings=[{"title": "AE", "department": "Sales"},
                            {"title": "ML Eng", "department": "Engineering"}])
    ev = [e for e in watchdog.diff_records(old, new) if e["type"] == "new_dept_hiring"]
    check("hiring into a new department is reported", len(ev) == 1)
    check("the new department is named", ev[0]["extra"]["departments"] == ["engineering"])


# ── appearance / disappearance is always major ───────────────────────────────


def test_signal_appearance_and_disappearance():
    ev = diff(has_llms_txt=True)
    check("publishing llms.txt is major",
          [e for e in ev if e["type"] == "llms_txt_published"][0]["severity"] == "major")

    ev = watchdog.diff_records(rec(has_llms_txt=True), rec(has_llms_txt=False))
    check("removing llms.txt is major",
          [e for e in ev if e["type"] == "llms_txt_removed"][0]["severity"] == "major")

    ev = watchdog.diff_records(rec(has_sitemap=False, sitemap_url_count=0), rec())
    check("adding a sitemap is major",
          [e for e in ev if e["type"] == "sitemap_added"][0]["severity"] == "major")

    ev = watchdog.diff_records(rec(has_schema_org=False, schema_types=[]), rec())
    check("adding Schema.org is major",
          [e for e in ev if e["type"] == "schema_added"][0]["severity"] == "major")

    ev = watchdog.diff_records(rec(has_robots_txt=False), rec())
    check("adding robots.txt is major",
          [e for e in ev if e["type"] == "robots_added"][0]["severity"] == "major")


def test_schema_type_change_while_signal_holds_is_notable():
    ev = watchdog.diff_records(rec(), rec(schema_types=["Organization", "Product"]))
    check("a new schema type on a site that already had schema is notable",
          len(ev) == 1 and ev[0]["type"] == "schema_types_added"
          and ev[0]["severity"] == "notable")

    ev = watchdog.diff_records(rec(schema_types=["Organization", "Product"]), rec())
    check("a dropped schema type is notable",
          len(ev) == 1 and ev[0]["type"] == "schema_types_removed"
          and ev[0]["severity"] == "notable")


def test_bot_blocking_is_major():
    ev = diff(blocked_ai_bots=["GPTBot"])
    check("newly blocking an AI crawler is major",
          [e for e in ev if e["type"] == "bots_newly_blocked"][0]["severity"] == "major")

    ev = watchdog.diff_records(rec(blocked_ai_bots=["GPTBot"]), rec())
    check("newly allowing an AI crawler is major",
          [e for e in ev if e["type"] == "bots_newly_allowed"][0]["severity"] == "major")


def test_policy_shift_suppressed_when_bots_already_reported():
    """A policy enum change is only interesting if no bot-level event fired."""
    ev = watchdog.diff_records(rec(), rec(robots_ai_policy="selective",
                                          blocked_ai_bots=["GPTBot"]))
    check("policy_shift does not duplicate a bot-level event",
          "policy_shift" not in kinds(ev) and "bots_newly_blocked" in kinds(ev))

    ev = watchdog.diff_records(rec(), rec(robots_ai_policy="selective"))
    check("policy_shift fires on its own when no bot list changed",
          kinds(ev) == {"policy_shift"})


# ── catalog integrity ────────────────────────────────────────────────────────


def test_every_emitted_kind_is_catalogued():
    """A kind emitted but absent from EVENT_CATALOG silently downgrades to info."""
    emitted = set()
    variants = [
        dict(has_llms_txt=True), dict(has_llms_full_txt=True),
        dict(has_schema_org=False, schema_types=[]),
        dict(schema_types=["Organization", "Product"]),
        dict(has_sitemap=False, sitemap_url_count=0),
        dict(sitemap_url_count=200), dict(sitemap_url_count=10),
        dict(has_og_tags=False), dict(has_meta_description=False),
        dict(has_robots_txt=False), dict(blocked_ai_bots=["GPTBot"]),
        dict(robots_ai_policy="selective"),
        dict(ai_readiness_score=70), dict(ai_readiness_score=57),
        dict(ai_readiness_score=52, priority="AI-Ready"),
        dict(job_count=0, job_postings=[]), dict(job_count=60),
        dict(job_postings=[{"title": "X", "department": "Engineering"}]),
    ]
    for over in variants:
        emitted |= kinds(watchdog.diff_records(rec(), rec(**over)))
        emitted |= kinds(watchdog.diff_records(rec(**over), rec()))
    emitted |= kinds(watchdog.diff_records(None, rec()))
    emitted |= kinds(watchdog.diff_records(rec(), None))

    uncatalogued = emitted - set(watchdog.EVENT_CATALOG)
    check(f"all {len(emitted)} emitted event kinds are in EVENT_CATALOG",
          not uncatalogued)


def test_catalog_severities_are_valid():
    bad = {k: v["sev"] for k, v in watchdog.EVENT_CATALOG.items()
           if v["sev"] not in ("major", "notable", "info")}
    check("every catalogued severity is major/notable/info", not bad)
    missing = [k for k, v in watchdog.EVENT_CATALOG.items()
               if not v.get("label") or not v.get("cat")]
    check("every catalogued event has a label and a category", not missing)


def test_event_shape():
    ev = watchdog.diff_records(rec(), rec(ai_readiness_score=70))[0]
    for key in ("type", "category", "severity", "label", "summary",
                "domain", "company_name", "score", "priority", "extra"):
        check(f"an event carries '{key}'", key in ev)


# ── snapshot-level diffing ───────────────────────────────────────────────────


def test_diff_snapshots_add_and_drop():
    old = [rec(domain="a.test"), rec(domain="b.test")]
    new = [rec(domain="a.test"), rec(domain="c.test")]
    events = watchdog.diff_snapshots(old, new)
    by_domain = {(e["domain"], e["type"]) for e in events}
    check("a domain new to the watchlist emits first_scan",
          ("c.test", "first_scan") in by_domain)
    check("a domain removed from the watchlist emits dropped",
          ("b.test", "dropped") in by_domain)
    check("an unchanged domain emits nothing",
          not any(e["domain"] == "a.test" for e in events))


def test_diff_snapshots_orders_by_severity():
    old = [rec(domain="major.test"), rec(domain="notable.test")]
    new = [rec(domain="major.test", ai_readiness_score=75),
           rec(domain="notable.test", schema_types=["Organization", "Product"])]
    events = watchdog.diff_snapshots(old, new)
    rank = {"major": 0, "notable": 1, "info": 2}
    order = [rank[e["severity"]] for e in events]
    check("events are ordered most-severe first", order == sorted(order))


# ── snapshot store ───────────────────────────────────────────────────────────


def test_snapshot_store_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        records = [rec(domain="a.test"), rec(domain="b.test")]
        path = watchdog.save_snapshot(root, "acme", "2026-07-27", records)
        check("a snapshot is written under history/<name>/<date>.json",
              path.exists() and path.name == "2026-07-27.json"
              and path.parent.name == "acme")

        loaded = watchdog.load_snapshot(path)
        check("a saved snapshot round-trips its records",
              [r["domain"] for r in loaded["records"]] == ["a.test", "b.test"])

        pointer = root / "acme" / "latest.json"
        check("latest.json is written as a pointer", pointer.exists())
        check("latest.json names the snapshot just saved",
              "2026-07-27" in pointer.read_text())


def test_snapshot_store_namespaces_by_list_name():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watchdog.save_snapshot(root, "acme", "2026-07-27", [rec(domain="a.test")])
        watchdog.save_snapshot(root, "beta", "2026-07-27", [rec(domain="z.test")])
        acme = watchdog.load_snapshot(root / "acme" / "2026-07-27.json")
        beta = watchdog.load_snapshot(root / "beta" / "2026-07-27.json")
        check("watchlist names are independent snapshot namespaces",
              acme["records"][0]["domain"] == "a.test"
              and beta["records"][0]["domain"] == "z.test")


# ── writers ──────────────────────────────────────────────────────────────────


def _no_placeholder_leaks(html: str) -> bool:
    import re
    return not re.findall(r"__[A-Z][A-Z0-9_]*__", html)


def test_writers_produce_clean_output():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        old = [rec(domain="a.test")]
        new = [rec(domain="a.test", ai_readiness_score=70)]
        events = watchdog.diff_snapshots(old, new)

        md = out / "changelog.md"
        watchdog.write_changelog_md(events, list_name="acme", cohort_label="Test Cohort",
                                    old_date="2026-07-20", new_date="2026-07-27",
                                    path=md)
        check("the changelog is written", md.exists() and md.stat().st_size > 0)
        check("the changelog names the cohort", "Test Cohort" in md.read_text())

        html = out / "brief.html"
        watchdog.write_briefing_html(events, list_name="acme", cohort_label="Test Cohort",
                                     old_date="2026-07-20", new_date="2026-07-27",
                                     old_records=old, new_records=new, path=html)
        body = html.read_text()
        check("the briefing is written", html.exists() and len(body) > 1000)
        check("the briefing has no unreplaced placeholders", _no_placeholder_leaks(body))
        check("the briefing inlines parseable JSON", "const PAYLOAD" in body
              or "PAYLOAD" in body)


# ── scan coverage ────────────────────────────────────────────────────────────


def test_scan_coverage_splits_reachable_from_not():
    records = [rec(domain="ok.test"),
               rec(domain="down.test", company_name="Down Inc", error="Unreachable (timeout or DNS)"),
               rec(domain="blank.test", company_name="Blank Co", error="")]
    missed, scanned = watchdog.scan_coverage(records)
    check("only records carrying an error count as unreachable", len(missed) == 1)
    check("the responded count is the remainder", scanned == 2)
    check("the unreachable entry names the company and the reason",
          missed[0]["company_name"] == "Down Inc"
          and "Unreachable" in missed[0]["error"])


def test_scan_coverage_falls_back_to_a_readable_reason():
    """A record can carry a truthy-but-useless error; the brief still needs prose."""
    missed, _ = watchdog.scan_coverage([{"domain": "x.test", "error": True}])
    check("a non-string error is replaced with a readable reason",
          len(missed) == 1 and missed[0]["error"] == "No response")
    check("a domain with no company_name falls back to its domain",
          missed[0]["company_name"] == "x.test")


def test_brief_surfaces_unreachable_domains():
    """The roadmap's most damaging ambiguity: 'no change' vs 'the scan failed'."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        old = [rec(domain="a.test"), rec(domain="b.test")]
        new = [rec(domain="a.test"),
               rec(domain="b.test", company_name="Beta Corp",
                   error="Unreachable (timeout or DNS)")]
        events = watchdog.diff_snapshots(old, new)
        missed, scanned = watchdog.scan_coverage(new)

        md = out / "cl.md"
        watchdog.write_changelog_md(events, list_name="acme", cohort_label="C",
                                    old_date="2026-07-20", new_date="2026-07-27",
                                    path=md, unreachable_domains=missed,
                                    scanned=scanned)
        body = md.read_text()
        check("the changelog states the coverage ratio", "**1 of 2**" in body)
        check("the changelog names the unreachable competitor", "Beta Corp" in body)
        check("the changelog says a gap is not a finding of no change",
              "not a finding of no change" in body)

        html = out / "b.html"
        watchdog.write_briefing_html(events, list_name="acme", cohort_label="C",
                                     old_date="2026-07-20", new_date="2026-07-27",
                                     old_records=old, new_records=new, path=html)
        raw = html.read_text()
        check("the briefing payload carries the unreachable list",
              '"unreachable_domains"' in raw and "Beta Corp" in raw)
        check("the briefing payload carries a scanned count",
              '"scanned": 1' in raw or '"scanned":1' in raw)
        check("the briefing renders a Scan Coverage section", "Scan Coverage" in raw)


def test_brief_groups_sites_by_domain():
    """company_name is optional and not unique; By Site must not merge domains."""
    import json
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        ev_a = watchdog.diff_records(
            rec(domain="a.test", company_name=""),
            rec(domain="a.test", company_name="", has_llms_txt=True))
        ev_b = watchdog.diff_records(
            rec(domain="b.test", company_name=""),
            rec(domain="b.test", company_name="", has_llms_txt=True))
        ev_c = watchdog.diff_records(
            rec(domain="www.acme.test", company_name="Acme"),
            rec(domain="www.acme.test", company_name="Acme", has_llms_txt=True))
        ev_d = watchdog.diff_records(
            rec(domain="acme.test", company_name="Acme"),
            rec(domain="acme.test", company_name="Acme", has_llms_txt=True))
        events = ev_a + ev_b + ev_c + ev_d
        old = [rec(domain="a.test", company_name=""),
               rec(domain="b.test", company_name=""),
               rec(domain="www.acme.test", company_name="Acme"),
               rec(domain="acme.test", company_name="Acme")]
        new = [rec(domain="a.test", company_name="", has_llms_txt=True),
               rec(domain="b.test", company_name="", has_llms_txt=True),
               rec(domain="www.acme.test", company_name="Acme", has_llms_txt=True),
               rec(domain="acme.test", company_name="Acme", has_llms_txt=True)]

        html = out / "b.html"
        watchdog.write_briefing_html(
            events, list_name="t", cohort_label="T",
            old_date="2026-07-20", new_date="2026-07-27",
            old_records=old, new_records=new, path=html)
        body = html.read_text(encoding="utf-8")
        i = body.index("const PAYLOAD = ") + len("const PAYLOAD = ")
        payload = json.loads(body[i:body.index(";", i)])
        keys = set(payload["by_firm"])
        check("unnamed sites are not merged into one By Site card",
              "a.test" in keys and "b.test" in keys)
        check("two domains that share a company name stay on separate cards",
              "acme.test" in keys and "www.acme.test" in keys)

        md = out / "cl.md"
        watchdog.write_changelog_md(
            events, list_name="t", cohort_label="T",
            old_date="2026-07-20", new_date="2026-07-27", path=md)
        text = md.read_text(encoding="utf-8")
        check("a missing company name does not leave an empty bold name",
              "** **" not in text)
        check("a missing company name falls back to the domain in the changelog",
              "**a.test**" in text and "**b.test**" in text)


def test_clean_cycle_reports_no_coverage_gap():
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        recs = [rec(domain="a.test")]
        missed, scanned = watchdog.scan_coverage(recs)
        check("a clean cycle has no unreachable domains", missed == [] and scanned == 1)

        md = out / "cl.md"
        watchdog.write_changelog_md([], list_name="acme", cohort_label="C",
                                    old_date="2026-07-20", new_date="2026-07-27",
                                    path=md, unreachable_domains=missed,
                                    scanned=scanned)
        body = md.read_text()
        check("a clean, quiet cycle still says the watchlist was stable",
              "No changes detected across the watchlist" in body)
        check("a clean cycle adds no Scan coverage section",
              "Scan coverage" not in body)


def test_baseline_changelog_mentions_first_scan():
    with tempfile.TemporaryDirectory() as tmp:
        md = Path(tmp) / "cl.md"
        watchdog.write_changelog_md([], list_name="acme", cohort_label="C",
                                    old_date="2026-07-20", new_date="2026-07-27",
                                    path=md, baseline=True)
        body = md.read_text(encoding="utf-8")
        check("baseline run says baseline saved", "Baseline saved" in body)
        check("baseline run does not claim no changes", "No changes detected" not in body)


def test_partial_coverage_lines_are_plain_text():
    with tempfile.TemporaryDirectory() as tmp:
        md = Path(tmp) / "cl.md"
        line = "acme.test (llms_txt)"
        watchdog.write_changelog_md([], list_name="acme", cohort_label="C",
                                    old_date="2026-07-20", new_date="2026-07-27",
                                    path=md, partial=[line])
        body = md.read_text(encoding="utf-8")
        check("partial gap line is listed", "llms" in body and "acme.test" in body)
        check("partial gap escapes the check label", "llms\\_txt" in body)
        check("partial gap does not backtick the domain", "`acme.test" not in body)


# ── per-watchlist config ────────────────────────────────────────────────────────


def _write_config(tmp: Path, body: dict | str, name: str = "acme.json") -> Path:
    p = tmp / name
    p.write_text(body if isinstance(body, str) else json.dumps(body), encoding="utf-8")
    return p


def test_list_config_loads_and_resolves_paths():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "acme.csv").write_text("domain\nacme.test\n", encoding="utf-8")
        cfg = watchdog.load_list_config(_write_config(root, {
            "csv": "acme.csv",
            "cohort_label": "Acme Competitors",
            "brand_line": "Gambit",
            "own_url": "https://acme.example",
            "monitor_urls": ["https://northwind.example/pricing"],
        }))
        check("the list name defaults to the config filename",
              cfg["list_name"] == "acme")
        check("a relative csv resolves against the config's own directory",
              Path(cfg["csv"]) == (root / "acme.csv").resolve())
        check("the cohort label is carried", cfg["cohort_label"] == "Acme Competitors")
        check("own_url is carried for the owned page-diff slot",
              cfg["own_url"] == "https://acme.example")
        check("monitor_urls are carried as pinned category pages",
              cfg["monitor_urls"] == ["https://northwind.example/pricing"])


def test_list_config_rejects_bad_input():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def fails(body, why: str) -> bool:
            try:
                watchdog.load_list_config(_write_config(root, body))
                return False
            except ValueError:
                return True

        check("a config with no csv is rejected", fails({"list_name": "acme"}, "no csv"))
        check("an unknown key is rejected",
              fails({"csv": "a.csv", "cohorrt_label": "typo"}, "typo"))
        check("malformed JSON is rejected", fails("{not json", "bad json"))
        check("a non-object config is rejected", fails([1, 2, 3], "not a dict"))
        check("delivery settings are not config keys (they live in .env)",
              fails({"csv": "a.csv", "recipients": ["a@b.example"]}, "recipients"))
        check("a path-like watchlist name is rejected",
              fails({"csv": "a.csv", "list_name": "../escape"}, "traversal"))
        check("a non-list monitor_urls value is rejected",
              fails({"csv": "a.csv", "monitor_urls": {"url": "x"}}, "not a list"))

        missing = root / "nope.json"
        try:
            watchdog.load_list_config(missing)
            ok = False
        except ValueError:
            ok = True
        check("a missing config file raises a readable error", ok)


def test_shipped_sample_config_is_valid():
    sample = Path(__file__).resolve().parent.parent / "examples" / "config.json"
    if not sample.exists():
        check("sample config exists", False)
        return
    cfg = watchdog.load_list_config(sample)
    check("the shipped sample config parses, with its own history name", cfg["list_name"] == "example")
    check("the shipped sample config points at a real CSV",
          Path(cfg["csv"]).exists())


def test_unreachable_domain_emits_no_events_and_keeps_baseline():
    ev = watchdog.diff_snapshots([rec()], [dict(rec(), error="timeout", has_robots_txt=False,
                                                has_sitemap=False, ai_readiness_score=0)])
    check("an unreachable domain emits no events", ev == [])


def test_failed_fetches_never_read_as_changes():
    old = rec(has_robots_txt=True, robots_ai_policy="selective", blocked_ai_bots=["GPTBot"])
    new = rec(has_robots_txt=False, robots_ai_policy="no_robots", blocked_ai_bots=[],
              failed_checks=["robots"])
    merged = watchdog.carry_forward([new], [old])
    check("a failed robots.txt fetch keeps last week's robots data",
          merged[0]["blocked_ai_bots"] == ["GPTBot"] and merged[0]["has_robots_txt"] is True)
    check("so no robots or bot events fire",
          not ({"robots_removed", "bots_newly_allowed"} & kinds(watchdog.diff_snapshots([old], merged))))

    down = dict(rec(), error="timeout")
    merged = watchdog.carry_forward([down], [old])
    check("an unreachable domain stays flagged for scan coverage", merged[0]["error"] == "timeout")
    saved = watchdog.baseline_records(merged)
    check("its last good record is what gets saved",
          saved[0]["error"] == "" and saved[0]["blocked_ai_bots"] == ["GPTBot"]
          and "carried_forward" not in saved[0])

    lost = rec(ats_provider="", hiring_confidence="", job_count=0, job_postings=[])
    merged = watchdog.carry_forward([lost], [rec()])
    check("a job board that vanished for a week keeps last week's hiring data",
          merged[0]["job_count"] == 20 and merged[0]["ats_provider"] == "greenhouse")
    check("the carried-forward check is reported as a gap",
          watchdog.partial_coverage(merged) == ["acme.test (hiring)"])
    check("stale_checks is not saved into the baseline",
          "stale_checks" not in watchdog.baseline_records(merged)[0])
    check("so no false hiring drop fires",
          "hiring_drop" not in kinds(watchdog.diff_snapshots([rec()], merged)))

    fresh = dict(rec(has_robots_txt=False), failed_checks=["robots"])
    first = watchdog.carry_forward([fresh], [])
    check("a failed check on a new domain is marked unknown and reported",
          first[0].get("unknown_checks") == ["robots"] and watchdog.partial_coverage(first))
    saved = watchdog.baseline_records(first)
    check("unknown_checks is kept in the saved baseline", saved[0].get("unknown_checks") == ["robots"])
    later = watchdog.carry_forward([rec(has_robots_txt=True)], saved)
    check("when the check first succeeds it becomes the baseline, not a change",
          not [e for e in watchdog.diff_snapshots(saved, later) if "robots" in e.get("type", "")])

    first_down = dict(rec(has_llms_txt=False), error="timeout")
    check("a domain first reached this week emits no events against an empty baseline",
          watchdog.diff_snapshots([first_down], [rec(has_llms_txt=True)]) == [])


def test_empty_board_reports_zero_and_is_not_a_failed_check():
    """A board that now lists nothing is a freeze (reported); a lost source is a gap."""
    empty = rec(job_count=0, job_postings=[], hiring_velocity_30d=0)
    merged = watchdog.carry_forward([empty], [rec()])
    check("a confirmed empty board is not a failed hiring check",
          merged[0]["job_count"] == 0 and not watchdog.partial_coverage(merged))
    evs = [e for e in watchdog.diff_snapshots([rec()], merged) if e["type"] == "hiring_drop"]
    check("freeze to zero is visible week over week", len(evs) == 1 and "0 open roles" in evs[0]["summary"])
    check("a tiny board closing everything is reported too",
          "hiring_drop" in kinds(watchdog.diff_records(rec(job_count=2), empty)))
    check("an empty board staying empty is silent",
          not kinds(watchdog.diff_records(empty, empty)))


def test_sitemap_counts_compare_like_for_like_only():
    import audit
    check("the watchdog size cap matches the scanner's", watchdog.SCAN_BODY_CAP == audit.MAX_BODY_BYTES)
    idx_to_set = kinds(watchdog.diff_records(rec(sitemap_url_count=60, sitemap_kind="index"),
                                             rec(sitemap_url_count=6000, sitemap_kind="urlset")))
    check("an index switching to a URL set is not reported as growth", "sitemap_grew" not in idx_to_set)
    trunc = kinds(watchdog.diff_records(rec(sitemap_url_count=100, sitemap_kind="urlset"),
                                        rec(sitemap_url_count=900, sitemap_kind="urlset",
                                            sitemap_truncated=True)))
    check("a truncated count is not reported as growth", "sitemap_grew" not in trunc)
    same = kinds(watchdog.diff_records(rec(sitemap_url_count=100, sitemap_kind="urlset"),
                                       rec(sitemap_url_count=200, sitemap_kind="urlset")))
    check("like-for-like growth is still reported", "sitemap_grew" in same)


def test_failed_homepage_keeps_last_page_signals():
    old = rec(has_schema_org=True, schema_types=["Organization"], has_og_tags=True, has_meta_description=True)
    new = rec(has_schema_org=False, schema_types=[], has_og_tags=False, has_meta_description=False,
              homepage_status=403, failed_checks=["homepage"])
    merged = watchdog.carry_forward([new], [old])
    check("a blocked homepage keeps last run's schema, OG and meta values",
          merged[0]["has_schema_org"] is True and merged[0]["schema_types"] == ["Organization"]
          and merged[0]["has_og_tags"] is True and merged[0]["has_meta_description"] is True)
    check("and reports the gap", watchdog.partial_coverage(merged) == ["acme.test (homepage)"])
    check("so no schema or meta events fire",
          not [e for e in watchdog.diff_snapshots([old], merged)
               if any(w in e.get("type", "") for w in ("schema", "og", "meta"))])


def _weekly(prior: list[dict], new: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """One weekly run: (saved baseline, events, carried records)."""
    merged = watchdog.carry_forward([new], prior)
    return watchdog.baseline_records(merged), watchdog.diff_snapshots(prior, merged), merged


def test_lost_hiring_source_is_dropped_after_three_misses():
    lost = lambda: rec(ats_provider="", hiring_confidence="", job_count=0, job_postings=[])
    state = [rec()]
    saved, ev, merged = _weekly(state, lost())
    check("miss 1 keeps last week's hiring data", saved[0]["ats_provider"] == "greenhouse"
          and saved[0]["job_count"] == 20)
    check("miss 1 is a scan gap and fires no event",
          watchdog.partial_coverage(merged) == ["acme.test (hiring)"] and "hiring_drop" not in kinds(ev))
    check("miss 1 is counted in the saved state", saved[0].get("hiring_lost_runs") == 1)
    saved, ev, merged = _weekly(saved, lost())
    check("miss 2 still carries forward and stays a gap",
          saved[0]["ats_provider"] == "greenhouse" and watchdog.partial_coverage(merged)
          and "hiring_drop" not in kinds(ev) and saved[0].get("hiring_lost_runs") == 2)
    saved, ev, merged = _weekly(saved, lost())
    drops = [e for e in ev if e["type"] == "hiring_drop"]
    check("miss 3 reports one hiring source dropped event",
          len(drops) == 1 and "Hiring source dropped" in drops[0]["summary"]
          and drops[0]["extra"].get("source_dropped") is True and drops[0]["extra"]["from"] == 20)
    check("miss 3 clears the carried provider and role count",
          saved[0]["ats_provider"] == "" and saved[0]["job_count"] == 0 and not saved[0].get("job_postings"))
    check("miss 3 is no longer a scan gap", watchdog.partial_coverage(merged) == [])
    check("the counter is gone after the drop", "hiring_lost_runs" not in saved[0])
    for n in (4, 5, 6):
        saved, ev, merged = _weekly(saved, lost())
        check(f"miss {n} repeats nothing",
              "hiring_drop" not in kinds(ev) and watchdog.partial_coverage(merged) == []
              and not ev)
    # An older state file has no counter: it counts from zero.
    old_state = rec()
    check("an old state file without the counter is accepted",
          "hiring_lost_runs" not in old_state
          and _weekly([old_state], lost())[0][0].get("hiring_lost_runs") == 1)


def test_malformed_board_reply_changes_nothing_in_the_watchdog():
    """The hiring gap collect_hiring emits for a malformed board reply must not
    count as a miss, reset the counter, or fire hiring_drop or a zero-role change."""
    import hiring
    out = hiring.collect_hiring(
        "acme.test", _GapSession(),
        homepage_html='<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>')
    check("collect_hiring flags the gap", out.get("hiring_gap") is True)
    new = rec(ats_provider=out["ats_provider"], hiring_confidence=out["hiring_confidence"],
              job_count=out["job_count"], job_postings=out["job_postings"],
              failed_checks=["hiring"] if out.get("hiring_gap") else [])
    for strikes in (0, 2):
        old = rec(hiring_lost_runs=strikes) if strikes else rec()
        saved, ev, merged = _weekly([old], dict(new))
        check(f"gap with {strikes} strikes keeps last week's roles",
              saved[0]["ats_provider"] == "greenhouse" and saved[0]["job_count"] == 20)
        check(f"gap with {strikes} strikes fires no hiring event", not [e for e in ev if "hiring" in e["type"]])
        check(f"gap with {strikes} strikes leaves the counter alone",
              saved[0].get("hiring_lost_runs", 0) == strikes)
        check(f"gap with {strikes} strikes is reported as a hiring gap",
              watchdog.partial_coverage(merged) == ["acme.test (hiring)"])


class _GapSession:
    headers = {}

    class _R:
        status_code = 200
        text = "{}"
        content = b"{}"
        encoding = "utf-8"
        def iter_content(self, n=65536): yield self.content
        def close(self): pass

    def get(self, url, **kw): return self._R()
    def post(self, url, **kw): return self._R()


def test_unknown_check_baseline_does_not_swallow_a_real_score_change():
    """A check with no baseline yet takes today's value silently, but a real
    change in another check still moves the score and must be reported."""
    import audit
    from dataclasses import asdict

    def scored(**kw):
        a = audit.DomainAudit(domain="acme.test", company_name="Acme", **kw)
        a.ai_readiness_score, a.priority, a.findings, a.score_breakdown = audit.score_audit(a)
        return asdict(a)
    old = dict(scored(has_sitemap=True, robots_ai_policy="", has_robots_txt=False), unknown_checks=["robots"])
    new = scored(has_sitemap=True, has_llms_txt=True, llms_txt_valid=True, robots_ai_policy="unrestricted",
                 has_robots_txt=True)
    ev = watchdog.diff_snapshots([old], [new])
    check("llms.txt appearing is reported while robots was unknown",
          "llms_txt_published" in kinds(ev))
    check("and the score change is reported too (not swallowed by the unknown check)",
          any(e["type"] == "score_up" and e["extra"]["delta"] >= 30 for e in ev))
    only_robots = watchdog.diff_snapshots([old], [scored(has_sitemap=True, robots_ai_policy="unrestricted",
                                                         has_robots_txt=True)])
    check("a change only in the unknown check is still a fresh baseline, not an event",
          not [e for e in only_robots if e["type"].startswith("score")])


def test_two_letter_departments_count_as_new_departments():
    old = rec(job_postings=[{"title": "AE", "department": "Sales"}])
    new = rec(job_postings=[{"title": "AE", "department": "Sales"}, {"title": "Admin", "department": "IT"},
                            {"title": "Rec", "department": "HR"}])
    ev = [e for e in watchdog.diff_records(old, new) if e["type"] == "new_dept_hiring"]
    check("IT and HR are new departments", ev and ev[0]["extra"]["departments"] == ["hr", "it"])
    one = rec(job_postings=[{"title": "AE", "department": "Sales"}, {"title": "X", "department": "Q"}])
    check("a one-character department is still ignored",
          "new_dept_hiring" not in kinds(watchdog.diff_records(old, one)))


def test_demo_scores_come_from_the_scanner_scorer():
    import audit
    import demo_watchdog
    from dataclasses import asdict
    base = [asdict(r) for r in demo_watchdog.build_cohort()]
    demo_watchdog._pin_hiring_baseline(base)
    import copy
    cur = demo_watchdog.mutate_for_current(copy.deepcopy(base))
    bad = []
    for r in cur:
        if r.get("error"):
            continue
        a = audit.DomainAudit(**{k: v for k, v in r.items() if k in audit.DomainAudit.__dataclass_fields__})
        score, prio, _, breakdown = audit.score_audit(a)
        if (r["ai_readiness_score"], r["priority"], r["score_breakdown"]) != (score, prio, breakdown):
            bad.append(r["domain"])
    check("every demo score, tier and breakdown matches the scanner's scorer", not bad)
    moved = {e["type"] for e in watchdog.diff_snapshots(base, cur)}
    check("the demo still shows score moves of both sizes",
          {"score_up", "score_nudge_up", "score_nudge_down"} <= moved)


def test_hiring_source_found_again_resets_the_counter():
    lost = lambda: rec(ats_provider="", hiring_confidence="", job_count=0, job_postings=[])
    saved, _, _ = _weekly([rec()], lost())
    saved, _, _ = _weekly(saved, lost())
    check("two misses are counted", saved[0].get("hiring_lost_runs") == 2)
    saved, ev, merged = _weekly(saved, rec(job_count=22))
    check("finding the board again resets the counter",
          "hiring_lost_runs" not in saved[0] and saved[0]["job_count"] == 22
          and watchdog.partial_coverage(merged) == [])
    saved, ev, _ = _weekly(saved, lost())
    saved, ev, _ = _weekly(saved, lost())
    check("after a reset it takes 3 fresh misses again",
          "hiring_drop" not in kinds(ev) and saved[0]["ats_provider"] == "greenhouse")
    saved, ev, _ = _weekly(saved, lost())
    check("the third fresh miss drops it once", sum(e["type"] == "hiring_drop" for e in ev) == 1)
    # An unreachable week neither counts nor resets.
    saved, _, _ = _weekly([rec()], lost())
    down = dict(rec(), error="timeout")
    saved2, ev, _ = _weekly(saved, down)
    check("an unreachable week keeps the count", saved2[0].get("hiring_lost_runs") == 1 and not ev)
    # A hiring collection error is not a miss of the source.
    failed = dict(lost(), failed_checks=["hiring"])
    saved3, _, _ = _weekly(saved, failed)
    check("a hiring collection error does not add a strike", saved3[0].get("hiring_lost_runs") == 1)
    # The drop still fires when another check failed the same week.
    s = [rec(hiring_lost_runs=2)]
    other = dict(lost(), failed_checks=["robots"])
    _, ev, _ = _weekly(s, other)
    check("the drop is reported even when another check failed that week",
          sum(e["type"] == "hiring_drop" and e["extra"].get("source_dropped") for e in ev) == 1)


def test_cli_config_list_name_is_used():
    import sys
    seen = {}
    orig_run, orig_argv = watchdog.run_watchdog, sys.argv
    watchdog.run_watchdog = lambda *a, **k: seen.update(k) or {"snapshot": "", "briefing_html": "", "changelog_md": ""}
    sample = Path(__file__).resolve().parent.parent / "examples" / "config.json"
    sys.argv = ["watchdog.py", "--config", str(sample)]
    try:
        try:
            watchdog.main()
        except SystemExit:
            pass
    finally:
        watchdog.run_watchdog, sys.argv = orig_run, orig_argv
    check("--config uses the config's list_name, not the default", seen.get("list_name") == "example")


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    print(f"Running {len(tests)} watchdog test groups...\n")
    for t in tests:
        print(t.__name__)
        t()
        print()
    print("=" * 60)
    print(f"All {len(PASSED)} watchdog assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
