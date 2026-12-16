"""Tests for timed reminders (brain/reminders.py) and the daemon's tag handling. Nothing is sent,
and no real state is touched (every path is redirected to a temp dir).

Run: python3 -m unittest discover -s brain/tests -p 'test_reminders.py'   (stdlib only)
"""

import datetime as dt
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import callreq  # noqa: E402
import reminders as R  # noqa: E402

KST = R.KST
NOW = dt.datetime(2026, 12, 5, 17, 30, 15, tzinfo=KST)


def at(**kw):
    return R.fmt_at(NOW + dt.timedelta(**kw))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.saved = {k: getattr(R, k) for k in ("STATE_DIR", "STORE", "LOCKFILE", "DRYRUN_FLAG", "DRYRUN_LOG", "VIEW", "HUD")}
        self.csaved = {k: getattr(callreq, k) for k in ("STATE_DIR", "QUEUE", "HUD", "ENABLED")}
        R.STATE_DIR, R.STORE, R.LOCKFILE = t, t / "reminders.jsonl", t / "reminders.lock"
        R.DRYRUN_FLAG, R.DRYRUN_LOG = t / "reminders.dryrun", t / "reminders.dryrun.log"
        R.VIEW, R.HUD = t / "view" / "reminders.md", t / "hud" / "reminders.json"
        callreq.STATE_DIR, callreq.QUEUE = t, t / "call_requests.jsonl"
        callreq.HUD, callreq.ENABLED = t / "requests.json", t / "callreq.enabled"
        self.sent = []
        self.logs = []

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(R, k, v)
        for k, v in self.csaved.items():
            setattr(callreq, k, v)
        self.tmp.cleanup()

    def sender(self, text):
        self.sent.append(text)
        return True, "sent"

    def tick(self, now):
        return R.tick(now, sender=self.sender, log=self.logs.append)


class Parse(Base):
    def test_extract_selfclosing_paired_and_order(self):
        t = ('네.<reminder at="2026-12-05T18:00" reason="회의"/>중간'
             '<reminder at="2026-12-06T09:00" reason="논문 마감"></reminder>끝')
        self.assertEqual(R.extract(t), [{"at": "2026-12-05T18:00", "reason": "회의"},
                                        {"at": "2026-12-06T09:00", "reason": "논문 마감"}])
        self.assertEqual(R.strip_tags(t), "네.중간끝")  # self-closing must not swallow the text after it

    def test_cancel_tags_and_no_confusion_with_reminder(self):
        t = '확인<reminder_cancel id="AB12cd34"/><reminder at="x" reason="y"/>'
        self.assertEqual(R.extract_cancels(t), ["ab12cd34"])
        self.assertEqual(len(R.extract(t)), 1)  # reminder_cancel is not a reminder
        self.assertEqual(R.strip_tags(t), "확인")

    def test_no_tag(self):
        self.assertEqual(R.extract("그냥 답"), [])
        self.assertEqual(R.strip_tags("그냥 답"), "그냥 답")

    def test_parse_at_is_seoul_local(self):
        d = R.parse_at("2026-12-06T09:00")
        self.assertEqual(d.utcoffset(), dt.timedelta(hours=9))
        self.assertEqual(d.astimezone(dt.timezone.utc).hour, 0)
        self.assertEqual(R.parse_at("2026-12-06 09:00:45"), d)  # space, seconds floored

    def test_parse_at_explicit_offset_converted(self):
        self.assertEqual(R.parse_at("2026-12-06T00:00Z"), R.parse_at("2026-12-06T09:00"))
        self.assertEqual(R.parse_at("2026-12-06T09:00+09:00"), R.parse_at("2026-12-06T09:00"))
        self.assertEqual(R.parse_at("2026-12-05T20:00-05:00"), R.parse_at("2026-12-06T10:00"))

    def test_parse_at_garbage(self):
        for bad in ("", "내일 9시", "2026-13-01T09:00", "2026-12-06T25:00", "2026-12-06", "09:00", "2026-02-30T09:00"):
            self.assertIsNone(R.parse_at(bad), bad)


class Validate(Base):
    def test_ok_and_stored_0600(self):
        item, why = R.add(at(hours=2), "논문 마감", "user", now=NOW)
        self.assertEqual(why, "")
        self.assertEqual(item["status"], "pending")
        self.assertEqual(stat.S_IMODE(os.stat(R.STORE).st_mode), 0o600)
        self.assertEqual(json.loads(R.STORE.read_text().splitlines()[0])["id"], item["id"])

    def test_past_rejected_current_minute_ok(self):
        self.assertIsNone(R.add(at(minutes=-10), "x", now=NOW)[0])
        self.assertIsNotNone(R.add(at(seconds=-10), "방금", now=NOW)[0])  # current minute still ok

    def test_over_one_year_rejected(self):
        self.assertIsNone(R.add(at(days=366), "x", now=NOW)[0])
        self.assertIsNotNone(R.add(at(days=364), "x", now=NOW)[0])

    def test_bad_format_and_empty_reason(self):
        self.assertIn("형식", R.add("내일", "x", now=NOW)[1])
        self.assertIn("비었", R.add(at(hours=1), "  <b></b> ", now=NOW)[1])

    def test_sanitize_applied(self):
        item, _ = R.add(at(hours=1), "줄\n바꿈‮<b>태그</b>\x07" + "가" * 300, now=NOW)
        self.assertNotIn("\n", item["reason"])
        self.assertNotIn("<b>", item["reason"])
        self.assertNotIn("‮", item["reason"])
        self.assertLessEqual(len(item["reason"]), callreq.MAX_REASON)

    def test_source_prefix_labels(self):
        self.assertTrue(R.add(at(hours=1), "a", "mail", now=NOW)[0]["reason"].startswith(callreq.PREFIX_MAIL))
        self.assertTrue(R.add(at(hours=1), "b", "work", now=NOW)[0]["reason"].startswith(callreq.PREFIX_WORK))
        self.assertEqual(R.add(at(hours=1), "c", "user", now=NOW)[0]["reason"], "c")

    def test_dedup_same_minute_same_reason(self):
        self.assertIsNotNone(R.add(at(hours=1), "회의", now=NOW)[0])
        item, why = R.add(at(hours=1), "회의!", now=NOW)  # punctuation-insensitive
        self.assertIsNone(item)
        self.assertIn("이미", why)
        self.assertIsNotNone(R.add(at(hours=2), "회의", now=NOW)[0])  # other time is fine
        self.assertIsNotNone(R.add(at(hours=1), "다른 일", now=NOW)[0])
        self.assertEqual(len(R.pending()), 3)

    def test_max_pending_200(self):
        for n in range(R.MAX_PENDING):
            self.assertIsNotNone(R.add(at(hours=1, minutes=n), f"r{n}", now=NOW)[0], n)
        item, why = R.add(at(days=2), "넘침", now=NOW)
        self.assertIsNone(item)
        self.assertIn("200", why)


class CancelAndHandle(Base):
    def test_cancel_pending_only(self):
        item, _ = R.add(at(hours=1), "취소할 일", now=NOW)
        self.assertEqual(R.cancel(item["id"])["status"], "cancelled")
        self.assertIsNone(R.cancel(item["id"]))  # already cancelled
        self.assertEqual(R.pending(), [])
        self.assertEqual(self.tick(NOW + dt.timedelta(hours=2)), [])  # cancelled never fires

    def test_cancel_unknown_bad_and_ambiguous(self):
        self.assertIsNone(R.cancel("deadbeef"))
        self.assertIsNone(R.cancel("../../x"))
        self.assertIsNone(R.cancel(""))
        a, _ = R.add(at(hours=1), "a", now=NOW)
        b, _ = R.add(at(hours=2), "b", now=NOW)
        b["id"] = a["id"][:4] + "ffff"  # force a shared 4-char prefix
        items = R._read()
        items[-1]["id"] = b["id"]
        R._save(items)
        self.assertIsNone(R.cancel(a["id"][:4]))

    def test_handle_adds_rejects_cancels(self):
        first, _ = R.add(at(hours=5), "옛 알림", now=NOW)
        raw = (f'알겠습니다.<reminder at="{at(hours=1)}" reason="3시 회의"/>'
               f'<reminder at="2020-01-01T00:00" reason="과거"/>'
               f'<reminder_cancel id="{first["id"]}"/>')
        res = R.handle(raw, "user", log=self.logs.append, now=NOW)
        self.assertEqual(len(res["added"]), 1)
        self.assertEqual(len(res["rejected"]), 1)
        self.assertEqual(res["cancelled"], [first["id"]])
        self.assertEqual([i["reason"] for i in R.pending()], ["3시 회의"])

    def test_view_and_hud_written(self):
        R.add(at(hours=3), "세 번째", now=NOW)
        R.add(at(hours=1), "첫 번째", now=NOW)
        R.add(at(hours=2), "두 번째", now=NOW)
        R.add(at(hours=4), "네 번째", now=NOW)
        view = R.VIEW.read_text()
        self.assertIn("trust: daemon", view)
        self.assertLess(view.index("첫 번째"), view.index("두 번째"))
        hud = json.loads(R.HUD.read_text())
        self.assertEqual(hud["pending"], 4)
        self.assertEqual([u["reason"] for u in hud["upcoming"]], ["첫 번째", "두 번째", "세 번째"])


class Firing(Base):
    def test_fires_once_at_time_not_before(self):
        R.add(at(minutes=10), "회의", now=NOW)
        self.assertEqual(self.tick(NOW + dt.timedelta(minutes=9, seconds=40)), [])
        self.assertEqual(self.sent, [])
        fired = self.tick(NOW + dt.timedelta(minutes=10))
        self.assertEqual(len(fired), 1)
        self.assertEqual(self.sent, ["자비스 알림: 회의"])
        self.assertEqual(self.tick(NOW + dt.timedelta(minutes=11)), [])  # never twice
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(R.all_items()[0]["status"], "fired")

    def test_greeting_queue_gets_it(self):
        R.add(at(minutes=1), "논문 마감", now=NOW)
        self.tick(NOW + dt.timedelta(minutes=2, seconds=0))
        reasons = [i["reason"] for i in callreq.pending()]
        self.assertEqual(reasons, ["알림: 논문 마감"])

    def test_missed_while_asleep_late_note_under_12h(self):
        R.add(at(hours=1), "아침 약", now=NOW)
        self.tick(NOW + dt.timedelta(hours=1, minutes=30))  # woke 30 min late
        self.assertEqual(self.sent, ["자비스 알림 (늦은 알림): 아침 약"])
        self.assertTrue(R.all_items()[0]["late"])
        self.assertEqual([i["reason"] for i in callreq.pending()], ["늦은 알림: 아침 약"])

    def test_missed_over_12h_marked_not_sent(self):
        R.add(at(hours=1), "너무 늦음", now=NOW)
        self.tick(NOW + dt.timedelta(hours=1, minutes=1) + R.MISSED_AFTER)
        self.assertEqual(self.sent, [])
        self.assertEqual(R.all_items()[0]["status"], "missed")
        self.assertEqual(callreq.pending(), [])

    def test_on_time_within_tick_slack_is_not_late(self):
        R.add(at(minutes=5), "정각", now=NOW)
        self.tick(NOW + dt.timedelta(minutes=5, seconds=45))
        self.assertEqual(self.sent, ["자비스 알림: 정각"])

    def test_survives_restart_reload_from_file(self):
        R.add(at(hours=1), "재시작 후에도", now=NOW)
        # a "restart" = nothing in memory; a fresh tick reads the jsonl
        self.assertEqual(len(self.tick(NOW + dt.timedelta(hours=1))), 1)

    def test_failed_send_recorded_still_queued(self):
        R.add(at(minutes=1), "실패", now=NOW)
        R.tick(NOW + dt.timedelta(minutes=1), sender=lambda t: (False, "sending not enabled yet"), log=self.logs.append)
        it = R.all_items()[0]
        self.assertEqual(it["status"], "fired")
        self.assertIn("not enabled", it["send_error"])
        self.assertEqual(len(callreq.pending()), 1)  # still read at the next phone greeting

    def test_sender_exception_does_not_stop_others(self):
        R.add(at(minutes=1), "a", now=NOW)
        R.add(at(minutes=1), "b", now=NOW)
        calls = []

        def boom(text):
            calls.append(text)
            if len(calls) == 1:
                raise RuntimeError("osascript died")
            return True, "sent"
        R.tick(NOW + dt.timedelta(minutes=1), sender=boom, log=self.logs.append)
        self.assertEqual(len(calls), 2)

    def test_same_reason_two_times_both_reach_greeting(self):
        R.add(at(minutes=1), "물 마시기", now=NOW)
        R.add(at(minutes=2), "물 마시기", now=NOW)
        self.tick(NOW + dt.timedelta(minutes=3))
        self.assertEqual(len(callreq.pending()), 2)  # reminder queueing bypasses the 10-min dedup

    def test_dry_run_sink_sends_nothing(self):
        R.DRYRUN_FLAG.touch()
        R.add(at(minutes=1), "드라이런", now=NOW)
        self.tick(NOW + dt.timedelta(minutes=1))
        self.assertEqual(self.sent, [])
        self.assertEqual(callreq.pending(), [])
        self.assertIn("자비스 알림: 드라이런", R.DRYRUN_LOG.read_text())
        self.assertTrue(R.all_items()[0]["dry_run"])

    def test_next_wait_bounded(self):
        self.assertEqual(R.next_wait(NOW), R.TICK_S)
        R.add(at(seconds=100, minutes=0), "곧", now=NOW)
        self.assertLessEqual(R.next_wait(NOW), R.TICK_S)
        self.assertGreaterEqual(R.next_wait(NOW + dt.timedelta(hours=1)), 1.0)

    def test_run_loop_fires_and_stops(self):
        R.DRYRUN_FLAG.touch()
        R.add(R.fmt_at(R.now_kst()), "루프")  # current minute -> due immediately
        stop = threading.Event()
        th = threading.Thread(target=R.run_loop, args=(stop, self.logs.append), daemon=True)
        th.start()
        for _ in range(50):
            if R.DRYRUN_LOG.exists():
                break
            stop.wait(0.1)
        stop.set()
        th.join(5)
        self.assertFalse(th.is_alive())
        self.assertTrue(R.DRYRUN_LOG.exists())


class Cli(Base):
    def test_add_list_cancel(self):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        when = (R.now_kst() + dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(R.cli(["add", when, "CLI 알림"]), 0)
            self.assertEqual(R.cli(["list"]), 0)
        rid = R.pending()[0]["id"]
        self.assertIn("CLI 알림", out.getvalue())
        self.assertEqual(R.pending()[0]["source"], "cli")
        self.assertEqual(R.pending()[0]["reason"], "CLI 알림")  # no source prefix for the user's own CLI
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(R.cli(["cancel", rid]), 0)
            self.assertEqual(R.cli(["cancel", rid]), 1)
            self.assertEqual(R.cli(["add", "어제", "x"]), 1)
        self.assertEqual(R.pending(), [])


class DaemonTags(unittest.TestCase):
    def setUp(self):
        import brain
        self.brain = brain

    def run_chunks(self, chunks):
        f = self.brain.MemoryTagFilter()
        return "".join(f.feed(c) for c in chunks) + f.flush()

    def test_split_across_chunks(self):
        chunks = ["3시에 알려드릴게요.", "<remin", 'der at="2026-12-06T', '15:00" reason="회의"', "/>", " 끝."]
        self.assertEqual(self.run_chunks(chunks), "3시에 알려드릴게요. 끝.")

    def test_paired_split(self):
        chunks = ["네.<reminder", ' at="2026-12-06T15:00" reason="x"></remi', "nder> 끝."]
        self.assertEqual(self.run_chunks(chunks), "네. 끝.")

    def test_cancel_split_and_self_closing_does_not_swallow(self):
        self.assertEqual(self.run_chunks(["앞 <reminder_c", 'ancel id="ab12cd34"', "/>", " 뒤"]), "앞  뒤")
        self.assertEqual(self.run_chunks(['앞 <reminder at="x" reason="y"/>', " 뒤"]), "앞  뒤")

    def test_all_tags_together_and_plain_lt_kept(self):
        raw = ['a<memory source="user">f</memory>b<call_request reason="r"/>c<reminder at="x" reason="y"/>',
               '<reminder_cancel id="ab12"/>d 1 < 2']
        self.assertEqual(self.run_chunks(raw), "abcd 1 < 2")

    def test_text_field_stripped(self):
        raw = '답<memory source="user">f</memory><reminder at="x" reason="y"/><reminder_cancel id="ab12"/>'
        self.assertEqual(self.brain.reminders.strip_tags(self.brain.callreq.strip_tags(
            self.brain.MEMORY_TAG.sub("", raw))), "답")

    def test_source_labels(self):
        got = []
        orig = self.brain.reminders.handle
        self.brain.reminders.handle = lambda raw, source, log: got.append(source) or {}
        try:
            raw = '<reminder at="x" reason="r"/>'
            self.brain.handle_reminders(raw, [], False)
            self.brain.handle_reminders(raw, [{"name": "Read", "ext": True}], False)
            self.brain.handle_reminders(raw, [{"name": "WebSearch"}], False)   # own search: user (intent.py guards)
            self.brain.handle_reminders(raw, [{"name": "Agent"}], False)       # subagent: still work
            self.brain.handle_reminders(raw, [], True)
            self.brain.handle_reminders(raw, [], False, background=True)
            self.assertEqual(self.brain.handle_reminders("no tag", [], False), {})
        finally:
            self.brain.reminders.handle = orig
        self.assertEqual(got, ["user", "mail", "user", "work", "mail", "work"])


if __name__ == "__main__":
    unittest.main()
