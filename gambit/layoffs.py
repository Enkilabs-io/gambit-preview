"""
layoffs.py - WARN Act layoff-signal ingestion for the watchdog.

WARN Act layoff notices for the watchdog. Under the US WARN Act,
employers must file *public* notices ~60 days before a mass layoff or plant
closing. Those filings are a confirmed, dated, leading indicator of
contraction - far stronger than inferring layoffs from disappearing job posts -
and they are public records, so ingesting them is clean.

This module is pure data + matching:
  - `load_warn_feed(source)`   - read a normalized WARN feed (JSON or CSV) from a
                                 local path or an HTTP URL. Column names are
                                 mapped defensively so most aggregator exports
                                 (WARN Firehose, layoffdata.com, state feeds)
                                 work without edits.
  - `normalize_company(name)`  - strip legal suffixes/punctuation for matching.
  - `find_matches(cohort, warn_records, ...)` - match filings to the watched
                                 companies by company name, conservatively (to
                                 avoid false positives), with recency + size
                                 filters. Returns match dicts.

`watchdog.py` owns the event vocabulary: it wraps these matches into
`layoff_notice` events (see EVENT_CATALOG) so the record stays the single source
of truth. No new dependencies (stdlib + requests). Every failure degrades to an
empty list - a bad feed never breaks a watchdog run.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime

try:
    import requests
except Exception:  # pragma: no cover
    requests = None  # type: ignore

# Legal suffixes / filler tokens stripped before matching a company name.
_SUFFIXES = {
    "inc", "incorporated", "llc", "l.l.c", "corp", "corporation", "co",
    "company", "ltd", "limited", "lp", "llp", "plc", "group", "holdings",
    "holding", "the", "and", "&", "usa", "us", "na", "intl", "international",
}

# Feed column aliases → normalized field.
_FIELD_ALIASES = {
    "company": ["company", "employer", "company_name", "organization", "org", "name", "employer_name"],
    "state": ["state", "st", "state_code"],
    "notice_date": ["notice_date", "date_received", "received_date", "warn_date",
                    "date", "notice_dt", "received", "date_of_notice"],
    "effective_date": ["effective_date", "layoff_date", "effective", "separation_date",
                       "closing_date", "layoff_start", "effective_dt"],
    "employees": ["employees", "affected", "num_employees", "employees_affected",
                  "workers", "impact", "number_of_employees", "num_affected", "total_employees"],
    "location": ["location", "city", "address", "region", "county", "city_name"],
}


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def normalize_company(name: str) -> str:
    """Lowercase, drop punctuation and legal suffixes, collapse whitespace."""
    if not name:
        return ""
    s = re.sub(r"[^\w\s&]", " ", str(name).lower())
    tokens = [t for t in s.split() if t and t not in _SUFFIXES]
    return " ".join(tokens)


def _tokens(norm: str) -> set:
    return {t for t in norm.split() if t}


# Words too common to identify a company on their own. A cohort name made only
# of these (for example "Health Systems") must match exactly, never by subset.
_GENERIC = {
    "health", "healthcare", "systems", "system", "partners", "services", "service",
    "solutions", "group", "global", "national", "american", "united", "first",
    "technologies", "technology", "tech", "software", "capital", "financial",
    "energy", "medical", "management", "consulting", "associates", "enterprises",
    "industries", "labs", "network", "networks", "digital", "data", "media",
    "retail", "logistics", "staffing", "foods", "bank", "insurance", "motors",
}


def _company_matches(cohort_norm: str, warn_norm: str, fuzzy: bool = True) -> bool:
    """Conservative company match. Exact normalized equality always matches.
    With `fuzzy`, the WARN filer may carry extra words ("Acme Software" filing
    for the watched "Acme"), but only when EVERY word of the watched company's
    name appears in the filer's name and at least one of those words is
    distinctive (len >= 4 and not a generic word like "health" or "partners").
    The reverse never matches: a short filer name such as "Harbor Inc" does not
    match the watched "Harbor Vale LLP"."""
    if not cohort_norm or not warn_norm:
        return False
    if cohort_norm == warn_norm:
        return True
    if not fuzzy:
        return False
    tc, tw = _tokens(cohort_norm), _tokens(warn_norm)
    if not tc or not tw:
        return False
    return tc <= tw and any(len(t) >= 4 and t not in _GENERIC for t in tc)


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------
def _parse_date(value) -> str:
    """Normalize a date value to 'YYYY-MM-DD'. Handles ISO and common US
    M/D/Y formats. Returns '' on failure."""
    if not value:
        return ""
    s = str(value).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]}"
    m = re.match(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", s)
    if m:
        mo, da, yr = int(m[1]), int(m[2]), int(m[3])
        if yr < 100:
            yr += 2000
        try:
            return datetime(yr, mo, da).strftime("%Y-%m-%d")
        except ValueError:
            return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def _to_int(value) -> int:
    try:
        return int(re.sub(r"[^\d]", "", str(value)) or 0)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# Feed loading
# ---------------------------------------------------------------------------
def _norm_key(k) -> str:
    """Normalize a column header so 'Date Received', 'date_received' and
    'date-received' all map to the same alias."""
    return re.sub(r"[\s\-]+", "_", str(k).strip().lower())


def _pick(row: dict, field: str) -> str:
    lower = {_norm_key(k): v for k, v in row.items()}
    for alias in _FIELD_ALIASES[field]:
        if alias in lower and lower[alias] not in (None, ""):
            return lower[alias]
    return ""


def _normalize_row(row: dict) -> dict | None:
    company = str(_pick(row, "company")).strip()
    if not company:
        return None
    return {
        "company": company,
        "normalized": normalize_company(company),
        "state": str(_pick(row, "state")).strip(),
        "notice_date": _parse_date(_pick(row, "notice_date")),
        "effective_date": _parse_date(_pick(row, "effective_date")),
        "employees": _to_int(_pick(row, "employees")),
        "location": str(_pick(row, "location")).strip(),
    }


def parse_warn_text(text: str) -> list[dict]:
    """Parse a WARN feed from raw text (JSON array/object or CSV)."""
    return parse_warn_feed(text)[0]


def parse_warn_feed(text: str) -> tuple[list[dict], bool]:
    """(records, usable). usable is False when the text is not a WARN feed
    Gambit understands: unparseable, no company column, or rows present but
    none with a company. A well-formed empty feed is usable with no records."""
    text = (text or "").lstrip("\ufeff").strip()  # tolerate a BOM from Excel exports
    if not text:
        return [], False
    rows: list | None = None
    # Try JSON first.
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            for key in ("records", "results", "data"):
                if isinstance(data.get(key), list):
                    data = data[key]
                    break
        if isinstance(data, list):
            rows = data
    except Exception:
        rows = None
    if rows is None:
        # Fall back to CSV, which needs a recognizable company column.
        try:
            reader = csv.DictReader(io.StringIO(text))
            headers = {_norm_key(h) for h in (reader.fieldnames or [])}
            if not headers & set(_FIELD_ALIASES["company"]):
                return [], False
            rows = list(reader)
        except Exception:
            return [], False
    out: list[dict] = []
    for r in rows:
        if isinstance(r, dict):
            nr = _normalize_row(r)
            if nr:
                out.append(nr)
    return out, bool(out) or not rows


def load_warn_feed(source: str, session=None, status: dict | None = None) -> list[dict]:
    """Load + normalize a WARN feed from a local path or an http(s) URL.
    If `status` is given, status["failed"] is set when the feed could not be
    read, so callers can report the gap instead of treating it as empty."""
    if not source:
        return []
    status = status if status is not None else {}
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(source)
        clear_creds = parts.scheme.lower() == "http" and (parts.username or parts.password)
    except ValueError:
        clear_creds = False
    if clear_creds:
        # Credentials in a plain-http URL would cross the network in clear text.
        print("WARN feed: refusing to send credentials over plain http; use an https:// URL")
        status["failed"] = True
        return []
    try:
        if source.lower().startswith(("http://", "https://")):
            if requests is None:
                status["failed"] = True
                return []
            if session is None:
                from audit import USER_AGENT
                from netguard import guarded_session
                session = guarded_session(USER_AGENT)
            from netguard import text_capped
            r = session.get(source, timeout=20, stream=True)
            if r.status_code != 200:
                r.close()
                status["failed"] = True
                return []
            text = text_capped(r, 20_000_000)
        else:
            with open(source, "r", encoding="utf-8-sig", errors="replace") as fh:
                text = fh.read(20_000_000)  # same cap as a downloaded feed
    except Exception:
        status["failed"] = True
        return []
    records, usable = parse_warn_feed(text)
    if not usable:
        status["failed"] = True  # reported as a coverage gap, never as "no notices"
    return records


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
def match_key(m: dict) -> str:
    """Stable identity of one matched filing, for the already-reported set."""
    w = m.get("warn") or {}
    return "|".join([m.get("domain", ""), w.get("company", ""),
                     w.get("notice_date", ""), w.get("effective_date", "")])


def find_matches(cohort: list[dict], warn_records: list[dict], *,
                 since: str | None = None, min_employees: int = 0,
                 fuzzy: bool = True, seen: set | None = None) -> list[dict]:
    """Match WARN filings to cohort companies.

    `cohort`     - list of records with `company_name` and `domain`.
    `since`      - only include notices with notice_date > this 'YYYY-MM-DD'
                   (use the prior snapshot date to surface *new* filings).
                   Undated notices are skipped when `since` is given.
    `seen`       - keys (see match_key) of notices already reported. When
                   given, it replaces the `since` date filter: aggregators often
                   publish a filing days or weeks after its notice date, so a
                   late filing is still new, and an undated one is reported once.
    `min_employees` - ignore filings smaller than this.
    Returns a list of {domain, company_name, warn} match dicts, de-duplicated.
    """
    matches: list[dict] = []
    dedup: set = set()
    # Pre-normalize cohort once.
    normed = [(c, normalize_company(c.get("company_name") or c.get("domain") or "")) for c in cohort]
    for w in warn_records:
        if since and seen is None:
            # Strictly after the baseline day: a notice filed on that day was
            # already in the last digest. Undated notices are skipped, because
            # there is no way to tell them from ones already reported and they
            # would otherwise fire every run.
            nd = w.get("notice_date")
            if not nd or nd <= since:
                continue
        if w.get("employees", 0) < min_employees:
            continue
        wn = w.get("normalized") or normalize_company(w.get("company", ""))
        if not wn:
            continue
        for c, cn in normed:
            if not cn or not _company_matches(cn, wn, fuzzy=fuzzy):
                continue
            domain = c.get("domain", "")
            key = (domain, w.get("company", ""), w.get("notice_date", ""),
                   w.get("effective_date", ""))
            if key in dedup:
                continue
            dedup.add(key)
            m = {
                "domain": domain,
                "company_name": c.get("company_name", ""),
                "warn": w,
            }
            if seen is not None and match_key(m) in seen:
                continue
            matches.append(m)
    return matches


def summarize(warn: dict) -> str:
    """Human-readable one-line summary for an event."""
    n = warn.get("employees", 0)
    who = f"{n} employee{'s' if n != 1 else ''}" if n else "workforce"
    where = f" in {warn['location']}" if warn.get("location") else ""
    state = f", {warn['state']}" if warn.get("state") else ""
    eff = f"; effective {warn['effective_date']}" if warn.get("effective_date") else ""
    filed = f" (filed {warn['notice_date']})" if warn.get("notice_date") else ""
    return f"WARN notice: {who}{where}{state}{eff}{filed}"
