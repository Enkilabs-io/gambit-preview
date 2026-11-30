#!/usr/bin/env python3
"""
test_page_monitor.py - capped URL list, baseline store, text-diff, digest citations.

No network. Fetch is a fixture map. Fixture-only checks for the
capped URL list, the baseline store and the text diff.

    python3 test_page_monitor.py
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import page_monitor
import watchdog


FAILURES: list[str] = []
CHECKS = 0


def check(cond, label):
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILURES.append(label)
        print(f"  FAIL  {label}")
    else:
        print(f"  PASS  {label}")
    return cond


def section(name):
    print(f"\n-- {name} " + "-" * max(0, 56 - len(name)))


def _html(title: str, h1: str, h2: str, para: str, desc: str = "") -> str:
    meta = f'<meta name="description" content="{desc}">' if desc else ""
    return (
        "<!doctype html><html><head>"
        f"<title>{title}</title>{meta}"
        "</head><body>"
        f"<h1>{h1}</h1><h2>{h2}</h2>"
        f"<p>{para}</p>"
        "</body></html>"
    )


STABLE_PARA = (
    "We help mid-market operators watch their category every week "
    "without buying another dashboard they will not open."
)
MOVED_PARA = (
    "We now publish public pricing on this page so a visitor can see "
    "the number before they get in touch."
)

OWNED = "https://acme.example"
PINNED = "https://northwind.example/pricing"
COMP_A = "https://northwind.example"
COMP_B = "https://vertex.example"

HTML = {
    OWNED + "/": _html("Acme", "Acme home", "What we do", STABLE_PARA, "Acme watches the category."),
    PINNED: _html("Pricing", "Plans", "Starter", STABLE_PARA, "Public pricing."),
    COMP_A + "/": _html("Northwind", "Northwind Works", "Practices", STABLE_PARA),
    COMP_B + "/": _html("Vertex", "Vertex Partners", "Platform", STABLE_PARA),
}


def _fetch_from(pages: dict):
    def fetch(url: str):
        if url not in pages:
            return None
        return pages[url]
    return fetch


def _raising_fetch(url: str):
    raise RuntimeError(f"network down for {url}")


# ---------------------------------------------------------------------------
section("cap is a hard ceiling")
# ---------------------------------------------------------------------------
check(page_monitor.URL_CAP == 8, "default cap is 8 (a handful, not a crawl)")

owned_plus_many = page_monitor.resolve_watch_urls(
    own_url="https://acme.example",
    extra_urls=[
        "https://northwind.example/pricing",
        "https://northwind.example/about",
        "https://vertex.example/plans",
    ],
    competitors=[
        {"domain": f"comp{i}.example", "company_name": f"Co {i}"}
        for i in range(20)
    ],
)
check(len(owned_plus_many) == page_monitor.URL_CAP,
      "owned + pinned + a 20-firm watchlist still yields exactly URL_CAP")
check(owned_plus_many[0]["kind"] == page_monitor.KIND_OWNED,
      "your own site takes the first slot")
check(owned_plus_many[0]["url"] == "https://acme.example/",
      "owned URL is normalized to https host with a root path")
pinned_kinds = [u["kind"] for u in owned_plus_many]
check(pinned_kinds.count(page_monitor.KIND_PINNED) == 3,
      "pinned category pages fill next, ahead of watchlist homepages")
check(sum(1 for u in owned_plus_many if u["kind"] == page_monitor.KIND_WATCHLIST) == 4,
      "remaining slots are watchlist homepages, not guessed /about /blog paths")

check(page_monitor.resolve_watch_urls(competitors=[
    {"domain": f"comp{i}.example", "company_name": f"Co {i}"} for i in range(20)
], cap=5) == page_monitor.resolve_watch_urls(competitors=[
    {"domain": f"comp{i}.example", "company_name": f"Co {i}"} for i in range(20)
], cap=5)[:5], "cap=5 is honored on a watchlist-only list")
check(len(page_monitor.resolve_watch_urls(
    competitors=[{"domain": f"comp{i}.example"} for i in range(20)], cap=5,
)) == 5, "watchlist-only list is truncated to the requested cap")
check(page_monitor.resolve_watch_urls(own_url="https://acme.example", cap=0) == [],
      "cap below 1 yields an empty list, not a bypass")


# ---------------------------------------------------------------------------
section("URL selection prefers owned + cited/public pages")
# ---------------------------------------------------------------------------
duped = page_monitor.resolve_watch_urls(
    own_url="https://acme.example/pricing",
    extra_urls=["https://acme.example/pricing/", "https://acme.example/pricing",
                "javascript:alert(1)", ""],
)
check(len(duped) == 1, "the same page is not watched twice under three spellings")
check(page_monitor.normalize_url("javascript:alert(1)") is None,
      "javascript: URLs are refused")
check(page_monitor.normalize_url("https://intranet.local/pricing") is None,
      "internal hosts are refused")
check(page_monitor.normalize_url("not a url") is None,
      "a bare word is not turned into a watched page")
check(page_monitor.normalize_url("http://acme.example:8080/p") == "http://acme.example:8080/p",
      "an explicit scheme and port are kept")
check(page_monitor.normalize_url("acme.example/p") == "https://acme.example/p",
      "a bare host gets https")
check(page_monitor.normalize_url("https://acme.example:443/") == "https://acme.example/",
      "a default port is dropped")

ranked = page_monitor.resolve_watch_urls(
    own_url="acme.example",
    extra_urls=["https://northwind.example/pricing"],
    competitors=[{"domain": "vertex.example", "company_name": "Vertex Partners"}],
)
check([u["kind"] for u in ranked] == [
    page_monitor.KIND_OWNED, page_monitor.KIND_PINNED, page_monitor.KIND_WATCHLIST
], "order is owned, then pinned, then watchlist")
check(ranked[2]["url"] == "https://vertex.example/",
      "a watchlist row becomes its homepage, not five guessed paths")


# ---------------------------------------------------------------------------
section("baseline store + change detection (no network)")
# ---------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    pages = dict(HTML)
    fetch = _fetch_from(pages)
    watched = page_monitor.resolve_watch_urls(
        own_url=OWNED,
        extra_urls=[PINNED],
        competitors=[
            {"domain": "northwind.example", "company_name": "Northwind Works"},
            {"domain": "vertex.example", "company_name": "Vertex Partners"},
        ],
    )
    first = page_monitor.monitor_all(
        [{"domain": "northwind.example", "company_name": "Northwind Works"},
         {"domain": "vertex.example", "company_name": "Vertex Partners"}],
        root,
        workers=1,
        own_url=OWNED,
        extra_urls=[PINNED],
        fetch=fetch,
    )
    check(all(
        p["status"] == "baseline"
        for r in first for p in r["pages"]
    ), "first run writes a baseline and reports no change")
    check(not any(r.get("has_changes") for r in first),
          "a baseline run is not a change event")
    snap_files = list((root / "pages").glob("*.json"))
    check(len(snap_files) == len(watched),
          "one baseline file per watched URL")
    payload = json.loads(snap_files[0].read_text())
    check("content" in payload and "hash" in payload and "url" in payload,
          "baseline file stores url, extracted content, and hash")
    # Pretend the baseline is from an earlier week (same-day reruns re-baseline).
    for _sf in snap_files:
        _p = json.loads(_sf.read_text())
        _p["date"] = "2020-01-01"
        _sf.write_text(json.dumps(_p))

    second = page_monitor.monitor_all(
        [{"domain": "northwind.example", "company_name": "Northwind Works"},
         {"domain": "vertex.example", "company_name": "Vertex Partners"}],
        root,
        workers=1,
        own_url=OWNED,
        extra_urls=[PINNED],
        fetch=fetch,
    )
    check(all(p["status"] == "unchanged" for r in second for p in r["pages"]),
          "identical HTML on the next run is unchanged")
    check(page_monitor.citations(second) == [],
          "unchanged pages produce no citations")

    pages[PINNED] = _html(
        "Pricing", "Plans", "New public pricing", MOVED_PARA, "Now on the page.",
    )
    third = page_monitor.monitor_all(
        [{"domain": "northwind.example", "company_name": "Northwind Works"},
         {"domain": "vertex.example", "company_name": "Vertex Partners"}],
        root,
        workers=1,
        own_url=OWNED,
        extra_urls=[PINNED],
        fetch=_fetch_from(pages),
    )
    cited = page_monitor.citations(third)
    check(any(r.get("has_changes") for r in third),
          "a real text change is detected")
    check(len(cited) == 1, "only the moved URL is cited")
    check(cited[0]["url"] == PINNED, "the citation carries the source URL")
    check("pricing" in cited[0]["url"],
          "the cited URL is the category page that actually moved")
    check(cited[0]["excerpt"], "the citation carries a short excerpt")


# ---------------------------------------------------------------------------
section("monitor_all itself enforces the cap")
# ---------------------------------------------------------------------------
seen_urls: list[str] = []

def _counting_fetch(url: str):
    seen_urls.append(url)
    return HTML.get(url) or _html("X", "X", "Section", STABLE_PARA)

with tempfile.TemporaryDirectory() as tmp:
    page_monitor.monitor_all(
        [{"domain": f"comp{i}.example", "company_name": f"Co {i}"} for i in range(20)],
        Path(tmp),
        workers=1,
        own_url="https://acme.example",
        extra_urls=["https://northwind.example/pricing"],
        fetch=_counting_fetch,
    )
check(len(seen_urls) <= page_monitor.URL_CAP,
      f"monitor_all fetched {len(seen_urls)} URLs, at or under the cap")
check(any(u.startswith("https://acme.example") for u in seen_urls),
      "the owned site is among the fetched URLs")


# ---------------------------------------------------------------------------
section("fail soft on fetch errors")
# ---------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    mixed_pages = {
        COMP_A + "/": HTML[COMP_A + "/"],
        COMP_B + "/": None,  # fetch miss
    }

    def mixed_fetch(url: str):
        if url.startswith("https://vertex.example"):
            raise RuntimeError("timeout")
        val = mixed_pages.get(url)
        if val is None and url in mixed_pages:
            return None
        return val or HTML.get(url)

    results = page_monitor.monitor_all(
        [{"domain": "northwind.example", "company_name": "Northwind Works"},
         {"domain": "vertex.example", "company_name": "Vertex Partners"}],
        root,
        workers=1,
        fetch=mixed_fetch,
    )
    statuses = {p["url"]: p["status"] for r in results for p in r["pages"]}
    check(any(s == "baseline" for s in statuses.values()),
          "a good fetch still writes a baseline when a sibling URL fails")
    check(any(s == "error" for s in statuses.values()),
          "a failed fetch is recorded as error, not a crash")
    check(page_monitor.citations(results) == [],
          "a fetch miss is not cited as a content change")

    raised = page_monitor.monitor_url(
        {"url": "https://ghost.example/", "domain": "ghost.example",
         "company_name": "Ghost", "kind": "watchlist"},
        root,
        fetch=_raising_fetch,
    )
    check(raised["status"] == "error", "a raising fetch becomes status=error")
    check(raised.get("changes") == [], "a raising fetch emits no diff")

# The helper is what run_watchdog calls. Pin that a raised monitor is [].
_orig = page_monitor.monitor_all


def _boom(*_a, **_k):
    raise RuntimeError("page monitor exploded")


page_monitor.monitor_all = _boom  # type: ignore
try:
    emptied = watchdog.safe_page_changes(
        [{"domain": "northwind.example"}],
        Path("/tmp"),
        own_url="https://acme.example",
    )
finally:
    page_monitor.monitor_all = _orig  # type: ignore
check(emptied == [], "safe_page_changes returns [] when the monitor raises")
check(isinstance(emptied, list), "the fail-soft result is still a list")


# ---------------------------------------------------------------------------
section("Monday digest path: cited when changed, quiet when not")
# ---------------------------------------------------------------------------
changed_payload = [{
    "domain": "northwind.example",
    "company_name": "Northwind Works",
    "has_changes": True,
    "pages": [{
        "page_type": "pinned",
        "url": PINNED,
        "status": "changed",
        "changes": [
            {"field": "Main headline", "old": "Plans", "new": "New public pricing"},
        ],
    }],
}]

# ---------------------------------------------------------------------------
section("user-facing copy has no em dash")
# ---------------------------------------------------------------------------
src = Path(page_monitor.__file__).read_text(encoding="utf-8")
# KIND_LABELS and summarise_changes are the strings a reader can see.
for label in page_monitor.KIND_LABELS.values():
    check("\u2014" not in label, f"kind label {label!r} has no em dash")
check("\u2014" not in page_monitor.summarise_changes(changed_payload),
      "summarise_changes emits no em dash")


# ---------------------------------------------------------------------------
section("a same-day rerun still reports the change against the earlier baseline")
# ---------------------------------------------------------------------------
import json as _json
import tempfile as _tf
with _tf.TemporaryDirectory() as _td:
    _dir = Path(_td)
    _u = "https://same-day.example/"
    _w = {"url": _u, "kind": "watchlist", "domain": "same-day.example", "company_name": "S"}
    page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "Old headline", "x", "p")}))
    _bf = page_monitor._baseline_path(_dir, _u)
    _again = page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "Other", "x", "p")}))
    check(_again["status"] == "changed", "a rerun on the first day compares against that day's first fetch")
    _third = page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "Old headline", "x", "p")}))
    check(_third["status"] == "unchanged", "and keeps comparing against the first fetch, not the rerun")
    _old = _json.loads(_bf.read_text())
    _old["date"] = "2020-01-01"
    _bf.write_text(_json.dumps(_old))
    _new = _fetch_from({_u: _html("A", "New headline", "x", "p")})
    _r1 = page_monitor.monitor_url(_w, _dir, fetch=_new)
    _r2 = page_monitor.monitor_url(_w, _dir, fetch=_new)
    check(_r1["status"] == "changed", "first run of the day sees the change")
    check(_r2["status"] == "changed" and _r2["changes"] == _r1["changes"],
          "a same-day rerun reports the same change")
    # The same through the real staged path the watchdog uses (stage, then commit).
    _old = _json.loads(_bf.read_text())
    _old = {**_old.get("prior", _old), "url": _old["url"], "kind": _old["kind"]}
    _old["date"] = "2020-01-01"
    _old.pop("prior", None)
    _bf.write_text(_json.dumps(_old))
    _s1 = page_monitor.monitor_url(_w, _dir, fetch=_new, stage=True)
    page_monitor.commit_pending(_dir)
    _s2 = page_monitor.monitor_url(_w, _dir, fetch=_new, stage=True)
    page_monitor.commit_pending(_dir)
    _s3 = page_monitor.monitor_url(_w, _dir, fetch=_new, stage=True)
    page_monitor.commit_pending(_dir)
    check(_s1["status"] == "changed" and _s2["changes"] == _s1["changes"] == _s3["changes"],
          "staged same-day reruns keep reporting the change against the earlier day")
    check(_json.loads(_bf.read_text())["prior"]["date"] == "2020-01-01",
          "the earlier day's baseline is kept as prior across reruns")

# ---------------------------------------------------------------------------
section("staged baselines are only kept after a successful run")
# ---------------------------------------------------------------------------
with _tf.TemporaryDirectory() as _td:
    _dir = Path(_td)
    _u = "https://staged.example/"
    _w = {"url": _u, "kind": "watchlist", "domain": "staged.example", "company_name": "S"}
    page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "H", "x", "p")}), stage=True)
    _bf = page_monitor._baseline_path(_dir, _u)
    check(not _bf.exists(), "a staged baseline is not committed yet")
    page_monitor.discard_pending(_dir)
    check(not list((_dir / "pages").glob("*.pending")), "a failed run's staged baselines are discarded")
    page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "H", "x", "p")}), stage=True)
    check(page_monitor.commit_pending(_dir) == 1 and _bf.exists(), "commit promotes staged baselines")

section("baselines staged by a run that saved its snapshot are recovered")
with _tf.TemporaryDirectory() as _td:
    _dir = Path(_td)
    _u = "https://staged.example/"
    _w = {"url": _u, "kind": "watchlist", "domain": "staged.example", "company_name": "S"}
    page_monitor.monitor_url(_w, _dir, fetch=_fetch_from({_u: _html("A", "H", "x", "p")}), stage=True)
    _bf = page_monitor._baseline_path(_dir, _u)
    page_monitor.mark_staged(_dir, "2026-11-30", "run1")
    (_dir / "2026-11-30.json").write_text(json.dumps({"date": "2026-11-30", "run_id": "run2", "records": []}))
    check(page_monitor.recover_staged(_dir) == 0 and not _bf.exists(),
          "a snapshot from another run does not promote them")
    page_monitor.mark_staged(_dir, "2026-11-30", "run2")
    check(page_monitor.recover_staged(_dir) == 1 and _bf.exists(),
          "the snapshot saved by the staging run promotes them")
    check(not (_dir / "pages" / page_monitor.STAGED_MARKER).exists(), "the marker is cleared")

# ---------------------------------------------------------------------------
section("HTTP fallback only when HTTPS is unreachable")
# ---------------------------------------------------------------------------
# Matches README.md: a watchlist homepage falls back to plain HTTP only when
# it cannot be reached over HTTPS, not when HTTPS answers with 4xx or 5xx.

_fb_seen: list[str] = []


def _https_error_http_ok(url: str):
    """HTTPS answers (non-200, so _fetch would return None); HTTP would work."""
    _fb_seen.append(url)
    if url.startswith("https://"):
        return None
    return _html("Home", "Home", "Section", "plain http body only")


def _https_down_http_ok(url: str):
    """HTTPS cannot be reached; HTTP would work."""
    _fb_seen.append(url)
    if url.startswith("https://"):
        raise ConnectionError("connection refused")
    return _html("Home", "Home", "Section", "plain http body only")


_fb_seen.clear()
_got = page_monitor.fetch_page(
    "https://acme.example/", fetch=_https_error_http_ok, allow_http_fallback=True,
)
check(_got is None and _fb_seen == ["https://acme.example/"],
      "HTTPS 403/500 is not retried over HTTP, even when HTTP would return a body")

_fb_seen.clear()
_got = page_monitor.fetch_page(
    "https://acme.example/", fetch=_https_down_http_ok, allow_http_fallback=True,
)
check(_got is not None and "plain http body only" in _got
      and _fb_seen == ["https://acme.example/", "http://acme.example/"],
      "unreachable HTTPS (DNS/connect/TLS/timeout) falls back to HTTP")

_fb_seen.clear()
_got = page_monitor.fetch_page(
    "https://acme.example/", fetch=_https_down_http_ok, allow_http_fallback=False,
)
check(_got is None and _fb_seen == ["https://acme.example/"],
      "a non-watchlist HTTPS URL is never downgraded, even when unreachable")

# ---------------------------------------------------------------------------
print("\nreported URLs never carry tokens")
import netguard  # noqa: E402
check("T0/B0/secret" not in netguard.safe_error(RuntimeError("POST https://hooks.slack.com/services/T0/B0/secret failed")),
      "a Slack webhook path is never shown")
check(netguard.display_url("https://u:p@a.example:8443/pricing?token=s3cret#x") == "https://a.example:8443/pricing",
      "query, fragment and credentials are trimmed for display")
with tempfile.TemporaryDirectory() as _td2:
    _res = page_monitor.monitor_url({"url": "https://a.example/p?key=s3cret", "kind": "watchlist",
                                     "domain": "a.example"}, Path(_td2),
                                    fetch=lambda u: "<html><body><h1>Hi</h1><p>" + "words " * 40 + "</p></body></html>")
    _stored = "".join(p.read_text() for p in Path(_td2).rglob("*") if p.is_file())
check(_res["url"] == "https://a.example/p", "a page result shows the URL without its query")
check("s3cret" not in _stored, "no saved baseline keeps the token")

check(page_monitor._homepage_for_domain("acme.example:8443") == "https://acme.example:8443/",
      "a watchlist homepage keeps its port")
check(page_monitor._homepage_for_domain("www.acme.example") == "https://www.acme.example/",
      "a watchlist homepage keeps the host as written")

_added = page_monitor._diff_content({"title": "Acme"}, {"title": "Acme", "h1": "Now with AI agents"})
check(_added == [{"field": "Main headline", "old": "", "new": "Now with AI agents"}],
      "a headline that appears is reported")
_removed = page_monitor._diff_content({"meta_desc": "Fast payroll"}, {"meta_desc": ""})
check(_removed == [{"field": "Meta description", "old": "Fast payroll", "new": ""}],
      "a meta description that disappears is reported")
check(page_monitor._excerpt(_removed) == "Meta description: removed Fast payroll",
      "a removed field reads as removed in the citation")
check(page_monitor._diff_content({"title": ""}, {}) == [], "an absent field on both sides is not a change")

# ---------------------------------------------------------------------------
print("\n" + "=" * 64)
if FAILURES:
    print(f"FAILED - {len(FAILURES)} of {CHECKS} checks")
    for f in FAILURES:
        print(f"  · {f}")
    raise SystemExit(1)
print(f"PASSED - {CHECKS} checks")
