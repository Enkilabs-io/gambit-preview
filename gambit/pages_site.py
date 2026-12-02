"""Mobile-first GitHub Pages reports for the no-code path.

The audit and briefing HTML dashboards stay as the CLI reports. The Pages
site (index, scores, this-week) uses this lighter layout so it reads clearly
on a phone.
"""
from __future__ import annotations

import datetime as _dt
import html
import re
from json import JSONDecoder
from typing import Any
from urllib.parse import urlparse

import clock

GITHUB = "https://github.com/Enkilabs-io/gambit"
_DASHES = ("\u2014", "\u2013")
_ROBOTS = '<meta name="robots" content="noindex">'

# Tiers used by the audit report. Colors stay calm and high-contrast on cream.
_TIER = {
    "Best-in-Class": "tier-best",
    "AI-Ready": "tier-ready",
    "Needs Work": "tier-work",
    "Critical Gap": "tier-gap",
}

CSS = """
:root{
  --bg:#F4EDDE;
  --card:#FFFCF6;
  --ink:#1C1914;
  --muted:#6B6459;
  --line:#E3D8C4;
  --navy:#1E2F6F;--navy-soft:#E7ECF8;
  --best-bg:#E6F3EB;--best-ink:#0F5B38;
  --ready-bg:#E7ECF8;--ready-ink:#1E2F6F;
  --work-bg:#F7EED8;--work-ink:#7A4E0E;
  --gap-bg:#F8E6E6;--gap-ink:#8B1E22;
  --track:#E8DFD0;--info-bg:#EDE7DA;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);
  font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:720px;margin:0 auto;padding:28px 20px 72px}
.eyebrow{margin:0 0 8px;color:var(--navy);font-size:12px;font-weight:600;
  letter-spacing:.08em;text-transform:uppercase}
h1{margin:0 0 8px;font-size:28px;line-height:1.18;letter-spacing:-.03em;text-wrap:balance}
.sub{margin:0 0 28px;color:var(--muted);font-size:15px}
a{color:var(--navy)}
a.back{display:inline-block;margin:0 0 18px;color:var(--muted);text-decoration:none;font-size:14px}
a.back:hover{color:var(--navy)}
.card{display:block;background:var(--card);border:1px solid var(--line);border-radius:16px;
  padding:16px 18px;margin:0 0 12px;text-decoration:none;color:inherit}
a.card:hover{border-color:var(--navy)}
.card h2,.card b.ttl{display:block;margin:0 0 4px;font-size:17px;font-weight:600}
.card p,.card span.desc{margin:0;color:var(--muted);font-size:14px}
.row{display:flex;align-items:flex-start;gap:14px}
.row .main{flex:1;min-width:0}
.name{margin:0;font-size:17px;font-weight:600;line-height:1.25}
.domain{margin:2px 0 0;color:var(--muted);font-size:13px;word-break:break-word}
.score{flex:0 0 auto;text-align:right}
.score b{display:block;font-size:28px;line-height:1;letter-spacing:-.04em;font-variant-numeric:tabular-nums}
.score b small{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0}
.bar{height:6px;margin:10px 0 0;background:var(--track);border-radius:99px;overflow:hidden}
.bar>i{display:block;height:100%;border-radius:99px;background:currentColor}
.chip{display:inline-block;margin-top:8px;padding:3px 8px;border-radius:99px;
  font-size:11px;font-weight:600;letter-spacing:.02em;vertical-align:middle}
.name .chip{margin:0 0 0 6px;background:var(--navy-soft);color:var(--navy)}
.tier-best{color:var(--best-ink)}.tier-best .chip{background:var(--best-bg);color:var(--best-ink)}
.tier-ready{color:var(--ready-ink)}.tier-ready .chip{background:var(--ready-bg);color:var(--ready-ink)}
.tier-work{color:var(--work-ink)}.tier-work .chip{background:var(--work-bg);color:var(--work-ink)}
.tier-gap{color:var(--gap-ink)}.tier-gap .chip{background:var(--gap-bg);color:var(--gap-ink)}
.score .chip.incomplete{background:var(--work-bg);color:var(--work-ink)}
.find{margin:8px 0 0;color:var(--muted);font-size:13px}
details.more{margin-top:10px}
details.more>summary{cursor:pointer;font-size:13px;font-weight:600;color:var(--navy)}
ul.finds{margin:8px 0 0;padding:0 0 0 1.15em}
ul.finds li{margin:0 0 6px;color:var(--muted);font-size:13px;line-height:1.45}
.tag{font-size:11px;font-weight:600;letter-spacing:.02em;color:var(--ink)}
.summary{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:0 0 20px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 16px}
.stat b{display:block;font-size:26px;letter-spacing:-.03em;font-variant-numeric:tabular-nums}
.stat span{color:var(--muted);font-size:13px}
details.card{padding:0}
details.card>summary{list-style:none;padding:16px 18px;cursor:pointer}
details.card>summary::-webkit-details-marker{display:none}
details.card .extra{padding:0 18px 16px;border-top:1px solid var(--line)}
details.card .extra ul{margin:10px 0 0;padding-left:18px}
.event .flag{margin-top:8px}
.chip.sev-major{background:var(--gap-bg);color:var(--gap-ink)}
.chip.sev-notable{background:var(--work-bg);color:var(--work-ink)}
.chip.sev-info{background:var(--info-bg);color:var(--muted)}
.notice{background:var(--work-bg);border:1px solid var(--line);border-radius:16px;
  padding:14px 16px;margin:0 0 20px;color:var(--work-ink);font-size:14px;line-height:1.45}
p.more{margin:4px 0 20px;font-size:14px}
p.more a{font-weight:600}
footer{margin-top:36px;color:var(--muted);font-size:13px}
footer a{color:inherit}
@media (min-width:600px){
  h1{font-size:36px}
  .wrap{padding:40px 24px 80px}
  .summary{grid-template-columns:repeat(4,1fr)}
}
"""


_DARK_VARS = (
    "--bg:#0A0D12;--card:#10151D;--ink:#E8EDF5;--muted:#9AA5B5;--line:#242E3F;"
    "--navy:#6CC8F5;--navy-soft:#16293A;--track:#252E3D;--info-bg:#1E2735;"
    "--best-bg:#10301F;--best-ink:#4EE08F;--ready-bg:#15283D;--ready-ink:#7CC4FF;"
    "--work-bg:#33260F;--work-ink:#FFB65C;--gap-bg:#3A1519;--gap-ink:#FF8A94;"
    "color-scheme:dark;"
)

# Light is the base palette above. Dark applies on the viewer's choice
# (data-theme, set by theme.js) or on the device setting when no choice is
# saved, which also covers JavaScript off. Inline, so the first paint is right.
CSS += (
    ":root{color-scheme:light}\n"
    ":root[data-theme=\"dark\"]{" + _DARK_VARS + "}\n"
    "@media (prefers-color-scheme:dark){:root:not([data-theme=\"light\"]){" + _DARK_VARS + "}}\n"
    ".topbar{display:none}\nhtml.js-ready .topbar{display:flex}\n"
)


_PRIVATE_NET_SETTING = "GAMBIT_ALLOW_PRIVATE_NETWORKS"


def _plain(text: Any) -> str:
    """Visible text with typographic dashes folded to ASCII hyphen."""
    s = str(text if text is not None else "").replace("—", "-").replace("–", "-")
    if _PRIVATE_NET_SETTING in s:
        s = s.replace(_PRIVATE_NET_SETTING, "")
    return s


def _esc(text: Any) -> str:
    return html.escape(_plain(text), quote=True)


def _safe_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback
_REFUSAL_PAGES = (
    "Refused: the site or a redirect resolves to a private or reserved address."
)
_GENERIC_CHECK = "This site could not be fully checked."
_KNOWN_ERRORS = frozenset({
    "Unreachable (timeout or DNS)",
    "HTTPS request failed (not retried over HTTP)",
    "did not respond.",
})
_TEMP_HTTP = re.compile(r"^Temporary error \(HTTP \d+\)$")
_EXCEPTION_LEAD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception):")


def _pages_safe_error(message: str) -> str:
    """Map audit errors for published Pages copy (no env var names)."""
    text = (message or "").strip()
    if not text:
        return ""
    if _PRIVATE_NET_SETTING in text:
        if text.startswith("Refused:"):
            return _REFUSAL_PAGES
        before = text.split(_PRIVATE_NET_SETTING, 1)[0].rstrip(" ,.")
        return before or _REFUSAL_PAGES
    if text.startswith("Refused:"):
        return _REFUSAL_PAGES
    if text in _KNOWN_ERRORS or _TEMP_HTTP.match(text):
        return text
    if _EXCEPTION_LEAD.match(text):
        return _GENERIC_CHECK
    return _GENERIC_CHECK


def _has_dash(text: str) -> bool:
    return any(d in text for d in _DASHES)


def footer() -> str:
    return (f'<footer>Made with <a href="{GITHUB}">Gambit</a>, '
            "free and MIT licensed.</footer>")


def extract_json(text: str, const_name: str) -> Any | None:
    """Read a `const NAME = ...` JSON value out of a generated report."""
    m = re.search(rf"const\s+{re.escape(const_name)}\s*=\s*", text)
    if not m:
        return None
    try:
        obj, _ = JSONDecoder().raw_decode(text[m.end():])
    except ValueError:
        return None
    return obj


def _host(domain: str | None) -> str:
    return (domain or "").strip().lower()


def is_you(domain: str | None, my_site: str | None = "") -> bool:
    """True when this row is the user's own site, matched by domain."""
    host = _host(domain)
    mine = _host(my_site)
    return bool(host and mine and host == mine)


def display_name(domain: str, company_name: str | None = "",
                 my_site: str | None = "") -> str:
    name = (company_name or "").strip()
    # "You" in the watchlist is a role marker for the owned site, not a name.
    if is_you(domain, my_site) and (not name or name.lower() == "you"):
        name = ""
    if name:
        return name
    label = (domain or "").split(".")[0].replace("-", " ").strip()
    return label.title() if label else (domain or "Site")


def tier_class(priority: str) -> str:
    return _TIER.get(priority or "", "tier-work")


_PAGES_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'"
)


_TOGGLE = (
    '<div class="topbar"><div class="theme-toggle" role="group" aria-label="Color theme">'
    '<button type="button" class="theme-btn" data-theme-choice="light" aria-pressed="false">Light</button>'
    '<button type="button" class="theme-btn" data-theme-choice="dark" aria-pressed="false">Dark</button>'
    "</div></div>"
)


def _shell(title: str, body: str, prefix: str = "") -> str:
    # theme.js is a plain (not async, not deferred) script in <head>, before
    # <body> exists. The browser holds the first paint until it has run, so the
    # saved Light / Dark choice is on <html> before anything is drawn.
    title_t = _esc(title)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{_PAGES_CSP}">
<meta name="viewport" content="width=device-width, initial-scale=1">
{_ROBOTS}
<meta name="theme-color" content="#F4EDDE">
<title>{title_t} · Gambit</title>
<style>{CSS}</style>
<link rel="stylesheet" href="{prefix}theme.css">
<script src="{prefix}theme.js"></script>
</head><body>
<div class="wrap">
{_TOGGLE}
{body}
{footer()}
</div>
</body></html>
"""


_WEEK_BRIEF_TITLE = "This week's brief"
_WEEK_BRIEF_DESC = (
    "What changed since last week. The first week saves a starting point."
)
_LATEST_BRIEF_DESC = "The most recent weekly brief Gambit could build."


def _parse_iso_date(raw: str) -> _dt.date | None:
    s = raw.strip() if isinstance(raw, str) else ""
    if not s:
        return None
    try:
        return _dt.date.fromisoformat(s)
    except ValueError:
        return None


def long_date(d: _dt.date) -> str:
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def date_label(raw: str) -> str:
    """Long form like November 30, 2026 when raw is an ISO date, else raw."""
    d = _parse_iso_date(raw)
    return long_date(d) if d else str(raw)


def _iso_week(d: _dt.date) -> tuple[int, int]:
    y, w, _ = d.isocalendar()
    return y, w


def brief_card_copy(new_date: str, today: str | None = None) -> tuple[str, str]:
    """Index card title and description from the brief's new_date vs today."""
    today_d = _parse_iso_date(today if today is not None else clock.today_iso())
    brief_d = _parse_iso_date(new_date)
    if today_d is None or brief_d is None or _iso_week(today_d) == _iso_week(brief_d):
        return _WEEK_BRIEF_TITLE, _WEEK_BRIEF_DESC
    title = f"Latest brief (dated {long_date(brief_d)})"
    return title, _LATEST_BRIEF_DESC


def render_index(title: str, updated: str, rows: list[dict],
                 has_brief: bool, older: str = "",
                 my_site: str = "", stale_run_notice: bool = False,
                 stale_brief_notice: bool = False,
                 brief_card: tuple[str, str] | None = None) -> str:
    cards = []
    if rows:
        items = "\n".join(_site_card(r, compact=True, my_site=my_site) for r in rows)
        cards.append(f'<div class="board">{items}</div>')
        cards.append(
            '<p class="more"><a href="scores.html">See every finding and fix</a></p>'
        )
    if has_brief:
        brief_ttl, brief_desc = brief_card or (_WEEK_BRIEF_TITLE, _WEEK_BRIEF_DESC)
        cards.append(
            f'<a class="card" href="this-week.html"><b class="ttl">{_esc(brief_ttl)}</b>'
            f'<span class="desc">{_esc(brief_desc)}</span></a>'
        )
    if not cards:
        cards.append("<p>No report yet. The first run may still be going.</p>")
    scan_notice = ""
    if stale_run_notice:
        stale_text = _STALE_RUN_NOTICE if has_brief else _STALE_BRIEF_UNREAD_NOTICE
        scan_notice = f'<p class="notice">{_esc(stale_text)}</p>'
    if stale_brief_notice and has_brief:
        scan_notice += f'<p class="notice">{_esc(_SCAN_DID_NOT_FINISH)}</p>'
    body = (
        f'<p class="eyebrow">Gambit</p>'
        f"<h1>{_esc(title)}</h1>"
        f'<p class="sub">Updated {_esc(updated)}. Gambit checks these sites again every Monday.</p>'
        f"{scan_notice}"
        + "\n".join(cards)
        + older
    )
    return _shell(title, body)


def render_scores(title: str, rows: list[dict], my_site: str = "") -> str:
    scored = [r for r in rows if not is_failed(r)]
    n = len(scored)
    if n:
        avg = str(round(sum(_score_int(r) for r in scored) / n))
    else:
        avg = "n/a"
    board = "\n".join(_site_card(r, compact=False, my_site=my_site) for r in rows) or (
        '<div class="card"><p>No scores yet. The first run may still be going.</p></div>'
    )
    body = (
        f'<a class="back" href="index.html">Back to overview</a>'
        f'<p class="eyebrow">Scores now</p>'
        f"<h1>{_esc(title)}</h1>"
        f'<p class="sub">How ready each site is for AI assistants, out of 100.</p>'
        f'<div class="summary">'
        f'<div class="stat"><b>{avg}</b><span>Average score</span></div>'
        f'<div class="stat"><b>{n}</b><span>Sites scored</span></div>'
        f"</div>"
        f'<div class="board">{board}</div>'
    )
    return _shell(title, body)


_STALE_RUN_NOTICE = (
    "The latest run did not produce a usable brief. This page shows the last good week."
)

_STALE_BRIEF_UNREAD_NOTICE = (
    "The latest weekly brief could not be read, so it is not shown."
)

_SCAN_DID_NOT_FINISH = (
    "The latest weekly scan did not finish, so this is the most recent brief."
)

def render_brief(title: str, payload: dict, back: str = "index.html",
                 my_site: str = "", stale_run_notice: bool = False,
                 stale_brief_notice: bool = False,
                 brief_eyebrow: str = _WEEK_BRIEF_TITLE) -> str:
    events = list(payload.get("events") or [])
    totals = payload.get("totals") or {}
    tracked_raw = totals.get("watchlist") or totals.get("scanned") or len(events)
    tracked = _safe_int(tracked_raw, len(events))
    new_date = payload.get("new_date") or ""
    old_date = payload.get("old_date") or ""
    new_label = date_label(new_date)
    old_label = date_label(old_date)
    if old_date and old_date != "baseline" and new_date:
        if old_date == new_date:
            when = f"Compared again on {new_label}. "
        else:
            when = f"{old_label} to {new_label}. "
    elif new_date:
        when = f"{new_label} baseline. "
    else:
        when = ""
    blocks = []
    items = "\n".join(_event_card(ev, my_site=my_site) for ev in events)
    if items:
        blocks.append(items)
    change_html = _page_changes(payload.get("page_changes") or [], my_site=my_site)
    if change_html:
        blocks.append(change_html)
    mover_html = _movers(payload.get("movers") or [], my_site=my_site)
    if mover_html:
        blocks.append(mover_html)
    cover_html = _coverage(payload.get("unreachable_domains") or [], payload.get("gaps") or [], my_site=my_site)
    if cover_html:
        blocks.append(cover_html)
    if not blocks:
        if old_date and old_date != "baseline":
            empty = '<div class="card"><p>No changes were detected this week.</p></div>'
        else:
            empty = '<div class="card"><p>No events this week. The first scan saves a starting point.</p></div>'
        blocks.append(empty)
    board = "\n".join(blocks)
    notice = ""
    if stale_run_notice:
        notice = f'<p class="notice">{_esc(_STALE_RUN_NOTICE)}</p>'
    if stale_brief_notice:
        notice += f'<p class="notice">{_esc(_SCAN_DID_NOT_FINISH)}</p>'
    body = (
        f'<a class="back" href="{_esc(back)}">Back to overview</a>'
        f"{notice}"
        f'<p class="eyebrow">{_esc(brief_eyebrow)}</p>'
        f"<h1>{_esc(title)}</h1>"
        f'<p class="sub">{_esc(when)}What changed, and how each site scored.</p>'
        f'<div class="summary">'
        f'<div class="stat"><b>{int(tracked)}</b><span>Sites tracked</span></div>'
        f'<div class="stat"><b>{len(events)}</b><span>Events this cycle</span></div>'
        f"</div>"
        f'<div class="board">{board}</div>'
    )
    return _shell(title, body, prefix="../" if back.startswith("../") else "")


def _score_int(row: dict) -> int:
    """Parsed readiness score for a row that is not failed."""
    return _safe_int(row.get("ai_readiness_score") or 0, 0)


def is_failed(row: dict) -> bool:
    """True when the audit failed or the score is not a usable integer."""
    if (row.get("error") or "").strip():
        return True
    raw = row.get("ai_readiness_score")
    if raw is None:
        return False
    try:
        int(raw)
        return False
    except (TypeError, ValueError):
        return True


def _unfinished_checks(row: dict) -> list[str]:
    return [str(item) for item in (row.get("failed_checks") or []) if item]


def _fixes(row: dict, compact: bool) -> str:
    """List every finding and recommended action on the scores page."""
    findings = [str(item) for item in (row.get("findings") or []) if item]
    raw_actions = row.get("recommended_actions") or []
    checks = _unfinished_checks(row)
    if compact:
        if not findings:
            return ""
        return f'<p class="find">{_esc(findings[0])}</p>'
    parts: list[str] = []
    if findings:
        items = "".join(f"<li>{_esc(item)}</li>" for item in findings)
        parts.append(f'<ul class="finds">{items}</ul>')
    action_items = []
    for action in raw_actions:
        if isinstance(action, dict):
            fix = action.get("fix") or ""
            meta = " ".join(part for part in (action.get("category") or "", action.get("impact") or "") if part)
            if not fix:
                continue
            if meta:
                action_items.append(
                    f'<li><span class="tag">{_esc(meta)}</span> {_esc(fix)}</li>'
                )
            else:
                action_items.append(f"<li>{_esc(fix)}</li>")
        elif action:
            action_items.append(f"<li>{_esc(action)}</li>")
    if action_items:
        parts.append('<p class="find">Recommended fixes</p>'
                     f'<ul class="finds">{"".join(action_items)}</ul>')
    if checks:
        finished = (
            "These checks did not finish: " + ", ".join(checks)
            + ". Affected results may be incomplete."
        )
        parts.append(f'<p class="find">{_esc(finished)}</p>')
    if not parts:
        return ""
    body = "".join(parts)
    return f'<details class="more"><summary>What to fix</summary>{body}</details>'


def _site_card(row: dict, compact: bool, my_site: str = "") -> str:
    domain = row.get("domain") or ""
    name = display_name(domain, row.get("company_name"), my_site)
    href = f"https://{domain}" if domain else ""
    name_html = _esc(name)
    if href:
        name_html = f'<a href="{_esc(href)}" rel="noopener">{name_html}</a>'
    if is_you(domain, my_site):
        name_html += ' <span class="chip you">You</span>'
    if is_failed(row):
        why = _pages_safe_error(
            row.get("error") or "This site did not respond, so there is no score this week."
        )
        return (
            f'<article class="card">'
            f'<div class="row"><div class="main">'
            f'<p class="name">{name_html}</p>'
            f'<p class="domain">{_esc(domain)}</p>'
            f'<p class="find">{_esc(why)}</p></div>'
            f'<div class="score"><b>n/a</b>'
            f'<span class="chip">Unavailable</span></div></div></article>'
        )
    score = _score_int(row)
    priority = row.get("priority") or ""
    klass = tier_class(priority)
    extra = _fixes(row, compact)
    incomplete = ""
    if _unfinished_checks(row):
        incomplete = '<span class="chip incomplete">Incomplete check</span>'
    return (
        f'<article class="card {klass}">'
        f'<div class="row"><div class="main">'
        f'<p class="name">{name_html}</p>'
        f'<p class="domain">{_esc(domain)}</p>'
        f'<div class="bar"><i style="width:{max(0, min(score, 100))}%"></i></div>'
        f'{extra}</div>'
        f'<div class="score"><b>{score}<small>/100</small></b>'
        f'<span class="chip">{_esc(priority)}</span>{incomplete}</div></div></article>'
    )


_EVENT_SEV = frozenset({"major", "notable", "info"})


def _event_severity(ev: dict) -> str:
    sev = str(ev.get("severity") or "info").lower()
    return sev if sev in _EVENT_SEV else "info"


def _name_line_html(name: str, domain: str, my_site: str = "") -> str:
    name_html = _esc(name)
    if domain:
        name_html = f'<a href="https://{_esc(domain)}" rel="noopener">{name_html}</a>'
    if is_you(domain, my_site):
        name_html += ' <span class="chip you">You</span>'
    return name_html


def _event_card(ev: dict, my_site: str = "") -> str:
    domain = ev.get("domain") or ""
    name = display_name(domain, ev.get("company_name"), my_site)
    score = ev.get("score")
    priority = ev.get("priority") or ""
    label = ev.get("label") or ev.get("type") or "Update"
    summary = ev.get("summary") or ""
    sev = _event_severity(ev)
    klass = tier_class(priority)
    score_html = ""
    if score is not None and str(score) != "":
        try:
            n = int(score)
            score_html = (f'<div class="score"><b>{n}<small>/100</small></b>'
                          f'<span class="chip">{_esc(priority)}</span></div>')
        except (TypeError, ValueError):
            score_html = ""
    name_html = _name_line_html(name, domain, my_site)
    sev_html = f'<p class="flag"><span class="chip sev-{sev}">{_esc(sev)}</span></p>'
    return (
        f'<article class="card event {klass}">'
        f'<div class="row"><div class="main">'
        f'<p class="name">{name_html}</p>'
        f'<p class="domain">{_esc(domain)}</p>'
        f'{sev_html}'
        f'<p class="find">{_esc(label)}. {_esc(summary)}</p>'
        f'</div>{score_html}</div></article>'
    )




def _movers(rows: list[dict], my_site: str = "") -> str:
    if not rows:
        return ""
    cards = []
    for m in rows:
        domain = m.get("domain") or ""
        name = display_name(domain, m.get("company_name"), my_site)
        start = m.get("from")
        end = m.get("to")
        delta = m.get("delta")
        try:
            delta_n = int(delta)
            sign = "+" if delta_n > 0 else ""
            delta_txt = f"{sign}{delta_n}"
        except (TypeError, ValueError):
            delta_txt = _plain(delta)
        cards.append(
            f'<article class="card"><p class="name">{_name_line_html(name, domain, my_site)}</p>'
            f'<p class="domain">{_esc(domain)}</p>'
            f'<p class="find">Score {_esc(start)} to {_esc(end)} ({_esc(delta_txt)}).</p></article>'
        )
    return "<h2>Score movement</h2>\n" + "\n".join(cards)


def _http_page_href(url: str) -> str | None:
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    scheme = (urlparse(cleaned).scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    return cleaned


def _page_changes(rows: list[dict], my_site: str = "") -> str:
    changed = []
    for rec in rows:
        if not rec.get("has_changes"):
            continue
        pages = [p for p in (rec.get("pages") or []) if p.get("status") == "changed" and p.get("changes")]
        if not pages:
            continue
        domain = rec.get("domain") or ""
        name = display_name(domain, rec.get("company_name"), my_site)
        bits = []
        for page in pages:
            url = page.get("url") or ""
            label = {"owned": "Your site", "pinned": "Monitored page", "watchlist": "Homepage"}.get(
                page.get("page_type") or "", page.get("page_type") or "page")
            if url:
                href = _http_page_href(url)
                if href:
                    bits.append(
                        f'<p class="find"><a href="{_esc(href)}" rel="noopener">{_esc(url)}</a> ({_esc(label)})</p>'
                    )
                else:
                    bits.append(f'<p class="find">{_esc(url)} ({_esc(label)})</p>')
            else:
                bits.append(f'<p class="find">{_esc(label)}</p>')
            details = []
            for ch in page.get("changes") or []:
                field = ch.get("field") or "change"
                if "old" in ch or "new" in ch:
                    details.append(
                        f'<li>{_esc(field)}: {_esc(ch.get("old", ""))} to {_esc(ch.get("new", ""))}</li>'
                    )
                    continue
                for item in ch.get("added") or []:
                    details.append(f'<li>{_esc(field)}: added {_esc(item)}</li>')
                for item in ch.get("removed") or []:
                    details.append(f'<li>{_esc(field)}: removed {_esc(item)}</li>')
            if details:
                bits.append(f'<ul>{"".join(details)}</ul>')
        changed.append(
            f'<article class="card"><p class="name">{_esc(name)}</p>'
            f'<p class="domain">{_esc(domain)}</p>'
            + "".join(bits) + "</article>"
        )
    if not changed:
        return ""
    return '<h2>Cited page changes</h2>\n' + "\n".join(changed)


def _coverage(missed: list, gaps: list, my_site: str = "") -> str:
    items = []
    for domain in missed:
        if isinstance(domain, dict):
            host = domain.get("domain") or ""
            label = display_name(host, domain.get("company_name"), my_site)
            why = _pages_safe_error(domain.get("error") or "did not respond.")
            items.append(f'<li>{_esc(label)} ({_esc(host)}): {_esc(why)}</li>')
        else:
            items.append(f'<li>{_esc(domain)} did not respond.</li>')
    for gap in gaps:
        if isinstance(gap, dict):
            items.append(f'<li>{_esc(gap.get("domain") or gap.get("message") or gap)}</li>')
        else:
            items.append(f'<li>{_esc(gap)}</li>')
    if not items:
        return ""
    return '<h2>Scan coverage</h2>\n<div class="card"><p>These sites could not be fully checked.</p><ul>' + "".join(items) + "</ul></div>"


def sort_rows(rows: list[dict]) -> list[dict]:
    return sorted(
        rows,
        key=lambda r: (
            is_failed(r),
            -(_score_int(r) if not is_failed(r) else 0),
            (r.get("domain") or ""),
        ),
    )


def assert_clean(text: str) -> None:
    """Invariants for every published Pages file."""
    if _has_dash(text):
        raise ValueError("published page contains an em or en dash")
    if "GAMBIT_ALLOW_PRIVATE_NETWORKS" in text:
        raise ValueError("published page mentions a private-network setting")
