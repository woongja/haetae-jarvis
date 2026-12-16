"""Tests for brain/heal.py (tier-1 self-recovery, tier-2 incident report) and its hooks in ops.py/ctl.py.

launchctl, kill, sockets and the notification channel are all fakes: nothing is restarted, killed
or sent. Every path is redirected to a temp dir.

Run: python3 -m unittest discover -s brain/tests -p 'test_heal.py'   (stdlib only; git for the code-repo tests)
"""

import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import heal  # noqa: E402
import ops  # noqa: E402

T0 = 1_800_000_000.0


def li(loaded=True, state="running", pid=10):
    return {"loaded": loaded, "state": state if loaded else None, "pid": pid if loaded and state == "running" else None,
            "last_exit": "0"}


class FakeEnv(heal.Env):
    def __init__(self):
        self.t = T0
        self.labels = {"com.haetae.brain": li(), "com.haetae.whisper": li(),
                       "com.haetae.holodesk": li(False), "com.haetae.phone": li()}
        self.brain = [{"alive": True, "busy": False}]   # successive probe results (last one repeats)
        self.holo = [None]
        self.socks = {}
        self.kicks = []
        self.kick_rc = 0
        self.unlinked = []
        self.killed = []
        self.pids = {"claude.pid": 222, "brain.pid": 111}
        self.procs = {222: (111, "claude -p --input-format stream-json --output-format stream-json --settings "
                                 f"{heal.BRAIN_SETTINGS} --strict-mcp-config")}
        self.phone_mtime = None
        self.free = [50 * 10**9]
        self.google_lvl = (ops.GREEN, "ok")
        self.rotated = []
        self.cleaned = 0
        self.notes = []
        self.notify_ok = True

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def lc(self, label):
        return self.labels.get(label, li(False))

    def kickstart(self, label, kill=True):
        assert label not in heal.NEVER_TOUCH, label
        self.kicks.append((label, kill))
        return self.kick_rc, "" if self.kick_rc == 0 else "Kickstart failed"

    def _next(self, seq):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def brain_probe(self):
        return self._next(self.brain)

    def holo_probe(self):
        return self._next(self.holo)

    def sock(self, path):
        v = self.socks.get(path.name, "ok")
        return self._next(v) if isinstance(v, list) else v

    def unlink(self, path):
        self.unlinked.append(path.name)

    def read_pid(self, path):
        return self.pids.get(path.name)

    def proc_info(self, pid):
        return self.procs.get(pid)

    def kill(self, pid, sig):
        self.killed.append((pid, sig))

    def flag_start_muted(self):
        self.start_muted = getattr(self, "start_muted", 0) + 1

    def mtime(self, path):
        return self.phone_mtime if path.name == "phone.log" else None

    def disk_free(self):
        return self._next(self.free)

    def google(self):
        return self.google_lvl

    def rotate_logs(self, max_bytes):
        self.rotated.append(max_bytes)
        return [{"file": "x"}]

    def clean_scratch(self):
        self.cleaned += 1
        return ["t-1.stdout.jsonl"]

    def doctor_text(self):
        return "[정상] brain token=abc123secretvalue"

    def notify(self, text):
        self.notes.append(text)
        return self.notify_ok


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.t = Path(self._tmp.name)
        self.saved = {k: getattr(heal, k) for k in ("STATE_DIR", "INCIDENTS", "REPORTS_DIR", "STATE", "HEAL_LOCK",
                                                    "SYS_FIX_STAMP", "DISABLED_FLAG", "HOLO_START_MUTED")}
        heal.STATE_DIR, heal.INCIDENTS = self.t, self.t / "incidents.jsonl"
        heal.REPORTS_DIR, heal.STATE = self.t / "incidents", self.t / "heal.json"
        heal.HEAL_LOCK, heal.SYS_FIX_STAMP = self.t / "locks" / "heal.lock", self.t / "sysfix.last"
        heal.DISABLED_FLAG, heal.HOLO_START_MUTED = self.t / "heal.disabled", self.t / "holodesk.start_muted"
        self.env = FakeEnv()

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(heal, k, v)
        self._tmp.cleanup()

    def run_heal(self, skip=None, **kw):
        kw.setdefault("settle_s", 1)
        h = heal.Healer(self.env, state_path=heal.STATE, **kw)
        rep = h.run(skip=skip or set())
        return {r["component"]: r for r in rep}

    def incidents(self):
        try:
            return [json.loads(l) for l in heal.INCIDENTS.read_text().splitlines()]
        except FileNotFoundError:
            return []


class BrainTests(Base):
    def test_healthy_does_nothing(self):
        rep = self.run_heal()
        self.assertEqual(self.env.kicks, [])
        self.assertTrue(all(r["status"] in ("ok", "off") for r in rep.values()), rep)
        self.assertEqual(self.incidents(), [])

    def test_unresponsive_brain_kickstarted_and_refused_socket_cleaned(self):
        self.env.brain = [None, None, {"alive": True, "busy": False}]
        self.env.socks["brain.sock"] = "refused"
        rep = self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [("com.haetae.brain", True)])
        self.assertEqual(self.env.unlinked, ["brain.sock"])
        self.assertEqual(rep["brain"]["status"], "fixed")
        kinds = [i["kind"] for i in self.incidents()]
        self.assertEqual(kinds[:3], ["detect", "action", "result"])
        self.assertEqual(stat.S_IMODE(heal.INCIDENTS.stat().st_mode), 0o600)

    def test_transient_miss_is_not_a_failure(self):
        self.env.brain = [None, {"alive": True, "busy": False}]
        rep = self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["brain"]["status"], "ok")

    def test_stopped_brain_is_left_alone(self):
        self.env.brain = [None]
        self.env.labels["com.haetae.brain"] = li(False)
        rep = self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["brain"]["status"], "flag")

    def test_loaded_not_running_uses_plain_kickstart(self):
        self.env.brain = [None, None, {"alive": True}]
        self.env.labels["com.haetae.brain"] = li(True, "not running")
        self.env.socks["brain.sock"] = "missing"
        self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [("com.haetae.brain", False)])
        self.assertEqual(self.env.unlinked, [])  # missing: nothing to clean

    def test_from_brain_never_restarts_brain_or_session(self):
        self.env.brain = [None]
        rep = self.run_heal(from_brain=True, skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["brain"]["status"], "skipped")
        self.assertEqual(self.env.killed, [])


class SessionTests(Base):
    def busy_runs(self, minutes):
        self.env.brain = [{"alive": True, "busy": True}]
        self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.env.t += minutes * 60
        self.env.brain = [{"alive": True, "busy": True}, {"alive": True, "busy": False}]
        return self.run_heal(skip={"whisper", "holodesk", "google", "disk"})

    def test_busy_under_20_min_is_fine(self):
        rep = self.busy_runs(10)
        self.assertEqual(self.env.killed, [])
        self.assertEqual(rep["session"]["status"], "ok")

    def test_wedged_session_terminated(self):
        rep = self.busy_runs(25)
        self.assertEqual(self.env.killed, [(222, signal.SIGTERM)])
        self.assertEqual(rep["session"]["status"], "fixed")

    def test_wrong_parent_or_command_not_killed(self):
        self.env.procs = {222: (999, "/usr/bin/claude")}
        rep = self.busy_runs(25)
        self.assertEqual(self.env.killed, [])
        self.assertEqual(rep["session"]["status"], "fix_failed")
        self.env.procs = {222: (111, "/usr/bin/python3 something")}
        self.env.t += 60
        self.env.brain = [{"alive": True, "busy": True}]
        self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.killed, [])


class WhisperTests(Base):
    SKIP = {"brain", "session", "holodesk", "google", "disk"}

    def test_missing_socket_restarts_whisper(self):
        self.env.socks["whisper.sock"] = ["missing", "ok"]
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [("com.haetae.whisper", True)])
        self.assertEqual(rep["whisper"]["status"], "fixed")

    def test_refused_socket_cleaned_first(self):
        self.env.socks["whisper.sock"] = ["refused", "ok"]
        self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.unlinked, ["whisper.sock"])

    def test_deferred_while_phone_active(self):
        self.env.socks["whisper.sock"] = "missing"
        self.env.phone_mtime = T0 - 30
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["whisper"]["status"], "deferred")

    def test_not_loaded_flag_only(self):
        self.env.labels["com.haetae.whisper"] = li(False)
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["whisper"]["status"], "flag")


class HolodeskTests(Base):
    SKIP = {"brain", "session", "whisper", "google", "disk"}

    def test_never_seen_running_is_not_started(self):
        self.env.labels["com.haetae.holodesk"] = li(True, "not running")
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["holodesk"]["status"], "off")

    def test_was_running_then_down_restarts(self):
        self.env.labels["com.haetae.holodesk"] = li()
        self.env.holo = [{"mic": True}]
        self.run_heal(skip=self.SKIP)
        self.env.labels["com.haetae.holodesk"] = li(True, "not running")
        self.env.holo = [None, {"mic": True}]
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [("com.haetae.holodesk", False)])
        self.assertEqual(rep["holodesk"]["status"], "fixed")

    def test_user_stop_unloads_and_stays_off(self):
        self.env.labels["com.haetae.holodesk"] = li()
        self.env.holo = [{"mic": True}]
        self.run_heal(skip=self.SKIP)
        self.env.labels["com.haetae.holodesk"] = li(False)  # ctl stop = bootout
        self.env.holo = [None]
        self.run_heal(skip=self.SKIP)
        self.env.labels["com.haetae.holodesk"] = li(True, "not running")
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["holodesk"]["status"], "off")

    def test_own_whisper_socket_broken_restarts_owner(self):
        self.env.labels["com.haetae.holodesk"] = li()
        self.env.holo = [{"mic": True}]
        self.env.socks["whisper-holo.sock"] = ["missing", "ok"]
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [("com.haetae.holodesk", True)])
        self.assertEqual(rep["holodesk"]["status"], "fixed")

    def test_outside_launchd_is_flag_only(self):
        self.env.holo = [{"mic": True}]
        self.env.socks["whisper-holo.sock"] = "missing"
        rep = self.run_heal(skip=self.SKIP)
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["holodesk"]["status"], "flag")


class GoogleDiskTests(Base):
    def test_google_flag_only_with_one_report(self):
        self.env.google_lvl = (ops.RED, "구글 인증 오류 HTTP 401")
        for _ in range(3):
            rep = self.run_heal(skip={"brain", "session", "whisper", "holodesk", "disk"})
            self.env.t += 3600
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["google"]["status"], "flag")
        self.assertEqual(len(list(heal.REPORTS_DIR.glob("*-google.md"))), 1)
        self.assertEqual(len(self.env.notes), 1)
        self.assertIn("구글 연결", self.env.notes[0])

    def test_low_disk_rotates_and_cleans(self):
        self.env.free = [3 * 10**9, 6 * 10**9]
        rep = self.run_heal(skip={"brain", "session", "whisper", "holodesk", "google"})
        self.assertEqual(self.env.rotated, [1024 * 1024])
        self.assertEqual(self.env.cleaned, 1)
        self.assertEqual(rep["disk"]["status"], "fixed")

    def test_clean_task_scratch_only_old_finished(self):
        store = self.t / "store"
        store.mkdir()
        now = T0
        for tid, status, age in (("t-20261101-000000", "done", 10), ("t-20261102-000000", "running", 10),
                                 ("t-20261103-000000", "failed", 2)):
            (store / f"{tid}.json").write_text(json.dumps({"id": tid, "status": status, "ended": now - age * 86400}))
            (store / f"{tid}.stdout.jsonl").write_text("x")
            (store / f"{tid}.stderr.log").write_text("x")
        removed = heal.clean_task_scratch(store, now)
        self.assertEqual(sorted(removed), ["t-20261101-000000.stderr.log", "t-20261101-000000.stdout.jsonl"])
        self.assertTrue((store / "t-20261101-000000.json").exists())  # record kept
        self.assertTrue((store / "t-20261102-000000.stdout.jsonl").exists())
        self.assertTrue((store / "t-20261103-000000.stdout.jsonl").exists())


class BreakerTests(Base):
    SKIP = {"brain", "session", "holodesk", "google", "disk"}

    def test_three_attempts_per_hour_then_tier2(self):
        self.env.socks["whisper.sock"] = "missing"
        self.env.kick_rc = 1
        statuses = []
        for _ in range(5):
            statuses.append(self.run_heal(skip=self.SKIP)["whisper"]["status"])
            self.env.t += 60
        self.assertEqual(statuses, ["fix_failed"] * 3 + ["breaker_open"] * 2)
        self.assertEqual(len(self.env.kicks), 3)
        kinds = [i["kind"] for i in self.incidents()]
        self.assertEqual(kinds.count("breaker"), 1)
        self.assertGreaterEqual(kinds.count("report"), 1)
        self.assertEqual(len(self.env.notes), 1)  # one quiet line per 6 h
        self.assertEqual(ops.check_heal(heal.STATE)[0], ops.RED)
        # the trip persists: an hour later, and even when healthy, still no attempts and no second escalation
        self.env.t += 3600
        self.env.kick_rc = 0
        self.assertEqual(self.run_heal(skip=self.SKIP)["whisper"]["status"], "breaker_open")
        self.env.socks["whisper.sock"] = "ok"
        self.run_heal(skip=self.SKIP)
        self.env.socks["whisper.sock"] = "missing"
        self.assertEqual(self.run_heal(skip=self.SKIP)["whisper"]["status"], "breaker_open")
        self.assertEqual(len(self.env.kicks), 3)
        self.assertEqual([i["kind"] for i in self.incidents()].count("breaker"), 1)
        # after TRIP_HOURS it may try again
        self.env.t += heal.TRIP_HOURS * 3600
        self.env.socks["whisper.sock"] = ["missing", "ok"]
        self.assertEqual(self.run_heal(skip=self.SKIP)["whisper"]["status"], "fixed")
        self.assertEqual(ops.check_heal(heal.STATE)[0], ops.GREEN)

    def test_manual_reset_reopens(self):
        self.env.socks["whisper.sock"] = "missing"
        self.env.kick_rc = 1
        for _ in range(4):
            self.run_heal(skip=self.SKIP)
        heal.reset(heal.STATE)
        self.env.kick_rc = 0
        self.env.socks["whisper.sock"] = ["missing", "ok"]
        self.assertEqual(self.run_heal(skip=self.SKIP)["whisper"]["status"], "fixed")

    def test_flapping_component_trips_on_daily_budget(self):
        statuses = []
        for _ in range(8):  # each hour: broken, the fix "works", broken again next hour
            self.env.socks["whisper.sock"] = ["missing", "ok"]
            statuses.append(self.run_heal(skip=self.SKIP)["whisper"]["status"])
            self.env.t += 3600
        self.assertEqual(statuses[:6], ["fixed"] * 6)
        self.assertEqual(statuses[6:], ["breaker_open"] * 2)
        self.assertEqual(len(self.env.kicks), 6)

    def test_concurrent_run_skipped_by_lock(self):
        old = heal.HEAL_LOCK
        try:
            heal.HEAL_LOCK.parent.mkdir(exist_ok=True)
            import fcntl
            fh = open(heal.HEAL_LOCK, "a+")
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                rep = heal.Healer(self.env, state_path=heal.STATE).run()
            finally:
                fh.close()
        finally:
            heal.HEAL_LOCK = old
        self.assertEqual(rep[0]["status"], "busy")
        self.assertEqual(self.env.kicks, [])

    def test_never_touches_phone(self):
        self.env.labels = {k: li(False) for k in self.env.labels}
        self.env.brain = [None]
        self.env.free = [1]
        self.env.google_lvl = (ops.RED, "x")
        for _ in range(4):
            self.run_heal()
            self.env.t += 600
        self.assertNotIn("com.haetae.phone", [k for k, _ in self.env.kicks])
        src = Path(heal.__file__).read_text()
        self.assertNotIn('"com.haetae.phone"' + ")", src.replace('NEVER_TOUCH = ("com.haetae.phone",)', ""))
        with self.assertRaises(AssertionError):
            heal.Env().kickstart("com.haetae.phone")


class IdentityTests(unittest.TestCase):
    def test_real_argv_and_stale_reaper_agree(self):
        import brain
        from unittest import mock
        self.assertEqual(heal.BRAIN_SETTINGS, brain.STATE_DIR / "brain.settings.json")
        with mock.patch.object(brain, "write_brain_settings", return_value=brain.BRAIN_SETTINGS), \
                mock.patch.object(brain, "write_context_file", return_value=brain.CONTEXT_FILE):
            cmd = " ".join(brain.ClaudeSession().cmd())
        for args, match in ((cmd, True), ("/usr/local/bin/" + cmd, True),
                            (cmd.replace("claude ", "claude-other "), False),
                            (cmd.replace(str(brain.BRAIN_SETTINGS), str(brain.SETTINGS)), False),
                            (cmd.replace("brain.settings.json", "brain.settings.json.old"), False),
                            (cmd + " --settings /other", False)):
            with self.subTest(args=args), mock.patch.object(brain, "CLAUDE_PID") as pid, \
                    mock.patch.object(brain.subprocess, "run") as ps, mock.patch.object(brain.os, "killpg") as kill, \
                    mock.patch.object(brain, "log"):
                pid.read_text.return_value = "222"
                ps.return_value = subprocess.CompletedProcess([], 0, stdout=args)
                self.assertEqual(heal.is_brain_claude((111, args), 111), match)
                brain.reap_stale_claude()
                self.assertEqual(kill.called, match)

    def test_only_the_brain_session_matches(self):
        brain_args = f"claude -p --input-format stream-json --output-format stream-json --settings {heal.BRAIN_SETTINGS} --model sonnet"
        task_args = ("claude -p --input-format stream-json --settings /home/x/.openjarvis/brain/tasks/"
                     "t-20261207-010000.settings.json")
        self.assertTrue(heal.is_brain_claude((111, brain_args), 111))
        self.assertFalse(heal.is_brain_claude((111, task_args), 111))           # a task claude
        self.assertFalse(heal.is_brain_claude((222, brain_args), 111))          # other parent
        self.assertFalse(heal.is_brain_claude((111, "/bin/sh -c " + brain_args), 111))
        self.assertFalse(heal.is_brain_claude((111, brain_args.replace("stream-json", "text", 1)), 111))
        self.assertFalse(heal.is_brain_claude(None, 111))


class Notes(Base):
    def test_brain_restart_deferred_while_phone_active(self):
        self.env.brain = [None]
        self.env.phone_mtime = T0 - 10
        rep = self.run_heal(skip={"whisper", "holodesk", "google", "disk"})
        self.assertEqual(self.env.kicks, [])
        self.assertEqual(rep["brain"]["status"], "deferred")

    def holo_restart(self, muted_before):
        muted_calls = []
        self.env.holo_mute = lambda: muted_calls.append(1) or True
        self.env.labels["com.haetae.holodesk"] = li()
        self.env.holo = [{"mic": True, "muted": muted_before} if muted_before is not None else {"mic": True}]
        self.run_heal(skip={"brain", "session", "whisper", "google", "disk"})
        self.env.labels["com.haetae.holodesk"] = li(True, "not running")
        self.env.holo = [None, {"mic": True, "muted": False}]
        self.run_heal(skip={"brain", "session", "whisper", "google", "disk"})
        return muted_calls

    def test_holodesk_restart_keeps_mute(self):
        self.assertEqual(self.holo_restart(True), [1])
        self.assertEqual(self.env.start_muted, 1)  # flag set BEFORE the kickstart

    def test_start_muted_flag_file(self):
        heal.Env().flag_start_muted()
        self.assertEqual(stat.S_IMODE(heal.HOLO_START_MUTED.stat().st_mode), 0o600)

    def test_holodesk_restart_unknown_mute_is_muted(self):
        self.assertEqual(self.holo_restart(None), [1])

    def test_holodesk_restart_unmuted_stays_unmuted(self):
        self.assertEqual(self.holo_restart(False), [])
        self.assertFalse(hasattr(self.env, "start_muted"))

    def test_kill_switch_covers_every_entry_point(self):
        heal.DISABLED_FLAG.write_text("")
        self.env.brain = [None]
        self.env.socks["whisper.sock"] = "missing"
        rep = heal.Healer(self.env, state_path=heal.STATE).run()
        self.assertEqual(rep[0]["status"], "disabled")
        self.assertEqual(self.env.kicks, [])
        old_env = heal.Env
        heal.Env = lambda: self.env
        try:
            self.assertEqual(heal.fix()[0]["status"], "disabled")                 # ops fix / doctor --fix
            self.assertEqual(heal.fix(from_brain=True)[0]["status"], "disabled")  # sys.fix
        finally:
            heal.Env = old_env
        self.assertEqual(self.env.kicks, [])
        heal.reset(heal.STATE)  # reset stays allowed
        self.assertTrue(heal.STATE.exists())

    def test_prune_reports(self):
        heal.REPORTS_DIR.mkdir()
        now = time.time()
        for i in range(205):
            p = heal.REPORTS_DIR / f"r{i:03d}.md"
            p.write_text("x")
            os.utime(p, (now - i, now - i))
        old = heal.REPORTS_DIR / "old.md"
        old.write_text("x")
        os.utime(old, (now - 40 * 86400,) * 2)
        heal.prune_reports(now)
        names = {p.name for p in heal.REPORTS_DIR.glob("*.md")}
        self.assertEqual(len(names), 200)
        self.assertNotIn("old.md", names)
        self.assertIn("r000.md", names)


class ReportTests(Base):
    def test_report_file_redacted_and_private(self):
        log = self.t / "whisper.log"
        log.write_text("\n".join([f"line {i}" for i in range(30)] + [
            "Authorization: Bearer ya" "29.a0AfH6SMBxxxxxxxxxxxxxxxxxxxxxxx",
            'xi-api-key: sk' '_0123456789abcdef0123456789abcdef0123456789abcdef',
            '{"access_token": "ya" "29.zzzzzzzzzzzzzzzzzzzzzzzz", "refresh_token": "1/" "/0gabc"}',
            "call from +1 202-1234-5678 mail me@example.com",
        ]) + "\n")
        h = heal.Healer(self.env, state_path=heal.STATE, settle_s=0)
        heal._comp(h.st, "whisper")["tried"] = [{"at": T0, "action": "kickstart com.haetae.whisper"}]
        path = h.tier2("whisper", "whisper socket missing", "복구가 2번 연속 실패했어요")
        body = path.read_text()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(heal.REPORTS_DIR.stat().st_mode), 0o700)
        for secret in ("ya29.", "sk_0123", "1//0gabc", "1234-5678", "me@example.com", "abc123secretvalue"):
            self.assertNotIn(secret, body)
        self.assertIn("kickstart com.haetae.whisper", body)
        self.assertIn("line 29", body)
        self.assertNotIn("line 9\n", body)  # only the last 20 lines
        self.assertEqual(len(self.env.notes), 1)
        self.assertNotIn("Bearer", self.env.notes[0])

    def test_notify_unavailable_is_recorded_not_raised(self):
        self.env.notify_ok = False
        h = heal.Healer(self.env, state_path=heal.STATE, settle_s=0)
        h.tier2("disk", "free 1 GB", "x")
        notes = [i for i in self.incidents() if i["kind"] == "notify"]
        self.assertFalse(notes[0]["ok"])

    def test_redact_patterns(self):
        cases = {
            "token=abcdef123456": "abcdef123456",
            "password: hunter2hunter2": "hunter2",
            "ELEVENLABS_API_KEY=sk" "_abcdefabcdefabcdefabcdefabcdef12": "sk_abcdef",
            "Authorization: Bearer abc.def.ghi": "abc.def",
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig": "eyJhbGci",
            "https://x.test/cb?code=4/0AbCdEf&state=1": "4/0AbCdEf",
            "010 9876-5432": "9876",
            "a@b.co": "a@b.co",
            "0123456789abcdef0123456789abcdef": "0123456789abcdef0123",
        }
        for src, leak in cases.items():
            self.assertNotIn(leak, heal.redact(src), src)
        self.assertEqual(heal.redact("whisper-server 3.12.13 ready"), "whisper-server 3.12.13 ready")
        self.assertNotIn("abcDEF123", heal.redact("client_id GOCSPX-abcDEF123_xyz"))
        self.assertNotIn("Zm9vYmFyYmF6", heal.redact("blob Zm9vYmFyYmF6cXV4cXV1eHh4eHh4eA"))  # 30 chars
        self.assertIn("<number>", heal.redact("tel:01012345678"))
        self.assertIn("<number>", heal.redact("x+12025550178y"))
        line = "2026-12-05 22:40:05 routing at start 127.0.0.1:8765 call +1 202-1234-5678"
        out = heal.redact(line)
        self.assertTrue(out.startswith("2026-12-05 22:40:05 routing"), out)
        self.assertIn("127.0.0.1", out)
        self.assertNotIn("1234-5678", out)
        self.assertIn("2026-12-06T02:00:00+09:00", heal.redact('{"at": "2026-12-06T02:00:00+09:00"}'))

    def test_email_redos_bounded_and_long_lines_cut(self):
        evil = "a" * 50000 + "@" + "b." * 20000
        t0 = time.monotonic()
        out = heal.redact(evil)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertLessEqual(len(out), heal.LINE_MAX + 10)

    def test_error_field_redacted(self):
        heal.incident("whisper", "action", "kickstart", error="failed token=supersecret99 for me@example.com")
        text = heal.INCIDENTS.read_text()
        self.assertNotIn("supersecret99", text)
        self.assertNotIn("me@example.com", text)

    def test_tail_lines_ignores_symlink(self):
        target = self.t / "secret.txt"
        target.write_text("x\n")
        (self.t / "link.log").symlink_to(target)
        self.assertEqual(heal.tail_lines(self.t / "link.log"), [])


class InprocessTests(Base):
    def test_recover_lines_harvested_once_and_tier2_when_many(self):
        log = self.t / "brain.log"
        log.write_text("2026-12-06 01:00:00 recover: old history, ignored on the first run\n")
        skip = {"brain", "session", "whisper", "holodesk", "google", "disk"}
        self.run_heal(skip=skip)
        self.assertEqual([i for i in self.incidents() if i["kind"] == "recovered"], [])
        with open(log, "a") as f:
            f.write("2026-12-07 01:00:00 hello\n2026-12-07 01:00:01 recover: claude session restarted token=abcdef123456\n")
        self.run_heal(skip=skip)
        self.run_heal(skip=skip)  # same content: not counted twice
        rec = [i for i in self.incidents() if i["kind"] == "recovered"]
        self.assertEqual(len(rec), 1)
        self.assertNotIn("abcdef123456", rec[0]["detail"])
        with open(log, "a") as f:
            for i in range(5):
                f.write(f"2026-12-07 01:0{i}:00 recover: transient API error (overloaded); retrying\n")
        self.run_heal(skip=skip)
        self.assertEqual(len([i for i in self.incidents() if i["kind"] == "recovered"]), 6)
        self.assertEqual(len(list(heal.REPORTS_DIR.glob("*-inprocess.md"))), 1)
        self.assertEqual(len(self.env.notes), 1)


class SummaryTests(Base):
    def test_summary_ko(self):
        self.assertIn("고장 기록이 없어요", heal.summary_ko(path=heal.INCIDENTS))
        heal.incident("whisper", "result", "recovered", ok=True)
        heal.incident("whisper", "result", "still broken", ok=False)
        heal.incident("google", "flag", "401 token=secretvalue")
        s = heal.summary_ko(path=heal.INCIDENTS)
        self.assertIn("음성 인식(whisper)", s)
        self.assertIn("자동 복구 1번", s)
        self.assertIn("복구 실패 1번", s)
        self.assertIn("구글 연결", s)
        self.assertNotIn("secretvalue", s)
        self.assertNotIn("secretvalue", heal.INCIDENTS.read_text())  # redacted on write too


class CtlTests(Base):
    def setUp(self):
        super().setUp()
        import ctl
        self.ctl = ctl
        self.spawned = []
        self.c = ctl.Ctl(brain=None, log=lambda m: None, runner=lambda a: None, spawn=self.spawned.append)

    def test_sys_incidents_read_only(self):
        heal.incident("whisper", "result", "recovered", ok=True)
        self.assertIn("sys.incidents", self.ctl.READ_ONLY)
        r = self.c.handle('<ctl op="sys.incidents"/>', tainted=True)[0]
        self.assertTrue(r["ok"])
        self.assertIn("whisper", r["say"])

    def test_sys_fix_spawns_from_brain_and_refused_when_tainted(self):
        self.assertIn("sys.fix", self.ctl.MUTATING)
        r = self.c.handle('<ctl op="sys.fix"/>', tainted=True)[0]
        self.assertFalse(r["ok"])
        self.assertEqual(self.spawned, [])
        r = self.c.handle('<ctl op="sys.fix"/>', tainted=False)[0]
        self.assertTrue(r["ok"])
        argv = self.spawned[0]
        self.assertEqual(argv[-2:], ["fix", "--from-brain"])
        self.assertTrue(argv[1].endswith("brain/ops.py"))
        r = self.c.handle('<ctl op="sys.fix"/>', tainted=False)[0]  # rate limit: once per 5 min
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.spawned), 1)
        self.assertTrue(heal.sys_fix_allowed(now=time.time() + heal.SYS_FIX_MIN_GAP_S + 1))


class OpsHooksTests(Base):
    def test_watchdog_calls_heal(self):
        calls = []
        rep = ops.watchdog(lc=lambda l: li(), bootstrap=lambda l: (True, ""), brain_probe=lambda: {"busy": False},
                           state_path=self.t / "wd.json", log_path=self.t / "wd.log", agents_dir=self.t,
                           heal_fn=lambda: calls.append(1) or [{"component": "x", "status": "ok"}])
        self.assertEqual(calls, [1])
        self.assertEqual(rep["heal"][0]["status"], "ok")


@unittest.skipUnless(Path(ops.GIT).exists(), "git not installed")
class CodeRepoTests(Base):
    def setUp(self):
        super().setUp()
        r = self.root = self.t / "haetae"
        for d in ("brain/workspace/memory", "openjarvis/src", "holodesk/data", "holodesk/vendor/models", "brain/.omc/state",
                  "brain/__pycache__", ".claude"):
            (r / d).mkdir(parents=True)
        files = {"brain/heal.py": "print(1)\n", "bin/haetae": "#!/bin/sh\n", ".env": "KEY=1\n", ".env.local": "x\n",
                 "brain/workspace/memory/facts.md": "사실\n", "openjarvis/src/a.py": "x\n", "holodesk/data/usage.json": "{}",
                 "holodesk/vendor/models/m.bin": "x", "holodesk/vendor/SHA256SUMS": "abc  m.bin\n",
                 "brain/.omc/state/hud-stdin-cache.json": "{}", "brain/__pycache__/x.pyc": "x",
                 ".claude/settings.local.json": "{}", ".gitignore": ".env\n",
                 "brain/config/leak.txt": "ELEVENLABS_API_KEY=sk_" + "a1" * 20 + "\n",
                 "brain/notes.py": "# mentions token budgets, fine\n"}
        for k, v in files.items():
            (r / k).parent.mkdir(parents=True, exist_ok=True)
            (r / k).write_text(v)
        self.gd = self.t / "state" / "haetae-code.git"

    def files(self):
        return set(ops.git(self.root, "ls-files", git_dir=self.gd).stdout.split())

    def test_code_snapshot_excludes_upstream_vault_secrets(self):
        res = ops.code_backup(self.root, self.gd)
        self.assertTrue(res["committed"], res)
        self.assertEqual(self.files(), {"bin/haetae", "brain/heal.py", "brain/notes.py", "holodesk/vendor/SHA256SUMS"})
        self.assertEqual(res["secret_like"], ["brain/config/leak.txt"])
        self.assertFalse((self.root / ".git").exists())
        self.assertEqual(stat.S_IMODE(self.gd.stat().st_mode), 0o700)
        self.assertEqual(ops.git(self.root, "remote", git_dir=self.gd).stdout.strip(), "")
        self.assertEqual(ops.git(self.root, "log", "-1", "--format=%ae", git_dir=self.gd).stdout.strip(), "noreply@localhost")

    def test_pre_push_hook_exits_1(self):
        ops.code_backup(self.root, self.gd)
        hook = self.gd / "hooks" / "pre-push"
        self.assertEqual(subprocess.run([str(hook)], capture_output=True).returncode, 1)
        bare = self.t / "target.git"
        subprocess.run([ops.GIT, "init", "-q", "--bare", str(bare)], check=True)
        r = subprocess.run([ops.GIT, f"--git-dir={self.gd}", "push", str(bare), "main"], capture_output=True, text=True,
                           env=ops._git_env())
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(ops.git(bare, "rev-list", "--all", git_dir=bare, check=False).stdout.strip(), "")

    def test_refuses_with_remote(self):
        ops.code_backup(self.root, self.gd)
        ops.git(self.root, "remote", "add", "o", "https://example.invalid/x.git", git_dir=self.gd)
        (self.root / "brain" / "heal.py").write_text("print(2)\n")
        self.assertIn("remote", ops.code_backup(self.root, self.gd)["error"])


if __name__ == "__main__":
    unittest.main()
