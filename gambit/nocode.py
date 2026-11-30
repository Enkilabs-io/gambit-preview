#!/usr/bin/env python3
"""Helpers for the no-code GitHub Actions path (.github/workflows/gambit.yml).

Two jobs, both run by the workflow, never by hand:

  settings  Turn the "Run workflow" form into a saved watchlist. When the form
            is filled in, its values are checked and saved; when it is empty
            (or the run is the weekly schedule), the saved values are reused.
  site      Build the small web page published to GitHub Pages: the latest
            scores, this week's brief, and older briefs.

Form values arrive as environment variables (GAMBIT_INPUT_*), never pasted
into shell code, and every value is checked before it is saved or used.
"""
from __future__ import annotations

import argparse
import csv
import html
import ipaddress
import json
import os
import re
import shutil
import sys
from pathlib import Path

MAX_SITES = 25
MAX_TITLE = 60
DEFAULT_TITLE = "My competitors"
LIST_NAME = "mine"
_TITLE_RE = re.compile(r"[A-Za-z0-9 .,&'()/+_-]{1,%d}" % MAX_TITLE)
_LABEL_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_ROBOTS_META = '<meta name="robots" content="noindex">'
_ROBOTS_RE = re.compile(r"<meta\s+name=[\"']robots[\"']", re.I)
_HEAD_OPEN = re.compile(r"(<head(?:\s[^>]*)?>)", re.I)


class InputError(ValueError):
    """A form value Chad can fix. The message is shown on the run page."""


def clean_site(raw: str) -> str:
    """One public website from whatever was typed: "https://www.acme.com/x",
    "acme.com" or "ACME.COM" all work. Returns the host name, or raises
    InputError with a plain explanation."""
    from audit import normalize_domain
    text = (raw or "").strip()
    host = normalize_domain(text)
    if not host:
        raise InputError(f"'{_short(text)}' does not look like a website. Type it like acme.com")
    if ":" in host:
        raise InputError(f"'{_short(text)}': leave out the port number. Type it like acme.com")
    try:
        ipaddress.ip_address(host.strip("[]"))
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise InputError(f"'{_short(text)}' is an IP address. Type the website name, like acme.com")
    host = host.rstrip(".")
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253 or not all(_LABEL_RE.fullmatch(lbl) for lbl in labels) \
            or labels[-1].isdigit():
        raise InputError(f"'{_short(text)}' does not look like a public website. Type it like acme.com")
    if labels[-1] in ("localhost", "local", "internal", "lan", "home", "corp", "test", "invalid", "example") \
            and host not in ("example.com", "example.org", "example.net"):
        raise InputError(f"'{_short(text)}' is not a public website.")
    return host


def split_sites(raw: str) -> list[str]:
    """Commas, spaces, semicolons or new lines all separate sites."""
    return [p for p in re.split(r"[\s,;]+", raw or "") if p]


def _short(text: str) -> str:
    text = "".join(ch for ch in text if ch.isprintable())
    return text if len(text) <= 60 else text[:57] + "..."


def clean_title(raw: str) -> str:
    text = " ".join((raw or "").split())
    if not text:
        raise InputError("The report name cannot be blank when you type one in.")
    if not _TITLE_RE.fullmatch(text):
        raise InputError(f"The report name can use letters, numbers, spaces and simple punctuation, "
                         f"up to {MAX_TITLE} characters.")
    return text


def build_settings(my_site: str, competitors: str, title: str) -> dict:
    mine = clean_site(my_site) if (my_site or "").strip() else ""
    rivals: list[str] = []
    for part in split_sites(competitors):
        host = clean_site(part)
        if host != mine and host not in rivals:
            rivals.append(host)
    if not rivals:
        raise InputError("Type at least one competitor website, like rival.com")
    if len(rivals) + (1 if mine else 0) > MAX_SITES:
        raise InputError(f"That is too many sites. Gambit watches up to {MAX_SITES} at a time, "
                         f"including yours.")
    title_text = " ".join((title or "").split())
    if not title_text:
        title_text = DEFAULT_TITLE
    else:
        title_text = clean_title(title_text)
    return {"version": 1, "my_site": mine, "competitors": rivals, "title": title_text}


def load_saved(state: Path) -> dict | None:
    path = state / "settings.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    # Saved settings are re-checked, so a hand edit cannot slip past the form's rules.
    return build_settings(data.get("my_site", ""), " ".join(data.get("competitors") or []),
                          data.get("title", ""))


def write_watchlist(cfg: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["domain", "company_name"])
        if cfg["my_site"]:
            w.writerow([cfg["my_site"], "You"])
        for host in cfg["competitors"]:
            w.writerow([host, ""])


def user_agent(repo: str) -> str:
    contact = f"https://github.com/{repo}" if _REPO_RE.fullmatch(repo or "") else "https://github.com/Enkilabs-io/gambit"
    return f"gambit-core/0.1 (self-hosted AI-readiness scanner; contact: {contact})"


def _append(path_var: str, lines: list[str]) -> None:
    target = os.environ.get(path_var)
    if not target:
        print("\n".join(lines))
        return
    with open(target, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _summary(text: str) -> None:
    _append("GITHUB_STEP_SUMMARY", [text])


def _saved_title(state: Path) -> str:
    path = state / "settings.json"
    if not path.exists():
        return ""
    return (json.loads(path.read_text(encoding="utf-8")).get("title") or "").strip()


def _write_settings(state: Path, cfg: dict) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "settings.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def cmd_settings(state: Path) -> int:
    my_site = os.environ.get("GAMBIT_INPUT_MY_SITE", "")
    competitors = os.environ.get("GAMBIT_INPUT_COMPETITORS", "")
    title = os.environ.get("GAMBIT_INPUT_TITLE", "")
    sites_filled = bool(competitors.strip() or my_site.strip())
    title_filled = bool(title.strip())
    try:
        if sites_filled:
            use_title = title
            if not title_filled:
                prev = _saved_title(state)
                use_title = prev if prev else DEFAULT_TITLE
            cfg = build_settings(my_site, competitors, use_title)
            _write_settings(state, cfg)
            source = "the form you just filled in"
        elif title_filled:
            cfg = load_saved(state)
            if cfg is None:
                _append("GITHUB_OUTPUT", ["ready=false"])
                _summary("### Nothing to scan yet\n\nClick **Run workflow** and type your competitors once. "
                         "After that, Gambit runs by itself every Monday.")
                print("No saved list yet; nothing to scan. Run the workflow once and fill in the form.")
                return 0
            cfg = {**cfg, "title": clean_title(title)}
            _write_settings(state, cfg)
            source = "the form you just filled in"
        else:
            cfg = load_saved(state)
            source = "your saved list"
    except InputError as exc:
        print(f"::error title=Please fix the form::{exc}")
        _summary(f"### Please fix the form\n\n{html.escape(str(exc), quote=False)}\n\n"
                 "Go back to **Actions**, click **Run workflow** again and retype it.")
        return 1
    except (OSError, ValueError) as exc:
        print(f"::error title=Saved list is broken::{type(exc).__name__}. Run the workflow again and fill in the form.")
        return 1
    if cfg is None:
        _append("GITHUB_OUTPUT", ["ready=false"])
        _summary("### Nothing to scan yet\n\nClick **Run workflow** and type your competitors once. "
                 "After that, Gambit runs by itself every Monday.")
        print("No saved list yet; nothing to scan. Run the workflow once and fill in the form.")
        return 0
    data = state / "data"
    write_watchlist(cfg, data / "watchlist.csv")
    env = [
        f"GAMBIT_DATA_DIR={data}",
        f"GAMBIT_WATCHLIST={data / 'watchlist.csv'}",
        f"GAMBIT_LIST_NAME={LIST_NAME}",
        f"GAMBIT_COHORT_LABEL={cfg['title']}",
        f"GAMBIT_OWN_SITE={'https://' + cfg['my_site'] if cfg['my_site'] else ''}",
        f"GAMBIT_USER_AGENT={user_agent(os.environ.get('GITHUB_REPOSITORY', ''))}",
    ]
    _append("GITHUB_ENV", env)
    _append("GITHUB_OUTPUT", ["ready=true"])
    sites = ([cfg["my_site"] + " (you)"] if cfg["my_site"] else []) + cfg["competitors"]
    print(f"Using {source}: {len(sites)} sites.")
    _summary(f"### Watching {len(sites)} sites\n\nFrom {source}: " + ", ".join(sites))
    return 0


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title} · Gambit</title>
<style>
body{{font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;max-width:680px;margin:48px auto;padding:0 20px;color:#1d1d1f}}
h1{{font-size:28px;margin:0 0 4px}} .sub{{color:#6e6e73;margin:0 0 32px}}
a.card{{display:block;padding:18px 20px;margin:0 0 12px;border:1px solid #d2d2d7;border-radius:12px;text-decoration:none;color:inherit}}
a.card:hover{{border-color:#0071e3}} a.card b{{display:block;font-size:18px}} a.card span{{color:#6e6e73}}
ul{{padding-left:20px}} footer{{margin-top:40px;color:#6e6e73;font-size:13px}}
</style></head><body>
<h1>{title}</h1>
<p class="sub">Updated {updated}. Gambit checks these sites again every Monday.</p>
{cards}
{older}
<footer>Made with <a href="https://github.com/Enkilabs-io/gambit">Gambit</a>, free and MIT licensed.</footer>
</body></html>
"""


def _ensure_noindex(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if _ROBOTS_RE.search(text):
        return
    m = _HEAD_OPEN.search(text)
    if not m:
        return
    path.write_text(text[:m.end()] + "\n" + _ROBOTS_META + text[m.end():], encoding="utf-8")


def cmd_site(state: Path, out: Path, updated: str) -> int:
    data = state / "data" / "output"
    cfg = load_saved(state) or {"title": DEFAULT_TITLE}
    if out.exists():
        shutil.rmtree(out)
    (out / "briefs").mkdir(parents=True)
    cards = []
    audit_html = data / "audit" / "ai_readiness_audit.html"
    if audit_html.exists():
        shutil.copyfile(audit_html, out / "scores.html")
        _ensure_noindex(out / "scores.html")
        cards.append('<a class="card" href="scores.html"><b>Scores now</b>'
                     '<span>How ready each site is for AI assistants, out of 100, and what to fix.</span></a>')
    briefs = sorted(data.glob(f"watchdog_{LIST_NAME}_*.html"), reverse=True)
    for b in briefs:
        dest = out / "briefs" / b.name
        shutil.copyfile(b, dest)
        _ensure_noindex(dest)
    if briefs:
        shutil.copyfile(briefs[0], out / "this-week.html")
        _ensure_noindex(out / "this-week.html")
        cards.append('<a class="card" href="this-week.html"><b>This week\'s brief</b>'
                     '<span>What changed since last week. The first week saves a starting point.</span></a>')
    older = ""
    if len(briefs) > 1:
        items = "".join(f'<li><a href="briefs/{html.escape(b.name)}">{html.escape(b.stem.rsplit("_", 1)[-1])}</a></li>'
                        for b in briefs[1:])
        older = f"<h2>Earlier weeks</h2><ul>{items}</ul>"
    if not cards:
        cards.append("<p>No report yet. The first run may still be going.</p>")
    page = PAGE.format(title=html.escape(cfg["title"]), updated=html.escape(updated),
                       cards="\n".join(cards), older=older)
    (out / "index.html").write_text(page, encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Site built in {out}: {len(cards)} report(s), {len(briefs)} brief(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Gambit no-code workflow helpers")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("settings")
    s.add_argument("--state", required=True, type=Path)
    t = sub.add_parser("site")
    t.add_argument("--state", required=True, type=Path)
    t.add_argument("--out", required=True, type=Path)
    t.add_argument("--updated", required=True)
    a = p.parse_args(argv)
    if a.cmd == "settings":
        return cmd_settings(a.state)
    return cmd_site(a.state, a.out, a.updated)


if __name__ == "__main__":
    sys.exit(main())
