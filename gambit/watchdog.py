#!/usr/bin/env python3
"""
Watchdog - AI-Readiness Change Monitoring
==============================================
Watches a cohort of competitor domains over time and emits alerts when
anything material changes on their site (llms.txt published, bot policy
shifted, schema markup added, score moved ±N points, etc.).

Designed to be run on a schedule (weekly by default). Each run:
  1. Loads the previous snapshot for this watchlist
  2. Re-runs the audit against the watchlist
  3. Saves a new dated snapshot
  4. Diffs old vs. new and classifies events
  5. Writes a Markdown changelog + HTML briefing

Snapshot store layout:
    history/<name>/<YYYY-MM-DD>.json    - full audit results
    history/<name>/events/<date>.json   - diff events for that run
    history/<name>/latest.json          - pointer to most recent snapshot

Usage:
  python3 gambit/watchdog.py --config examples/config.json        # one file per watchlist
  python3 gambit/watchdog.py examples/watchlist.csv --name mine
  python3 gambit/watchdog.py examples/watchlist.csv --name mine --out output/
  python3 gambit/watchdog.py --replay history/mine/2026-04-12.json \\
                     --against history/mine/2026-04-19.json

`--config` reads settings from a JSON file (see examples/config.json); explicit flags
still override anything the config sets. See load_list_config().
"""
from __future__ import annotations

import argparse
import json
import uuid
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path
import clock


# ---------------------------------------------------------------------------
# Event classification
# ---------------------------------------------------------------------------
# Severity tiers:
#   major   - signal appeared/disappeared, policy change, score ±10+
#   notable - schema types changed, score ±5..9, sitemap ±20%
#   info    - everything else (rank moved, minor count shifts)

EVENT_CATALOG = {
    "llms_txt_published":   {"sev": "major",   "label": "Published llms.txt",            "cat": "llms.txt"},
    "llms_txt_removed":     {"sev": "major",   "label": "Removed llms.txt",              "cat": "llms.txt"},
    "llms_full_published":  {"sev": "notable", "label": "Published llms-full.txt",       "cat": "llms.txt"},
    "llms_full_removed":    {"sev": "notable", "label": "Removed llms-full.txt",         "cat": "llms.txt"},
    "schema_added":         {"sev": "major",   "label": "Added Schema.org markup",       "cat": "Schema"},
    "schema_removed":       {"sev": "major",   "label": "Removed Schema.org markup",     "cat": "Schema"},
    "schema_types_added":   {"sev": "notable", "label": "New Schema type(s)",            "cat": "Schema"},
    "schema_types_removed": {"sev": "notable", "label": "Dropped Schema type(s)",        "cat": "Schema"},
    "sitemap_added":        {"sev": "major",   "label": "Added XML sitemap",             "cat": "Sitemap"},
    "sitemap_removed":      {"sev": "major",   "label": "Removed XML sitemap",           "cat": "Sitemap"},
    "sitemap_grew":         {"sev": "notable", "label": "Sitemap URL count grew 20%+",   "cat": "Sitemap"},
    "sitemap_shrank":       {"sev": "notable", "label": "Sitemap URL count shrank 20%+", "cat": "Sitemap"},
    "og_added":             {"sev": "notable", "label": "Added Open Graph tags",         "cat": "Meta"},
    "og_removed":           {"sev": "notable", "label": "Removed Open Graph tags",       "cat": "Meta"},
    "meta_desc_added":      {"sev": "notable", "label": "Added meta description",        "cat": "Meta"},
    "meta_desc_removed":    {"sev": "notable", "label": "Removed meta description",      "cat": "Meta"},
    "robots_added":         {"sev": "major",   "label": "Added robots.txt",              "cat": "Crawlers"},
    "robots_removed":       {"sev": "major",   "label": "Removed robots.txt",            "cat": "Crawlers"},
    "bots_newly_blocked":   {"sev": "major",   "label": "Blocked AI crawler(s)",         "cat": "Crawlers"},
    "bots_newly_allowed":   {"sev": "major",   "label": "Unblocked AI crawler(s)",       "cat": "Crawlers"},
    "policy_shift":         {"sev": "notable", "label": "AI crawler policy shifted",     "cat": "Crawlers"},
    "score_up":             {"sev": "major",   "label": "Score moved up 10+",            "cat": "Score"},
    "score_down":           {"sev": "major",   "label": "Score moved down 10+",          "cat": "Score"},
    "score_nudge_up":       {"sev": "notable", "label": "Score moved up 5-9",            "cat": "Score"},
    "score_nudge_down":     {"sev": "notable", "label": "Score moved down 5-9",          "cat": "Score"},
    "priority_shift":       {"sev": "notable", "label": "Priority tier changed",         "cat": "Score"},
    "first_scan":           {"sev": "info",    "label": "First scan",                    "cat": "Baseline"},
    "dropped":              {"sev": "info",    "label": "Removed from watchlist",        "cat": "Baseline"},
    # Jobs
    "hiring_surge":         {"sev": "major",   "label": "Hiring surge detected",         "cat": "Hiring"},
    "hiring_drop":          {"sev": "major",   "label": "Significant role reduction",    "cat": "Hiring"},
    "new_dept_hiring":      {"sev": "notable", "label": "Hiring in new department",      "cat": "Hiring"},
    "jobs_first_seen":      {"sev": "notable", "label": "Job listings now visible",      "cat": "Hiring"},
    # Layoffs (public WARN Act layoff notices)
    "layoff_notice":        {"sev": "major",   "label": "WARN layoff notice filed",      "cat": "Layoffs"},
}


def _set(x):
    return set(x or [])


# Sources whose job_count is scraped from visible text rather than read from a
# structured feed. Mirrors hiring.LOW_CONFIDENCE_SOURCES; kept here so the diff
# engine (and --replay) does not need to import the scanner. Keep the two in sync.
_LOW_CONFIDENCE_SOURCES = {"careers_page"}


def _hiring_trusted(rec: dict) -> bool:
    """True when a record's job_count is structured enough to diff on.

    The careers-page scrape reads visible page text, so a competitor reshuffling
    their careers nav from 4 category tiles to 9 clears the surge threshold and
    fires a *major* "Hiring surge detected" off nothing at all. Records predating `hiring_confidence` carry no such field,
    so fall back to the provider: old snapshots must not become trusted by
    default just because the field is missing.
    """
    conf = rec.get("hiring_confidence")
    if conf:
        return conf != "low"
    provider = rec.get("ats_provider") or ""
    if provider:
        return provider not in _LOW_CONFIDENCE_SOURCES
    # No source at all. That is still a usable baseline *if* it claims nothing:
    # "we looked and found no board" is a reliable zero, and a competitor going
    # from no board to a real one is precisely the jobs_first_seen signal. Only
    # a count with no source behind it is untrustworthy.
    return not (rec.get("job_count") or 0)


def diff_records(old: dict | None, new: dict | None) -> list[dict]:
    """Compare two audit records for the same domain. Returns a list of event dicts."""
    events: list[dict] = []
    if old is None and new is not None:
        events.append(_ev("first_scan", new, summary=f"Initial scan · score {new['ai_readiness_score']}"))
        return events
    if old is not None and new is None:
        events.append(_ev("dropped", old, summary="No longer on watchlist"))
        return events
    if old is None or new is None:
        return events

    # llms.txt
    if not old.get("has_llms_txt") and new.get("has_llms_txt"):
        events.append(_ev("llms_txt_published", new,
                          summary=f"llms.txt now live · {_size_label(new.get('llms_txt_size', 0))}"))
    elif old.get("has_llms_txt") and not new.get("has_llms_txt"):
        events.append(_ev("llms_txt_removed", new, summary="llms.txt no longer served"))

    if not old.get("has_llms_full_txt") and new.get("has_llms_full_txt"):
        events.append(_ev("llms_full_published", new,
                          summary=f"llms-full.txt live · {_size_label(new.get('llms_full_txt_size', 0))}"))
    elif old.get("has_llms_full_txt") and not new.get("has_llms_full_txt"):
        events.append(_ev("llms_full_removed", new, summary="llms-full.txt removed"))

    # schema.org
    if not old.get("has_schema_org") and new.get("has_schema_org"):
        types = ", ".join(new.get("schema_types", [])) or "structured data"
        events.append(_ev("schema_added", new, summary=f"Added: {types}"))
    elif old.get("has_schema_org") and not new.get("has_schema_org"):
        events.append(_ev("schema_removed", new, summary="Structured data stripped"))
    else:
        old_t, new_t = _set(old.get("schema_types")), _set(new.get("schema_types"))
        added = new_t - old_t
        removed = old_t - new_t
        if added:
            events.append(_ev("schema_types_added", new,
                              summary="Added: " + ", ".join(sorted(added)),
                              extra={"added": sorted(added)}))
        if removed:
            events.append(_ev("schema_types_removed", new,
                              summary="Dropped: " + ", ".join(sorted(removed)),
                              extra={"removed": sorted(removed)}))

    # sitemap
    if not old.get("has_sitemap") and new.get("has_sitemap"):
        events.append(_ev("sitemap_added", new,
                          summary="Sitemap published · " + _sitemap_size(new)))
    elif old.get("has_sitemap") and not new.get("has_sitemap"):
        events.append(_ev("sitemap_removed", new, summary="Sitemap removed"))
    elif (old.get("sitemap_kind") or "") == (new.get("sitemap_kind") or "") \
            and not old.get("sitemap_truncated") and not new.get("sitemap_truncated"):
        # Counts are compared only like for like: a URL set against a URL set,
        # an index against an index, and never a count capped by the size limit.
        o, n = old.get("sitemap_url_count", 0) or 0, new.get("sitemap_url_count", 0) or 0
        unit = "sitemaps" if new.get("sitemap_kind") == "index" else "URLs"
        if o >= 50:  # ignore noise on tiny sitemaps
            delta = (n - o) / o
            if delta >= 0.2:
                events.append(_ev("sitemap_grew", new,
                                  summary=f"{o:,} → {n:,} {unit} (+{int(delta*100)}%)",
                                  extra={"from": o, "to": n}))
            elif delta <= -0.2:
                events.append(_ev("sitemap_shrank", new,
                                  summary=f"{o:,} → {n:,} {unit} ({int(delta*100)}%)",
                                  extra={"from": o, "to": n}))

    # OG + meta
    if not old.get("has_og_tags") and new.get("has_og_tags"):
        events.append(_ev("og_added", new, summary="OG tags now present"))
    elif old.get("has_og_tags") and not new.get("has_og_tags"):
        events.append(_ev("og_removed", new, summary="OG tags removed"))

    if not old.get("has_meta_description") and new.get("has_meta_description"):
        events.append(_ev("meta_desc_added", new, summary="Meta description added"))
    elif old.get("has_meta_description") and not new.get("has_meta_description"):
        events.append(_ev("meta_desc_removed", new, summary="Meta description removed"))

    # robots.txt existence
    if not old.get("has_robots_txt") and new.get("has_robots_txt"):
        events.append(_ev("robots_added", new,
                          summary=f"robots.txt added · policy: {new.get('robots_ai_policy','')}"))
    elif old.get("has_robots_txt") and not new.get("has_robots_txt"):
        events.append(_ev("robots_removed", new, summary="robots.txt no longer served"))

    # bot-level policy changes
    ob, nb = _set(old.get("blocked_ai_bots")), _set(new.get("blocked_ai_bots"))
    newly_blocked = nb - ob
    newly_allowed = ob - nb
    if newly_blocked:
        events.append(_ev("bots_newly_blocked", new,
                          summary="Blocked: " + ", ".join(sorted(newly_blocked)),
                          extra={"bots": sorted(newly_blocked)}))
    if newly_allowed:
        events.append(_ev("bots_newly_allowed", new,
                          summary="Unblocked: " + ", ".join(sorted(newly_allowed)),
                          extra={"bots": sorted(newly_allowed)}))
    # Policy enum shifted (selective ↔ blocks_all_ai ↔ unrestricted)
    if old.get("robots_ai_policy") and new.get("robots_ai_policy") \
       and old.get("robots_ai_policy") != new.get("robots_ai_policy") \
       and not (newly_blocked or newly_allowed):
        events.append(_ev("policy_shift", new,
                          summary=f"{old['robots_ai_policy']} → {new['robots_ai_policy']}",
                          extra={"from": old['robots_ai_policy'], "to": new['robots_ai_policy']}))

    # Score
    old_score, new_score = old.get("ai_readiness_score", 0), new.get("ai_readiness_score", 0)
    delta = new_score - old_score
    if delta >= 10:
        events.append(_ev("score_up", new, summary=f"{old_score} → {new_score} (+{delta})",
                          extra={"from": old_score, "to": new_score, "delta": delta}))
    elif delta <= -10:
        events.append(_ev("score_down", new, summary=f"{old_score} → {new_score} ({delta})",
                          extra={"from": old_score, "to": new_score, "delta": delta}))
    elif 5 <= delta < 10:
        events.append(_ev("score_nudge_up", new, summary=f"{old_score} → {new_score} (+{delta})",
                          extra={"from": old_score, "to": new_score, "delta": delta}))
    elif -9 <= delta <= -5:
        events.append(_ev("score_nudge_down", new, summary=f"{old_score} → {new_score} ({delta})",
                          extra={"from": old_score, "to": new_score, "delta": delta}))

    # Priority tier change (only flag if we didn't already flag via score)
    op, np_ = old.get("priority", ""), new.get("priority", "")
    if op and np_ and op != np_ and abs(delta) < 10:
        events.append(_ev("priority_shift", new,
                          summary=f"{op} → {np_}",
                          extra={"from": op, "to": np_}))

    # ── Hiring signals ──────────────────────────────────────────────────────
    # Both sides must come from a structured, dated source - see _hiring_trusted.
    # A low-confidence count still renders in the dashboard (labelled as such);
    # it just never becomes an event, because an event asserts that something
    # happened and we cannot make that claim from scraped page text.
    if _hiring_trusted(old) and _hiring_trusted(new):
        old_jobs = old.get("job_count", 0) or 0
        new_jobs = new.get("job_count", 0) or 0
        if new.get("hiring_source_dropped") and old.get("ats_provider"):
            # Reported once: carry_forward set the marker on the third weekly
            # run in a row that the known job board was not found.
            events.append(_ev("hiring_drop", new,
                              summary=(f"Hiring source dropped: no job board found for "
                                       f"{HIRING_LOST_STRIKES} scans in a row "
                                       f"(was {old_jobs} open role{'s' if old_jobs != 1 else ''})"),
                              extra={"from": old_jobs, "to": 0, "delta": -old_jobs,
                                     "source_dropped": True}))
        elif old_jobs == 0 and new_jobs > 0:
            events.append(_ev("jobs_first_seen", new,
                              summary=f"{new_jobs} open role{'s' if new_jobs!=1 else ''} now visible",
                              extra={"count": new_jobs}))
        elif old_jobs > 0 and new_jobs == 0:
            # A board that answered and lists nothing (a failed fetch never gets
            # here, see _hiring_source_lost) is a freeze: report it.
            events.append(_ev("hiring_drop", new,
                              summary=f"{old_jobs} → 0 open roles (board now empty)",
                              extra={"from": old_jobs, "to": 0, "delta": -old_jobs}))
        elif old_jobs > 0 and new_jobs > 0:
            job_delta = new_jobs - old_jobs
            if job_delta >= max(5, old_jobs * 0.25):
                events.append(_ev("hiring_surge", new,
                                  summary=f"{old_jobs} → {new_jobs} open roles (+{job_delta})",
                                  extra={"from": old_jobs, "to": new_jobs, "delta": job_delta}))
            elif job_delta <= -max(5, old_jobs * 0.25):
                events.append(_ev("hiring_drop", new,
                                  summary=f"{old_jobs} → {new_jobs} open roles ({job_delta})",
                                  extra={"from": old_jobs, "to": new_jobs, "delta": job_delta}))

        # Detect new departments being hired into
        old_depts = {j.get("department", "").lower() for j in (old.get("job_postings") or [])}
        new_depts = {j.get("department", "").lower() for j in (new.get("job_postings") or [])}
        new_dept_hiring = {d for d in (new_depts - old_depts) if d and len(d) >= 2}
        if new_dept_hiring:
            events.append(_ev("new_dept_hiring", new,
                              summary=f"Now hiring in: {', '.join(sorted(new_dept_hiring)[:4])}",
                              extra={"departments": sorted(new_dept_hiring)}))

    return events


def _ev(kind: str, rec: dict, summary: str = "", extra: dict | None = None) -> dict:
    meta = EVENT_CATALOG.get(kind, {"sev": "info", "label": kind, "cat": "Other"})
    return {
        "type": kind,
        "category": meta["cat"],
        "severity": meta["sev"],
        "label": meta["label"],
        "summary": summary,
        "domain": rec.get("domain", ""),
        "company_name": rec.get("company_name", ""),
        "score": rec.get("ai_readiness_score", 0),
        "priority": rec.get("priority", ""),
        "extra": extra or {},
    }


CHECK_FIELDS = {
    "llms_txt": ("has_llms_txt", "llms_txt_size", "llms_txt_valid"),
    "llms_full_txt": ("has_llms_full_txt", "llms_full_txt_size"),
    "homepage": ("has_schema_org", "schema_types", "has_og_tags", "has_meta_description"),
    "robots": ("has_robots_txt", "robots_ai_policy", "blocked_ai_bots", "allowed_ai_bots"),
    "sitemap": ("has_sitemap", "sitemap_url_count", "sitemap_kind", "sitemap_truncated"),
    "hiring": ("ats_provider", "ats_token", "job_count", "job_postings",
               "hiring_velocity_30d", "hiring_confidence"),
}


# A known job board that is not found for this many scans in a row (one per
# weekly run when scheduled) is reported once as dropped (hiring_drop) and
# forgotten. Scans before that keep
# last week's hiring data and show up as a scan gap.
HIRING_LOST_STRIKES = 3


def _hiring_source_lost(old: dict, new: dict) -> bool:
    """A structured job board last time and no source at all now is far more
    often a board outage or a changed embed than a company closing every role,
    so treat it as a failed check rather than as a drop to zero. A board that
    answered with zero roles still carries its provider, so it is not "lost":
    that is a real zero and the diff reports it."""
    return bool(old.get("ats_provider")) and _hiring_trusted(old) and not new.get("ats_provider")


def carry_forward(new_records: list[dict], prior_records: list[dict]) -> list[dict]:
    """Merge this scan with the last good data, so a failed fetch never reads
    as a change.

    - A domain that did not respond keeps its last good record.
    - A check whose fetch failed (see DomainAudit.failed_checks) keeps the
      last good values for that check, and the score is recomputed.
    Records are returned in the same order; inputs are not modified.
    """
    prior_by = {r["domain"]: r for r in prior_records or []}
    out = []
    for r in new_records:
        old = prior_by.get(r["domain"])
        if old is None or old.get("error"):
            # No usable baseline: a failed check's defaults are unknown, not
            # "absent". Mark them so the next diff treats them as a fresh
            # baseline instead of a change, and report the gap now.
            failed = [c for c in (r.get("failed_checks") or []) if c in CHECK_FIELDS]
            if failed:
                r = dict(r, unknown_checks=failed, stale_checks=failed)
            out.append(r)
            continue
        if r.get("error"):
            # Keep the error visible for coverage and the diff (which skips it);
            # baseline_records() restores the last good record for saving.
            out.append(dict(old, error=r["error"], carried_forward=True))
            continue
        failed = [c for c in (r.get("failed_checks") or []) if c in CHECK_FIELDS]
        # Consecutive scans that missed a previously known job board
        # (kept in the saved record; absent in older state files, so 0).
        try:
            strikes = max(0, int(old.get("hiring_lost_runs") or 0))
        except (TypeError, ValueError):
            strikes = 0
        if "hiring" not in failed and _hiring_source_lost(old, r):
            strikes += 1
            if strikes >= HIRING_LOST_STRIKES:
                # Third miss in a row: accept it. The new record already has no
                # provider and no roles; mark it so the diff reports one
                # "hiring source dropped" event. Next week old has no provider,
                # so nothing repeats.
                r = dict(r, hiring_source_dropped=True)
                r.pop("hiring_lost_runs", None)
                strikes = 0
            else:
                failed.append("hiring")
        elif "hiring" not in failed:
            strikes = 0  # the source was found (or there was none to find)
        if not failed:
            out.append(r)
            continue
        merged = dict(r)
        still_unknown = sorted(set(old.get("unknown_checks") or []) & set(failed))
        for c in failed:
            for f in CHECK_FIELDS[c]:
                if f in old:
                    merged[f] = old[f]
        rescored = _rescore(merged, fallback=old)
        rescored["stale_checks"] = failed
        if strikes and "hiring" in failed:
            rescored["hiring_lost_runs"] = strikes
        else:
            rescored.pop("hiring_lost_runs", None)
        if r.get("hiring_source_dropped"):
            rescored["hiring_source_dropped"] = True  # _rescore keeps only audit fields
        if still_unknown:
            rescored["unknown_checks"] = still_unknown
        else:
            rescored.pop("unknown_checks", None)
        out.append(rescored)
    return out


def baseline_records(records: list[dict]) -> list[dict]:
    """What to save as the next baseline: carried-forward domains go back to
    their last good record."""
    out = []
    for r in records:
        if r.get("carried_forward"):
            r = {k: v for k, v in r.items() if k != "carried_forward"}
            r["error"] = ""
        if "stale_checks" in r:
            r = {k: v for k, v in r.items() if k != "stale_checks"}
        out.append(r)
    return out


def coverage_notes(partial: list[str], pm_status: dict, pages: list[dict],
                   warn_failed: bool) -> list[str]:
    """Plain-language scan gaps other than unreachable domains."""
    notes = []
    if partial:
        notes.append("Some checks failed and kept their last values (changes there are not "
                     "reported): " + ", ".join(partial))
    if (pm_status or {}).get("failed"):
        notes.append("Page monitoring did not run, so page changes are not included.")
    else:
        errs = sum(1 for p in pages or [] if p.get("status") == "error")
        if errs:
            notes.append(f"Page monitoring could not fetch {errs} of {len(pages)} page(s).")
    if warn_failed:
        notes.append("The WARN feed could not be loaded, so layoff notices are not included.")
    return notes


def partial_coverage(records: list[dict]) -> list[str]:
    """Domains that responded but had one or more checks fail this run, as
    'domain (check, check)'. Those checks kept last run's values."""
    return [f"{r.get('domain', '')} ({', '.join(r['stale_checks'])})"
            for r in records if r.get("stale_checks") and not r.get("error")]


def _rescore(rec: dict, fallback: dict) -> dict:
    try:
        import audit
        a = audit.DomainAudit(**{k: v for k, v in rec.items()
                                 if k in audit.DomainAudit.__dataclass_fields__})
        a.ai_readiness_score, a.priority, a.findings, a.score_breakdown = audit.score_audit(a)
        audit.enrich_audit(a)
        return asdict(a)
    except Exception:
        for k in ("ai_readiness_score", "priority", "findings", "score_breakdown"):
            if k in fallback:
                rec[k] = fallback[k]
        return rec


def diff_snapshots(old_records: list[dict], new_records: list[dict]) -> list[dict]:
    """Diff two full snapshots (lists of record dicts). Emits events sorted by severity."""
    old_by = {r["domain"]: r for r in old_records}
    new_by = {r["domain"]: r for r in new_records}
    all_domains = set(old_by) | set(new_by)

    events: list[dict] = []
    for d in sorted(all_domains):
        new, old = new_by.get(d), old_by.get(d)
        if new is not None and new.get("error"):
            # Not reached this time: its defaults would read as "every signal
            # vanished". Report it under scan coverage instead, never as events.
            continue
        if old is not None and old.get("error"):
            # Never reached before, so there is no real baseline to compare with.
            continue
        if old is not None and new is not None and old.get("unknown_checks"):
            # Checks that never succeeded before have no baseline yet: take
            # today's values as the baseline rather than reporting a change.
            old = dict(old)
            for c in old["unknown_checks"]:
                for f in CHECK_FIELDS.get(c, ()):
                    if f in new:
                        old[f] = new[f]
            # Score and tier follow the merged record, so a real change in a
            # check that already had a baseline still shows up as a score event.
            old = _rescore(old, fallback=new)
        events.extend(diff_records(old, new))

    sev_order = {"major": 0, "notable": 1, "info": 2}
    events.sort(key=lambda e: (sev_order.get(e["severity"], 9), e["company_name"]))
    return events


def layoff_events(cohort_records: list[dict], warn_records: list[dict],
                  since: str | None = None, min_employees: int = 0,
                  seen: set | None = None) -> list[dict]:
    """Turn WARN Act filings matched to the cohort into `layoff_notice` events.
    `seen` (keys of notices already reported, see layoffs.match_key) restricts
    to notices not reported before. Without it, `since` (usually the prior
    snapshot date) restricts to notices filed after that day."""
    try:
        import layoffs
    except Exception:  # layoffs is optional; never break a run
        return []
    events: list[dict] = []
    for m in layoffs.find_matches(cohort_records, warn_records,
                                  since=since, min_employees=min_employees,
                                  seen=seen):
        w = m["warn"]
        events.append(_ev("layoff_notice",
                          {"domain": m["domain"], "company_name": m["company_name"]},
                          summary=layoffs.summarize(w),
                          extra={"state": w.get("state", ""),
                                 "notice_date": w.get("notice_date", ""),
                                 "effective_date": w.get("effective_date", ""),
                                 "employees": w.get("employees", 0),
                                 "location": w.get("location", ""),
                                 "source": "WARN"}))
    return events


WARN_SEEN = "warn_seen.json"
WARN_SEEN_CAP = 20000


def _warn_seen_map(history_root: Path, list_name: str) -> dict[str, str] | None:
    """notice key -> 'YYYY-MM-DD' first reported; None when never recorded.
    An older file (a plain list) counts every key as reported long ago."""
    try:
        raw = json.loads((history_root / list_name / WARN_SEEN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(raw, list):
        return {k: "" for k in raw if isinstance(k, str)}
    if isinstance(raw, dict) and isinstance(raw.get("seen"), dict):
        return {k: d if isinstance(d, str) else "" for k, d in raw["seen"].items() if isinstance(k, str)}
    return None


def load_warn_seen(history_root: Path, list_name: str, before: str | None = None) -> set | None:
    """Keys of WARN notices already reported, or None when never recorded.
    With `before` (today's date), notices first reported today do not count,
    so a same-day rerun (or a recovery after a failed delivery) reports them
    again, just as it compares against the same earlier baseline."""
    m = _warn_seen_map(history_root, list_name)
    if m is None:
        return None
    return {k for k, d in m.items() if before is None or d < before}


def save_warn_seen(history_root: Path, list_name: str, cohort_records: list[dict],
                   warn_records: list[dict], seen: set | None, today: str = "") -> None:
    """Remember every notice matched this run (with the day it was first
    reported), so none is reported twice on later days. Only called with a
    usable feed, so a feed outage never forgets anything."""
    try:
        import layoffs
        m = _warn_seen_map(history_root, list_name) or {}
        for k in seen or ():
            m.setdefault(k, "")
        for k in {layoffs.match_key(x) for x in layoffs.find_matches(cohort_records, warn_records)}:
            m.setdefault(k, today)
        keep = sorted(m.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:WARN_SEEN_CAP]
        _atomic_write(history_root / list_name / WARN_SEEN, json.dumps({"seen": dict(sorted(keep))}))
    except Exception as exc:  # never break a run over bookkeeping
        print(f"WARN notice bookkeeping failed ({type(exc).__name__}); notices may repeat next run")


# ---------------------------------------------------------------------------
# Snapshot store
# ---------------------------------------------------------------------------
LIST_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def valid_list_name(name: str) -> bool:
    """A watchlist name becomes a folder and file name, so keep it simple."""
    return bool(LIST_NAME_RE.fullmatch(name or ""))


def _require_list_name(name: str) -> None:
    if not valid_list_name(name):
        raise ValueError("the watchlist name must be 1 to 64 characters of a-z, 0-9, _ or -, "
                         "starting with a letter or digit")


def _redact_url(source: str) -> str:
    """Drop credentials and query strings before a URL is logged."""
    from urllib.parse import urlsplit
    try:
        if not urlsplit(source).scheme:
            return source  # a local path
    except ValueError:
        return "(feed)"
    from netguard import display_url
    return display_url(source)


def history_dir(root: Path, list_name: str) -> Path:
    _require_list_name(list_name)
    p = root / list_name
    p.mkdir(parents=True, exist_ok=True)
    (p / "events").mkdir(exist_ok=True)
    return p


def snapshot_body(list_name: str, date: str, records: list[dict], run_id: str = "") -> str:
    body = {"date": date, "list_name": list_name, "records": records}
    if run_id:
        body["run_id"] = run_id  # ties staged page baselines to this snapshot
    return json.dumps(body, indent=2)


def save_snapshot(root: Path, list_name: str, date: str, records: list[dict],
                  run_id: str = "") -> Path:
    d = history_dir(root, list_name)
    path = d / f"{date}.json"
    _atomic_write(path, snapshot_body(list_name, date, records, run_id))
    _atomic_write(d / "latest.json", json.dumps({"date": date, "file": path.name}))
    return path


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)  # private even when imported without the CLI's umask
    os.replace(tmp, path)


def load_snapshot(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def latest_snapshot(root: Path, list_name: str, before: str | None = None) -> Path | None:
    d = root / list_name
    if not d.exists():
        return None
    snaps = sorted([p for p in d.glob("*.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", p.name)])
    if before:
        snaps = [s for s in snaps if s.stem < before]
    return snaps[-1] if snaps else None


SCAN_BODY_CAP = 500_000  # must match audit.MAX_BODY_BYTES (a test pins it)


def _size_label(n) -> str:
    """Bytes read; a file at the scan cap was cut off, so show a lower bound."""
    n = int(n or 0)
    return f"{n:,}+ bytes" if n >= SCAN_BODY_CAP else f"{n:,} bytes"


def _sitemap_size(rec: dict) -> str:
    n = rec.get("sitemap_url_count", 0) or 0
    plus = "+" if rec.get("sitemap_truncated") else ""
    if rec.get("sitemap_kind") == "index":
        return f"index of {n:,}{plus} sitemaps"
    return f"{n:,}{plus} URLs"


FIRST_BASELINE = "first_baseline.json"


def first_day_baseline(root: Path, list_name: str, today: str) -> Path | None:
    """The first run's snapshot, while it is still the first day."""
    p = root / list_name / FIRST_BASELINE
    try:
        if json.loads(p.read_text(encoding="utf-8")).get("date") == today:
            return p
    except (OSError, ValueError, AttributeError):
        pass
    return None


def save_events(root: Path, list_name: str, date: str, events: list[dict],
                baseline_date: str | None) -> Path:
    d = history_dir(root, list_name)
    path = d / "events" / f"{date}.json"
    payload = {
        "date": date,
        "baseline_date": baseline_date,
        "list_name": list_name,
        "events": events,
    }
    _atomic_write(path, json.dumps(payload, indent=2))  # a crash never leaves half a file
    return path


# ---------------------------------------------------------------------------
# Report writers
# ---------------------------------------------------------------------------
def scan_coverage(records: list[dict]) -> tuple[list[dict], int]:
    """Split a snapshot into (unreachable_domains, responded_count).

    An unreachable domain produces no events, which reads in a brief exactly
    like a domain that genuinely did not change. Both writers surface this so
    "no change" always means "we looked and it held".
    """
    unreachable = [
        {
            "domain": r.get("domain", ""),
            "company_name": r.get("company_name", "") or r.get("domain", ""),
            # Coerced to str and defaulted: this goes straight into the brief you
            # read, so a truthy non-string error must not render as
            # "True" next to a competitor's name.
            "error": (str(r.get("error", "")).strip()
                      if isinstance(r.get("error"), str) else "") or "No response",
        }
        for r in records if r.get("error")
    ]
    unreachable.sort(key=lambda u: u["company_name"].lower())
    return unreachable, len(records) - len(unreachable)


def _md(text) -> str:
    """Neutralize HTML, emphasis and link syntax in scraped text, and keep it on
    one line, so a Markdown viewer never renders it as markup, extra blocks or
    a clickable link."""
    out = " ".join(str(text).split())  # newlines cannot start a new block
    out = out.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    out = out.replace("\\", "\\\\")
    for ch in "[]()`*_#":
        out = out.replace(ch, "\\" + ch)
    return out.replace("://", ":\\/\\/")  # a bare URL is not auto-linked


def write_changelog_md(
    events: list[dict],
    *,
    list_name: str,
    cohort_label: str,
    old_date: str,
    new_date: str,
    path: Path,
    unreachable_domains: list[dict] | None = None,
    scanned: int = 0,
    partial: list[str] | None = None,
    baseline: bool = False,
) -> None:
    by_cat: dict[str, list[dict]] = {}
    for e in events:
        by_cat.setdefault(e["category"], []).append(e)

    sev_emoji = {"major": "🔴", "notable": "🟡", "info": "⚪"}
    counts = {"major": 0, "notable": 0, "info": 0}
    for e in events:
        counts[e["severity"]] = counts.get(e["severity"], 0) + 1

    lines = [
        f"# Watchdog Brief · {_md(cohort_label)}",
        "",
        f"**Watchlist name:** `{list_name}`  ",
        f"**Window:** {old_date} → {new_date}  ",
        f"**Events:** {len(events)} total · "
        f"{counts['major']} major · {counts['notable']} notable · {counts['info']} info",
        "",
    ]

    # Scan coverage, stated before the events. An unreachable domain emits no
    # events, so without this line "no change" and "we never reached it" look
    # identical to the reader.
    if unreachable_domains:
        total = (scanned or 0) + len(unreachable_domains)
        lines += [
            f"## Scan coverage",
            "",
            f"**{scanned} of {total}** watchlist domains responded this cycle. "
            f"The following did not, and are absent from the events below - "
            f"this is a scan gap, not a finding of no change:",
            "",
        ]
        lines += [
            f"- **{_md(u['company_name'])}** (`{_md(u['domain'])}`) - {_md(u['error'])}"
            for u in unreachable_domains
        ]
        lines.append("")

    if partial:
        lines += ["Some checks failed this run and kept their last values, so changes in "
                  "those checks are not reported:", ""]
        lines += [f"- {_md(p)}" for p in partial]
        lines.append("")

    if not events and baseline:
        lines += ["_Baseline saved. This is the first scan of this watchlist, so there is "
                  "nothing to compare yet. The next run reports what changed. The HTML "
                  "brief lists each site's starting score._", ""]
    elif not events:
        if unreachable_domains:
            lines += [
                f"_No changes detected across the {scanned} domain(s) that responded._",
                "",
            ]
        else:
            lines += ["_No changes detected across the watchlist._", ""]
    else:
        for cat in sorted(by_cat.keys()):
            lines.append(f"## {cat}")
            lines.append("")
            for e in by_cat[cat]:
                name = e.get("company_name") or e.get("domain") or ""
                lines.append(
                    f"- {sev_emoji.get(e['severity'], '•')} "
                    f"**{_md(name)}** (`{_md(e['domain'])}`) - "
                    f"_{e['label']}_ · {_md(e['summary'])}"
                )
            lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    os.chmod(path, 0o600)


BRIEFING_TEMPLATE_PATH = Path(__file__).parent / "briefing_template.html"


def write_first_brief_html(
    new_records: list[dict],
    *,
    list_name: str,
    cohort_label: str,
    new_date: str,
    path: Path,
    brand_line: str = "Gambit · AI readiness watch",
    page_changes: list[dict] | None = None,
    gaps: list[str] | None = None,
) -> None:
    """Write a baseline snapshot brief when no prior scan exists.

    Reuses the standard briefing template but synthesizes events from the
    current snapshot state so the first brief is meaningful
    rather than blank.
    """
    events: list[dict] = []
    for rec in new_records:
        if rec.get("error"):
            continue
        score = rec.get("ai_readiness_score", 0)
        policy = rec.get("robots_ai_policy", "")
        if policy == "blocks_all_ai":
            sev, label, summary = (
                "major",
                "Blocking all AI crawlers",
                f"Score {score}/100 - robots.txt blocks every major AI bot",
            )
        elif score < 35:
            sev, label, summary = (
                "notable",
                "Low AI readiness",
                f"Score {score}/100 - several signals missing",
            )
        elif score < 65:
            sev, label, summary = (
                "info",
                "Moderate AI readiness",
                f"Score {score}/100 - some gaps remain",
            )
        else:
            sev, label, summary = (
                "info",
                "High AI readiness",
                f"Score {score}/100 - well positioned",
            )

        events.append({
            "type":         "first_scan",
            "category":     "Baseline",
            "severity":     sev,
            "label":        label,
            "summary":      summary,
            "domain":       rec.get("domain", ""),
            "company_name": rec.get("company_name", ""),
            "score":        score,
            "priority":     rec.get("priority", ""),
            "extra":        {},
        })

    # Sort: major first, then notable, then info; alpha within tier
    sev_order = {"major": 0, "notable": 1, "info": 2}
    events.sort(key=lambda e: (sev_order.get(e["severity"], 9), e["company_name"]))

    write_briefing_html(
        events,
        list_name=list_name,
        cohort_label=cohort_label,
        old_date="baseline",
        new_date=new_date,
        old_records=[],
        new_records=new_records,
        path=path,
        brand_line=brand_line,
        page_changes=page_changes,
        gaps=gaps,
    )


def write_briefing_html(
    events: list[dict],
    *,
    list_name: str,
    cohort_label: str,
    old_date: str,
    new_date: str,
    old_records: list[dict],
    new_records: list[dict],
    path: Path,
    brand_line: str = "Gambit · AI readiness watch",
    page_changes: list[dict] | None = None,
    gaps: list[str] | None = None,
) -> None:
    # Biggest movers (score delta, positive and negative)
    old_by = {r["domain"]: r for r in old_records}
    movers = []
    for r in new_records:
        o = old_by.get(r["domain"])
        if not o:
            continue
        d = r["ai_readiness_score"] - o["ai_readiness_score"]
        if d != 0:
            movers.append({
                "domain": r["domain"],
                "company_name": r["company_name"],
                "from": o["ai_readiness_score"],
                "to": r["ai_readiness_score"],
                "delta": d,
                "priority": r["priority"],
            })
    movers.sort(key=lambda m: abs(m["delta"]), reverse=True)

    counts = {"major": 0, "notable": 0, "info": 0}
    for e in events:
        counts[e["severity"]] = counts.get(e["severity"], 0) + 1

    # Per-site event rollup (domain → list of events). Group by domain, not
    # company_name: the name is optional, and two sites can share one.
    by_firm: dict[str, list[dict]] = {}
    for e in events:
        if e["severity"] in ("major", "notable"):
            key = e.get("domain") or e.get("company_name") or ""
            by_firm.setdefault(key, []).append(e)

    unreachable, scanned = scan_coverage(new_records)

    payload = {
        "list_name": list_name,
        "cohort_label": cohort_label,
        "old_date": old_date,
        "new_date": new_date,
        "events": events,
        "counts": counts,
        "movers": movers[:12],
        "by_firm": by_firm,
        "unreachable_domains": unreachable,
        "totals": {
            "watchlist": len(new_records),
            "active_movers": sum(1 for m in movers if abs(m["delta"]) >= 5),
            "unreachable": len(unreachable),
            "scanned": scanned,
        },
        "brand_line": brand_line,
        "page_changes": page_changes or [],
        "gaps": gaps or [],
    }

    from netguard import apply_report_footer, fill_template, script_json
    template = BRIEFING_TEMPLATE_PATH.read_text(encoding="utf-8")
    template = apply_report_footer(template)
    html = fill_template(
        template,
        raw={"__PAYLOAD__": script_json(payload)},
        text={
            "__COHORT_LABEL__": cohort_label,
            "__LIST_NAME__": list_name,
            "__OLD_DATE__": old_date,
            "__NEW_DATE__": new_date,
            "__BRAND_LINE__": brand_line,
        },
    )
    path.write_text(html, encoding="utf-8")
    os.chmod(path, 0o600)


# ---------------------------------------------------------------------------
# High-level orchestration
# ---------------------------------------------------------------------------
def safe_page_changes(
    rows: list[dict],
    snapshot_dir: Path,
    *,
    own_url: str = "",
    monitor_urls: list[str] | None = None,
    status: dict | None = None,
) -> list[dict]:
    """Run the thin page-diff pack. Never raises; never blocks the brief.

    A fetch, parse, or store failure on one URL (or the whole module) must
    not take down the watchdog or the Monday digest. An empty list is the
    quiet outcome: no citations, no stale file from last week.
    """
    try:
        import page_monitor
        return page_monitor.monitor_all(
            rows,
            snapshot_dir,
            own_url=own_url or "",
            extra_urls=monitor_urls,
            stage=True,
            status=status,
        ) or []
    except Exception as exc:
        from netguard import safe_error
        print(f"Page monitor failed ({safe_error(exc)}); continuing without page diffs")
        if status is not None:
            status["failed"] = True
        return []


def run_watchdog(
    csv_path: Path,
    list_name: str,
    history_root: Path,
    out_root: Path,
    cohort_label: str,
    brand_line: str,
    warn_feed: str | None = None,
    own_url: str = "",
    monitor_urls: list[str] | None = None,
) -> dict:
    """Run the full watchdog loop: scan, save snapshot, diff, emit reports.
    `warn_feed` (path or URL to a WARN Act feed) adds `layoff_notice` events."""
    # Import here so watchdog can be used without the heavy scanner
    # (e.g., --replay mode)
    from audit import run_audit, load_domains

    warn_records = []
    warn_status: dict = {}
    if warn_feed:
        try:
            import layoffs
            warn_records = layoffs.load_warn_feed(warn_feed, status=warn_status)
            if warn_status.get("failed"):
                print(f"WARN feed could not be loaded from {_redact_url(warn_feed)}; "
                      f"layoff notices are not included this run")
            else:
                print(f"Loaded {len(warn_records)} WARN records from {_redact_url(warn_feed)}")
        except Exception as exc:
            warn_status["failed"] = True
            print(f"WARN feed load failed ({type(exc).__name__}); continuing without layoff signal")

    _require_list_name(list_name)
    today = clock.today_iso()
    # One snapshot per day. A second run on the same day diffs against the
    # last snapshot from an earlier day and replaces today's results, so a
    # rerun never compares today with itself or loses the week's events.
    # On the very first day there is no earlier snapshot; then a rerun
    # compares against today's first run.
    # The first day's first run is also kept as first_baseline.json, so every
    # first-day rerun compares against that same first run (a third run never
    # loses what the second one reported).
    prior_path = latest_snapshot(history_root, list_name, before=today)
    if prior_path is None:
        prior_path = first_day_baseline(history_root, list_name, today)
        if prior_path is None:
            prior_path = latest_snapshot(history_root, list_name)
            if prior_path is not None:
                # A first run that stopped between its snapshot and the first
                # baseline: keep that first run as the first-day baseline now.
                _atomic_write(history_root / list_name / FIRST_BASELINE, prior_path.read_text(encoding="utf-8"))
    prior = load_snapshot(prior_path) if prior_path else None

    rows = load_domains(csv_path)
    if not rows:
        # Saving an empty snapshot would make next week report every site as new.
        raise ValueError(f"no valid domains in {csv_path}; add a 'domain' column with one site per row")
    results = run_audit(rows)
    # Wherever a fetch failed, use the last good data, so a flaky week never
    # reads as a change. Unreached domains keep their error for coverage.
    new_records = carry_forward([asdict(r) for r in results], prior["records"] if prior else [])

    # The snapshot is the new baseline, so it is saved last, only after every
    # report and the events file were written. A failure before that leaves
    # the previous baseline in place and the next run retries the same diff.
    snap_path = history_dir(history_root, list_name) / f"{today}.json"

    # ── Page content monitoring (capped text-diff, fail-soft) ──────────────
    page_snapshot_dir = history_root / list_name
    run_id = uuid.uuid4().hex
    try:
        import page_monitor
        if page_monitor.recover_staged(page_snapshot_dir):
            print("Promoted page baselines left by an interrupted run.")
    except Exception as exc:
        print(f"Could not check staged page baselines ({type(exc).__name__})")
    print("Running page content monitoring (up to 8 pages)…")
    pm_status: dict = {}
    page_changes = safe_page_changes(
        rows,
        page_snapshot_dir,
        own_url=own_url,
        monitor_urls=monitor_urls,
        status=pm_status,
    )
    pages_all = [p for r in page_changes for p in (r.get("pages") or [])]
    changed_count = sum(1 for r in page_changes if r.get("has_changes"))
    print(f"Page monitoring: {changed_count} watched host(s) had content changes")

    out_root.mkdir(parents=True, exist_ok=True)
    html = out_root / f"watchdog_{list_name}_{today}.html"
    partial = partial_coverage(new_records)
    gaps = coverage_notes(partial, pm_status, pages_all, bool(warn_status.get("failed")))

    if prior is None:
        events = []
        baseline_date = None
        print(f"First scan for watchlist '{list_name}' - baseline will be saved to {snap_path}")
        write_first_brief_html(
            new_records,
            list_name=list_name,
            cohort_label=cohort_label,
            new_date=today,
            path=html,
            brand_line=brand_line,
            page_changes=page_changes,
            gaps=gaps,
        )
    else:
        baseline_date = prior["date"]
        warn_seen = load_warn_seen(history_root, list_name, before=today) if warn_records else None
        events = diff_snapshots(prior["records"], new_records)
        if warn_records:
            layoffs_ev = layoff_events(new_records, warn_records, since=baseline_date,
                                       seen=warn_seen)
            if layoffs_ev:
                events.extend(layoffs_ev)
                print(f"Layoff signal: {len(layoffs_ev)} WARN notice(s) matched the cohort")
        if warn_records:
            sev_order = {"major": 0, "notable": 1, "info": 2}
            events.sort(key=lambda e: (sev_order.get(e["severity"], 9), e["company_name"]))
        print(f"Diffed {baseline_date} → {today}: {len(events)} events")
        write_briefing_html(
            events,
            list_name=list_name,
            cohort_label=cohort_label,
            old_date=baseline_date,
            new_date=today,
            old_records=prior["records"],
            new_records=new_records,
            path=html,
            brand_line=brand_line,
            page_changes=page_changes,
            gaps=gaps,
        )

    save_events(history_root, list_name, today, events, baseline_date)

    # Persist the latest page changes for tools that want them (the digest gets
    # them from the run result).
    # Always rewrite, including an empty list, so stale citations never linger.
    try:
        _atomic_write(history_root / list_name / "page_changes_latest.json",
                      json.dumps(page_changes, indent=2))
    except Exception as exc:
        print(f"page_changes persist failed ({exc}); briefing still written")

    md = out_root / f"watchdog_{list_name}_{today}.md"
    unreachable, scanned = scan_coverage(new_records)
    if unreachable:
        print(f"Scan coverage: {scanned}/{len(new_records)} domains responded; "
              f"{len(unreachable)} did not ({', '.join(u['domain'] for u in unreachable)})")
    if partial:
        print(f"Some checks failed and kept last run's values: {', '.join(partial)}")
    write_changelog_md(
        events,
        list_name=list_name,
        cohort_label=cohort_label,
        old_date=baseline_date or "(none)",
        new_date=today,
        path=md,
        unreachable_domains=unreachable,
        scanned=scanned,
        partial=partial,
        baseline=prior is None,
    )

    from page_monitor import citations
    digest_inputs = {
        "first_run": prior is None,
        "unreachable": [u["domain"] for u in unreachable],
        "partial": partial,
        "warn_feed_failed": bool(warn_status.get("failed")),
        "page_citations": citations(page_changes),
        "page_monitor": {"failed": bool(pm_status.get("failed")),
                         "checked": len(pages_all),
                         "errors": sum(1 for p in pages_all if p.get("status") == "error")},
    }
    # Saved before the snapshot becomes the new baseline, so a run that stops
    # right after can still rebuild exactly this digest (digest.py recovery).
    _atomic_write(history_root / list_name / "events" / f"{today}.digest.json", json.dumps(digest_inputs))
    try:
        import page_monitor
        page_monitor.mark_staged(history_root / list_name, today, run_id)
    except Exception as exc:
        print(f"Could not mark staged page baselines ({type(exc).__name__})")
    if prior is None:
        # Written before the snapshot is published, so the first day always
        # has its fixed baseline even if the run stops in between.
        _atomic_write(history_dir(history_root, list_name) / FIRST_BASELINE,
                      snapshot_body(list_name, today, baseline_records(new_records), run_id))
    snap_path = save_snapshot(history_root, list_name, today, baseline_records(new_records), run_id=run_id)
    if warn_records:
        save_warn_seen(history_root, list_name, new_records, warn_records,
                       load_warn_seen(history_root, list_name), today=today)
    # Promoting staged baselines on a same-day rerun keeps the earlier day's
    # baseline: each staged page file carries it as "prior" (page_monitor).
    try:
        import page_monitor
        page_monitor.commit_pending(history_root / list_name)
    except Exception as exc:
        print(f"Page baselines not updated ({type(exc).__name__}); next run compares with the old ones")

    return {
        **{k: v for k, v in digest_inputs.items() if k != "first_run"},
        "snapshot": str(snap_path),
        "changelog_md": str(md),
        "briefing_html": str(html),
        "events": len(events),
    }


def run_replay(old_path: Path, new_path: Path, *, out_root: Path,
               cohort_label: str, brand_line: str) -> dict:
    """Replay a diff between two saved snapshots without re-scanning."""
    old = load_snapshot(old_path)
    new = load_snapshot(new_path)
    events = diff_snapshots(old["records"], new["records"])
    out_root.mkdir(parents=True, exist_ok=True)

    md = out_root / f"watchdog_replay_{new['date']}.md"
    replay_unreachable, replay_scanned = scan_coverage(new["records"])
    write_changelog_md(
        events,
        list_name=new.get("list_name", "replay"),
        cohort_label=cohort_label,
        old_date=old["date"],
        new_date=new["date"],
        path=md,
        unreachable_domains=replay_unreachable,
        scanned=replay_scanned,
    )

    html = out_root / f"watchdog_replay_{new['date']}.html"
    write_briefing_html(
        events,
        list_name=new.get("list_name", "replay"),
        cohort_label=cohort_label,
        old_date=old["date"],
        new_date=new["date"],
        old_records=old["records"],
        new_records=new["records"],
        path=html,
        brand_line=brand_line,
    )

    return {
        "changelog_md": str(md),
        "briefing_html": str(html),
        "events": len(events),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
# Per-watchlist config
# ---------------------------------------------------------------------------
# Replaces the growing pile of CLI flags with one file per watchlist:
#
#     python3 gambit/watchdog.py --config examples/config.json
#
# JSON keeps it stdlib-only; the file is a flat dict of the same keys the
# flags already take.
#
# Recognized keys (every one optional except `csv`):
#
#     csv           path to the watchlist CSV, relative to the config file
#     list_name        snapshot namespace; defaults to the config filename stem
#     cohort_label  label printed on the brief          (flag: --cohort)
#     brand_line    footer brand string                 (flag: --brand)
#     history       history root                        (flag: --history)
#     out           output directory                    (flag: --out)
#     warn_feed     WARN Act feed path or URL           (flag: --warn-feed)
#     own_url    your own site (owned slot on the page-diff list)
#     monitor_urls  optional pinned public/category pages (capped with the rest)
#
# Delivery and schedule are set with environment variables for digest.py
# (see README), not in this file.

CONFIG_KEYS = {
    "csv", "list_name", "cohort_label", "brand_line", "history", "out",
    "warn_feed", "own_url", "monitor_urls",
}


def load_list_config(path: Path) -> dict:
    """Read and validate a per-watchlist config. Raises ValueError on a bad file.

    Paths inside the config resolve relative to the config file, so
    `examples/config.json` can say `"csv": "watchlist.csv"` and be moved as a unit.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"config not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from None

    if not isinstance(raw, dict):
        raise ValueError(f"{path} must contain a JSON object, got {type(raw).__name__}")

    unknown = set(raw) - CONFIG_KEYS
    if unknown:
        raise ValueError(
            f"{path}: unknown key(s) {', '.join(sorted(unknown))}. "
            f"Recognized: {', '.join(sorted(CONFIG_KEYS))}"
        )

    cfg = dict(raw)
    cfg.setdefault("list_name", path.stem)

    if not cfg.get("csv"):
        raise ValueError(f"{path}: 'csv' is required")

    # Relative paths resolve against the config's own directory.
    base = path.parent
    for key in ("csv", "history", "out", "warn_feed"):
        if key == "warn_feed" and str(cfg.get(key) or "").lower().startswith(("http://", "https://")):
            continue
        if cfg.get(key) and not Path(cfg[key]).is_absolute():
            cfg[key] = str((base / cfg[key]).resolve())

    if not valid_list_name(str(cfg["list_name"])):
        raise ValueError(f"{path}: 'list_name' must be 1 to 64 characters of a-z, 0-9, _ or -")

    cfg["own_url"] = (cfg.get("own_url") or "").strip() if isinstance(cfg.get("own_url"), str) else ""
    monitor_urls = cfg.get("monitor_urls") or []
    if isinstance(monitor_urls, str):
        monitor_urls = [monitor_urls]
    if not isinstance(monitor_urls, list) or any(not isinstance(u, str) for u in monitor_urls):
        raise ValueError(f"{path}: 'monitor_urls' must be a list of URL strings")
    cfg["monitor_urls"] = [u.strip() for u in monitor_urls if u.strip()]

    return cfg


def main() -> int:
    os.umask(0o077)  # snapshots and briefs are private to the user running Gambit
    p = argparse.ArgumentParser(description="AI Readiness watchdog - change monitoring")
    p.add_argument("csv", nargs="?", help="CSV of domains to watch")
    p.add_argument("--config", help="JSON config file (see examples/config.json). "
                                    "Explicit flags override its values.")
    p.add_argument("--name", dest="list_name", default="mine", help="Watchlist name: the folder its history is kept in (same default as GAMBIT_LIST_NAME)")
    p.add_argument("--history", default="history", help="History root directory")
    p.add_argument("--out", default="output", help="Output directory for briefing files")
    p.add_argument("--cohort", default="Watchlist", help="Cohort label for reports")
    p.add_argument("--brand", default="Gambit · AI readiness watch")
    p.add_argument("--replay", help="Diff two saved snapshots without re-scanning (old path)")
    p.add_argument("--against", help="New snapshot path for replay mode")
    p.add_argument("--warn-feed", dest="warn_feed",
                   help="Path or URL to a WARN Act layoff feed (JSON/CSV) for the layoff signal")
    p.add_argument("--own-url", dest="own_url", default="",
                   help="Your own site (owned slot on the capped page-diff list)")
    p.add_argument("--monitor-url", dest="monitor_urls", action="append", default=[],
                   help="Pinned public/category page to watch (repeatable; capped)")
    args = p.parse_args()

    # Config supplies defaults; an explicitly-passed flag always wins, so a
    # config file never makes a command line mean something other than it says.
    if args.config:
        try:
            cfg = load_list_config(Path(args.config))
        except ValueError as exc:
            p.error(str(exc))
        supplied = {a.split("=", 1)[0] for a in sys.argv[1:] if a.startswith("--")}
        for flag, key, default in (
            ("--cohort", "cohort_label", "Watchlist"),
            ("--brand", "brand_line", "Gambit · AI readiness watch"),
            ("--history", "history", "history"),
            ("--out", "out", "output"),
            ("--warn-feed", "warn_feed", None),
            ("--name", "list_name", "mine"),
            ("--own-url", "own_url", ""),
        ):
            dest = {"--cohort": "cohort", "--brand": "brand",
                    "--warn-feed": "warn_feed", "--name": "list_name",
                    "--own-url": "own_url"}.get(flag, flag[2:])
            if flag not in supplied and cfg.get(key) is not None:
                setattr(args, dest, cfg[key])
        if "--monitor-url" not in supplied and cfg.get("monitor_urls"):
            args.monitor_urls = list(cfg["monitor_urls"])
        if not args.csv:
            args.csv = cfg["csv"]

    history_root = Path(args.history)
    out_root = Path(args.out)

    if args.replay and args.against:
        result = run_replay(
            Path(args.replay),
            Path(args.against),
            out_root=out_root,
            cohort_label=args.cohort,
            brand_line=args.brand,
        )
        print(json.dumps(result, indent=2))
        return 0

    if not args.csv:
        p.error("Provide a CSV watchlist, a --config, or --replay old --against new")

    try:
        result = _run_cli(args, history_root, out_root)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2
    print(json.dumps(result, indent=2))
    return 0


def _run_cli(args, history_root: Path, out_root: Path) -> dict:
    return run_watchdog(
        Path(args.csv),
        list_name=args.list_name,
        history_root=history_root,
        out_root=out_root,
        cohort_label=args.cohort,
        brand_line=args.brand,
        warn_feed=args.warn_feed,
        own_url=getattr(args, "own_url", "") or "",
        monitor_urls=getattr(args, "monitor_urls", None) or None,
    )


if __name__ == "__main__":
    sys.exit(main())
