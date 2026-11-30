"""
page_monitor.py - small text-diff evidence pack for the weekly brief.

Stores a text baseline for a short, capped list of URLs, diffs the extracted
text on the next run, and hands short cited excerpts to the brief. No
screenshots, no pixel diff, no paid change-detection API.

How a URL gets onto the list:
  1. own_url          - your own site (GAMBIT_OWN_SITE)
  2. monitor_urls        - optional pinned public pages (GAMBIT_MONITOR_URLS
                           for the digest, or monitor_urls in a --config JSON)
  3. watchlist homepages - remaining slots, in watchlist order

Hard cap: URL_CAP (8) pages per run.

Snapshot store (inside this watchlist's history dir):
    pages/<url_hash>.json   - latest extracted-text baseline for one URL

A fetch or parse failure is recorded on that URL and never raised. The
watchdog and the digest keep running.
"""
from __future__ import annotations

import os
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse, urlunparse
import clock

try:
    import requests as _req
    from bs4 import BeautifulSoup
    _DEPS = True
except ImportError:
    _DEPS = False

from audit import USER_AGENT as _UA  # one UA, set via GAMBIT_USER_AGENT
_TIMEOUT = 14
_MAX_BYTES = 300_000

# Conservative default: a handful of pages, not a crawl. This pack is
# evidence for the brief, not full coverage.
URL_CAP = 8

_HOST_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,}|xn--[a-z0-9-]{2,})$"
)
_INTERNAL_SUFFIXES = (
    ".local", ".internal", ".localdomain", ".lan", ".localhost",
)

KIND_OWNED = "owned"
KIND_PINNED = "pinned"
KIND_WATCHLIST = "watchlist"

KIND_LABELS = {
    KIND_OWNED: "Your site",
    KIND_PINNED: "Monitored page",
    KIND_WATCHLIST: "Homepage",
}


# ── URL list ─────────────────────────────────────────────────────────────────

def normalize_url(raw: str) -> str | None:
    """Return a normalized public http(s) URL, or None if it is not usable.
    The scheme and any explicit port are kept; a bare host gets https.

    Paths are kept so a pinned category page stays a category page.
    Fragments and userinfo are dropped. Internal hosts are refused.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    if re.match(r"^(javascript|data|file|about):", raw, flags=re.I):
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    from netguard import ascii_host
    host = ascii_host(parsed.hostname)  # internationalized names become punycode
    if not host or not _HOST_RE.fullmatch(host):
        return None
    if host.endswith(_INTERNAL_SUFFIXES):
        from netguard import _private_allowed
        if not _private_allowed():  # same switch as the scanner's address check
            return None
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = parsed.query or ""
    try:
        port = parsed.port
    except ValueError:
        return None
    default = {"http": 80, "https": 443}[parsed.scheme]
    netloc = host if port in (None, default) else f"{host}:{port}"
    return urlunparse((parsed.scheme, netloc, path, "", query, ""))


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def _homepage_for_domain(domain: str) -> str | None:
    # Watchlist domains arrive as host[:port] (see audit.load_domains);
    # normalize_url drops anything else and keeps the port.
    return normalize_url((domain or "").strip())


def resolve_watch_urls(
    *,
    own_url: str = "",
    extra_urls: list[str] | None = None,
    competitors: list[dict] | None = None,
    cap: int = URL_CAP,
) -> list[dict]:
    """Build the capped URL list for one watchlist.

    Order is the preference: owned, then pinned/public category pages, then
    watchlist homepages. Duplicates (after normalize_url) are dropped.
    `cap` is a hard ceiling; values below 1 yield an empty list.
    """
    try:
        cap_n = int(cap)
    except (TypeError, ValueError):
        cap_n = URL_CAP
    if cap_n < 1:
        return []

    seen: set[str] = set()
    out: list[dict] = []

    def _add(raw: str, *, kind: str, company_name: str, domain: str = "") -> None:
        if len(out) >= cap_n:
            return
        url = normalize_url(raw)
        if not url or url in seen:
            return
        seen.add(url)
        host = _host_of(url)
        out.append({
            "url": url,
            "domain": domain or host,
            "company_name": company_name or host,
            "kind": kind,
        })

    owned = normalize_url(own_url) if own_url else None
    if owned:
        _add(owned, kind=KIND_OWNED, company_name="Your site",
             domain=_host_of(owned))

    for raw in extra_urls or []:
        if isinstance(raw, str):
            _add(raw, kind=KIND_PINNED, company_name=_host_of(normalize_url(raw) or ""))

    for row in competitors or []:
        if not isinstance(row, dict):
            continue
        domain = (row.get("domain") or "").strip()
        name = (row.get("company_name") or "").strip()
        homepage = _homepage_for_domain(domain)
        if homepage:
            _add(homepage, kind=KIND_WATCHLIST,
                 company_name=name or _host_of(homepage),
                 domain=_host_of(homepage))

    return out


# ── fetch / extract / diff ───────────────────────────────────────────────────

def _is_transport_error(exc: BaseException) -> bool:
    """True for DNS, connect, TLS or timeout failures.

    A policy error such as BlockedHost (private address, HTTPS-to-HTTP
    redirect) is not a transport failure and must not trigger a fallback.
    """
    try:
        from netguard import BlockedHost
        if isinstance(exc, BlockedHost):
            return False
    except ImportError:
        pass
    try:
        import requests
        if isinstance(exc, (requests.exceptions.ConnectionError,
                            requests.exceptions.Timeout)):
            return True
    except ImportError:
        pass
    import socket
    import ssl
    return isinstance(exc, (ConnectionError, TimeoutError, ssl.SSLError,
                            socket.timeout, socket.gaierror))


def _try_fetch(fn, url: str) -> tuple[str | None, bool]:
    """Return (body, reached).

    `reached` is True when the server answered over this scheme (including
    a non-200 status or an empty body) or when the failure is not a
    transport error. It is False only for DNS, connect, TLS or timeout.
    """
    try:
        html = fn(url)
    except Exception as exc:
        return None, not _is_transport_error(exc)
    return (html if html else None), True


def _fetch(url: str) -> str | None:
    """Fetch a URL and return the response HTML.

    Returns the body on HTTP 200. Returns None when the server answered
    with another status. DNS, connect, TLS and timeout errors propagate
    so fetch_page can decide whether to fall back to plain HTTP.
    """
    if not _DEPS:
        return None
    from netguard import guarded_session, text_capped
    with guarded_session(_UA) as s:
        r = s.get(url, timeout=_TIMEOUT, allow_redirects=True, stream=True)
        try:
            if r.status_code != 200:
                return None
            return text_capped(r, _MAX_BYTES)
        finally:
            getattr(r, "close", lambda: None)()


def fetch_page(url: str, fetch=None, allow_http_fallback: bool = False) -> str | None:
    """Fetch `url`. Only when `allow_http_fallback` is set (a watchlist
    homepage built from a bare domain) and the URL has no query string, a
    request that cannot be reached over HTTPS (DNS, connect, TLS or
    timeout) is tried once over plain HTTP. An HTTPS response, including
    3xx, 4xx and 5xx, is never retried over HTTP. A URL you gave as
    https is never downgraded.

    `fetch` is injectable so tests never touch the network. Any exception
    from `fetch` is absorbed.
    """
    fn = fetch if fetch is not None else _fetch
    html, reached = _try_fetch(fn, url)
    if html:
        return html
    if reached:
        return None
    if allow_http_fallback and url.startswith("https://") and "?" not in url and "@" not in url:
        html, _ = _try_fetch(fn, "http://" + url[len("https://"):])
        return html
    return None


def _soup(html: str):
    """Parse HTML. Prefer lxml; fall back to the stdlib parser."""
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def _extract(html: str) -> dict:
    """Extract title, headings, and key paragraphs from page HTML."""
    soup = _soup(html)
    for tag in soup(["script", "style", "nav", "footer", "header",
                     "form", "aside", "noscript", "iframe"]):
        tag.decompose()

    title_tag = soup.find("title")
    h1_tag = soup.find("h1")
    desc_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})

    h2s = [h.get_text(" ", strip=True) for h in soup.find_all("h2") if h.get_text(strip=True)][:10]
    h3s = [h.get_text(" ", strip=True) for h in soup.find_all("h3") if h.get_text(strip=True)][:10]

    paragraphs: list[str] = []
    for el in soup.find_all(["p", "li", "blockquote"]):
        text = el.get_text(" ", strip=True)
        if len(text) >= 60 and not text.startswith("©"):
            paragraphs.append(text[:300])
        if len(paragraphs) >= 15:
            break

    return {
        "title": title_tag.get_text(strip=True) if title_tag else "",
        "meta_desc": desc_tag.get("content", "").strip() if desc_tag else "",
        "h1": h1_tag.get_text(" ", strip=True) if h1_tag else "",
        "h2s": h2s,
        "h3s": h3s,
        "paragraphs": paragraphs,
    }


def extract_text(html: str) -> dict:
    """Public extract. Returns an empty content dict if parsing fails."""
    if not html or not _DEPS:
        return {"title": "", "meta_desc": "", "h1": "", "h2s": [], "h3s": [], "paragraphs": []}
    try:
        return _extract(html)
    except Exception:
        return {"title": "", "meta_desc": "", "h1": "", "h2s": [], "h3s": [], "paragraphs": []}


def _hash(content: dict) -> str:
    blob = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _url_slug(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _diff_content(old: dict, new: dict) -> list[dict]:
    """Compare two extracted-text snapshots. Short, field-level diffs only."""
    changes: list[dict] = []

    for field, label in [
        ("title", "Page title"),
        ("h1", "Main headline"),
        ("meta_desc", "Meta description"),
    ]:
        o, n = (old.get(field) or "").strip(), (new.get(field) or "").strip()
        if o != n:  # covers a title, headline or description added or removed
            changes.append({"field": label, "old": o[:200], "new": n[:200]})

    old_h2s = set(old.get("h2s") or [])
    new_h2s = set(new.get("h2s") or [])
    added_h2s = [h for h in (new_h2s - old_h2s) if len(h) > 5][:5]
    removed_h2s = [h for h in (old_h2s - new_h2s) if len(h) > 5][:5]
    if added_h2s:
        changes.append({"field": "New section headings", "added": added_h2s})
    if removed_h2s:
        changes.append({"field": "Removed section headings", "removed": removed_h2s})

    old_paras = set(old.get("paragraphs") or [])
    new_paras = set(new.get("paragraphs") or [])
    added_paras = [p for p in (new_paras - old_paras) if len(p) > 80][:4]
    removed_paras = [p for p in (old_paras - new_paras) if len(p) > 80][:4]
    if added_paras:
        changes.append({"field": "New content added", "added": added_paras})
    if removed_paras:
        changes.append({"field": "Content removed", "removed": removed_paras})

    return changes


# ── per-URL monitoring ───────────────────────────────────────────────────────

def _baseline_path(snapshot_dir: Path, url: str) -> Path:
    pages_dir = snapshot_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    return pages_dir / f"{_url_slug(url)}.json"


def _write_baseline(snap_file: Path, stage: bool, text: str) -> None:
    """Write a page baseline now, or stage it (see commit_pending)."""
    target = snap_file.with_name(snap_file.name + ".pending") if stage else snap_file
    target.write_text(text, encoding="utf-8")
    os.chmod(target, 0o600)


STAGED_MARKER = ".staged_for.json"


def mark_staged(snapshot_dir: Path, date: str, run_id: str) -> None:
    """Record which run staged the pending baselines, just before that run
    saves its audit snapshot. If it stops between the two, the next run sees
    the snapshot was saved and promotes the baselines (recover_staged)."""
    pages = snapshot_dir / "pages"
    pages.mkdir(parents=True, exist_ok=True)
    tmp = pages / (STAGED_MARKER + ".tmp")
    tmp.write_text(json.dumps({"date": date, "run_id": run_id}), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, pages / STAGED_MARKER)


def recover_staged(snapshot_dir: Path) -> int:
    """Promote baselines staged by a run whose snapshot was saved but which
    stopped before committing them. Otherwise leave them for monitor_all to
    discard. Returns the number promoted."""
    marker = snapshot_dir / "pages" / STAGED_MARKER
    try:
        raw = json.loads(marker.read_text(encoding="utf-8"))
        snap = json.loads((snapshot_dir / f"{raw['date']}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError):
        marker.unlink(missing_ok=True)
        return 0
    if isinstance(snap, dict) and raw.get("run_id") and snap.get("run_id") == raw.get("run_id"):
        return commit_pending(snapshot_dir)
    marker.unlink(missing_ok=True)
    return 0


def commit_pending(snapshot_dir: Path) -> int:
    """Promote staged page baselines. Called only after a run fully succeeded,
    so a failed run never loses the page changes it found."""
    n = 0
    for p in (snapshot_dir / "pages").glob("*.json.pending"):
        p.replace(p.with_name(p.name[: -len(".pending")]))
        n += 1
    (snapshot_dir / "pages" / STAGED_MARKER).unlink(missing_ok=True)
    return n


def discard_pending(snapshot_dir: Path) -> None:
    for p in (snapshot_dir / "pages").glob("*.json.pending"):
        try:
            p.unlink()
        except OSError:
            pass


def _error_page(item: dict, exc: BaseException) -> dict:
    """An error record that never carries the raw URL or raw exception text."""
    from netguard import display_url, safe_error
    return {
        "page_type": item.get("kind") or KIND_WATCHLIST,
        "url": display_url(item.get("url") or ""),
        "status": "error",
        "changes": [],
        "domain": item.get("domain") or "",
        "company_name": item.get("company_name") or "",
        "kind": item.get("kind") or KIND_WATCHLIST,
        "error": safe_error(exc),
    }


def monitor_url(watched: dict, snapshot_dir: Path, fetch=None, stage: bool = False) -> dict:
    """Baseline or diff one URL. Never raises.

    Returns a page dict compatible with the existing briefing payload:
      page_type, url, status, changes
    plus domain / company_name / kind / error for grouping.
    """
    url = watched.get("url") or ""
    kind = watched.get("kind") or KIND_WATCHLIST
    domain = watched.get("domain") or _host_of(url)
    company = watched.get("company_name") or domain
    # Reports, digests and saved files show the URL without credentials,
    # query string or fragment (tokens hide there); only the fetch uses it.
    try:
        from netguard import display_url
        shown = display_url(url)
    except ImportError:
        shown = url.split("?", 1)[0].split("#", 1)[0]
    envelope = {
        "page_type": kind,
        "url": shown,
        "status": "error",
        "changes": [],
        "domain": domain,
        "company_name": company,
        "kind": kind,
        "error": "",
    }
    if not url:
        envelope["error"] = "missing url"
        return envelope

    try:
        html = fetch_page(url, fetch=fetch, allow_http_fallback=kind == KIND_WATCHLIST)
    except Exception as exc:
        envelope["error"] = f"fetch: {type(exc).__name__}"
        return envelope

    if not html:
        envelope["status"] = "error"
        envelope["error"] = "fetch failed"
        return envelope

    new_content = extract_text(html)
    new_hash = _hash(new_content)
    snap_file = _baseline_path(snapshot_dir, url)

    if not snap_file.exists():
        try:
            _write_baseline(snap_file, stage, json.dumps({
                "url": shown,
                "kind": kind,
                "date": clock.today_iso(),
                "content": new_content,
                "hash": new_hash,
            }, indent=2))
        except Exception as exc:
            envelope["error"] = f"baseline write: {type(exc).__name__}"
            return envelope
        envelope["status"] = "baseline"
        return envelope

    try:
        prev = json.loads(snap_file.read_text(encoding="utf-8"))
    except Exception:
        prev = {}

    # One baseline per day, matching the snapshots: a second run on the same
    # day compares against the baseline from before today (kept as "prior").
    # On a page's very first day there is no earlier one, so a rerun compares
    # against that day's first fetch (which then becomes "prior").
    today = clock.today_iso()
    same_day = prev.get("date") == today and isinstance(prev.get("prior"), dict)
    base = prev["prior"] if same_day else prev
    base_content = base.get("content") or {}
    base_hash = base.get("hash") or ""

    changes = [] if new_hash == base_hash else _diff_content(base_content, new_content)
    if new_hash != base_hash or same_day:
        try:
            _write_baseline(snap_file, stage, json.dumps({
                "url": shown,
                "kind": kind,
                "date": today,
                "content": new_content,
                "hash": new_hash,
                "prior": {"date": base.get("date", ""), "content": base_content, "hash": base_hash},
            }, indent=2))
        except Exception as exc:
            envelope["error"] = f"snapshot write: {type(exc).__name__}"
            # Still report the diff; the next run will see the old baseline again.
    envelope["status"] = "changed" if changes else "unchanged"
    envelope["changes"] = changes
    return envelope


def _group_results(pages: list[dict]) -> list[dict]:
    """Group per-URL pages into the page_changes shape the brief already reads."""
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for page in pages:
        key = page.get("domain") or page.get("url") or ""
        if key not in grouped:
            grouped[key] = {
                "domain": page.get("domain") or "",
                "company_name": page.get("company_name") or page.get("domain") or "",
                "has_changes": False,
                "pages": [],
            }
            order.append(key)
        card = grouped[key]
        card["pages"].append({
            "page_type": page.get("page_type") or page.get("kind") or KIND_WATCHLIST,
            "url": page.get("url") or "",
            "status": page.get("status") or "error",
            "changes": page.get("changes") or [],
            "error": page.get("error") or "",
        })
        if page.get("status") == "changed" and page.get("changes"):
            card["has_changes"] = True
    results = [grouped[k] for k in order]
    results.sort(key=lambda r: (0 if r["has_changes"] else 1, r["domain"]))
    return results


def monitor_all(
    competitors: list[dict],
    snapshot_dir: Path,
    workers: int = 8,
    *,
    own_url: str = "",
    extra_urls: list[str] | None = None,
    cap: int = URL_CAP,
    fetch=None,
    stage: bool = False,
    status: dict | None = None,
) -> list[dict]:
    """Monitor the capped URL list. Never raises. Empty list on a hard miss.

    `competitors` is the existing watchdog row shape: domain + company_name.
    `fetch` is injectable (tests). When omitted, a real HTTPS GET is used.
    """
    if stage:
        discard_pending(snapshot_dir)  # leftovers from a run that failed
    try:
        watched = resolve_watch_urls(
            own_url=own_url,
            extra_urls=extra_urls,
            competitors=competitors,
            cap=cap,
        )
        if not watched:
            return []
        # A mocked fetch is enough to run without the HTTP stack. A live
        # run without requests/bs4 has nothing it can do.
        if fetch is None and not _DEPS:
            return []

        pages: list[dict] = []
        worker_n = max(1, min(int(workers or 1), len(watched)))
        if worker_n == 1 or len(watched) == 1:
            for item in watched:
                try:
                    pages.append(monitor_url(item, snapshot_dir, fetch=fetch, stage=stage))
                except Exception as exc:
                    pages.append(_error_page(item, exc))
        else:
            with ThreadPoolExecutor(max_workers=worker_n) as ex:
                futures = {
                    ex.submit(monitor_url, item, snapshot_dir, fetch, stage): item
                    for item in watched
                }
                for fut in as_completed(futures):
                    item = futures[fut]
                    try:
                        pages.append(fut.result())
                    except Exception as exc:
                        pages.append(_error_page(item, exc))
        return _group_results(pages)
    except Exception:
        if status is not None:
            status["failed"] = True
        return []


# ── brief citations ──────────────────────────────────────────────────────────

def _excerpt(changes: list[dict], *, max_chars: int = 180) -> str:
    bits: list[str] = []
    for ch in changes[:3]:
        field = ch.get("field") or "Change"
        if ch.get("old") is not None and ch.get("new") is not None:
            if ch["new"]:
                bits.append(f"{field}: {ch['new']}")
            elif ch["old"]:
                bits.append(f"{field}: removed {ch['old']}")
        elif ch.get("added"):
            bits.append(f"{field}: {ch['added'][0]}")
        elif ch.get("removed"):
            bits.append(f"{field}: removed {ch['removed'][0]}")
    from netguard import clean_text  # page text is scraped: no control characters
    text = clean_text(" | ".join(str(b) for b in bits if b))
    if len(text) > max_chars:
        return text[: max_chars - 3].rstrip() + "..."
    return text


def citations(page_monitor_results: list[dict], *, limit: int = URL_CAP) -> list[dict]:
    """Short cited diffs for the weekly brief. Empty when nothing changed."""
    out: list[dict] = []
    for res in page_monitor_results or []:
        for page in res.get("pages") or []:
            if page.get("status") != "changed" or not page.get("changes"):
                continue
            url = page.get("url") or ""
            if not url:
                continue
            out.append({
                "url": url,
                "company_name": res.get("company_name") or res.get("domain") or "",
                "domain": res.get("domain") or "",
                "kind": page.get("page_type") or KIND_WATCHLIST,
                "label": KIND_LABELS.get(page.get("page_type"), page.get("page_type") or "Page"),
                "excerpt": _excerpt(page.get("changes") or []),
            })
            if len(out) >= limit:
                return out
    return out


def summarise_changes(page_monitor_results: list[dict]) -> str:
    """Compact plain-text summary of the cited page changes."""
    cited = citations(page_monitor_results)
    if not cited:
        return "No page content changes detected across the watched URLs."
    lines: list[str] = []
    for item in cited:
        lines.append(f"{item['company_name']} ({item['url']})")
        if item.get("excerpt"):
            lines.append(f"  {item['excerpt']}")
    return "\n".join(lines)
