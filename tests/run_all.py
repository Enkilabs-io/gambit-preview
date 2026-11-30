#!/usr/bin/env python3
"""Run every tests/test_*.py as its own process. Exit non-zero on any failure."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
env = dict(os.environ, PYTHONPATH=str(ROOT / "gambit"))
# Settings loaded from .env (README: `--env-file .env`) must not leak into the
# tests, where they could flip assertions (private-network guard, schedule, TZ).
_DROP_PREFIXES = ("GAMBIT_", "SMTP_", "DIGEST_", "SLACK_")
for k in list(env):
    if k.startswith(_DROP_PREFIXES) or k in ("RUN_ON_START", "TZ", "PUID", "PGID"):
        env.pop(k, None)
env["PYTHONPATH"] = str(ROOT / "gambit")
failed = []
for test in sorted((ROOT / "tests").glob("test_*.py")):
    print(f"== {test.name}", flush=True)
    if subprocess.run([sys.executable, str(test)], env=env, cwd=ROOT).returncode != 0:
        failed.append(test.name)
print("FAILED: " + ", ".join(failed) if failed else "All suites passed.")
sys.exit(1 if failed else 0)
