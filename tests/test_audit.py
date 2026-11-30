"""
test_audit.py - offline assertion suite for audit.py.

`demo_generate.py` exercises the writers and confirms nothing crashed. It does
not pin a single number. This file pins the parts a change can break silently:

  * the scoring rubric - every signal's point value and its true 95-point ceiling
  * the priority-tier boundaries (34/35, 64/65, 84/85)
  * signal parsing - llms.txt spec validity and soft-404 rejection, robots.txt
    policy classification, sitemap counting, homepage structured data
  * `fetch()`'s retry-and-backoff contract and the per-host politeness delay
  * `load_domains()`'s CSV sniffing, including the pinned-ATS columns

Every point in `score_audit()` is shown to the reader as an explainable number,
so a rubric change should be a deliberate edit to this file, not a surprise.

No network: `fetch()` is tested against a fake session, and everything else is
a pure function over canned strings. Run: python3 test_audit.py
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import audit


PASSED: list[str] = []


def check(label: str, ok: bool) -> None:
    if not ok:
        raise AssertionError(label)
    PASSED.append(label)
    print(f"  PASS  {label}")


# ── fakes ────────────────────────────────────────────────────────────────────


class FakeResp:
    """Stands in for requests.Response.

    `content` is a property backed by `_content` exactly as the real class is -
    `fetch()` streams a body and then assigns `r._content`, so a fake with a
    plain `content` attribute would silently not reflect the truncation.
    """

    def __init__(self, text: str = "", status: int = 200, headers: dict | None = None):
        self.text = text
        self.status_code = status
        self.headers = headers or {}
        self._content = text.encode()

    @property
    def content(self) -> bytes:
        return self._content

    def iter_content(self, chunk_size=16_384):
        data = self._content
        for i in range(0, max(len(data), 1), chunk_size):
            yield data[i:i + chunk_size]


class FakeSession:
    """Returns a scripted sequence of responses/exceptions, one per call."""

    def __init__(self, script: list):
        self.script = list(script)
        self.headers = {}
        self.calls = 0

    def get(self, url, **kw):
        self.calls += 1
        item = self.script.pop(0) if self.script else FakeResp(status=404)
        if isinstance(item, Exception):
            raise item
        return item


def _blank() -> audit.DomainAudit:
    """A domain with every signal absent - the 0-point floor."""
    return audit.DomainAudit(domain="blank.test", robots_ai_policy="no_robots")


def _perfect() -> audit.DomainAudit:
    """A domain with every scored signal present - the 95-point ceiling."""
    return audit.DomainAudit(
        domain="perfect.test",
        has_llms_txt=True, llms_txt_valid=True,
        has_llms_full_txt=True,
        has_robots_txt=True, robots_ai_policy="unrestricted",
        has_sitemap=True,
        has_schema_org=True,
        has_og_tags=True,
        has_meta_description=True,
    )


# ── the scoring rubric ───────────────────────────────────────────────────────


def test_score_bounds():
    score, priority, findings, breakdown = audit.score_audit(_blank())
    check("empty domain scores 0", score == 0)
    check("empty domain is a Critical Gap", priority == "Critical Gap")
    check("empty domain reports a finding per missing signal", len(findings) >= 7)

    score, priority, findings, breakdown = audit.score_audit(_perfect())
    check("fully-signalled domain scores 95", score == 95)
    check("fully-signalled domain is Best-in-Class", priority == "Best-in-Class")
    check("fully-signalled domain has no findings", findings == [])


def test_max_achievable_score_is_95():
    """The rubric's weights sum to 95, not the 100 the docstring once claimed.

    Deliberately pinned rather than fixed: the score is diffed week-over-week,
    so rebalancing any weight would move every historical score at once and fire
    spurious score_up / score_down events across every watchlist. If a
    future change does rebalance the rubric, this number must move with it as a
    conscious decision.
    """
    check("no signal combination can exceed 95", audit.score_audit(_perfect())[0] == 95)
    check("the scale is still clamped to 0-100",
          0 <= audit.score_audit(_perfect())[0] <= 100)


def test_score_breakdown_sums_to_score():
    for name, rec in (("blank", _blank()), ("perfect", _perfect())):
        score, _, _, breakdown = audit.score_audit(rec)
        check(f"{name}: breakdown sums to the reported score",
              sum(breakdown.values()) == score)


def test_each_signal_is_worth_its_documented_points():
    """The rubric in score_audit's docstring is documented to users. Pin it."""
    base, _, _, _ = audit.score_audit(_blank())

    def delta(**changes) -> int:
        rec = _blank()
        for k, v in changes.items():
            setattr(rec, k, v)
        return audit.score_audit(rec)[0] - base

    check("llms.txt present is worth 30", delta(has_llms_txt=True) == 30)
    check("llms.txt spec-valid bonus is worth 5",
          delta(has_llms_txt=True, llms_txt_valid=True) == 35)
    check("llms-full.txt is worth 10", delta(has_llms_full_txt=True) == 10)
    check("an open AI bot policy is worth 15",
          delta(has_robots_txt=True, robots_ai_policy="unrestricted") == 15)
    check("a selective AI bot policy is worth 10",
          delta(has_robots_txt=True, robots_ai_policy="selective") == 10)
    check("blocking all AI bots is worth 0",
          delta(has_robots_txt=True, robots_ai_policy="blocks_all_ai") == 0)
    check("sitemap.xml is worth 10", delta(has_sitemap=True) == 10)
    check("Schema.org is worth 15", delta(has_schema_org=True) == 15)
    check("Open Graph is worth 5", delta(has_og_tags=True) == 5)
    check("meta description is worth 5", delta(has_meta_description=True) == 5)


def test_spec_valid_bonus_requires_the_file():
    """llms_txt_valid without has_llms_txt must not award the bonus alone."""
    rec = _blank()
    rec.llms_txt_valid = True
    check("spec-valid bonus is not awarded without the file",
          audit.score_audit(rec)[0] == 0)


def test_blocking_all_ai_is_called_out():
    rec = _blank()
    rec.has_robots_txt, rec.robots_ai_policy = True, "blocks_all_ai"
    _, _, findings, _ = audit.score_audit(rec)
    check("blocks_all_ai produces a 'blocks all major AI crawlers' finding",
          any("blocks all major AI crawlers" in f for f in findings))


def test_priority_tier_boundaries():
    """The four tiers are documented; their edges are exact."""
    import itertools

    # llms_txt_valid is included because its +5 bonus is the only way to reach
    # some totals (95 among them) - omitting it makes the search miss them.
    flags = ("has_llms_txt", "has_llms_full_txt", "has_sitemap",
             "has_schema_org", "has_og_tags", "has_meta_description",
             "llms_txt_valid")

    def tier_at(target: int) -> str:
        """Find any signal combination scoring exactly `target`, and return its
        tier. Searched exhaustively rather than built greedily - greedy cannot
        reach every reachable total (80 needs the 15-point robots policy that a
        greedy pass has already spent its budget past)."""
        for policy in ("no_robots", "selective", "unrestricted"):
            for bits in itertools.product((False, True), repeat=len(flags)):
                rec = _blank()
                for attr, on in zip(flags, bits):
                    setattr(rec, attr, on)
                if policy != "no_robots":
                    rec.has_robots_txt, rec.robots_ai_policy = True, policy
                score, priority, _, _ = audit.score_audit(rec)
                if score == target:
                    return priority
        raise AssertionError(f"no signal combination scores exactly {target}")

    for score, want in ((0, "Critical Gap"), (30, "Critical Gap"),
                        (35, "Needs Work"), (60, "Needs Work"),
                        (65, "AI-Ready"), (80, "AI-Ready"),
                        (85, "Best-in-Class"), (95, "Best-in-Class")):
        check(f"score {score} is '{want}'", tier_at(score) == want)


# ── signal parsing ───────────────────────────────────────────────────────────


def test_check_llms_txt():
    spec = "# Acme\n\n## Docs\n\n- [Guide](https://acme.example/guide)\n- [API](https://acme.example/api)\n"
    present, size, valid = audit.check_llms_txt(FakeResp(spec))
    check("a spec-compliant llms.txt is present and valid", present and valid)
    check("llms.txt size is the byte length", size == len(spec.encode()))

    prose = "Acme Corporation is a company that makes things for people who need them.\n"
    present, _, valid = audit.check_llms_txt(FakeResp(prose))
    check("prose without an H1 or link list is present but invalid",
          present and not valid)

    soft404 = "<!DOCTYPE html><html><body>Page not found</body></html>"
    present, _, _ = audit.check_llms_txt(FakeResp(soft404))
    check("an HTML soft-404 is not counted as an llms.txt", not present)

    present, _, _ = audit.check_llms_txt(FakeResp("# Hi\n"))
    check("a file under 30 bytes is not counted", not present)

    check("a 404 is not counted", audit.check_llms_txt(FakeResp("x", 404))[0] is False)
    check("a missing response is not counted", audit.check_llms_txt(None)[0] is False)


def test_check_robots_policy():
    _, policy, blocked, allowed = audit.check_robots(FakeResp("User-agent: *\nDisallow:\n"))
    check("an empty Disallow is unrestricted", policy == "unrestricted")
    check("unrestricted blocks nothing", blocked == [])

    body = "\n".join(f"User-agent: {bot}\nDisallow: /" for bot in audit.AI_BOTS)
    _, policy, blocked, _ = audit.check_robots(FakeResp(body))
    check("blocking every known AI bot is blocks_all_ai", policy == "blocks_all_ai")
    check("blocks_all_ai lists every bot", len(blocked) == len(audit.AI_BOTS))

    one = next(iter(audit.AI_BOTS))
    _, policy, blocked, _ = audit.check_robots(
        FakeResp(f"User-agent: *\nDisallow:\n\nUser-agent: {one}\nDisallow: /\n"))
    check("blocking a single AI bot is selective", policy == "selective")
    check("selective names the blocked bot", blocked == [one])

    present, policy, blocked, allowed = audit.check_robots(None)
    check("a missing robots.txt is no_robots", policy == "no_robots" and not present)
    check("no_robots optimistically lists every bot as allowed",
          len(allowed) == len(audit.AI_BOTS))

    _, policy, _, _ = audit.check_robots(FakeResp("<html><body>404</body></html>"))
    check("an HTML soft-404 robots.txt is no_robots", policy == "no_robots")


def test_wildcard_disallow_blocks_bots_without_their_own_group():
    _, policy, blocked, _ = audit.check_robots(FakeResp("User-agent: *\nDisallow: /\n"))
    check("a wildcard Disallow: / blocks every AI bot", policy == "blocks_all_ai")


def test_check_sitemap():
    xml = "<urlset>" + "<url><loc>https://a.test/1</loc></url>" * 42 + "</urlset>"
    present, count = audit.check_sitemap(FakeResp(xml))
    check("sitemap URL count is the <loc> count", present and count == 42)
    check("a missing sitemap counts 0", audit.check_sitemap(None) == (False, 0))
    check("an HTML soft-404 sitemap is not present",
          audit.check_sitemap(FakeResp("<html>nope</html>")) == (False, 0))
    check("a plain-text error page is not a sitemap",
          audit.check_sitemap(FakeResp("Not found")) == (False, 0))
    check("unrelated XML is not a sitemap",
          audit.check_sitemap(FakeResp("<?xml version='1.0'?><error>gone</error>")) == (False, 0))
    check("a sitemap index counts",
          audit.check_sitemap(FakeResp("<sitemapindex><sitemap><loc>https://a.test/s1.xml</loc></sitemap></sitemapindex>")) == (True, 1))
    check("a plain-text URL list counts",
          audit.check_sitemap(FakeResp("https://a.test/1\nhttps://a.test/2\n")) == (True, 2))


def test_check_homepage():
    html = """<!DOCTYPE html><html><head>
      <meta property="og:title" content="Acme"/>
      <meta name="description" content="We make things."/>
      <script type="application/ld+json">{"@type": "Organization", "name": "Acme"}</script>
    </head><body></body></html>"""
    status, has_schema, types, has_og, has_desc = audit.check_homepage(FakeResp(html))
    check("homepage status is passed through", status == 200)
    check("JSON-LD @type is extracted", has_schema and types == ["Organization"])
    check("Open Graph tags are detected", has_og)
    check("meta description is detected", has_desc)

    status, has_schema, types, has_og, has_desc = audit.check_homepage(
        FakeResp("<html><head></head><body>bare</body></html>"))
    check("a bare page reports no signals",
          not has_schema and not types and not has_og and not has_desc)

    _, has_schema, _, _, _ = audit.check_homepage(
        FakeResp('<script type="application/ld+json">{not json</script>'))
    check("malformed JSON-LD is skipped, not fatal", not has_schema)

    check("a missing homepage reports status 0",
          audit.check_homepage(None) == (0, False, [], False, False))


def test_normalize_domain():
    for raw, want in (("HTTPS://WWW.Acme.example/path", "www.acme.example"),
                      ("www.acme.example", "www.acme.example"),
                      ("  acme.example  ", "acme.example"),
                      ("http://acme.co.uk", "acme.co.uk")):
        check(f"normalize_domain({raw!r}) -> {want}", audit.normalize_domain(raw) == want)


# ── AI visibility ────────────────────────────────────────────────────────────


def test_ai_visibility():
    vendor, bots = next(iter(audit.AI_VENDORS.items()))

    rec = audit.DomainAudit(domain="v.test", has_robots_txt=True, blocked_ai_bots=list(bots))
    check(f"{vendor}: all bots blocked reads 'blocked'",
          audit.compute_ai_visibility(rec)[vendor] == "blocked")

    rec = audit.DomainAudit(domain="v.test", has_robots_txt=True, blocked_ai_bots=[])
    check(f"{vendor}: no bots blocked reads 'visible'",
          audit.compute_ai_visibility(rec)[vendor] == "visible")

    multi = [v for v, b in audit.AI_VENDORS.items() if len(b) > 1]
    if multi:
        v = multi[0]
        rec = audit.DomainAudit(domain="v.test", has_robots_txt=True,
                                blocked_ai_bots=[audit.AI_VENDORS[v][0]])
        check(f"{v}: some bots blocked reads 'partial'",
              audit.compute_ai_visibility(rec)[v] == "partial")


# ── fetch: retries, backoff, politeness ──────────────────────────────────────


def test_fetch_retries_5xx_then_succeeds():
    s = FakeSession([FakeResp("", 503), FakeResp("", 503), FakeResp("ok", 200)])
    r = audit.fetch("https://retry.test/x", s, retries=2)
    check("a 5xx is retried until it succeeds", r is not None and r.status_code == 200)
    check("all three attempts were made", s.calls == 3)


def test_fetch_gives_up_after_retries():
    s = FakeSession([FakeResp("", 500), FakeResp("", 500), FakeResp("", 500)])
    r = audit.fetch("https://down.test/x", s, retries=2)
    check("the last 5xx response is returned rather than None",
          r is not None and r.status_code == 500)
    check("retries stop at the configured count", s.calls == 3)


def test_fetch_retries_timeouts():
    import requests as _rq
    s = FakeSession([_rq.Timeout(), _rq.ConnectionError(), FakeResp("ok", 200)])
    r = audit.fetch("https://flaky.test/x", s, retries=2)
    check("a timeout and a reset are both retried", r is not None and r.status_code == 200)
    check("a single timeout no longer marks a domain Unreachable", s.calls == 3)


def test_fetch_does_not_retry_hard_failures():
    import requests as _rq
    s = FakeSession([_rq.TooManyRedirects(), FakeResp("ok", 200)])
    r = audit.fetch("https://bad.test/x", s, retries=2)
    check("a non-transient RequestException is not retried", r is None)
    check("a hard failure costs exactly one attempt", s.calls == 1)


def test_fetch_dns_rebinding_notes_blocked_without_retry():
    import socket
    import netguard
    orig_assert = netguard.assert_host_public_for_fetch
    orig_gai = socket.getaddrinfo
    orig_sleep = audit.time.sleep
    netguard.assert_host_public_for_fetch = lambda h: None
    socket.getaddrinfo = lambda host, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", port or 80)),
    ]
    audit.time.sleep = lambda s: None
    calls = [0]
    s = netguard.guarded_session()
    orig_get = s.get
    def counting_get(url, **kw):
        calls[0] += 1
        return orig_get(url, **kw)
    s.get = counting_get
    try:
        r = audit.fetch("http://rebind-dns.example/x", s, retries=2)
        check("changing DNS to a private address returns None", r is None)
        check("the refusal is noted as blocked", getattr(s, "last_fetch_failure", "") == "blocked")
        check("the refusal is not retried", calls[0] == 1)
    finally:
        netguard.assert_host_public_for_fetch = orig_assert
        socket.getaddrinfo = orig_gai
        audit.time.sleep = orig_sleep


def test_http_fallback_only_after_a_transport_failure():
    import requests as _rq
    import netguard
    orig_h = audit._hiring
    audit._hiring = None
    try:
        for label, exc, falls_back in (
            ("a connection error", _rq.ConnectionError(), True),
            ("a timeout", _rq.Timeout(), True),
            ("an https to http redirect refused by the guard", netguard.BlockedHost("downgrade"), False),
            ("a redirect loop", _rq.TooManyRedirects(), False),
        ):
            urls = []

            class S(FakeSession):
                def get(self, url, **kw):
                    urls.append(url)
                    if url.startswith("https://"):
                        raise exc
                    return FakeResp("<html></html>")

            orig_ms = audit.make_session
            audit.make_session = lambda: S([])
            orig_sleep = audit.time.sleep
            audit.time.sleep = lambda s: None
            try:
                a = audit.audit_domain("acme.test")
            finally:
                audit.make_session, audit.time.sleep = orig_ms, orig_sleep
            tried_http = any(u.startswith("http://") for u in urls)
            check(f"{label}: plain HTTP fallback is {'used' if falls_back else 'not used'}",
                  tried_http == falls_back and (falls_back or a.error))
    finally:
        audit._hiring = orig_h


def test_dns_failure_does_not_suggest_private_network_switch():
    import socket
    orig_gai = socket.getaddrinfo
    socket.getaddrinfo = lambda *a, **k: (_ for _ in ()).throw(socket.gaierror(8, "nxdomain"))
    orig_h = audit._hiring
    audit._hiring = None
    orig_sleep = audit.time.sleep
    audit.time.sleep = lambda s: None
    try:
        a = audit.audit_domain("nxdomain.example.test")
        check("DNS failure is reported as unreachable",
              a.error == "Unreachable (timeout or DNS)")
        check("DNS failure does not mention the private-network switch",
              "GAMBIT_ALLOW_PRIVATE_NETWORKS" not in (a.error or ""))
    finally:
        socket.getaddrinfo = orig_gai
        audit._hiring = orig_h
        audit.time.sleep = orig_sleep


def test_private_dns_answer_reports_refusal():
    import socket
    orig_gai = socket.getaddrinfo
    port = 443

    def fake_gai(host, p, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", p or port))]

    socket.getaddrinfo = fake_gai
    orig_h = audit._hiring
    audit._hiring = None
    orig_sleep = audit.time.sleep
    audit.time.sleep = lambda s: None
    try:
        a = audit.audit_domain("fake-public.example.test")
        err = a.error or ""
        check("a private DNS answer is reported as refused", err.startswith("Refused:"))
        check("a private DNS refusal names the private-network switch",
              "GAMBIT_ALLOW_PRIVATE_NETWORKS" in err)
    finally:
        socket.getaddrinfo = orig_gai
        audit._hiring = orig_h
        audit.time.sleep = orig_sleep


def test_xlsx_survives_control_characters_from_a_hostile_site():
    import tempfile
    from pathlib import Path as _P
    rec = audit.DomainAudit(domain="x.test", has_schema_org=True, schema_types=["Org\x07anization", "=cmd"])
    with tempfile.TemporaryDirectory() as td:
        out = _P(td) / "r.xlsx"
        audit.write_xlsx([rec], out)
        from openpyxl import load_workbook
        ws = load_workbook(out).active
        cells = [c.value for c in ws[2] if isinstance(c.value, str)]
    check("a control character in scraped text no longer aborts the Excel export",
          any("Organization" in c and "\x07" not in c for c in cells))


def test_fetch_truncates_oversized_bodies():
    s = FakeSession([FakeResp("x" * (audit.MAX_BODY_BYTES + 50_000))])
    r = audit.fetch("https://big.test/x", s, retries=0)
    check("an oversized body is truncated at MAX_BODY_BYTES",
          r is not None and len(r.content) <= audit.MAX_BODY_BYTES + 16_384)


def test_politeness_delay_is_per_host():
    audit._last_request_at.clear()
    t0 = time.monotonic()
    audit._polite_wait("a.test")
    audit._polite_wait("b.test")
    check("different hosts do not wait on each other",
          time.monotonic() - t0 < audit.POLITENESS_DELAY)

    t0 = time.monotonic()
    audit._polite_wait("a.test")
    waited = time.monotonic() - t0
    check("a second request to the same host waits POLITENESS_DELAY",
          waited >= audit.POLITENESS_DELAY * 0.8)
    audit._last_request_at.clear()


# ── CSV loading ──────────────────────────────────────────────────────────────


def _load(text: str) -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "watchlist.csv"
        p.write_text(text, encoding="utf-8")
        return audit.load_domains(p)


def test_load_domains_variants():
    rows = _load("domain,name\nacme.example,Acme Corp\nbeta.example,Beta\n")
    check("a header with domain+name is detected",
          [r["domain"] for r in rows] == ["acme.example", "beta.example"])
    check("company names are carried through", rows[0]["company_name"] == "Acme Corp")

    rows = _load("acme.example\nbeta.example\n")
    check("a bare-domain CSV with no header works",
          [r["domain"] for r in rows] == ["acme.example", "beta.example"])

    rows = _load("website,company\nhttps://www.acme.example/,Acme\n")
    check("website/company column aliases are detected",
          len(rows) == 1 and rows[0]["company_name"] == "Acme")
    # load_domains normalizes each entry to its host, so nothing else in a
    # pasted URL (credentials, path, query) travels further.
    check("a full URL is reduced to its host when loaded", rows[0]["domain"] == "www.acme.example")


def test_company_column_prefers_an_exact_name_header():
    rows = _load("company_id,domain,company_name,filename\n17,acme.example,Acme Corp,report.pdf\n")
    check("company_name wins over company_id and filename", rows[0]["company_name"] == "Acme Corp")
    rows = _load("namespace,domain,name\nns1,acme.example,Acme\n")
    check("name wins over namespace", rows[0]["company_name"] == "Acme")
    rows = _load("domain,company_id,filename\nacme.example,17,report.pdf\n")
    check("company_id and filename alone are not a company name", rows[0]["company_name"] == "")
    rows = _load("name,company,domain\nShort,Long Name Inc,acme.example\n")
    check("company is preferred over name when both exist", rows[0]["company_name"] == "Long Name Inc")


def test_load_domains_pinned_ats():
    rows = _load("domain,ats_provider,ats_token\nacme.example,greenhouse,acmeco\nbeta.example,,\n")
    check("a pinned ATS provider is loaded",
          rows[0].get("ats_provider") == "greenhouse")
    check("a pinned ATS token is loaded", rows[0].get("ats_token") == "acmeco")
    check("a row with no pin carries no override",
          not rows[1].get("ats_provider") and not rows[1].get("ats_token"))

    rows = _load("domain,ats,token\nacme.example,lever,acme\n")
    check("ats/token column aliases are detected",
          rows[0].get("ats_provider") == "lever" and rows[0].get("ats_token") == "acme")


def test_load_domains_tolerates_excel_bom():
    """Excel's "CSV UTF-8" export starts with a BOM; it must not hide a header."""
    def load_bytes(raw: bytes):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "w.csv"
            p.write_bytes(raw)
            return audit.load_domains(p)
    bom = b"\xef\xbb\xbf"
    rows = load_bytes(bom + b"domain,company_name,ats_provider,ats_token\nacme.example,Acme,greenhouse,acmeco\n")
    check("a BOM does not hide the domain header and ats columns",
          rows == [{"domain": "acme.example", "company_name": "Acme",
                    "ats_provider": "greenhouse", "ats_token": "acmeco"}])
    rows = load_bytes(bom + b"company_name,domain\nAcme,acme.example\nBeta,beta.example\n")
    check("a BOM with company_name first still loads every row",
          [r["domain"] for r in rows] == ["acme.example", "beta.example"])
    rows = load_bytes(bom + b"acme.example\nbeta.example\n")
    check("a BOM on a headerless list is ignored", [r["domain"] for r in rows] == ["acme.example", "beta.example"])
    rows = audit.load_domains(Path(__file__).resolve().parent.parent / "examples" / "watchlist.csv")
    check("the shipped example watchlist loads with its ats columns",
          len(rows) == 3 and all("ats_provider" in r for r in rows))


def test_report_wording_is_observational():
    """Recommendations are observations about the watched site, with no effort
    estimates, and the report UI avoids sales-style or service-provider wording."""
    import re
    base = Path(audit.__file__).parent
    for trig, fix, impact, cat in audit.ACTIONS:
        check(f"observation, not advice to the site owner: {cat}",
              not re.search(r"\byour\b|\bwe\b", fix, re.I))
    check("recommendations carry no effort estimate",
          all("time" not in r for r in audit.compute_recommendations(audit.DomainAudit(domain="x.test"))))
    banned = re.compile(r"\beffort\b|(?<![.\w])client(?!\w)|prospect|outreach|agency",
                        re.I)
    for name in ("dashboard_template.html", "briefing_template.html"):
        text = (base / name).read_text(encoding="utf-8")
        check(f"{name} has no sales-style wording", not banned.search(text))
    dash = (base / "dashboard_template.html").read_text(encoding="utf-8")
    check("the hiring panel tells an empty board from a missing or failed one",
          "hiringFailed" in dash and "lists no open roles" in dash)
    check("the Changes tab is hidden when the report has no baseline",
          "hasHistory ? `<button" in dash and "hasHistory && activeDetailTab==='changes'" in dash)


# ── enrichment wiring ────────────────────────────────────────────────────────


def test_enrich_populates_dashboard_fields():
    rec = _blank()
    rec.ai_readiness_score, rec.priority, rec.findings, rec.score_breakdown = \
        audit.score_audit(rec)
    audit.enrich_audit(rec)
    check("enrich_audit fills ai_visibility", bool(rec.ai_visibility))
    check("enrich_audit fills recommended_actions", bool(rec.recommended_actions))
    check("enrich_audit generates an llms.txt starter for a domain missing one",
          bool(rec.llms_txt_starter))


def test_malformed_job_board_reply_marks_hiring_as_failed():
    import types
    import hiring as real_hiring
    home = '<html><head><title>x</title></head><body><script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script></body></html>'
    class Sess:
        headers = {}
        def get(self, url, **kw):
            raise AssertionError("no network in tests")
    class R:
        status_code = 200
        def __init__(self, text): self.text = text; self.content = text.encode(); self.encoding = "utf-8"
        def iter_content(self, n=65536): yield self.content
        def close(self): pass
    class GH(Sess):
        def get(self, url, **kw):
            return R("{}")  # valid JSON, none of the expected fields
    stub = types.SimpleNamespace(
        collect_hiring=lambda d, session, **kw: real_hiring.collect_hiring(d, GH(), homepage_html=kw.get("homepage_html", "")),
        hiring_confidence=real_hiring.hiring_confidence)
    orig_fetch, orig_h = audit.fetch, audit._hiring
    def fake(url, session, retries=2, max_bytes=None):
        if url.endswith("/"):
            return FakeResp(home)
        return FakeResp("", status=404)
    audit.fetch, audit._hiring = fake, stub
    try:
        a = audit.audit_domain("acme.test")
    finally:
        audit.fetch, audit._hiring = orig_fetch, orig_h
    check("a malformed job board reply is a failed hiring check", "hiring" in a.failed_checks)
    check("and reports no provider and no roles", a.ats_provider == "" and a.job_count == 0)


def _audit_with(pages: dict, listed_calls: list | None = None):
    """audit_domain over canned pages: path-or-url -> (status, text)."""
    orig_fetch, orig_h = audit.fetch, audit._hiring
    def fake(url, session, retries=2, max_bytes=None):
        if listed_calls is not None:
            listed_calls.append(url)
        for key, val in pages.items():
            if url == key or url.endswith(key):
                resp = FakeResp(val[1], status=val[0])
                resp.url = val[2] if len(val) > 2 else url  # final URL after any redirect
                return resp
        return FakeResp("", status=404)
    audit.fetch, audit._hiring = fake, None
    try:
        return audit.audit_domain("acme.test")
    finally:
        audit.fetch, audit._hiring = orig_fetch, orig_h


URLSET = '<?xml version="1.0"?><urlset><url><loc>https://acme.test/a</loc></url><url><loc>https://acme.test/b</loc></url><url><loc>https://acme.test/c</loc></url></urlset>'
HOME = "<html><head><title>x</title></head><body>hi</body></html>"


def test_sitemap_listed_in_robots_txt_is_read():
    robots = "User-agent: *\nAllow: /\nSitemap: https://acme.test/maps/main.xml\n"
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots),
                     "/maps/main.xml": (200, URLSET)})
    check("a sitemap listed only in robots.txt is found", a.has_sitemap and a.sitemap_url_count == 3)
    check("and it is not a failed check", "sitemap" not in a.failed_checks)
    calls: list = []
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots),
                     "/sitemap.xml": (200, URLSET), "/maps/main.xml": (200, URLSET.replace("c</loc>", "d</loc>"))}, calls)
    check("/sitemap.xml wins and the listed one is not even fetched",
          a.sitemap_url_count == 3 and not any("/maps/main.xml" in c for c in calls))
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots), "/maps/main.xml": (503, "")})
    check("a failing listed sitemap is a scan gap, not 'no sitemap'",
          "sitemap" in a.failed_checks and not a.has_sitemap)
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots), "/maps/main.xml": (404, "")})
    check("a listed sitemap that is a clean 404 is simply absent",
          not a.has_sitemap and "sitemap" not in a.failed_checks)
    many = "".join(f"Sitemap: https://acme.test/s{i}.xml\n" for i in range(8))
    calls = []
    _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, "User-agent: *\n" + many)}, calls)
    check("at most 3 listed sitemaps are tried", sum(1 for c in calls if "/s" in c and c.endswith(".xml")
                                                    and "sitemap.xml" not in c) == 3)
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots),
                     "/maps/main.xml": (200, URLSET, "https://elsewhere.example/their-sitemap.xml")})
    check("a listed sitemap that redirected off the site is not counted", not a.has_sitemap and a.sitemap_url_count == 0)
    a = _audit_with({"https://acme.test/": (200, HOME), "/robots.txt": (200, robots),
                     "/maps/main.xml": (200, URLSET, "https://cdn.acme.test/maps/main.xml")})
    check("a redirect that stays on the site (a subdomain) is fine", a.has_sitemap and a.sitemap_url_count == 3)
    urls = audit.robots_sitemap_urls("Sitemap: https://u:p@ok.test/x.xml\nSitemap: ftp://ok.test/x\n"
                                    "sitemap: https://ok.test/a.xml\nSITEMAP:https://ok.test/a.xml\nSitemap: javascript:1\n",
                                    "ok.test")
    check("only plain http(s) URLs without credentials are used, once each", urls == ["https://ok.test/a.xml"])
    mixed = ("Sitemap: https://other.example/s.xml\nSitemap: https://169.254.169.254/x\n"
             "Sitemap: https://evil-ok.test/s.xml\nSitemap: https://www.ok.test/w.xml\n"
             "Sitemap: https://cdn.ok.test/c.xml\nSitemap: https://ok.test:8443/p.xml\n")
    check("only the watched site, its www form and its subdomains are allowed",
          audit.robots_sitemap_urls(mixed, "ok.test") ==
          ["https://www.ok.test/w.xml", "https://cdn.ok.test/c.xml", "https://ok.test:8443/p.xml"])
    check("a www watchlist entry matches the apex", audit.robots_sitemap_urls(
        "Sitemap: https://ok.test/a.xml", "www.ok.test") == ["https://ok.test/a.xml"])
    calls = []
    _audit_with({"https://acme.test/": (200, HOME),
                 "/robots.txt": (200, "User-agent: *\nSitemap: https://elsewhere.example/s.xml\nSitemap: https://169.254.169.254/x\n")}, calls)
    check("a robots.txt pointing at another host causes no request to it",
          not any("elsewhere.example" in c or "169.254" in c for c in calls))


def test_idn_domains_are_encoded_as_punycode():
    check("an internationalized domain is encoded", audit.normalize_domain("münchen.de") == "xn--mnchen-3ya.de")
    check("with scheme, case and path", audit.normalize_domain("HTTPS://MÜNCHEN.de/x?y=1") == "xn--mnchen-3ya.de")
    check("a port is kept", audit.normalize_domain("münchen.de:8443") == "xn--mnchen-3ya.de:8443")
    check("junk is still rejected", audit.normalize_domain("exa mple.com") == "" and audit.normalize_domain("a b.de") == "")
    rows = _load("domain,company_name\nmünchen.de,Muc\n")
    check("load_domains keeps an IDN row", [r["domain"] for r in rows] == ["xn--mnchen-3ya.de"])
    import page_monitor
    check("page monitoring accepts an IDN host as punycode",
          page_monitor.normalize_url("https://münchen.de/jobs") == "https://xn--mnchen-3ya.de/jobs")
    check("and a punycode TLD", page_monitor.normalize_url("https://пример.рф/") == "https://xn--e1afmkfd.xn--p1ai/")


def test_spreadsheet_formula_guard_ignores_leading_whitespace():
    for bad in ("=1+1", " =1+1", "  @SUM(A1)", "\u00a0-2+3", "\n+cmd", "\t=x", "\r=x"):
        check(f"{bad!r} is neutralized", audit._xlsx_safe(bad).startswith("'"))
    for ok in ("plain", "  spaced text", "a=b", "", "1 + 1"):
        check(f"{ok!r} is left alone", audit._xlsx_safe(ok) == ok)
    check("non-strings are untouched", audit._xlsx_safe(5) == 5)


def test_dashboard_csv_export_cannot_start_a_row_or_run_a_formula():
    import re
    import shutil
    import subprocess
    dash = (Path(__file__).resolve().parent.parent / "gambit" / "dashboard_template.html").read_text()
    m = re.search(r"function csvCell\(v\) \{.*?\n\}\n", dash, re.S)
    check("the export uses one shared cell formatter", bool(m) and "r.map(csvCell)" in dash)
    node = shutil.which("node")
    if node:
        js = m.group(0) + r"""
const cases = [['=1+1', "'=1+1"], [' =1+1', "' =1+1"], ['\u00a0@x', "'\u00a0@x"], ['ok', 'ok'],
  ['a\r=HYPERLINK("x")', '"a\r=HYPERLINK(""x"")"'], ['a\nb', '"a\nb"'], ['x,y', '"x,y"'], ['\r=1', '"\'\r=1"']];
for (const [i, want] of cases) { const got = csvCell(i); if (got !== want) { console.error(JSON.stringify([i, got, want])); process.exit(1); } }
"""
        r = subprocess.run([node, "-e", js], capture_output=True, text=True)
        check("csvCell neutralizes formulas and quotes CR/LF/comma/quote " + r.stderr[:200], r.returncode == 0)


def test_dashboard_banners_and_department_counts():
    root = Path(__file__).resolve().parent.parent / "gambit"
    dash = (root / "dashboard_template.html").read_text()
    brief = (root / "briefing_template.html").read_text()
    for term in ("OPS CENTER", "CLASSIFIED", "WEEKLY COMPETITIVE BRIEF", "classified"):
        check(f"no {term!r} in the dashboard or briefing", term not in dash and term not in brief)
    check("department counts use a Map (a department named __proto__ is counted)",
          "new Map()" in dash and "const deptCounts = {}" not in dash)
    check("briefing header subtitle is only the date window",
          "hdr-sub" in brief and "+ ` · ${p.cohort_label}`" not in brief)
    import shutil
    import subprocess
    node = shutil.which("node")
    if node:
        js = ("const deptCounts = new Map();\n"
              "['__proto__','Sales','__proto__','constructor'].forEach(d => deptCounts.set(d, (deptCounts.get(d)||0)+1));\n"
              "const top = [...deptCounts.entries()].sort((a,b)=>b[1]-a[1]);\n"
              "if (top[0][0] !== '__proto__' || top[0][1] !== 2 || top.length !== 3) process.exit(1);")
        check("the Map counting pattern keeps __proto__", subprocess.run([node, "-e", js]).returncode == 0)


def test_access_denied_is_a_scan_gap():
    orig_fetch, orig_h = audit.fetch, audit._hiring
    def fake(url, session, retries=2, max_bytes=None):
        if url.endswith("/"):
            return FakeResp("<html><head><title>x</title></head></html>")
        if url.endswith("/robots.txt"):
            return FakeResp("Forbidden", status=403)
        return FakeResp("", status=404)
    audit.fetch, audit._hiring = fake, None
    try:
        a = audit.audit_domain("acme.test")
    finally:
        audit.fetch, audit._hiring = orig_fetch, orig_h
    check("a 403 on robots.txt is a failed check, not a missing file", "robots" in a.failed_checks)
    check("a 404 is a real answer, not a gap", "llms_txt" not in a.failed_checks)


def test_robots_groups_and_case():
    p = audit.parse_robots("User-agent: GPTBot\nUser-agent: ClaudeBot\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    check("consecutive User-agent lines share one group", p["GPTBot"] == "blocks" and p["ClaudeBot"] == "blocks")
    check("other bots fall back to the wildcard", p["OAI-SearchBot"] == "allows")
    p = audit.parse_robots("user-agent: gptbot\ndisallow: /  # no\n")
    check("user agent names match case-insensitively", p["GPTBot"] == "blocks")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /private\nUser-agent: ClaudeBot\nDisallow: /\n")
    check("a rule line ends the group", p["GPTBot"] == "allows" and p["ClaudeBot"] == "blocks")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /\n")
    check("an equally specific Allow overrides Disallow: /", p["GPTBot"] == "allows")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /*\n")
    check("Disallow: /* is a full block", p["GPTBot"] == "blocks")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /public/\n")
    check("Allow: /public/ does not cover the root, so Disallow: / still blocks", p["GPTBot"] == "blocks")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow:\n")
    check("an empty Allow opens nothing, so Disallow: / still blocks", p["GPTBot"] == "blocks")


def test_bot_blocked_unless_allow_covers_root():
    """A bot stays blocked unless an Allow rule covers the site root."""
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /llms.txt\n")
    check("Disallow / plus Allow /llms.txt is blocked", p["GPTBot"] == "blocks")

    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /\n")
    check("Disallow / plus Allow / is allowed", p["GPTBot"] == "allows")

    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /public/\n")
    check("Disallow / plus Allow /public/ is blocked", p["GPTBot"] == "blocks")

    p = audit.parse_robots("")
    check("no rules means the bot is allowed", p["GPTBot"] == "allows")

    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /*\n")
    check("Allow: /* covers the root, so the bot is allowed", p["GPTBot"] == "allows")

    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /$\n")
    check("Disallow: /$ blocks only the homepage, so it is not a whole-site block", p["GPTBot"] == "allows")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /*$\n")
    check("Disallow: /*$ is a whole-site block", p["GPTBot"] == "blocks")
    p = audit.parse_robots("User-agent: GPTBot\nDisallow: /\nAllow: /$\n")
    check("Allow: /$ matches the root, so it lifts Disallow: /", p["GPTBot"] == "allows")

    _, policy, blocked, allowed = audit.check_robots(
        FakeResp("User-agent: *\nDisallow: /\nAllow: /llms.txt\n"))
    check("a site-wide Disallow / plus Allow /llms.txt is blocks_all_ai",
          policy == "blocks_all_ai" and len(blocked) == len(audit.AI_BOTS))
    rec = audit.DomainAudit(
        domain="partial.test", has_robots_txt=True,
        robots_ai_policy=policy, blocked_ai_bots=blocked, allowed_ai_bots=allowed)
    _score, _prio, _findings, breakdown = audit.score_audit(rec)
    check("a partial Allow does not add AI bot policy points",
          breakdown["AI bot policy"] == 0)

    import watchdog
    _, _, old_blocked, old_allowed = audit.check_robots(
        FakeResp("User-agent: *\nDisallow: /\n"))
    _, new_policy, new_blocked, new_allowed = audit.check_robots(
        FakeResp("User-agent: *\nDisallow: /\nAllow: /llms.txt\n"))
    old = {
        "domain": "partial.test",
        "company_name": "Partial",
        "ai_readiness_score": 0,
        "priority": "Needs Work",
        "has_llms_txt": False,
        "llms_txt_size": 0,
        "has_llms_full_txt": False,
        "has_schema_org": False,
        "schema_types": [],
        "has_sitemap": False,
        "sitemap_url_count": 0,
        "has_og_tags": False,
        "has_meta_description": False,
        "has_robots_txt": True,
        "robots_ai_policy": "blocks_all_ai",
        "blocked_ai_bots": old_blocked,
        "allowed_ai_bots": old_allowed,
        "ats_provider": "greenhouse",
        "hiring_confidence": "high",
        "job_count": 0,
        "job_postings": [],
    }
    new_rec = dict(old, robots_ai_policy=new_policy,
                   blocked_ai_bots=new_blocked, allowed_ai_bots=new_allowed)
    kinds = {e["type"] for e in watchdog.diff_records(old, new_rec)}
    check("a partial Allow does not fire a newly allowed event",
          "bots_newly_allowed" not in kinds)

    readme = (Path(audit.__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    check("the README says a bot is blocked unless an Allow covers the root",
          "no Allow covers the root" in readme)
    check("the README says a partial Allow such as /llms.txt still counts as blocked",
          "Allow: /llms.txt" in readme and "still counts as blocked" in readme)


def test_sitemap_details_are_like_for_like():
    big = "<urlset>" + "<url><loc>https://a.test/p</loc></url>" * 60 + "</urlset>"
    check("a URL set counts <url> entries",
          audit.sitemap_details(FakeResp(big)) == (True, 60, "urlset", False))
    idx = "<sitemapindex>" + "<sitemap><loc>https://a.test/s.xml</loc></sitemap>" * 3 + "</sitemapindex>"
    check("a sitemap index counts child sitemaps and says so",
          audit.sitemap_details(FakeResp(idx)) == (True, 3, "index", False))
    r = FakeResp(big)
    r.body_truncated = True
    check("a sitemap over the read limit is marked truncated", audit.sitemap_details(r)[3] is True)
    check("the sitemap read limit holds a full 50,000-URL sitemap",
          audit.SITEMAP_MAX_BYTES >= 5_000_000)


def test_fetch_closes_capped_responses():
    closed = []

    class Big:
        status_code = 200
        headers: dict = {}
        encoding = "utf-8"
        _content = False

        def iter_content(self, chunk_size=1):
            while True:
                yield b"x" * chunk_size

        def close(self):
            closed.append(1)

    class S:
        def get(self, *a, **k):
            return Big()

    r = audit.fetch("https://a.test/", S(), max_bytes=100_000)
    check("a body at the cap is cut to the cap", len(r._content) == 100_000 and r.body_truncated)
    check("the capped response is closed, so its connection is released", closed == [1])


def test_slow_drip_body_is_a_failed_check():
    import netguard as _ng
    calls = []

    class Drip:
        status_code = 200
        headers: dict = {}
        encoding = "utf-8"

        def iter_content(self, chunk_size=1):
            while True:
                yield b"x"

        def close(self):
            pass

    class S:
        def get(self, *a, **k):
            calls.append(1)
            return Drip()

    orig = _ng.BODY_DEADLINE_S
    _ng.BODY_DEADLINE_S = 0
    try:
        r = audit.fetch("https://a.test/", S(), max_bytes=10**9)
    finally:
        _ng.BODY_DEADLINE_S = orig
    check("a body slower than the deadline is a failed fetch", r is None)
    check("and it is not retried", calls == [1])
    try:
        _ng.read_capped(Drip(), 10**9, deadline_s=0)
        raised = False
    except Exception as exc:
        raised = type(exc).__name__ == "ReadTimeout"
    check("read_capped stops a slow-drip body with a read timeout", raised)


def test_failed_robots_check_is_unknown_not_allowed():
    a = audit.DomainAudit(domain="a.test", failed_checks=["robots"])
    check("a failed robots check makes every vendor unknown",
          set(audit.compute_ai_visibility(a).values()) == {"unknown"})
    b = audit.DomainAudit(domain="b.test", has_robots_txt=False)
    check("no robots.txt still reads as allowed (crawler default)",
          set(audit.compute_ai_visibility(b).values()) == {"visible"})
    tpl = (Path(audit.__file__).parent / "dashboard_template.html").read_text()
    check("the dashboard shows unknown crawler access instead of 100%",
          "gaps.includes('robots')) return null" in tpl and "'UNKNOWN' : crawlerAccess(r)" in tpl)



def test_normalize_domain_never_keeps_credentials_or_paths():
    for raw, want in [("https://user:pw@Acme.example:8443/a?t=1#x", "acme.example:8443"),
                      ("user:pw@www.acme.example", "www.acme.example"),
                      ("acme.example/careers?ref=x", "acme.example"),
                      ("https://acme.example:99999/?token=s3cret", ""),
                      ("acme.example?token=s3cret:bad", "acme.example")]:
        check(f"normalize_domain strips secrets and paths: {want}", audit.normalize_domain(raw) == want)


def test_watchlist_loader_keeps_only_hosts():
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "w.csv"
        p.write_text("domain,company_name\nhttps://u:pw@acme.example/x?t=s3cret,Acme\nhttps://bad.example:99999/?t=s3cret,Bad\n")
        rows = audit.load_domains(p)
    check("loaded rows carry only the host", [r["domain"] for r in rows] == ["acme.example"])


def test_empty_watchlist_is_rejected_cleanly():
    import os
    import sys
    import tempfile
    import digest
    import watchdog
    with tempfile.TemporaryDirectory() as td:
        empty = Path(td) / "w.csv"
        empty.write_text("domain\nhttps://bad.example:99999/\n")
        audit.write_xlsx([], Path(td) / "a.xlsx")
        check("an empty result set still writes the Excel file", (Path(td) / "a.xlsx").exists())
        saved_argv = sys.argv
        sys.argv = ["audit", str(empty), "-o", str(Path(td) / "o")]
        try:
            audit.main()
            code = 0
        except SystemExit as e:
            code = e.code
        finally:
            sys.argv = saved_argv
        check("the audit CLI exits 2 on a watchlist with no valid domains", code == 2)
        saved = os.environ.get("GAMBIT_WATCHLIST")
        os.environ["GAMBIT_WATCHLIST"] = str(empty)
        try:
            check("digest run exits 2 before scanning", digest.cmd_run(dry_run=True) == 2)
        finally:
            if saved is None:
                os.environ.pop("GAMBIT_WATCHLIST", None)
            else:
                os.environ["GAMBIT_WATCHLIST"] = saved
        try:
            watchdog.run_watchdog(empty, "mine", Path(td) / "h", Path(td) / "o", "c", "b")
            raised = False
        except ValueError:
            raised = True
        check("the watchdog refuses to save an empty snapshot", raised and not (Path(td) / "h").exists())


def test_non_200_homepage_is_a_failed_check():
    orig_fetch, orig_h = audit.fetch, audit._hiring
    html = '<html><head><meta property="og:title" content="x"><meta name="description" content="d"></head></html>'
    def fake(url, session, retries=2, max_bytes=None):
        if url.rstrip("/").endswith("acme.test"):
            return FakeResp(html, status=403)
        return FakeResp("", status=404)
    audit.fetch, audit._hiring = fake, None
    try:
        a = audit.audit_domain("acme.test")
    finally:
        audit.fetch, audit._hiring = orig_fetch, orig_h
    check("a 403 homepage is a failed check", "homepage" in a.failed_checks and a.homepage_status == 403)
    check("its error page is not read as the site's tags", not a.has_og_tags and not a.has_meta_description)


def test_http_fallback_matches_the_readme():
    """Only a bare watchlist domain falls back to HTTP, and then the whole
    site scan does; the README's privacy note must say so."""
    orig_fetch, orig_h = audit.fetch, audit._hiring
    seen = []
    def fake(url, session, retries=2, max_bytes=None):
        seen.append(url)
        if url.startswith("https://"):
            return None
        return FakeResp("<html></html>") if url.endswith("/") else FakeResp("", status=404)
    audit.fetch, audit._hiring = fake, None
    try:
        a = audit.audit_domain("acme.test")
    finally:
        audit.fetch, audit._hiring = orig_fetch, orig_h
    check("a site without HTTPS is flagged", a.uses_https is False)
    check("its robots.txt is fetched over HTTP", "http://acme.test/robots.txt" in seen)
    readme = (Path(audit.__file__).parent.parent / "README.md").read_text(encoding="utf-8")
    check("the README says the whole watchlist-domain scan can fall back to HTTP",
          "that site's scan (homepage, `robots.txt`" in readme
          and "only a watchlist homepage (a bare domain) is retried" not in readme)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    print(f"Running {len(tests)} audit test groups...\n")
    for t in tests:
        print(f"{t.__name__}")
        t()
        print()
    print("=" * 60)
    print(f"All {len(PASSED)} audit assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
