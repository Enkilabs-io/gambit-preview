"""Load a `.env` file into the environment without running it as shell code.

The plain-Python path used to `source` `.env`, which lets a backtick or
`$(...)` in a value run a command. This reader only splits KEY=VALUE lines:

- Blank lines and lines starting with `#` are skipped; `export KEY=...` is fine.
- 'single quotes': the value exactly as written (nothing is expanded).
- "double quotes": `\\"` and `\\\\` are unescaped and `$$` becomes `$` (as in
  Docker Compose); nothing else is expanded and no command ever runs.
- Unquoted: surrounding spaces and a trailing ` # comment` are dropped.

Docker Compose expands `$` in unquoted and double-quoted values, so a `$` there
reads differently under `docker compose` and `make run`. Single quotes read the
same in both, and a warning (line number only) is printed for any other `$`
or for a backslash, which the two read differently.

Variables already set in the environment win, so a value you export in your
shell (for example a password with a single quote in it) overrides the file.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _parse_value(raw: str) -> str | None:
    raw = raw.strip()
    if raw.startswith("'"):
        end = raw.find("'", 1)
        if end == -1 or raw[end + 1:].strip() and not raw[end + 1:].lstrip().startswith("#"):
            return None
        return raw[1:end]
    if raw.startswith('"'):
        out, i = [], 1
        while i < len(raw):
            c = raw[i]
            if c == "\\" and i + 1 < len(raw) and raw[i + 1] in '"\\':
                out.append(raw[i + 1])
                i += 2
                continue
            if c == "$" and raw[i + 1:i + 2] == "$":
                out.append("$")
                i += 2
                continue
            if c == '"':
                rest = raw[i + 1:].strip()
                if rest and not rest.startswith("#"):
                    return None
                return "".join(out)
            out.append(c)
            i += 1
        return None  # no closing quote
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def _dollar_differs(raw: str) -> bool:
    """True when a value holds something Docker Compose reads differently from
    this reader: any `$` or backslash in an unquoted value, a backslash in a
    single-quoted one (Compose may treat it as an escape, for example before the
    closing quote), or in a double-quoted one a lone `$` (not `$$`) or a
    backslash that is not `\\"` or `\\\\`. Plain single-quoted text, `$$` and
    those two escapes read the same in both."""
    raw = raw.strip()
    if raw.startswith("'"):
        end = raw.find("'", 1)
        return "\\" in raw[1:end if end != -1 else len(raw)]
    if raw.startswith('"'):
        i = 1
        while i < len(raw):
            c = raw[i]
            if c == "\\":
                if raw[i + 1:i + 2] in ('"', "\\"):
                    i += 2
                    continue
                return True
            if c == "$":
                if raw[i + 1:i + 2] == "$":
                    i += 2
                    continue
                return True
            if c == '"':
                return False
            i += 1
        return False
    value = re.split(r"\s+#", raw, maxsplit=1)[0]
    return "$" in value or "\\" in value


def dollar_lines(text: str) -> list[int]:
    """Numbers of lines whose value has a `$` Compose and Gambit would read
    differently (never the content: values may be secrets)."""
    found: list[int] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):].lstrip()
        key, sep, rest = s.partition("=")
        if sep and _KEY.fullmatch(key.strip()) and _dollar_differs(rest):
            found.append(n)
    return found


def parse_env_file(text: str) -> tuple[dict[str, str], list[int]]:
    """(values, numbers of lines that could not be read)."""
    values: dict[str, str] = {}
    bad: list[int] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("export "):
            s = s[len("export "):].lstrip()
        key, sep, rest = s.partition("=")
        key = key.strip()
        val = _parse_value(rest) if sep else None
        if not sep or not _KEY.fullmatch(key) or val is None:
            bad.append(n)
            continue
        values[key] = val
    return values, bad


def load_env_file(path: str | Path) -> int:
    """Set every variable from `path` that is not already set. Returns how
    many were set. Lines it cannot read are reported by number, never by
    content (they may hold secrets)."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    values, bad = parse_env_file(text)
    for n in bad:
        print(f"Warning: {p.name} line {n} is not KEY=VALUE (or has an unclosed quote); skipped")
    for n in dollar_lines(text):
        print(f"Warning: {p.name} line {n} has a $ or backslash that Docker Compose and Gambit "
              f"may read differently. Use single quotes for a $, and for a value with a "
              f"backslash set it in your shell or the environment: section instead.")
    n_set = 0
    for k, v in values.items():
        if k not in os.environ:
            os.environ[k] = v
            n_set += 1
    return n_set
