#!/usr/bin/env python3
"""
AI Readiness Audit Tool
=======================
Scans websites for llms.txt adoption, AI bot policies in robots.txt,
structured data, and other signals that indicate whether a site is
ready to be discovered and understood by AI-powered search and assistants
(ChatGPT, Claude, Perplexity, Gemini, etc.).

Use it to:
  - See which sites in a cohort are behind the curve.
  - Rank a watchlist by AI-readiness score.
  - Show concrete gaps in AI-discoverability posture.

Usage:
  python gambit/audit.py examples/watchlist.csv -o output/
"""
from __future__ import annotations

import argparse
import os
import csv
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from pathlib import Path
import clock
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
# One declared user agent for every fetch (audit, hiring, page monitor).
# Override with GAMBIT_USER_AGENT so site owners can identify and reach you.
USER_AGENT = os.environ.get(
    "GAMBIT_USER_AGENT",
    "gambit-core/0.1 (self-hosted AI-readiness scanner)",
).strip() or "gambit-core/0.1 (self-hosted AI-readiness scanner)"
TIMEOUT = 10
MAX_WORKERS = 8  # a small pool; each host is also rate limited
MAX_BODY_BYTES = 500_000  # don't download multi-MB homepages

# Hiring-signal collection (ATS boards → job_count / velocity). Optional and
# fully self-contained in hiring.py; set to False to skip the extra fetches.
COLLECT_HIRING = True
try:
    import hiring as _hiring
except Exception:  # pragma: no cover - hiring is optional, never fatal
    _hiring = None


# AI crawlers / assistant bots - name: friendly vendor label
AI_BOTS: dict[str, str] = {
    "GPTBot": "OpenAI (ChatGPT training)",
    "ChatGPT-User": "OpenAI (ChatGPT browsing)",
    "OAI-SearchBot": "OpenAI (SearchGPT)",
    "ClaudeBot": "Anthropic (Claude training)",
    "Claude-Web": "Anthropic (Claude browsing)",
    "Claude-User": "Anthropic (Claude user-initiated)",
    "Claude-SearchBot": "Anthropic (Claude search)",
    "anthropic-ai": "Anthropic (legacy)",
    "PerplexityBot": "Perplexity",
    "Perplexity-User": "Perplexity (user-initiated)",
    "Google-Extended": "Google (Gemini training)",
    "CCBot": "Common Crawl (many LLMs)",
    "Bytespider": "ByteDance (Doubao)",
    "Applebot-Extended": "Apple Intelligence",
    "cohere-ai": "Cohere",
    "Meta-ExternalAgent": "Meta AI",
    "FacebookBot": "Meta",
}

# Vendor groupings for the AI Visibility Matrix
# (each vendor → list of bots that, if blocked, indicate that vendor is blocked)
AI_VENDORS: dict[str, list[str]] = {
    "ChatGPT":        ["GPTBot", "ChatGPT-User", "OAI-SearchBot"],
    "Claude":         ["ClaudeBot", "Claude-Web", "Claude-User", "Claude-SearchBot", "anthropic-ai"],
    "Perplexity":     ["PerplexityBot", "Perplexity-User"],
    "Gemini":         ["Google-Extended"],
    "Apple Intelligence": ["Applebot-Extended"],
    "Meta AI":        ["Meta-ExternalAgent", "FacebookBot"],
    "Common Crawl":   ["CCBot"],
}

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class DomainAudit:
    domain: str
    company_name: str = ""
    homepage_status: int = 0
    # llms.txt
    has_llms_txt: bool = False
    llms_txt_size: int = 0
    llms_txt_valid: bool = False
    has_llms_full_txt: bool = False
    llms_full_txt_size: int = 0
    # robots.txt
    has_robots_txt: bool = False
    robots_ai_policy: str = ""  # unrestricted | selective | blocks_all_ai | no_robots
    blocked_ai_bots: list = field(default_factory=list)
    allowed_ai_bots: list = field(default_factory=list)
    # sitemap
    has_sitemap: bool = False
    sitemap_url_count: int = 0      # page URLs, or child sitemaps when sitemap_kind == "index"
    sitemap_kind: str = ""          # urlset | index | text | ""
    sitemap_truncated: bool = False  # file over the size cap; count is a lower bound
    # homepage structured data & meta
    has_schema_org: bool = False
    schema_types: list = field(default_factory=list)
    has_og_tags: bool = False
    has_meta_description: bool = False
    # HTTPS
    uses_https: bool = False
    # hiring signals (public job-board data, NOT scored)
    ats_provider: str = ""  # greenhouse | lever | ashby | careers_page | ""
    ats_token: str = ""
    job_count: int = 0
    job_postings: list = field(default_factory=list)  # [{title, department, location, posted_at}]
    # Roles posted in the trailing 30 days. None = UNKNOWN, not zero: the source
    # carries no dates (careers-page scrape) so the number is unknowable. A real
    # 0 means a dated board that genuinely had no recent postings. Never collapse
    # the two - they lead a reader to opposite conclusions about a competitor.
    hiring_velocity_30d: int | None = None
    # 'high' | 'low' | '' - how far job_count can be trusted. 'low' marks sources
    # that scrape visible text and can mistake category tiles for postings, so
    # the watchdog must not diff or fire events off them. See hiring.py.
    hiring_confidence: str = ""
    # score
    ai_readiness_score: int = 0
    priority: str = ""
    findings: list = field(default_factory=list)  # human-readable gaps
    # enrichment for the dashboard
    ai_visibility: dict = field(default_factory=dict)  # vendor -> visible|partial|blocked
    recommended_actions: list = field(default_factory=list)  # [{fix, impact, category}]
    llms_txt_starter: str = ""  # generic llms.txt layout example
    score_breakdown: dict = field(default_factory=dict)  # {signal: points}
    error: str = ""
    # Checks whose fetch failed (network error, 5xx, 429), as opposed to a
    # clean "not there" (404). The weekly diff never reports these as changes.
    failed_checks: list = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def normalize_domain(d: str) -> str:
    """Host (and port, if any) from a watchlist entry. Scheme, user:password,
    path, query and fragment are dropped, so none of them is ever fetched,
    saved or shown."""
    d = (d or "").strip().lower()
    if "://" not in d:
        d = "//" + d
    try:
        p = urlparse(d)
        host = p.hostname or ""
        port = p.port
    except ValueError:
        return ""  # malformed (for example a bad port): rejected, never echoed back
    if host and not host.isascii() and ":" not in host:
        from netguard import ascii_host
        host = ascii_host(host)  # münchen.de -> xn--mnchen-3ya.de
    if not re.fullmatch(r"[a-z0-9._:\[\]-]+", host or ""):
        return ""
    # The host is kept exactly as written: www.example.com and example.com
    # can be different sites.
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def make_session() -> requests.Session:
    from netguard import guarded_session
    s = guarded_session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept": "*/*"})
    return s


# Per-host politeness throttle lives in netguard and runs inside every guarded
# session's adapter, so every request (audit, hiring, page monitoring) is
# spaced out per host. Together with the per-host concurrency limit in
# run_audit it avoids putting load on shared hosting providers.
from netguard import POLITENESS_DELAY, _last_request_at, _polite_wait, _politeness_lock  # noqa: E402,F401


def _note_failure(session, kind: str) -> None:
    """Remember why the last fetch on this session returned None: "transport"
    (DNS, connect, TLS or timeout) or "other" (a refused redirect, too many
    redirects, a slow body). Sessions are per domain, so this is thread safe."""
    try:
        session.last_fetch_failure = kind
    except Exception:
        pass


def _blocked_non_public_in_chain(exc: BaseException | None) -> bool:
    """True when a BlockedNonPublicHost is nested in urllib3 or requests wrappers."""
    from netguard import BlockedNonPublicHost

    if exc is None:
        return False
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, BlockedNonPublicHost):
            return True
        for link in (cur.__cause__, cur.__context__):
            if isinstance(link, BaseException):
                stack.append(link)
        reason = getattr(cur, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        for arg in cur.args:
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


def fetch(url: str, session: requests.Session, retries: int = 2,
          max_bytes: int = MAX_BODY_BYTES) -> requests.Response | None:
    """Fetch url with per-host politeness delay and up to `retries` retries
    on 5xx, timeout, or connection reset.

    Back-off: 1s after first failure, 3s after second. Returns None only after
    all attempts are exhausted, so a single flaky response doesn't permanently
    mark a domain Unreachable. The politeness delay applies to every attempt,
    including retries.
    """
    delays = [1, 3]
    _note_failure(session, "")
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=True, stream=True)
            if r.status_code >= 500 and attempt < retries:
                getattr(r, "close", lambda: None)()
                time.sleep(delays[min(attempt, len(delays) - 1)])
                continue
            import netguard
            # Always closes the response; None means the body took longer than
            # the whole-body deadline (a slow drip): a failed check, not retried.
            got = netguard.drain(r, max_bytes, netguard.BODY_DEADLINE_S, chunk_size=16_384)
            if got is None:
                _note_failure(session, "other")
                return None
            body, total = got
            r._content = body  # type: ignore[attr-defined]
            r._content_consumed = True  # type: ignore[attr-defined]
            r.body_truncated = total >= max_bytes  # type: ignore[attr-defined]
            return r
        except (requests.Timeout, requests.ConnectionError) as exc:
            if _blocked_non_public_in_chain(exc):
                _note_failure(session, "blocked")
                return None
            # Timeouts and resets are transient more often than not - retry.
            if attempt < retries:
                time.sleep(delays[min(attempt, len(delays) - 1)])
        except requests.RequestException as exc:
            # Anything else (bad URL, too many redirects, a refused https to
            # http redirect) is not going to heal on retry - bail immediately.
            # A resolved private or reserved address is noted separately so the
            # scan can say why, instead of a bare failure.
            _note_failure(session, "blocked" if _blocked_non_public_in_chain(exc) else "other")
            return None
    _note_failure(session, "transport")  # timeouts and resets on every attempt
    return None


# ---------------------------------------------------------------------------
# Signal checks
# ---------------------------------------------------------------------------
def check_llms_txt(r: requests.Response | None) -> tuple[bool, int, bool]:
    """Return (present, size_bytes, follows_spec)."""
    if r is None or r.status_code != 200:
        return False, 0, False
    # Many sites return HTML 200 for "soft 404" - detect & reject
    text = r.text[:10_000]
    if "<html" in text.lower()[:500] or "<!doctype html" in text.lower()[:500]:
        return False, 0, False
    # Very short (< 30 bytes) probably not a real file
    size = len(r.content)
    if size < 30:
        return False, size, False
    # Spec: markdown with a # H1, maybe ## sections, and - [title](url) links
    has_h1 = bool(re.search(r"^#\s+\S", text, re.M))
    has_link = bool(re.search(r"^-\s+\[[^\]]+\]\(https?://", text, re.M))
    valid = has_h1 and has_link
    return True, size, valid


def _covers_root(path: str, whole_site: bool = False) -> bool:
    """True when a robots Allow or Disallow path matches the site root ('/').

    '/' and '/*' match every path, including the root, and '/*$' is the same.
    '/$' matches only the root itself (the homepage), so it counts for an Allow
    but is not a whole-site Disallow: pass whole_site=True for a Disallow.
    A narrower path such as '/llms.txt' or '/public/' does not match the root.
    """
    if not path:
        return False
    if path in ("/", "/*", "/*$"):
        return True
    return path == "/$" and not whole_site


def parse_robots(body: str) -> dict[str, str]:
    """Return {bot_name: 'blocks' | 'allows'}. 'blocks' means the bot's
    group (falling back to *) disallows the whole site: a Disallow of / or /*
    and no Allow rule that covers the root. An Allow covers the root when it
    is Allow: / or Allow: /* (Allow: /$ opens only the homepage but still matches
    the root). A partial Allow such as Allow: /llms.txt or Allow: /public/ does
    not cover the root, so the bot stays blocked. Path-level restrictions such
    as Disallow: /private/, and Disallow: /$ (the homepage only), still count
    as 'allows', because the site as a whole is still open to that bot.

    Consecutive User-agent lines share one group (RFC 9309), and user agent
    names are compared case-insensitively."""
    groups: dict[str, list[tuple[str, str]]] = {}
    current: list[str] = []
    last_was_ua = False
    for raw in body.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            ua = value.lower()
            if not last_was_ua:
                current = []
            current.append(ua)
            groups.setdefault(ua, [])
            last_was_ua = True
            continue
        last_was_ua = False
        if key in ("disallow", "allow"):
            for ua in current:
                groups[ua].append((key, value))

    def blocks(ua: str) -> bool | None:
        ua = ua.lower()
        if ua not in groups:
            return None
        rules = groups[ua]
        disallowed = any(k == "disallow" and _covers_root(v, whole_site=True) for k, v in rules)
        # Only an Allow that covers the root (Allow: / or Allow: /*)
        # cancels a whole-site Disallow. A partial Allow such as
        # Allow: /llms.txt or Allow: /public/ leaves the bot blocked.
        allowed_at_root = any(k == "allow" and _covers_root(v) for k, v in rules)
        return disallowed and not allowed_at_root

    policy: dict[str, str] = {}
    for bot in AI_BOTS:
        b = blocks(bot)
        if b is None:
            b = bool(blocks("*"))  # fall back to the wildcard group
        policy[bot] = "blocks" if b else "allows"
    return policy


def check_robots(r: requests.Response | None) -> tuple[bool, str, list, list]:
    if r is None or r.status_code != 200:
        return False, "no_robots", [], list(AI_BOTS.keys())
    text = r.text
    if "<html" in text.lower()[:500]:  # soft-404
        return False, "no_robots", [], list(AI_BOTS.keys())
    policy = parse_robots(text)
    blocked = [b for b, p in policy.items() if p == "blocks"]
    allowed = [b for b, p in policy.items() if p == "allows"]
    if not blocked:
        status = "unrestricted"
    elif len(blocked) == len(AI_BOTS):
        status = "blocks_all_ai"
    else:
        status = "selective"
    return True, status, blocked, allowed


SCHEMA_TYPE_MAX_CHARS = 80  # a schema.org type name is short; longer is hostile or broken
SCHEMA_TYPES_MAX = 20

SITEMAP_MAX_BYTES = 5_000_000  # a full 50,000-URL sitemap fits; larger ones are marked truncated


def sitemap_details(r: requests.Response | None) -> tuple[bool, int, str, bool]:
    """(present, count, kind, truncated). kind is "urlset" (count = page URLs),
    "index" (count = child sitemaps, not pages) or "text" (one URL per line).
    truncated means the file was larger than SITEMAP_MAX_BYTES, so the count
    is a lower bound."""
    if r is None or r.status_code != 200:
        return False, 0, "", False
    text = r.text
    truncated = bool(getattr(r, "body_truncated", False))
    head = text.lower()[:2000]
    if "<html" in head[:500]:
        return False, 0, "", False
    if "<sitemapindex" in head:
        return True, len(re.findall(r"<sitemap[\s>]", text, re.I)), "index", truncated
    if "<urlset" in head:
        return True, len(re.findall(r"<url[\s>]", text, re.I)), "urlset", truncated
    # Plain-text sitemaps (one absolute URL per line) are also valid
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines and all(re.match(r"https?://\S+$", ln) for ln in lines[:50]):
        return True, len(lines), "text", truncated
    return False, 0, "", False


ROBOTS_SITEMAPS_MAX = 3  # sitemaps listed in robots.txt that are tried when /sitemap.xml is absent


def _same_site(host: str, domain: str) -> bool:
    """True when `host` is the watched domain, its www form, or a subdomain of
    it. A watched site cannot point the scanner at someone else's host."""
    def bare(h: str) -> str:
        h = (h or "").lower().rsplit("@", 1)[-1]
        h = h.split(":")[0] if not h.startswith("[") else h
        return h[4:] if h.startswith("www.") else h
    h, d = bare(host), bare(domain)
    return bool(h) and bool(d) and (h == d or h.endswith("." + d))


def robots_sitemap_urls(text: str, domain: str, limit: int = ROBOTS_SITEMAPS_MAX) -> list[str]:
    """`Sitemap:` URLs from a robots.txt body: http(s) only, on the watched
    domain (or a subdomain), no credentials in the URL, de-duplicated, at most
    `limit`. They are fetched through the guarded session like every other
    request."""
    out: list[str] = []
    for line in (text or "").splitlines():
        m = re.match(r"\s*sitemap\s*:\s*(\S+)", line, re.I)
        if not m:
            continue
        url = m.group(1)
        try:
            p = urlparse(url)
            ok = (p.scheme in ("http", "https") and bool(p.hostname) and "@" not in p.netloc
                  and _same_site(p.hostname, domain))
        except ValueError:
            ok = False
        if ok and url not in out:
            out.append(url)
        if len(out) >= limit:
            break
    return out


def sitemap_size_label(count: int, kind: str, truncated: bool) -> str:
    plus = "+" if truncated else ""
    if kind == "index":
        return f"{count:,}{plus} sitemaps (index)"
    return f"{count:,}{plus} URLs"


def check_sitemap(r: requests.Response | None) -> tuple[bool, int]:
    present, count, _, _ = sitemap_details(r)
    return present, count


def check_homepage(r: requests.Response | None) -> tuple[int, bool, list, bool, bool]:
    """Return (status, has_schema, schema_types, has_og, has_meta_desc)."""
    if r is None:
        return 0, False, [], False, False
    if r.status_code != 200:
        return r.status_code, False, [], False, False
    try:
        soup = BeautifulSoup(r.text, "html.parser")
    except Exception:
        return r.status_code, False, [], False, False

    schema_types: list[str] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):  # bad or absurdly nested JSON-LD
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            t = item.get("@type")
            if isinstance(t, list):
                schema_types.extend(str(x) for x in t)
            elif t:
                schema_types.append(str(t))
    for m in soup.find_all(attrs={"itemtype": True}):
        t = str(m.get("itemtype", "")).rsplit("/", 1)[-1]
        if t:
            schema_types.append(t)

    has_og = bool(soup.find("meta", attrs={"property": re.compile(r"^og:", re.I)}))
    desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    has_desc = bool(desc and desc.get("content"))

    # Scraped strings: no control characters, bounded length and count.
    from netguard import clean_text
    cleaned = [clean_text(t, SCHEMA_TYPE_MAX_CHARS) for t in schema_types]
    types = list(dict.fromkeys(t for t in cleaned if t))[:SCHEMA_TYPES_MAX]
    return r.status_code, bool(types), types, has_og, has_desc


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def score_audit(a: DomainAudit) -> tuple[int, str, list[str], dict[str, int]]:
    """Return (score_0_100, priority_tier, findings, score_breakdown).

    Scoring rubric (total 100 pts) - every point is explainable in one sentence:

    Signal               Points  Why it matters
    ─────────────────────────────────────────────────────────────────────────
    llms.txt present        30   Emerging convention aimed at AI tools - highest weight
    llms.txt spec-valid     +5   Bonus: file follows the spec (H1 + link list)
    llms-full.txt present   10   Full-content bundle some AI tools may read
    AI bot policy open      15   robots.txt explicitly allows AI crawlers
    AI bot policy partial   10   Some AI crawlers allowed (partial credit)
    sitemap.xml present     10   Improves AI crawler efficiency and coverage
    Schema.org (JSON-LD)    15   Structured data that machines can parse
    Open Graph tags          5   Social/AI preview quality signal
    Meta description         5   Basic discoverability hygiene
    ─────────────────────────────────────────────────────────────────────────
    Max achievable          95   Scale is 0-100; the weights top out at 95

    The maximum is 95 by design: changing a weight would shift every saved
    score at once and fire score events across a whole watchlist.
    `test_max_achievable_score_is_95` pins this.

    Priority tiers (describe the gap, not the company):
      Critical Gap   0-34   Missing 2+ foundational signals
      Needs Work    35-64   Partial implementation; watchdog will catch regressions
      AI-Ready      65-84   Solid foundation; the weekly diff watches for regressions
      Best-in-Class 85-100  Exemplary - use as benchmark in cohort reports
    """
    score = 0
    findings: list[str] = []
    breakdown: dict[str, int] = {}

    # llms.txt - 30 pts base + 5 pt spec-valid bonus
    if a.has_llms_txt:
        score += 30; breakdown["llms.txt (present)"] = 30
        if a.llms_txt_valid:
            score += 5; breakdown["llms.txt (spec-valid)"] = 5
        else:
            breakdown["llms.txt (spec-valid)"] = 0
            findings.append("llms.txt exists but fails spec - missing H1 or link list; AI crawlers may ignore it")
    else:
        breakdown["llms.txt (present)"] = 0
        breakdown["llms.txt (spec-valid)"] = 0
        findings.append("No llms.txt - no curated map of the site for language models")

    # llms-full.txt - 10 pts
    if a.has_llms_full_txt:
        score += 10; breakdown["llms-full.txt"] = 10
    else:
        breakdown["llms-full.txt"] = 0
        findings.append("No llms-full.txt - no single-file content bundle")

    # AI bot policy - 15 / 10 / 0 pts
    if a.robots_ai_policy == "unrestricted":
        score += 15; breakdown["AI bot policy"] = 15
    elif a.robots_ai_policy == "selective":
        score += 10; breakdown["AI bot policy"] = 10
        findings.append(
            "robots.txt selectively blocks AI bots: "
            + ", ".join(a.blocked_ai_bots[:4])
            + ("…" if len(a.blocked_ai_bots) > 4 else "")
        )
    elif a.robots_ai_policy == "blocks_all_ai":
        breakdown["AI bot policy"] = 0
        findings.append("robots.txt blocks all major AI crawlers - they are asked not to crawl the site")
    else:
        breakdown["AI bot policy"] = 0
        findings.append("No robots.txt - AI crawlers receive no guidance (assumed allowed, but unverified)")

    # sitemap.xml - 10 pts
    if a.has_sitemap:
        score += 10; breakdown["sitemap.xml"] = 10
    else:
        breakdown["sitemap.xml"] = 0
        findings.append("No sitemap.xml - crawlers have to find pages through links")

    # Schema.org - 15 pts
    if a.has_schema_org:
        score += 15; breakdown["Schema.org"] = 15
    else:
        breakdown["Schema.org"] = 0
        findings.append("No Schema.org JSON-LD - no machine-readable facts about the organization")

    # Open Graph - 5 pts (reduced from 10; hygiene signal, not foundational)
    if a.has_og_tags:
        score += 5; breakdown["Open Graph"] = 5
    else:
        breakdown["Open Graph"] = 0
        findings.append("Missing Open Graph tags - link previews fall back to guesses")

    # Meta description - 5 pts (reduced from 10; hygiene signal)
    if a.has_meta_description:
        score += 5; breakdown["Meta description"] = 5
    else:
        breakdown["Meta description"] = 0
        findings.append("Missing meta description - basic discoverability gap")

    score = max(0, min(100, score))

    # Priority tier - describes the size of the gap
    if score < 35:
        priority = "Critical Gap"
    elif score < 65:
        priority = "Needs Work"
    elif score < 85:
        priority = "AI-Ready"
    else:
        priority = "Best-in-Class"       # benchmark domain for the cohort

    return score, priority, findings, breakdown


# ---------------------------------------------------------------------------
# Enrichment - AI visibility, recommendations, llms.txt starter
# ---------------------------------------------------------------------------
def compute_ai_visibility(a: DomainAudit) -> dict[str, str]:
    """Return {vendor_name: 'visible'|'partial'|'blocked'|'unknown'}, read
    from robots.txt rules only (crawler permission, not proof of indexing).

    A vendor is BLOCKED if ALL of its bots are in blocked_ai_bots.
    PARTIAL if some are blocked. VISIBLE if none, or if the site has no
    robots.txt (crawlers default to allowed). UNKNOWN when robots.txt could
    not be checked (the site or the request failed).
    """
    if a.error or "robots" in (a.failed_checks or []):
        return {v: "unknown" for v in AI_VENDORS}
    if not a.has_robots_txt:
        # No robots = default-allow in crawler-land, but it's also a gap.
        # Tag as "visible (default)" - the matrix cell will render it as
        # a soft green.
        return {v: "visible" for v in AI_VENDORS}
    blocked = set(a.blocked_ai_bots)
    out: dict[str, str] = {}
    for vendor, bots in AI_VENDORS.items():
        blocked_count = sum(1 for b in bots if b in blocked)
        if blocked_count == 0:
            out[vendor] = "visible"
        elif blocked_count == len(bots):
            out[vendor] = "blocked"
        else:
            out[vendor] = "partial"
    return out


ACTIONS = [
    # (trigger_fn, observation about the watched site, impact, category)
    (lambda a: not a.has_llms_txt,
     "No /llms.txt found, so there is no curated map of the site's key pages for AI tools that read one (an emerging convention)",
     "high", "llms.txt"),
    (lambda a: a.has_llms_txt and not a.llms_txt_valid,
     "The llms.txt does not follow the spec format (needs an H1 title and a - [title](url) link list)",
     "medium", "llms.txt"),
    (lambda a: not a.has_llms_full_txt,
     "No /llms-full.txt found, so there is no single-file bundle of key content for LLM ingestion",
     "medium", "llms-full.txt"),
    (lambda a: a.robots_ai_policy == "blocks_all_ai",
     "robots.txt blocks every AI crawler, including the bots behind assistants such as ChatGPT, Claude and Perplexity",
     "critical", "robots.txt"),
    (lambda a: a.robots_ai_policy == "selective",
     "robots.txt blocks some AI bots, and some of the blocked bots power widely used assistants",
     "medium", "robots.txt"),
    (lambda a: not a.has_robots_txt,
     "No robots.txt found, so there is no explicit policy for AI crawlers",
     "medium", "robots.txt"),
    (lambda a: not a.has_sitemap,
     "No sitemap.xml found at the standard location, so AI crawlers have no sitemap there to find the site's pages",
     "low", "sitemap"),
    (lambda a: not a.has_schema_org,
     "No Schema.org JSON-LD markup found on the homepage (such as Organization, WebSite, Product or LocalBusiness)",
     "high", "schema"),
    (lambda a: not a.has_og_tags,
     "Open Graph meta tags (og:title, og:description, og:image) are missing; link previews and some AI tools may read them",
     "low", "meta"),
    (lambda a: not a.has_meta_description,
     "The homepage has no <meta name=\"description\"> tag",
     "low", "meta"),
]


def compute_recommendations(a: DomainAudit) -> list[dict]:
    impact_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    out = []
    for trigger, fix, impact, cat in ACTIONS:
        if trigger(a):
            out.append({"fix": fix, "impact": impact, "category": cat})
    out.sort(key=lambda x: impact_order[x["impact"]])
    return out


def compute_ai_visibility_score(a: DomainAudit) -> tuple[int, int]:
    """Return (visible_vendor_count, total_vendor_count) for hero framing."""
    vis = a.ai_visibility or compute_ai_visibility(a)
    visible = sum(1 for v in vis.values() if v == "visible")
    return visible, len(vis)


def compute_llms_txt_starter(a: DomainAudit) -> str:
    """A generic llms.txt layout, shown as a template for your own site
    (placeholders only; it is the same for every watched site)."""
    name = "Your Company"
    domain = "example.com"
    lines = [
        f"# {name}",
        "",
        f"> {name} - replace this paragraph with a one-sentence summary "
        f"of what you do, who you serve, and where you're based.",
        "",
        "## About",
        f"- [Overview](https://{domain}/about)",
        f"- [Leadership & team](https://{domain}/team)",
        f"- [Locations](https://{domain}/locations)",
        "",
        "## Products and services",
        f"- [Main offering](https://{domain}/products)",
        f"- [Pricing or plans](https://{domain}/pricing)",
        f"- [Who we serve](https://{domain}/customers)",
        "",
        "## Insights & thought leadership",
        f"- [Articles & publications](https://{domain}/insights)",
        f"- [News](https://{domain}/news)",
        f"- [Events & webinars](https://{domain}/events)",
        "",
        "## Contact",
        f"- [Contact us](https://{domain}/contact)",
        f"- [Careers](https://{domain}/careers)",
        "",
        "## Optional",
        f"- [Press kit](https://{domain}/press)",
    ]
    return "\n".join(lines)


def enrich_audit(a: DomainAudit) -> None:
    """Compute the dashboard-support fields in place."""
    a.ai_visibility = compute_ai_visibility(a)
    a.recommended_actions = compute_recommendations(a)
    a.llms_txt_starter = compute_llms_txt_starter(a)
    

def _refused_message() -> str:
    return (
        "Refused: the site or a redirect resolves to a private or reserved address. "
        "Only on a trusted fake-IP or private network, see GAMBIT_ALLOW_PRIVATE_NETWORKS "
        "under Troubleshooting in the README."
    )


# ---------------------------------------------------------------------------
# Per-domain runner
# ---------------------------------------------------------------------------
def audit_domain(domain: str, company_name: str = "",
                 ats_provider: str = "", ats_token: str = "") -> DomainAudit:
    d = normalize_domain(domain)
    a = DomainAudit(domain=d, company_name=company_name)
    session = make_session()
    try:
        hp = fetch(f"https://{d}/", session)
        if hp is not None:
            a.uses_https = True
        else:
            # Plain HTTP only when HTTPS cannot be reached at all (DNS, connect,
            # TLS, timeout). A refused HTTPS to HTTP redirect or a redirect
            # loop is an answer, never a reason to scan the site over HTTP.
            failure = getattr(session, "last_fetch_failure", "transport")
            if failure == "blocked":
                a.error = _refused_message()
                return a
            if failure != "transport":
                a.error = "HTTPS request failed (not retried over HTTP)"
                return a
            hp = fetch(f"http://{d}/", session)
            if hp is None:
                failure = getattr(session, "last_fetch_failure", "transport")
                if failure == "blocked":
                    a.error = _refused_message()
                else:
                    a.error = "Unreachable (timeout or DNS)"
                return a
        if hp.status_code >= 500 or hp.status_code == 429:
            # A temporary server error is a scan gap, not a site with no signals.
            a.homepage_status = hp.status_code
            a.error = f"Temporary error (HTTP {hp.status_code})"
            return a

        base = f"https://{d}" if a.uses_https else f"http://{d}"
        homepage_ok = hp.status_code == 200
        if homepage_ok:
            a.homepage_status, a.has_schema_org, a.schema_types, a.has_og_tags, a.has_meta_description = check_homepage(hp)
        else:
            # 401/403/404 and friends (often a firewall starting to block the
            # scanner) say nothing about the real page: a failed homepage
            # check that keeps last run's structured-data values.
            a.homepage_status = hp.status_code
            a.failed_checks.append("homepage")
        def get(path: str, check: str, max_bytes: int = MAX_BODY_BYTES):
            r = fetch(f"{base}{path}", session, max_bytes=max_bytes)
            # No answer, a server error, rate limiting or an access denial says
            # nothing about whether the file exists: a scan gap, not "absent".
            if r is None or r.status_code >= 500 or r.status_code in (401, 403, 429):
                a.failed_checks.append(check)
            return r

        a.has_llms_txt, a.llms_txt_size, a.llms_txt_valid = check_llms_txt(get("/llms.txt", "llms_txt"))
        a.has_llms_full_txt, a.llms_full_txt_size, _ = check_llms_txt(get("/llms-full.txt", "llms_full_txt"))
        robots_r = get("/robots.txt", "robots")
        a.has_robots_txt, a.robots_ai_policy, a.blocked_ai_bots, a.allowed_ai_bots = check_robots(robots_r)
        sm = sitemap_details(get("/sitemap.xml", "sitemap", SITEMAP_MAX_BYTES))
        if not sm[0] and a.has_robots_txt and "sitemap" not in a.failed_checks:
            # /sitemap.xml is cleanly absent: try the sitemaps robots.txt lists
            # (a few, same size cap). A failed fetch is a gap, not "no sitemap".
            for url in robots_sitemap_urls(robots_r.text, d):
                r2 = fetch(url, session, max_bytes=SITEMAP_MAX_BYTES)
                if r2 is None or r2.status_code >= 500 or r2.status_code in (401, 403, 429):
                    a.failed_checks.append("sitemap")
                    break
                # A redirect may have left the watched site: that body is not
                # this site's sitemap, so it is treated as absent.
                final_host = urlparse(str(getattr(r2, "url", "") or url)).hostname
                if not _same_site(final_host or "", d):
                    continue
                found = sitemap_details(r2)
                if found[0]:
                    sm = found
                    break
        a.has_sitemap, a.sitemap_url_count, a.sitemap_kind, a.sitemap_truncated = sm

        a.ai_readiness_score, a.priority, a.findings, a.score_breakdown = score_audit(a)

        # Hiring signals (public job boards; does not affect the score). Sourced
        # from the domain's ATS board via hiring.collect_hiring, reusing the
        # homepage HTML we already have so the common case adds no extra fetch.
        if COLLECT_HIRING and _hiring is not None:
            try:
                h = _hiring.collect_hiring(d, session, homepage_html=hp.text if homepage_ok else "",
                                           override_provider=ats_provider,
                                           override_token=ats_token,
                                           scheme="https" if a.uses_https else "http")
                a.ats_provider = h.get("ats_provider", "")
                a.ats_token = h.get("ats_token", "")
                a.job_count = h.get("job_count", 0)
                a.job_postings = h.get("job_postings", [])
                # No `or 0` default here: None is meaningful (unknown) and must
                # survive all the way to the writers. See the field comment.
                a.hiring_velocity_30d = h.get("hiring_velocity_30d")
                # Older result shapes may lack this field, so derive it if absent.
                a.hiring_confidence = h.get("hiring_confidence") or \
                    _hiring.hiring_confidence(h.get("ats_provider", ""))
                if h.get("hiring_gap"):
                    # A job board answered with a malformed reply: a scan gap,
                    # so the last good hiring data is kept (see carry_forward).
                    a.failed_checks.append("hiring")
            except Exception:
                a.failed_checks.append("hiring")  # never let hiring collection fail an audit

        enrich_audit(a)
    except Exception as exc:
        a.error = _safe_error(exc)
    return a


def _safe_error(exc: BaseException) -> str:
    from netguard import safe_error
    return safe_error(exc)


def run_audit(rows: list[dict], workers: int = MAX_WORKERS) -> list[DomainAudit]:
    # Per-host semaphore - max 2 concurrent scans of the same hostname
    # (keyed by the lower-cased name with a leading "www." removed). It does
    # not group different hostnames that share an IP address.
    _host_locks: dict[str, threading.Semaphore] = {}
    _lock_registry = threading.Lock()

    def _host_sem(domain: str) -> threading.Semaphore:
        host = domain.lower().split("/")[0].removeprefix("www.")
        with _lock_registry:
            if host not in _host_locks:
                _host_locks[host] = threading.Semaphore(2)
            return _host_locks[host]

    def _audit_with_throttle(domain: str, company: str,
                             ats_provider: str = "", ats_token: str = "") -> DomainAudit:
        sem = _host_sem(domain)
        with sem:
            return audit_domain(domain, company, ats_provider, ats_token)

    results: list[DomainAudit] = []
    start = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {
            ex.submit(_audit_with_throttle, r["domain"], r.get("company_name", ""),
                      r.get("ats_provider", ""), r.get("ats_token", "")): r
            for r in rows
        }
        for i, fut in enumerate(as_completed(futures), 1):
            row = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = DomainAudit(
                    domain=normalize_domain(row["domain"]), company_name=row.get("company_name", ""),
                    error=_safe_error(exc),
                )
            results.append(res)
            flag = "!" if res.error else " "
            print(f"[{i:>3}/{len(rows)}]{flag} {res.domain:<32} "
                  f"score={res.ai_readiness_score:>3}  "
                  f"llms.txt={'Y' if res.has_llms_txt else '.'}  "
                  f"robots={res.robots_ai_policy:<15}  "
                  f"schema={'Y' if res.has_schema_org else '.'}")
    print(f"\nCompleted in {time.time() - start:.1f}s")

    return results


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------
def _xlsx_safe(v):
    """Neutralize spreadsheet formula injection from scraped text.

    A string cell that starts with =, +, -, @ (after any leading whitespace), or
    with a tab or CR, would be evaluated as a formula by Excel or LibreOffice,
    so it is stored as plain text instead.
    """
    if isinstance(v, str):
        # Control characters that a .xlsx file cannot hold (a hostile site can
        # put one in a JSON-LD type) would make openpyxl raise and abort the run.
        from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
        v = ILLEGAL_CHARACTERS_RE.sub("", v)
        # Leading whitespace is skipped: some spreadsheets trim it and then
        # evaluate what follows, so " =1+1" is as dangerous as "=1+1".
        if v.lstrip(" \t\r\n\v\f\u00a0")[:1] in ("=", "+", "-", "@") or v[:1] in ("\t", "\r"):
            return "'" + v
    return v


def write_xlsx(results: list[DomainAudit], path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill, Font, Alignment
    from openpyxl.formatting.rule import ColorScaleRule
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "AI Readiness"

    headers = [
        "Domain", "Company", "Priority", "Score",
        "llms.txt", "llms.txt valid", "llms-full.txt",
        "Robots policy", "Blocked AI bots",
        "Sitemap", "Sitemap size",
        "Schema.org", "Schema types",
        "OG tags", "Meta desc",
        "HTTPS", "Homepage status",
        "Key gaps", "Error",
    ]
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1F4E78")
    head_font = Font(bold=True, color="FFFFFF")
    for cell in ws[1]:
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Sort biggest gaps first (low score)
    for r in sorted(results, key=lambda x: (x.ai_readiness_score, x.domain)):
        ws.append([_xlsx_safe(v) for v in [
            r.domain,
            r.company_name,
            r.priority,
            r.ai_readiness_score,
            "Yes" if r.has_llms_txt else "No",
            "Yes" if r.llms_txt_valid else ("" if not r.has_llms_txt else "No"),
            "Yes" if r.has_llms_full_txt else "No",
            r.robots_ai_policy or "",
            ", ".join(r.blocked_ai_bots),
            "Yes" if r.has_sitemap else "No",
            sitemap_size_label(r.sitemap_url_count, r.sitemap_kind, r.sitemap_truncated) if r.has_sitemap else 0,
            "Yes" if r.has_schema_org else "No",
            ", ".join(r.schema_types[:6]),
            "Yes" if r.has_og_tags else "No",
            "Yes" if r.has_meta_description else "No",
            "Yes" if r.uses_https else "No",
            r.homepage_status,
            " | ".join(r.findings[:3]),
            r.error,
        ]])

    widths = [28, 28, 22, 8, 10, 14, 14, 18, 30, 10, 12, 12, 28, 10, 12, 8, 14, 60, 30]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    # Wrap text on gaps column
    for row in ws.iter_rows(min_row=2, min_col=18, max_col=18):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[1].height = 32

    # Conditional color on score column (D)
    last = len(results) + 1
    rule = ColorScaleRule(
        start_type="num", start_value=0, start_color="F8696B",
        mid_type="num", mid_value=50, mid_color="FFEB84",
        end_type="num", end_value=100, end_color="63BE7B",
    )
    if results:  # an empty range (D2:D1) is invalid in Excel
        ws.conditional_formatting.add(f"D2:D{last}", rule)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{last}"

    # Summary sheet
    ws2 = wb.create_sheet("Summary")
    total = len(results)
    def pct(n): return f"{n}/{total} ({(n / max(total,1)) * 100:.0f}%)"
    ws2.append(["AI Readiness Audit - Summary"])
    ws2["A1"].font = Font(bold=True, size=16)
    ws2.append([])
    ws2.append(["Total domains audited", total])
    ws2.append(["Unreachable", sum(1 for r in results if r.error)])
    ws2.append(["Avg readiness score", round(sum(r.ai_readiness_score for r in results) / max(total, 1), 1)])
    ws2.append([])
    ws2.append(["Signal", "Count"])
    for row in [
        ("Has /llms.txt", pct(sum(1 for r in results if r.has_llms_txt))),
        ("Has /llms-full.txt", pct(sum(1 for r in results if r.has_llms_full_txt))),
        ("llms.txt follows spec", pct(sum(1 for r in results if r.llms_txt_valid))),
        ("Has robots.txt", pct(sum(1 for r in results if r.has_robots_txt))),
        ("Blocks all AI bots", pct(sum(1 for r in results if r.robots_ai_policy == "blocks_all_ai"))),
        ("Has sitemap.xml", pct(sum(1 for r in results if r.has_sitemap))),
        ("Has Schema.org JSON-LD", pct(sum(1 for r in results if r.has_schema_org))),
        ("Has OG meta tags", pct(sum(1 for r in results if r.has_og_tags))),
        ("Has meta description", pct(sum(1 for r in results if r.has_meta_description))),
        ("Uses HTTPS", pct(sum(1 for r in results if r.uses_https))),
    ]:
        ws2.append(row)
    ws2.append([])
    ws2.append(["Priority tier", "Count"])
    for tier in ["Critical Gap", "Needs Work", "AI-Ready", "Best-in-Class"]:
        ws2.append([tier, sum(1 for r in results if r.priority == tier)])
    ws2.column_dimensions["A"].width = 32
    ws2.column_dimensions["B"].width = 22

    wb.save(path)
    os.chmod(path, 0o600)  # private even when imported without the CLI's umask


DASHBOARD_TEMPLATE_PATH = Path(__file__).parent / "dashboard_template.html"


def write_html(results: list[DomainAudit], path: Path,
               cohort_label: str = "Watchlist",
               report_title: str = "AI Readiness Audit",
               brand_line: str = "Gambit · AI readiness audit",
               history: dict | None = None) -> None:
    """Render the dashboard HTML.

    `history` (optional) wires up the watchdog 'Changes' tab. Shape:
        {
          "list_name": str,
          "baseline_date": str | None,
          "current_date": str,
          "events": [event dicts from watchdog.diff_snapshots],
          "by_domain": { domain: [event, ...] },   # optional, derived if absent
        }
    """
    from statistics import median as _median

    data = [asdict(r) for r in results]
    data.sort(key=lambda x: x["ai_readiness_score"])
    total = len(data) or 1

    def pct(n): return round(100 * n / total)

    scores = [r["ai_readiness_score"] for r in data] or [0]
    stats = {
        "total": total,
        "avg_score": round(sum(scores) / total, 1),
        "median": round(_median(scores), 1),
        "llms_txt_pct": pct(sum(1 for r in data if r["has_llms_txt"])),
        "llms_full_pct": pct(sum(1 for r in data if r["has_llms_full_txt"])),
        "robots_pct": pct(sum(1 for r in data if r["has_robots_txt"])),
        "blocks_all_pct": pct(sum(1 for r in data if r["robots_ai_policy"] == "blocks_all_ai")),
        "sitemap_pct": pct(sum(1 for r in data if r["has_sitemap"])),
        "schema_pct": pct(sum(1 for r in data if r["has_schema_org"])),
        "og_pct": pct(sum(1 for r in data if r["has_og_tags"])),
        "desc_pct": pct(sum(1 for r in data if r["has_meta_description"])),
        "https_pct": pct(sum(1 for r in data if r["uses_https"])),
        "high": sum(1 for r in data if r["priority"] == "Critical Gap"),
        "medium": sum(1 for r in data if r["priority"] == "Needs Work"),
        "low": sum(1 for r in data if r["priority"] in ("AI-Ready", "Best-in-Class")),
        "unreachable": sum(1 for r in data if r["error"]),
    }

    vendor_names = list(AI_VENDORS.keys())

    # Normalize history payload: the template expects a shape with
    # `by_domain` (domain -> [events]) pre-computed so the page script can look up
    # per-target timelines in O(1).
    if history:
        by_domain = history.get("by_domain")
        if not by_domain:
            by_domain = {}
            for e in history.get("events", []):
                by_domain.setdefault(e.get("domain", ""), []).append(e)
        history_payload = {
            "list_name":        history.get("list_name", ""),
            "baseline_date": history.get("baseline_date"),
            "current_date":  history.get("current_date") or clock.today_iso(),
            "events":        history.get("events", []),
            "by_domain":     by_domain,
        }
    else:
        history_payload = {
            "list_name":        "",
            "baseline_date": None,
            "current_date":  None,
            "events":        [],
            "by_domain":     {},
        }

    from netguard import apply_report_footer, fill_template, script_json
    template = DASHBOARD_TEMPLATE_PATH.read_text(encoding="utf-8")
    template = apply_report_footer(template)
    html = fill_template(
        template,
        raw={
            "__DATA__": script_json(data),
            "__STATS__": script_json(stats),
            "__VENDORS__": script_json(vendor_names),
            "__HISTORY__": script_json(history_payload),
        },
        text={
            "__REPORT_TITLE__": report_title,
            "__REPORT_LABEL__": "v1",
            "__COHORT_LABEL__": cohort_label,
            "__GEN_DATE__": clock.today_iso(),
            "__BRAND_LINE__": brand_line,
        },
    )
    path.write_text(html, encoding="utf-8")
    os.chmod(path, 0o600)




# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def load_domains(path: Path) -> list[dict]:
    rows: list[dict] = []
    # utf-8-sig: Excel's "CSV UTF-8" export starts with a BOM, which would
    # otherwise glue itself to the first header and hide the `domain` column.
    with path.open(encoding="utf-8-sig", errors="replace", newline="") as f:
        first = next(csv.reader(f), [])
        f.seek(0)
        has_header = any(c.strip().lower() in ("domain", "url", "website") for c in first)
        reader = csv.reader(f)
        if has_header:
            header = [h.strip().lower() for h in next(reader)]
            # Find domain column
            try:
                d_idx = next(i for i, h in enumerate(header) if h in ("domain", "url", "website"))
            except StopIteration:
                d_idx = 0
            # The company column is an exact header, in this order of
            # preference, so company_id or filename is never taken as the name.
            n_idx = -1
            for wanted in ("company_name", "company", "name"):
                if wanted in header:
                    n_idx = header.index(wanted)
                    break
            # Optional operator-pinned ATS override columns (for boards not
            # linked from the homepage, e.g. a Greenhouse board on a careers
            # subdomain). Both must be present for a row to use the override.
            p_idx = next((i for i, h in enumerate(header)
                          if h in ("ats_provider", "ats", "board", "provider")), -1)
            t_idx = next((i for i, h in enumerate(header)
                          if h in ("ats_token", "token", "board_token")), -1)
            for row in reader:
                if not row or d_idx >= len(row) or not row[d_idx].strip():
                    continue  # blank or short row
                rows.append({
                    "domain": row[d_idx].strip(),
                    "company_name": row[n_idx].strip() if 0 <= n_idx < len(row) else "",
                    "ats_provider": row[p_idx].strip().lower() if 0 <= p_idx < len(row) else "",
                    "ats_token": row[t_idx].strip() if 0 <= t_idx < len(row) else "",
                })
        else:
            for row in reader:
                if row and row[0].strip():
                    rows.append({"domain": row[0].strip(), "company_name": row[1].strip() if len(row) > 1 else ""})
    # Keep only the host (and port) of each entry, so a pasted URL's
    # credentials, path or query never reach a fetch, a snapshot or a report.
    clean = []
    for n, r in enumerate(rows, 1):
        host = normalize_domain(r["domain"])
        if not host:
            print(f"Skipping watchlist entry {n}: not a valid domain")
            continue
        clean.append({**r, "domain": host})
    return clean


def main() -> None:
    os.umask(0o077)  # generated files are private to the user running Gambit
    p = argparse.ArgumentParser(description="AI Readiness Audit Tool")
    p.add_argument("input", help="CSV of domains (headers: domain, company_name)")
    p.add_argument("-o", "--output-dir", default="output", help="Output directory (default: output)")
    p.add_argument("-w", "--workers", type=int, default=MAX_WORKERS, help=f"Concurrent workers, 1 to {MAX_WORKERS} (default: {MAX_WORKERS})")
    p.add_argument("--limit", type=int, default=0, help="Only audit first N domains (for testing)")
    p.add_argument("--cohort", default="Watchlist", help="Label shown in the dashboard hero (e.g. 'Competitors')")
    p.add_argument("--title", default="AI Readiness Audit", help="Dashboard report title (browser tab + nav)")
    p.add_argument("--brand", default="Gambit · AI readiness audit", help="Footer brand line")
    args = p.parse_args()

    rows = load_domains(Path(args.input))
    if not rows:
        print(f"No valid domains in {args.input}; nothing to audit. Add a 'domain' column with one site per row.")
        raise SystemExit(2)
    if args.limit:
        rows = rows[: args.limit]
    args.workers = max(1, min(args.workers, MAX_WORKERS))
    print(f"Auditing {len(rows)} domain(s) with {args.workers} workers…\n")

    results = run_audit(rows, workers=args.workers)

    out = Path(args.output_dir); out.mkdir(parents=True, exist_ok=True)
    xlsx_path = out / "ai_readiness_audit.xlsx"
    html_path = out / "ai_readiness_audit.html"
    write_xlsx(results, xlsx_path)
    write_html(results, html_path, cohort_label=args.cohort,
               report_title=args.title, brand_line=args.brand)

    total = len(results) or 1
    n_llms = sum(1 for r in results if r.has_llms_txt)
    n_critical = sum(1 for r in results if r.priority == "Critical Gap")
    n_block_all = sum(1 for r in results if r.robots_ai_policy == "blocks_all_ai")
    avg = sum(r.ai_readiness_score for r in results) / total

    print("\n=== Summary ===")
    print(f"Audited        : {total}")
    print(f"Avg score      : {avg:.1f} / 100")
    print(f"Has llms.txt   : {n_llms}/{total} ({n_llms/total*100:.0f}%)")
    print(f"Blocks all AI  : {n_block_all}/{total} ({n_block_all/total*100:.0f}%)")
    print(f"Critical Gap (score<35): {n_critical}")
    print(f"\nOutputs:")
    print(f"  Excel: {xlsx_path}")
    print(f"  HTML : {html_path}")


if __name__ == "__main__":
    main()
