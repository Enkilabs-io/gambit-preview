#!/usr/bin/env python3
"""No-code workflow helpers: form checks, saved list, env lines, site page. No network."""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

import nocode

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


def test_site():
    with tempfile.TemporaryDirectory() as tmp:
        state, site = Path(tmp, "state"), Path(tmp, "_site")
        out = state / "data" / "output"
        (out / "audit").mkdir(parents=True)
        (out / "audit" / "ai_readiness_audit.html").write_text(
            "<html><head><title>scores</title></head><body>scores</body></html>")
        for d in ("2026-11-23", "2026-11-30"):
            (out / f"watchdog_mine_{d}.html").write_text(
                f"<html><head><title>{d}</title></head><body>{d}</body></html>")
        (state / "settings.json").write_text(json.dumps(
            nocode.build_settings("", "rival.com", "Acme & Co")))
        rc = nocode.cmd_site(state, site, "November 30, 2026")
        index = (site / "index.html").read_text()
        check("site builds", rc == 0)
        check("scores page copied", "scores</body>" in (site / "scores.html").read_text())
        check("this week is the newest brief", "2026-11-30</body>" in (site / "this-week.html").read_text())
        check("older briefs are listed", "briefs/watchdog_mine_2026-11-23.html" in index)
        check("title is escaped", "Acme &amp; Co" in index)
        check("history is not published", not any(p.suffix == ".json" for p in site.rglob("*")))
        check("files are readable by Pages", all(p.stat().st_mode & 0o004 for p in site.rglob("*") if p.is_file()))
        check("no em or en dashes on the page", "\u2014" not in index and "\u2013" not in index)
        scores = (site / "scores.html").read_text()
        check("scores page has noindex", 'name="robots" content="noindex"' in scores)
        check("existing robots meta is not doubled",
              scores.count('name="robots"') == 1)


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
    check("git auth uses HTTP basic like actions/checkout",
          'auth="AUTHORIZATION: basic ${basic}"' in text
          and "printf 'x-access-token:%s'" in text)
    check("encoded credentials are masked in logs",
          'echo "::add-mask::${basic}"' in text)
    check("git auth no longer sends a bearer header",
          "AUTHORIZATION: bearer" not in text)


def main():
    os.umask(0o022)
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"All {len(PASSED)} no-code assertions passed ({len(tests)} groups).")


if __name__ == "__main__":
    main()
