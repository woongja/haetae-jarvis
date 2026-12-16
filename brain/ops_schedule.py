#!/usr/bin/env python3
"""launchd agents for 자비스 housekeeping (stdlib only). Kept apart from schedule.py on purpose:
schedule.py install/uninstall iterate their own dict, so `haetae brief install` never touches these.

  ops_schedule.py install | uninstall | status

com.haetae.logrotate  daily 03:10 KST      -> python3 run_job.py ops logrotate
com.haetae.archive    1st of month 03:20   -> python3 run_job.py ops archive --apply
                                                (stays a dry run until tasks.folder() knows _archive)
com.haetae.backup     daily 04:00 KST      -> python3 run_job.py ops backup
                                                (after dream 03:30; also waits on memory_graph.lock)
com.haetae.watchdog   every hour           -> python3 run_job.py ops watchdog
                                                (also: one golden eval after a claude --version change)
com.haetae.eval       2nd of month 14:00   -> python3 run_job.py ops eval scheduled (harness P4,
                                                Haiku budget, skipped in 22-08 KST quiet hours)
All start the same /opt/homebrew/bin/python3 as the other jobs (it already reads ~/Desktop under
launchd), no .env, no audio, no network. Logs: ~/.openjarvis/brain/ops-launchd.log.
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
PY = "/opt/homebrew/bin/python3"
RUN_JOB = str(ROOT / "brain" / "run_job.py")
LOG = STATE_DIR / "ops-launchd.log"

AGENTS = {
    "com.haetae.logrotate": {"args": ["logrotate"], "schedule": {"StartCalendarInterval": {"Hour": 3, "Minute": 10}}},
    "com.haetae.archive": {"args": ["archive", "--apply"],
                             "schedule": {"StartCalendarInterval": {"Day": 1, "Hour": 3, "Minute": 20}}},
    "com.haetae.backup": {"args": ["backup"], "schedule": {"StartCalendarInterval": {"Hour": 4, "Minute": 0}}},
    "com.haetae.watchdog": {"args": ["watchdog"], "schedule": {"StartInterval": 3600}},
    # harness P4 golden evals: monthly, 2nd of the month 14:00 KST (daytime, after the 1st's archive)
    "com.haetae.eval": {"args": ["eval", "scheduled"],
                          "schedule": {"StartCalendarInterval": {"Day": 2, "Hour": 14, "Minute": 0}}},
}


def plist_path(label: str) -> Path:
    return AGENTS_DIR / f"{label}.plist"


def plist_dict(label: str) -> dict:
    a = AGENTS[label]
    return {
        "Label": label,
        "ProgramArguments": [PY, RUN_JOB, "ops", *a["args"]],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": False,
        **a["schedule"],
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "EnvironmentVariables": {"PATH": LAUNCH_PATH, "LANG": "en_US.UTF-8", "PYTHONUTF8": "1"},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
    }


def lc(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def loaded(label: str) -> bool:
    return lc("print", f"{DOMAIN}/{label}").returncode == 0


def install(labels=None) -> int:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    for label in labels or AGENTS:
        if loaded(label):
            lc("bootout", f"{DOMAIN}/{label}")
        with open(plist_path(label), "wb") as f:
            plistlib.dump(plist_dict(label), f)
        r = lc("bootstrap", DOMAIN, str(plist_path(label)))
        print(f"{label}: {'loaded' if r.returncode == 0 else 'FAILED ' + r.stderr.strip()}")
        if r.returncode:
            return 1
    return 0


def uninstall(labels=None) -> int:
    for label in labels or AGENTS:
        if loaded(label):
            lc("bootout", f"{DOMAIN}/{label}")
        plist_path(label).unlink(missing_ok=True)
        print(f"{label}: removed")
    return 0


def status() -> int:
    for label in AGENTS:
        r = lc("print", f"{DOMAIN}/{label}")
        keep = [l.strip() for l in r.stdout.splitlines()
                if any(k in l for k in ("state =", "runs =", "last exit code"))]
        print(label, "loaded" if r.returncode == 0 else "not loaded")
        for l in keep:
            print("  ", l)
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    fn = {"install": install, "uninstall": uninstall, "status": status}.get(cmd)
    if not fn:
        print(__doc__)
        sys.exit(2)
    sys.exit(fn())
