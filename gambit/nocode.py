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
import datetime as _dt
import html
import ipaddress
import json
import os
import re
import shutil
import sys
from pathlib import Path

import clock
from pages_site import (
    assert_clean,
    date_label,
    brief_card_copy,
    extract_json,
    long_date,
    render_brief,
    render_index,
    render_scores,
    sort_rows,
)

MAX_SITES = 25
MAX_TITLE = 60
DEFAULT_TITLE = "My competitors"
LIST_NAME = "mine"
_TITLE_RE = re.compile(r"[A-Za-z0-9 .,&'()/+_-]{1,%d}" % MAX_TITLE)
MAX_COMPANY = 40
_COMPANY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .&'+_-]{0,%d}" % (MAX_COMPANY - 1))
_NAMED_SITE_RE = re.compile(r"^(.+?)\s+\(([^()]+)\)$")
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
    return [host for host, _name in parse_sites(raw)]


def clean_company_name(raw: str) -> str:
    text = " ".join((raw or "").split())
    if not text:
        raise InputError("A company name cannot be blank when you type one in.")
    if not _COMPANY_RE.fullmatch(text) or len(text) > MAX_COMPANY:
        raise InputError("A company name can use letters, numbers, spaces and simple punctuation, "
                         f"up to {MAX_COMPANY} characters, but not commas.")
    return text


_MIXED_SITES_MSG = (
    "To add a name, type it like Payman (paymanai.com), and use commas between sites. "
    "A name with several words cannot contain a website, but one word like Permit.io is fine."
)


def _name_embeds_site(name: str) -> bool:
    parts = name.split()
    if len(parts) == 1:
        # One word such as Permit.io is a company name, not a stray website.
        return False
    for part in parts:
        try:
            clean_site(part)
            return True
        except InputError:
            continue
    return False


def parse_sites(raw: str) -> list[tuple[str, str]]:
    """Each item is a website, or a name and website like Payman (paymanai.com).

    Commas, semicolons and new lines always separate items. Spaces still
    separate bare websites, so "rival.com other.io" keeps working.
    """
    chunks = [p.strip() for p in re.split(r"[,;\n]+", raw or "") if p.strip()]
    found: list[tuple[str, str]] = []
    for chunk in chunks:
        named = _NAMED_SITE_RE.fullmatch(chunk)
        if named:
            if _name_embeds_site(named.group(1)):
                raise InputError(_MIXED_SITES_MSG)
            found.append((clean_site(named.group(2)), clean_company_name(named.group(1))))
            continue
        if "(" in chunk or ")" in chunk:
            raise InputError(_MIXED_SITES_MSG)
        for part in chunk.split():
            found.append((clean_site(part), ""))
    return found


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
    names: dict[str, str] = {}
    for host, name in parse_sites(competitors):
        if host == mine:
            continue
        if host not in rivals:
            rivals.append(host)
        if name:
            names[host] = name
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
    return {"version": 1, "my_site": mine, "competitors": rivals, "title": title_text,
            "company_names": names}


def load_saved(state: Path) -> dict | None:
    path = state / "settings.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    # Saved settings are re-checked, so a hand edit cannot slip past the form's rules.
    mine = clean_site(data.get("my_site", "")) if (data.get("my_site") or "").strip() else ""
    rivals: list[str] = []
    for raw in data.get("competitors") or []:
        host = clean_site(str(raw))
        if host == mine:
            continue
        if host not in rivals:
            rivals.append(host)
    if not rivals:
        raise InputError("Type at least one competitor website, like rival.com")
    if len(rivals) + (1 if mine else 0) > MAX_SITES:
        raise InputError(f"That is too many sites. Gambit watches up to {MAX_SITES} at a time, "
                         f"including yours.")
    names: dict[str, str] = {}
    for raw_host, raw_name in (data.get("company_names") or {}).items():
        host = clean_site(str(raw_host))
        if host not in rivals:
            continue
        label = (raw_name or "").strip()
        if label:
            names[host] = clean_company_name(str(raw_name))
    title_text = " ".join((data.get("title") or "").split())
    if not title_text:
        title_text = DEFAULT_TITLE
    else:
        title_text = clean_title(title_text)
    return {"version": 1, "my_site": mine, "competitors": rivals, "title": title_text,
            "company_names": names}


def write_watchlist(cfg: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["domain", "company_name"])
        if cfg["my_site"]:
            w.writerow([cfg["my_site"], "You"])
        names = cfg.get("company_names") or {}
        for host in cfg["competitors"]:
            w.writerow([host, names.get(host, "")])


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


def _ensure_noindex(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if _ROBOTS_RE.search(text):
        return
    m = _HEAD_OPEN.search(text)
    if not m:
        return
    path.write_text(text[:m.end()] + "\n" + _ROBOTS_META + text[m.end():], encoding="utf-8")


def _write_page(path: Path, text: str) -> None:
    assert_clean(text)
    path.write_text(text, encoding="utf-8")


def cmd_site(state: Path, out: Path, updated: str | None = None,
             stale_brief: bool = False) -> int:
    if not updated:
        updated = long_date(_dt.date.fromisoformat(clock.today_iso()))
    data = state / "data" / "output"
    cfg = load_saved(state) or {"title": DEFAULT_TITLE}
    title = cfg.get("title") or DEFAULT_TITLE
    my_site = cfg.get("my_site") or ""
    if out.exists():
        shutil.rmtree(out)
    (out / "briefs").mkdir(parents=True)
    rows: list[dict] = []
    has_scores = False
    audit_html = data / "audit" / "ai_readiness_audit.html"
    if audit_html.exists():
        payload = extract_json(audit_html.read_text(encoding="utf-8"), "DATA")
        rows = sort_rows(payload) if isinstance(payload, list) else []
        _write_page(out / "scores.html", render_scores(title, rows, my_site=my_site))
        has_scores = bool(rows)
    def _brief_date(path: Path) -> str:
        return path.stem.rsplit("_", 1)[-1]

    briefs = sorted(data.glob(f"watchdog_{LIST_NAME}_*.html"), key=_brief_date, reverse=True)
    has_brief = False
    published: list[Path] = []
    stale_run = False
    brief_label = ("This week's brief", "")
    for b in briefs:
        brief = extract_json(b.read_text(encoding="utf-8"), "PAYLOAD")
        if not isinstance(brief, dict):
            if not has_brief:
                stale_run = True
            continue
        dest = out / "briefs" / b.name
        archived_title = str(brief.get("cohort_label") or "").strip() or title
        _write_page(dest, render_brief(archived_title, brief, back="../index.html", my_site=my_site))
        published.append(b)
        if not has_brief:
            brief_label = brief_card_copy(brief.get("new_date") or "")
            # Newest brief is also the top-level this-week page.
            _write_page(
                out / "this-week.html",
                render_brief(
                    title,
                    brief,
                    back="index.html",
                    my_site=my_site,
                    stale_run_notice=stale_run,
                    stale_brief_notice=stale_brief,
                    brief_eyebrow=brief_label[0],
                ),
            )
            has_brief = True
    older = ""
    if len(published) > 1:
        items = "".join(
            f'<li><a href="briefs/{html.escape(b.name)}">{html.escape(date_label(b.stem.rsplit("_", 1)[-1]))}</a></li>'
            for b in published[1:]
        )
        older = f"<h2>Earlier weeks</h2><ul>{items}</ul>"
    page = render_index(
        title,
        updated,
        rows,
        has_brief,
        older,
        my_site=my_site,
        stale_run_notice=stale_run,
        stale_brief_notice=stale_brief and has_brief,
        brief_card=brief_label if has_brief else None,
    )
    _write_page(out / "index.html", page)
    for asset in ("theme.css", "theme.js"):
        shutil.copyfile(Path(__file__).parent / "pages_static" / asset, out / asset)
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"Site built in {out}: {int(has_scores) + int(has_brief)} report(s), {len(published)} brief(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Gambit no-code workflow helpers")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("settings")
    s.add_argument("--state", required=True, type=Path)
    t = sub.add_parser("site")
    t.add_argument("--state", required=True, type=Path)
    t.add_argument("--out", required=True, type=Path)
    t.add_argument("--updated", default=None)
    t.add_argument("--stale-brief", default="false")
    a = p.parse_args(argv)
    if a.cmd == "settings":
        return cmd_settings(a.state)
    return cmd_site(a.state, a.out, a.updated, stale_brief=(a.stale_brief == "true"))


if __name__ == "__main__":
    sys.exit(main())
