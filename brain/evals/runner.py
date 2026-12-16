#!/usr/bin/env python3
"""haetae eval: run the golden set (harness P4).

  haetae eval [--quick | --full] [--filter SUBSTR] [--max-runs N] [--usage-stop PCT] [--json] [--no-save]
  haetae eval trigger            (watchdog hook: full run once after a `claude --version` change)
  haetae eval scheduled          (monthly launchd job: full run unless it is night quiet hours)

--quick (default): pure-code invariants, no LLM, no network.
--full: quick + the Haiku set, at most --max-runs LLM runs (default 8), stops before a run when the
        5-hour usage is >= --usage-stop percent (default 70).
Never runs the full set during night quiet hours (22:00-08:00 KST) unless --force.
Reports: ~/.openjarvis/brain/evals/<UTC>-<mode>.json (0600) + a short Korean summary on stdout.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

BRAIN = Path(__file__).resolve().parent.parent
if str(BRAIN) not in sys.path:
    sys.path.insert(0, str(BRAIN))

from evals import core  # noqa: E402

QUIET = (22, 8)                     # KST hours: no full runs from 22:00 to 08:00
STATE = core.EVAL_DIR / "state.json"
LOG = core.EVAL_DIR / "eval.log"
MIN_GAP_S = 6 * 3600                # at most one triggered full run per 6 h


def quiet_now(now: dt.datetime | None = None) -> bool:
    h = (now or dt.datetime.now(core.KST)).astimezone(core.KST).hour
    return h >= QUIET[0] or h < QUIET[1]


def all_samples(mode: str, flt: str = ""):
    from evals import cases_quick
    out = list(cases_quick.samples())
    if mode == "full":
        from evals import cases_full
        out += cases_full.samples()
    return [s for s in out if not flt or flt in s.id or flt == s.area]


LOCK = core.EVAL_DIR / "full.lock"


class FullRunBusy(Exception):
    pass


class _RunLock:
    """One full run at a time across manual, monthly and triggered runs (flock, non-blocking)."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        import fcntl
        core.mkdir_private(self.path.parent)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            raise FullRunBusy("another full eval is running")
        return self

    def __exit__(self, *exc):
        import fcntl
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def run(mode: str = "quick", flt: str = "", max_runs: int = 8, usage_stop: float = 70.0, reason: str = "manual",
        save: bool = True, eval_dir: Path | None = None, ctx: core.Ctx | None = None) -> dict:
    started = time.time()
    ctx = ctx or core.Ctx(mode=mode, max_runs=max_runs, usage_stop=usage_stop)
    if mode == "full":
        with _RunLock(LOCK):
            st = _state()
            st["last_full"] = started          # every full run counts for the trigger's 6 h gap
            _save_state(st)
            results = core.run_samples(all_samples(mode, flt), ctx)
    else:
        results = core.run_samples(all_samples(mode, flt), ctx)
    report, path = core.make_report(mode, results, ctx, started, reason=reason, eval_dir=eval_dir, save=save,
                                    flt=flt)
    if path:
        report["path"] = str(path)
    return report


def _state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(d: dict) -> None:
    core._write_0600(STATE, json.dumps(d, ensure_ascii=False))


def spawn_full(reason: str) -> int:
    """Start a detached full run (the watchdog/launchd caller returns at once)."""
    core.mkdir_private(core.EVAL_DIR)
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    p = subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--full", "--reason", reason],
                         stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, start_new_session=True, cwd=str(BRAIN))
    os.close(fd)
    return p.pid


def maybe_trigger(now: dt.datetime | None = None, version: str | None = None, spawn=spawn_full) -> dict:
    """Watchdog hook: one full run after the claude CLI version changes. The first sighting only
    records the version. Skipped in quiet hours (retried on the next hourly watchdog) and when a
    triggered run started less than 6 h ago."""
    st = _state()
    ver = version if version is not None else core.claude_version()
    if not ver or ver == "unknown":
        return {"action": "none", "why": "version unknown"}
    if "claude_version" not in st:
        st["claude_version"] = ver
        _save_state(st)
        return {"action": "recorded", "version": ver}
    if st["claude_version"] == ver:
        return {"action": "none", "why": "same version"}
    if quiet_now(now):
        return {"action": "wait", "why": "quiet hours"}
    if time.time() - max(float(st.get("last_triggered", 0)), float(st.get("last_full", 0))) < MIN_GAP_S:
        return {"action": "wait", "why": "recent run"}
    pid = spawn(f"claude version {st['claude_version']} -> {ver}")
    st.update(claude_version=ver, last_triggered=time.time())
    _save_state(st)
    return {"action": "spawned", "pid": pid, "version": ver}


def main(argv: list[str]) -> int:
    args = list(argv)

    def opt(name, default=None):
        if name in args:
            i = args.index(name)
            if i + 1 < len(args):
                v = args[i + 1]
                del args[i:i + 2]
                return v
        return default

    if args[:1] == ["trigger"]:
        print(json.dumps(maybe_trigger(), ensure_ascii=False))
        return 0
    if args[:1] == ["scheduled"]:
        if quiet_now():
            print(json.dumps({"action": "skip", "why": "quiet hours"}))
            return 0
        args = ["--full", "--reason", "monthly"]
    flt = opt("--filter", "") or ""
    max_runs = int(opt("--max-runs", "8"))
    usage_stop = float(opt("--usage-stop", "70"))
    reason = opt("--reason", "manual") or "manual"
    mode = "full" if "--full" in args else "quick"
    if mode == "full" and quiet_now() and "--force" not in args:
        print("밤 조용한 시간(22-08시 KST)에는 전체 평가를 돌리지 않아요. --force로만 실행합니다.")
        return 2
    try:
        report = run(mode, flt, max_runs, usage_stop, reason=reason, save="--no-save" not in args)
    except FullRunBusy:
        print("다른 전체 평가가 이미 돌고 있어요. 끝난 뒤에 다시 실행해 주세요.")
        return 3
    if "--json" in args:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(report["summary_ko"])
        if report.get("path"):
            print(f"보고서: {report['path']}")
    t = report["totals"]
    return 0 if t["fail"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
