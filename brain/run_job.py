#!/usr/bin/env python3
"""launchd entry point (stdlib only): python3 run_job.py brief|google-fetch|phone [args...]

Why not bin/haetae from the plist: launchd starts /bin/bash, which macOS privacy (TCC) blocks
from reading ~/Desktop ("Operation not permitted", exit 126). The Homebrew python3 that already
runs the brain daemon can, so the plist starts python3 and this script execs `uv run` itself.
Loads ../.env only for `brief` and `phone` (ElevenLabs key, MY_PHONE_NUMBER); the plist holds no secrets.
`phone` execs the openjarvis venv interpreter directly (no `uv run` in between), so this same PID
becomes that python and macOS privacy (Accessibility, Microphone) sees one stable binary:
the realpath of openjarvis/.venv/bin/python, which `haetae phone doctor` prints.
`briefwake` (unlock watcher, stdlib only) execs the same python3 on wake.py with no .env; wake.py
starts `run_job.py brief --now` as a child when it decides to brief.
`dream` (nightly graph-memory consolidation, stdlib only) execs the same python3 on
`memory_graph.py dream` with no .env.
`ops` (logrotate | archive | backup | watchdog, stdlib only) execs the same python3 on ops.py with no .env.
`watch` (Watchlist W1, stdlib only) execs the same python3 on watch.py with no .env.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = {"brief": "brief.py", "google-fetch": "google_fetch.py", "phone": "phone.py", "briefwake": "wake.py",
           "dream": "memory_graph.py", "ops": "ops.py", "watch": "watch.py"}


def load_env(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key.isidentifier():
            os.environ[key] = val


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in SCRIPTS:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    if cmd in ("brief", "phone"):
        load_env(ROOT / ".env")
    os.chdir(ROOT / "openjarvis")
    if cmd in ("briefwake", "dream", "ops", "watch"):  # stdlib only: same python3, no .env, no uv
        py = sys.executable
        extra = ["dream"] if cmd == "dream" else []
        os.execv(py, [py, str(ROOT / "brain" / SCRIPTS[cmd]), *extra, *sys.argv[2:]])
    if cmd == "phone":
        venv = ROOT / "openjarvis" / ".venv"
        os.environ["VIRTUAL_ENV"] = str(venv)
        py = str(venv / "bin" / "python")
        # own Python copy (its own TCC entry for Accessibility/Microphone/Desktop), packages from the
        # openjarvis venv via a .pth; set by the plist (PHONE_PY), never a symlink to a shared interpreter
        own = os.environ.get("PHONE_PY", "")
        if own and os.path.isfile(own) and not os.path.islink(own):
            py = own
        os.execv(py, [py, str(ROOT / "brain" / SCRIPTS[cmd]), *sys.argv[2:]])
    os.execvp("uv", ["uv", "run", "--no-dev", "python", str(ROOT / "brain" / SCRIPTS[cmd]), *sys.argv[2:]])


if __name__ == "__main__":
    sys.exit(main())
