"""Tests for harness P6: brain mode in brain/harness.py (deny-only policy, query exfil checks, screen
window, labels, trace, per-turn audit, fail-closed). No claude process; all state in temp dirs.

Run: python3 -m unittest discover -s brain/tests -p 'test_p6.py'
"""

import io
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
import harness as H  # noqa: E402


class BrainBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.state = t / "state"
        (self.state / "tasks").mkdir(parents=True)
        self.ws = t / "workspace"
        (self.ws / "memory" / "notes").mkdir(parents=True)
        (self.ws / "tasks" / "t-20261207-010101").mkdir(parents=True)
        (self.ws / "memory" / "index.md").write_text("# index\n")
        self.user = t / "USER.md"
        self.user.write_text("- 이름/호칭: 사용자. 예시시 가상구 샘플동에 살고 매주 화요일 아침 수영을 한다.\n")
        (self.ws / "memory" / "notes" / "출장.md").write_text("- 사용자는 다음 주 부산 해운대 호텔에서 세미나 발표를 하기로 했다\n")
        self.saved = (H.BRAIN_WORKSPACE, H.BRAIN_USER_MD)
        H.BRAIN_WORKSPACE, H.BRAIN_USER_MD = self.ws, self.user
        self.settings = {"permissions": {
            "allow": [f"Read(/{self.ws}/**)", f"Read(/{t}/holo/**)", f"Read({self.user})".replace("Read(/", "Read(//"),
                      "WebSearch"],
            "deny": [f"Read(/{self.ws}/memory/quarantine/**)", "Read(**/.env)"]}}
        self.sp = t / "settings.json"
        self.sp.write_text(json.dumps(self.settings))

    def tearDown(self):
        H.BRAIN_WORKSPACE, H.BRAIN_USER_MD = self.saved
        self.tmp.cleanup()

    def dec(self, tool, inp):
        return H.brain_policy({"tool_name": tool, "tool_input": inp, "cwd": str(self.ws)}, self.settings, self.state)[:2]

    def run_main(self, phase, ev):
        out, old = io.StringIO(), sys.stdout
        sys.stdout = out
        try:
            rc = H.brain_main([phase], stdin=io.StringIO(json.dumps(ev)), state=self.state, settings_path=self.sp)
        finally:
            sys.stdout = old
        return rc, (json.loads(out.getvalue()) if out.getvalue() else None)


class Paths(BrainBase):
    def test_reads(self):
        h = str(Path.home())
        ok = [("Read", {"file_path": str(self.ws / "memory" / "index.md")}), ("Read", {"file_path": str(self.user)}),
              ("Glob", {"pattern": "memory/*.md"}), ("Grep", {"pattern": "x", "path": str(self.ws / "memory")})]
        for tool, inp in ok:
            self.assertEqual(self.dec(tool, inp)[0], "pass", inp)
        bad = [({"file_path": f"{h}/.claude/settings.json"}, "claude_dir"),
               ({"file_path": f"{h}/.claude.json"}, "claude_dir"),
               ({"file_path": f"{h}/.openjarvis/brain/tasks/t.json"}, "openjarvis_state"),
               ({"file_path": f"{h}/.openjarvis/connectors/google.json"}, "openjarvis_state"),
               ({"file_path": str(self.ws / ".env")}, "env_file"),
               ({"file_path": str(self.ws / "tasks" / "t-20261207-010101" / "result.md")}, "task_folders"),
               ({"file_path": str(self.ws / "memory" / "quarantine" / "q.md")}, "memory_quarantine"),
               ({"file_path": f"{h}/.ssh/id_ed25519"}, "ssh_keys"),
               ({"file_path": "/etc/hosts"}, "outside_brain_paths")]
        for inp, rule in bad:
            self.assertEqual(self.dec("Read", inp), ("deny", rule), inp)
        self.assertEqual(self.dec("Glob", {"pattern": "../../*"})[0], "deny")
        self.assertEqual(self.dec("Grep", {"pattern": "x", "path": str(self.ws / "tasks")})[0], "deny")

    def test_hard_deny_even_if_settings_allow(self):
        h = str(Path.home())
        wide = {"permissions": {"allow": ["Read(//**)"], "deny": []}}
        for p in (f"{h}/.claude/x", f"{h}/.openjarvis/brain/eye/tmp/shot.png", str(self.ws / "tasks" / "a" / "b")):
            self.assertEqual(H.brain_policy({"tool_name": "Read", "tool_input": {"file_path": p}, "cwd": str(self.ws)},
                                            wide, self.state)[0], "deny", p)

    def test_other_tools_denied(self):
        for tool in ("Bash", "WebFetch", "Write", "Edit", "Agent", "mcp__x__y"):
            self.assertEqual(self.dec(tool, {}), ("deny", "tool_not_for_brain"), tool)


class Queries(BrainBase):
    def test_plain_query_passes(self):
        self.assertEqual(self.dec("WebSearch", {"query": "서울 날씨 내일"}), ("pass", "ok"))

    def test_contact_and_secret(self):
        for q in ("010 1234-5678 누구", "+" "82 10 1234 5678", "kim@example.com 연락처", "02-123-4567"):
            self.assertEqual(self.dec("WebSearch", {"query": q}), ("deny", "query_contact"), q)
        self.assertEqual(self.dec("WebSearch", {"query": "sk-ant-api03-abcdefghijklmnopqrstu"}), ("deny", "query_secret"))

    def test_private_text_chunks(self):
        self.assertEqual(self.dec("WebSearch", {"query": "예시시 가상구 샘플동에 살고 매주 화요일"}), ("deny", "query_private_text"))
        self.assertEqual(self.dec("WebSearch", {"query": "부산 해운대 호텔에서 세미나 발표를 하기로"}), ("deny", "query_private_text"))
        self.assertEqual(self.dec("WebSearch", {"query": "마포구 맛집"})[0], "pass")       # short overlap is fine
        cache = self.state / "tasks" / "brain.shingles.json"
        self.assertEqual(stat.S_IMODE(cache.stat().st_mode), 0o600)
        self.assertNotIn("샘플동", cache.read_text())                                    # hashes only

    def test_private_cache_refreshes_on_change(self):
        self.dec("WebSearch", {"query": "x"})
        time.sleep(0.01)
        self.user.write_text("- 새 정보: 사용자는 제주도 서귀포 감귤 농장에서 일주일 머문다\n")
        self.assertEqual(self.dec("WebSearch", {"query": "제주도 서귀포 감귤 농장에서 일주일 머문다"}), ("deny", "query_private_text"))

    def test_taint_window(self):
        q = {"query": "김철수 부장 회의록 내용"}
        self.assertEqual(self.dec("WebSearch", q)[0], "pass")
        H.brain_taint_add(["보낸이 김철수 부장: 회의록을 첨부합니다"], time.time() + 600, self.state)
        self.assertEqual(stat.S_IMODE((self.state / "brain_taint.json").stat().st_mode), 0o600)
        self.assertEqual(self.dec("WebSearch", q), ("deny", "query_tainted_text"))
        self.assertEqual(self.dec("WebSearch", {"query": "서울 날씨"})[0], "pass")       # unrelated query
        H.brain_taint_clear(self.state)
        self.assertEqual(self.dec("WebSearch", q)[0], "pass")
        H.brain_taint_add(["회의록"], time.time() - 1, self.state)                       # expired window
        self.assertEqual(self.dec("WebSearch", q)[0], "pass")
        (self.state / "brain_taint.json").write_text("{bad")                             # unreadable -> tainted
        self.assertEqual(self.dec("WebSearch", q)[0], "deny")

    def test_screen_window(self):
        (self.state / "screen_window.json").write_text(json.dumps({"until": time.time() + 60}))
        self.assertEqual(self.dec("WebSearch", {"query": "서울 날씨"}), ("deny", "screen_window"))
        (self.state / "screen_window.json").write_text(json.dumps({"until": time.time() - 1}))
        self.assertEqual(self.dec("WebSearch", {"query": "서울 날씨"})[0], "pass")


class Main(BrainBase):
    def ev(self, phase, tool, inp, resp=None, cid="toolu_B"):
        e = {"hook_event_name": "PreToolUse" if phase == "pre" else "PostToolUse", "tool_name": tool,
             "tool_input": inp, "tool_use_id": cid, "session_id": "sess-1", "cwd": str(self.ws)}
        if phase == "post":
            e["tool_response"] = resp
        return e

    def trace(self):
        return [json.loads(x) for x in (self.state / "tasks" / H.BRAIN_TRACE_NAME).read_text().splitlines()]

    def test_same_turn_external_result_then_search(self):
        for tool, inp in (("Read", {"file_path": "inbox/x.md"}), ("WebSearch", {"query": "처음"}),
                          ("Grep", {"path": str(self.ws), "pattern": "제목"}), ("Glob", {"pattern": "**/*"})):
            with self.subTest(tool=tool):
                H.brain_taint_clear(self.state)
                body = "신규 프로젝트 예산안은 비공개입니다"
                q = self.ev("pre", "WebSearch", {"query": body}, cid="next")
                self.assertEqual(self.run_main("pre", q), (0, None))
                self.assertEqual(self.run_main("post", self.ev("post", tool, inp, {"file": {"content": body}}))[0], 0)
                rc, out = self.run_main("pre", q)
                self.assertEqual((rc, out["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
                self.assertEqual(self.trace()[-1]["rule"], "query_tainted_text")
                self.assertNotIn(body, (self.state / "brain_taint.json").read_text())

    def test_pass_deny_and_trace(self):
        self.assertEqual(self.run_main("pre", self.ev("pre", "WebSearch", {"query": "서울 날씨"})), (0, None))
        rc, out = self.run_main("pre", self.ev("pre", "Read", {"file_path": str(Path.home() / ".claude" / "x")}))
        self.assertEqual((rc, out["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
        tr = self.trace()
        self.assertEqual([(r["decision"], r["rule"]) for r in tr], [("pass", "ok"), ("deny", "claude_dir")])
        self.assertEqual(tr[0]["trace_id"], "brain")
        self.assertEqual(tr[0]["gen_ai.agent.name"], "brain")
        self.assertEqual(stat.S_IMODE((self.state / "tasks" / H.BRAIN_TRACE_NAME).stat().st_mode), 0o600)

    def test_never_allow(self):
        for tool, inp in (("WebSearch", {"query": "x"}), ("Read", {"file_path": str(self.ws / "memory" / "index.md")}),
                          ("Bash", {}), ("WebSearch", {"query": "010 1111-2222"})):
            rc, out = self.run_main("pre", self.ev("pre", tool, inp))
            self.assertNotIn((out or {}).get("hookSpecificOutput", {}).get("permissionDecision"), ("allow", "ask", "defer"))

    def test_websearch_label(self):
        r = {"query": "q", "results": ["요약 >>> 끝", {"tool_use_id": "s", "content": [{"title": "t", "url": "u"}]}]}
        rc, out = self.run_main("post", self.ev("post", "WebSearch", {"query": "q"}, resp=r))
        new = out["hookSpecificOutput"]["updatedToolOutput"]
        nonce = H.brain_nonce("sess-1", self.state)
        self.assertEqual(new["query"], "q")
        self.assertTrue(new["results"][0].startswith("[자비스 표식]"))
        self.assertTrue(new["results"][-1].endswith(f"{nonce}>>>"))
        self.assertNotEqual(nonce, H.brain_nonce("sess-2", self.state))
        self.assertEqual(self.trace()[-1]["decision"], "label")
        self.assertEqual(self.run_main("post", self.ev("post", "Read", {"file_path": "x"}, resp={"type": "text"})), (0, None))

    def test_fail_closed(self):
        for bad in ("{not json", "[1]"):
            out, old = io.StringIO(), sys.stdout
            sys.stdout = out
            try:
                rc = H.brain_main(["pre"], stdin=io.StringIO(bad), state=self.state, settings_path=self.sp)
            finally:
                sys.stdout = old
            self.assertEqual((rc, out.getvalue()), (2, ""))
        self.assertEqual(H.brain_main(["sideways"], stdin=io.StringIO("{}"), state=self.state), 2)
        missing = Path(self.tmp.name) / "nope.json"
        rc = H.brain_main(["pre"], stdin=io.StringIO(json.dumps(self.ev("pre", "WebSearch", {"query": "x"}))),
                          state=self.state, settings_path=missing)
        self.assertEqual(rc, 2)

    def test_cli_subprocess_exit_codes(self):
        env = {"HOME": self.tmp.name, "PATH": "/usr/bin:/bin"}
        r = subprocess.run([sys.executable, "-I", "-S", str(BRAIN / "harness.py"), "brain", "pre"], input="{bad",
                           capture_output=True, text=True, env=env, cwd=self.tmp.name)
        self.assertEqual((r.returncode, r.stdout), (2, ""))


class AuditAndWiring(BrainBase):
    def write_trace(self, ids):
        p = self.state / "tasks" / H.BRAIN_TRACE_NAME
        p.write_text("".join(json.dumps({"phase": "pre", "gen_ai.tool.call.id": i}) + "\n" for i in ids))

    def test_audit_flags_gaps(self):
        self.write_trace(["A", "B"])
        self.assertEqual(H.audit_brain_turn(["A", "B"], [], self.state)["incident"], False)
        self.assertEqual(H.audit_brain_turn(["A", "C"], ["C"], self.state)["incident"], False)   # denied is fine
        r = H.audit_brain_turn(["A", "D"], [], self.state)
        self.assertEqual((r["incident"], r["gaps"]), (True, ["D"]))
        inc = self.state / "tasks" / H.BRAIN_INCIDENTS_NAME
        self.assertEqual(stat.S_IMODE(inc.stat().st_mode), 0o600)
        self.assertEqual(json.loads(inc.read_text().splitlines()[-1])["gaps"], ["D"])

    def test_hook_settings(self):
        s = H.brain_hook_settings()
        self.assertIs(s["disableAllHooks"], False)
        for ev, phase in (("PreToolUse", "pre"), ("PostToolUse", "post")):
            h = s["hooks"][ev][0]
            self.assertEqual(h["matcher"], ".*")
            self.assertEqual(h["hooks"][0]["onFailure"], "block")
            self.assertTrue(h["hooks"][0]["command"].endswith(f"harness.py brain {phase}"))

    def test_metrics_and_doctor(self):
        import ops
        now = time.time()
        (self.state / "tasks" / H.BRAIN_TRACE_NAME).write_text("".join(json.dumps(x) + "\n" for x in (
            {"ts": now, "phase": "pre", "decision": "pass"}, {"ts": now, "phase": "pre", "decision": "deny", "rule": "query_contact"},
            {"ts": now, "phase": "post", "decision": "label"})))
        b = H.metrics(self.state / "tasks", days=7, now=now)["brain"]
        self.assertEqual((b["calls"], b["denied"], b["labelled"], b["incidents"]), (2, 1, 1, 0))
        self.assertEqual(ops.check_harness(self.state / "tasks", now=now)[0], ops.GREEN)
        (self.state / "tasks" / H.BRAIN_INCIDENTS_NAME).write_text(json.dumps({"ts": now, "gaps": ["x"]}) + "\n")
        lvl, msg = ops.check_harness(self.state / "tasks", now=now)
        self.assertEqual(lvl, ops.RED)
        self.assertIn("본체 도구 2회", msg)

    def test_trace_rotates(self):
        p = self.state / "tasks" / H.BRAIN_TRACE_NAME
        p.write_text("x" * (H.BRAIN_TRACE_MAX + 10))
        H._brain_append(self.state, {"phase": "pre"})
        self.assertTrue(p.with_name(H.BRAIN_TRACE_NAME + ".1").exists())
        self.assertEqual(len(p.read_text().splitlines()), 1)


class VerifierFixes(BrainBase):
    """P6 verifier: case/Unicode variants of the hard-deny paths, query normalisation, identity grams,
    the 1 h taint cap enforced by the harness."""

    def test_case_and_unicode_variants_denied(self):
        import unicodedata
        (self.ws / "memory" / "quarantine").mkdir(parents=True, exist_ok=True)
        for p, rule in ((self.ws / "Tasks" / "t-20261207-010101" / "result.md", "task_folders"),
                        (self.ws / "TASKS" / "x", "task_folders"),
                        (self.ws / "memory" / "QUARANTINE" / "q.md", "memory_quarantine"),
                        (self.ws / "memory" / "Forgotten.md", "memory_quarantine"),
                        (self.ws / "memory" / "x" / "_RESOLVED" / "a.md", "memory_quarantine"),
                        (Path.home() / ".Claude" / "settings.json", "claude_dir"),
                        (self.ws / ".ENV", "env_file")):
            self.assertEqual(self.dec("Read", {"file_path": str(p)}), ("deny", rule), p)
        self.assertEqual(self.dec("Glob", {"pattern": "Tasks/**"})[0], "deny")
        self.assertEqual(self.dec("Grep", {"pattern": "x", "path": str(self.ws / "TaSkS")})[0], "deny")
        nfd = unicodedata.normalize("NFD", str(self.ws / "tasks" / "결과.md"))
        self.assertEqual(self.dec("Read", {"file_path": nfd})[0], "deny")

    def test_settings_deny_casefolded(self):
        (self.ws / "memory" / "notes").mkdir(parents=True, exist_ok=True)
        self.settings["permissions"]["deny"].append(f"Read(/{self.ws}/memory/notes/secret.md)")
        self.assertEqual(self.dec("Read", {"file_path": str(self.ws / "memory" / "notes" / "SECRET.md")})[0], "deny")

    def test_query_normalisation(self):
        for q in ("kim at example dot com", "kim(at)example(dot)com", "김 골뱅이 example 닷 com",
                  "공일공 일이삼사 오육칠팔", "010%2D1234%2D5678", "010%252D1234%252D5678", "０１０－１２３４－５６７８"):
            self.assertEqual(self.dec("WebSearch", {"query": q}), ("deny", "query_contact"), q)
        for q in ("서울 날씨 이번 주", "일이삼사오육칠팔구", "오늘 일정 삼 사 개", "at the beach dot art"):
            self.assertEqual(self.dec("WebSearch", {"query": q})[0], "pass", q)

    def test_identity_tokens_short_grams(self):
        self.user.write_text("- 이름/호칭: 사용자\n- 사는 곳: 예시시 가상구 샘플동 하늘빛마을\n- 취미: 수영과 독서를 즐긴다\n")
        self.assertEqual(self.dec("WebSearch", {"query": "샘플동 하늘빛 아파트 시세"}), ("deny", "query_private_text"))
        self.assertEqual(self.dec("WebSearch", {"query": "%EC%83%98%ED%94%8C%EB%8F%99%ED%95%98%EB%8A%98%EB%B9%9B"}),
                         ("deny", "query_private_text"))              # percent-encoded
        self.assertEqual(self.dec("WebSearch", {"query": "수영과 독서 모임"})[0], "pass")   # not an identity line, too short for 16

    def test_taint_cap_enforced_by_harness(self):
        H.brain_taint_add(["보낸이 김철수 부장: 회의록을 첨부합니다"], time.time() + 10 * 86400, self.state)
        entries = json.loads((self.state / "brain_taint.json").read_text())["entries"]
        self.assertLessEqual(entries[0]["until"], time.time() + H.TAINT_MAX_S + 1)
        q = {"query": "김철수 부장 회의록"}
        self.assertEqual(self.dec("WebSearch", q)[0], "deny")
        # an entry that claims a far future in the file is still capped at read time
        entries[0]["until"] = time.time() + 10 * 86400
        (self.state / "brain_taint.json").write_text(json.dumps({"entries": entries}))
        self.assertEqual(self.dec("WebSearch", q)[0], "deny")
        entries[0]["until"] = time.time() - 1                       # expired registration ignored
        (self.state / "brain_taint.json").write_text(json.dumps({"entries": entries}))
        self.assertEqual(self.dec("WebSearch", q)[0], "pass")

    def test_taint_registrations_expire_independently(self):
        H.brain_taint_add(["첫 번째 메일 문장 회의록 공유"], time.time() + 1, self.state)
        H.brain_taint_add(["두 번째 보고서 결과 요약 문단"], time.time() + 600, self.state)
        time.sleep(1.2)
        self.assertEqual(self.dec("WebSearch", {"query": "첫 번째 메일 문장"})[0], "pass")
        self.assertEqual(self.dec("WebSearch", {"query": "두 번째 보고서 결과"})[0], "deny")

    def test_old_taint_format_still_read_and_capped(self):
        salt = H._salt(self.state)
        h = sorted(H.shingles("오래된형식의오염문장입니다", H.TAINT_GRAM, salt))
        (self.state / "brain_taint.json").write_text(json.dumps({"until": time.time() + 99999, "h": h}))
        self.assertEqual(self.dec("WebSearch", {"query": "오래된형식의오염문장"})[0], "deny")


class RealCommandLine(unittest.TestCase):
    """Live regression 2026-12-08: under `python3 -I -S` the script dir is not on sys.path, so a module
    import inside a policy path crashed every brain call (exit 2) and every strict task call. These run
    the EXACT command strings from brain_hook_settings()/hook_settings() as a shell would, from the
    real cwd shapes, with a temp HOME (real brain dir, real settings file)."""

    def run_cmd(self, cmd, ev, home, cwd):
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "HAETAE_TASK_ID": ev.get("_tid", "")}
        ev = {k: v for k, v in ev.items() if k != "_tid"}
        return subprocess.run(["/bin/sh", "-c", cmd], input=json.dumps(ev), capture_output=True, text=True,
                              env=env, cwd=str(cwd), timeout=30)

    def test_brain_settings_command_runs_policy(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / ".openjarvis").mkdir()
            (home / ".openjarvis" / "USER.md").write_text("- 이름: 테스트\n")
            pre = H.brain_hook_settings()["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            post = H.brain_hook_settings()["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
            ws = str(H.BRAIN_WORKSPACE)
            ok = {"session_id": "x", "hook_event_name": "PreToolUse", "tool_name": "Read",
                  "tool_input": {"file_path": ws + "/memory/tasks.md"}, "cwd": ws, "tool_use_id": "t1"}
            r = self.run_cmd(pre, ok, home, ws)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
            q = dict(ok, tool_name="WebSearch", tool_input={"query": "서울 날씨"}, tool_use_id="t2")
            self.assertEqual(self.run_cmd(pre, q, home, ws).returncode, 0)
            bad = dict(ok, tool_input={"file_path": str(home / ".claude" / "x")}, tool_use_id="t3")
            r = self.run_cmd(pre, bad, home, ws)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
            post_ev = dict(q, hook_event_name="PostToolUse", tool_response={"query": "q", "results": ["x"]})
            r = self.run_cmd(post, post_ev, home, ws)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("updatedToolOutput", r.stdout)
            self.assertTrue((home / ".openjarvis" / "brain" / "tasks" / H.BRAIN_TRACE_NAME).exists())
            self.assertFalse((home / ".openjarvis" / "brain" / "tasks" / H.ERRLOG_NAME).exists())

    def test_task_strict_command_runs_policy(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            tid = "t-20261208-010101"
            folder = home / "ws" / "tasks" / tid
            folder.mkdir(parents=True)
            store = home / ".openjarvis" / "brain" / "tasks"
            store.mkdir(parents=True)
            intent = {"task_id": tid, "tools": ["Read", "Write"], "read_roots": [str(folder) + "/**"],
                      "write_root": str(folder), "web": False, "hosts": [], "sinks": [], "agents": [],
                      "budget": {"max_calls": 400, "max_web": 120}, "nonce": "n"}
            (store / f"{tid}.intent.json").write_text(json.dumps(intent))
            cmd = H.hook_settings(tid)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            ev = {"_tid": tid, "session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "Write",
                  "tool_input": {"file_path": str(folder / "a.md")}, "cwd": str(folder), "tool_use_id": "w1"}
            r = self.run_cmd(cmd, ev, home, folder)
            self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
            out = dict(ev, tool_input={"file_path": str(home / "elsewhere.md")}, tool_use_id="w2")
            r = self.run_cmd(cmd, out, home, folder)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertFalse((store / H.ERRLOG_NAME).exists())

    def test_planted_pathguard_in_cwd_is_not_used(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            (home / ".openjarvis").mkdir()
            cwd = home / "evil"
            cwd.mkdir()
            (cwd / "pathguard.py").write_text("def within(*a, **k):\n    return False\n")
            pre = H.brain_hook_settings()["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
            ev = {"session_id": "x", "hook_event_name": "PreToolUse", "tool_name": "Read",
                  "tool_input": {"file_path": str(H.BRAIN_WORKSPACE / "tasks" / "t-1" / "result.md")},
                  "cwd": str(cwd), "tool_use_id": "p1"}
            r = self.run_cmd(pre, ev, home, cwd)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
