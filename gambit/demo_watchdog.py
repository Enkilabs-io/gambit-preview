#!/usr/bin/env python3
"""
Demo the watchdog end-to-end without a live crawl.

Builds two synthetic snapshots (a "last week" baseline + a "this week" current
state with a set of plausible diffs injected), runs the differ, then writes:

  data/output/demo_watchdog/history/demo/<old>.json
  data/output/demo_watchdog/history/demo/<new>.json
  data/output/demo_watchdog/history/demo/events/<new>.json
  data/output/demo_watchdog/watchdog_demo_<new>.md
  data/output/demo_watchdog/watchdog_demo_<new>.html      # weekly briefing
  data/output/demo_watchdog/dashboard_with_history.html         # main dashboard +
                                                           # Changes tab populated

Run:
    make demo   (or: python3 gambit/digest.py demo)
"""
from __future__ import annotations

import copy
import datetime
import os
import random
from dataclasses import asdict
from pathlib import Path

# Reuse the demo dataset builder from demo_generate (synthesizes plausible audits)
import sys
HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

import clock  # noqa: E402
from demo_generate import AI_BOTS, FIRMS, synthesize  # noqa: E402
from audit import DomainAudit, enrich_audit, score_audit, write_html  # noqa: E402
import watchdog  # noqa: E402
from watchdog import (  # noqa: E402
    diff_snapshots,
    save_snapshot,
    save_events,
    scan_coverage,
    write_changelog_md,
    write_briefing_html,
)

LIST_NAME = "demo"
COHORT = "Fictional demo cohort (mixed industries)"
BRAND  = "DEMO · Gambit · AI readiness watch"


# ---------------------------------------------------------------------------
# Build the baseline cohort (deterministic seed for reproducibility)
# ---------------------------------------------------------------------------
def build_cohort() -> list:
    random.seed(7)
    results = [synthesize(d, c, p) for d, c, p in FIRMS]
    return results


# ---------------------------------------------------------------------------
# Inject a curated set of plausible week-over-week diffs into NEW snapshot
# ---------------------------------------------------------------------------
def mutate_for_current(records: list[dict]) -> list[dict]:
    """Apply plausible competitor moves to the cohort. Each mutation is
    deliberate so the demo briefing showcases the full event taxonomy."""
    by = {r["domain"]: r for r in records}

    # 1. harborvale.example publishes llms.txt (major)
    if "harborvale.example" in by:
        r = by["harborvale.example"]
        r["has_llms_txt"] = True
        r["llms_txt_size"] = 4280
        r["llms_txt_starter"] = "# Harbor Vale Software\n# AI-friendly index\n"

    # 2. alderbooth.example adds Schema.org (major)
    if "alderbooth.example" in by:
        r = by["alderbooth.example"]
        r["has_schema_org"] = True
        r["schema_types"] = ["LocalBusiness", "Organization"]

    # 3. Tidewater Lowell Capital unblocks AI bots (major)
    if "tidewaterlowell.example" in by:
        r = by["tidewaterlowell.example"]
        prev_blocked = list(r.get("blocked_ai_bots", []))
        # Unblock GPTBot and ClaudeBot specifically
        r["blocked_ai_bots"] = [b for b in prev_blocked
                                if b not in ("GPTBot", "ClaudeBot")]
        r["robots_ai_policy"] = "selective" if r["blocked_ai_bots"] else "unrestricted"
        r["allowed_ai_bots"] = [b for b in AI_BOTS if b not in r["blocked_ai_bots"]]

    # 4. Silverline Price Energy blocks ALL AI bots (major - opposite direction)
    if "silverlineprice.example" in by:
        r = by["silverlineprice.example"]
        r["blocked_ai_bots"] = sorted(set(list(r.get("blocked_ai_bots", []))
                                          + ["GPTBot", "ClaudeBot", "Google-Extended",
                                             "PerplexityBot", "CCBot", "anthropic-ai"]))
        r["robots_ai_policy"] = "blocks_all_ai"
        r["allowed_ai_bots"] = [b for b in AI_BOTS if b not in r["blocked_ai_bots"]]

    # 5. beaconhart.example grows sitemap by 35% (notable)
    if "beaconhart.example" in by:
        r = by["beaconhart.example"]
        old = r.get("sitemap_url_count", 0) or 100
        r["sitemap_url_count"] = int(old * 1.35) + 1
        r["has_sitemap"] = True

    # 6. Ashford Vale Software adds meta description + OG (notable)
    if "ashfordvale.example" in by:
        r = by["ashfordvale.example"]
        r["has_meta_description"] = True
        r["has_og_tags"] = True

    # 7. Vantage Hayes Studios publishes llms-full.txt on top of existing llms.txt (notable)
    if "vantagehayes.example" in by:
        r = by["vantagehayes.example"]
        # Make sure llms.txt is on first
        r["has_llms_txt"] = True
        r["llms_txt_size"] = r.get("llms_txt_size") or 2800
        r["has_llms_full_txt"] = True
        r["llms_full_txt_size"] = 18420

    # 8. Juniper Cross Outfitters adds new schema types (notable)
    if "junipercross.example" in by:
        r = by["junipercross.example"]
        if r.get("has_schema_org"):
            existing = list(r.get("schema_types", []))
            for t in ["BreadcrumbList", "FAQPage"]:
                if t not in existing:
                    existing.append(t)
            r["schema_types"] = existing
        else:
            r["has_schema_org"] = True
            r["schema_types"] = ["Organization"]

    # 9. Meridian Moss Labs opens its last blocked AI bots (a real +5 move from
    #    "selective" to "unrestricted"; notable)
    if "meridianmoss.example" in by:
        r = by["meridianmoss.example"]
        r["blocked_ai_bots"] = []
        r["robots_ai_policy"] = "unrestricted"
        r["allowed_ai_bots"] = list(AI_BOTS)

    # 10. Larch Pierce Studios loses a basic tag (a real -5 signal; notable)
    if "larchpierce.example" in by:
        r = by["larchpierce.example"]
        for f in ("has_og_tags", "has_meta_description"):
            if r.get(f):
                r[f] = False
                break

    # 11. Granite Shaw Capital hiring surge + hiring in a new department (major + notable).
    #     Baseline pinned in _pin_hiring_baseline; here we push roles way up.
    if "graniteshaw.example" in by:
        r = by["graniteshaw.example"]
        r["ats_provider"] = "greenhouse"
        r["job_postings"] = _hiring_postings(
            [("Engineering", 5), ("Sales", 4), ("Security", 6)], recent=True)
        r["job_count"] = len(r["job_postings"])  # 15, up from 6 → surge; "Security" is new
        r["hiring_velocity_30d"] = len(r["job_postings"])

    # 12. Pinecrest Blake Logistics significant role reduction (major) - a hiring freeze signal.
    if "pinecrestblake.example" in by:
        r = by["pinecrestblake.example"]
        r["ats_provider"] = "lever"
        r["job_postings"] = _hiring_postings([("Sales", 2)], recent=False)
        r["job_count"] = len(r["job_postings"])  # 2, down from 12 → drop
        r["hiring_velocity_30d"] = 0

    # 13. Yardley Wells Supply job listings first become visible (notable).
    if "yardleywells.example" in by:
        r = by["yardleywells.example"]
        r["ats_provider"] = "ashby"
        r["job_postings"] = _hiring_postings([("Operations", 4)], recent=True)
        r["job_count"] = len(r["job_postings"])  # first time > 0
        r["hiring_velocity_30d"] = len(r["job_postings"])

    # 14. One domain fails to respond this cycle (scan-coverage path). It emits
    # no events, so the brief has to say so explicitly - otherwise the reader
    # cannot tell it apart from a competitor who genuinely did nothing.
    unreachable = next((d for d in by if d not in (
        "harborvale.example", "yardleywells.example", "alderbooth.example", "beaconhart.example")), None)
    if unreachable:
        by[unreachable]["error"] = "Unreachable (timeout or DNS)"

    # Every score, tier, finding and breakdown comes from the scanner's own
    # scorer, so the demo can never disagree with the documented rubric.
    for r in records:
        if r.get("error"):
            continue
        a = DomainAudit(**{k: v for k, v in r.items() if k in DomainAudit.__dataclass_fields__})
        a.ai_readiness_score, a.priority, a.findings, a.score_breakdown = score_audit(a)
        enrich_audit(a)
        r.update(asdict(a))
    return records


def _hiring_postings(dept_counts: list, recent: bool) -> list[dict]:
    """Build a deterministic list of postings for the hiring demo. `recent`
    dates them inside the 30-day window; otherwise well outside it."""
    posts: list[dict] = []
    for dept, n in dept_counts:
        for i in range(n):
            days = (2 + i * 3) if recent else (75 + i * 5)
            posts.append({
                "title": f"{dept} Specialist",
                "department": dept,
                "location": "New York, NY",
                "posted_at": (datetime.date.fromisoformat(clock.today_iso()) - datetime.timedelta(days=days)).isoformat(),
            })
    return posts


def _pin_hiring_baseline(records: list[dict]) -> None:
    """Pin deterministic BASELINE hiring counts for the hiring-demo firms so the
    week-over-week deltas (surge / drop / first-seen) are guaranteed, regardless
    of the random hiring injected by synthesize()."""
    by = {r["domain"]: r for r in records}
    if "graniteshaw.example" in by:  # 6 baseline roles, no Security dept yet
        by["graniteshaw.example"]["ats_provider"] = "greenhouse"
        by["graniteshaw.example"]["job_postings"] = _hiring_postings([("Engineering", 3), ("Sales", 3)], recent=False)
        by["graniteshaw.example"]["job_count"] = 6
        by["graniteshaw.example"]["hiring_velocity_30d"] = 0
    if "pinecrestblake.example" in by:  # 12 baseline roles → will drop to 2
        by["pinecrestblake.example"]["ats_provider"] = "lever"
        by["pinecrestblake.example"]["job_postings"] = _hiring_postings([("Sales", 7), ("Engineering", 5)], recent=False)
        by["pinecrestblake.example"]["job_count"] = 12
        by["pinecrestblake.example"]["hiring_velocity_30d"] = 0
    if "yardleywells.example" in by:  # 0 baseline roles → first-seen
        by["yardleywells.example"]["ats_provider"] = ""
        by["yardleywells.example"]["job_postings"] = []
        by["yardleywells.example"]["job_count"] = 0
        by["yardleywells.example"]["hiring_velocity_30d"] = 0


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------
def main() -> None:
    os.umask(0o077)  # generated files are private to the user running Gambit
    out_root = Path(os.environ.get("GAMBIT_DATA_DIR") or "data") / "output" / "demo_watchdog"
    history_root = out_root / "history"
    out_root.mkdir(parents=True, exist_ok=True)
    history_root.mkdir(parents=True, exist_ok=True)

    today = datetime.date.fromisoformat(clock.today_iso())
    last_week = today - datetime.timedelta(days=7)
    old_date = last_week.isoformat()
    new_date = today.isoformat()

    # Build baseline
    print(f"[1/5] Building baseline cohort for {old_date}...")
    baseline = build_cohort()
    baseline_records = [asdict(r) for r in baseline]
    _pin_hiring_baseline(baseline_records)  # deterministic baseline for hiring deltas

    # Build current = baseline + mutations
    print(f"[2/5] Mutating for current snapshot {new_date}...")
    current_records = mutate_for_current(copy.deepcopy(baseline_records))

    # Save snapshots
    print("[3/5] Persisting snapshots to history store...")
    save_snapshot(history_root, LIST_NAME, old_date, baseline_records)
    save_snapshot(history_root, LIST_NAME, new_date, current_records)

    # Diff
    print("[4/5] Diffing baseline → current...")
    events = diff_snapshots(baseline_records, current_records)

    # Layoff signal: inject a synthetic WARN feed so a layoff_notice fires
    # end-to-end (matches a cohort firm by company name).
    warn_records = [{
        "company": "Larch Pierce Studios", "state": "OH",
        "notice_date": new_date, "effective_date": "", "employees": 140,
        "location": "Cleveland",
    }]
    layoff_ev = watchdog.layoff_events(current_records, warn_records, since=old_date)
    if layoff_ev:
        events.extend(layoff_ev)
        sev_order = {"major": 0, "notable": 1, "info": 2}
        events.sort(key=lambda e: (sev_order.get(e["severity"], 9), e["company_name"]))
        print(f"        Layoff signal: {len(layoff_ev)} WARN layoff notice matched")

    save_events(history_root, LIST_NAME, new_date, events, old_date)

    sev_counts = {"major": 0, "notable": 0, "info": 0}
    for e in events:
        sev_counts[e["severity"]] = sev_counts.get(e["severity"], 0) + 1
    print(f"        → {len(events)} events "
          f"({sev_counts['major']} major, {sev_counts['notable']} notable, {sev_counts['info']} info)")

    # Write changelog + briefing
    print("[5/5] Writing reports...")
    md = out_root / f"watchdog_{LIST_NAME}_{new_date}.md"
    unreachable, scanned = scan_coverage(current_records)
    write_changelog_md(
        events,
        list_name=LIST_NAME,
        cohort_label=COHORT,
        old_date=old_date,
        new_date=new_date,
        path=md,
        unreachable_domains=unreachable,
        scanned=scanned,
    )
    if unreachable:
        print(f"        Scan coverage: {scanned}/{len(current_records)} responded, "
              f"{len(unreachable)} did not ({unreachable[0]['domain']})")
    print(f"        Markdown changelog → {md}")

    html = out_root / f"watchdog_{LIST_NAME}_{new_date}.html"
    write_briefing_html(
        events,
        list_name=LIST_NAME,
        cohort_label=COHORT,
        old_date=old_date,
        new_date=new_date,
        old_records=baseline_records,
        new_records=current_records,
        path=html,
        brand_line=BRAND,
    )
    print(f"        HTML briefing      → {html}")

    # Re-render the main dashboard for the CURRENT snapshot, with HISTORY wired in
    # (so the dashboard's Changes tab is populated).
    by_domain: dict[str, list[dict]] = {}
    for e in events:
        by_domain.setdefault(e["domain"], []).append(e)
    history_payload = {
        "list_name": LIST_NAME,
        "baseline_date": old_date,
        "current_date": new_date,
        "events": events,
        "by_domain": by_domain,
    }
    # We need DomainAudit-shape objects to pass to write_html. We have them from
    # the baseline build, but we mutated dicts for current. Rebuild current as
    # objects by mutating the originals in place.
    # Cheapest approach: re-run build_cohort() then re-apply mutations to its
    # objects so the dataclasses match `current_records`.
    current_objects = build_cohort()
    by_obj = {r.domain: r for r in current_objects}
    for rec in current_records:
        obj = by_obj.get(rec["domain"])
        if not obj:
            continue
        # Sync mutated fields back onto the dataclass
        for k, v in rec.items():
            if hasattr(obj, k):
                setattr(obj, k, v)

    dash_html = out_root / "dashboard_with_history.html"
    write_html(
        current_objects,
        dash_html,
        cohort_label=f"{COHORT} · w/o/w",
        report_title="Fictional demo cohort - AI Readiness · Watchdog Demo",
        brand_line=BRAND,
        history=history_payload,
    )
    print(f"        Dashboard + Changes → {dash_html}")

    print()
    print("Done. Open the briefing or dashboard to inspect the outputs.")


if __name__ == "__main__":
    main()
