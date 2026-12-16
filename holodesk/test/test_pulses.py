"""pulses.py 단위 테스트: openjarvis/.venv/bin/python holodesk/test/test_pulses.py"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pulses  # noqa: E402

TID = "t-20261205-101526"


def rec(tool, summary=None, decision="pass", phase="pre", ts=None, trace="brain"):
    return {"ts": ts if ts is not None else time.time(), "trace_id": trace, "gen_ai.tool.name": tool, "phase": phase,
            "decision": decision, "input.summary": summary or {}}


def line(r):
    return (json.dumps(r, ensure_ascii=False) + "\n").encode()


class StationMap(unittest.TestCase):
    def test_tool_to_station(self):
        cases = [("Read", {"file_path": "/home/me/Desktop/haetae/brain/workspace/memory/tasks.md"}, "memory"),
                 ("Read", {"file_path": "/x/brain/workspace/domains/ai/memory/a.md"}, "memory"),
                 ("Grep", {"path": "/home/me/.openjarvis/USER.md"}, "memory"),
                 ("Read", {"file_path": "/home/me/Downloads/a.txt"}, "files"),
                 ("Glob", {"pattern": "**/*.py"}, "files"), ("Bash", {"command": "ls"}, "files"), ("Write", {"file_path": "/t/out/a.md"}, "files"),
                 ("WebSearch", {"query": "x"}, "web"), ("WebFetch", {"url": "https://a.example"}, "web"), ("Agent", {"subagent_type": "web-fetch"}, "web"),
                 ("Agent", {"subagent_type": "collector"}, "web"), ("Agent", {"subagent_type": "writer"}, None),
                 ("mcp__google__gmail_search", {}, "mail"), ("mcp__gworkspace__calendar_list", {}, "mail"),
                 ("mcp__browser_ctl__click", {}, "browser"), ("mcp__eye__look", {}, "screen"),
                 ("mcp__macfiles__open", {}, "mac"), ("mcp__macsys__volume", {}, "mac"), ("mcp__memory__add", {}, "memory"),
                 ("TodoWrite", {}, None), ("mcp__unknown__x", {}, None), ("", {}, None), (None, {}, None)]
        for tool, summ, want in cases:
            self.assertEqual(pulses.station_for(tool, summ), want, (tool, summ))
        self.assertIn(pulses.station_for("Read", {"file_path": "/a"}), pulses.STATIONS)


class FromRecord(unittest.TestCase):
    def test_outcomes_and_filters(self):
        now = time.time()
        f = lambda r, hint=None: pulses.pulse_from_record(r, hint, now)
        self.assertEqual(f(rec("WebSearch", ts=now))["outcome"], "ok")
        self.assertEqual(f(rec("WebSearch", decision="deny", ts=now))["outcome"], "deny")
        self.assertEqual(f(rec("WebSearch", decision="ask", ts=now))["outcome"], "wait")
        self.assertEqual(f(rec("WebSearch", decision="defer", ts=now))["outcome"], "wait")
        self.assertEqual(f(rec("WebSearch", decision="observe", ts=now))["outcome"], "ok")
        self.assertIsNone(f(rec("WebSearch", phase="post", decision="label", ts=now)))          # 호출 후 기록은 펄스가 아니다
        self.assertIsNone(f(rec("WebSearch", ts=now - 60)))                                     # 오래된 줄
        self.assertIsNone(f(rec("TodoWrite", ts=now)))
        self.assertIsNone(f({"ts": "x", "phase": "pre", "gen_ai.tool.name": "Read"}))
        self.assertIsNone(f("junk")); self.assertIsNone(f(None))
        self.assertIsNone(f(rec("WebSearch", ts=now, trace="../../etc")))                       # 거짓 actor
        self.assertEqual(f(rec("WebSearch", ts=now, trace="whatever"), TID)["actor"], TID)       # 파일 이름이 정한 작업 id 가 우선

    def test_names_only_no_query_path_or_content(self):
        secret = {"query": "엄마 병원 예약 비밀", "file_path": "/home/me/secret/엄마.md", "command": "cat /etc/passwd", "url": "https://private.example/x?token=abc"}
        for tool in ("WebSearch", "Read", "Bash", "WebFetch"):
            p = pulses.pulse_from_record(rec(tool, dict(secret)), None, time.time())
            self.assertEqual(set(p), {"type", "actor", "station", "outcome", "t"})
            blob = json.dumps(p, ensure_ascii=False)
            for bad in ("엄마", "병원", "secret", "passwd", "token", "private.example", "WebSearch", "Read"):
                self.assertNotIn(bad, blob)


class Tail(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(dir="/tmp"))
        self.out = []
        self.now = [time.time()]
        self.t = pulses.PulseTail(self.out.append, store=self.d, clock=lambda: self.now[0])

    def brain(self):
        return self.d / pulses.BRAIN_TRACE

    def test_starts_at_end_and_tails_new_lines_for_brain_and_tasks(self):
        self.brain().write_bytes(line(rec("WebSearch", ts=self.now[0])))                        # 시작 전에 있던 줄은 재생하지 않는다
        self.assertEqual(self.t.poll_once(), 0)
        with open(self.brain(), "ab") as f:
            f.write(line(rec("Read", {"file_path": "/x/memory/a.md"}, ts=self.now[0])))
        self.assertEqual(self.t.poll_once(), 1)
        self.assertEqual((self.out[-1]["actor"], self.out[-1]["station"]), ("brain", "memory"))
        tf = self.d / f"{TID}.harness.jsonl"                                                    # 시작 뒤에 생긴 작업 파일은 처음부터
        tf.write_bytes(line(rec("mcp__google__x", ts=self.now[0], trace=TID)) + line(rec("WebFetch", decision="deny", ts=self.now[0], trace=TID)))
        self.now[0] += 3
        self.assertEqual(self.t.poll_once(), 2)
        self.assertEqual([(p["actor"], p["station"], p["outcome"]) for p in self.out[-2:]], [(TID, "mail", "ok"), (TID, "web", "deny")])

    def test_partial_line_garbage_rotation_and_oversize(self):
        self.brain().write_bytes(b"")
        self.t.poll_once()
        full = line(rec("WebSearch", ts=self.now[0]))
        with open(self.brain(), "ab") as f:
            f.write(full[:20])
        self.assertEqual(self.t.poll_once(), 0)                                                 # 줄이 끝나지 않으면 기다린다
        with open(self.brain(), "ab") as f:
            f.write(full[20:] + b"not json\n" + b"{\"t\":1}\n" + b"x" * (pulses.MAX_LINE + 5) + b"\n")
        self.assertEqual(self.t.poll_once(), 1)                                                 # 깨진 줄/큰 줄은 건너뛴다
        self.brain().write_bytes(line(rec("Read", {"file_path": "/a"}, ts=self.now[0])))        # 회전: 파일이 작아졌다
        self.assertEqual(self.t.poll_once(), 1)

    def test_rate_limit_and_missing_store(self):
        self.brain().write_bytes(b"")
        self.t.poll_once()
        with open(self.brain(), "ab") as f:
            for _ in range(50):
                f.write(line(rec("WebSearch", ts=self.now[0])))
        self.assertEqual(self.t.poll_once(), pulses.MAX_PER_S)                                  # 초당 상한
        gone = pulses.PulseTail(lambda p: None, store=self.d / "nope")
        self.assertEqual(gone.poll_once(), 0)

    def test_private_task_trace_gives_station_only(self):
        self.brain().write_bytes(b"")
        self.t.poll_once()
        tf = self.d / f"{TID}.harness.jsonl"
        tf.write_bytes(line(rec("mcp__google__gmail_read", {"query": "엄마 메일 제목", "to": "a@b.c"}, ts=self.now[0], trace=TID)))
        self.now[0] += 3
        self.t.poll_once()
        self.assertEqual(set(self.out[-1]), {"type", "actor", "station", "outcome", "t"})
        self.assertNotIn("엄마", json.dumps(self.out[-1], ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
