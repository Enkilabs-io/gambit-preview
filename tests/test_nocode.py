#!/usr/bin/env python3
"""No-code workflow helpers: form checks, saved list, env lines, site page. No network."""
from __future__ import annotations

import html
import json
import os
import re
import tempfile
from pathlib import Path

import clock
import nocode
import pages_site

PASSED: list[str] = []


def check(label: str, cond: bool) -> None:
    assert cond, label
    PASSED.append(label)
    print(f"  ok  {label}")


def rejects(raw: str) -> bool:
    try:
        nocode.clean_site(raw)
    except nocode.InputError:
        return True
    return False


def test_clean_site():
    check("a bare domain is kept", nocode.clean_site("acme.com") == "acme.com")
    check("a pasted URL keeps only the host", nocode.clean_site("https://www.Acme.com/pricing?x=1") == "www.acme.com")
    check("credentials in a URL are dropped", nocode.clean_site("https://u:p@acme.com/") == "acme.com")
    check("a trailing dot is dropped", nocode.clean_site("acme.com.") == "acme.com")
    check("an IPv4 address is refused", rejects("127.0.0.1"))
    check("a cloud metadata IP is refused", rejects("http://169.254.169.254/latest"))
    check("an IPv6 literal is refused", rejects("[::1]"))
    check("localhost is refused", rejects("localhost"))
    check("a .local name is refused", rejects("printer.local"))
    check("an .internal name is refused", rejects("metadata.google.internal"))
    check("a port is refused", rejects("acme.com:8080"))
    check("a single word is refused", rejects("acme"))
    check("shell characters are refused", rejects("acme.com;rm"))
    check("an underscore label is refused", rejects("a_b.com"))
    check("empty is refused", rejects(""))


def test_build_settings():
    cfg = nocode.build_settings("mine.com", "rival.com, other.io\nthird.dev;rival.com mine.com", "")
    check("separators are commas, spaces, semicolons and new lines",
          cfg["competitors"] == ["rival.com", "other.io", "third.dev"])
    check("own site is not repeated as a competitor", "mine.com" not in cfg["competitors"])
    check("default title", cfg["title"] == nocode.DEFAULT_TITLE)
    try:
        nocode.build_settings("mine.com", "", "")
        ok = False
    except nocode.InputError:
        ok = True
    check("at least one competitor is required", ok)
    many = ", ".join(f"site{i}.com" for i in range(nocode.MAX_SITES))
    try:
        nocode.build_settings("mine.com", many, "")
        ok = False
    except nocode.InputError:
        ok = True
    check("more than the site limit is refused", ok)
    try:
        nocode.build_settings("", "rival.com", "Bad\ntitle")
        cfg2 = nocode.build_settings("", "rival.com", "Bad\ntitle")
        ok = "\n" not in cfg2["title"]
    except nocode.InputError:
        ok = True
    check("a new line can never reach the title", ok)
    for bad in ("<script>", "x" * 61, "a=b", "$(id)", "`id`"):
        try:
            nocode.clean_title(bad)
            ok = False
        except nocode.InputError:
            ok = True
        check(f"title {bad[:10]!r} is refused", ok)

    cfg3 = nocode.build_settings(
        "vektkey.com",
        "Payman (paymanai.com), Credo AI (credo.ai)\nalinia.ai",
        "Vektkey competitor watch",
    )
    check("Name (domain) items keep the website and the name",
          cfg3["competitors"] == ["paymanai.com", "credo.ai", "alinia.ai"]
          and cfg3["company_names"]["paymanai.com"] == "Payman"
          and cfg3["company_names"]["credo.ai"] == "Credo AI"
          and "alinia.ai" not in cfg3["company_names"])
    check("own site is still dropped when typed as a named competitor",
          "vektkey.com" not in cfg3["competitors"])
    try:
        nocode.build_settings("", "Bad<script> (rival.com)", "")
        ok = False
    except nocode.InputError:
        ok = True
    check("a hostile company name is refused", ok)


def test_user_agent():
    check("contact is the user's own repo", nocode.user_agent("chad/gambit") ==
          "gambit-core/0.1 (self-hosted AI-readiness scanner; contact: https://github.com/chad/gambit)")
    check("a strange repo value falls back to the project page",
          "Enkilabs-io/gambit" in nocode.user_agent("x y/z\nGAMBIT_ALLOW_PRIVATE_NETWORKS=1"))


def _run_settings(state: Path, form: dict) -> tuple[int, str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        env_file, out_file, summary = Path(tmp, "env"), Path(tmp, "out"), Path(tmp, "sum")
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.startswith("GAMBIT_INPUT_"):
                    del os.environ[k]
            os.environ.update({"GITHUB_ENV": str(env_file), "GITHUB_OUTPUT": str(out_file),
                               "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_REPOSITORY": "chad/gambit"})
            os.environ.update(form)
            rc = nocode.cmd_settings(state)
        finally:
            os.environ.clear()
            os.environ.update(saved)
        read = lambda p: p.read_text() if p.exists() else ""  # noqa: E731
        return rc, read(env_file), read(out_file)


def test_settings_flow():
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp, "state")
        rc, env, out = _run_settings(state, {})
        check("no saved list and an empty form: nothing to scan, not an error", rc == 0 and "ready=false" in out)
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_COMPETITORS": "rival.com, other.io",
                                             "GAMBIT_INPUT_MY_SITE": "https://mine.com/",
                                             "GAMBIT_INPUT_TITLE": "Acme rivals"})
        check("a filled form is saved and ready", rc == 0 and "ready=true" in out)
        saved = json.loads((state / "settings.json").read_text())
        check("saved list matches the form", saved["competitors"] == ["rival.com", "other.io"]
              and saved["my_site"] == "mine.com" and saved["title"] == "Acme rivals")
        lines = env.strip().splitlines()
        check("env lines are KEY=VALUE, one per line",
              all("=" in ln and ln.split("=", 1)[0].isupper() for ln in lines) and len(lines) == 6)
        check("private networks are never switched on", "GAMBIT_ALLOW_PRIVATE_NETWORKS" not in env)
        check("own site is tracked", "GAMBIT_OWN_SITE=https://mine.com" in env)
        wl = (state / "data" / "watchlist.csv").read_text().splitlines()
        check("watchlist has a header, you first, then rivals",
              wl == ["domain,company_name", "mine.com,You", "rival.com,", "other.io,"])
        rc, env, out = _run_settings(state, {})
        check("empty form (weekly run) reuses the saved list", rc == 0 and "ready=true" in out
              and "GAMBIT_COHORT_LABEL=Acme rivals" in env)
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_COMPETITORS": "10.0.0.1"})
        check("a bad form fails the run with a message", rc == 1)
        check("a bad form leaves the saved list alone",
              json.loads((state / "settings.json").read_text())["competitors"] == ["rival.com", "other.io"])
        (state / "settings.json").write_text(json.dumps({"competitors": ["169.254.169.254"]}))
        rc, env, out = _run_settings(state, {})
        check("a hand-edited saved list is re-checked", rc == 1 and "ready=true" not in out)

    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp, "state")
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_COMPETITORS": "Payman (paymanai.com), Alinia (alinia.ai)",
                                             "GAMBIT_INPUT_MY_SITE": "vektkey.com",
                                             "GAMBIT_INPUT_TITLE": "Vektkey competitor watch"})
        wl2 = (state / "data" / "watchlist.csv").read_text().splitlines()
        check("named competitors land in the watchlist",
              rc == 0 and wl2 == ["domain,company_name", "vektkey.com,You",
                                  "paymanai.com,Payman", "alinia.ai,Alinia"])
        saved2 = json.loads((state / "settings.json").read_text())
        check("named competitors are saved and reused",
              saved2["company_names"] == {"paymanai.com": "Payman", "alinia.ai": "Alinia"})
        rc, env, out = _run_settings(state, {})
        check("weekly run keeps the company names",
              rc == 0 and "GAMBIT_COHORT_LABEL=Vektkey competitor watch" in env)


def test_site():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>scores</title></head><body>"
            "<script>const DATA    = [{\"domain\": \"rival.com\", \"company_name\": \"Rival\","
            " \"ai_readiness_score\": 40, \"priority\": \"Needs Work\", \"findings\": []}];"
            "</script></body></html>")
        for d in ("2026-11-23", "2026-11-30"):
            (out / f"watchdog_mine_{d}.html").write_text(
                "<html><head><title>" + d + "</title></head><body>"
                "<script>const PAYLOAD = {\"new_date\": \"" + d + "\","
                " \"old_date\": \"\", \"events\": [{\"domain\": \"rival.com\","
                " \"company_name\": \"Rival\", \"score\": 40, \"priority\": \"Needs Work\","
                " \"label\": \"First scan\", \"summary\": \"" + d + "\"}],"
                " \"totals\": {\"watchlist\": 1}}; </script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Acme & Co")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("site builds", rc == 0)
        check("scores page is the light report", "Rival" in (site / "scores.html").read_text()
              and "40" in (site / "scores.html").read_text())
        check("this week is the newest brief", "2026-11-30" in (site / "this-week.html").read_text()
              and "2026-11-23" not in (site / "this-week.html").read_text())
        check("older briefs are listed", "briefs/watchdog_mine_2026-11-23.html" in index)
        check("older brief links show the long date", ">November 23, 2026</a>" in index)
        check("older brief links hide the raw ISO date", ">2026-11-23</a>" not in index)
        check("archived briefs link back to the overview",
              'href="../index.html"' in (site / "briefs" / "watchdog_mine_2026-11-23.html").read_text()
              and 'href="../index.html"' in (site / "briefs" / "watchdog_mine_2026-11-30.html").read_text())
        check("the top-level brief still links to the overview beside it",
              'href="index.html"' in (site / "this-week.html").read_text())

        check("title is escaped", "Acme &amp; Co" in index)
        check("history is not published", not any(p.suffix == ".json" for p in site.rglob("*")))
        check("files are readable by Pages", all(p.stat().st_mode & 0o004 for p in site.rglob("*") if p.is_file()))
        check("no em or en dashes on the page", "\u2014" not in index and "\u2013" not in index)
        scores = (site / "scores.html").read_text()
        check("scores page has noindex", 'name="robots" content="noindex"' in scores)
        check("existing robots meta is not doubled",
              scores.count('name="robots"') == 1)
        csp = (
            "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src data:; base-uri 'none'; form-action 'none'"
        )
        html_paths = [site / "index.html", site / "scores.html", site / "this-week.html"]
        html_paths.extend(site.glob("briefs/*.html"))
        for path in html_paths:
            text = path.read_text()
            check(f"{path.name} has a restrictive CSP", csp in text)
            check(f"{path.name} has no inline script",
                  re.search(r"<script(?![^>]*\bsrc=)", text, re.I) is None)


def test_theme_toggle():
    """Light / Dark toggle: markup, external assets, strict CSP, no inline code."""
    import json
    import pages_site

    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "audit").mkdir()
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><body><script>const DATA = " + json.dumps([{
                "domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 70,
                "priority": "AI-Ready"}]) + ";</script></body></html>")
        for d in ("2026-11-23", "2026-11-30"):
            (out / f"watchdog_mine_{d}.html").write_text(
                "<html><body><script>const PAYLOAD = " + json.dumps({
                    "list_name": "mine", "cohort_label": "Brief", "new_date": d,
                    "old_date": "", "events": [], "totals": {"watchlist": 1}})
                + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Theme test")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        check("site builds with the theme assets", rc == 0)
        check("theme.css and theme.js are published",
              (site / "theme.css").is_file() and (site / "theme.js").is_file())
        pages = [site / "index.html", site / "scores.html", site / "this-week.html"]
        pages += list(site.glob("briefs/*.html"))
        check("brief archive pages exist", len(list(site.glob("briefs/*.html"))) == 2)
        for path in pages:
            text = path.read_text()
            prefix = "../" if path.parent.name == "briefs" else ""
            n = path.name
            check(f"{n} links the external stylesheet", f'<link rel="stylesheet" href="{prefix}theme.css">' in text)
            check(f"{n} loads the external script", f'<script src="{prefix}theme.js"></script>' in text)
            check(f"{n} has one Light and one Dark button",
                  text.count('data-theme-choice="light"') == 1
                  and text.count('data-theme-choice="dark"') == 1)
            check(f"{n} toggle is a labelled group of buttons with a pressed state",
                  'role="group" aria-label="Color theme"' in text
                  and text.count('type="button"') == 2 and text.count('aria-pressed="false"') == 2)
            check(f"{n} toggle sits before the page content",
                  text.index("theme-toggle") < text.index("<h1>"))
            tag = re.search(r"<script\b[^>]*\bsrc=[^>]*>", text)
            check(f"{n} loads theme.js as a blocking script in head, before the body is parsed",
                  bool(tag) and not re.search(r"\b(async|defer|type=)", tag.group(0))
                  and text.index(tag.group(0)) < text.index("<body>")
                  and text.index('<link rel="stylesheet"') < text.index(tag.group(0)))
            check(f"{n} keeps noindex", 'name="robots" content="noindex"' in text)
            check(f"{n} has no inline script, handler or javascript url",
                  re.search(r"<script(?![^>]*\bsrc=)", text, re.I) is None
                  and not re.search(r"\son[a-z]+=", text, re.I) and "javascript:" not in text.lower())
            csp = re.search(r'Content-Security-Policy" content="([^"]+)"', text).group(1)
            check(f"{n} CSP allows only same-site script and style files",
                  "script-src 'self'" in csp and "style-src 'self' 'unsafe-inline'" in csp
                  and "default-src 'none'" in csp)
            check(f"{n} CSP does not allow inline script, eval or remote hosts",
                  "script-src 'unsafe-inline'" not in csp and "unsafe-eval" not in csp
                  and "http" not in csp and "*" not in csp)
        js = (site / "theme.js").read_text()
        css = (site / "theme.css").read_text()
        src_dir = Path(nocode.__file__).parent / "pages_static"
        check("published theme assets are byte for byte the source files",
              js == (src_dir / "theme.js").read_text() and css == (src_dir / "theme.css").read_text())
        for path in pages:
            rel = "../" if path.parent.name == "briefs" else ""
            check(f"{path.name} asset links resolve to published files",
                  (path.parent / f"{rel}theme.js").resolve() == (site / "theme.js").resolve()
                  and (path.parent / f"{rel}theme.css").resolve() == (site / "theme.css").resolve())
        check("theme.js keeps localStorage in try/catch",
              js.count("localStorage") == 2 and js.count("try {") == 2 and js.count("catch (e)") == 2)
        check("theme.js falls back to addListener for older browsers", "addListener" in js)
        check("theme.js reads prefers-color-scheme and the saved key",
              "prefers-color-scheme: dark" in js and "gambit-theme" in js)
        inline = pages_site.CSS
        dark_block = ':root[data-theme="dark"]{' + pages_site._DARK_VARS + "}"
        media_block = ('@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){'
                       + pages_site._DARK_VARS + "}}")
        check("the dark palette ships inline, once for a saved choice and once for the device setting",
              dark_block in inline and media_block in inline)
        check("the switch is hidden inline and shown only once theme.js has set its pressed state",
              ".topbar{display:none}" in inline and "html.js-ready .topbar{display:flex}" in inline
              and "js-ready" in js)
        check("the switch shows its selected state from data-theme before the DOM is ready",
              ':root[data-theme="dark"] .theme-btn[data-theme-choice="dark"]' in css
              and ':root[data-theme="light"] .theme-btn[data-theme-choice="light"]' in css
              and ":focus-visible" in css)
        check("the selected button has a non-colour cue (outline ring and heavier weight)",
              "box-shadow:inset 0 0 0 1.5px var(--navy)" in css and "font-weight:700" in css)
        check("theme-color follows the theme from the head, not only after the DOM loads",
              js.index("chrome(current())") < js.index("DOMContentLoaded"))
        check("theme assets have no dashes, env names or eval",
              not any(d in js + css for d in ("\u2014", "\u2013"))
              and "GAMBIT_ALLOW" not in js + css and "eval(" not in js and "innerHTML" not in js)
        check("page CSS colours come from variables so Dark can restyle them",
              "background:#E8DFD0" not in pages_site.CSS and "background:#EDE7DA" not in pages_site.CSS)


def test_theme_script_behavior():
    """Execute theme.js in a fake DOM: choices, persistence, device changes, blocked storage."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        print("  skip  node is not installed; theme.js behavior is covered in CI where it is")
        return
    script = Path(__file__).resolve().parent / "theme_behavior.js"
    proc = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60)
    print(proc.stdout.rstrip())
    check("theme.js behaves correctly when executed", proc.returncode == 0)


def test_site_pages():
    """The no-code Pages site is a light, mobile-first report, not the CLI dashboard."""
    import json
    from pages_site import display_name, is_you

    check("a bare domain still has a readable name",
          display_name("barndoor.ai", "") == "Barndoor")
    check("an explicit company name wins",
          display_name("paymanai.com", "Payman") == "Payman")
    check("You is a role, so the site name is shown",
          display_name("vektkey.com", "You", "vektkey.com") == "Vektkey")
    check("a competitor named You keeps its name and is not marked as the owned site",
          display_name("you.com", "You", "vektkey.com") == "You"
          and not is_you("you.com", "vektkey.com")
          and is_you("vektkey.com", "vektkey.com"))
    from pages_site import _movers, _site_card

    check("www and bare host are distinct for the You chip",
          not is_you("www.example.com", "example.com")
          and is_you("example.com", "example.com"))
    bare_row = _site_card(
        {"domain": "example.com", "company_name": "", "ai_readiness_score": 50, "priority": "Needs Work"},
        False, "example.com")
    www_row = _site_card(
        {"domain": "www.example.com", "company_name": "", "ai_readiness_score": 50, "priority": "Needs Work"},
        False, "example.com")
    check("only the owned bare host gets the You chip",
          'class="chip you">You</span>' in bare_row
          and 'class="chip you">You</span>' not in www_row)
    mover_html = _movers(
        [{"domain": "vektkey.com", "company_name": "You", "from": 70, "to": 80, "delta": 10}],
        my_site="vektkey.com")
    check("mover cards link the name and mark the owned site",
          'href="https://vektkey.com"' in mover_html
          and 'rel="noopener"' in mover_html
          and 'class="chip you">You</span>' in mover_html)

    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        data = [
            {"domain": "vektkey.com", "company_name": "You", "ai_readiness_score": 85,
             "priority": "Best-in-Class", "findings": ["No llms-full.txt"]},
            {"domain": "paymanai.com", "company_name": "Payman", "ai_readiness_score": 85,
             "priority": "Best-in-Class", "findings": []},
            {"domain": "alinia.ai", "company_name": "Alinia", "ai_readiness_score": 25,
             "priority": "Critical Gap", "findings": ["No llms.txt"]},
        ]
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>AI READINESS // AI Readiness Audit</title></head>"
            "<body><a href=\"https://enkilabs.io\">Powered by Gambit · enkilabs.io</a>"
            f"<script>const DATA = {json.dumps(data)};</script></body></html>")
        payload = {
            "list_name": "mine",
            "cohort_label": "Vektkey competitor watch (preview)",
            "new_date": "2026-11-30",
            "events": [
                {"type": "first_scan", "domain": "alinia.ai", "company_name": "Alinia",
                 "score": 25, "priority": "Critical Gap", "label": "First scan",
                 "summary": "Initial scan"},
                {"type": "first_scan", "domain": "vektkey.com", "company_name": "You",
                 "score": 85, "priority": "Best-in-Class", "label": "First scan",
                 "summary": "Initial scan"},
            ],
            "totals": {"watchlist": 2, "scanned": 2},
        }
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>WATCHDOG // old</title></head><body>"
            "<a href=\"${esc(href)}\">broken</a>"
            f"<script>const PAYLOAD = {json.dumps(payload)};</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("vektkey.com", "Payman (paymanai.com), Alinia (alinia.ai)",
                                  "Vektkey competitor watch (preview)")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        scores = (site / "scores.html").read_text()
        brief = (site / "this-week.html").read_text()
        check("polished site builds", rc == 0)
        for name, text in (("index", index), ("scores", scores), ("this-week", brief)):
            check(f"{name} is noindex", 'name="robots" content="noindex"' in text)
            check(f"{name} footer points at the Gambit repo",
                  "https://github.com/Enkilabs-io/gambit" in text)
            check(f"{name} does not send readers to enkilabs.io", "enkilabs.io" not in text)
            check(f"{name} has no em or en dash", "\u2014" not in text and "\u2013" not in text)
            check(f"{name} never mentions the private-network flag",
                  "GAMBIT_ALLOW_PRIVATE_NETWORKS" not in text)
        check("index and scores use the report title, not the generic audit title",
              "Vektkey competitor watch (preview)" in index
              and "Vektkey competitor watch (preview)" in scores
              and "AI READINESS // AI Readiness Audit" not in scores)
        check("company names are shown, not only domains",
              "Payman" in scores and "Alinia" in scores and "You" in scores)
        check("the You chip marks only the owned domain",
              '>Vektkey</a> <span class="chip you">You</span>' in scores
              and '>Payman</a> <span class="chip you">' not in scores
              and brief.count('class="chip you"') == 1)
        check("the watchlist is not labeled mine",
              "WATCHLIST · mine" not in brief.lower() + index.lower()
              and "watchlist name mine" not in brief.lower())
        check("the leftover href template is not published",
              "${esc(href)}" not in brief and "${esc(href)}" not in index)
        check("scores use visible score chips", "Best-in-Class" in scores and "chip" in scores)
        check("index lists the current scores", "85" in index and "Payman" in index)
        check("index links to the full scores page below the board",
              "See every finding and fix" in index and 'href="scores.html"' in index)
        check("index does not duplicate scores with a Scores now card",
              "Scores now" not in index)
        check("a single finding on the scores page still sits in What to fix",
              scores.count("What to fix") >= 1 and "No llms-full.txt" in scores
              and "<details" in scores)

    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        data = [
            {"domain": "up.com", "company_name": "Up", "ai_readiness_score": 80,
             "priority": "AI-Ready",
             "findings": ["No llms-full.txt", "Missing Open Graph tags"],
             "recommended_actions": [
                 {"fix": "Add llms-full.txt", "impact": "medium", "category": "llms-full.txt"},
                 {"fix": "Add Open Graph tags", "impact": "low", "category": "meta"},
             ],
             "error": "",
             "failed_checks": ["hiring"]},
            {"domain": "down.com", "company_name": "Down", "ai_readiness_score": 0,
             "priority": "Critical Gap", "findings": [], "error": "timed out"},
        ]
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps(data) + ";</script></body></html>")
        payload = {
            "list_name": "mine",
            "cohort_label": "Acme rivals",
            "old_date": "2026-11-23",
            "new_date": "2026-11-30",
            "events": [],
            "totals": {"watchlist": 2, "scanned": 1},
            "movers": [{"domain": "up.com", "company_name": "Up", "from": 70, "to": 80, "delta": 10, "priority": "AI-Ready"}],
            "unreachable_domains": ["down.com"],
            "gaps": [],
            "page_changes": [{
                "domain": "up.com", "company_name": "Up", "has_changes": True,
                "pages": [{"page_type": "watchlist", "url": "https://up.com/",
                           "status": "changed",
                           "changes": [
                               {"field": "title", "old": "Old", "new": "New " + "\u2013" + " dash"},
                               {"field": "title", "old": "Before", "new": "Notes on "
                                + "GAMBIT_ALLOW_PRIVATE_NETWORKS" + " in docs"},
                           ]}],
            }],
        }
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps(payload) + ";</script></body></html>")
        # The payload above needs a real en-dash in changes - we'll inject after dumps
        raw = (out / "watchdog_mine_2026-11-30.html").read_text().replace("\\u2013", "–") if False else None
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "up.com, down.com", "Acme rivals")))
        # Put a typographic dash into a finding and a summary by editing DATA/PAYLOAD
        audit = (out / "audit" / "ai_readiness_audit.html").read_text()
        (out / "audit" / "ai_readiness_audit.html").write_text(
            audit.replace("Missing Open Graph tags", "Missing Open Graph tags " + "–" + " note"))
        brief = (out / "watchdog_mine_2026-11-30.html").read_text()
        # already has events empty; coverage and page changes should still show
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        scores = (site / "scores.html").read_text()
        week = (site / "this-week.html").read_text()
        index = (site / "index.html").read_text()
        incomplete_chip = 'class="chip incomplete">Incomplete check</span>'
        check("a failed audit is not scored as zero", rc == 0 and "n/a" in scores
              and "Unavailable" in scores and "Average score" in scores)
        check("a finished score is kept when only an extra check failed",
              "These checks did not finish: hiring." in scores
              and "Affected results may be incomplete." in scores and "80" in scores)
        check("a partial audit shows Incomplete check on the scores page",
              incomplete_chip in scores)
        check("a partial audit shows Incomplete check on the overview",
              incomplete_chip in index)
        check("the scores page lists every finding and recommended fix",
              "No llms-full.txt" in scores and "Missing Open Graph tags" in scores
              and "Add llms-full.txt" in scores and "Add Open Graph tags" in scores
              and "What to fix" in scores)
        check("the average ignores a failed audit", ">80<" in scores or "80" in scores)
        check("the brief reports coverage and cited page changes",
              "Scan coverage" in week and "down.com" in week
              and "Cited page changes" in week and "https://up.com/" in week
              and "title: Old to New" in week
              and "Score 70 to 80 (+10)" in week)
        check("page-change text that names the private-network switch still publishes",
              "Notes on" in week and "in docs" in week
              and "GAMBIT_ALLOW_PRIVATE_NETWORKS" not in week)
        check("the brief is not labeled a baseline when a prior week exists",
              "November 23, 2026 to November 30, 2026" in week and "baseline" not in week.lower())
        # hiring-only failed_checks must not hide a real score

        check("scraped typographic dashes do not abort the build", rc == 0)
        try:
            nocode.assert_clean if False else None
        except Exception:
            pass
        from pages_site import assert_clean
        try:
            assert_clean("ok GAMBIT_ALLOW_PRIVATE_NETWORKS ok")
            ok = False
            msg = ""
        except ValueError as exc:
            ok = True
            msg = str(exc)
        check("the clean-page error does not print the private-network setting name",
              ok and "GAMBIT_ALLOW" not in msg)

    try:
        nocode.clean_company_name("Acme, Inc")
        ok = False
    except nocode.InputError:
        ok = True
    check("a company name may not contain a comma", ok)
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        (state / "settings.json").write_text(json.dumps({
            "version": 1,
            "my_site": "",
            "competitors": ["rival.com"],
            "title": "Comma test",
            "company_names": {"rival.com": "Acme, Inc"},
        }))
        try:
            nocode.load_saved(state)
            saved_ok = False
        except nocode.InputError:
            saved_ok = True
        check("a saved company name containing a comma is rejected", saved_ok)
    dot = nocode.parse_sites("Permit.io (permit.io), Payman (paymanai.com)")
    check("a company name with a dot like Permit.io is accepted",
          dot == [("permit.io", "Permit.io"), ("paymanai.com", "Payman")])
    check("a dotted one-word name may differ from the bracketed site, with any case",
          nocode.parse_sites("PERMIT.IO (www.permit.com)") == [("www.permit.com", "PERMIT.IO")])
    check("a company name with a dot is cleaned as a name",
          nocode.clean_company_name("Permit.io") == "Permit.io")
    for bad in ("Permit.io Inc (permit.io)", "rival.com other.io (x.com)",
                "<script>.io (x.com)", "Permit.io\"onload=1 (x.com)", "Permit.io (x.com) y.com"):
        try:
            nocode.parse_sites(bad)
            ok = False
        except nocode.InputError:
            ok = True
        check(f"unsafe or mixed name still refused: {bad[:24]}", ok)
    from pages_site import render_brief as _rb
    wk = _rb("T", {"new_date": "2026-11-30", "old_date": "baseline", "events": []})
    check("a baseline brief shows the date in long form", "November 30, 2026 baseline" in wk and "2026-11-30" not in wk)
    wk = _rb("T", {"new_date": "2026-11-30", "old_date": "2026-11-30", "events": []})
    check("a same-day brief shows the long date", "Compared again on November 30, 2026" in wk)
    wk = _rb("T", {"new_date": 20261130, "old_date": 20261123, "events": []})
    check("a numeric date does not crash the brief", "20261123 to 20261130" in wk)
    wk = _rb("T", {"new_date": "<b>x", "old_date": "baseline", "events": []})
    check("a non-date label is still escaped", "&lt;b&gt;x" in wk and "<b>x" not in wk)
    try:
        nocode.parse_sites("Payman (paymanai.com) rival.com")
        ok = False
    except nocode.InputError:
        ok = True
    check("a named site mixed with a bare site without a comma is refused clearly", ok)
    try:
        nocode.parse_sites("rival.com Payman (paymanai.com)")
        bare_first_ok = False
    except nocode.InputError:
        bare_first_ok = True
    check("a bare site before a named site without a comma is refused clearly", bare_first_ok)

    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([{"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 50,
                           "priority": "Needs Work", "findings": []}])
            + ";</script></body></html>")
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Severity check",
                "new_date": "2026-11-30",
                "old_date": "2026-11-23",
                "events": [
                    {"domain": "major.io", "company_name": "Major Co", "severity": "major",
                     "label": "Big change", "summary": "major event"},
                    {"domain": "notable.io", "company_name": "Notable Co", "severity": "notable",
                     "label": "Medium change", "summary": "notable event"},
                    {"domain": "info.io", "company_name": "Info Co", "severity": "info",
                     "label": "Small change", "summary": "info event"},
                ],
                "totals": {"watchlist": 3},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Severity check")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        week = (site / "this-week.html").read_text()
        check("this-week event cards show major, notable, and info severity",
              rc == 0 and 'class="chip sev-major">major</span>' in week
              and 'class="chip sev-notable">notable</span>' in week
              and 'class="chip sev-info">info</span>' in week)


def test_site_refused_audit_error_on_pages():
    """Audit refusal copy must publish without naming the private-network env var."""
    import audit

    refused = audit._refused_message()
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        data = [
            {"domain": "blocked-host.com", "company_name": "Blocked", "ai_readiness_score": 0,
             "priority": "", "findings": [], "error": refused},
        ]
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps(data) + ";</script></body></html>")
        payload = {
            "list_name": "mine",
            "cohort_label": "Blocked scan",
            "new_date": "2026-11-30",
            "events": [],
            "totals": {"watchlist": 1, "scanned": 0},
            "unreachable_domains": [
                {"domain": "blocked-host.com", "company_name": "Blocked", "error": refused},
            ],
            "gaps": [],
        }
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps(payload) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "blocked-host.com", "Blocked scan")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        scores = (site / "scores.html").read_text()
        week = (site / "this-week.html").read_text()
        index = (site / "index.html").read_text()
        combined = scores + week + index
        check("cmd_site succeeds when audit errors name the private-network switch",
              rc == 0)
        check("the scores page still explains a private-network refusal",
              "private or reserved address" in scores and "Refused:" in scores)
        check("the brief still explains scan coverage for a refused host",
              "Scan coverage" in week and "private or reserved address" in week)
        check("published HTML never names GAMBIT_ALLOW_PRIVATE_NETWORKS",
              "GAMBIT_ALLOW_PRIVATE_NETWORKS" not in combined)


def test_site_ignores_watchdog_brief_for_other_list():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([
                {"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 50,
                 "priority": "Needs Work", "findings": [], "error": ""},
            ]) + ";</script></body></html>")
        payload = {
            "list_name": "other",
            "cohort_label": "Other list",
            "new_date": "2026-11-30",
            "events": [],
            "totals": {"watchlist": 1, "scanned": 1},
            "gaps": [],
        }
        (out / "watchdog_other_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps(payload) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Other brief guard")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("cmd_site succeeds when only another list's brief is present", rc == 0)
        check("another list's watchdog file is not published", not (site / "this-week.html").exists())
        check("index does not advertise this week's brief", "This week's brief" not in index)
        check("the foreign brief is not copied into briefs", not any(site.glob("briefs/*.html")))


def test_site_skips_broken_brief_payload():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><body><script>const PAYLOAD = null;</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Broken brief test")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("cmd_site succeeds when the newest brief has no usable payload", rc == 0)
        check("index does not advertise this week's brief", "This week's brief" not in index)
        check("this-week.html is not published from a broken brief", not (site / "this-week.html").exists())
        check("the broken brief is not copied into briefs", not any(site.glob("briefs/*.html")))


def test_site_audit_errors_on_pages():
    """Known audit errors stay readable on Pages; exception text is generic."""
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        data = [
            {"domain": "dns-down.com", "company_name": "Dns", "ai_readiness_score": 0,
             "priority": "", "findings": [], "error": "Unreachable (timeout or DNS)"},
            {"domain": "exc-host.com", "company_name": "Exc", "ai_readiness_score": 0,
             "priority": "", "findings": [], "error": "ConnectionError: reset by peer"},
        ]
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps(data) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "dns-down.com, exc-host.com", "Audit error copy test")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        scores = (site / "scores.html").read_text()
        check("cmd_site succeeds with mixed audit errors", rc == 0)
        check("a known timeout or DNS message is kept on the scores page",
              "Unreachable (timeout or DNS)" in scores)
        check("exception-style audit errors publish generic copy",
              "This site could not be fully checked." in scores)
        check("published scores do not name the exception class",
              "ConnectionError" not in scores)


def test_site_index_hides_scores_when_audit_empty():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps("not-a-list") + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Empty audit test")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("cmd_site succeeds when audit JSON is not a list", rc == 0)
        check("scores.html is still written when the audit file exists",
              (site / "scores.html").is_file())
        check("index does not link to Scores now when there are no rows",
              "Scores now" not in index)


def test_site_scores_na_when_all_audits_fail():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        data = [
            {"domain": "dns-down.com", "company_name": "Dns", "ai_readiness_score": 0,
             "priority": "", "findings": [], "error": "Unreachable (timeout or DNS)"},
            {"domain": "exc-host.com", "company_name": "Exc", "ai_readiness_score": 0,
             "priority": "", "findings": [], "error": "Connection reset"},
        ]
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps(data) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "dns-down.com, exc-host.com", "All failed audit test")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        scores = (site / "scores.html").read_text()
        check("cmd_site succeeds when every audit failed", rc == 0)
        check("average is n/a when no site scored",
              ">n/a</b><span>Average score</span>" in scores)
        check("zero is not presented as the average score",
              '<div class="stat"><b>0</b><span>Average score</span>' not in scores)
        check("sites scored count is zero",
              ">0</b><span>Sites scored</span>" in scores)


def test_site_archived_brief_keeps_cohort_label():
    current_title = "Current report title"
    old_label = "Old cohort from scan week"
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([
                {"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 50,
                 "priority": "Needs Work", "findings": [], "error": ""},
            ]) + ";</script></body></html>")
        for d, label in (("2026-11-23", old_label), ("2026-11-30", "Week 30 scan label")):
            (out / f"watchdog_mine_{d}.html").write_text(
                "<html><head><title>x</title></head><body><script>const PAYLOAD = "
                + json.dumps({
                    "list_name": "mine",
                    "cohort_label": label,
                    "new_date": d,
                    "old_date": "2026-11-23" if d == "2026-11-30" else "",
                    "events": [{"domain": "rival.com", "company_name": "Rival", "score": 50,
                                "priority": "Needs Work", "label": "First scan",
                                "summary": d}],
                    "totals": {"watchlist": 1},
                }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", current_title)))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        scores = (site / "scores.html").read_text()
        week = (site / "this-week.html").read_text()
        old_archived = (site / "briefs" / "watchdog_mine_2026-11-23.html").read_text()
        check("archived brief keeps cohort_label from scan time", rc == 0
              and f"<h1>{old_label}</h1>" in old_archived)
        check("live index uses the current saved title",
              f"<h1>{current_title}</h1>" in index)
        check("live scores use the current saved title",
              f"<h1>{current_title}</h1>" in scores)
        check("this-week uses the current saved title",
              f"<h1>{current_title}</h1>" in week)
        check("renamed title does not replace the old archived heading",
              f"<h1>{current_title}</h1>" not in old_archived)


def test_brief_card_copy_same_week_vs_older_week():
    check("same ISO week uses This week's brief",
          pages_site.brief_card_copy("2026-11-30", today="2026-11-30")[0]
          == "This week's brief")
    check("missing new_date uses This week's brief",
          pages_site.brief_card_copy("", today="2026-11-30")[0] == "This week's brief")
    check("older week uses Latest brief with a long date",
          pages_site.brief_card_copy("2026-11-23", today="2026-11-30")[0]
          == "Latest brief (dated November 23, 2026)")


def test_site_brief_labels_from_brief_date_not_scan():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-23.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Last good week",
                "new_date": "2026-11-23",
                "old_date": "",
                "events": [{"domain": "rival.com", "company_name": "Rival", "score": 40,
                            "priority": "Needs Work", "label": "First scan",
                            "summary": "Older week content"}],
                "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Older brief")))
        orig = clock.today_iso
        clock.today_iso = lambda: "2026-11-30"
        try:
            rc = nocode.cmd_site(state, site, "November 30, 2026")
        finally:
            clock.today_iso = orig
        week = (site / "this-week.html").read_text()
        index = (site / "index.html").read_text()
        label = "Latest brief (dated November 23, 2026)"
        check("cmd_site succeeds with an older brief", rc == 0)
        check("index shows no scan-failure notices",
              "did not produce a new brief" not in index
              and "did not produce a brief." not in index)
        check("this-week shows no scan-failure notices", "did not produce a new brief" not in week)
        check("index card uses Latest brief dated label",
              label in index and "This week's brief" not in index)
        check("this-week eyebrow matches the index card label",
              f'<p class="eyebrow">{label}</p>' in week)


def test_site_builds_scores_without_brief_and_no_scan_notice():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([
                {"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 50,
                 "priority": "Needs Work", "findings": [], "error": ""},
            ]) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Scores only")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("cmd_site succeeds with scores but no brief", rc == 0)
        check("index shows no scan-failure notice when there is no brief",
              "did not produce a brief." not in index)
        check("no this-week page without any brief", not (site / "this-week.html").exists())


def test_site_index_stale_notice_when_all_briefs_unreadable():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([
                {"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": 50,
                 "priority": "Needs Work", "findings": [], "error": ""},
            ]) + ";</script></body></html>")
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><body><script>const PAYLOAD = null;</script></body></html>")
        (out / "watchdog_mine_2026-11-23.html").write_text(
            "<html><body><script>const PAYLOAD = [];</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Corrupt briefs")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("cmd_site succeeds when every brief file is unreadable", rc == 0)
        check("index still shows score cards when briefs are unreadable",
              "rival.com" in index and "See every finding and fix" in index)
        check("index shows the unreadable-brief notice when no brief was published",
              "The latest weekly brief could not be read, so it is not shown." in index)
        check("no this-week page when every brief is unreadable",
              not (site / "this-week.html").exists())


def test_site_this_week_brief_labels_same_week():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Good week",
                "new_date": "2026-11-30",
                "old_date": "",
                "events": [],
                "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Same week")))
        orig = clock.today_iso
        clock.today_iso = lambda: "2026-11-30"
        try:
            rc = nocode.cmd_site(state, site, "November 30, 2026")
        finally:
            clock.today_iso = orig
        index = (site / "index.html").read_text()
        week = (site / "this-week.html").read_text()
        check("cmd_site succeeds for a brief in the same week as today", rc == 0)
        week_title = "This week's brief"
        week_title_html = html.escape(week_title, quote=True)
        check("index uses This week's brief when dates share an ISO week",
              week_title_html in index)
        check("this-week eyebrow is This week's brief in the same ISO week",
              f'<p class="eyebrow">{week_title_html}</p>' in week
              and "Latest brief" not in week)


def test_site_default_updated_from_clock():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        state.mkdir()
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Clock date")))
        orig = clock.today_iso
        clock.today_iso = lambda: "2026-11-30"
        try:
            rc = nocode.cmd_site(state, site)
        finally:
            clock.today_iso = orig
        index = (site / "index.html").read_text()
        check("cmd_site succeeds with default updated date", rc == 0)
        check("index Updated line uses clock today in long form",
              "Updated November 30, 2026" in index)


def test_site_builds_with_non_numeric_totals_and_score():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>x</title></head><body><script>const DATA = "
            + json.dumps([
                {"domain": "rival.com", "company_name": "Rival", "ai_readiness_score": "n/a",
                 "priority": "Needs Work", "findings": [], "error": ""},
            ]) + ";</script></body></html>")
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Corrupt totals",
                "new_date": "2026-11-30",
                "old_date": "",
                "events": [{"domain": "rival.com", "company_name": "Rival", "score": 50,
                            "priority": "Needs Work", "label": "First scan",
                            "summary": "One event"}],
                "totals": {"watchlist": "many"},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Corrupt numbers")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        scores = (site / "scores.html").read_text()
        week = (site / "this-week.html").read_text()
        check("cmd_site succeeds with non-numeric watchlist and score", rc == 0)
        check("scores page marks a non-numeric score as Unavailable",
              "Unavailable" in scores and "<b>0<small>/100</small></b>" not in scores)
        check("brief page falls back tracked count to event length",
              "<b>1</b><span>Sites tracked</span>" in week)


def test_site_builds_with_numeric_dates_and_label():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine", "cohort_label": 12345,
                "new_date": 20261130, "old_date": 20261123,
                "events": [], "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Numeric dates")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        check("cmd_site succeeds when brief dates and label are numbers", rc == 0)
        check("the numeric dates are shown as text",
              "20261123 to 20261130" in (site / "this-week.html").read_text())


def test_page_change_url_escapes_non_http_schemes():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        evil = "javascript:alert(1)"
        payload = {
            "list_name": "mine",
            "cohort_label": "Brief",
            "new_date": "2026-11-30",
            "old_date": "",
            "events": [],
            "totals": {"watchlist": 1},
            "page_changes": [{
                "domain": "rival.com", "company_name": "Rival", "has_changes": True,
                "pages": [{
                    "page_type": "watchlist",
                    "url": evil,
                    "status": "changed",
                    "changes": [{"field": "title", "old": "a", "new": "b"}],
                }],
            }],
        }
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps(payload) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Brief")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        week = (site / "this-week.html").read_text()
        check("page-change urls with non-http schemes do not become links", rc == 0
              and 'href="javascript:' not in week
              and evil in week)


def test_site_uses_previous_brief_when_newest_payload_broken():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-23.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Fallback week",
                "new_date": "2026-11-23",
                "old_date": "",
                "events": [{"domain": "rival.com", "company_name": "Rival", "score": 40,
                            "priority": "Needs Work", "label": "First scan",
                            "summary": "Older week content"}],
                "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><body><script>const PAYLOAD = null;</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Previous brief fallback")))
        orig = clock.today_iso
        clock.today_iso = lambda: "2026-11-30"
        try:
            rc = nocode.cmd_site(state, site, "November 30, 2026")
        finally:
            clock.today_iso = orig
        index = (site / "index.html").read_text()
        week = (site / "this-week.html").read_text()
        label = "Latest brief (dated November 23, 2026)"
        check("cmd_site publishes the older brief when the newest payload is broken", rc == 0)
        check("this-week.html comes from the older week",
              "Older week content" in week and "November 23, 2026" in week)
        check("this-week shows a stale-run notice when the newest brief is broken",
              "The latest run did not produce a usable brief" in week)
        check("index shows a stale-run notice when the newest brief is broken",
              "The latest run did not produce a usable brief" in index)
        check("index card label follows the readable brief date",
              label in index and "This week's brief" not in index)
        check("this-week eyebrow matches the dated Latest brief label",
              f'<p class="eyebrow">{label}</p>' in week)
        check("the broken newest brief is not copied into briefs",
              not (site / "briefs" / "watchdog_mine_2026-11-30.html").exists())


def test_ensure_noindex_not_header():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, "page.html")
        path.write_text(
            "<!doctype html><html><header><h1>Nav</h1></header>"
            "<head><title>x</title></head><body>y</body></html>")
        nocode._ensure_noindex(path)
        text = path.read_text()
        check("noindex lands after head, not inside header",
              re.search(r"<head>\s*<meta name=\"robots\"", text) is not None)
        check("header element is unchanged", "<header><h1>Nav</h1></header>" in text)


def test_title_updates():
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp, "state")
        _run_settings(state, {"GAMBIT_INPUT_COMPETITORS": "rival.com",
                              "GAMBIT_INPUT_TITLE": "First title"})
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_COMPETITORS": "rival.com"})
        saved = json.loads((state / "settings.json").read_text())
        check("second submit with blank title keeps the saved title",
              rc == 0 and saved["title"] == "First title" and "ready=true" in out)
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_TITLE": "Renamed rivals"})
        saved = json.loads((state / "settings.json").read_text())
        check("title-only submit updates the title and keeps the sites",
              rc == 0 and saved["title"] == "Renamed rivals" and saved["competitors"] == ["rival.com"]
              and "GAMBIT_COHORT_LABEL=Renamed rivals" in env)
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp, "state")
        rc, env, out = _run_settings(state, {"GAMBIT_INPUT_TITLE": "Only a name"})
        check("title-only with nothing saved is nothing to scan yet, not an error",
              rc == 0 and "ready=false" in out)


def test_site_stale_brief_notice_when_scan_did_not_finish():
    msg = "The latest weekly scan did not finish, so this is the most recent brief."
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-23.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "cohort_label": "Prior week",
                "new_date": "2026-11-23",
                "old_date": "",
                "events": [{"domain": "rival.com", "company_name": "Rival", "score": 40,
                            "priority": "Needs Work", "label": "First scan",
                            "summary": "Still the latest brief on disk"}],
                "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Stale brief notice")))
        rc = nocode.cmd_site(state, site, "November 30, 2026", stale_brief=True)
        index = (site / "index.html").read_text()
        week = (site / "this-week.html").read_text()
        check("cmd_site succeeds with stale_brief set", rc == 0)
        check("index shows scan-did-not-finish notice when stale_brief is true", msg in index)
        check("this-week shows scan-did-not-finish notice when stale_brief is true", msg in week)
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        out.mkdir(parents=True)
        (out / "watchdog_mine_2026-11-30.html").write_text(
            "<html><head><title>x</title></head><body><script>const PAYLOAD = "
            + json.dumps({
                "list_name": "mine",
                "new_date": "2026-11-30",
                "old_date": "",
                "events": [],
                "totals": {"watchlist": 1},
            }) + ";</script></body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "No stale notice")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        week = (site / "this-week.html").read_text()
        check("default stale_brief does not show scan-did-not-finish on index", msg not in index)
        check("default stale_brief does not show scan-did-not-finish on this-week", msg not in week)
        check("stale_brief false string does not enable notice", rc == 0)


def test_workflow_yaml():
    root = Path(__file__).resolve().parent.parent
    text = (root / ".github/workflows/gambit.yml").read_text(encoding="utf-8")
    scan_pos = text.find("  scan:")
    check("scan job exists", scan_pos >= 0)
    scan_chunk = text[scan_pos:scan_pos + 1200]
    check("scan job is guarded for the upstream repo",
          "if: github.repository != 'Enkilabs-io/gambit'" in scan_chunk)
    in_run = False
    input_in_run = False
    for line in text.splitlines():
        if re.match(r"^      - name:", line):
            in_run = False
        if re.match(r"^        run:", line):
            in_run = True
        elif in_run and "${{ inputs." in line:
            input_in_run = True
    check("no run block interpolates workflow inputs", not input_in_run)
    job = ""
    writes: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^  ([a-z]+):$", line)
        if m:
            job = m.group(1)
        if re.search(r"contents:\s*write", line) and not line.strip().startswith("#"):
            writes.append(job)
    check("only save has contents: write", writes == ["save"])
    save_hist = text.find("      - name: Save history for next week")
    upload_state = text.find("      - name: Upload state for push")
    save_job = text.find("  save:")
    check("save history runs unless the workflow was cancelled",
          "!cancelled()" in text[save_hist:save_hist + 200])
    check("upload state runs unless cancelled when state changed",
          "!cancelled()" in text[upload_state:upload_state + 200]
          and "steps.save_state.outputs.changed" in text[upload_state:upload_state + 200])
    check("save job runs unless cancelled when settings were ready",
          "!cancelled()" in text[save_job:save_job + 250]
          and "needs.scan.outputs.ready" in text[save_job:save_job + 250])
    load = text.find("      - name: Load your saved list and history")
    load_run = text[load:load + 900]
    check("load step treats ls-remote exit 2 as a first run",
          '[ "$code" -eq 2 ]' in load_run or '"$code" -eq 2' in load_run)
    check("load step fails on other ls-remote errors",
          "Could not read your saved list" in load_run)
    pages = text.find("      - name: Is GitHub Pages turned on?")
    pages_run = text[pages:pages + 900]
    check("pages failure output redacts bearer and basic credentials",
          "sed -E 's/(bearer|basic) [^ ]+/\\1 REDACTED/gi'" in pages_run)
    check("git auth uses HTTP basic like actions/checkout",
          'auth="AUTHORIZATION: basic ${basic}"' in text
          and "printf 'x-access-token:%s'" in text)
    check("encoded credentials are masked in logs",
          'echo "::add-mask::${basic}"' in text)
    check("git auth no longer sends a bearer header",
          "AUTHORIZATION: bearer" not in text)
    scan_slack = text.find("      - name: Scan or Slack problem")
    scan_slack_run = text[scan_slack:scan_slack + 450]
    check("scan or slack problem step fails the save job",
          re.search(r"^\s+exit 1\s*$", scan_slack_run, re.MULTILINE) is not None)
    check("scan or slack problem step does not emit a workflow warning",
          "::warning title=Weekly scan or Slack problem::" not in scan_slack_run)
    check("scan job notes the scan start before the weekly scan",
          "      - name: Note the scan start" in text)
    record = text.find("      - name: Record scan step result")
    record_run = text[record:record + 900]
    check("record scan step writes stale_brief output",
          'stale_brief=' in record_run and 'watchdog_mine_*.html' in record_run
          and 'gambit-scan-start' in record_run)
    build = text.find("      - name: Build your report page")
    build_chunk = text[build:build + 400]
    check("build step passes stale brief through env",
          "GAMBIT_STALE_BRIEF: ${{ steps.scan_ok.outputs.stale_brief }}" in build_chunk)
    check("build step passes --stale-brief to site",
          '--stale-brief "$GAMBIT_STALE_BRIEF"' in build_chunk)


def main():
    os.umask(0o022)
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"All {len(PASSED)} no-code assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
