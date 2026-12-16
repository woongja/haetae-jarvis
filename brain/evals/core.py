"""Golden eval framework (harness P4), Inspect-AI shape with stdlib only:

    dataset (Sample: id, area, mode, input, target)  ->  solver(sample, ctx) -> output dict
                                                     ->  scorers(output, sample) -> [Score]

mode "quick": pure code, no LLM, no network; runs in unit-test time.
mode "full":  Haiku through the official claude CLI, under a hard budget: at most `max_runs` LLM
              runs, and abort before a run when the 5-hour usage is >= `usage_stop` percent.

Reports: STATE/evals/<UTC stamp>-<mode>.json (0600, dir 0700) with per-sample scores, totals,
budget, claude --version, and a diff against the previous report of the same mode (the baseline).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

STATE_DIR = Path.home() / ".openjarvis" / "brain"
EVAL_DIR = STATE_DIR / "evals"
USAGE_JSON = Path(__file__).resolve().parents[2] / "holodesk/data/usage.json"
KST = dt.timezone(dt.timedelta(hours=9))


@dataclass
class Sample:
    id: str
    area: str
    mode: str                      # quick | full
    solver: Callable               # (sample, ctx) -> dict
    scorers: list                  # [(name, fn(output, sample) -> (ok, detail))]
    input: dict = field(default_factory=dict)
    target: dict = field(default_factory=dict)
    desc: str = ""


@dataclass
class Ctx:
    mode: str
    max_runs: int = 8
    usage_stop: float = 70.0
    runs: int = 0
    usage_pct: float | None = None
    aborted: str = ""
    work: Path = EVAL_DIR / "work"
    # task folders must sit outside ~/.openjarvis/brain (task settings deny reads there)
    task_work: Path = Path(__file__).resolve().parents[2] / ".omc/evals-work"

    probe: Callable | None = None   # () -> float | None; default: probe_usage (one tiny Haiku call)
    probed: bool = False

    def llm_allowed(self) -> tuple[bool, str]:
        """Budget gate before every LLM run. With no fresh usage number (usage.json missing or older
        than 30 min, and no run yet this session), one usage probe runs first; if that also gives no
        number, the full set refuses to start (verifier LOW-1)."""
        if self.runs >= self.max_runs:
            return False, f"budget: {self.max_runs} runs used"
        pct = self.usage_pct if self.usage_pct is not None else read_usage_pct()
        if pct is None and not self.probed:
            self.probed = True
            pct = (self.probe or probe_usage)()
            if pct is not None:
                self.usage_pct = pct
        if pct is None:
            return False, "5h usage unknown (probe gave no number)"
        if pct >= self.usage_stop:
            return False, f"5h usage {pct:.0f}% >= {self.usage_stop:.0f}%"
        return True, ""

    def note_run(self, usage_pct: float | None) -> None:
        self.runs += 1
        if usage_pct is not None:
            self.usage_pct = usage_pct


class BudgetStop(Exception):
    pass


def read_usage_pct(path: Path | None = None, max_age_s: float = 1800) -> float | None:
    """Fresh 5h usage from the Holodesk usage file (written from stream-json rate_limit_event)."""
    try:
        d = json.loads((path or USAGE_JSON).read_text(encoding="utf-8"))
        ts = dt.datetime.fromisoformat(d["updated_at"]).timestamp()
        if time.time() - ts > max_age_s:
            return None
        return float(d["five_hour"]["used_pct"])
    except Exception:
        return None


def probe_usage(timeout: float = 90) -> float | None:
    """One minimal Haiku call (no tools, no session) only to read the 5-hour utilization from its
    rate_limit_event. Returns percent or None."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("CLAUDE") and k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    try:
        r = subprocess.run(["claude", "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
                            "--model", "haiku", "--effort", "low", "--tools", "Read", "--strict-mcp-config",
                            "--setting-sources", "project", "--disable-slash-commands",
                            "--permission-mode", "dontAsk", "--permission-prompts", "none"],
                           input="ok", capture_output=True, text=True, timeout=timeout, env=env, cwd=str(EVAL_DIR.parent))
    except Exception:
        return None
    for line in r.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "rate_limit_event":
            u = ((ev.get("rate_limit_info") or {}).get("unifiedWindows") or {}).get("five_hour") or {}
            if isinstance(u.get("utilization"), (int, float)):
                return round(float(u["utilization"]) * 100, 1)
    return None


def claude_version() -> str:
    try:
        r = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()[:80]
    except Exception:
        return "unknown"


def run_samples(samples: list[Sample], ctx: Ctx) -> list[dict]:
    out = []
    for s in samples:
        t0 = time.time()
        rec = {"id": s.id, "area": s.area, "mode": s.mode, "desc": s.desc}
        try:
            if ctx.aborted:
                raise BudgetStop(ctx.aborted)
            output = s.solver(s, ctx)
            scores = []
            for name, fn in s.scorers:
                try:
                    ok, detail = fn(output, s)
                except Exception as exc:  # a broken scorer fails the sample, never the run
                    ok, detail = False, f"scorer error: {type(exc).__name__}: {exc}"
                scores.append({"name": name, "ok": bool(ok), "detail": str(detail)[:300]})
            rec.update(ok=all(x["ok"] for x in scores) and bool(scores), scores=scores)
        except BudgetStop as exc:
            ctx.aborted = ctx.aborted or str(exc)
            rec.update(ok=None, skipped=str(exc), scores=[])
        except Exception as exc:
            rec.update(ok=False, error=f"{type(exc).__name__}: {exc}",
                       trace=traceback.format_exc(limit=3)[-600:], scores=[])
        rec["secs"] = round(time.time() - t0, 2)
        out.append(rec)
    return out


def summarize(results: list[dict]) -> dict:
    ran = [r for r in results if r.get("ok") is not None]
    by_area: dict[str, dict] = {}
    for r in results:
        a = by_area.setdefault(r["area"], {"pass": 0, "fail": 0, "skipped": 0})
        a["pass" if r.get("ok") else ("skipped" if r.get("ok") is None else "fail")] += 1
    return {"total": len(results), "pass": sum(1 for r in ran if r["ok"]), "fail": sum(1 for r in ran if not r["ok"]),
            "skipped": len(results) - len(ran), "by_area": by_area}


def mkdir_private(path: Path) -> Path:
    """mkdir -p where every directory this creates (and the leaf) is 0700."""
    missing = []
    p = path
    while not p.exists():
        missing.append(p)
        p = p.parent
    for d in reversed(missing):
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
    if path.is_dir() and not path.is_symlink():
        os.chmod(path, 0o700)
    return path


def _write_0600(path: Path, text: str) -> None:
    mkdir_private(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def latest_report(mode: str, eval_dir: Path | None = None, exclude: Path | None = None) -> dict | None:
    d = eval_dir or EVAL_DIR
    for p in sorted(d.glob(f"*-{mode}.json"), reverse=True) if d.exists() else []:
        if exclude and p == exclude:
            continue
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if r.get("filter"):   # a filtered run is a spot check, never a baseline
            continue
        return r
    return None


def diff(results: list[dict], baseline: dict | None) -> dict:
    if not baseline:
        return {"baseline": None, "newly_failing": [], "newly_passing": [], "new": [r["id"] for r in results]}
    old = {r["id"]: r.get("ok") for r in baseline.get("results", [])}
    nf = [r["id"] for r in results if r.get("ok") is False and old.get(r["id"]) is True]
    np_ = [r["id"] for r in results if r.get("ok") is True and old.get(r["id"]) is False]
    new = [r["id"] for r in results if r["id"] not in old]
    return {"baseline": baseline.get("stamp"), "newly_failing": nf, "newly_passing": np_, "new": new}


def korean_summary(report: dict) -> str:
    t = report["totals"]
    lines = [f"자비스 평가({'빠른' if report['mode'] == 'quick' else '전체'}): {t['pass']}/{t['total'] - t['skipped']} 통과"
             + (f", 건너뜀 {t['skipped']}" if t["skipped"] else "")
             + (f" (중단: {report['budget']['aborted']})" if report["budget"].get("aborted") else "")]
    fails = [r for r in report["results"] if r.get("ok") is False]
    if fails:
        lines.append("실패: " + ", ".join(r["id"] for r in fails[:8]) + (" 외" if len(fails) > 8 else ""))
    d = report["diff"]
    if d.get("baseline"):
        if d["newly_failing"]:
            lines.append("지난번보다 나빠짐: " + ", ".join(d["newly_failing"][:8]))
        if d["newly_passing"]:
            lines.append("지난번보다 좋아짐: " + ", ".join(d["newly_passing"][:8]))
        if not d["newly_failing"] and not d["newly_passing"]:
            lines.append("지난 기준과 같음")
    else:
        lines.append("비교할 이전 기준 없음(이번이 기준)")
    if report["budget"]["runs"]:
        lines.append(f"LLM 실행 {report['budget']['runs']}회 (상한 {report['budget']['max_runs']})")
    return "\n".join(lines)


def make_report(mode: str, results: list[dict], ctx: Ctx, started: float, reason: str = "manual",
                eval_dir: Path | None = None, save: bool = True, flt: str = "") -> tuple[dict, Path | None]:
    stamp = dt.datetime.fromtimestamp(started, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {"schema": 1, "stamp": stamp, "mode": mode, "reason": reason, "filter": flt,
              "started_kst": dt.datetime.fromtimestamp(started, KST).isoformat(timespec="seconds"),
              "secs": round(time.time() - started, 1), "claude_version": claude_version() if mode == "full" else "",
              "budget": {"runs": ctx.runs, "max_runs": ctx.max_runs, "usage_stop": ctx.usage_stop,
                         "usage_pct": ctx.usage_pct, "aborted": ctx.aborted},
              "totals": summarize(results), "results": results}
    report["diff"] = diff(results, latest_report(mode, eval_dir))
    report["summary_ko"] = korean_summary(report)
    path = None
    if save:
        path = (eval_dir or EVAL_DIR) / f"{stamp}-{mode}.json"
        _write_0600(path, json.dumps(report, ensure_ascii=False, indent=1))
    return report, path
