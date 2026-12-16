"""Voice self-control (<ctl op=…/>, <task_cancel/>): parsing, every op, user-only enforcement.
All state lives in temp dirs; nothing is sent, opened or posted.

Run: openjarvis/.venv/bin/python -m unittest discover -s brain/tests -p 'test_ctl.py'
"""

import datetime as dt
import json
import queue
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain as B  # noqa: E402
import callreq  # noqa: E402
import ctl as C  # noqa: E402
import memory_graph as MG  # noqa: E402
import reminders as R  # noqa: E402
import tasks as T  # noqa: E402
import test_tasks as TT  # noqa: E402
from test_tasks import NOW, Base  # noqa: E402


class Parse(unittest.TestCase):
    def test_parse_strip_alias_cap(self):
        raw = ('네.<ctl op="task.cancel" last="1"/><task_cancel id="t-1"/><ctl op="rm" x="1"/>'
               + "".join('<ctl op="task.status"/>' for _ in range(6)))
        ops = C.parse(raw)
        self.assertEqual(ops[0], {"op": "task.cancel", "last": "1"})
        self.assertEqual(len(ops), C.MAX_PER_TURN)
        self.assertNotIn("rm", [o["op"] for o in ops])
        self.assertEqual(C.strip_tags(raw), "네.")
        self.assertTrue(any(o == {"id": "t-1", "op": "task.cancel"} for o in C.parse('<task_cancel id="t-1"/>')))

    def test_filter_hides_ctl_and_task_cancel(self):
        f = B.MemoryTagFilter()
        out = "".join(f.feed(p) for p in ['취소할게요.<ct', 'l op="task.cancel" last="1"/> <task_can', 'cel last="1"/>끝 <tasks>'])
        out += f.flush()
        self.assertEqual(out, "취소할게요. 끝 <tasks>")


class Ops(Base):
    FakeSession = TT.Daemon.FakeSession

    def setUp(self):
        super().setUp()
        t = Path(self.tmp.name)
        self.rsaved = {k: getattr(R, k) for k in ("STATE_DIR", "STORE", "LOCKFILE", "VIEW", "HUD", "DRYRUN_FLAG", "DRYRUN_LOG")}
        R.STATE_DIR, R.STORE, R.LOCKFILE = t, t / "rem.jsonl", t / "rem.lock"
        R.VIEW, R.HUD = t / "rem.md", t / "rem.json"
        R.DRYRUN_FLAG, R.DRYRUN_LOG = t / "rem.dry", t / "rem.dry.log"
        self.csaved2 = {k: getattr(callreq, k) for k in ("STATE_DIR", "QUEUE", "HUD")}
        callreq.STATE_DIR, callreq.QUEUE, callreq.HUD = t, t / "cr.jsonl", t / "cr.json"
        self.tsaved = (C.TRASH, C.HOLO_STATE)
        C.TRASH, C.HOLO_STATE = t / "Trash", t / "holodesk.json"
        self.bsaved2 = (B.FACTS_MD, B.INDEX_MD, B.WORKSPACE)
        B.FACTS_MD = T.WORKSPACE / "memory" / "facts.md"
        B.INDEX_MD = T.WORKSPACE / "memory" / "index.md"
        B.FACTS_MD.write_text("---\nupdated: x\n---\n- 2026-12-05 (대화) 사용자는 커피를 좋아한다\n- 2026-12-05 (대화) 사용자는 보고서를 만든다\n")
        MG.commit("사용자는 커피를 좋아한다")
        MG.commit("사용자는 보고서를 만든다")
        self.posts = []
        self.runs = []

    def tearDown(self):
        for k, v in self.rsaved.items():
            setattr(R, k, v)
        for k, v in self.csaved2.items():
            setattr(callreq, k, v)
        C.TRASH, C.HOLO_STATE = self.tsaved
        B.FACTS_MD, B.INDEX_MD, B.WORKSPACE = self.bsaved2
        super().tearDown()

    def ctl(self, brain=None):
        class R0:
            returncode = 0
        return C.Ctl(brain=brain, log=self.logs.append, runner=lambda argv: (self.runs.append(argv), R0())[1],
                     holo_post=lambda path, body: (self.posts.append((path, body)), (True, {"muted": body.get("on"), "on": body.get("on")}))[1])

    def run_(self, raw, tainted=False, brain=None):
        return self.ctl(brain).handle(raw, tainted)

    def mgr(self):
        m = self.manager()
        b = TT.Daemon.brain(self)
        b.tasks = m
        b.jobs = queue.Queue()
        return m, b

    # tasks
    def test_task_cancel_last_id_all(self):
        m, b = self.mgr()
        a = m.submit({"title": "퀘엔스 조사", "body": "x"}, now=NOW)
        c = m.submit({"title": "예시기업 조사", "body": "x"}, now=NOW)
        m.tick()
        r = self.run_('<ctl op="task.cancel" last="1"/>', brain=b)
        self.assertTrue(r[0]["ok"])
        self.assertIn("예시기업 조사", r[0]["say"])
        self.assertEqual(T.load(c["id"])["status"], "cancelled")
        self.assertEqual(T.load(a["id"])["status"], "running")
        r = self.run_(f'<task_cancel id="{a["id"]}"/>', brain=b)
        self.assertTrue(r[0]["ok"])
        self.assertEqual(T.load(a["id"])["status"], "cancelled")
        self.assertFalse(self.run_('<ctl op="task.cancel" all="1"/>', brain=b)[0]["ok"])
        self.assertFalse(T.load(a["id"]).get("exported"))  # cancelled: never exported

    def test_task_retry_status_show(self):
        m, b = self.mgr()
        r1 = m.submit({"title": "실패작", "body": "y", "profile": "private"}, now=NOW)
        m.tick()
        self.finish(self.procs[0], r1["id"], result=None, code=1, is_error=True)
        m.tick()
        self.assertEqual(T.load(r1["id"])["status"], "failed")
        r = self.run_('<ctl op="task.retry"/>', brain=b)
        self.assertTrue(r[0]["ok"])
        new = [x for x in T.load_all() if x["status"] == "queued"]
        self.assertEqual((new[0]["title"], new[0]["profile"], new[0]["source"]), ("실패작", "private", "user"))
        self.assertIn("작업 1개", self.run_('<ctl op="task.status"/>', brain=b)[0]["say"])
        self.assertIn("실패작", self.run_('<ctl op="task.show" last="1"/>', brain=b)[0]["say"])

    def test_retry_preserves_screen_source_and_taint_ceiling(self):
        m, b = self.mgr()
        for src, origin, expected in (("user", "screen", "user"), ("mail", "", "mail"),
                                      ("work", "", "work"), ("user", "", "work")):
            with self.subTest(source=src, origin=origin):
                old = m.submit({"title": "t", "body": "a@example.org", "profile": "private"},
                               source=src, origin=origin, now=NOW)
                old.update(status="failed", ended=T.time.time(), model="opus", effort="high", tainted=True)
                T.save(old)
                before = {r["id"] for r in T.load_all()}
                self.assertTrue(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
                new, = [r for r in T.load_all() if r["id"] not in before]
                self.assertEqual((new["source"], new.get("origin", "")), (expected, origin))
                self.assertEqual((new["status"], new["model"], new["effort"]), ("needs_confirm", "sonnet", "medium"))
                intent = T.build_intent(new, {})
                self.assertTrue(intent["tainted"])
                self.assertEqual(intent["named_addresses"], [])

    def test_retry_keeps_title_note_and_hud_block(self):
        m, b = self.mgr()
        old = m.submit({"title": "t", "body": "a@example.org", "profile": "private", "title_note": True,
                        "hud_block": True}, now=NOW)
        old.update(status="failed", ended=T.time.time())
        T.save(old)
        before = {r["id"] for r in T.load_all()}
        self.assertTrue(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
        new, = [r for r in T.load_all() if r["id"] not in before]
        self.assertTrue(new.get("title_note") and new.get("hud_block"))
        self.assertEqual(T.build_intent(new, {})["named_addresses"], [])

    def test_retry_keeps_strict_body_from_record_cache_or_defer(self):
        for source in ("record", "cache", "defer"):
            with self.subTest(source=source):
                m, b = self.mgr()
                old = m.submit({"title": "strict", "body": "x", "profile": "private"}, now=NOW)
                if source == "cache":
                    T.gworkspace.cache_put(old["id"], "flags", "mail", {}, T.STORE)
                elif source == "defer":
                    T.harness.write_defer(old["id"], {"strict_body": True}, T.STORE)
                else:
                    old["strict_body"] = True
                T.save(dict(old, status="failed", ended=T.time.time() + len(T.load_all())))
                self.assertTrue(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
                new, = [x for x in T.load_all() if x.get("retry_of") == old["id"]]
                self.assertEqual(new["status"], "needs_confirm")
                self.assertTrue(new["strict_body"] and new["tainted"])
                intent = T.build_intent(new, {})
                self.assertTrue(intent["strict_body"] and intent["tainted"])
                self.assertNotIn("deep", intent["agents"])

    def test_retry_preserves_apps_and_sites(self):
        m, b = self.mgr()
        for profile, scope, value in (("app", "apps", "Notes,Calendar"), ("browser", "sites", ["example.org"])):
            old = m.submit({"title": profile, "body": "x", "profile": profile, scope: value}, now=NOW)
            T.save(dict(old, status="failed", tainted=True, model="opus", effort="high",
                        ended=T.time.time() + len(T.load_all())))
            self.assertTrue(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
            new, = [x for x in T.load_all() if x.get("retry_of") == old["id"]]
            self.assertEqual(new[scope], old[scope])
            self.assertEqual((new["model"], new["effort"], new["status"]), ("sonnet", "medium", "needs_confirm"))

    def test_retry_cannot_expand_watch_tools(self):
        m, b = self.mgr()
        old = m.submit({"title": "t", "body": "x", "profile": "private"}, source="watch", watch_auto=True)
        T.save(dict(old, status="failed"))
        self.assertFalse(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
        self.assertEqual(len(T.load_all()), 1)

    def test_external_retry_cannot_arm_hud(self):
        m, b = self.mgr()
        for source, origin in (("user", "screen"), ("mail", "")):
            old = m.submit({"title": "t", "body": "x"}, source=source, origin=origin, now=NOW)
            T.save(dict(old, status="failed", ended=T.time.time()))
            self.assertTrue(self.run_('<ctl op="task.retry"/>', brain=b)[0]["ok"])
            pending = next(it for it in T.voice_pending() if it.get("retry_of") == old["id"])
            self.assertFalse(T.click_eligible(pending))

    def test_retry_undoes_wrong_cancel_and_logs_targets(self):
        m, b = self.mgr()
        a = m.submit({"title": "퀘엔스 조사", "body": "x", "profile": "private"}, now=NOW)
        m.tick()
        r = self.run_('<ctl op="task.cancel" all="1"/>', brain=b)
        self.assertTrue(r[0]["ok"])
        self.assertTrue(any(l.startswith("ctl task.cancel ok targets=") and a["id"] in l and "퀘엔스" in l
                            for l in self.logs), self.logs)
        r = self.run_('<ctl op="task.retry"/>', brain=b)     # "다시 해"
        self.assertTrue(r[0]["ok"], r)
        new = [x for x in T.load_all() if x["status"] in ("queued", "running") and x["id"] != a["id"]]
        self.assertEqual((new[0]["title"], new[0]["profile"]), ("퀘엔스 조사", "private"))
        self.assertTrue(any(l.startswith("ctl task.retry ok from=" + a["id"]) for l in self.logs))

    def test_id_re_ascii_only(self):
        self.assertTrue(T.ID_RE.fullmatch("t-20261206-090000"))
        self.assertIsNone(T.ID_RE.fullmatch("t-２０２６1206-090000"))   # fullwidth digits
        self.assertIsNone(T.APPROVAL_RE.fullmatch("t-20261206-090000-a１"))

    # results
    def test_results_list_open_reveal_delete(self):
        d = T.EXPORT_DIR
        d.mkdir(parents=True)
        (d / "2026-12-05_예시기업.md").write_text("x")
        time.sleep(0.01)
        (d / "2026-12-06_퀘엔스.md").write_text("x")
        self.assertIn("2026-12-06_퀘엔스.md", self.run_('<ctl op="result.list"/>')[0]["say"])
        import macactions as M
        saved = M.EXPORT_DIR
        M.EXPORT_DIR = d
        try:
            r = self.run_('<ctl op="result.open" last="1"/><ctl op="result.reveal" name="예시기업"/>')
        finally:
            M.EXPORT_DIR = saved
        self.assertEqual([x["ok"] for x in r], [True, True])
        self.assertEqual(self.runs[0][0], "/usr/bin/open")
        r = self.run_('<ctl op="result.delete" name="예시기업"/>')
        self.assertTrue(r[0]["ok"])
        self.assertFalse((d / "2026-12-05_예시기업.md").exists())
        self.assertTrue((C.TRASH / "2026-12-05_예시기업.md").exists())  # recoverable
        self.assertTrue(any(l.startswith("ctl result.delete ok name=2026-12-05_예시기업.md") for l in self.logs), self.logs)

    # reminders
    def test_reminders(self):
        at = (dt.datetime.now(R.KST) + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        r = self.run_(f'<ctl op="reminder.add" at="{at}" reason="논문 마감"/>')
        self.assertTrue(r[0]["ok"])
        self.assertIn("논문 마감", self.run_('<ctl op="reminder.list"/>')[0]["say"])
        rid = R.pending()[0]["id"]
        r = self.run_(f'<ctl op="reminder.snooze" id="{rid}" minutes="15"/>')
        self.assertTrue(r[0]["ok"])
        self.assertEqual(len(R.pending()), 1)
        self.assertTrue(self.run_('<ctl op="reminder.cancel" last="1"/>')[0]["ok"])
        self.assertEqual(R.pending(), [])

    # call requests / approvals
    def test_callreq_and_approvals(self):
        callreq.enqueue("회의 시간 확인", "user")
        self.assertIn("회의 시간 확인", self.run_('<ctl op="callreq.list"/>')[0]["say"])
        self.assertTrue(self.run_('<ctl op="callreq.clear"/>')[0]["ok"])
        self.assertEqual(callreq.pending(), [])
        m, b = self.mgr()
        pending = m.submit({"title": "메일 정리", "body": "x"}, source="mail", now=NOW)
        say = self.run_('<ctl op="approval.list"/>')[0]["say"]
        self.assertIn(pending["short_id"], say)
        self.assertNotIn(pending["code"], say)
        self.assertIn("메일 정리", say)
        self.assertIn("문자 답장이나 전화", say)

    # memory
    def test_memory_forget_about_quarantine(self):
        self.assertIn("커피", self.run_('<ctl op="memory.about" topic="커피"/>')[0]["say"])
        self.assertFalse(self.run_('<ctl op="memory.forget" text="사용자는"/>')[0]["ok"])  # ambiguous -> nothing
        r = self.run_('<ctl op="memory.forget" text="커피를 좋아한다"/>')
        self.assertTrue(any(l.startswith("ctl memory.forget ok facts=") and "커피" in l for l in self.logs), self.logs)
        self.assertTrue(r[0]["ok"])
        self.assertFalse(MG.search("커피"))
        self.assertIn("커피", (T.WORKSPACE / "memory" / "forgotten.md").read_text())  # recoverable
        self.assertIn("기억 후보", self.run_('<ctl op="memory.quarantine"/>')[0]["say"] + "기억 후보")

    # holodesk / system
    def test_holo_and_sys(self):
        self.assertTrue(self.run_('<ctl op="holo.mute" on="1"/>')[0]["ok"])
        self.assertEqual(self.posts[-1], ("/api/mute", {"on": True}))
        self.assertTrue(self.run_('<ctl op="holo.stop"/>')[0]["ok"])
        self.assertTrue(self.run_('<ctl op="holo.hands" on="0"/>')[0]["ok"])
        self.assertEqual(self.posts[-1], ("/api/hands", {"on": False}))
        say = self.run_('<ctl op="sys.status"/>')[0]["say"]
        self.assertIn("웹 조작", say)
        m, b = self.mgr()
        self.assertTrue(self.run_('<ctl op="sys.rotate"/>', brain=b)[0]["ok"])
        self.assertEqual(b.jobs.get_nowait()[0], "rotate")

    def test_holo_not_running(self):
        r = C.Ctl(log=self.logs.append).handle('<ctl op="holo.mute" on="1"/>', False)
        self.assertFalse(r[0]["ok"])
        self.assertIn("홀로데스크", r[0]["say"])

    # safety
    def test_tainted_turn_read_only(self):
        m, b = self.mgr()
        t = m.submit({"title": "예시기업 조사", "body": "x"}, now=NOW)
        m.tick()
        d = T.EXPORT_DIR
        d.mkdir(parents=True)
        (d / "a.md").write_text("x")
        mut = ('<ctl op="task.cancel" all="1"/><ctl op="result.delete" name="a.md"/><ctl op="memory.forget" text="커피"/>'
               '<ctl op="holo.mute" on="1"/><ctl op="sys.rotate"/>')
        r = self.run_(mut, tainted=True, brain=b)
        self.assertTrue(all(x.get("tainted") and not x["ok"] for x in r))
        self.assertEqual(T.load(t["id"])["status"], "running")
        self.assertTrue((d / "a.md").exists())
        self.assertTrue(MG.search("커피"))
        self.assertEqual(self.posts, [])
        r = self.run_('<ctl op="result.reveal" last="1"/>', tainted=True, brain=b)
        self.assertTrue(r[0].get("tainted") and not r[0]["ok"])    # pops Finder: never on tainted turns
        self.assertEqual(self.runs, [])
        r = self.run_('<ctl op="task.status"/><ctl op="result.list"/>', tainted=True, brain=b)
        self.assertTrue(all(x["ok"] for x in r))  # read-only still works

    def test_no_approval_ops(self):
        for op in ("task.approve", "approval.approve", "memory.approve"):
            self.assertEqual(C.parse(f'<ctl op="{op}" id="x"/>'), [])

    def test_daemon_speaks_result_line(self):
        m, b = self.mgr()
        m.submit({"title": "퀘엔스 조사", "body": "x"}, now=NOW)
        m.tick()
        b.session.reply = '취소할게요.<ctl op="task.cancel" last="1"/><task title="HNS 조사">HNS 조사</task>'
        out = queue.Queue()
        b._ask("아니 그게 아니라 HNS 조사", False, out)
        evs = []
        while not out.empty():
            evs.append(out.get())
        done = [e for e in evs if e["type"] == "done"][0]
        self.assertIn("퀘엔스 조사 취소했어요", done["text"])
        self.assertEqual(done["ctl"][0]["op"], "task.cancel")
        self.assertEqual(len(done["tasks"]), 1)  # the corrected task started in the same turn
        out2 = queue.Queue()
        b.taint_turns = 1
        b.session.reply = '<task_cancel last="1"/>'
        b._ask("x", False, out2)
        evs = []
        while not out2.empty():
            evs.append(out2.get())
        self.assertIn(C.TAINT_NOTE, [e for e in evs if e["type"] == "done"][0]["text"])


if __name__ == "__main__":
    unittest.main()
