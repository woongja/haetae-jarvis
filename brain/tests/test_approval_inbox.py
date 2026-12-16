"""Stage 6. All channels run against the same temporary store, with no live I/O."""
import io
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from test_tasks import Base, T, MG, NOW
from test_approval_policy import Terminal
import approval_store as inbox
import harness as H
import ops
import phone


class Inbox(Base):
    def test_short_id_collision_survives_reload_and_spent_code_is_reserved(self):
        m = self.manager()
        with mock.patch.object(inbox, "short", return_value="abcdef"):
            first, second = self.pending_start(m), self.pending_start(m)
        self.assertNotEqual(first["short_id"], second["short_id"])
        self.assertEqual(T.voice_pending_view()[1]["id"], second["short_id"])
        self.assertIn(second["short_id"], T.notify_text(T.load(second["id"])))
        self.assertTrue(T.approve(first["id"], False)[0])
        with mock.patch.object(inbox.secrets, "randbelow", return_value=int(first["code"])):
            with self.assertRaises(ValueError):
                inbox.issue_code(T._items())

    def test_race_cli_and_phone_then_sms_replay(self):
        m = self.manager()
        r = self.pending_start(m)
        other = self.pending_start(m)
        gate = threading.Barrier(2)

        def decide(channel):
            gate.wait(3)
            return T.approve(r["id"], via=channel, log=self.logs.append)

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(decide, ("cli", "phone")))
        self.assertCountEqual(results, [(True, "queued"), (False, inbox.ALREADY)])
        self.assertEqual(sum(a["status"] == "approved" for a in T._items().values()), 1)
        self.assertEqual(T.resolve_by_code(r["code"], True, T.time.time())["reason"], inbox.ALREADY)
        self.assertEqual(T.load(other["id"])["code_tries"], 0)
        self.assertIn(inbox.ALREADY, T.approve_voice(1, "approve", r["short_id"])["say"])
        self.assertEqual(T.approve_click(r["short_id"], "approve")["say"], inbox.ALREADY)
        self.assertEqual((T.STORE / "inbox.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("code", json.loads((T.STORE / (r["id"] + ".json")).read_text())["outbox"])

    def test_same_id_and_channel_limits(self):
        r = self.pending_start(self.manager())
        h = r["short_id"]
        self.assertEqual(T.voice_pending_view()[0]["id"], h)
        self.assertIn(h, phone.confirm_greeting("", T.pending_confirm()))
        self.assertIn(h, T.notify_text(r))
        with redirect_stdout(io.StringIO()) as buf:
            T.cli(["approvals"])
        self.assertNotIn(h, buf.getvalue())
        with mock.patch.object(T, "inbox_enabled", return_value=True):
            with redirect_stdout(io.StringIO()) as buf:
                T.cli(["approvals"])
                self.assertEqual(T.cli(["approve", h]), 0)
        self.assertIn(h, buf.getvalue())
        self.assertIn("CLI, 문자, 전화, 음성, HUD", buf.getvalue())   # mail-turn start: HUD two-click too (2026-12-15)
        self.assertNotIn(r["code"], buf.getvalue())

    def test_ttl_and_counts(self):
        m = self.manager()
        a = T.create_approval("t-20261205-200000", "site", domain="example.org")
        m._tick_approvals()
        r = self.pending_start(m)
        T.time._start += 601
        self.assertEqual([p["id"] for p in T.pending_items()], [r["id"]])
        self.assertEqual(T.load_approval(a["id"])["status"], "expired")
        with mock.patch.object(ops, "time", T.time):
            self.assertEqual(ops.check_approvals(T.STORE), (ops.INFO, "승인 대기 1건, 만료 1건"))
        T.time._start += 86400
        self.assertEqual(T.pending_items(), [])
        self.assertEqual(T.load(r["id"])["status"], "expired")
        self.assertIsNone(T.load(r["id"])["code"])

    def test_diagnostic_read_only_then_migration_retires_legacy_decisions(self):
        old = T.approvals_dir()
        old.mkdir(parents=True)
        tid = "t-20261205-200000"
        task = dict(id=tid, status="needs_confirm", source="work", profile="private", created=NOW.timestamp(),
                    title="제목", body="본문", model="sonnet", effort="medium", code="123456", code_unsent=False,
                    sent_at=NOW.timestamp())
        (T.STORE / (tid + ".json")).write_text(json.dumps(task))
        a = dict(id=tid+"-a1", task_id=tid, kind="site", domain="example.org", title="사이트",
                 created=NOW.timestamp(), status="pending", code="123457")
        file = old / (a["id"] + ".json")
        file.write_text(json.dumps(a))
        grant = dict(a, id=tid+"-a7", status="approved", code=None)
        (old / (grant["id"] + ".json")).write_text(json.dumps(grant))
        for i, data in enumerate(("{", "[]", '{"status":"approved"}', '{"id":null}', 'null'), 2):
            (old / f"{tid}-a{i}.json").write_text(data)
        (T.STORE / "t-20261205-200001.json").write_bytes(b"\xff")
        before = file.read_bytes()
        self.assertEqual(inbox.snapshot(T.STORE)[tid]["status"], "pending")
        self.assertEqual(file.read_bytes(), before)
        self.assertFalse((T.STORE / "inbox.json").exists())
        self.assertEqual({r["id"] for r in T.pending_items()}, {tid, a["id"]})
        self.assertEqual(sum(r["status"] == "expired" for r in T._items().values()), 7)
        self.assertFalse(T.approve(a["id"], via="phone")[0])
        self.assertTrue(T.approve(a["id"], False)[0])
        self.assertFalse(file.exists())
        archive = T.STORE / "approvals.migrated"
        self.assertEqual(archive.stat().st_mode & 0o777, 0o700)
        self.assertEqual((archive / file.name).read_bytes(), before)
        self.assertFalse(list(old.glob("*.json")))
        stub = inbox.read_json(T.STORE / (tid + ".json"))
        self.assertEqual((stub["status"], stub["code"]), ("expired", None))
        self.assertFalse(inbox.legacy_rows(T.STORE))
        self.assertEqual(T.resolve_by_code("123456", True, T.time.time())["matched"], tid)
        self.assertEqual(T.pending_items(), [])
        self.assertFalse(T.approve(a["id"])[0])
        (T.STORE / "inbox.json").write_text("{")
        with self.assertRaises(ValueError):
            T.approve(a["id"])

    def test_decision_ignores_bookkeeping_but_rejects_changed_code(self):
        m = self.manager()
        original = T.load_approval

        def race(aid):
            seen = original(aid)
            with inbox.transaction(T.STORE) as rows:
                rows[aid].update(hint_sent=True, reply_pending="회신",
                                 outbox={"reply": {"tries": 2, "state": "pending", "next_at": 0, "text": "회신"}})
            return seen

        r = self.pending_start(m)
        with mock.patch.object(T, "load_approval", side_effect=race):
            self.assertEqual(T.approve(r["id"]), (True, "queued"))
        self.assertEqual(T.approve(r["id"]), (False, inbox.ALREADY))
        self.assertEqual(original(r["id"])["outbox"]["reply"]["tries"], 2)
        a = T.create_approval(r["id"], "site", domain="example.org")
        m._tick_approvals()
        seen = original(a["id"])
        with inbox.transaction(T.STORE) as rows:
            rows[a["id"]]["code"] = inbox.issue_code(rows)
        with mock.patch.object(T, "load_approval", return_value=seen):
            self.assertEqual(T.approve(a["id"]), (False, inbox.ALREADY))
        self.assertEqual(original(a["id"])["status"], "pending")

    def test_existing_stage6_inbox_retires_stale_files_without_reimport(self):
        r = self.pending_start(self.manager())
        a = T.create_approval(r["id"], "site", domain="example.org")
        self.assertTrue(T.approve(r["id"], False)[0])
        # Stage 6 already migrated the rows, but left these stage 5 copies live.
        (T.STORE / ".inbox-migrated").write_bytes(b"")
        path = T.STORE / (r["id"] + ".json")
        path.write_text(json.dumps(r))
        T.approvals_dir().mkdir()
        (T.approvals_dir() / (a["id"] + ".json")).write_text(json.dumps(dict(a, status="approved")))
        with inbox.transaction(T.STORE) as rows:
            self.assertEqual(rows[r["id"]]["status"], "denied")
            self.assertEqual(rows[a["id"]]["status"], "pending")
        self.assertFalse(inbox.legacy_rows(T.STORE))
        self.assertIsNone(inbox.read_json(path)["code"])
        self.assertEqual(T.load(r["id"])["status"], "denied")
        self.assertEqual(T.load_approval(a["id"])["status"], "requested")

    def test_unbound_legacy_tool_expires_and_malformed_write_cannot_poison_inbox(self):
        tid = "t-20261205-200000"
        aid = tid + "-a1"
        T.approvals_dir().mkdir(parents=True)
        old = dict(id=aid, task_id=tid, status="pending", kind="tool", created=NOW.timestamp(),
                   title="도구", tool="mcp__test__send", tool_use_id="x", summary="내용", code="123456")
        (T.approvals_dir() / (aid + ".json")).write_text(json.dumps(old))
        self.assertEqual(T.load_approval(aid)["status"], "expired")
        self.assertFalse(T.approve(aid)[0])
        with self.assertRaisesRegex(ValueError, "invalid approval item"):
            T.create_approval(tid, "tool")
        self.assertEqual(list(inbox.snapshot(T.STORE)), [aid])

    def test_apply_failure_expires_and_tells_user_without_logging_content(self):
        q = MG.quarantine("사용자는 차를 좋아한다")
        with redirect_stdout(io.StringIO()):
            MG.print_quarantine()

        def fail(*args, **kw):
            self.assertTrue(MG.Lock()._held.get("memory_graph"))
            self.assertEqual(T.load_approval(q["id"])["status"], "pending")
            raise OSError("private detail")

        with mock.patch.object(MG, "apply_fact", side_effect=fail), self.assertLogs(MG.__name__, "ERROR") as log:
            with self.assertRaisesRegex(SystemExit, "실패.*만료"):
                MG.quarantine_resolve(q["id"], True)
        self.assertIn("OSError", log.output[0])
        self.assertNotIn("private detail", log.output[0])
        self.assertEqual(T.load_approval(q["id"])["status"], "expired")
        self.assertEqual(MG.quarantine_list(), [])
        path = MG.WORKSPACE / q["file"]
        self.assertFalse(path.exists())
        self.assertEqual(MG.load_note(path.parent / "_resolved" / path.name).meta["status"], "expired")
        self.assertFalse(MG.build_graph().notes)

    def test_corruption_isolates_approvals_and_repair_expires_all(self):
        m = self.manager()
        pending = self.pending_start(m)
        approved = self.pending_start(m)
        self.assertTrue(T.approve(approved["id"])[0])
        q = MG.quarantine("승인 대기 중인 기억")
        child = T.create_approval(pending["id"], "site", domain="example.org")
        m._tick_approvals()
        self.assertTrue(T.approve(child["id"])[0])
        work, cancel = [m.submit(dict(title=t, body="b"), now=NOW) for t in ("실행", "취소")]
        path = T.STORE / "inbox.json"
        bad = path.read_bytes()[:-1]
        path.write_bytes(bad)
        path.chmod(0o644)
        level, reason = ops.check_approvals(T.STORE)
        self.assertEqual(level, ops.RED)
        self.assertIn("JSON", reason)
        self.assertIn("repair", reason)
        self.assertNotIn(pending["code"], reason)
        self.assertTrue(m.cancel(cancel["id"])[0])
        m.tick()
        self.assertEqual(len(self.procs), 1)
        self.assertEqual(T.load(work["id"])["status"], "running")
        self.assertEqual(T.voice_pending_view(), [])
        with self.assertRaises(inbox.InboxError):
            T.browser_decision(child["id"])
        self.finish(self.procs[0], work["id"])
        m.tick()
        self.assertEqual(self.injected[-1][0]["id"], work["id"])
        with redirect_stderr(io.StringIO()):
            self.assertEqual(T.cli(["approvals", "repair"]), 1)
        self.assertEqual(path.read_bytes(), bad)
        self.enterContext(mock.patch.object(T, "inbox_enabled", return_value=True))
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(T.cli(["approvals", "repair"]), 0)
        self.assertNotIn(pending["code"], out.getvalue())
        backup, = T.STORE.glob("inbox.json.bad-*")
        self.assertEqual(backup.read_bytes(), bad)
        for p in (backup, path):
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(MG.quarantine_list(), [])
        rows = T._items()
        self.assertEqual(set(rows), {x["id"] for x in (pending, approved, q, child)})
        self.assertTrue(all(a["status"] == "expired" and a["code"] is None and "grant" not in a
                            for a in rows.values()))
        self.assertEqual(T.browser_decision(child["id"]), "expired")
        self.assertEqual(ops.check_approvals(T.STORE)[0], ops.INFO)
        m.tick()
        self.assertEqual(len(self.procs), 1)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(T.cli(["approvals", "repair"]), 1)

    def test_memory_review_and_watch_gate(self):
        q = MG.quarantine("사용자는 차를 좋아한다")
        watch = self.manager().submit({"title": "자동 조사", "profile": "private", "body": "b"},
                                      source="watch", watch_auto=True, now=NOW)
        self.assertEqual({a["kind"] for a in T.pending_items()}, {"memory", "watch"})
        self.assertEqual(T.voice_pending(), [])
        for aid in (q["id"], watch["id"]):
            self.assertFalse(T.approve(aid, via="cli")[0])
        item, = MG.quarantine_list()
        self.assertEqual(T.load_approval(q["id"])["short_id"], item["short_id"])
        with self.assertRaises(ValueError):
            MG.quarantine_resolve_id(q["id"], True, actor="phone", change_hash=item["change_hash"])
        MG.quarantine_resolve_id(q["id"], True, actor="holodesk", change_hash=item["change_hash"])
        self.assertEqual(T.load_approval(q["id"])["status"], "approved")
        with self.assertRaisesRegex(ValueError, inbox.ALREADY):
            MG.quarantine_resolve_id(q["id"], False)
        self.manager().cancel(watch["id"])
        self.assertEqual(T.load_approval(watch["id"])["status"], "denied")

    def test_repair_unparseable_inbox_uses_only_ids_and_never_follows_links(self):
        m = self.manager()
        r = self.pending_start(m)
        q = MG.quarantine("복구 대상인 기억")
        a = self.pending_sink("send")
        path = T.STORE / "inbox.json"
        path.write_bytes(b"\xff")
        backup, count = inbox.repair(T.STORE, [q["id"]])
        self.assertEqual(count, 3)
        self.assertEqual(backup.read_bytes(), b"\xff")
        self.assertEqual(T.load(r["id"])["status"], "expired")
        self.assertEqual(T.load_approval(a["id"])["status"], "expired")
        self.assertEqual(MG.quarantine_list(), [])
        self.assertEqual(T.pending_items(), [])
        self.assertNotEqual(T.create_approval(a["task_id"], "site", domain="example.org")["id"], a["id"])
        path.unlink()
        path.symlink_to(backup)
        with self.assertRaises(OSError):
            inbox.repair(T.STORE)
        self.assertTrue(path.is_symlink())
        self.assertEqual(backup.read_bytes(), b"\xff")

    def test_bad_memory_and_missing_migrated_store_do_not_reopen(self):
        folder = MG.WORKSPACE / "memory" / "quarantine"
        folder.mkdir(exist_ok=True)
        bad = folder / "q-abcd1234.md"
        bad.write_bytes(b"\xff")
        self.assertEqual(MG.quarantine_list(), [])
        self.assertEqual(T.load_approval(bad.stem)["status"], "expired")
        r = self.pending_start(self.manager())
        self.assertTrue(T.approve(r["id"], False)[0])
        (T.STORE / "inbox.json").unlink()
        with self.assertRaises(ValueError):
            T.pending_items()

    def test_google_start_receipt_in_real_pre_hook(self):
        tool = "mcp__google__send_new"
        inp = {"to": ["a@example.org"], "subject": "회의", "body": "오후 두 시"}
        spec = {"title": "메일", "profile": "private",
                "body": json.dumps({"tool": tool, "tool_input": inp}, ensure_ascii=False)}
        with (mock.patch.object(T.gworkspace, "enabled", return_value=True),
              mock.patch.object(T.gworkspace, "sends_today", return_value=0)):
            m = self.manager()
            self.assertEqual(m.submit(spec, now=NOW)["status"], "queued")  # feature off by default
            for change in (False, True):
                with mock.patch.object(T, "inbox_enabled", return_value=True):
                    r = m.submit(spec, now=NOW)
                self.assertEqual(r["status"], "needs_confirm")
                self.assertIn("오후 두 시", T.notify_text(r))
                self.assertFalse(T.voice_pending_view()[0]["one_click"])
                m._flush_reports()
                self.assertEqual(T.resolve_by_code(r["code"], True, T.time.time())["matched"], r["id"])
                T.write_intent(T.build_intent(T.load(r["id"]), {}))
                ev = {"tool_name": tool, "tool_use_id": "A", "hook_event_name": "PreToolUse",
                      "tool_input": dict(inp, body="오후 세 시") if change else inp,
                      "cwd": str(T.TASKS_DIR / r["id"])}
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(H.main(["pre", "--task", r["id"], "--strict"],
                                            stdin=io.StringIO(json.dumps(ev)),
                                            environ={"HAETAE_TASK_ID": r["id"]}, store=T.STORE), 0)
                if change:
                    self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "defer")
                else:
                    self.assertEqual(out.getvalue(), "")
                self.assertEqual(T.load_approval(r["id"])["status"], "approved" if change else "used")

    def test_unrelated_tool_or_input_leaves_exact_grant_available_once(self):
        m = self.manager()
        ev = dict(tool_name="mcp__demo__send", tool_input={"body": "hello"}, tool_use_id="A")
        action = {"tool": ev["tool_name"], "tool_input": ev["tool_input"]}
        with mock.patch.object(T, "inbox_enabled", return_value=True):
            r = m.submit({"title": "전송", "body": json.dumps(action)}, now=NOW)
        tid = r["id"]
        self.assertTrue(T.approve(tid, reviewed=r["outbound"]["readback_sha256"])[0])
        for other in (dict(ev, tool_name="mcp__other__send"), dict(ev, tool_input={"body": "changed"})):
            self.assertFalse(H._consume(T.STORE, H.review_request(tid, other)))
            self.assertEqual(T.load_approval(tid)["status"], "approved")
        self.assertEqual(H.resolve_ask(tid, ev, "send", T.STORE)[0], "pass")
        self.assertEqual(H.resolve_ask(tid, ev, "send", T.STORE)[0], "deny")

    def test_defer_file_alone_never_grants(self):
        T.STORE.mkdir(parents=True)
        tid = "t-20261205-200000"
        ev = {"tool_name": "mcp__demo__send", "tool_use_id": "A", "tool_input": {"body": "hi"}}
        d = H.review_request(tid, ev)
        H.write_defer(tid, dict(d, status="approved"), T.STORE)
        self.assertEqual(H.resolve_ask(tid, ev, "r", T.STORE)[0], "deny")

    def test_full_start_receipt_used_once_or_ask_again(self):
        for via, changed in (("cli", False), ("imessage", False), ("imessage", True), ("phone", False)):
            with self.subTest(via=via, changed=changed), mock.patch.object(T, "STORE", T.STORE / (via + str(changed))):
                m = self.manager()
                ev = dict(tool_name="mcp__demo__send", tool_input={"body": "hello"}, tool_use_id="A")
                action = {"tool": ev["tool_name"], "tool_input": ev["tool_input"]}
                with mock.patch.object(T, "inbox_enabled", return_value=True):
                    r = m.submit({"title": "전송", "body": json.dumps(action)}, now=NOW)
                m._flush_reports()
                self.assertIn("hello", T.notify_text(r))
                if via == "cli":
                    with mock.patch("sys.stdin", Terminal("승인")), redirect_stdout(Terminal()) as out:
                        self.assertEqual(T.cli(["approve", r["short_id"]]), 0)
                    self.assertIn("hello", out.getvalue())
                elif via == "imessage":
                    self.assertEqual(T.resolve_by_code(r["code"], True, T.time.time())["matched"], r["id"])
                else:
                    self.assertFalse(T.approve(r["id"], via=via)[0])
                    continue
                if changed:
                    ev["tool_input"]["body"] += " "
                result = H.resolve_ask(r["id"], ev, "send", T.STORE)[0]
                if changed:
                    self.assertEqual(result, "defer")
                else:
                    self.assertEqual(result, "pass")
                    self.assertEqual(T.load_approval(r["id"])["status"], "used")
                    self.assertEqual(H.resolve_ask(r["id"], ev, "send", T.STORE)[0], "deny")
