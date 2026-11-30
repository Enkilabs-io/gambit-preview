"""Today's date in the configured time zone (TZ), so file names, the digest
date and the schedule all agree even where the OS has no time zone data."""
from __future__ import annotations

import datetime as _dt
import os
import sys
import time as _time

_warned_tz = False

DEFAULT_TZ = "America/New_York"  # same default the scheduler uses


def today_iso() -> str:
    tz = (os.environ.get("TZ") or "").strip() or DEFAULT_TZ
    if tz:
        try:
            from zoneinfo import ZoneInfo
            return _dt.datetime.now(ZoneInfo(tz)).date().isoformat()
        except Exception:  # unknown zone name: fall back to the OS clock, loudly
            global _warned_tz
            if not _warned_tz:
                _warned_tz = True
                print(f"Warning: TZ={tz!r} is not a known time zone, so dates use this machine's clock.",
                      file=sys.stderr, flush=True)
    return _dt.date.today().isoformat()


def now_ts() -> float:
    """Now as epoch seconds (one place, so tests can move the clock)."""
    return _time.time()
