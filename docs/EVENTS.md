# Event taxonomy

Reference for all events the watchdog emits, with severity, category, and the condition that triggers each. Source of truth: `EVENT_CATALOG` in `watchdog.py`.

## Severity tiers

| Tier | Meaning | Brief treatment |
|------|---------|-----------------|
| **major** | A top-level signal appeared/disappeared, AI crawler policy changed, or score moved ≥10 points | Red bar, "MAJOR" badge, featured in per-site cards |
| **notable** | Signal enrichment (new schema type, sitemap growth, meta add), or score moved 5-9 points | Amber bar, included in per-site cards |
| **info** | Baseline / administrative events (first scan, dropped from watchlist) | Gray bar, not featured |

## Full catalog

### llms.txt

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `llms_txt_published` | major | Published llms.txt | `has_llms_txt` false → true |
| `llms_txt_removed` | major | Removed llms.txt | `has_llms_txt` true → false |
| `llms_full_published` | notable | Published llms-full.txt | `has_llms_full_txt` false → true |
| `llms_full_removed` | notable | Removed llms-full.txt | `has_llms_full_txt` true → false |

### Schema

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `schema_added` | major | Added Schema.org markup | `has_schema_org` false → true |
| `schema_removed` | major | Removed Schema.org markup | `has_schema_org` true → false |
| `schema_types_added` | notable | New Schema type(s) | `has_schema_org` unchanged, `schema_types` set grew |
| `schema_types_removed` | notable | Dropped Schema type(s) | `has_schema_org` unchanged, `schema_types` set shrank |

### Sitemap

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `sitemap_added` | major | Added XML sitemap | `has_sitemap` false → true |
| `sitemap_removed` | major | Removed XML sitemap | `has_sitemap` true → false |
| `sitemap_grew` | notable | Sitemap URL count grew 20%+ | `sitemap_url_count` increased by ≥20%, when last scan had at least 50 URLs |
| `sitemap_shrank` | notable | Sitemap URL count shrank 20%+ | `sitemap_url_count` decreased by ≥20%, when last scan had at least 50 URLs |

Sitemap counts are compared only like for like: a URL set with a URL set, a sitemap index (counted in child sitemaps, not pages) with an index. A sitemap over the 5 MB read limit is marked truncated, and its count changes are not reported.

### Meta

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `og_added` | notable | Added Open Graph tags | `has_og_tags` false → true |
| `og_removed` | notable | Removed Open Graph tags | `has_og_tags` true → false |
| `meta_desc_added` | notable | Added meta description | `has_meta_description` false → true |
| `meta_desc_removed` | notable | Removed meta description | `has_meta_description` true → false |

### Crawlers

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `robots_added` | major | Added robots.txt | `has_robots_txt` false → true |
| `robots_removed` | major | Removed robots.txt | `has_robots_txt` true → false. Bots that were blocked are then reported as `bots_newly_allowed` in the same run, since without a robots.txt nothing is blocked |
| `bots_newly_blocked` | major | Blocked AI crawler(s) | `blocked_ai_bots` set grew |
| `bots_newly_allowed` | major | Unblocked AI crawler(s) | `blocked_ai_bots` set shrank. A partial Allow such as `Allow: /llms.txt` under `Disallow: /` does not shrink the set; the bot stays blocked |
| `policy_shift` | notable | AI crawler policy shifted | `robots_ai_policy` changed but sets unchanged |

### Score

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `score_up` | major | Score moved up 10+ | `ai_readiness_score` delta >= 10 |
| `score_down` | major | Score moved down 10+ | `ai_readiness_score` delta <= -10 |
| `score_nudge_up` | notable | Score moved up 5-9 | `ai_readiness_score` delta in `[5, 9]` |
| `score_nudge_down` | notable | Score moved down 5-9 | `ai_readiness_score` delta in `[-9, -5]` |
| `priority_shift` | notable | Priority tier changed | `priority` string changed (and not already captured by a major score event) |

### Baseline

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `first_scan` | info | First scan | Domain present in new snapshot but not prior |
| `dropped` | info | Removed from watchlist | Domain present in prior snapshot but not new |

### Hiring

A hiring signal, not an AI-readiness signal - sourced from the
watched site's public ATS board (Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable, BambooHR, Breezy, Personio or Workday, or its schema.org JobPosting data) via `hiring.py`, with a
dateless careers-page scrape as fallback. Fields on the record: `job_count`,
`job_postings` (`[{title, department, location, posted_at}]`), `ats_provider`,
`hiring_velocity_30d`. Sources are documented at the top of `gambit/hiring.py`.

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `jobs_first_seen` | notable | Job listings now visible | `job_count` 0 → >0 |
| `hiring_surge` | major | Hiring surge detected | `job_count` grew by ≥ max(5, 25%) |
| `hiring_drop` | major | Significant role reduction | `job_count` shrank by ≥ max(5, 25%), or a board that had roles now answers with none (a failed fetch never counts), or a known job board was not found on 3 scans in a row (see below) |
| `new_dept_hiring` | notable | Hiring in new department | A `job_postings[].department` value of 2 or more characters appears that was absent last cycle |

A job board that was found before and is not found this week is usually an outage or a
changed page, not a company that closed every role. Gambit keeps last week's hiring data and
lists the site under "Some checks failed" for that run. The count of scans in a row (one per weekly run when scheduled; extra manual runs on other days count too) is saved in
the site's record (`hiring_lost_runs`; a state file without it counts from 0). On the third
scan in a row it gives up: it reports one `hiring_drop` event worded "Hiring source dropped",
clears the saved provider and role count, and stops the "Some checks failed" line, so nothing
repeats the next scan. Finding the board again at any point resets the count, and a scan where
the site cannot be reached at all neither adds to it nor resets it. Per page, at most the first
3 unique job-board links are tried.

Why hiring is tracked: a jump in open roles or a new department can show up
before an announcement.

### Layoffs

WARN Act layoff notices, the counterpart to Hiring - sourced from public **WARN Act** filings
(`layoffs.py`), matched to cohort companies and wrapped by
`watchdog.layoff_events()`. Fed via `GAMBIT_WARN_FEED` (digest) or `watchdog.py --warn-feed <path|url>`.

| Event type | Severity | Label | Triggered when |
|------------|----------|-------|----------------|
| `layoff_notice` | major | WARN layoff notice filed | A WARN filing matches a watched company, not reported before. Each matched filing is remembered in `history/<name>/warn_seen.json`, so a filing an aggregator publishes late is still reported once, and none repeats on a later day (a same-day rerun reports that day's filings again, since it replaces that day's digest). Before that file exists, only filings dated after the previous scan count. Matching is conservative: every word of the watched company's name must appear in the filer's name, and a name made only of generic words (such as "Health Systems") must match exactly |

Under the WARN Act, US employers must file *public* notice ~60 days before a
mass layoff, so a filing is a dated, public signal of contraction that often
appears before the layoff takes effect.

## Event payload shape

All events share the same envelope:

```json
{
  "type": "bots_newly_allowed",
  "category": "Crawlers",
  "severity": "major",
  "label": "Unblocked AI crawler(s)",
  "summary": "Unblocked: ClaudeBot, GPTBot",
  "domain": "northwind.example",
  "company_name": "Northwind Works",
  "score": 44,
  "priority": "Needs Work",
  "extra": { "bots": ["ClaudeBot", "GPTBot"] }
}
```

`extra` is type-specific. Types not listed below (for example `llms_txt_published`; its size is in `summary`) have an empty `extra`. The types that populate `extra` are:

| Event types | `extra` shape |
|-------------|---------------|
| `score_up`, `score_down`, `score_nudge_up`, `score_nudge_down` | `{"from": int, "to": int, "delta": int}` |
| `priority_shift` | `{"from": str, "to": str}` |
| `bots_newly_blocked`, `bots_newly_allowed` | `{"bots": list[str]}` |
| `policy_shift` | `{"from": str, "to": str}` |
| `schema_types_added` | `{"added": list[str]}` |
| `schema_types_removed` | `{"removed": list[str]}` |
| `sitemap_grew`, `sitemap_shrank` | `{"from": int, "to": int}` |
| `jobs_first_seen` | `{"count": int}` |
| `hiring_surge`, `hiring_drop` | `{"from": int, "to": int, "delta": int}` (a dropped source also has `"source_dropped": true`) |
| `new_dept_hiring` | `{"departments": list[str]}` |
| `layoff_notice` | `{"state": str, "notice_date": str, "effective_date": str, "employees": int, "location": str, "source": str}` |

Consumers (briefing feed, dashboard Changes tab) render off `label` + `summary` by default; `extra` is available for deeper UIs.

## Adding a new event type

1. Add a row to `EVENT_CATALOG` in `watchdog.py` (pick a `type`, `sev`, `label`, `cat`).
2. Emit it from `diff_records()` using the `_ev()` helper: `events.append(_ev("your_type", new_record, summary="...", extra={...}))`.
3. Document it in this file, under the appropriate category.
4. No changes needed to `briefing_template.html` or the dashboard - they render any category automatically.
5. Run `make demo` and verify the new event appears where expected.

## Sorting rules

- `watchdog.py::diff_snapshots()` returns events sorted by severity (major, notable, info), then by company name.
- The Markdown changelog groups those events by category (categories in alphabetical order), keeping that order inside each group.
- The HTML brief shows the event feed in that order, plus a per-company section that lists the companies with the most major events first.
