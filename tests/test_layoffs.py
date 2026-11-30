"""
test_layoffs.py - offline unit tests for layoffs.py (WARN layoff signal).

No network. Covers company-name normalization, conservative matching (true
positives + false-positive avoidance), JSON and CSV feed parsing with column
aliasing, recency/size filters, dedup, and the watchdog `layoff_notice` event
wrapping. Run: python3 test_layoffs.py
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import layoffs
import watchdog


def _days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%d")


COHORT = [
    {"domain": "acme.example", "company_name": "Acme Software, Inc.",
     "ai_readiness_score": 40, "priority": "Medium"},
    {"domain": "globex.example", "company_name": "Globex Corporation",
     "ai_readiness_score": 55, "priority": "Low"},
    {"domain": "initech.example", "company_name": "Initech LLC",
     "ai_readiness_score": 30, "priority": "High"},
]


def check(name, cond):
    if not cond:
        raise AssertionError(f"FAILED: {name}")
    print(f"  ok  {name}")


def test_normalize_company():
    assert layoffs.normalize_company("Acme Software, Inc.") == "acme software"
    assert layoffs.normalize_company("Globex Corporation") == "globex"
    assert layoffs.normalize_company("The Initech Company, LLC") == "initech"
    assert layoffs.normalize_company("") == ""
    check("normalize_company strips suffixes + punctuation", True)


def test_matching_true_positive():
    assert layoffs._company_matches("acme software", "acme software")      # exact
    assert layoffs._company_matches("acme", "acme software")               # filer has extra words
    assert layoffs._company_matches("acme software", "acme software solutions")
    assert layoffs._company_matches("globex", "globex")
    check("matching accepts exact + distinctive-subset names", True)


def test_matching_false_positive_guard():
    # Different companies that share only a short/common token must NOT match.
    assert not layoffs._company_matches("acme software", "beta software")   # only shared token is 'software'
    assert not layoffs._company_matches("it services", "co")                # no distinctive overlap
    assert not layoffs._company_matches("globex", "initech")
    # A short filer name must not match a longer watched name.
    assert not layoffs._company_matches("harbor vale", "harbor")             # Harbor Inc vs Harbor Vale LLP
    assert not layoffs._company_matches("acme software", "acme")
    # Generic words never identify a company on their own.
    assert not layoffs._company_matches("health", "northwind health")
    assert not layoffs._company_matches("health systems", "acme health systems")
    assert not layoffs._company_matches("partners", "blue partners")
    assert layoffs._company_matches("health systems", "health systems")      # exact still works
    assert layoffs._company_matches("harbor vale", "harbor vale health")
    check("matching rejects unrelated names sharing common tokens", True)


def test_parse_json_feed():
    text = ("[{\"company\":\"Acme Software Inc\",\"state\":\"CA\","
            "\"notice_date\":\"%s\",\"effective_date\":\"%s\","
            "\"employees\":\"120\",\"location\":\"San Jose\"}]" % (_days_ago(3), _days_ago(3)))
    recs = layoffs.parse_warn_text(text)
    assert len(recs) == 1
    r = recs[0]
    assert r["normalized"] == "acme software" and r["employees"] == 120
    assert r["state"] == "CA" and r["notice_date"] == _days_ago(3)
    check("parse_warn_text reads JSON + normalizes fields", True)


def test_parse_csv_feed_with_aliases():
    csv_text = (
        "Employer,ST,Date Received,Layoff Date,Workers,City\n"
        "Globex Corporation,NY,%s,%s,300,Buffalo\n" % (_days_ago(2), _days_ago(1))
    )
    recs = layoffs.parse_warn_text(csv_text)
    assert len(recs) == 1 and recs[0]["normalized"] == "globex"
    assert recs[0]["employees"] == 300 and recs[0]["state"] == "NY"
    # Spaced headers ("Date Received"/"Layoff Date") must map to date fields.
    assert recs[0]["notice_date"] == _days_ago(2)
    assert recs[0]["effective_date"] == _days_ago(1)
    check("parse_warn_text reads CSV with spaced column aliases", True)


def test_find_matches_and_filters():
    warn = [
        {"company": "Acme Software Inc", "normalized": "acme software",
         "state": "CA", "notice_date": _days_ago(3), "effective_date": _days_ago(-30),
         "employees": 120, "location": "San Jose"},
        {"company": "Globex Corp", "normalized": "globex",
         "state": "NY", "notice_date": _days_ago(40), "effective_date": "",
         "employees": 300, "location": "Buffalo"},
        {"company": "Nobody Ltd", "normalized": "nobody",
         "state": "TX", "notice_date": _days_ago(1), "effective_date": "",
         "employees": 500, "location": "Austin"},
    ]
    # No filter → Acme + Globex match the cohort (Nobody isn't in it).
    matches = layoffs.find_matches(COHORT, warn)
    domains = {m["domain"] for m in matches}
    assert domains == {"acme.example", "globex.example"}
    # since= filters out the 40-day-old Globex notice.
    recent = layoffs.find_matches(COHORT, warn, since=_days_ago(7))
    assert {m["domain"] for m in recent} == {"acme.example"}
    # min_employees filters out Acme (120 < 200).
    big = layoffs.find_matches(COHORT, warn, min_employees=200)
    assert {m["domain"] for m in big} == {"globex.example"}
    check("find_matches respects cohort, recency, and size filters", True)


def test_find_matches_dedup():
    warn = [
        {"company": "Acme Software Inc", "normalized": "acme software",
         "notice_date": _days_ago(3), "effective_date": "", "employees": 10, "location": ""},
        {"company": "Acme Software Inc", "normalized": "acme software",
         "notice_date": _days_ago(3), "effective_date": "", "employees": 10, "location": ""},
    ]
    assert len(layoffs.find_matches(COHORT, warn)) == 1
    check("find_matches de-duplicates identical filings", True)


def test_since_is_exclusive_and_undated_notices_do_not_repeat():
    base = _days_ago(7)
    mk = lambda nd: {"company": "Initech LLC", "normalized": "initech", "state": "TX",
                     "notice_date": nd, "effective_date": "", "employees": 75, "location": ""}
    assert layoffs.find_matches(COHORT, [mk(base)], since=base) == []        # baseline day: already reported
    assert len(layoffs.find_matches(COHORT, [mk(_days_ago(6))], since=base)) == 1
    assert layoffs.find_matches(COHORT, [mk("")], since=base) == []          # undated: skipped
    assert len(layoffs.find_matches(COHORT, [mk("")])) == 1                  # no baseline: kept
    assert watchdog.layoff_events(COHORT, [mk(base)], since=base) == []
    assert watchdog.layoff_events(COHORT, [mk("")], since=base) == []
    check("since is exclusive and undated notices never repeat", True)


def test_name_match_false_positives_in_find_matches():
    cohort = [{"company_name": "Harbor Vale LLP", "domain": "harborvale.example"},
              {"company_name": "Northwind Health", "domain": "northwind.com"}]
    mk = lambda name: {"company": name, "normalized": layoffs.normalize_company(name),
                       "notice_date": _days_ago(1), "effective_date": "", "employees": 90,
                       "state": "", "location": ""}
    assert layoffs.find_matches(cohort, [mk("Harbor Inc"), mk("Health Inc"), mk("Partners Health LLC")]) == []
    assert len(layoffs.find_matches(cohort, [mk("Harbor Vale LLP")])) == 1
    assert len(layoffs.find_matches(cohort, [mk("Northwind Health Services Inc")])) == 1
    check("find_matches rejects Harbor Inc vs Harbor Vale and generic-word names", True)


def test_bom_prefixed_warn_feed(tmp_path=None):
    import tempfile, os
    csv_text = "\ufeffEmployer,ST,Date Received,Workers\nGlobex Corporation,NY,%s,300\n" % _days_ago(2)
    assert len(layoffs.parse_warn_text(csv_text)) == 1
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "warn.csv")
        with open(p, "w", encoding="utf-8-sig") as fh:
            fh.write(csv_text.lstrip("\ufeff"))
        st = {}
        recs = layoffs.load_warn_feed(p, status=st)
        assert len(recs) == 1 and not st.get("failed"), (recs, st)
    check("a BOM-prefixed WARN CSV loads", True)


def test_seen_set_reports_late_and_undated_notices_once():
    mk = lambda nd, name="Initech LLC": {"company": name, "normalized": layoffs.normalize_company(name),
                                         "state": "", "notice_date": nd, "effective_date": "",
                                         "employees": 75, "location": ""}
    old, late, undated = mk(_days_ago(30)), mk(_days_ago(20), "Globex Corp"), mk("")
    seen = {layoffs.match_key(m) for m in layoffs.find_matches(COHORT, [old])}
    got = layoffs.find_matches(COHORT, [old, late, undated], since=_days_ago(7), seen=seen)
    # `since` is ignored once a seen set exists: a filing the feed published late
    # (dated before the last scan) and an undated one are both new, the old one is not.
    assert {m["warn"]["company"] for m in got} == {"Globex Corp", "Initech LLC"} and len(got) == 2, got
    seen |= {layoffs.match_key(m) for m in got}
    assert layoffs.find_matches(COHORT, [old, late, undated], since=_days_ago(7), seen=seen) == []
    check("a seen set reports late and undated notices exactly once", True)


def test_watchdog_remembers_reported_warn_notices():
    import tempfile
    from pathlib import Path
    w = {"company": "Initech LLC", "normalized": "initech", "state": "", "notice_date": "",
         "effective_date": "", "employees": 75, "location": ""}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "mine").mkdir()
        assert watchdog.load_warn_seen(root, "mine") is None
        watchdog.save_warn_seen(root, "mine", COHORT, [w], None)
        seen = watchdog.load_warn_seen(root, "mine")
        assert seen and len(seen) == 1
        assert watchdog.layoff_events(COHORT, [w], seen=seen) == []
        assert len(watchdog.layoff_events(COHORT, [w], seen=set())) == 1
    check("the watchdog stores reported WARN notices and never repeats them", True)


def test_same_day_rerun_reports_todays_warn_notices_again():
    import json
    import tempfile
    from pathlib import Path
    w = {"company": "Initech LLC", "normalized": "initech", "state": "", "notice_date": "",
         "effective_date": "", "employees": 75, "location": ""}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "mine").mkdir()
        watchdog.save_warn_seen(root, "mine", COHORT, [w], None, today="2026-11-30")
        assert watchdog.load_warn_seen(root, "mine", before="2026-11-30") == set(), \
            "a notice first reported today is reported again by a same-day rerun"
        assert len(watchdog.load_warn_seen(root, "mine", before="2026-12-07")) == 1, \
            "and is not repeated on a later day"
        (root / "mine" / "warn_seen.json").write_text(json.dumps(["legacy-key"]))
        assert watchdog.load_warn_seen(root, "mine", before="2026-11-30") == {"legacy-key"}, \
            "an older list-format file still counts as reported"


def test_watchdog_layoff_events():
    warn = [{"company": "Initech LLC", "normalized": "initech",
             "state": "TX", "notice_date": _days_ago(2), "effective_date": _days_ago(-40),
             "employees": 75, "location": "Austin"}]
    events = watchdog.layoff_events(COHORT, warn, since=_days_ago(7))
    assert len(events) == 1
    e = events[0]
    assert e["type"] == "layoff_notice" and e["severity"] == "major"
    assert e["category"] == "Layoffs" and e["domain"] == "initech.example"
    assert e["extra"]["employees"] == 75 and "WARN notice" in e["summary"]
    check("watchdog.layoff_events wraps matches into layoff_notice events", True)



def test_unusable_feed_is_a_gap_not_empty():
    import tempfile
    from pathlib import Path
    assert layoffs.parse_warn_feed("[]") == ([], True), "a well-formed empty feed is usable"
    assert layoffs.parse_warn_feed("foo,bar\n1,2\n")[1] is False, "CSV without a company column is unusable"
    assert layoffs.parse_warn_feed("<html>oops</html>")[1] is False, "HTML is unusable"
    assert layoffs.parse_warn_feed('[{"x": 1}]')[1] is False, "rows with no company are unusable"
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "feed.csv"
        p.write_text("foo,bar\n1,2\n")
        status = {}
        layoffs.load_warn_feed(str(p), status=status)
        assert status.get("failed"), "an unusable feed is reported as failed"


def test_warn_feed_credentials_need_https():
    class Boom:
        def get(self, *a, **k):
            raise AssertionError("must not fetch")
    status = {}
    # Built from parts so secret scanners do not flag this made-up credential.
    feed = "http://" + "user" + ":" + "pass" + "@feed.example.com/warn.csv"
    rows = layoffs.load_warn_feed(feed, session=Boom(), status=status)
    assert rows == [] and status.get("failed"), "credentials over plain http are refused before fetching"


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    print(f"Running {len(tests)} layoff test groups...\n")
    for t in tests:
        t()
    print(f"\nAll {len(tests)} layoff test groups passed.")


if __name__ == "__main__":
    main()
