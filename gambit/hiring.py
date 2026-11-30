"""
hiring.py - Hiring-signal collector for the AI-readiness audit / watchdog.

Pulls a competitor's open-role data from its Applicant Tracking System (ATS)
via public, keyless JSON endpoints, then normalizes it onto the DomainAudit
record so the watchdog can diff hiring week-over-week. Changes in open roles
may hint at where a company is investing.

Sources: public job-board APIs for Greenhouse, Lever, Ashby, SmartRecruiters,
Recruitee, Workable, BambooHR, Breezy, Personio and Workday, then schema.org
JobPosting markup, then a careers-page fallback (role titles only, no posting
dates, never used for events).

Why not LinkedIn / Indeed as sources: both are login-walled, anti-scraping and
API-gated (Indeed retired its public Job Search API; LinkedIn's is partner
only). Neither has a polite-fetch path, and a headless-browser scraper would
violate their ToS and this project's zero-infra principle. ATS boards are the
public, structured, attributable source of the *same* signal - and, unlike a
LinkedIn jobs page, they carry posting dates, so they give true hiring
velocity, not just a snapshot count.

Design notes:
  - Stateless. No new dependencies (requests + bs4, both already runtime deps).
  - Every network failure degrades to "no board found" (adapters return None).
    A board that answers with zero roles is different: it is a real zero. A
    domain that does not expose an ATS board never blocks or errors the audit.
  - Hiring is a public hiring signal, orthogonal to AI-search readiness.
    It is deliberately NOT folded into `ai_readiness_score` - mixing a
    demand-side signal into a readiness score would corrupt the score's meaning.
  - Token attribution is conservative: tokens are read from a page's own ATS
    embed/links, never blind-guessed from the domain slug, so one
    watched company's report can never pick up another company's board.

Normalized posting shape (matches what watchdog.diff_records reads):
    {"title": str, "department": str, "location": str, "posted_at": "YYYY-MM-DD"}
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from datetime import timedelta as _timedelta

import requests

try:  # bs4 is already a runtime dep; guard so a bad import never breaks audits
    from bs4 import BeautifulSoup
except Exception:  # pragma: no cover
    BeautifulSoup = None  # type: ignore

TIMEOUT = 12
VELOCITY_WINDOW_DAYS = 30

# Honest declared user agent. Do not spoof a browser.
from audit import USER_AGENT as DECLARED_UA  # one UA, set via GAMBIT_USER_AGENT

HEADERS = {
    "User-Agent": DECLARED_UA,
    "Accept": "application/json, text/html;q=0.8, */*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

# Careers-page URL patterns for the (dateless) fallback scrape and for
# discovering an ATS embed that only appears on the careers page. Kept short
# and probed sequentially with a tight timeout: this runs in the audit hot path
# (8 workers) only when no ATS embed was on the homepage, so worst-case cost is
# bounded to a few quick requests, not a long crawl.
_CAREERS_PATHS = ("/careers", "/jobs", "/company/careers", "/about/careers")
_CAREERS_TIMEOUT = 6

# ATS embed / link fingerprints. Each yields (provider, token) from page HTML.
# Ordered so the more specific patterns win. Workday is handled separately
# (see detect_ats) because it needs a host + tenant + site, not a bare token.
_ATS_HINTS: list[tuple[str, re.Pattern]] = [
    ("greenhouse",      re.compile(r"greenhouse\.io/embed/job_board[^?\"']*\?for=([a-z0-9][a-z0-9_-]+)", re.I)),
    ("greenhouse",      re.compile(r"boards-api\.greenhouse\.io/v1/boards/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("greenhouse",      re.compile(r"(?:boards|job-boards)\.greenhouse\.io/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("lever",           re.compile(r"api\.lever\.co/v0/postings/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("lever",           re.compile(r"jobs\.lever\.co/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("ashby",           re.compile(r"api\.ashbyhq\.com/posting-api/job-board/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("ashby",           re.compile(r"jobs\.ashbyhq\.com/([a-z0-9][a-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_-]+)/postings", re.I)),
    ("smartrecruiters", re.compile(r"(?:careers|jobs)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", re.I)),
    ("recruitee",       re.compile(r"([a-z0-9][a-z0-9-]*)\.recruitee\.com", re.I)),
    ("workable",        re.compile(r"apply\.workable\.com/(?:api/v3/accounts/)?([a-z0-9][a-z0-9-]*)", re.I)),
    ("workable",        re.compile(r"([a-z0-9][a-z0-9-]*)\.workable\.com", re.I)),
    ("personio",        re.compile(r"([a-z0-9][a-z0-9-]*)\.jobs\.personio\.(?:de|com)", re.I)),
    ("bamboohr",        re.compile(r"([a-z0-9][a-z0-9-]*)\.bamboohr\.com", re.I)),
    ("breezy",          re.compile(r"([a-z0-9][a-z0-9-]*)\.breezy\.hr", re.I)),
]

# Workday embeds carry the tenant + site in the host/path; capture both.
_WORKDAY_RE = re.compile(
    r"(?P<host>[a-z0-9][a-z0-9-]*\.wd\d+\.myworkdayjobs\.com)"
    r"(?:/(?:wday/cxs/[^/]+))?"          # tolerate the API path form
    r"(?:/[a-z]{2}-[a-zA-Z]{2})?"        # optional locale segment
    r"/(?P<site>[A-Za-z0-9_-]+)", re.I)

# Tokens that are path segments of an embed URL itself, never a real board.
_TOKEN_STOPWORDS = {"embed", "v1", "boards", "job", "job_board", "posting-api",
                    "v0", "postings", "job-board", "www", "apply", "careers",
                    "jobs", "api", "spi", "secure", "en-us", "wday", "cxs"}


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------
def _iso_date(value) -> str:
    """Normalize an ISO-ish timestamp string to 'YYYY-MM-DD'. '' on failure."""
    ts = _parse_ts(value)
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _epoch_ms_to_date(ms) -> str:
    """Lever's createdAt is a millisecond epoch. Return 'YYYY-MM-DD' or ''."""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _parse_ts(value) -> float | None:
    """Best-effort parse of a date/datetime value to a UTC epoch seconds float."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Heuristic: treat large numbers as ms epochs (Lever), else seconds.
        return float(value) / 1000 if value > 1e12 else float(value)
    s = str(value).strip()
    # Try full ISO 8601 first (Python 3.11 fromisoformat handles 'Z' + offsets).
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    # Fall back to a bare YYYY-MM-DD prefix.
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            dt = datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------
def _post(title, department="", location="", posted_at="") -> dict:
    from netguard import clean_text  # board text is scraped: no control characters
    return {
        "title": clean_text(title or "", 160),
        "department": clean_text(department or "", 80),
        "location": clean_text(location or "", 120),
        "posted_at": clean_text(posted_at or "", 10),
    }


def _dedup(posts: list[dict]) -> list[dict]:
    seen: set = set()
    out: list[dict] = []
    for p in posts:
        key = (p.get("title", "").lower(), p.get("location", "").lower())
        if p.get("title") and key not in seen:
            seen.add(key)
            out.append(p)
    return out


# Sources whose output cannot be trusted as a role *count*. The careers-page
# scrape reads visible text, so a page's category tiles ("Product Management",
# "Marketing & Digital") are indistinguishable from real postings (in testing,
# a large retailer's careers page yielded 4 "roles" that were nav links).
# Anything derived from these is presentational only: never diff it, never fire
# an event off it.
LOW_CONFIDENCE_SOURCES = {"careers_page"}


def hiring_confidence(provider: str) -> str:
    """'high' | 'low' | '' - how far to trust job_count from this source."""
    if not provider:
        return ""
    return "low" if provider in LOW_CONFIDENCE_SOURCES else "high"


def hiring_velocity(posts: list[dict], window_days: int = VELOCITY_WINDOW_DAYS) -> int:
    """Count roles posted within the trailing window.

    Returns a bare count and cannot express "unknown" - callers must not hand it
    postings that carry no dates. `collect_hiring()` guards that by emitting
    None for `hiring_velocity_30d` instead of calling this. See its comment."""
    cutoff = datetime.now(timezone.utc).timestamp() - window_days * 86400
    n = 0
    for p in posts:
        ts = _parse_ts(p.get("posted_at", ""))
        if ts is not None and ts >= cutoff:
            n += 1
    return n


# ---------------------------------------------------------------------------
# ATS detection
# ---------------------------------------------------------------------------
# A page's own links decide which job boards are tried, so a hostile or messy
# page could list thousands. Only the first few unique candidates per page are
# tried (this also keeps the README's "a few job-board APIs" true).
MAX_ATS_CANDIDATES = 3


def detect_ats(html: str) -> list[tuple[str, str]]:
    """Return an ordered, de-duplicated list of (provider, token) candidates
    found in `html`. Tokens are read from the page's own ATS embed/links."""
    if not html:
        return []
    # Candidates are ordered by where they appear in the page, so the first
    # board linked is tried first, whichever provider it belongs to.
    found: list[tuple[int, str, str]] = []

    for provider, pat in _ATS_HINTS:
        for m in pat.finditer(html):
            token = m.group(1).strip().lower()
            if token in _TOKEN_STOPWORDS or len(token) < 2:
                continue
            found.append((m.start(), provider, token))

    # Workday: token encodes host::tenant::site (see fetch_workday).
    for m in _WORKDAY_RE.finditer(html):
        host = m.group("host").lower()
        site = m.group("site")
        if site.lower() in _TOKEN_STOPWORDS or len(site) < 2:
            continue
        tenant = host.split(".")[0]
        found.append((m.start(), "workday", f"{host}::{tenant}::{site}"))

    out: list[tuple[str, str]] = []
    seen: set = set()
    for _, provider, token in sorted(found, key=lambda t: t[0]):
        key = (provider, token)
        if token and key not in seen:
            seen.add(key)
            out.append(key)

    return out


# ---------------------------------------------------------------------------
# Provider adapters - each returns a list[post] (possibly empty), None on a
# transport/parse failure (so the caller can try the next candidate), or
# MALFORMED when the board answered 200 with valid JSON that lacks the
# expected fields. MALFORMED is a scan gap: it is never a board with zero
# roles, so a changed or broken API reply cannot read as "all roles closed".
# ---------------------------------------------------------------------------
MALFORMED = object()


def _rows(data, *keys):
    """The list under the first of `keys` that holds one, else MALFORMED.
    A missing key, a null, or a non-list value is not an empty board."""
    if isinstance(data, dict):
        for k in keys:
            v = data.get(k)
            if isinstance(v, list):
                return v
    return MALFORMED


def fetch_greenhouse(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{token}/departments", session)
    if data is None:
        return None
    departments = _rows(data, "departments")
    if departments is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for dept in departments:
        dname = dept.get("name", "")
        for j in dept.get("jobs", []) or []:
            loc = (j.get("location") or {}).get("name", "")
            posted = _iso_date(j.get("first_published") or j.get("updated_at") or "")
            posts.append(_post(j.get("title", ""), dname, loc, posted))
    return posts


def fetch_lever(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://api.lever.co/v0/postings/{token}?mode=json", session)
    if data is None:
        return None
    if not isinstance(data, list):
        return MALFORMED
    posts: list[dict] = []
    for j in data:
        cats = j.get("categories") or {}
        dept = cats.get("department") or cats.get("team") or ""
        posts.append(_post(j.get("text", ""), dept, cats.get("location", ""),
                           _epoch_ms_to_date(j.get("createdAt"))))
    return posts


def fetch_ashby(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{token}", session)
    if data is None:
        return None
    jobs = _rows(data, "jobs")
    if jobs is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for j in jobs:
        posted = (j.get("publishedDate") or j.get("publishedAt") or j.get("publishedOn")
                  or j.get("updatedAt") or j.get("createdAt") or "")
        loc = j.get("location", "")
        if isinstance(loc, dict):
            loc = loc.get("name") or loc.get("locationName") or ""
        posts.append(_post(j.get("title", ""), j.get("department", "") or j.get("team", ""),
                           loc, _iso_date(posted)))
    return posts


class _Board(list):
    """Postings from a paginated board, plus the board's own total when it
    reports more roles than Gambit fetched (`total`), so job_count is the
    real size of the board, not the length of the pages read."""
    total = 0


MAX_BOARD_PAGES = 10  # per board per run; job_count still uses the board's total


def fetch_smartrecruiters(token: str, session: requests.Session) -> list[dict] | None:
    posts = _Board()
    limit = 100
    for page in range(MAX_BOARD_PAGES):
        data = _get_json(f"https://api.smartrecruiters.com/v1/companies/{token}/postings"
                         f"?limit={limit}&offset={page * limit}", session)
        if data is None:
            return None  # a failed page is a gap, never a short count
        content = _rows(data, "content")
        if content is MALFORMED:
            return MALFORMED
        for j in content:
            dept = (j.get("department") or {}).get("label") or (j.get("function") or {}).get("label", "")
            loc = j.get("location") or {}
            where = ", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x)
            posts.append(_post(j.get("name", ""), dept, where,
                               _iso_date(j.get("releasedDate") or j.get("createdOn") or "")))
        total = data.get("totalFound")
        if isinstance(total, int) and total > posts.total:
            posts.total = total
        if len(content) < limit or (isinstance(total, int) and len(posts) >= total):
            break
    return posts


def fetch_recruitee(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://{token}.recruitee.com/api/offers/", session)
    if data is None:
        return None
    offers = _rows(data, "offers")
    if offers is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for j in offers:
        posts.append(_post(j.get("title", ""), j.get("department", ""),
                           j.get("location") or j.get("city", ""),
                           _iso_date(j.get("created_at", ""))))
    return posts


def fetch_workable(token: str, session: requests.Session) -> list[dict] | None:
    # Public "apply" API. Some accounts answer GET; others expect POST. Try GET,
    # fall back to POST with an empty body.
    url = f"https://apply.workable.com/api/v3/accounts/{token}/jobs"
    data = _get_json(url, session)
    if not data:  # no usable GET answer: try POST, but keep a GET reply if POST fails
        posted = _post_json(url, session, {})
        data = posted if posted is not None else data
    if data is None:
        return None
    jobs = _rows(data, "results", "jobs")
    if jobs is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for j in jobs:
        where = ", ".join(x for x in [j.get("city"), j.get("state"), j.get("country")] if x) \
            or (j.get("location") or {}).get("location_str", "")
        posts.append(_post(j.get("title", ""), j.get("department", ""), where,
                           _iso_date(j.get("published_on") or j.get("created_at") or "")))
    return posts


def fetch_bamboohr(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://{token}.bamboohr.com/careers/list", session)
    if data is None:
        return None
    result = _rows(data, "result")
    if result is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for j in result:
        loc = j.get("location") or {}
        where = ", ".join(x for x in [loc.get("city"), loc.get("state"), loc.get("country")] if x)
        posts.append(_post(j.get("jobOpeningName", ""), j.get("departmentLabel", ""), where,
                           _iso_date(j.get("datePosted") or "")))
    return posts


def fetch_breezy(token: str, session: requests.Session) -> list[dict] | None:
    data = _get_json(f"https://{token}.breezy.hr/json", session)
    if data is None:
        return None
    rows = data if isinstance(data, list) else _rows(data, "positions")
    if rows is MALFORMED:
        return MALFORMED
    posts: list[dict] = []
    for j in rows:
        loc = j.get("location") or {}
        where = loc.get("name", "") if isinstance(loc, dict) else str(loc)
        posts.append(_post(j.get("name", ""), (j.get("department") or ""), where,
                           _iso_date(j.get("published_date") or j.get("creation_date") or "")))
    return posts


def fetch_personio(token: str, session: requests.Session) -> list[dict] | None:
    # Personio publishes an XML feed, not JSON.
    xml = _get_text(f"https://{token}.jobs.personio.de/xml?language=en", session, min_len=1)
    low = xml.lower() if xml else ""
    # A feed root with no <position> children is a real empty board; anything
    # else (404, HTML error page) is a failed fetch.
    if not xml or BeautifulSoup is None or ("<position" not in low and "<workzag-jobs" not in low):
        return None
    try:
        soup = BeautifulSoup(xml, "xml")
    except Exception:
        return None
    posts: list[dict] = []
    for pos in soup.find_all("position"):
        def _tag(name):
            el = pos.find(name)
            return el.get_text(strip=True) if el else ""
        posts.append(_post(_tag("name"), _tag("department"),
                           _tag("office") or _tag("location"),
                           _iso_date(_tag("createdAt") or _tag("datePosted"))))
    return posts


def fetch_workday(token: str, session: requests.Session) -> list[dict] | None:
    # token = "host::tenant::site". Workday's public careers JSON is a POST to
    # /wday/cxs/<tenant>/<site>/jobs. Posting dates are relative text
    # ("Posted 5 Days Ago"), so we approximate an absolute date from that.
    try:
        host, tenant, site = token.split("::", 2)
    except ValueError:
        return None
    # Only Workday's own career hosts, never an arbitrary embed URL.
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.wd\d+\.myworkdayjobs\.com", host.lower()) or \
            not re.fullmatch(r"[A-Za-z0-9_-]+", tenant) or not re.fullmatch(r"[A-Za-z0-9_-]+", site):
        return None
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    posts = _Board()
    limit = 20  # Workday's page size limit
    for page in range(MAX_BOARD_PAGES):
        data = _post_json(url, session, {"appliedFacets": {}, "limit": limit, "offset": page * limit,
                                         "searchText": ""})
        if data is None:
            return None  # a failed page is a gap, never a short count
        rows = _rows(data, "jobPostings")
        # Workday reports `total` on the first page; a first page without it
        # (or without the posting list) is not a board with zero roles.
        if rows is MALFORMED or (page == 0 and not isinstance(data.get("total"), int)):
            return MALFORMED
        for j in rows:
            posts.append(_post(j.get("title", ""), "", j.get("locationsText", ""),
                               _workday_posted_to_date(j.get("postedOn", ""))))
        total = data.get("total")
        if isinstance(total, int) and total > posts.total:
            posts.total = total
        if len(rows) < limit or (posts.total and len(posts) >= posts.total):
            break
    return posts


_WORKDAY_DAYS_RE = re.compile(r"(\d+)\+?\s*day", re.I)


def _workday_posted_to_date(text: str) -> str:
    """Workday exposes relative posting text, not a date. Approximate one."""
    if not text:
        return ""
    low = text.lower()
    days = 0
    if "today" in low:
        days = 0
    elif "yesterday" in low:
        days = 1
    else:
        m = _WORKDAY_DAYS_RE.search(low)
        if m:
            days = int(m.group(1))
        elif "30+" in low:
            days = 30
        else:
            return ""
    return (datetime.now(timezone.utc) - _timedelta(days=days)).strftime("%Y-%m-%d")


ADAPTERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "recruitee": fetch_recruitee,
    "workable": fetch_workable,
    "bamboohr": fetch_bamboohr,
    "breezy": fetch_breezy,
    "personio": fetch_personio,
    "workday": fetch_workday,
}


# ---------------------------------------------------------------------------
# Transport helpers
# ---------------------------------------------------------------------------
def _make_session() -> requests.Session:
    from netguard import guarded_session
    s = guarded_session()
    s.headers.update(HEADERS)
    return s


_MAX_BODY = 5_000_000  # bytes; job boards and careers pages are far smaller


def _capped(r) -> bytes:
    try:
        from netguard import read_capped
        return read_capped(r, _MAX_BODY)
    except (ImportError, AttributeError, TypeError):
        return r.content[:_MAX_BODY]  # test doubles without streaming


def _capped_text(r) -> str:
    try:
        from netguard import text_capped
        return text_capped(r, _MAX_BODY)
    except (ImportError, AttributeError, TypeError):
        return (r.text or "")[:_MAX_BODY]


def _get_json(url: str, session: requests.Session):
    try:
        r = session.get(url, timeout=TIMEOUT, stream=True)
        if r.status_code == 200:
            body = _capped(r)
            return json.loads(body) if body else None
        r.close()
    except Exception:
        return None
    return None


def _post_json(url: str, session: requests.Session, body: dict):
    try:
        r = session.post(url, json=body, timeout=TIMEOUT, stream=True)
        if r.status_code == 200:
            data = _capped(r)
            return json.loads(data) if data else None
        r.close()
    except Exception:
        return None
    return None


def _get_text(url: str, session: requests.Session, timeout: int = TIMEOUT,
              min_len: int = 400) -> str:
    try:
        r = session.get(url, timeout=timeout, allow_redirects=True, stream=True)
        if r.status_code == 200:
            text = _capped_text(r)
            if len(text) >= min_len:
                return text
        else:
            r.close()
    except Exception:
        return ""
    return ""


# ---------------------------------------------------------------------------
# Careers-page fallback (dateless): only used when no ATS board is detected.
# ---------------------------------------------------------------------------
_ROLE_KEYWORDS = re.compile(
    r"\b(engineer|developer|manager|director|analyst|designer|scientist|"
    r"specialist|coordinator|associate|lead|head of|vp of|vice president|"
    r"account executive|recruiter|counsel|controller|architect|"
    r"marketing|product|data|devops|security|backend|frontend|full.?stack|"
    r"mobile|ios|android|machine learning|software|senior|staff|principal)\b",
    re.I,
)

# Sentence/FAQ starters and conversational pronouns - a real job title never
# begins with these or contains them, but scraped help/FAQ text (e.g.
# "How do I know if a recruiter contacting me is legitimate") does.
_SENTENCE_STARTERS = {
    "how", "what", "why", "when", "where", "who", "which", "do", "does", "did",
    "is", "are", "was", "were", "can", "could", "should", "would", "will",
    "if", "may", "might", "have", "has", "we", "our", "you", "your", "i",
    "learn", "read", "find", "join", "explore", "discover", "meet",
}
_CONVERSATIONAL = {"i", "me", "my", "we", "our", "us", "you", "your", "we're", "you're"}


def _looks_like_role(line: str) -> bool:
    """Heuristic filter so the dateless scrape keeps job-title-shaped lines and
    rejects sentences, questions, and FAQ/marketing copy."""
    if not (8 < len(line) < 90) or "?" in line:
        return False
    words = line.split()
    if not (1 <= len(words) <= 8):          # titles are short; sentences aren't
        return False
    low_words = [w.lower().strip(".,:;") for w in words]
    if low_words[0] in _SENTENCE_STARTERS:
        return False
    if any(w in _CONVERSATIONAL for w in low_words):
        return False
    return bool(_ROLE_KEYWORDS.search(line))


def _extract_roles(html: str) -> list[dict]:
    if not html or BeautifulSoup is None:
        return []
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return []
    for tag in soup(["script", "style", "nav", "footer", "header"]):
        tag.decompose()
    roles: list[dict] = []
    seen: set = set()
    for line in soup.get_text(separator="\n", strip=True).splitlines():
        line = line.strip()
        low = line.lower()
        if low not in seen and _looks_like_role(line):
            seen.add(low)
            roles.append(_post(line))
        if len(roles) >= 60:
            break
    return roles


def _careers_html(domain: str, session: requests.Session, scheme: str = "https") -> str:
    # Same scheme the audit reached the homepage with, so a site that only
    # answers on plain HTTP still gets its careers pages probed.
    scheme = scheme if scheme in ("http", "https") else "https"
    for path in _CAREERS_PATHS:
        html = _get_text(f"{scheme}://{domain}{path}", session, timeout=_CAREERS_TIMEOUT)
        if html:
            return html
    return ""


# ---------------------------------------------------------------------------
# schema.org JobPosting harvester - covers companies not on a known ATS that
# publish structured job data (for Google for Jobs) on their own pages. This is
# the data the company itself chose to publish for machine consumption.
# ---------------------------------------------------------------------------
_JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)


def _iter_jsonld_nodes(data):
    """Yield every dict node in a JSON-LD blob, flattening lists and @graph."""
    if isinstance(data, list):
        for item in data:
            yield from _iter_jsonld_nodes(item)
    elif isinstance(data, dict):
        yield data
        if "@graph" in data:
            yield from _iter_jsonld_nodes(data["@graph"])


def _jsonld_location(loc) -> str:
    """Flatten a schema.org jobLocation (possibly a list) to a display string."""
    if isinstance(loc, list):
        return "; ".join(x for x in (_jsonld_location(l) for l in loc) if x)[:120]
    if isinstance(loc, dict):
        addr = loc.get("address")
        if isinstance(addr, dict):
            return ", ".join(x for x in [addr.get("addressLocality"),
                                         addr.get("addressRegion"),
                                         addr.get("addressCountry") if isinstance(addr.get("addressCountry"), str) else ""]
                             if x)
        if isinstance(loc.get("name"), str):
            return loc["name"]
    return ""


def harvest_jobposting_jsonld(html: str) -> list[dict]:
    """Extract schema.org JobPosting entries from JSON-LD in `html`. Dates come
    from `datePosted`; `department` is not a standard JobPosting field so it is
    usually blank. Returns normalized, de-duplicated posts."""
    if not html:
        return []
    import json as _json
    posts: list[dict] = []
    for m in _JSONLD_RE.finditer(html):
        try:
            data = _json.loads(m.group(1).strip())
        except Exception:
            continue
        for node in _iter_jsonld_nodes(data):
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if not any(str(t).lower() == "jobposting" for t in types):
                continue
            title = node.get("title") or node.get("name") or ""
            if title:
                posts.append(_post(title, "", _jsonld_location(node.get("jobLocation")),
                                   _iso_date(node.get("datePosted", ""))))
    return _dedup(posts)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def collect_hiring(domain: str, session: requests.Session | None = None,
                   homepage_html: str = "", override_provider: str = "",
                   override_token: str = "", scheme: str = "https") -> dict:
    """Collect hiring signals for one domain.

    Returns a dict ready to merge onto a DomainAudit / snapshot record:
        {ats_provider, ats_token, job_count, job_postings, hiring_velocity_30d,
         hiring_confidence}

    `hiring_velocity_30d` is None when unknown (source carries no dates) rather
    than 0, and `hiring_confidence` is 'low' for sources whose counts cannot be
    trusted - see LOW_CONFIDENCE_SOURCES.

    `homepage_html` (already fetched by the audit) is scanned first for an ATS
    embed so no extra request is needed for the common case. Only if that finds
    nothing do we fetch a careers page - once - to look for an embed there and,
    failing that, to scrape role titles (dateless)."""
    session = session or _make_session()

    def _result(provider, token, posts):
        board_total = getattr(posts, "total", 0) or 0
        posts = _dedup(posts)
        # Velocity is genuinely unknowable when the source carries no dates at
        # all - the careers-page scrape, by construction. Reporting 0 there is a
        # lie shaped like data: indistinguishable from a competitor who really
        # posted nothing, which is the opposite conclusion. None means unknown,
        # and every consumer renders it as such rather than as a zero.
        # A trusted board that legitimately returns no roles keeps a real 0.
        dated = any(p.get("posted_at") for p in posts)
        velocity = hiring_velocity(posts) if (dated or not posts) else None
        return {
            "ats_provider": provider,
            "ats_token": token,
            # A board larger than the pages read reports its own total.
            "job_count": max(len(posts), board_total),
            "job_postings": posts,
            "hiring_velocity_30d": velocity,
            "hiring_confidence": hiring_confidence(provider),
        }

    # 0) Operator-pinned override (from the watchlist CSV's ats_provider/
    #    ats_token columns). Deterministic - no detection - for boards that
    #    aren't linked from the homepage (e.g. a Greenhouse board only linked from a separate jobs site).
    token_ok = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", override_token or ""))
    if override_provider and override_token and not token_ok:
        print(f"Hiring: ignoring the malformed ats_token for {domain}")
    if override_provider and override_provider not in ADAPTERS:
        print(f"Hiring: ignoring unknown ats_provider {override_provider[:40]!r} for {domain} "
              f"(use one of: {', '.join(sorted(ADAPTERS))})")
    # A board that answered with zero roles is a real zero, not a miss. An
    # adapter returns None only for a failed fetch, so None means "try the next
    # source" and [] is remembered as a confirmed empty board. It is reported
    # only when no later source finds roles, so a stale embed cannot hide them.
    empty_board: dict | None = None
    # A board that answered with a reply missing its expected fields is a scan
    # gap, not an empty board and not a vanished one (see MALFORMED).
    malformed = False

    def _try(provider, token):
        nonlocal empty_board, malformed
        posts = ADAPTERS[provider](token, session)
        if posts is MALFORMED:
            malformed = True
            return None
        if posts is None:
            return None
        if posts:
            return _result(provider, token, posts)
        if empty_board is None:
            empty_board = _result(provider, token, [])
        return None

    if override_provider and token_ok and override_provider in ADAPTERS:
        hit = _try(override_provider, override_token)
        if hit:
            return hit

    # 1) ATS embed on the homepage → structured, dated postings (best source).
    for provider, token in detect_ats(homepage_html)[:MAX_ATS_CANDIDATES]:
        hit = _try(provider, token)
        if hit:
            return hit

    # 2) schema.org JobPosting JSON-LD embedded in the homepage.
    jp = harvest_jobposting_jsonld(homepage_html)
    if jp:
        return _result("schema_jobposting", "", jp)

    # 3) Fetch a careers page once and reuse its HTML for embed detection,
    #    JSON-LD harvest, and (last) the dateless scrape.
    careers = _careers_html(domain, session, scheme)
    if careers:
        for provider, token in detect_ats(careers)[:MAX_ATS_CANDIDATES]:
            hit = _try(provider, token)
            if hit:
                return hit
        jp = harvest_jobposting_jsonld(careers)
        if jp:
            return _result("schema_jobposting", "", jp)
        roles = _extract_roles(careers)
        # A page scrape never stands in for a job board that answered badly.
        if roles and not malformed:
            return _result("careers_page", "", roles)

    if empty_board is not None:
        return empty_board

    if malformed:
        # Gap: no count, no provider. The audit marks the hiring check failed,
        # so the watchdog keeps the last good hiring data and leaves the
        # lost-board strike count alone.
        return {"ats_provider": "", "ats_token": "", "job_count": 0,
                "job_postings": [], "hiring_velocity_30d": None,
                "hiring_confidence": "", "hiring_gap": True}

    # No source found at all: the count is a real 0 (we looked and saw nothing
    # published), but velocity stays unknown - we have no dated feed to measure.
    return {"ats_provider": "", "ats_token": "", "job_count": 0,
            "job_postings": [], "hiring_velocity_30d": None,
            "hiring_confidence": ""}
