"""Tests for the unlock-triggered morning briefing rule (brain/wake.py). Clock, sleep and the brief
call are stubbed; state lives in a temp dir; nothing is spoken.

Run: python3 -m unittest discover -s brain/tests -p 'test_wake.py'   (stdlib only)
"""

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wake as W  # noqa: E402

KST = W.KST


def k(day, h, m=0):
    return dt.datetime(2026, 12, day, h, m, tzinfo=KST)


class Rule(unittest.TestCase):
    def test_window_edges(self):
        self.assertEqual(W.should_brief(k(6, 4, 59), None), (False, "before-window"))
        self.assertTrue(W.should_brief(k(6, 5, 0), None)[0])
        self.assertTrue(W.should_brief(k(6, 12, 59), None)[0])
        self.assertEqual(W.should_brief(k(6, 13, 0), None), (False, "after-window"))

    def test_once_per_day(self):
        self.assertEqual(W.should_brief(k(6, 8), "2026-12-06"), (False, "already-briefed-today"))
        self.assertTrue(W.should_brief(k(6, 8), "2026-12-05")[0])  # yesterday's date never blocks

    def test_timezone(self):
        utc = dt.timezone.utc
        # 22:00 UTC Dec 5 = 07:00 KST Dec 6 -> in window, and the day is Dec 6
        t = dt.datetime(2026, 12, 5, 22, 0, tzinfo=utc)
        self.assertTrue(W.should_brief(t, "2026-12-05")[0])
        self.assertFalse(W.should_brief(t, "2026-12-06")[0])
        # 03:00 UTC = 12:00 KST in window; 04:00 UTC = 13:00 KST out; 19:00 UTC = 04:00 KST out
        self.assertTrue(W.should_brief(dt.datetime(2026, 12, 6, 3, 0, tzinfo=utc), None)[0])
        self.assertFalse(W.should_brief(dt.datetime(2026, 12, 6, 4, 0, tzinfo=utc), None)[0])
        self.assertFalse(W.should_brief(dt.datetime(2026, 12, 5, 19, 0, tzinfo=utc), None)[0])

    def test_attempt_cap(self):
        self.assertEqual(W.should_brief(k(6, 8), None, W.MAX_ATTEMPTS), (False, "max-attempts"))


class Controller(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = W.State(Path(self.tmp.name))
        self.clock = [k(6, 7, 30)]
        self.calls = 0
        self.rc = 0
        self.slept = []

    def waker(self, **kw):
        def brief():
            self.calls += 1
            return self.rc
        return W.Waker(self.state, now_fn=lambda: self.clock[0], sleep_fn=self.slept.append,
                       brief_fn=brief, **kw)

    def test_first_unlock_briefs_once(self):
        w = self.waker()
        self.assertIn("briefed", w.on_unlock("notification"))
        self.assertEqual(self.slept, [W.SETTLE_S])
        self.assertEqual(self.state.last_date(), "2026-12-06")
        self.assertIn("already-briefed-today", w.on_unlock("poll"))
        self.assertEqual(self.calls, 1)

    def test_next_day_briefs_again(self):
        w = self.waker()
        w.on_unlock("a")
        self.clock[0] = k(7, 9)
        self.assertIn("briefed", w.on_unlock("a"))
        self.assertEqual(self.calls, 2)

    def test_after_window_skips_and_logs_once(self):
        self.clock[0] = k(6, 14)
        w = self.waker()
        self.assertIn("after-window", w.on_unlock("notification"))
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.state.skip_date(), "2026-12-06")
        self.assertFalse(self.state.last_date())

    def test_skip_does_not_block_tomorrow(self):
        self.clock[0] = k(6, 14)
        w = self.waker()
        w.on_unlock("x")
        self.clock[0] = k(7, 6)
        self.assertIn("briefed", w.on_unlock("x"))

    def test_before_window_no_brief(self):
        self.clock[0] = k(6, 3)
        self.assertIn("before-window", self.waker().on_unlock("x"))
        self.assertEqual(self.calls, 0)

    def test_failure_not_marked_and_capped(self):
        self.rc = 3
        w = self.waker()
        for _ in range(W.MAX_ATTEMPTS):
            self.assertIn("failed", w.on_unlock("x"))
        self.assertFalse(self.state.last_date())
        self.assertIn("max-attempts", w.on_unlock("x"))
        self.assertEqual(self.calls, W.MAX_ATTEMPTS)

    def test_retry_after_failure_then_success(self):
        self.rc = 3
        w = self.waker()
        w.on_unlock("x")
        self.rc = 0
        self.assertIn("briefed", w.on_unlock("x"))
        self.assertEqual(self.state.last_date(), "2026-12-06")

    def test_dry_run_writes_nothing(self):
        w = self.waker(dry_run=True)
        self.assertIn("would brief", w.on_unlock("x"))
        self.assertEqual((self.calls, self.slept), (0, []))
        self.assertFalse(self.state.last_date())
        self.assertFalse(self.state.attempts_for("2026-12-06"))

    def test_relocked_during_settle(self):
        w = self.waker(locked_fn=lambda: True)
        self.assertIn("after settle", w.on_unlock("x"))
        self.assertEqual(self.calls, 0)

    def test_manual_brief_today_blocks(self):
        # brief.py writes brief-last.json after real playback (also via `haetae brief --now`)
        self.state.played.write_text('{"date": "2026-12-06"}')
        self.assertIn("already-briefed-today", self.waker().on_unlock("x"))
        self.assertEqual(self.calls, 0)

    def test_manual_brief_today_beats_older_last_date(self):
        self.state.set_last("2026-12-05")  # yesterday
        self.state.played.write_text('{"date": "2026-12-06"}')
        self.assertEqual(self.state.last_date(), "2026-12-06")
        self.assertIn("already-briefed-today", self.waker().on_unlock("x"))
        self.assertEqual(self.calls, 0)

    def test_display_asleep_after_settle_blocks(self):
        w = self.waker(locked_fn=lambda: True)  # not_ready covers display asleep
        self.assertIn("display asleep", w.on_unlock("wake"))
        self.assertFalse(self.state.attempts_for("2026-12-06"))

    def test_brief_exception_is_failure(self):
        w = W.Waker(self.state, now_fn=lambda: self.clock[0], sleep_fn=lambda s: None,
                    brief_fn=lambda: 1 / 0)
        self.assertIn("failed", w.on_unlock("x"))
        self.assertFalse(self.state.last_date())


class RunBrief(unittest.TestCase):
    def test_timeout_kills_process_group_and_ticks(self):
        import os, time
        d = tempfile.mkdtemp()
        pidf = os.path.join(d, "gc.pid")
        # parent spawns a grandchild sleeper (like run_job -> uv -> python) then waits
        cmd = ["sh", "-c", f"sleep 60 & echo $! > {pidf}; wait"]
        ticks = []
        t0 = time.monotonic()
        rc = W.run_brief(cmd=cmd, timeout=2.5, tick=lambda: ticks.append(1))
        self.assertEqual(rc, -9)
        self.assertLess(time.monotonic() - t0, 12)
        self.assertGreaterEqual(len(ticks), 1)
        gc = int(open(pidf).read())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(gc, 0)

    def test_exit_code_passthrough(self):
        self.assertEqual(W.run_brief(cmd=["sh", "-c", "exit 3"], timeout=10), 3)
        self.assertEqual(W.run_brief(cmd=["true"], timeout=10), 0)


if __name__ == "__main__":
    unittest.main()
