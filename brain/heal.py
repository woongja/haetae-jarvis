#!/usr/bin/env python3
"""자비스 self-recovery, tiers 1-2 (stdlib only). No AI, no code edits: a fixed whitelist of actions.

Tier 1 (fix): `haetae doctor --fix`, the hourly watchdog, and the ctl op sys.fix run fix().
  component   detection                                   action (whitelist)
  brain       status op unanswered twice, label loaded      clean refused brain.sock, launchctl kickstart -k
              (label NOT loaded = user stopped it)           -> left alone, flagged
  session     brain answers but busy > 20 min (wedged)      SIGTERM the claude child (pid file, parent = brain,
                                                             command must be claude); brain.py restarts it
  whisper     label not running, or whisper.sock missing/   clean refused socket, kickstart -k com.haetae.whisper
              refused                                         (deferred while phone.log moved < 2 min ago)
  holodesk    was running at an earlier check and now down,  kickstart -k com.haetae.holodesk (no browser open,
              or its own whisper-holo.sock missing/refused    server speaks nothing at start). Only if launchd runs it.
  google      token files / last fetch auth error           flag only
  disk        free < 5 GB                                   rotate logs at 1 MB, delete raw logs of finished tasks
                                                             older than 7 days (records stay)
  Never: the phone agent, FaceTime, anything that rings or speaks. Never `bootstrap` a stopped label.
  Circuit breaker: at most 3 attempts per component per rolling hour, then stop and go to tier 2.

Tier 2 (report): when a component is still broken after an action twice in a row, or its breaker
trips, write ~/.openjarvis/brain/incidents/<stamp>-<component>.md (0600): component, error class,
last 20 log lines (redacted), doctor output, actions tried. Then one short Korean line goes to the
quiet channel (brain notification op `ops_notice`, shown by Holodesk); never SMS/phone. Once per
component per 6 h.

Every detection, action, result, breaker trip and report is appended to incidents.jsonl (0600).
One run at a time (flock locks/heal.lock). A tripped breaker stays open for 24 h or until
`ops.py fix --reset`; it escalates once. Breaker: 3 attempts/hour and 6/day per component.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ops  # noqa: E402
from brain_session import BRAIN_SETTINGS, matches_brain_session  # noqa: E402

STATE_DIR = ops.STATE_DIR
INCIDENTS = STATE_DIR / "incidents.jsonl"
REPORTS_DIR = STATE_DIR / "incidents"
STATE = STATE_DIR / "heal.json"
KST = ops.KST

MAX_ATTEMPTS_PER_HOUR = 3
MAX_ATTEMPTS_PER_DAY = 6          # a flapping component (fixed, breaks again) trips too
TRIP_HOURS = 24                   # a tripped breaker stays open this long unless reset by hand
SYS_FIX_MIN_GAP_S = 300           # voice sys.fix at most once per 5 min
LINE_MAX = 2000                   # lines are cut before redaction (bounded regex work)
REPORT_KEEP_DAYS = 30
REPORT_KEEP_FILES = 200
HEAL_LOCK = STATE_DIR / "locks" / "heal.lock"
SYS_FIX_STAMP = STATE_DIR / "sysfix.last"
DISABLED_FLAG = STATE_DIR / "heal.disabled"          # kill switch for every entry point (reset still works)
HOLO_START_MUTED = STATE_DIR / "holodesk.start_muted"  # one-shot: server.py starts muted and removes it
WEDGED_AFTER_S = 20 * 60
PHONE_ACTIVE_S = 120
NOTIFY_EVERY_S = 6 * 3600
DISK_MIN_BYTES = 5 * 10**9
SCRATCH_AGE_S = 7 * 86400
LOG_TAIL = 20
COMPONENT_LOGS = {"inprocess": "brain.log", "brain": "brain.log", "session": "brain.log", "whisper": "whisper.log",
                  "holodesk": "holodesk.log", "google": "gfetch.jsonl", "disk": "ops.log"}
NAME_KO = {"inprocess": "brain 내부 재시도", "brain": "brain 데몬", "session": "Claude 세션", "whisper": "음성 인식(whisper)",
           "holodesk": "Holodesk", "google": "구글 연결", "disk": "디스크"}
LABELS = {"brain": "com.haetae.brain", "whisper": "com.haetae.whisper", "holodesk": "com.haetae.holodesk"}
NEVER_TOUCH = ("com.haetae.phone",)  # and FaceTime: nothing here names or drives it

# --------------------------------------------------------------------------
# redaction
# --------------------------------------------------------------------------

_REDACT = [
    (re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <redacted>"),
    (re.compile(r'(?i)("?[\w-]*(?:token|secret|password|passwd|api[_-]?key|xi-api-key|client_secret|cookie|session)'
                r'[\w-]*"?\s*[:=]\s*)("[^"]*"|\'[^\']*\'|[^\s,;&]+)'), r"\1<redacted>"),
    (re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{8,}"), "<redacted-key>"),
    (re.compile(r"\b(?:sk|pk|rk|xi|ghp|gho|ghs|xox[abps]|AKIA)[-_]?[A-Za-z0-9_-]{12,}\b"), "<redacted-key>"),
    (re.compile(r"\bya29\.[A-Za-z0-9._-]+"), "<redacted-token>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+"), "<redacted-jwt>"),
    (re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}"), "<email>"),
    (re.compile(r"(?<!\d)\+?\d[\d\s().-]{7,20}\d(?!\d)"), "<number>"),
    (re.compile(r"\b[A-Fa-f0-9]{32,}\b"), "<hex>"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{28,}={0,2}"), "<blob>"),
    (re.compile(r"([?&](?:key|token|code|sig|signature|access_token)=)[^&\s]+"), r"\1<redacted>"),
]


_KEEP = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}:?\d{2}|Z)?)?\b"
                   r"|\b\d{2}:\d{2}:\d{2}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b")


def redact(text: str) -> str:
    s = "\n".join(line[:LINE_MAX] for line in str(text or "").split("\n"))
    kept: list[str] = []

    def hold(m):  # timestamps and IPv4 are not phone numbers
        kept.append(m.group(0))
        return f"\x00{len(kept) - 1}\x00"
    s = _KEEP.sub(hold, s)
    for rx, rep in _REDACT:
        s = rx.sub(rep, s)
    s = re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], s)
    return "".join(c if c.isprintable() or c in "\n\t" else " " for c in s)


def tail_lines(path: Path, n: int = LOG_TAIL, max_bytes: int = 64 * 1024) -> list[str]:
    try:
        st = os.lstat(path)
        if not ops.stat.S_ISREG(st.st_mode):
            return []
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as f:
            f.seek(max(0, st.st_size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return [redact(line[:LINE_MAX])[:400] for line in data.splitlines()[-n:]]


# --------------------------------------------------------------------------
# environment (everything that touches the system; tests replace it)
# --------------------------------------------------------------------------

def sock_state(path: Path, timeout: float = 2.0) -> str:
    """ok | missing | refused | timeout | error"""
    if not os.path.lexists(path):
        return "missing"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        return "ok"
    except ConnectionRefusedError:
        return "refused"
    except FileNotFoundError:
        return "missing"
    except socket.timeout:
        return "timeout"
    except OSError:
        return "error"
    finally:
        s.close()


def is_brain_claude(info: tuple[int, str] | None, brain_pid: int | None) -> bool:
    """Same identity test as brain.py reap_stale_claude, plus the parent: argv starts with claude,
    stream-json input, the brain's own settings file, ppid == brain daemon. Task claudes use their
    own per-task settings, so they never match."""
    if not info or not brain_pid:
        return False
    ppid, args = info
    return ppid == brain_pid and matches_brain_session(args)


def _proc_info(pid: int) -> tuple[int, str] | None:
    try:
        r = subprocess.run(["ps", "-o", "ppid=,args=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = r.stdout.strip()
    if r.returncode or not line:
        return None
    ppid, _, cmd = line.partition(" ")
    try:
        return int(ppid), cmd.strip()
    except ValueError:
        return None


def _launchctl(*args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["launchctl", *args], capture_output=True, text=True, timeout=30)
        return r.returncode, r.stderr.strip()[:200]
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, type(exc).__name__


def _notify_brain(text: str) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(3)
    try:
        s.connect(str(STATE_DIR / "brain.sock"))
        s.sendall((json.dumps({"op": "ops_notice", "kind": "incident", "text": text}, ensure_ascii=False) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0] or b"{}").get("type") == "ok"
    except (OSError, ValueError):
        return False
    finally:
        s.close()


def _doctor_text() -> str:
    rows = ops.doctor_checks()
    return "\n".join(f"{ops.MARK[l]} {m}" for _, l, m in rows)


class Env:
    """Real system access. Every method is replaceable in tests."""

    def __init__(self):
        self.uid = os.getuid()

    def now(self) -> float:
        return time.time()

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def lc(self, label: str) -> dict:
        return ops.launchctl_info(label)

    def kickstart(self, label: str, kill: bool = True) -> tuple[int, str]:
        assert label not in NEVER_TOUCH, label
        args = ["kickstart"] + (["-k"] if kill else []) + [f"gui/{self.uid}/{label}"]
        return _launchctl(*args)

    def brain_probe(self) -> dict | None:
        return ops.brain_status()

    def holo_probe(self) -> dict | None:
        return ops.holodesk_status()

    def sock(self, path: Path) -> str:
        return sock_state(path)

    def unlink(self, path: Path) -> None:
        if os.path.lexists(path) and ops.stat.S_ISSOCK(os.lstat(path).st_mode):
            os.unlink(path)

    def read_pid(self, path: Path) -> int | None:
        try:
            return int(path.read_text().strip())
        except (OSError, ValueError):
            return None

    def proc_info(self, pid: int) -> tuple[int, str] | None:
        return _proc_info(pid)

    def kill(self, pid: int, sig: int) -> None:
        os.killpg(pid, sig)  # the brain starts claude in its own session/group (as reap_stale_claude does)

    def flag_start_muted(self) -> None:
        fd = os.open(HOLO_START_MUTED, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.close(fd)

    def holo_mute(self) -> bool:
        try:
            st = json.loads(ops.HOLO_STATE.read_text())
            base = f"http://127.0.0.1:{int(st['port'])}"
            req = ops.urllib.request.Request(base + "/api/mute", method="POST", data=b'{"on": true}', headers={
                "X-Holodesk-Token": st["token"], "Origin": base, "Content-Type": "application/json"})
            with ops.urllib.request.urlopen(req, timeout=5) as r:
                return bool(json.loads(r.read()).get("muted"))
        except Exception:  # noqa: BLE001
            return False

    def mtime(self, path: Path) -> float | None:
        try:
            return os.lstat(path).st_mtime
        except OSError:
            return None

    def disk_free(self) -> int:
        return ops.shutil.disk_usage(str(Path.home())).free

    def google(self) -> tuple[str, str]:
        return ops.check_google()

    def rotate_logs(self, max_bytes: int) -> list[dict]:
        return ops.rotate_logs(max_bytes=max_bytes)

    def clean_scratch(self) -> list[str]:
        return clean_task_scratch()

    def doctor_text(self) -> str:
        return _doctor_text()

    def notify(self, text: str) -> bool:
        return _notify_brain(text)


# --------------------------------------------------------------------------
# state, incidents, breaker
# --------------------------------------------------------------------------

def _append(path: Path, rec: dict) -> None:
    ops._append_log(path, rec)


def incident(comp: str, kind: str, detail: str, **extra) -> None:
    extra = {k: (redact(v)[:300] if isinstance(v, str) else v) for k, v in extra.items()}
    _append(INCIDENTS, {"component": comp, "kind": kind, "detail": redact(detail)[:300], **extra})


def prune_reports(now: float | None = None) -> int:
    """Keep incident reports for 30 days and at most 200 files."""
    now = now or time.time()
    try:
        files = sorted((p for p in REPORTS_DIR.glob("*.md") if ops.stat.S_ISREG(os.lstat(p).st_mode)),
                       key=lambda p: os.lstat(p).st_mtime, reverse=True)
    except OSError:
        return 0
    gone = 0
    for i, p in enumerate(files):
        try:
            if i >= REPORT_KEEP_FILES or now - os.lstat(p).st_mtime > REPORT_KEEP_DAYS * 86400:
                p.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def load_state(path: Path | None = None) -> dict:
    st = ops._load_state(path or STATE)
    st.setdefault("components", {})
    return st


def save_state(st: dict, path: Path | None = None) -> None:
    ops._save_state(path or STATE, st)


def _comp(st: dict, name: str) -> dict:
    c = st["components"].setdefault(name, {})
    c.setdefault("attempts", [])
    c.setdefault("fails", 0)
    return c


def breaker_allows(c: dict, now: float) -> bool:
    """False while tripped (24 h or until reset) or when the hourly/daily attempt budget is used."""
    if c.get("tripped") and now - c["tripped"] < TRIP_HOURS * 3600:
        return False
    c.pop("tripped", None)
    c.pop("escalated", None)
    c["attempts"] = [t for t in c["attempts"] if now - t < 86400]
    hour = sum(1 for t in c["attempts"] if now - t < 3600)
    return hour < MAX_ATTEMPTS_PER_HOUR and len(c["attempts"]) < MAX_ATTEMPTS_PER_DAY


def reset(state_path: Path | None = None) -> None:
    st = load_state(state_path)
    for c in st["components"].values():
        for k in ("tripped", "escalated", "fails"):
            c.pop(k, None)
        c["attempts"] = []
    save_state(st, state_path)
    incident("heal", "reset", "breakers reset by hand")


def sys_fix_allowed(now: float | None = None, stamp: Path | None = None) -> bool:
    """Voice sys.fix rate limit (persistent across turns): at most once per 5 minutes."""
    now, p = now or time.time(), stamp or SYS_FIX_STAMP
    try:
        if now - float(p.read_text().strip()) < SYS_FIX_MIN_GAP_S:
            return False
    except (OSError, ValueError):
        pass
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(str(now))
    return True


# --------------------------------------------------------------------------
# disk scratch
# --------------------------------------------------------------------------

def clean_task_scratch(store: Path | None = None, now: float | None = None) -> list[str]:
    """Raw stdout/stderr logs and the stashed Claude Code project dir (<id>.ccproj) of finished tasks
    ended > 7 days ago, unless a recovery resume window is still open. The <id>.json records stay."""
    sdir, now = store or ops.STORE, now or time.time()
    removed = []
    if not sdir.is_dir():
        return removed
    for rec_path in sdir.glob("t-*.json"):
        tid = rec_path.name[:-5]
        if not ops.TASK_ID.fullmatch(tid):
            continue
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("resume_pending") or rec.get("resume_approval"):
            continue
        ended = rec.get("ended")
        if rec.get("status") not in ops.FINAL or not isinstance(ended, (int, float)) or now - ended < SCRATCH_AGE_S:
            continue
        until = rec.get("resumable_until")
        if until is not None and (not isinstance(until, (float, int)) or not now > until):
            continue   # harness P3: a resume may still need the stream log and transcript
        for suffix in (".stdout.jsonl", ".stderr.log"):
            p = sdir / f"{tid}{suffix}"
            try:
                if ops.stat.S_ISREG(os.lstat(p).st_mode):
                    p.unlink()
                    removed.append(p.name)
            except OSError:
                continue
        # harness P3 retention: Claude Code's stashed project dir (session metadata, transcripts if any)
        for d in sorted(sdir.glob(f"{tid}.ccproj*")):
            try:
                if ops.stat.S_ISDIR(os.lstat(d).st_mode):   # lstat: a symlink is never followed or removed here
                    shutil.rmtree(d)
                    removed.append(d.name)
            except OSError:
                continue
    return removed


# --------------------------------------------------------------------------
# tier 1
# --------------------------------------------------------------------------

class Healer:
    def __init__(self, env: Env | None = None, state_path: Path | None = None, from_brain: bool = False,
                 dry_run: bool = False, settle_s: float = 5.0):
        self.env = env or Env()
        self.state_path = state_path
        self.st = load_state(state_path)
        self.from_brain = from_brain  # sys.fix runs inside a brain turn: never restart the brain itself
        self.dry_run = dry_run
        self.settle_s = settle_s
        self.report: list[dict] = []

    # helpers ---------------------------------------------------------------
    def _note(self, comp: str, status: str, detail: str = "", action: str = "") -> None:
        self.report.append({"component": comp, "status": status, "detail": detail, "action": action})

    def _act(self, comp: str, action: str, fn, verify, error_class: str) -> None:
        """One whitelisted action under the breaker, then verify; tier 2 on repeated failure."""
        c = _comp(self.st, comp)
        now = self.env.now()
        if not breaker_allows(c, now):
            if not c.get("tripped"):
                c["tripped"] = now
            if not c.get("escalated"):  # escalate once per trip
                c["escalated"] = True
                incident(comp, "breaker", f"attempt budget used ({MAX_ATTEMPTS_PER_HOUR}/h, {MAX_ATTEMPTS_PER_DAY}/day); "
                         f"stopped for {TRIP_HOURS} h or until `ops.py fix --reset`", error=error_class)
                self.tier2(comp, error_class, f"자동 복구를 {TRIP_HOURS}시간 멈췄어요 (여러 번 실패)")
            self._note(comp, "breaker_open", error_class)
            return
        incident(comp, "detect", error_class)
        if self.dry_run:
            self._note(comp, "would_fix", error_class, action)
            return
        c["attempts"].append(now)
        c.setdefault("tried", []).append({"at": now, "action": action})
        c["tried"] = c["tried"][-10:]
        try:
            rc, err = fn()
        except Exception as exc:  # noqa: BLE001
            rc, err = 1, f"{type(exc).__name__}: {exc}"
        incident(comp, "action", action, rc=rc, error=err or None)
        self.env.sleep(self.settle_s)
        ok = rc == 0 and verify()
        incident(comp, "result", "recovered" if ok else "still broken", ok=ok)
        if ok:
            c["fails"] = 0
            self._note(comp, "fixed", error_class, action)
            return
        c["fails"] += 1
        self._note(comp, "fix_failed", error_class, action)
        if c["fails"] >= 2:
            self.tier2(comp, error_class, f"복구가 {c['fails']}번 연속 실패했어요")

    def _healthy(self, comp: str) -> None:
        c = _comp(self.st, comp)
        if c.get("fails"):
            incident(comp, "healthy", "component healthy again")
        c["fails"] = 0  # a trip stays until it expires or is reset (a flapping fix must not re-arm it)
        self._note(comp, "ok")

    # components ------------------------------------------------------------
    def check_brain(self) -> dict | None:
        env = self.env
        st = env.brain_probe()
        if st is not None:
            self._healthy("brain")
            return st
        if self.from_brain:
            self._note("brain", "skipped", "running inside a brain turn")
            return None
        li = env.lc(LABELS["brain"])
        if not li["loaded"]:
            incident("brain", "flag", "label not loaded (stopped by the user?); left alone")
            self._note("brain", "flag", "stopped (not loaded)")
            return None
        env.sleep(3)
        st = env.brain_probe()  # one retry: a transient miss is not a failure
        if st is not None:
            self._healthy("brain")
            return st
        if self._phone_active():  # a live call talks to the brain: do not pull it away mid-call
            incident("brain", "deferred", "phone agent active in the last 2 min; restart deferred")
            self._note("brain", "deferred", "phone active")
            return None
        sock = STATE_DIR / "brain.sock"
        state = env.sock(sock)
        cls = f"brain unresponsive (state={li['state']}, socket={state})"

        def fix():
            if state == "refused":
                env.unlink(sock)
            return env.kickstart(LABELS["brain"], kill=li["state"] == "running")
        self._act("brain", "kickstart com.haetae.brain", fix, lambda: env.brain_probe() is not None, cls)
        return None

    def check_session(self, st: dict | None) -> None:
        if st is None or self.from_brain:
            return
        c = _comp(self.st, "session")
        now = self.env.now()
        if not st.get("busy"):
            c.pop("busy_since", None)
            self._healthy("session")
            return
        since = c.setdefault("busy_since", now)
        if now - since < WEDGED_AFTER_S:
            self._note("session", "ok", "busy")
            return
        env = self.env

        def fix():
            pid = env.read_pid(STATE_DIR / "claude.pid")
            bpid = env.read_pid(STATE_DIR / "brain.pid")
            info = env.proc_info(pid) if pid else None
            if not pid or not bpid or info is None:
                return 1, "claude pid not found"
            if not is_brain_claude(info, bpid):
                return 1, "pid is not the brain's claude session; not touched"
            env.kill(pid, signal.SIGTERM)
            return 0, ""

        def verify():
            s = env.brain_probe()
            return s is not None and not s.get("busy")
        self._act("session", "terminate wedged claude session (brain restarts it)", fix, verify,
                  f"turn busy for {int((now - since) // 60)} min")
        if self.report[-1]["status"] == "fixed":
            c.pop("busy_since", None)

    def _phone_active(self) -> bool:
        m = self.env.mtime(STATE_DIR / "phone.log")
        return m is not None and self.env.now() - m < PHONE_ACTIVE_S

    def check_whisper(self) -> None:
        env = self.env
        li = env.lc(LABELS["whisper"])
        sock = STATE_DIR / "whisper.sock"
        state = env.sock(sock)
        if li["loaded"] and li["state"] == "running" and state == "ok":
            self._healthy("whisper")
            return
        if not li["loaded"]:
            incident("whisper", "flag", "label not loaded; left alone")
            self._note("whisper", "flag", "not loaded")
            return
        if self._phone_active():
            incident("whisper", "deferred", "phone agent active in the last 2 min; restart deferred")
            self._note("whisper", "deferred", "phone active")
            return

        def fix():
            if state == "refused":
                env.unlink(sock)
            return env.kickstart(LABELS["whisper"], kill=li["state"] == "running")
        self._act("whisper", "kickstart com.haetae.whisper", fix,
                  lambda: env.sock(sock) == "ok", f"whisper state={li['state']} socket={state}")

    def check_holodesk(self) -> None:
        env = self.env
        c = _comp(self.st, "holodesk")
        li = env.lc(LABELS["holodesk"])
        st = env.holo_probe()
        hsock = STATE_DIR / "whisper-holo.sock"
        if st is not None:
            c["seen_running"] = True
            c["muted"] = st.get("muted")  # None while server.py does not report it
            state = env.sock(hsock)
            if state == "ok":
                self._healthy("holodesk")
                return
            if not li["loaded"]:
                incident("holodesk", "flag", f"own whisper socket {state}; Holodesk runs outside launchd, not restarted")
                self._note("holodesk", "flag", f"whisper-holo.sock {state}, not launchd-managed")
                return
            cls = f"Holodesk whisper socket {state}"
        else:
            if not li["loaded"]:
                c["seen_running"] = False  # stopped by the user (ctl stop = bootout): stays off
                self._note("holodesk", "off")
                return
            if not c.get("seen_running"):
                self._note("holodesk", "off", "was not running before; not started")
                return
            cls = f"Holodesk down (state={li['state']})"

        def fix():
            if c.get("muted") is not False:  # muted or unknown: the restarted server must open its mic muted
                env.flag_start_muted()
            return env.kickstart(LABELS["holodesk"], kill=li["state"] == "running")

        def verify():
            if env.holo_probe() is None:
                return False
            if c.get("muted") is not False:  # muted before, or unknown: never come back with the mic on
                incident("holodesk", "action", "re-mute after restart", ok=env.holo_mute())
            return env.sock(hsock) == "ok"
        self._act("holodesk", "kickstart com.haetae.holodesk (mute kept)", fix, verify, cls)

    def check_google(self) -> None:
        lvl, msg = self.env.google()
        if lvl != ops.RED:
            self._healthy("google")
            return
        c = _comp(self.st, "google")
        c["fails"] += 1
        incident("google", "flag", msg)
        self._note("google", "flag", msg)
        if c["fails"] == 1:  # report once per outage, not every hour
            self.tier2("google", "Google token/auth problem", "자동으로 고치지 않아요 (토큰은 직접 다시 로그인)")

    def check_disk(self) -> None:
        env = self.env
        free = env.disk_free()
        if free >= DISK_MIN_BYTES:
            self._healthy("disk")
            return

        def fix():
            acts = env.rotate_logs(1024 * 1024)
            removed = env.clean_scratch()
            incident("disk", "cleaned", f"rotated {len(acts)} logs, removed {len(removed)} raw task logs")
            return 0, ""
        self._act("disk", "rotate logs at 1 MB + remove raw logs of old finished tasks", fix,
                  lambda: env.disk_free() >= DISK_MIN_BYTES, f"free {free / 1e9:.1f} GB < 5 GB")

    # tier 2 ----------------------------------------------------------------
    def tier2(self, comp: str, error_class: str, why_ko: str) -> Path | None:
        env = self.env
        c = _comp(self.st, comp)
        now = env.now()
        stamp = dt.datetime.fromtimestamp(now, KST)
        path = None
        try:
            REPORTS_DIR.mkdir(parents=True, exist_ok=True)
            os.chmod(REPORTS_DIR, 0o700)
            try:
                doctor = env.doctor_text()
            except Exception as exc:  # noqa: BLE001
                doctor = f"(doctor failed: {type(exc).__name__})"
            tried = [f"- {dt.datetime.fromtimestamp(t['at'], KST):%m-%d %H:%M} {t['action']}" for t in c.get("tried", [])]
            log_name = COMPONENT_LOGS.get(comp, "")
            lines = tail_lines(STATE_DIR / log_name) if log_name else []
            body = "\n".join([
                f"# 자비스 장애 기록: {NAME_KO.get(comp, comp)}", "",
                f"- 시각: {stamp:%Y-%m-%d %H:%M:%S} KST", f"- 구성요소: {comp}",
                f"- 오류 종류: {redact(error_class)}", f"- 판단: {why_ko}", "",
                "## 시도한 조치", *(tried or ["- 없음 (표시만)"]), "",
                f"## 최근 로그 {len(lines)}줄 ({log_name}, 비밀값 가림)", "```", *lines, "```", "",
                "## 점검 결과 (doctor)", "```", redact(doctor), "```", ""])
            path = REPORTS_DIR / f"{stamp:%Y%m%d-%H%M%S}-{comp}.md"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(body)
        except OSError as exc:
            incident(comp, "report_failed", f"{type(exc).__name__}")
        incident(comp, "report", why_ko, file=str(path) if path else None, error=error_class[:120])
        prune_reports()  # report mtimes are wall-clock
        if now - c.get("notified_at", 0) >= NOTIFY_EVERY_S:
            text = f"자비스 자가복구: {NAME_KO.get(comp, comp)} 문제. {why_ko}. \"뭐 고장났었어?\"라고 물어보시면 알려드려요."
            ok = False
            try:
                ok = env.notify(text)
            except Exception:  # noqa: BLE001
                ok = False
            c["notified_at"] = now
            incident(comp, "notify", "sent to brain notifications" if ok else "quiet channel unavailable", ok=ok)
        return path

    def harvest_inprocess(self) -> int:
        """brain.py logs in-process recoveries (claude restart, 429/overloaded retry, EPIPE) as
        "recover: ..." lines. Copy new ones into incidents.jsonl; many in an hour -> tier 2."""
        path = STATE_DIR / "brain.log"
        c = _comp(self.st, "inprocess")
        try:
            st = os.lstat(path)
        except OSError:
            return 0
        if "ino" not in c:  # first run: start at the end, old lines are history, not new incidents
            c["pos"], c["ino"] = st.st_size, st.st_ino
            return 0
        pos = c.get("pos", 0) if c.get("ino") == st.st_ino and c.get("pos", 0) <= st.st_size else 0
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                f.seek(pos)
                data = f.read(2 * 1024 * 1024)
                c["pos"], c["ino"] = pos + len(data), st.st_ino
        except OSError:
            return 0
        n = 0
        now = self.env.now()
        for line in data.decode("utf-8", "replace").splitlines():
            if "recover:" in line:
                incident("inprocess", "recovered", line.split("recover:", 1)[1].strip())
                c["attempts"].append(now)
                n += 1
        c["attempts"] = [t for t in c["attempts"] if now - t < 3600]
        if len(c["attempts"]) >= 5 and not c.get("tripped"):
            c["tripped"] = now
            self.tier2("inprocess", "repeated in-process recoveries", f"한 시간에 {len(c['attempts'])}번 스스로 재시도했어요")
        elif len(c["attempts"]) < 5:
            c.pop("tripped", None)
        return n

    # run -------------------------------------------------------------------
    def run(self, skip: set[str] | None = None) -> list[dict]:
        if os.path.lexists(DISABLED_FLAG):  # watchdog, ops fix, doctor --fix and sys.fix all land here
            return [{"component": "heal", "status": "disabled", "detail": str(DISABLED_FLAG), "action": ""}]
        fh = ops._try_lock(HEAL_LOCK)
        if fh is None:  # watchdog vs manual vs sys.fix: one at a time
            return [{"component": "heal", "status": "busy", "detail": "another run holds the lock", "action": ""}]
        try:
            self.st = load_state(self.state_path)  # re-read under the lock
            return self._run(skip)
        finally:
            fh.close()

    def _run(self, skip: set[str] | None = None) -> list[dict]:
        skip = skip or set()
        if "inprocess" not in skip:
            try:
                self.harvest_inprocess()
            except Exception as exc:  # noqa: BLE001
                incident("inprocess", "check_error", type(exc).__name__)
        st = None
        if "brain" not in skip:
            st = self.check_brain()
        if "session" not in skip:
            self.check_session(st)
        for name, fn in (("whisper", self.check_whisper), ("holodesk", self.check_holodesk),
                         ("google", self.check_google), ("disk", self.check_disk)):
            if name in skip:
                continue
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - one broken check must not stop the rest
                incident(name, "check_error", f"{type(exc).__name__}: {exc}")
                self._note(name, "check_error", type(exc).__name__)
        self.st["last_run"] = dt.datetime.fromtimestamp(self.env.now(), KST).isoformat(timespec="seconds")
        self.st["last_report"] = self.report
        save_state(self.st, self.state_path)
        return self.report


def fix(from_brain: bool = False, dry_run: bool = False) -> list[dict]:
    return Healer(from_brain=from_brain, dry_run=dry_run).run()


# --------------------------------------------------------------------------
# reading incidents back (ctl sys.incidents)
# --------------------------------------------------------------------------

def recent_incidents(days: float = 7, path: Path | None = None, now: float | None = None) -> list[dict]:
    p, now = path or INCIDENTS, now or time.time()
    out = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-2000:]
    except OSError:
        return out
    for line in lines:
        try:
            rec = json.loads(line)
            ts = dt.datetime.fromisoformat(rec["at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        if now - ts <= days * 86400:
            rec["_ts"] = ts
            out.append(rec)
    return out


def summary_ko(days: float = 7, path: Path | None = None, now: float | None = None) -> str:
    """One or two short Korean sentences: what broke, what was done (no log content)."""
    recs = [r for r in recent_incidents(days, path, now) if r.get("kind") in ("result", "recovered", "flag", "breaker", "report")]
    if not recs:
        return f"최근 {int(days)}일 동안 고장 기록이 없어요."
    by: dict[str, dict] = {}
    for r in recs:
        b = by.setdefault(r.get("component", "?"), {"fixed": 0, "failed": 0, "flag": 0, "breaker": 0, "last": r["_ts"]})
        b["last"] = max(b["last"], r["_ts"])
        if r["kind"] == "result":
            b["fixed" if r.get("ok") else "failed"] += 1
        elif r["kind"] == "recovered":
            b["fixed"] += 1
        elif r["kind"] in ("flag", "breaker"):
            b[r["kind"]] += 1
    parts = []
    for comp, b in sorted(by.items(), key=lambda kv: -kv[1]["last"]):
        when = dt.datetime.fromtimestamp(b["last"], KST).strftime("%m/%d %H:%M")
        bits = []
        if b["fixed"]:
            bits.append(f"자동 복구 {b['fixed']}번")
        if b["failed"]:
            bits.append(f"복구 실패 {b['failed']}번")
        if b["breaker"]:
            bits.append("자동 복구 중단")
        if b["flag"] and not bits:
            bits.append("표시만 함")
        parts.append(f"{NAME_KO.get(comp, comp)}({when}, {', '.join(bits) or '기록'})")
    return f"최근 {int(days)}일 고장 기록: " + ", ".join(parts[:4]) + "."


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "summary":
        print(summary_ko())
        sys.exit(0)
    rep = fix(from_brain="--from-brain" in args, dry_run="--dry-run" in args)
    print(json.dumps(rep, ensure_ascii=False))
    sys.exit(1 if any(r["status"] in ("fix_failed", "breaker_open") for r in rep) else 0)
