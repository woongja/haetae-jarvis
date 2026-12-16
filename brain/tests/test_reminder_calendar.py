"""Calendar-relative reminder ("회의 10분 전") end to end, with nothing sent and no network.

Pipeline under test:
  google_fetch.fetch_calendar (Google API stubbed with a fixture) -> render() inbox snapshot
  -> [the brain reads '오늘 일정' and subtracts 10 min: an LLM step, workspace/CLAUDE.md:127]
  -> brain.handle_reminders(<reminder at=... reason="회의 10분 전"/>, tools with the inbox Read)
  -> reminders.tick() at the fire time with a stub sender (no iMessage, no TTS, no notify).

The LLM arithmetic is NOT exercised by code; `brain_subtracts()` below stands in for it, so this test
proves the deterministic parts: the time the snapshot shows (UTC -> KST), the fire minute, and the
exact Korean text. Because the brain must Read the inbox to find the meeting, the reminder is
stored with source "mail" and the text carries callreq.PREFIX_MAIL.

Run: python3 -m unittest discover -s brain/tests -p 'test_reminder_calendar.py'   (stdlib only)
"""

import datetime as dt
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import brain as B  # noqa: E402
import callreq  # noqa: E402
import google_fetch as G  # noqa: E402
import reminders as R  # noqa: E402

KST = R.KST
ASKED = dt.datetime(2026, 12, 7, 9, 0, 5, tzinfo=KST)  # user asks at 09:00 KST

FIXTURE = {
    "calendarList": {"items": [{"id": "primary", "summary": "내 캘린더", "selected": True}]},
    "events": {"items": [
        {"summary": "팀 회의", "start": {"dateTime": "2026-12-07T05:00:00Z"}, "end": {"dateTime": "2026-12-07T06:00:00Z"}},
        {"summary": "연차", "start": {"date": "2026-12-07"}, "end": {"date": "2026-12-08"}},
        {"summary": "취소된 약속", "status": "cancelled", "start": {"dateTime": "2026-12-07T16:00:00+09:00"}},
    ]},
}


def fake_call(cred, url, params=None):
    assert cred == "gcalendar.json"
    return FIXTURE["calendarList"] if url.endswith("/calendarList") else FIXTURE["events"]


def brain_subtracts(snapshot: str, title: str, minutes: int) -> str:
    """Stand-in for the brain's step: find the event in '오늘 일정', subtract minutes, emit the tag."""
    date = re.search(r"^## 오늘 일정 \((\d{4}-\d{2}-\d{2})\)", snapshot, re.M).group(1)
    hhmm = re.search(r'^- (\d{2}:\d{2}) \| 제목 "' + re.escape(title) + '"', snapshot, re.M).group(1)
    start = dt.datetime.fromisoformat(f"{date}T{hhmm}")
    at = start - dt.timedelta(minutes=minutes)
    return f'네, 회의 {minutes}분 전에 알려드릴게요.<reminder at="{at:%Y-%m-%dT%H:%M}" reason="회의 {minutes}분 전"/>'


class CalendarReminder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.saved = {k: getattr(R, k) for k in ("STATE_DIR", "STORE", "LOCKFILE", "DRYRUN_FLAG", "DRYRUN_LOG", "VIEW", "HUD")}
        self.csaved = {k: getattr(callreq, k) for k in ("STATE_DIR", "QUEUE", "HUD", "ENABLED")}
        self.gcall = G.call
        R.STATE_DIR, R.STORE, R.LOCKFILE = t, t / "reminders.jsonl", t / "reminders.lock"
        R.DRYRUN_FLAG, R.DRYRUN_LOG = t / "reminders.dryrun", t / "reminders.dryrun.log"
        R.VIEW, R.HUD = t / "view" / "reminders.md", t / "hud" / "reminders.json"
        callreq.STATE_DIR, callreq.QUEUE = t, t / "call_requests.jsonl"
        callreq.HUD, callreq.ENABLED = t / "requests.json", t / "callreq.enabled"
        G.call = fake_call
        self.sent, self.logs = [], []
        self.blog = B.log
        B.log = self.logs.append
        # the real sinks must never be reached
        self.real_send = callreq.send_imessage
        callreq.send_imessage = lambda *a, **k: self.fail("real iMessage sender called")

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(R, k, v)
        for k, v in self.csaved.items():
            setattr(callreq, k, v)
        G.call = self.gcall
        B.log = self.blog
        callreq.send_imessage = self.real_send
        self.tmp.cleanup()

    def sender(self, text):
        self.sent.append(text)
        return True, "stub"

    def snapshot(self) -> str:
        cal = G.fetch_calendar(ASKED)
        return G.render(ASKED, cal, [], 0, [], {})

    def test_snapshot_shows_meeting_in_kst(self):
        snap = self.snapshot()
        self.assertIn('- 14:00 | 제목 "팀 회의"', snap)       # 05:00Z -> 14:00 KST
        self.assertIn('- 종일 | 제목 "연차"', snap)
        self.assertNotIn("취소된 약속", snap)

    def test_fires_ten_minutes_before_with_korean_text(self):
        raw = brain_subtracts(self.snapshot(), "팀 회의", 10)
        inbox_read = [{"name": "Read", "input": '{"file_path": ".../inbox/google-2026-12-07.md"}', "ext": True}]
        self.assertTrue(B.input_touches_external("Read", {"file_path": "/x/brain/workspace/inbox/google-2026-12-07.md"}))
        orig_now = R.now_kst
        R.now_kst = lambda: ASKED
        try:
            res = B.handle_reminders(raw, inbox_read, external=False)
        finally:
            R.now_kst = orig_now
        self.assertEqual(len(res["added"]), 1, res)
        self.assertEqual(res["added"][0]["at"], "2026-12-07T13:50")
        self.assertEqual(R.strip_tags(raw), "네, 회의 10분 전에 알려드릴게요.")  # tag never spoken

        self.assertEqual(R.tick(dt.datetime(2026, 12, 7, 13, 49, 59, tzinfo=KST), sender=self.sender, log=self.logs.append), [])
        self.assertEqual(self.sent, [])
        fired = R.tick(dt.datetime(2026, 12, 7, 13, 50, 0, tzinfo=KST), sender=self.sender, log=self.logs.append)
        self.assertEqual(len(fired), 1)
        self.assertFalse(fired[0]["late"])
        self.assertEqual(self.sent, ["자비스 알림: [메일·일정 기반] 회의 10분 전"])
        greet = [i["reason"] for i in callreq.pending()]
        self.assertEqual(greet, ["알림: [메일·일정 기반] 회의 10분 전"])  # read at the next phone greeting
        R.tick(dt.datetime(2026, 12, 7, 13, 51, tzinfo=KST), sender=self.sender, log=self.logs.append)
        self.assertEqual(len(self.sent), 1)  # never twice

    def test_user_typed_time_without_inbox_has_no_prefix(self):
        res = R.handle('<reminder at="2026-12-07T13:50" reason="회의 10분 전"/>', "user", log=self.logs.append, now=ASKED)
        self.assertEqual(len(res["added"]), 1)
        R.tick(dt.datetime(2026, 12, 7, 13, 50, tzinfo=KST), sender=self.sender, log=self.logs.append)
        self.assertEqual(self.sent, ["자비스 알림: 회의 10분 전"])

    def test_utc_offset_tag_fires_at_same_kst_minute(self):
        res = R.handle('<reminder at="2026-12-07T04:50Z" reason="회의 10분 전"/>', "user", log=self.logs.append, now=ASKED)
        self.assertEqual(res["added"][0]["at"], "2026-12-07T13:50")

    def test_meeting_closer_than_offset_is_rejected(self):
        late_ask = dt.datetime(2026, 12, 7, 13, 55, tzinfo=KST)  # meeting at 14:00, "10분 전" already past
        res = R.handle(brain_subtracts(self.snapshot(), "팀 회의", 10), "mail", log=self.logs.append, now=late_ask)
        self.assertEqual(res["added"], [])
        self.assertIn("이미 지난 시각", res["rejected"][0])

    def test_mac_asleep_fires_late_with_note(self):
        R.handle('<reminder at="2026-12-07T13:50" reason="회의 10분 전"/>', "user", log=self.logs.append, now=ASKED)
        R.tick(dt.datetime(2026, 12, 7, 13, 58, tzinfo=KST), sender=self.sender, log=self.logs.append)
        self.assertEqual(self.sent, ["자비스 알림 (늦은 알림): 회의 10분 전"])

    def test_brain_rule_still_documented(self):
        rules = (Path(B.__file__).parent / "workspace" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("회의 10분 전", rules)
        self.assertIn("10분을 뺀다", rules)


if __name__ == "__main__":
    unittest.main()
