"""
test_hiring.py - offline unit tests for hiring.py.

No network: a FakeSession serves canned ATS JSON keyed by URL substring, so the
adapters, ATS detection, date parsing and velocity math are all exercised
deterministically. Mirrors the project's "tests make no network calls"
convention (see test_cadence.py). Run: python3 test_hiring.py
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import hiring


def _days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")


def _ms_days_ago(n: int) -> int:
    return int((datetime.now(timezone.utc) - timedelta(days=n)).timestamp() * 1000)


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = payload if isinstance(payload, str) else json.dumps(payload)
        self.content = self.text.encode()
        self.encoding = "utf-8"

    def iter_content(self, size=65536):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]

    def close(self):
        pass

    def json(self):
        if isinstance(self._payload, str):
            return json.loads(self._payload)
        return self._payload


class FakeSession:
    """Serves canned responses by matching a substring of the requested URL."""
    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.headers = {}
        self.calls: list[str] = []

    def _serve(self, url):
        self.calls.append(url)
        for needle, payload in self.routes.items():
            if needle in url:
                if payload is None:
                    return FakeResp("", status=404)
                return FakeResp(payload)
        return FakeResp("", status=404)

    def get(self, url, timeout=None, allow_redirects=True, **kw):
        return self._serve(url)

    def post(self, url, json=None, timeout=None, **kw):
        return self._serve(url)


GREENHOUSE_PAYLOAD = {
    "departments": [
        {"name": "Engineering", "jobs": [
            {"title": "Staff Backend Engineer",
             "location": {"name": "Remote - US"},
             "updated_at": _days_ago(3)},
            {"title": "ML Engineer",
             "location": {"name": "NYC"},
             "first_published": _days_ago(200)},
        ]},
        {"name": "Sales", "jobs": [
            {"title": "Account Executive",
             "location": {"name": "London"},
             "updated_at": _days_ago(10)},
        ]},
    ]
}

LEVER_PAYLOAD = [
    {"text": "Senior Data Scientist",
     "categories": {"department": "Data", "location": "Remote"},
     "createdAt": _ms_days_ago(5)},
    {"text": "Product Manager",
     "categories": {"team": "Product", "location": "SF"},
     "createdAt": _ms_days_ago(90)},
]

ASHBY_PAYLOAD = {
    "jobs": [
        {"title": "Security Engineer", "department": "Security",
         "location": "Remote", "publishedDate": _days_ago(2)},
    ]
}


SMARTRECRUITERS_PAYLOAD = {
    "content": [
        {"name": "Data Engineer",
         "department": {"label": "Engineering"},
         "location": {"city": "Austin", "region": "TX", "country": "us"},
         "releasedDate": _days_ago(4)},
    ],
    "totalFound": 1,
}

RECRUITEE_PAYLOAD = {
    "offers": [
        {"title": "UX Designer", "department": "Design",
         "location": "Amsterdam", "created_at": _days_ago(6)},
    ]
}

WORKABLE_PAYLOAD = {
    "results": [
        {"title": "Backend Engineer", "department": "Engineering",
         "city": "Berlin", "state": "", "country": "DE",
         "published_on": _days_ago(8)},
    ]
}

BAMBOOHR_PAYLOAD = {
    "result": [
        {"jobOpeningName": "HR Coordinator", "departmentLabel": "People",
         "location": {"city": "Denver", "state": "CO", "country": "USA"},
         "datePosted": _days_ago(9)},
    ]
}

BREEZY_PAYLOAD = [
    {"name": "Sales Rep", "department": "Sales",
     "location": {"name": "Remote"}, "published_date": _days_ago(11)},
]

PERSONIO_XML = f"""<?xml version="1.0"?>
<workzag-jobs>
  <position>
    <id>1</id><name>Software Developer</name>
    <department>Engineering</department><office>Munich</office>
    <createdAt>{_days_ago(7)}</createdAt>
  </position>
</workzag-jobs>"""

WORKDAY_PAYLOAD = {
    "total": 2,
    "jobPostings": [
        {"title": "Principal Engineer", "locationsText": "San Francisco, CA",
         "postedOn": "Posted 3 Days Ago"},
        {"title": "Program Manager", "locationsText": "Remote, USA",
         "postedOn": "Posted 30+ Days Ago"},
    ],
}

JOBPOSTING_HTML = f"""
<html><head>
<script type="application/ld+json">
{{"@context":"https://schema.org","@type":"JobPosting","title":"Growth Marketer",
  "datePosted":"{_days_ago(5)}",
  "jobLocation":{{"@type":"Place","address":{{"@type":"PostalAddress",
    "addressLocality":"Boston","addressRegion":"MA","addressCountry":"US"}}}}}}
</script>
<script type="application/ld+json">
{{"@context":"https://schema.org","@graph":[
  {{"@type":"Organization","name":"Acme"}},
  {{"@type":"JobPosting","title":"Staff Nurse","datePosted":"{_days_ago(40)}",
    "jobLocation":{{"address":{{"addressLocality":"Chicago"}}}}}}
]}}
</script>
</head><body>careers</body></html>"""


def check(name, cond):
    if not cond:
        raise AssertionError(f"FAILED: {name}")
    print(f"  ok  {name}")


def test_date_helpers():
    assert hiring._iso_date("2026-01-15T09:30:00-05:00") == "2026-01-15"
    assert hiring._iso_date("2026-01-15") == "2026-01-15"
    assert hiring._iso_date("") == ""
    assert hiring._iso_date("garbage") == ""
    assert hiring._epoch_ms_to_date(_ms_days_ago(0)).startswith("20")
    assert hiring._epoch_ms_to_date("not-a-number") == ""
    check("date helpers parse ISO, epoch-ms and junk", True)


def test_detect_ats():
    gh = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>'
    lv = '<a href="https://jobs.lever.co/acmecorp/">Careers</a>'
    ab = '<iframe src="https://jobs.ashbyhq.com/acmecorp"></iframe>'
    assert ("greenhouse", "acmecorp") in hiring.detect_ats(gh)
    assert ("lever", "acmecorp") in hiring.detect_ats(lv)
    assert ("ashby", "acmecorp") in hiring.detect_ats(ab)
    # Stopword path segments must not be mistaken for tokens.
    assert hiring.detect_ats("") == []
    for _, tok in hiring.detect_ats(gh):
        assert tok not in hiring._TOKEN_STOPWORDS
    check("detect_ats reads tokens for all three providers", True)


def test_greenhouse_adapter():
    s = FakeSession({"boards-api.greenhouse.io": GREENHOUSE_PAYLOAD})
    posts = hiring.fetch_greenhouse("acmecorp", s)
    assert len(posts) == 3
    depts = {p["department"] for p in posts}
    assert "Engineering" in depts and "Sales" in depts
    ae = next(p for p in posts if p["title"] == "Account Executive")
    assert ae["location"] == "London" and ae["posted_at"] == _days_ago(10)
    check("greenhouse adapter flattens departments → dated posts", True)


def test_lever_adapter():
    s = FakeSession({"api.lever.co": LEVER_PAYLOAD})
    posts = hiring.fetch_lever("acmecorp", s)
    assert len(posts) == 2
    ds = next(p for p in posts if p["title"] == "Senior Data Scientist")
    assert ds["department"] == "Data" and ds["posted_at"] == _days_ago(5)
    pm = next(p for p in posts if p["title"] == "Product Manager")
    assert pm["department"] == "Product"  # falls back to team
    check("lever adapter maps categories + epoch-ms createdAt", True)


def test_ashby_adapter():
    s = FakeSession({"api.ashbyhq.com": ASHBY_PAYLOAD})
    posts = hiring.fetch_ashby("acmecorp", s)
    assert len(posts) == 1 and posts[0]["department"] == "Security"
    check("ashby adapter parses jobs list", True)


def test_adapter_failure_returns_none():
    s = FakeSession({})  # everything 404s
    assert hiring.fetch_greenhouse("nope", s) is None
    assert hiring.fetch_lever("nope", s) is None
    assert hiring.fetch_ashby("nope", s) is None
    check("adapters return None on transport failure", True)


def test_smartrecruiters_adapter():
    s = FakeSession({"api.smartrecruiters.com": SMARTRECRUITERS_PAYLOAD})
    posts = hiring.fetch_smartrecruiters("acmecorp", s)
    assert len(posts) == 1
    p = posts[0]
    assert p["title"] == "Data Engineer" and p["department"] == "Engineering"
    assert "Austin" in p["location"] and p["posted_at"] == _days_ago(4)
    check("smartrecruiters adapter parses content + releasedDate", True)


def test_recruitee_adapter():
    s = FakeSession({".recruitee.com": RECRUITEE_PAYLOAD})
    posts = hiring.fetch_recruitee("acmecorp", s)
    assert len(posts) == 1 and posts[0]["department"] == "Design"
    assert posts[0]["posted_at"] == _days_ago(6)
    check("recruitee adapter parses offers", True)


def test_workable_adapter():
    s = FakeSession({"apply.workable.com": WORKABLE_PAYLOAD})
    posts = hiring.fetch_workable("acmecorp", s)
    assert len(posts) == 1 and "Berlin" in posts[0]["location"]
    assert posts[0]["posted_at"] == _days_ago(8)
    check("workable adapter parses results + published_on", True)


def test_bamboohr_adapter():
    s = FakeSession({".bamboohr.com": BAMBOOHR_PAYLOAD})
    posts = hiring.fetch_bamboohr("acmecorp", s)
    assert len(posts) == 1 and posts[0]["title"] == "HR Coordinator"
    assert "Denver" in posts[0]["location"]
    check("bamboohr adapter parses result list", True)


def test_breezy_adapter():
    s = FakeSession({".breezy.hr": BREEZY_PAYLOAD})
    posts = hiring.fetch_breezy("acmecorp", s)
    assert len(posts) == 1 and posts[0]["location"] == "Remote"
    assert posts[0]["posted_at"] == _days_ago(11)
    check("breezy adapter parses list payload", True)


def test_personio_adapter():
    s = FakeSession({".jobs.personio.de": PERSONIO_XML})
    posts = hiring.fetch_personio("acmecorp", s)
    assert len(posts) == 1 and posts[0]["title"] == "Software Developer"
    assert posts[0]["department"] == "Engineering" and posts[0]["location"] == "Munich"
    check("personio adapter parses XML feed", True)


def test_workday_adapter_and_dates():
    token = "acme.wd5.myworkdayjobs.com::acme::External"
    s = FakeSession({"myworkdayjobs.com": WORKDAY_PAYLOAD})
    posts = hiring.fetch_workday(token, s)
    assert len(posts) == 2
    assert posts[0]["title"] == "Principal Engineer" and posts[0]["posted_at"] == _days_ago(3)
    # "Posted 30+ Days Ago" → ~30 days
    assert posts[1]["posted_at"] == _days_ago(30)
    # POST was used, not GET
    assert any("/wday/cxs/acme/External/jobs" in c for c in s.calls)
    check("workday adapter POSTs and parses relative dates", True)


def test_detect_new_providers_and_workday():
    assert ("smartrecruiters", "acmecorp") in hiring.detect_ats(
        '<a href="https://careers.smartrecruiters.com/acmecorp">jobs</a>')
    assert ("recruitee", "acmecorp") in hiring.detect_ats(
        '<iframe src="https://acmecorp.recruitee.com/"></iframe>')
    assert ("personio", "acmecorp") in hiring.detect_ats(
        '<a href="https://acmecorp.jobs.personio.de/">Jobs</a>')
    assert ("bamboohr", "acmecorp") in hiring.detect_ats(
        '<a href="https://acmecorp.bamboohr.com/careers">Careers</a>')
    wd = hiring.detect_ats(
        '<iframe src="https://acme.wd5.myworkdayjobs.com/en-US/External"></iframe>')
    assert ("workday", "acme.wd5.myworkdayjobs.com::acme::External") in wd
    check("detect_ats covers new providers + workday host/tenant/site", True)


def test_jobposting_jsonld_harvest():
    posts = hiring.harvest_jobposting_jsonld(JOBPOSTING_HTML)
    titles = {p["title"] for p in posts}
    assert titles == {"Growth Marketer", "Staff Nurse"}  # incl. one from @graph
    gm = next(p for p in posts if p["title"] == "Growth Marketer")
    assert "Boston" in gm["location"] and gm["posted_at"] == _days_ago(5)
    check("harvest_jobposting_jsonld reads JobPosting incl @graph", True)


def test_collect_hiring_jsonld_fallback():
    # No ATS embed, but homepage carries JobPosting JSON-LD → schema source.
    s = FakeSession({})
    out = hiring.collect_hiring("acme.example", s, homepage_html=JOBPOSTING_HTML)
    assert out["ats_provider"] == "schema_jobposting"
    assert out["job_count"] == 2 and out["hiring_velocity_30d"] == 1  # 5d in, 40d out
    check("collect_hiring falls back to JSON-LD harvest", True)


def test_careers_scrape_rejects_faq_and_sentences():
    # Real titles are kept; FAQ/sentence/marketing lines are rejected.
    assert hiring._looks_like_role("Senior Backend Engineer")
    assert hiring._looks_like_role("Staff Product Designer")
    assert hiring._looks_like_role("Head of Marketing")
    # A real false positive seen on a large company careers page:
    assert not hiring._looks_like_role("How do I know if a recruiter contacting me is legitimate")
    assert not hiring._looks_like_role("Why should you join our engineering team?")
    assert not hiring._looks_like_role("We are always looking for talented software engineers to grow with us")
    assert not hiring._looks_like_role("Learn about our product and marketing culture")
    check("careers scrape keeps titles, rejects FAQ/sentence noise", True)


def test_velocity():
    posts = [{"posted_at": _days_ago(3)}, {"posted_at": _days_ago(10)},
             {"posted_at": _days_ago(200)}, {"posted_at": ""}]
    assert hiring.hiring_velocity(posts, window_days=30) == 2
    assert hiring.hiring_velocity([], window_days=30) == 0
    check("velocity counts only roles inside the window", True)


def test_velocity_is_none_when_unknowable():
    """None means UNKNOWN and 0 means "a dated board showed nothing recent".

    Collapsing them was a live reporting bug: the careers-page scrape carries no
    dates by construction, so every scraped competitor read as a hiring freeze.
    """
    # Exercise the real path: a careers page with no ATS embed and no JSON-LD.
    # Padded past _get_text's 400-char floor so it reads as a real page.
    html = ("<html><head><title>Careers</title></head><body>"
            "<p>" + ("Join our team and grow with us. " * 14) + "</p>"
            "<li>Assistant Manager</li>"
            "<li>Automotive General Manager</li>"
            "</body></html>")
    assert len(html) >= 400
    s = FakeSession({"acme.example": html})
    res = hiring.collect_hiring("acme.example", s, homepage_html="<html></html>")
    assert res["ats_provider"] == "careers_page", res["ats_provider"]
    assert res["job_count"] == 2, res["job_count"]
    assert res["hiring_velocity_30d"] is None, res["hiring_velocity_30d"]
    assert res["hiring_confidence"] == "low"

    # No source at all: velocity is unknown, not zero.
    empty = hiring.collect_hiring("nothing.test", FakeSession({}), homepage_html="")
    assert empty["hiring_velocity_30d"] is None
    assert empty["job_count"] == 0
    # A dated board with nothing recent keeps a real, meaningful 0.
    assert hiring.hiring_velocity([{"posted_at": _days_ago(200)}], window_days=30) == 0
    check("velocity is None when the source has no dates, 0 when it does", True)


def test_empty_board_is_a_real_zero_and_failed_fetch_is_not():
    """A board that lists 0 roles is a confirmed zero; a failed fetch is a miss."""
    home = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>'
    out = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {"departments": []}}),
                                homepage_html=home)
    assert out["ats_provider"] == "greenhouse" and out["ats_token"] == "acmecorp", out
    assert out["job_count"] == 0 and out["hiring_confidence"] == "high"
    # Every adapter: empty is [], a 404 is None.
    empties = {
        "greenhouse": {"departments": []}, "lever": [], "ashby": {"jobs": []},
        "smartrecruiters": {"content": []}, "recruitee": {"offers": []},
        "workable": {"results": [], "x": 1}, "bamboohr": {"result": []}, "breezy": [],
    }
    for name, payload in empties.items():
        got = hiring.ADAPTERS[name]("acmecorp", FakeSession({"acmecorp": payload, "workable.com": payload,
                                                           "greenhouse.io": payload, "lever.co": payload,
                                                           "ashbyhq.com": payload}))
        assert got == [], (name, got)
        assert hiring.ADAPTERS[name]("acmecorp", FakeSession({})) is None, name
    pers = hiring.fetch_personio("acmecorp", FakeSession({"personio": '<?xml version="1.0"?><workzag-jobs></workzag-jobs>'}))
    assert pers == [], pers
    assert hiring.fetch_personio("acmecorp", FakeSession({})) is None
    # A failed fetch is not reported as a board.
    out = hiring.collect_hiring("acme.example", FakeSession({}), homepage_html=home)
    assert out["ats_provider"] == "" and out["job_count"] == 0
    # An empty pinned override is a real zero too, but later sources still win.
    out = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {"departments": []}}),
                                homepage_html="<html></html>",
                                override_provider="greenhouse", override_token="acmecorp")
    assert out["ats_provider"] == "greenhouse" and out["job_count"] == 0
    out = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {"departments": []}}),
                                homepage_html=home + JOBPOSTING_HTML)
    assert out["ats_provider"] == "schema_jobposting" and out["job_count"] == 2
    check("empty board is a real zero, failed fetch stays a miss", True)


def test_hiring_confidence_labels_the_source():
    assert hiring.hiring_confidence("careers_page") == "low"
    assert hiring.hiring_confidence("greenhouse") == "high"
    assert hiring.hiring_confidence("schema_jobposting") == "high"
    assert hiring.hiring_confidence("") == ""
    check("careers_page is the only low-confidence source", True)


def test_collect_hiring_via_homepage_embed():
    homepage = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>'
    s = FakeSession({"boards-api.greenhouse.io": GREENHOUSE_PAYLOAD})
    out = hiring.collect_hiring("acme.example", s, homepage_html=homepage)
    assert out["ats_provider"] == "greenhouse"
    assert out["job_count"] == 3
    assert out["hiring_velocity_30d"] == 2  # 3d + 10d in window, 200d out
    # No careers-page fetch was needed - embed was on the homepage.
    assert not any("/careers" in c for c in s.calls)
    check("collect_hiring uses homepage embed, no extra careers fetch", True)


def test_collect_hiring_override_pins_board():
    # An operator-pinned override (e.g. from the watchlist CSV) is used even
    # when the homepage has no ATS embed.
    s = FakeSession({"boards-api.greenhouse.io": GREENHOUSE_PAYLOAD})
    out = hiring.collect_hiring("gitlab.com", s, homepage_html="<html>no embed</html>",
                                override_provider="greenhouse", override_token="gitlab")
    assert out["ats_provider"] == "greenhouse" and out["job_count"] == 3
    # An override for an unknown provider is ignored (falls through to detection).
    out2 = hiring.collect_hiring("x.com", s, homepage_html="",
                                 override_provider="bogus", override_token="x")
    assert out2["job_count"] == 0
    check("collect_hiring honors a pinned ATS override", True)


def test_collect_hiring_caps_ats_candidates():
    # A page can link any number of boards; only the first 3 unique
    # (provider, token) pairs are tried, so a hostile page cannot make a run
    # send thousands of requests. The 4th board here is real but never asked.
    links = "".join(f'<a href="https://jobs.lever.co/co{i}">x</a>' for i in range(1, 8))
    page = links + '<a href="https://jobs.lever.co/co1">dup</a>'
    s = FakeSession({"api.lever.co/v0/postings/co4": [{"text": "Engineer", "createdAt": _ms_days_ago(2),
                                                         "categories": {"team": "Eng", "location": "NYC"}}]})
    out = hiring.collect_hiring("acme.example", s, homepage_html=page)
    asked = [c for c in s.calls if "api.lever.co" in c]
    check("at most 3 unique candidates are tried per page", len(asked) == 3)
    check("a duplicate link does not use a slot", len({c.split("?")[0] for c in asked}) == 3)
    check("a board past the cap is not reached", out["ats_provider"] != "lever" and out["job_count"] == 0)
    s2 = FakeSession({"api.lever.co/v0/postings/co3": [{"text": "Engineer", "createdAt": _ms_days_ago(2),
                                                          "categories": {"team": "Eng", "location": "NYC"}}]})
    out2 = hiring.collect_hiring("acme.example", s2, homepage_html=page)
    check("the 3rd candidate is still tried", out2["ats_provider"] == "lever" and out2["job_count"] == 1)


def test_collect_hiring_empty_when_no_board():
    s = FakeSession({})  # no ATS, no careers page
    out = hiring.collect_hiring("acme.example", s, homepage_html="<html>no ats</html>")
    assert out["job_count"] == 0 and out["ats_provider"] == ""
    assert out["job_postings"] == []
    check("collect_hiring degrades cleanly with no board", True)


def test_workday_token_host_is_pinned():
    import hiring
    calls = []
    class S:
        def post(self, *a, **k):
            calls.append(a)
            raise AssertionError("should not be called")
    check("a non-Workday host in a token is refused",
          hiring.fetch_workday("evil.example::t::s", S()) is None and not calls)


def test_paginated_boards_report_their_full_size():
    class PagedSession(FakeSession):
        def __init__(self, pages):
            super().__init__({})
            self.pages = pages

        def _page(self, url, offset):
            self.calls.append(url)
            data = self.pages(offset)
            return FakeResp(data) if data is not None else FakeResp("", status=500)

        def get(self, url, timeout=None, allow_redirects=True, **kw):
            import re as _re
            return self._page(url, int(_re.search(r"offset=(\d+)", url).group(1)))

        def post(self, url, json=None, timeout=None, **kw):
            return self._page(url, json["offset"])

    def sr(offset):
        n = max(0, min(100, 250 - offset))
        return {"totalFound": 250, "content": [{"name": f"Role {offset + i}"} for i in range(n)]}
    posts = hiring.fetch_smartrecruiters("acme", PagedSession(sr))
    check("smartrecruiters reads every page", len(posts) == 250)

    def wd(offset):
        rows = [{"title": f"Job {offset + i}", "postedOn": "Posted Today"} for i in range(20)]
        return {"total": 5000 if offset == 0 else 0, "jobPostings": rows}
    s = PagedSession(wd)
    posts = hiring.fetch_workday("acme.wd5.myworkdayjobs.com::acme::External", s)
    check("workday stops at the page cap", len(s.calls) == hiring.MAX_BOARD_PAGES)
    check("and keeps the board's own total", posts.total == 5000)

    def flaky(offset):
        return None if offset else {"total": 40, "jobPostings": [{"title": "A"}] * 20}
    check("a failed later page is a gap, not a short count",
          hiring.fetch_workday("acme.wd5.myworkdayjobs.com::acme::External", PagedSession(flaky)) is None)

    orig = hiring.ADAPTERS["workday"]
    hiring.ADAPTERS["workday"] = lambda token, session: hiring.fetch_workday(token, PagedSession(wd))
    try:
        h = hiring.collect_hiring("acme.test", FakeSession({}), override_provider="workday",
                                  override_token="acme.wd5.myworkdayjobs.com::acme::External")
    finally:
        hiring.ADAPTERS["workday"] = orig
    check("job_count is the board's total, not the pages read", h["job_count"] == 5000)


def test_careers_pages_are_probed_over_the_scheme_that_reached_the_homepage():
    careers = ('<html><body><a href="https://jobs.lever.co/plainco">Jobs</a></body></html>' + " " * 500)
    lever = [{"text": "Engineer", "categories": {"department": "Eng"}, "createdAt": _ms_days_ago(2)}]
    s = FakeSession({"http://acme.example/careers": careers, "api.lever.co": lever})
    out = hiring.collect_hiring("acme.example", s, homepage_html="<html></html>", scheme="http")
    check("an http-only site's careers page is found", out["ats_provider"] == "lever" and out["job_count"] == 1)
    check("and only http URLs were used for the careers probes",
          all(c.startswith("http://acme.example") for c in s.calls if "acme.example" in c))
    s = FakeSession({"https://acme.example/careers": careers, "api.lever.co": lever})
    out = hiring.collect_hiring("acme.example", s, homepage_html="<html></html>")
    check("the default is still https", out["ats_provider"] == "lever"
          and all(c.startswith("https://acme.example") for c in s.calls if "acme.example" in c))
    s = FakeSession({"http://acme.example/careers": careers})
    out = hiring.collect_hiring("acme.example", s, homepage_html="<html></html>")
    check("an https probe does not fall through to http by itself", out["ats_provider"] == "")


def test_detect_ats_tries_boards_in_page_order():
    html = ('<a href="https://jobs.lever.co/firstco">Careers</a> '
            '<a href="https://boards.greenhouse.io/secondco">more</a> '
            '<a href="https://jobs.ashbyhq.com/thirdco">x</a> '
            '<a href="https://careers.smartrecruiters.com/FourthCo">y</a>')
    got = hiring.detect_ats(html)
    check("candidates follow their position in the page",
          got[:3] == [("lever", "firstco"), ("greenhouse", "secondco"), ("ashby", "thirdco")])
    check("so the first linked board is inside the tried window",
          ("lever", "firstco") in got[:hiring.MAX_ATS_CANDIDATES])


def test_malformed_board_reply_is_a_scan_gap_not_a_zero():
    """A 200 reply without the expected fields is neither a board with zero
    roles nor a vanished board: it is a gap."""
    home = '<script src="https://boards.greenhouse.io/embed/job_board/js?for=acmecorp"></script>'
    wd_token = "acme.wd5.myworkdayjobs.com::acme::External"
    bad_shapes = {
        "greenhouse": [{}, {"departments": None}, {"departments": {}}, {"jobs": []}, [], '"x"'],
        "lever": [{}, {"postings": []}, '"x"'],
        "ashby": [{}, {"jobs": None}, {"jobs": "x"}],
        "smartrecruiters": [{}, {"content": None}, {"totalFound": 0}],
        "recruitee": [{}, {"offers": None}],
        "workable": [{"x": 1}, {"results": None}],
        "bamboohr": [{}, {"result": None}],
        "breezy": [{}, {"positions": None}, '"x"'],
    }
    for name, payloads in bad_shapes.items():
        for payload in payloads:
            routes = {"acmecorp": payload, "workable.com": payload, "greenhouse.io": payload,
                      "lever.co": payload, "ashbyhq.com": payload}
            got = hiring.ADAPTERS[name]("acmecorp", FakeSession(routes))
            assert got is hiring.MALFORMED, (name, payload, got)
    # Workday: both the posting list and the first page's total are required.
    for payload in ({}, {"jobPostings": []}, {"total": 0}, {"total": 0, "jobPostings": None},
                    {"total": "7", "jobPostings": []}):
        got = hiring.fetch_workday(wd_token, FakeSession({"myworkdayjobs.com": payload}))
        assert got is hiring.MALFORMED, (payload, got)
    # The real, empty replies stay a confirmed zero.
    assert hiring.fetch_workday(wd_token, FakeSession({"myworkdayjobs.com": {"total": 0, "jobPostings": []}})) == []
    assert hiring.fetch_greenhouse("acmecorp", FakeSession({"greenhouse.io": {"departments": []}})) == []

    # collect_hiring reports a gap: no provider, no count, flagged for the audit.
    out = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {}}), homepage_html=home)
    assert out.get("hiring_gap") is True, out
    assert out["ats_provider"] == "" and out["job_count"] == 0 and out["hiring_velocity_30d"] is None, out
    out = hiring.collect_hiring("acme.example", FakeSession({"myworkdayjobs.com": {}}), homepage_html="<html></html>",
                                override_provider="workday", override_token=wd_token)
    assert out.get("hiring_gap") is True and out["ats_provider"] == "", out
    # Not a gap: a failed fetch, and an empty board that did answer properly.
    assert not hiring.collect_hiring("acme.example", FakeSession({}), homepage_html=home).get("hiring_gap")
    ok = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {"departments": []}}),
                               homepage_html=home)
    assert not ok.get("hiring_gap") and ok["ats_provider"] == "greenhouse", ok
    # A careers-page scrape never stands in for a board that answered badly...
    careers = "<html><body><p>Senior Software Engineer</p><p>Product Designer Lead</p></body></html>"
    gh_bad = FakeSession({"boards-api.greenhouse.io": {}, "acme.example/careers": careers + home})
    out = hiring.collect_hiring("acme.example", gh_bad, homepage_html=home)
    assert out.get("hiring_gap") is True and out["ats_provider"] != "careers_page", out
    # ...but a good source still wins over a bad one.
    out = hiring.collect_hiring("acme.example", FakeSession({"boards-api.greenhouse.io": {}}),
                                homepage_html=home + JOBPOSTING_HTML)
    assert out["ats_provider"] == "schema_jobposting" and not out.get("hiring_gap"), out
    check("a malformed board reply is a scan gap, never a zero-role board", True)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    print(f"Running {len(tests)} hiring test groups...\n")
    for t in tests:
        t()
    print(f"\nAll {len(tests)} hiring test groups passed.")


if __name__ == "__main__":
    main()
