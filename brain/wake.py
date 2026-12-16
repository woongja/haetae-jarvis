#!/usr/bin/env python3
"""자비스 unlock watcher: speak the morning briefing the first time the Mac is unlocked each morning.

stdlib only (ctypes -> CoreFoundation / CoreGraphics). Started by launchd as com.haetae.briefwake
through run_job.py (TCC: launchd's /bin/bash cannot read ~/Desktop, the Homebrew python3 can):

  wake.py [--dry-run] [--once-selftest]

Detection (both run together, results are de-duplicated by the once-per-day rule):
  1. Distributed notification com.apple.screenIsUnlocked via CFNotificationCenterGetDistributedCenter.
  2. Polling CGSessionCopyCurrentDictionary["CGSSessionScreenIsLocked"] every POLL_S seconds
     (fallback if notifications are not delivered under launchd). A locked -> unlocked edge counts.
  3. Wake from sleep: a wall-clock jump of more than WAKE_GAP_S between loop ticks, followed by
     an unlocked state, counts as an unlock. Process start while unlocked (login after boot,
     KeepAlive restart) counts too.

Trigger rule (should_brief): Asia/Seoul time in [05:00, 13:00) and no briefing yet today.
State: ~/.openjarvis/brain/brief_last_date (YYYY-MM-DD, written after a successful briefing),
brief_skip_date (day whose skip was logged), briefwake.hb (heartbeat). Attempts per day are capped.
After a trigger the watcher waits SETTLE_S for audio devices, then runs
`python3 run_job.py brief --now` (brief.py forces a fresh google_fetch itself, GET-only).
A briefing that already played today (brief-last.json, written by brief.py or a manual
`haetae brief --now`) also blocks it. --dry-run logs "would brief" and touches no state.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import datetime as dt
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    KST = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    KST = dt.timezone(dt.timedelta(hours=9))

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path.home() / ".openjarvis" / "brain"
EARLIEST_HOUR = 5
LATEST_HOUR = 13
SETTLE_S = 3.0
BRIEF_TIMEOUT_S = 180.0
POLL_S = 20.0
WAKE_GAP_S = 30.0
MAX_ATTEMPTS = 3
PY = "/opt/homebrew/bin/python3"
LOCKED_NOTE = "com.apple.screenIsLocked"
UNLOCKED_NOTE = "com.apple.screenIsUnlocked"
TEST_NOTE = "com.haetae.test"


def log(msg: str) -> None:
    print(f"{dt.datetime.now(KST).isoformat(timespec='seconds')} [briefwake] {msg}", flush=True)


# ---------- pure rule ----------

def today_kst(now: dt.datetime) -> str:
    return now.astimezone(KST).date().isoformat()


def should_brief(now: dt.datetime, last_date: str | None, attempts_today: int = 0) -> tuple[bool, str]:
    """(go, reason). `now` must be timezone-aware; any zone is converted to Asia/Seoul."""
    k = now.astimezone(KST)
    if last_date == k.date().isoformat():
        return False, "already-briefed-today"
    if k.hour < EARLIEST_HOUR:
        return False, "before-window"
    if k.hour >= LATEST_HOUR:
        return False, "after-window"
    if attempts_today >= MAX_ATTEMPTS:
        return False, "max-attempts"
    return True, "ok"


# ---------- state ----------

class State:
    def __init__(self, d: Path):
        self.d = d
        self.last = d / "brief_last_date"
        self.skip = d / "brief_skip_date"
        self.attempts = d / "brief_attempts.json"
        self.played = d / "brief-last.json"  # written by brief.py after real playback

    @staticmethod
    def _read(p: Path) -> str | None:
        try:
            return p.read_text().strip() or None
        except OSError:
            return None

    def last_date(self) -> str | None:
        """Latest of brief_last_date and brief-last.json (brief.py / manual `brief --now`)."""
        dates = [self._read(self.last)]
        try:
            dates.append(json.loads(self.played.read_text()).get("date"))
        except (OSError, ValueError, AttributeError):
            pass
        dates = [d for d in dates if isinstance(d, str) and d]
        return max(dates) if dates else None

    def set_last(self, day: str) -> None:
        self._write(self.last, day + "\n")

    def skip_date(self) -> str | None:
        return self._read(self.skip)

    def set_skip(self, day: str) -> None:
        self._write(self.skip, day + "\n")

    def attempts_for(self, day: str) -> int:
        try:
            a = json.loads(self.attempts.read_text())
            return int(a["n"]) if a.get("date") == day else 0
        except (OSError, ValueError, KeyError, TypeError):
            return 0

    def bump(self, day: str) -> None:
        self._write(self.attempts, json.dumps({"date": day, "n": self.attempts_for(day) + 1}))

    def _write(self, p: Path, text: str) -> None:
        self.d.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, p)


# ---------- controller (clock, sleep, brief all injectable) ----------

def _kill_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def run_brief(cmd=None, timeout: float = BRIEF_TIMEOUT_S, tick=None) -> int:
    """Run the brief in its own session. On timeout kill the whole process group (run_job execs
    uv -> python, so the speaking grandchild must die too). `tick` runs about once a second
    while waiting (heartbeat)."""
    cmd = cmd or [PY, str(ROOT / "brain" / "run_job.py"), "brief", "--now"]
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
        if tick:
            tick()
        if time.monotonic() >= deadline:
            log(f"brief timed out after {timeout:.0f}s, killing process group {proc.pid}")
            _kill_group(proc)
            return -9


class Waker:
    def __init__(self, state: State, now_fn=None, sleep_fn=time.sleep, brief_fn=None,
                 dry_run: bool = False, locked_fn=None):
        self.state = state
        self.now = now_fn or (lambda: dt.datetime.now(KST))
        self.sleep = sleep_fn
        self.brief = brief_fn or (lambda: run_brief(tick=heartbeat))
        self.dry = dry_run
        self.locked_fn = locked_fn
        self.lock = threading.Lock()
        self.results: list[str] = []  # outcome per handled event, for tests and --selftest

    def on_unlock(self, source: str) -> str:
        """Handle one unlock-like event. Returns the outcome string (also logged)."""
        if not self.lock.acquire(blocking=False):
            return self._res(f"busy ({source})")
        try:
            now = self.now()
            day = today_kst(now)
            go, why = should_brief(now, self.state.last_date(), self.state.attempts_for(day))
            if not go:
                if why == "after-window":
                    self.note_skip(now)
                return self._res(f"no ({why}) via {source}")
            if self.dry:
                return self._res(f"would brief via {source} (dry-run, no state written)")
            log(f"unlock via {source}: settling {SETTLE_S:.0f}s")
            self.sleep(SETTLE_S)
            if self.locked_fn and self.locked_fn():
                return self._res("no (locked or display asleep after settle)")
            self.state.bump(day)
            try:
                rc = self.brief()
            except Exception as e:  # noqa: BLE001
                rc = -1
                log(f"brief raised {type(e).__name__}: {e}")
            if rc == 0:
                self.state.set_last(day)
                return self._res(f"briefed via {source}")
            return self._res(f"brief failed rc={rc} (attempt {self.state.attempts_for(day)}/{MAX_ATTEMPTS})")
        finally:
            self.lock.release()

    def note_skip(self, now: dt.datetime) -> None:
        """Past the window with no briefing today: log the skip once."""
        day = today_kst(now)
        if self.state.last_date() == day or self.state.skip_date() == day:
            return
        if now.astimezone(KST).hour >= LATEST_HOUR:
            log(f"skip {day}: no unlock before {LATEST_HOUR}:00 KST")
            if not self.dry:
                self.state.set_skip(day)

    def _res(self, s: str) -> str:
        log(s)
        self.results.append(s)
        return s


# ---------- macOS plumbing (ctypes) ----------

class Mac:
    def __init__(self):
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        cg = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
        self.cf, self.cg = cf, cg
        v = ctypes.c_void_p
        cf.CFStringCreateWithCString.restype = v
        cf.CFStringCreateWithCString.argtypes = [v, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFNotificationCenterGetDistributedCenter.restype = v
        cf.CFNotificationCenterAddObserver.argtypes = [v, v, v, v, v, ctypes.c_long]
        cf.CFNotificationCenterPostNotification.argtypes = [v, v, v, v, ctypes.c_bool]
        cf.CFRunLoopRunInMode.restype = ctypes.c_int32
        cf.CFRunLoopRunInMode.argtypes = [v, ctypes.c_double, ctypes.c_bool]
        cf.CFDictionaryGetValue.restype = v
        cf.CFDictionaryGetValue.argtypes = [v, v]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFBooleanGetValue.argtypes = [v]
        cf.CFRelease.argtypes = [v]
        cg.CGSessionCopyCurrentDictionary.restype = v
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayIsAsleep.restype = ctypes.c_int32
        cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
        self.mode = v.in_dll(cf, "kCFRunLoopDefaultMode")
        self.center = cf.CFNotificationCenterGetDistributedCenter()
        self.cb_type = ctypes.CFUNCTYPE(None, v, v, v, v, v)
        self._keep = []  # keep callbacks and CFStrings alive
        self.registered: list[str] = []
        self._key = self.cfstr("CGSSessionScreenIsLocked")

    def cfstr(self, s: str):
        r = self.cf.CFStringCreateWithCString(None, s.encode(), 0x08000100)  # UTF-8
        self._keep.append(r)
        return r

    def observe(self, name: str, fn) -> None:
        def cb(center, observer, nm, obj, info):
            try:
                fn(name)
            except Exception as e:  # noqa: BLE001
                log(f"observer {name} raised {type(e).__name__}: {e}")
        c = self.cb_type(cb)
        self._keep.append(c)
        # suspension behavior 4 = deliver immediately
        self.cf.CFNotificationCenterAddObserver(self.center, None, ctypes.cast(c, ctypes.c_void_p),
                                                self.cfstr(name), None, 4)
        self.registered.append(name)

    def post(self, name: str) -> None:
        self.cf.CFNotificationCenterPostNotification(self.center, self.cfstr(name), None, None, True)

    def pump(self, seconds: float) -> None:
        self.cf.CFRunLoopRunInMode(self.mode, seconds, False)

    def display_asleep(self) -> bool:
        return bool(self.cg.CGDisplayIsAsleep(self.cg.CGMainDisplayID()))

    def not_ready(self) -> bool:
        """True while locked, lock state unknown, or the display is asleep (dark wake / Power Nap)."""
        return self.is_locked() is not False or self.display_asleep()

    def is_locked(self) -> bool | None:
        d = self.cg.CGSessionCopyCurrentDictionary()
        if not d:
            return None
        try:
            val = self.cf.CFDictionaryGetValue(d, self._key)
            return bool(self.cf.CFBooleanGetValue(val)) if val else False  # key absent = not locked
        finally:
            self.cf.CFRelease(d)


def heartbeat() -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "briefwake.hb").write_text(json.dumps(
            {"pid": os.getpid(), "at": dt.datetime.now(KST).isoformat(timespec="seconds")}))
    except OSError:
        pass


def selftest(mac: Mac) -> int:
    """Prove the run loop delivers distributed notifications: post our own and see it arrive."""
    got: list[str] = []
    mac.observe(TEST_NOTE, got.append)
    log(f"selftest: observers registered {mac.registered}")
    mac.post(TEST_NOTE)
    for _ in range(20):
        mac.pump(0.1)
        if got:
            break
    log(f"selftest: test notification {'RECEIVED' if got else 'NOT received'}; locked={mac.is_locked()}")
    return 0 if got else 1


def watch(dry: bool) -> int:
    mac = Mac()
    waker = Waker(State(STATE_DIR), dry_run=dry, locked_fn=mac.not_ready)
    pending: list[str] = []  # events queued by callbacks, handled from the main loop
    mac.observe(UNLOCKED_NOTE, lambda n: pending.append("notification"))
    mac.observe(LOCKED_NOTE, lambda n: log("screen locked"))
    log(f"start pid={os.getpid()} dry_run={dry} observers={mac.registered} "
        f"window={EARLIEST_HOUR}:00-{LATEST_HOUR}:00 KST locked={mac.is_locked()}")
    last_locked = mac.is_locked()
    if last_locked is False:
        pending.append("startup")
    last_poll = last_hb = last_wall = time.time()
    wake_wait_until = 0.0
    heartbeat()
    while True:
        mac.pump(1.0)
        t = time.time()
        if t - last_wall > WAKE_GAP_S:
            log(f"wake gap {t - last_wall:.0f}s display_asleep={mac.display_asleep()}")
            if not mac.not_ready():
                pending.append("wake")
            else:
                wake_wait_until = t + 600  # dark wake: fire when the display comes on unlocked
            last_poll = t
        if wake_wait_until and t > wake_wait_until:
            wake_wait_until = 0.0
        elif wake_wait_until and not mac.not_ready():
            wake_wait_until = 0.0
            pending.append("wake-display-on")
        last_wall = t
        if t - last_poll >= POLL_S:
            last_poll = t
            cur = mac.is_locked()
            if last_locked and cur is False:
                pending.append("poll")
            if cur is not None:
                last_locked = cur
        if t - last_hb >= 60:
            last_hb = t
            heartbeat()
            waker.note_skip(waker.now())
        while pending:
            src = pending.pop(0)
            pending.clear()  # one briefing per burst of events
            waker.on_unlock(src)
            last_locked = mac.is_locked()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args()
    if args.status:
        return status()
    if args.selftest:
        return selftest(Mac())
    dry = args.dry_run or os.environ.get("HAETAE_BRIEFWAKE_DRY") == "1"
    try:
        return watch(dry)
    except KeyboardInterrupt:
        return 0


def status() -> int:
    st = State(STATE_DIR)
    now = dt.datetime.now(KST)
    last = st.last_date()
    print(f"last brief date: {last or '(none)'}")
    alive, hb = False, "(no heartbeat)"
    try:
        h = json.loads((STATE_DIR / "briefwake.hb").read_text())
        age = (now - dt.datetime.fromisoformat(h["at"])).total_seconds()
        alive = age < 180
        hb = f"pid {h['pid']}, heartbeat {int(age)}s ago"
    except (OSError, ValueError, KeyError):
        pass
    print(f"watcher: {'alive' if alive else 'NOT alive'} ({hb})")
    go, why = should_brief(now, last)
    if go:
        print(f"next eligible: now. Next unlock before {LATEST_HOUR}:00 KST briefs.")
    else:
        k = now.astimezone(KST)
        if last == k.date().isoformat() or k.hour >= LATEST_HOUR:
            nxt = (k + dt.timedelta(days=1)).date()
        else:
            nxt = k.date()
        print(f"next eligible: {nxt} {EARLIEST_HOUR:02d}:00-{LATEST_HOUR:02d}:00 KST ({why} now)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
