#!/usr/bin/env python3
"""launchd agents for 자비스 Google data (stdlib only, no secrets in the plists).

  schedule.py install     write + bootstrap both agents
  schedule.py uninstall   bootout + remove both
  schedule.py status      launchctl print summary
  schedule.py install-dream | uninstall-dream   only the nightly memory job (leaves the others alone)
  schedule.py install-watch | uninstall-watch   only the Watchlist job

com.haetae.briefwake  KeepAlive unlock watcher (brain/wake.py): briefs on the first unlock 05:00-13:00 KST
                     each day -> python3 run_job.py briefwake (no .env; it starts `run_job.py brief --now`
                     as a child, and run_job loads .env for that child only)
com.haetae.brief   retired 2026-12-05 (was 07:00/07:30 calendar triggers); old plist backup in
                     brain/config/launchd-backup/. install/uninstall never recreate it. `haetae brief --now` still works.
com.haetae.dream   StartCalendarInterval 03:30 -> python3 run_job.py dream (memory_graph.py dream: nightly
                     graph-memory consolidation, non-destructive, `memory_graph.py revert <run-id>`; no .env, no audio)
com.haetae.gfetch  StartInterval 1800 -> python3 run_job.py google-fetch --log ... (no .env, no audio)
com.haetae.watch   StartInterval 900 -> python3 run_job.py watch run (Watchlist W1, notify-only, local qwen3:8b,
                     needs ~/.openjarvis/brain/watch.enabled; install-watch | uninstall-watch)
The plists start python3, not bin/haetae: launchd's /bin/bash is blocked from ~/Desktop by macOS TCC.

Local time is Asia/Seoul (verified by `date +%Z` = KST); launchd calendar intervals use local time.
If the Mac is asleep at 07:00 launchd runs the job once on wake. Logs: ~/.openjarvis/brain/.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path.home() / ".openjarvis" / "brain"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LAUNCH_PATH = f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
DOMAIN = f"gui/{os.getuid()}"

PY = "/opt/homebrew/bin/python3"  # stable link; same interpreter the brain daemon uses (has Desktop access)
RUN_JOB = str(ROOT / "brain" / "run_job.py")

AGENTS = {
    "com.haetae.briefwake": {
        "args": [PY, RUN_JOB, "briefwake"],
        "schedule": {"KeepAlive": True, "ThrottleInterval": 30},
        "log": STATE_DIR / "briefwake.log",
        "run_at_load": True,
    },
    "com.haetae.dream": {
        "args": [PY, RUN_JOB, "dream"],
        "schedule": {"StartCalendarInterval": {"Hour": 3, "Minute": 30}},
        "log": STATE_DIR / "dream.log",
    },
    "com.haetae.gfetch": {
        "args": [PY, RUN_JOB, "google-fetch", "--log", str(STATE_DIR / "gfetch.jsonl")],
        "schedule": {"StartInterval": 1800},
        "log": STATE_DIR / "gfetch.err",
    },
    "com.haetae.watch": {
        "args": [PY, RUN_JOB, "watch", "run"],
        "schedule": {"StartInterval": 900},
        "log": STATE_DIR / "watch.err",
    },
}


def plist_path(label: str) -> Path:
    return AGENTS_DIR / f"{label}.plist"


def lc(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def loaded(label: str) -> bool:
    return lc("print", f"{DOMAIN}/{label}").returncode == 0


def write(label: str) -> None:
    a = AGENTS[label]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    plist = {
        "Label": label,
        "ProgramArguments": a["args"],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": a.get("run_at_load", False),
        **a["schedule"],
        "StandardOutPath": str(a["log"]),
        "StandardErrorPath": str(a["log"]),
        "EnvironmentVariables": {"PATH": LAUNCH_PATH, "LANG": "en_US.UTF-8", "PYTHONUTF8": "1"},
        "ProcessType": "Background",
    }
    with open(plist_path(label), "wb") as f:
        plistlib.dump(plist, f)


def install(labels=None) -> int:
    for label in labels or AGENTS:
        if loaded(label):
            lc("bootout", f"{DOMAIN}/{label}")
        write(label)
        r = lc("bootstrap", DOMAIN, str(plist_path(label)))
        print(f"{label}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
        if r.returncode:
            return 1
    return 0


def uninstall(labels=None) -> int:
    for label in labels or [*AGENTS, "com.haetae.brief"]:
        if loaded(label):
            lc("bootout", f"{DOMAIN}/{label}")
        plist_path(label).unlink(missing_ok=True)
        print(f"{label}: removed")
    return 0


def status() -> int:
    for label in AGENTS:
        r = lc("print", f"{DOMAIN}/{label}")
        keep = [l.strip() for l in r.stdout.splitlines()
                if any(k in l for k in ("state =", "runs =", "last exit code", "Hour", "Minute", "interval", "program =", "pid ="))]
        print(label, "loaded" if r.returncode == 0 else "not loaded")
        for l in keep:
            print("  ", l)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"install": install, "uninstall": uninstall, "status": status,
          "install-dream": lambda: install(["com.haetae.dream"]),
          "uninstall-dream": lambda: uninstall(["com.haetae.dream"]),
          "install-watch": lambda: install(["com.haetae.watch"]),
          "uninstall-watch": lambda: uninstall(["com.haetae.watch"])}.get(cmd)
    if not fn:
        print(__doc__)
        sys.exit(2)
    sys.exit(fn())
