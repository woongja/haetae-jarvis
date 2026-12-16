"""Exercise the same pending request through all five real decision paths, without live services."""

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import brain
import gworkspace as G
import harness as H
import phone
import tasks as T
from test_tasks import Base, NOW


# Y = permitted after channel authentication and any required full read-back.
# Phone announces only titles. Watch starts belong to the automatic watch gate.
CHANNELS = ("cli", "imessage", "phone", "holo-voice", "hud-click")
MATRIX = {
    #                         CLI SMS Tel Mic HUD
    "task":                   "Y   Y   Y   Y   Y",  # mail
    "work":                   "Y   Y   Y   Y   -",  # web-tainted turn
    "screen":                 "Y   Y   Y   Y   Y",
    "tool":                   "Y   Y   -   Y   Y",
    "commit":                 "Y   Y   -   -   -",
    "site":                   "Y   Y   -   -   -",
    "highrisk":               "Y   Y   -   -   -",
    "amount":                 "Y   Y   -   -   -",
    "sms_only":               "Y   Y   -   -   -",
    "strict_body":            "Y   Y   -   -   -",
    "external_read":          "Y   Y   -   -   -",
    "tainted_sink":           "Y   Y   -   -   -",
    "steer":                  "Y   Y   -   Y   -",
    "private":                "Y   Y   Y   Y   -",
    "app":                    "Y   Y   -   -   -",
    "private_sink":           "Y   Y   -   Y   -",
    "app_sink":               "Y   Y   -   -   -",
    # App profiles and their commits always read external content.
    "app_commit":             "Y   Y   -   -   -",
    "app_commit_delete":      "Y   Y   -   -   -",
    "app_commit_tainted":     "Y   Y   -   -   -",
    "watch":                  "-   -   -   -   -",
    "watch_sink":             "-   -   -   -   -",
    "ctl_review":             "Y   Y   -   -   -",
    "retry":                  "Y   Y   -   -   -",
    "clipped":                "Y   -   -   -   -",
    "legacy_sink":            "-   -   -   -   -",
}


class Terminal(io.StringIO):
    def isatty(self):
        return True


class ApprovalPolicy(Base):
    def cli(self, aid, cmd="approve", answer="승인"):
        out = Terminal()
        with mock.patch("sys.stdin", Terminal(answer)), redirect_stdout(out), redirect_stderr(out):
            rc = T.cli([cmd, aid])
        return rc, out.getvalue()

    def make_item(self, name):
        m = self.manager()
        if name in ("tool", "amount", "clipped", "strict_body", "external_read", "watch_sink", "private_sink",
                    "app_sink", "tainted_sink"):
            r = m.submit({"title": "t", "body": "b"}, now=NOW)
            if name == "tainted_sink":
                r.update(source="mail", tainted=True)
                T.save(r)
            if name in ("private_sink", "app_sink"):
                r.update(profile=name.split("_")[0])
                T.save(r)
            if name == "watch_sink":
                r.update(source="watch", profile="private")
                T.save(r)
            body = {"amount": "3만 원", "clipped": "가" * 600 + "마지막"}.get(name, "내용")
            ev = {"tool_name": "mcp__test__send", "tool_use_id": "x", "tool_input": {"body": body}}
            H.resolve_ask(r["id"], ev, "r", T.STORE, extra={"strict_body": name == "strict_body"})
            self.assertTrue(m._park_deferred(r, {"id": "x"}))
            m._tick_approvals()
            m._flush_reports()
            if name == "external_read":  # discovered after the approval was created
                G.cache_put(r["id"], "flags", "mail", {}, T.STORE)
            return T.load_approval(r["approval_id"])
        if name.startswith("app_commit"):
            r = m.submit({"title": "t", "body": "b"}, now=NOW)
            r.update(profile="app", status="running", apps=["com.apple.Notes"], started=T.time.time(), model="sonnet")
            if name.endswith("tainted"):
                r.update(source="mail", tainted=True)
            T.save(r)
            p = dict(task=r["id"], requested=T.time.time(), operation="app_click", argument=None, ref="e2",
                     target=[0, 1], risk="irreversible" if name.endswith("delete") else "commit", app="Notes",
                     bundle="com.apple.Notes", window="메모", document="",
                     state=[[[0], "AXWindow", "메모", "", "", "", "", "", "", "", ""],
                            [[0, 1], "AXButton", "삭제", "", "", "", "", "", "", "", ""]],
                     pid=10, generation=100, nonce="c"*64, snapshot="b"*32, state_sha="e"*64, summary="")
            T.service_app_review(r, lambda *_: {"proposal": p})
            a, = T.load_approvals()
            m._tick_approvals()
            m._flush_reports()
            return T.load_approval(a["id"])
        if name in ("commit", "site", "highrisk", "sms_only", "legacy_sink", "steer"):
            kind = {"sms_only": "resume", "legacy_sink": "tool"}.get(name, name)
            # Before full read-back binding, _park_deferred still recorded the tool and call ID.
            legacy = dict(tool="mcp__test__send", tool_use_id="x", summary="내용") if name == "legacy_sink" else {}
            a = T.create_approval("t-20261205-200000", kind, sms_only=name == "sms_only",
                                  tainted=name == "steer", **legacy)
            m._tick_approvals()
            m._flush_reports()
            return T.load_approval(a["id"])
        if name == "task":
            return self.pending_start(m, source="mail")
        if name == "work":
            # A subagent web search taints the turn. The brain's own search uses intent binding.
            b = brain.Brain.__new__(brain.Brain)
            b.tasks = m
            with mock.patch.object(T, "now_kst", return_value=NOW):
                task, = b.handle_tasks('<task title="조사">웹 조사</task>', [{"name": "WebSearch", "subagent": True}], False)
            m._flush_reports()
            r = T.load(task["id"])
            self.assertEqual((r["source"], r["status"]), ("work", "needs_confirm"))
            return r
        if name == "screen":
            return self.pending_start(m, source="user", origin="screen")
        if name == "private":
            return self.pending_start(m, profile="private")
        if name == "app":
            with mock.patch("app_ctl.resolve_apps", return_value=["test.app"]):
                return self.pending_start(m, profile="app", apps="test.app")
        if name == "ctl_review":
            return self.pending_start(m, source="work", ctl_review=True)
        if name == "retry":
            T.save({"id": "t-20261204-200000", "status": "failed", "created": 1, "title": "t"})
            return self.pending_start(m, source="user", origin="screen", retry_of="t-20261204-200000")
        if name == "watch":
            r = self.pending_start(m)  # defensive check for a stale record, watch normally auto-starts
            r.update(source="watch", profile="private")
            T.save(r)
            return r
        self.fail(name)

    def decide(self, a, channel, allow=True):
        aid = a["id"]
        h = T.id_hash(aid)
        decision = "approve" if allow else "deny"
        if channel == "cli":
            return self.cli(aid, decision)[0] == 0
        if channel == "imessage":
            return T.resolve_by_code(a["code"], allow, T.time.time(), log=self.logs.append)["matched"] == aid
        if channel == "phone":
            with mock.patch.object(phone, "log", self.logs.append):
                reply = phone.handle_task_command("1번 승인" if allow else "1번 거절", T.pending_confirm())
                return reply == (phone.TASK_DONE_OK if allow else phone.TASK_DONE_DENY).format(n=1)
        if channel == "holo-voice":
            reply = T.approve_voice(1, decision, h, now=100, log=self.logs.append)
            if reply.get("confirm"):
                self.assertTrue(allow)
                self.assertLessEqual(len(reply["say"]), 120)
                self.assertIn("내용", reply["say"])
                reply = T.approve_voice(None, "approve", now=110, log=self.logs.append)
            return reply["ok"]
        T._write_0600(T.hud_seen_path(), json.dumps({h: 1}))
        reply = T.approve_click(h, decision, now=100, log=self.logs.append)
        if reply.get("confirm"):
            reply = T.approve_click(h, decision, reply["nonce"], now=101, log=self.logs.append)
        return reply["ok"]

    def test_channel_matrix(self):
        """tasks.py:3919-3924 — external app profiles and commits require text review."""
        root = T.STORE
        for name, row in MATRIX.items():
            for channel, mark in zip(CHANNELS, row.split(), strict=True):
                with self.subTest(kind=name, channel=channel), mock.patch.object(T, "STORE", root / name / channel):
                    a = self.make_item(name)
                    it, = T.voice_pending()
                    allowed = mark == "Y"
                    self.assertEqual(T.approval_allowed(it, channel)[0], allowed)
                    if channel == "hud-click":
                        self.assertEqual(T.click_eligible(it), allowed)
                        self.assertEqual(T.voice_pending_view()[0]["one_click"], allowed)
                    self.assertEqual(self.decide(a, channel), allowed)
                    saved = (T.load_approval if "kind" in a else T.load)(a["id"])
                    self.assertEqual(saved["status"] in ("queued", "approved", "done"), allowed)
                    if allowed:
                        if name in ("task", "work", "screen"):
                            self.assertEqual(saved["status"], "queued")
                        self.assertEqual(saved["approved_via"], channel)
                    else:
                        self.assertEqual(saved["status"], a["status"])
                        self.assertEqual(saved["code"], a["code"])

    def test_deny_every_pending_item_on_every_channel(self):
        root = T.STORE
        for name in MATRIX:
            for channel in CHANNELS:
                with self.subTest(kind=name, channel=channel), mock.patch.object(T, "STORE", root / name / channel):
                    a = self.make_item(name)
                    self.assertTrue(self.decide(a, channel, allow=False))
                    saved = (T.load_approval if "kind" in a else T.load)(a["id"])
                    self.assertEqual((saved["status"], saved["approved_via"], saved["code"]), ("denied", channel, None))

    def google(self, body, name="send_new", external=False):
        m = self.manager()
        r = m.submit({"title": "t", "body": "b", "profile": "private"}, now=NOW)
        inp = {"to": ["a@b.co"], "body": body, "subject": "제목"}
        if name == "send_reply":
            inp.pop("subject")
            inp["thread_id"] = "thread1"
            G.cache_put(r["id"], "threads", "thread1", {"subject_re": "Re: 제목", "reply_to": ["a@b.co"]}, T.STORE)
        if name == "create_event":
            inp = {"title": "회의", "start": "2026-12-10", "end": "2026-12-11", "description": body}
        if external:
            G.cache_put(r["id"], "flags", "mail", {}, T.STORE)
        ev = {"tool_name": G.PREFIX + name, "tool_use_id": "x", "tool_input": inp,
              "cwd": str(T.TASKS_DIR / r["id"]), "hook_event_name": "PreToolUse"}
        T.write_intent({"task_id": r["id"], "tools": [ev["tool_name"]], "named_addresses": ["a@b.co"]})
        self.assertEqual(self.hook(r, ev), "defer")
        self.assertTrue(m._park_deferred(r, {"id": "x"}))
        m._tick_approvals()
        m.sent = []
        m.reply = lambda text: m.sent.append(text) or True
        m._flush_reports()
        a = T.load_approval(r["approval_id"])
        self.assertEqual(a["input_sha256"], H.sha256(inp)[0])
        return m, r, ev, a

    def hook(self, r, ev):
        out = io.StringIO()
        with mock.patch.object(G, "enabled", return_value=True), mock.patch.object(G, "sends_today", return_value=0), redirect_stdout(out):
            rc = H.main(["pre", "--task", r["id"], "--strict"], stdin=io.StringIO(json.dumps(ev)),
                        environ={"HAETAE_TASK_ID": r["id"]}, store=T.STORE)
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] if out.getvalue() else "pass"

    def test_readback_limits_and_interactive_cli(self):
        now = 100
        for name, body in (("send_new", "가" * 600 + "끝"), ("send_reply", "가\n" * 80 + "끝"),
                           ("send_new", ("가" * 500 + "\n") * 3 + "끝"), ("send_reply", "가" * 7999 + "끝"),
                           ("create_event", "가" * 120 + "끝")):
            # A previous refusal leaves a durable reply for the next flush.
            with self.subTest(tool=name, size=len(body)), mock.patch.object(T, "STORE", T.STORE / f"{name}-{len(body)}"):
                m, r, ev, a = self.google(body, name)
                self.assertNotIn("끝", a["summary"])
                self.assertIn(T.MAC_REVIEW, m.sent[-1])
                self.assertNotIn(f"승인 {a['code']}", m.sent[-1])
                self.assertIn(f"거절 {a['code']}", m.sent[-1])
                self.assertNotIn("sms_readback_sha256", a)
                for channel in CHANNELS[1:]:
                    self.assertEqual(T.approval_allowed(a, channel), (False, T.MAC_REVIEW))
                self.assertEqual(T.resolve_by_code(a["code"], True, T.time.time())["reason"], T.MAC_REVIEW)
                self.assertEqual(phone.handle_task_command("1번 승인", T.pending_confirm()), T.MAC_REVIEW)
                now += 10
                self.assertEqual(T.approve_voice(None, "approve", now=now)["say"], T.MAC_REVIEW)
                self.assertEqual(T.approve_click(T.id_hash(a["id"]), "approve")["say"], T.MAC_REVIEW)
                self.assertFalse(T.approve(a["id"])[0])
                for cmd, answer, expected in (("show", "", 0), ("approve", "", 1), ("approve", "승인", 0)):
                    rc, text = self.cli(a["id"], cmd, answer)
                    self.assertEqual(rc, expected)
                    self.assertIn(body, text)
                    self.assertNotIn(a["code"], text)
                with mock.patch.object(m, "_start"):
                    m._tick_deferred([r], 0)
                self.assertEqual(self.hook(r, ev), "pass")
                self.assertEqual(self.hook(r, ev), "deny")

    def test_full_sms_envelope_and_voice_limit(self):
        _, _, _, a = self.google("가" * 480 + "\n" + "나" * 480 + "\n" + "다" * 480)
        self.assertEqual(a["full_readback"], a["summary"])
        self.assertEqual(T.approval_allowed(a, "imessage"), (False, T.MAC_REVIEW))
        _, _, _, b = self.google("첫 줄\n" + "나" * 120 + "끝")
        self.assertEqual(T.approval_allowed(b, "holo-voice"), (False, T.MAC_REVIEW))
        sms = T.approval_text(b)
        self.assertIn("끝", sms)
        self.assertFalse(T.callreq._BAD.search(sms))
        self.assertTrue(self.decide(b, "imessage"))

    def test_external_mail_and_short_voice(self):
        _, _, _, a = self.google("내용", external=True)
        self.assertTrue(a["strict_body"])
        self.assertFalse(self.decide(a, "phone"))
        self.assertFalse(self.decide(a, "holo-voice"))
        self.assertTrue(self.decide(a, "imessage"))
        _, _, _, b = self.google("내용")
        self.assertNotIn("body", T.voice_pending_view()[0])
        self.assertIn("내용", T.approve_voice(None, "approve", now=120)["say"])
        self.assertTrue(T.approve_voice(None, "approve", now=130)["ok"])

    def test_indented_addresses_only_fold_whitespace_for_hud(self):
        for name in ("send_new", "send_reply"):
            with self.subTest(name=name), mock.patch.object(T, "STORE", T.STORE / name):
                _, _, _, a = self.google("첫 줄\n두 번째 줄", name)
                self.assertIn("\n  a@b.co", a["full_readback"])
                self.assertFalse(T.click_eligible(a))  # real private profile remains click-ineligible
                public = dict(a, profile="web")
                self.assertTrue(T.click_eligible(public))
                with mock.patch.object(T, "voice_pending", return_value=[public]):
                    view, = T.voice_pending_view()
                self.assertEqual(view["body"], " ".join(T._display_line(a).split()))
                with mock.patch.object(T, "_hud_body", return_value=view["body"].replace("a@b.co", "b@b.co")):
                    self.assertFalse(T.click_eligible(public))
                self.assertFalse(T.click_eligible(dict(public, summary=a["summary"].replace("a@b.co", "b@b.co"))))
                first = T.approve_voice(None, "approve", now=100)
                self.assertTrue(first["confirm"])
                self.assertIn("a@b.co", first["say"])
                self.assertIn("첫 줄, 두 번째 줄", first["say"])
                self.assertNotIn("\\n", first["say"])
                self.assertIn("첫 줄\\n두 번째 줄", T.approval_text(a))
                self.assertTrue(T.approve_voice(None, "approve", now=110)["ok"])

    def test_mcp_lines_spoken_with_pauses(self):
        a = self.pending_sink("send", "첫 줄\n마지막")
        spoken = T.approve_voice(None, "approve", now=100)
        self.assertTrue(spoken["confirm"])
        self.assertIn("첫 줄, 마지막", spoken["say"])
        self.assertNotIn("\\n", spoken["say"])
        self.assertEqual(T.load_approval(a["id"])["status"], "pending")

    def test_unreviewable_mcp_send_notifies_once_without_input(self):
        for inp in ({"args": [{"password": "비공개"}]}, {"body": "비공개" * 5500}):
            with self.subTest(field=next(iter(inp))):
                m = self.manager()
                r = m.submit({"title": "t", "body": "b"}, now=NOW)
                ev = {"tool_name": "mcp__test__send", "tool_use_id": "x", "tool_input": inp}
                self.assertEqual(H.resolve_ask(r["id"], ev, "r", T.STORE)[0], "defer")
                self.assertTrue(m._park_deferred(r, {"id": "x"}))
                sent = []
                m.reply = sent.append
                m._tick_approvals()
                m._tick_approvals()
                m._flush_reports()
                self.assertEqual(sent, [T.UNREVIEWABLE_SINK])
                a = T.load_approval(r["approval_id"])
                self.assertEqual((a["status"], a["code"]), ("denied", None))
                self.assertNotIn("비공개", json.dumps([a, H.read_defer(r["id"], T.STORE), sent], ensure_ascii=False))
                with mock.patch.object(m, "_start"):
                    m._tick_deferred([r], 0)
                self.assertEqual(H.resolve_ask(r["id"], ev, "r", T.STORE)[0], "deny")

    def test_changed_defer_or_input_never_passes(self):
        for phase in ("before", "after", "resume"):
            with self.subTest(phase=phase):
                m, r, ev, a = self.google("가" * 600 + "A")
                d = H.read_defer(r["id"], T.STORE)
                ev["tool_input"]["body"] = "가" * 600 + "B"
                d["input_sha256"] = H.sha256(ev["tool_input"])[0]
                if phase == "before":
                    H.write_defer(r["id"], d, T.STORE)
                    self.assertFalse(self.decide(a, "cli"))
                    continue
                self.assertTrue(self.decide(a, "cli"))
                if phase == "after":
                    H.write_defer(r["id"], d, T.STORE)
                with mock.patch.object(m, "_start"):
                    m._tick_deferred([r], 0)
                self.assertEqual(self.hook(r, ev), "deny")

    def test_missing_or_masked_text_never_authorizes_send(self):
        _, r, _, a = self.google("앞\npassword=unit-test-value")
        self.assertNotIn("unit-test-value", json.dumps([a, H.read_defer(r["id"], T.STORE)]))
        for channel in CHANNELS:
            self.assertFalse(T.approval_allowed(a, channel)[0])
        self.assertFalse(self.decide(a, "cli"))
        self.assertFalse(T.approval_allowed({"kind": "task"}, "unknown")[0])

    def test_cli_rejects_piped_approval(self):
        a = self.make_item("clipped")
        with mock.patch("sys.stdin", io.StringIO("승인\n")), redirect_stdout(Terminal()), redirect_stderr(io.StringIO()):
            self.assertEqual(T.cli(["approve", a["id"]]), 1)
        self.assertEqual(T.load_approval(a["id"])["status"], "pending")

    def test_replaced_request_cannot_reuse_a_review(self):
        root = T.STORE
        for channel in ("cli", "imessage", "holo-voice", "hud-click"):
            with self.subTest(channel=channel), mock.patch.object(T, "STORE", root / channel):
                a = self.make_item("tool")
                h = T.id_hash(a["id"])

                def replace_request(*_):
                    # Both records now agree, but the user saw the original request.
                    d = H.read_defer(a["task_id"], T.STORE)
                    text = a["full_readback"].replace("내용", "변경")
                    for record in (a, d):
                        record.update(summary=text, full_readback=text, input_sha256=H.sha256({"body": "변경"})[0])
                        record["readback_sha256"] = H.readback_hash(record)
                    H.write_defer(a["task_id"], d, T.STORE)
                    T.save_approval(a)
                    return "승인"

                if channel == "cli":
                    with mock.patch("builtins.input", side_effect=replace_request):
                        self.assertEqual(self.cli(a["id"])[0], 1)
                elif channel == "imessage":
                    replace_request()
                    self.assertFalse(self.decide(a, channel))
                elif channel == "holo-voice":
                    self.assertTrue(T.approve_voice(1, "approve", h, now=100)["confirm"])
                    replace_request()
                    self.assertFalse(T.approve_voice(None, "approve", now=110)["ok"])
                else:
                    T._write_0600(T.hud_seen_path(), json.dumps({h: 1}))
                    nonce = T.approve_click(h, "approve", now=100)["nonce"]
                    replace_request()
                    self.assertFalse(T.approve_click(h, "approve", nonce, now=101)["ok"])
                self.assertEqual(T.load_approval(a["id"])["status"], "pending")

    def test_ambiguous_code_and_hud_hash_cannot_select_a_send(self):
        a = self.make_item("tool")
        r = self.pending_start(self.manager())
        r["code"] = a["code"]
        T.save(r)
        self.assertIsNone(T.resolve_by_code(a["code"], True, T.time.time())["matched"])
        with mock.patch.object(T, "id_hash", return_value="abcdef"):
            T._write_0600(T.hud_seen_path(), json.dumps({"abcdef": 1}))
            self.assertFalse(T.approve_click("abcdef", "approve", now=100).get("confirm"))
        self.assertEqual(T.load_approval(a["id"])["status"], "pending")
        self.assertEqual(T.load(r["id"])["status"], "needs_confirm")

    def test_stale_armed_defer_is_revoked_before_restart(self):
        m, r, ev, a = self.google("내용")
        self.assertTrue(self.decide(a, "imessage"))
        d = H.read_defer(r["id"], T.STORE)
        d.update(status="approved")
        H.write_defer(r["id"], d, T.STORE)
        with mock.patch.object(m, "_start"):
            m._tick_deferred([r], 0)
        self.assertEqual(self.hook(r, ev), "deny")
