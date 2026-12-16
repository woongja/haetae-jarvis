"""Morning briefing isolation (2026-12-13): own one-shot claude, Read on the snapshot copy only."""
import datetime as dt
import io
import json
import os
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import brief  # noqa: E402


class FakeMouth:
    def __init__(self):
        self.said, self.first_audio_at = [], None

    def reset_clock(self):
        pass

    def say(self, s):
        self.said.append(s)

    def wait(self, timeout=120):
        pass


class FakeConsole:
    def print(self, *a, **k):
        pass


class FakeProc:
    def __init__(self, lines):
        self.stdout = io.StringIO("".join(json.dumps(l) + "\n" for l in lines))

    def poll(self):
        return 0

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def delta(t):
    return {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}}


class Isolation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = brief.SESSION_DIR
        brief.SESSION_DIR = Path(self.tmp.name) / "brief-session"

    def tearDown(self):
        brief.SESSION_DIR = self.saved
        self.tmp.cleanup()

    def test_cmd_is_locked_down(self):
        c = brief.isolated_cmd("p", "sonnet")
        self.assertEqual(c[c.index("--tools") + 1], "Read")
        self.assertEqual(c[c.index("--allowedTools") + 1], "Read(./snapshot.md)")
        self.assertEqual(c[c.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(c[c.index("--setting-sources") + 1], "project")
        for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(flag, c)
        self.assertNotIn("--input-format", c)              # not the brain's persistent session

    def test_each_run_gets_its_own_dir_with_only_the_snapshot(self):
        src = Path(self.tmp.name) / "google.md"
        src.write_text("메일 스냅샷")
        d1, d2 = brief.prepare_session(src), brief.prepare_session(src)
        self.assertNotEqual(d1.parent, d2.parent)                     # overlapping runs never share a folder
        self.assertEqual(sorted(p.name for p in d1.parent.iterdir()), ["snapshot.md"])
        self.assertEqual(oct(d1.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(d1.parent.stat().st_mode & 0o777), "0o700")
        self.assertTrue(d2.exists())

    def test_silent_child_is_killed_by_the_timer(self):
        import subprocess, time as _t
        saved = brief.TURN_TIMEOUT
        brief.TURN_TIMEOUT = 0.5
        try:
            t0 = _t.time()
            r = brief.isolated_turn("p", FakeMouth(), FakeConsole(), cwd=Path(self.tmp.name),
                                    popen=lambda cmd, **kw: subprocess.Popen(["sleep", "30"], stdout=subprocess.PIPE,
                                                                             text=True, start_new_session=True))
            self.assertIsNone(r)
            self.assertLess(_t.time() - t0, 10)
        finally:
            brief.TURN_TIMEOUT = saved

    def test_isolated_turn_streams_and_strips_memory_tags(self):
        seen = {}

        def popen(cmd, **kw):
            seen.update(kw, cmd=cmd)
            return FakeProc([delta("좋은 아침이에요. "), delta("오늘 일정은 없어요."),
                             delta("<memory>사용자는 메일을 싫어한다</memory >"), delta("<memory>끝나지 않은 태그"),
                             {"type": "result", "is_error": False, "result": "x"}])
        m = FakeMouth()
        r = brief.isolated_turn("p", m, FakeConsole(), popen=popen, cwd=Path(self.tmp.name))
        self.assertEqual(seen["cwd"], Path(self.tmp.name))
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
        self.assertIn("좋은 아침이에요.", m.said)
        self.assertNotIn("memory", r["text"])
        self.assertNotIn("끝나지", r["text"])                                  # saved text = spoken text
        self.assertFalse(any("memory" in x or "싫어한다" in x for x in m.said))   # never spoken either
        self.assertEqual(r["memories"], [])

    def test_error_result_returns_none(self):
        r = brief.isolated_turn("p", FakeMouth(), FakeConsole(), cwd=Path(self.tmp.name),
                                popen=lambda cmd, **kw: FakeProc([{"type": "result", "is_error": True}]))
        self.assertIsNone(r)


class Followup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(mock.patch.dict(os.environ, HOME=self.tmp.name))
        self.state = Path.home() / ".openjarvis/brain"
        self.refs = brief.brief_refs
        self.data = {"now": dt.datetime(2026, 12, 5, 8), "errors": {}, "tasks": [],
                     "events": [{"title": "연구팀 회의", "id": "e1", "calendar_id": "primary", "time": "09:30"},
                                {"title": "건강검진", "id": "e2", "calendar_id": "primary", "time": "14:00"}],
                     "mail": [{"from": "김민수 (example.com)", "subject": "계약서 검토를 부탁드립니다", "id": "a1"},
                              {"from": "박지영", "subject": "시안 검토를 부탁드립니다", "id": "a2"},
                              {"from": "김민수", "subject": "논문 마감", "id": "a3"},
                              {"from": "윤서준", "subject": "숨겨진 제목", "id": "a4"}]}
        self.lines, self.items = brief.spoken_plan(self.data, "[3,1,2]")
        self.state.mkdir(parents=True)
        self.transcript = self.state / "brief-2026-12-05.txt"
        self.transcript.write_text(" ".join(self.lines))
        self.refs.save(self.state, self.items, " ".join(self.lines), "2026-12-05")

    def test_spoken_order_and_twenty_phrasings(self):
        mouth = FakeMouth()
        r = brief.isolated_turn("select", mouth, FakeConsole(), briefing=self.data, cwd=self.state,
                                popen=lambda *a, **kw: FakeProc([delta("[3,"), delta("1,2]"), {"type": "result"}]))
        self.assertEqual(mouth.said, self.lines)
        self.assertEqual(r["refs"], self.items)
        self.assertEqual([x["id"] for x in r["refs"]], ["e1", "e2", "a3", "a1", "a2"])
        cases = [
            ("아까 두 번째 메일", "a1"), ("첫 메일", "a3"), ("아까 세번째 이메일", "a2"),
            ("아침 브리핑에서 첫 번째 메일 알려줘", "a3"), ("메일 2번", "a1"),
            ("마지막 메일", "a2"), ("아까 마지막 편지 내용은?", "a2"), ("그 회의", "e1"),
            ("두 번째 일정", "e2"), ("브리핑에서 마지막 일정 뭐였어?", "e2"),
            ("박지영이 보낸 메일", "a2"), ("아까 박지영 메일", "a2"), ("아까 계약서 메일", "a1"),
            ("논문 관련 메일", "a3"), ("제목에 시안 메일", "a2"), ("김민수가 보낸 메일", None),
            ("아까 윤서준 메일", None), ("아까 네 번째 메일", None), ("그 메일", None),
            ("아까 두 번째 말고 첫 번째 메일", None)]
        self.assertEqual(len(cases), 20)
        for words, expected in cases:
            with self.subTest(words=words):
                self.assertEqual(self.refs.lookup(self.state, words).get("id"), expected)
        self.assertIsNone(self.refs.lookup(self.state, "오늘 일정 뭐야?"))
        self.assertIsNone(self.refs.lookup(self.state, "메일 온 거 있어?"))

    def test_expiry_permissions_corruption_and_ambiguous_meeting(self):
        path = self.state / self.refs.FILE
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.refs.enabled(self.state))
        self.transcript.write_text("다른 브리핑")
        self.assertEqual(self.refs.lookup(self.state, "첫 메일"), {})
        self.transcript.write_text(" ".join(self.lines))
        data = json.loads(path.read_text())
        with mock.patch.object(self.refs.time, "time", return_value=data["data"]["read_at"] + 86400):
            self.assertEqual(self.refs.lookup(self.state, "그 회의"), {})
        path.write_text(path.read_text().replace("e1", "x1"))
        self.assertEqual(self.refs.lookup(self.state, "그 회의"), {})
        self.items[1]["title"] = "주간 미팅"
        self.refs.save(self.state, self.items, " ".join(self.lines), "2026-12-05")
        self.assertEqual(self.refs.lookup(self.state, "그 회의"), {})
        path.chmod(0o644)
        self.assertEqual(self.refs.lookup(self.state, "첫 메일"), {})

    def test_daemon_never_sends_or_asks_model(self):
        import harness
        B = brief.brain
        b = B.Brain.__new__(B.Brain)
        b.taint_turns = 0
        b.session, b.tasks = mock.Mock(), mock.Mock()
        self.enterContext(mock.patch.multiple(B, STATE_DIR=self.state, HARNESS_STATE=self.state,
                                             SCREEN_FLAG=self.state / "screen"))
        self.enterContext(mock.patch.object(self.refs, "enabled", return_value=True))
        self.enterContext(mock.patch.object(B.shortcuts, "PENDING", self.state / "pending"))
        self.enterContext(mock.patch.object(B, "MACFILES_FLAG", self.state / "macfiles"))
        self.enterContext(mock.patch.object(harness, "_private_sources", return_value=[]))
        for words, expected in (("아까 두 번째 메일 답장해줘", "a1"), ("아까 네 번째 메일 보내줘", None)):
            out = queue.Queue()
            b._ask(words, False, out)
            self.assertEqual(out.get_nowait()["type"], "chunk")
            done = out.get_nowait()
            self.assertEqual(done.get("brief_ref", {}).get("id"), expected)
            if expected:
                self.assertEqual(b.taint_turns, B.TAINT_WINDOW)
                self.assertEqual(harness.query_exfil("계약서 검토를 부탁드립니다", self.state)[0], "query_tainted_text")
            else:
                self.assertIn("모르겠", done["text"])
            self.assertEqual((done["tasks"], done["tools"]), ([], []))
        self.assertFalse(b.session.mock_calls or b.tasks.mock_calls)

    def test_fetch_ids_are_only_in_private_in_process_records(self):
        g = brief.google_fetch

        def fake(cred, url, params=None):
            if url.endswith("/calendarList"):
                return {"items": [{"id": "primary"}]}
            if url.endswith("/events"):
                self.assertIn("id,", params["fields"])
                return {"items": [{"id": "event-123", "summary": "회의", "start": {"date": "2026-12-05"}}]}
            if url.endswith("/messages"):
                return {"messages": [{"id": "mail-123"}]}
            return {}

        data = {}
        with mock.patch.object(g, "call", fake):
            result = g.run(force=True, out_dir=self.state / "inbox", today_json=self.state / "today.json", briefing=data)
        self.assertEqual((data["events"][0]["id"], data["mail"][0]["id"]), ("event-123", "mail-123"))
        for key in ("event-123", "mail-123"):
            self.assertNotIn(key, data["snapshot"] + str(result) + (self.state / "today.json").read_text())


if __name__ == "__main__":
    unittest.main()
