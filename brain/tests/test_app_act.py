"""Live companion L2a (acting: Notes + Calendar act, Finder read): app_ctl A2 tools, markers, idle guard,
commit gate, steer-per-step, daemon fastpaths, HUD plumbing. Every AX touch is faked (the `act` callable)."""
import io
import json
import os
import queue
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import app_ctl as A  # noqa: E402
import axnative as AX  # noqa: E402
import harness as H  # noqa: E402
import ops  # noqa: E402
import steer as S  # noqa: E402
import tasks as T  # noqa: E402
import test_tasks  # noqa: E402
from test_app_ctl import ALLOW, FakeSys  # noqa: E402

TID = "t-20261216-120000"
WIN = "메모"


def node(path, r, n="", d="", t="", sr="", v="", a=("AXPress|",), pc="", rw="", w=WIN):
    return {"p": list(path), "r": r, "sr": sr, "n": n, "d": d, "t": t, "v": v, "a": list(a), "pc": pc, "rw": rw, "w": w,
            "enabled": "1", "readable": True, "selected": "", "mark": ""}


NODES = [
    node([0], "AXWindow", WIN, sr="AXStandardWindow", a=()),
    node([0, 0], "AXButton", "새로운 메모", t="new", pc="AXWindow|메모||"),
    node([0, 1], "AXTextArea", d="본문", v="장보기", a=(), pc="AXWindow|메모||"),
    node([0, 2], "AXButton", "보내기", pc="AXWindow|메모||"),
    node([0, 3], "AXButton", "삭제", pc="AXWindow|메모||"),
    node([0, 4], "AXPopUpButton", "폴더", pc="AXWindow|메모||"),
    node([0, 5], "AXTextField", sr="AXSecureTextField", n="암호", v="hunter2", a=()),
    node([0, 6], "AXButton", "같은이름", pc="AXWindow|메모||"),          # twins: not unique in the window
    node([0, 7], "AXButton", "같은이름", pc="AXWindow|메모||"),
    node([0, 8], "AXButton"),                                               # unlabeled: no identity
    node([0, 9], "AXButton", "확인", pc="AXWindow|메모||"),                 # 확인 in a normal window: plain
    node([1], "AXWindow", "저장하시겠습니까?", sr="AXDialog", a=()),
    node([1, 0], "AXButton", "확인", pc="AXWindow|저장하시겠습니까?||", w="저장하시겠습니까?"),
    node([1, 1], "AXButton", "취소", pc="AXWindow|저장하시겠습니까?||", w="저장하시겠습니까?"),
]
SNAP = {"nodes": NODES, "windows": 2, "complete": True}


class FakeTree:
    front = True

    def same(self, other):
        return self is other

    def focused(self):
        return self.front


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class ActBase(unittest.TestCase):
    """A Controller with everything faked: AX act() records calls; flags, markers, clocks are ours."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.store = Path(self.tmp.name) / "tasks"
        self.store.mkdir()
        self.allow, errs = A.parse_allow(ALLOW)
        self.assertEqual(errs, [])
        self.sys = FakeSys()
        self.sys.starts = {101: 1000.0, 102: 1000.0}
        self.audit = []
        self.on = True
        self.act_on = True
        self.acts = []
        self.act_result = "ok"
        self.mono = FakeClock(100.0)
        self.wall = FakeClock(1_700_000_000.0)
        self.raw_idle = 60.0
        self.idle = A.IdleGuard(raw=lambda: self.raw_idle)
        import copy
        self.live = copy.deepcopy(SNAP)
        self.live.update(tree=FakeTree(), nodes=[n for n in self.live["nodes"] if not A.secure_node(n) and n["p"][0] == 0])
        self.before_write = lambda: None
        self.opened = []

        def act(tree, path, text, boundary):
            self.before_write()
            with boundary():
                self.acts.append((list(path), text))
                return self.act_result

        self.ctl = A.Controller(TID, ["com.apple.Notes", "com.apple.iCal"], self.audit.append,
                                enabled=lambda: self.on, allow=self.allow, sys_state=self.sys,
                                snap=lambda pid: self.live, opener=lambda b: self.opened.append(b) or True,
                                now=self.mono, sleep=lambda s: None, calls_path=self.store / f"{TID}.app.calls",
                                act_enabled=lambda: self.on and self.act_on, act=act, store=self.store,
                                idle=self.idle, wall=self.wall)

    def tearDown(self):
        self.tmp.cleanup()

    def snap(self, app="Notes"):
        self.mono.t += 1
        r = self.ctl.call("app_snapshot", {"app": app})
        self.assertFalse(r.get("error"), r["text"])
        return r

    def ref(self, title):
        return next(k for k, v in self.ctl.refs.items() if v["n"] == title and v["w"] == WIN)

    def call(self, tool, **args):
        return self.ctl.call(tool, args)

    def approve(self, ref, operation="app_click", **args):
        r = self.call("request_approval", ref=ref, operation=operation, summary="s", **args)
        self.assertTrue(r.get("waiting"), r)
        self.assertNotIn("nonce", r)
        f = self.ctl.privileged("review", {})["proposal"]
        fields = T._app_fields(TID, f)
        with T.inbox.transaction(self.store) as rows:
            aid = f"{TID}-a{len(rows)+1}"
            item = T.inbox.insert(rows, dict(fields, id=aid, task_id=TID, kind="app_commit", status="pending",
                                             created=self.wall(), reviewed=fields["readback_sha256"]))
            T.inbox.transition(item, "approved", self.wall(), "cli")
        self.ctl.privileged("arm", dict(aid=aid, sha=A.digest(f), reviewed=fields["readback_sha256"],
                                        expiry=self.wall()+A.ARM_TTL_S))
        return f


class Flags(ActBase):
    def test_flags_absent_every_act_tool_refused_reads_still_work(self):
        self.snap()
        self.act_on = False                 # live.act absent (app.enabled still on)
        for name, args in (("app_click", {"ref": self.ref("새로운 메모")}), ("app_type", {"ref": self.ref(""), "text": "x"}),
                           ("app_select", {"ref": self.ref("폴더"), "option": "a"}), ("app_key", {"name": "Tab"}),
                           ("request_approval", {"ref": self.ref("보내기"), "summary": "s"})):
            with self.subTest(tool=name):
                r = self.ctl.call(name, args)
                self.assertTrue(r["error"])
                self.assertTrue(r["text"].startswith("REFUSED act_disabled"), r["text"])
        self.assertEqual(self.acts, [])
        self.assertFalse(self.snap().get("error"))                      # reading is A1 and stays available
        self.on = False                                                 # app.enabled gone: act refused too
        self.act_on = True
        r = self.call("app_click", ref="e1")
        self.assertTrue(r["error"] and "disabled" in r["text"], r["text"])
        self.assertEqual(self.acts, [])

    def test_real_default_needs_both_flags(self):
        with tempfile.TemporaryDirectory() as d:
            app, act = Path(d) / "app.enabled", Path(d) / "live.act"
            with mock.patch.object(A, "APP_FLAG", app), mock.patch.object(A, "LIVE_ACT_FLAG", act):
                c = A.Controller(TID, ["com.apple.Notes"], lambda r: None, allow=self.allow, sys_state=self.sys)
                self.assertFalse(c.act_enabled())
                app.touch()
                self.assertFalse(c.act_enabled())
                act.touch()
                self.assertTrue(c.act_enabled())
                self.assertEqual(T.LIVE_ACT_FLAG.name, "live.act")

    def test_no_snapshot_first_and_read_only_app(self):
        self.assertIn("REFUSED no_snapshot", self.call("app_click", ref="e1")["text"])
        self.ctl.apps.append("com.apple.finder")
        self.sys.pids["com.apple.finder"] = 103
        self.sys.starts[103] = 1000.0
        self.sys.front = "com.apple.finder"
        self.ctl.snap = lambda pid: {"nodes": [node([0], "AXWindow", "Desktop", a=()), node([0, 0], "AXButton", "x", w="Desktop")],
                                     "windows": 1, "complete": True}
        self.snap("Finder")
        self.assertIn("REFUSED read_only", self.call("app_click", ref="e1")["text"])
        self.assertEqual(self.acts, [])


class Checks(ActBase):
    def test_every_runtime_check_before_touching_ax(self):
        self.snap()
        ref = self.ref("새로운 메모")
        cases = [
            (lambda: setattr(self.sys, "lock", True), "locked"),
            (lambda: setattr(self.sys, "secure", True), "secure_input"),
            (lambda: setattr(self.sys, "bubble", False), "indicator_off"),
            (lambda: setattr(self.sys, "ax", False), "no_permission"),
            (lambda: setattr(self.sys, "front", "com.apple.iCal"), "not_front"),
            (lambda: setattr(self.sys, "front_pid", lambda: 999), "not_front"),
            (lambda: setattr(self.sys, "sig", False), "signature"),
            (lambda: self.sys.pids.pop("com.apple.notes"), "not_running"),
            (lambda: self.sys.pids.update({"com.apple.notes": 555}), "pid_changed"),       # another pid
            (lambda: self.sys.starts.update({101: 2000.0}), "pid_changed"),                # same pid, new generation
            (lambda: setattr(self.sys, "window_titles", lambda pid: [["KB국민은행 kbstar.com", ""]]), "blocked_title"),
            (lambda: setattr(self.sys, "window_titles", lambda pid: [["x", "file://" + str(Path.home()) + "/.ssh/"]]), "blocked_folder"),
        ]
        for mutate, why in cases:
            with self.subTest(why=why):
                self.tmp.cleanup()
                self.setUp()
                self.snap()
                mutate()
                r = self.call("app_click", ref=ref)
                self.assertTrue(r["text"].startswith(f"REFUSED {why}"), r["text"])
                self.assertEqual(self.acts, [])
                self.assertEqual(self.audit[-1]["reason"], why)

    def test_non_unique_fingerprint_refused(self):
        self.snap()
        twins = [k for k, v in self.ctl.refs.items() if v["n"] == "같은이름"]
        self.assertEqual(len(twins), 2)
        for k in twins:
            self.assertTrue(self.ctl.refs[k]["amb"])
            self.assertIn("REFUSED ambiguous", self.call("app_click", ref=k)["text"])
        unlabeled = next(k for k, v in self.ctl.refs.items() if v["p"] == [0, 8])
        self.assertIn("REFUSED ambiguous", self.call("app_click", ref=unlabeled)["text"])
        self.assertEqual(self.acts, [])
        # same label, different parent (another row): unique
        nodes = NODES + [node([0, 10], "AXRow", "행", a=()), node([0, 10, 0], "AXButton", "같은이름", pc="AXRow|행||", rw="AXRow#10|행|")]
        self.ctl.snap = lambda pid: {"nodes": nodes, "windows": 2, "complete": True}
        self.snap()
        k = next(k for k, v in self.ctl.refs.items() if v["p"] == [0, 10, 0])
        self.assertFalse(self.ctl.refs[k]["amb"])
        self.assertIn("REFUSED bad_ref", self.call("app_click", ref="e999")["text"])
        self.assertIn("REFUSED bad_ref", self.call("app_click", ref="../x")["text"])

    def test_keys_and_done(self):
        """app_ctl.py:1156, app_ctl.py:1158, app_ctl.py:852, axnative.py:439, axnative.py:427 — no unchecked focus/key fallback."""
        self.snap()
        for key in (*A.KEYS, "Cmd+Q"):
            self.assertIn("bad_key", self.call("app_key", name=key)["text"])
        self.call("done")
        for name in (*A.ACT_TOOLS, "app_snapshot", "app_open"):
            self.assertTrue(self.call(name, name="Return", app="Notes")["stopped"])
        self.assertFalse(self.acts or self.opened)

    def test_window_identity(self):
        """axnative.py:282, axnative.py:306, app_ctl.py:978 — replacement and background windows."""
        for change in ("identity", "focus"):
            self.snap()
            ref = self.ref("새로운 메모")
            if change == "identity":
                self.live["tree"] = FakeTree()
            else:
                self.live["tree"].front = False
            self.assertTrue(self.call("app_click", ref=ref)["error"])
        self.assertFalse(self.acts)

    def test_incomplete_and_duplicates(self):
        """app_ctl.py:948 — partial snapshots or new duplicates are never actionable."""
        self.live["complete"] = False
        self.snap()
        self.assertFalse(self.ctl.refs)
        self.live["complete"] = True
        self.snap()
        self.live["nodes"].append(dict(NODES[1], p=[0, 20]))
        self.assertTrue(self.call("app_click", ref=self.ref("새로운 메모"))["error"])
        self.assertFalse(self.acts)

    def test_row_semantics(self):
        """axnative.py:275 — unlabelled rows, nested cells and long, identical prefixes."""
        self.assertEqual(AX._row_ctx("", "AXRow", "", "", ""), "?")
        a, b = [AX._row_ctx("", "AXRow", "a"*100 + suffix, "", "") for suffix in ("a", "b")]
        self.assertNotEqual(a, b)
        self.assertEqual(AX._row_ctx(a, "AXCell", "", "", ""), a)
        self.live["nodes"][1]["rw"] = "?"
        self.snap()
        self.assertIn("ambiguous", self.call("app_click", ref=self.ref("새로운 메모"))["text"])

    def test_external_roles(self):
        """app_ctl.py:1045, app_ctl.py:1089 — only known local controls with no URL or attachment."""
        for change in (dict(r="AXLink"), dict(url=True), dict(d="Attachment"), dict(t="openURL"), dict(n="open other")):
            self.live["nodes"][1] = dict(NODES[1], **change)
            self.snap()
            self.assertTrue(self.call("app_click", ref="e2")["error"])
            self.assertTrue(self.call("request_approval", ref="e2")["error"])
        self.assertFalse(self.acts)

    def test_semantics(self):
        """app_ctl.py:1049, app_ctl.py:91, app_ctl.py:92, app_ctl.py:93, app_ctl.py:1054 — normalized risk."""
        import unicodedata
        for word in "삭제 휴지통 지우기 제거 버리기 trash erase discard clear move_to 수락 거절 미정 회신 응답 accept decline maybe tentative reply respond".split():
            label = unicodedata.normalize("NFD", word.replace("_", " "))
            for k in ("n", "d", "t"):
                self.live["nodes"][1] = dict(NODES[1], **{k: label})
                self.snap()
                self.assertTrue(self.call("app_click", ref="e2")["error"])
                if k != "n":
                    self.assertIn("approval_needed", self.audit[-1]["reason"])
            self.ctl.calls = 0
        self.live["nodes"][0]["sr"] = "AXDialog"
        self.live["nodes"][1] = dict(NODES[1], d="확인")
        self.snap()
        self.assertIn("approval_needed", self.call("app_click", ref="e2")["text"])

    def test_calendar(self):
        """app_ctl.py:1056, app_ctl.py:1058, steer.py:145 — nested invitees, named additions and unknown edits."""
        self.assertTrue(S.widening("민수도 참석자로 추가해", {}))
        self.sys.front = "com.apple.iCal"
        self.live["nodes"] = [NODES[0], node([0, 0], "AXGroup", "참석자"), node([0, 0, 0], "AXGroup"),
                              node([0, 0, 0, 0], "AXButton", "오늘"), node([0, 1], "AXTextField", "제목")]
        self.snap("Calendar")
        for op, title, kw in (("app_click", "오늘", {}), ("app_type", "제목", {"text": "a@b.co"})):
            self.assertTrue(self.call("request_approval", ref=self.ref(title), operation=op, **kw)["error"])
            self.assertTrue(self.call(op, ref=self.ref(title), **kw)["error"])
        self.assertFalse(self.acts)

    def test_selection(self):
        """axnative.py:414, app_ctl.py:1132, axnative.py:409 — exact exposed item, its own risk and identity."""
        menu = node([0, 4, 0], "AXMenu")
        item = node([0, 4, 0, 0], "AXMenuItem", "굵게", d="삭제")
        self.live["nodes"].extend([menu, item, dict(item, p=[0, 4, 0, 1])])
        self.snap()
        ref = self.ref("폴더")
        self.assertTrue(self.call("request_approval", operation="app_select", ref=ref, option="굵게")["error"])
        self.live["nodes"].pop()
        self.snap()
        self.assertIn("approval_needed", self.call("app_select", ref=ref, option="굵게")["text"])
        p = self.approve(ref, "app_select", option="굵게")
        self.assertEqual((p["risk"], p["argument"]), ("irreversible", "굵게"))
        body = T._app_readback(p)
        for part in ("AXMenuItem", "폴더", "AXMenu", "굵게", "[0,4,0,0]", "app_select"):
            self.assertIn(part, body)
        self.assertNotIn("장보기", body)
        self.assertTrue(self.call("app_select", ref=ref, option="삭제")["error"])
        self.approve(ref, "app_select", option="굵게")
        self.assertFalse(self.call("app_select", ref=ref, option="굵게")["error"])
        self.assertEqual(self.acts, [([0, 4, 0, 0], None)])
        self.assertNotIn("굵게", json.dumps(self.audit, ensure_ascii=False))

    def test_exact_edit(self):
        """app_ctl.py:1061, app_ctl.py:1171, app_ctl.py:1107, axnative.py:352, app_ctl.py:1107-1130 (shared edits) — bind replacement, even deletion."""
        self.snap()
        ref = self.ref("")
        self.assertTrue(self.call("app_type", ref=ref, text="")["error"])
        f = self.approve(ref, "app_type", text="우유")
        self.assertEqual((f["argument"], f["operation"], f["risk"]), ("우유", "app_type", "irreversible"))
        self.assertTrue(self.call("app_type", ref=ref, text="계란")["error"])
        self.assertTrue(self.call("app_type", ref=ref, text="우유")["error"])
        self.approve(ref, "app_type", text="우유")
        self.live["nodes"][2]["v"] = "other note"
        self.assertTrue(self.call("app_type", ref=ref, text="우유")["error"])
        self.assertFalse(self.acts)

    def test_cr_rewrite_refused_before_append_comparison(self):
        self.live["nodes"][2]["v"] = "장보기\n우유"
        self.snap()
        ref = self.ref("")
        for text in ("장보기\r우유빵", "장보기\r\n우유빵", "장보기\x00우유빵"):
            with self.subTest(text=repr(text)):
                for tool, args in (("request_approval", {"operation": "app_type"}), ("app_type", {})):
                    result = self.call(tool, ref=ref, text=text, **args)
                    self.assertIn("REFUSED text_too_long", result["text"])
                self.assertFalse(self.ctl.facts or self.ctl.armed or self.acts)
                self.assertTrue(self.call("request_approval", operation="app_type", ref=ref,
                                          text="장보기\n우유빵")["waiting"])
                p = self.ctl.facts
                self.assertIn('@6 삭제 "" → 추가 "빵"', T._app_fields(TID, p)["full_readback"])
                p["argument"] = text  # A stale helper submitted the raw argument anyway.
                with self.assertRaises(ValueError):
                    T._app_fields(TID, p)
                logs = []
                T.service_app_review(dict(id=TID), self.ctl.privileged, log=logs.append)
                self.assertEqual(logs, [f"task {TID} app review denied: invalid_review"])
                self.assertFalse(self.ctl.facts or self.ctl.armed or self.acts)

    def test_mismatch(self):
        """axnative.py:375 — distinguish empty from failed read, invalidate refs after a write."""
        self.assertFalse(AX.value_matches("", None))
        self.assertTrue(AX.value_matches("한\n글", "한\r\n글"))
        self.snap()
        ref = self.ref("")
        self.approve(ref, "app_type", text="우유")
        self.act_result = "mismatch"
        self.assertIn("ime_mismatch", self.call("app_type", ref=ref, text="우유")["text"])
        self.assertEqual(self.acts, [([0, 1], "우유")])
        consumed = [r for r in self.audit if r.get("approval_id")]
        self.assertEqual([(r["reason"], r["outcome"]) for r in consumed],
                         [("consumed_written_mismatch", "mismatch")])
        self.assertFalse(self.ctl.refs)
        self.assertTrue(self.call("app_click", ref="e2")["error"])
        self.assertNotIn("우유", json.dumps(self.audit, ensure_ascii=False))

    def test_state_binding(self):
        """app_ctl.py:1071, app_ctl.py:1199, app_ctl.py:1187 — selection, edits and navigation revoke a grant."""
        self.snap()
        ref = self.ref("보내기")
        self.live["nodes"][2].update(v="a" * 300 + "<test@example.invalid>", selected="1")
        self.snap()
        f = self.approve(ref)
        self.assertNotIn("<test@example.invalid>", T._app_readback(f))
        self.assertIn('"AXButton" "보내기" app_click', T._app_readback(f))
        self.live["nodes"][2]["selected"] = "0"
        self.assertTrue(self.call("app_click", ref=ref)["error"])
        self.snap()
        self.approve(ref)
        self.snap()
        self.assertTrue(self.call("app_click", ref=ref)["error"])
        self.approve(ref)
        self.assertFalse(self.call("app_click", ref="e2")["error"])
        self.assertIsNone(self.ctl.armed)

    def test_persistent_single_use(self):
        """app_ctl.py:612, app_ctl.py:598 — nonce is authenticated and used rows cannot replay."""
        self.snap()
        f = self.approve("e4")
        grant = self.ctl.armed.copy()
        self.assertFalse(self.call("app_click", ref="e4")["error"])
        self.assertEqual(T.inbox.snapshot(self.store)[grant["aid"]]["status"], "used")
        with self.assertRaises(A.Refusal):
            A.consume_grant(self.store, wall=self.wall, **grant)
        self.snap()
        g = self.approve("e4")
        self.assertNotEqual(f["nonce"], g["nonce"])
        self.assertNotEqual(A.digest(f), A.digest(dict(f, nonce=g["nonce"])))
        self.assertEqual(len(self.acts), 1)

    def test_diff_context_and_size(self):
        old = "가"*100 + "삭제분" + "나"*100
        self.live["nodes"][2]["v"] = old
        self.snap()
        new = old.replace("삭제분", 'X"\\\n\u202e')
        f = self.approve(self.ref(""), "app_type", text=new)
        body = T._app_readback(dict(f, window="제"*100 + "끝", summary="untrusted"))
        self.assertIn('삭제 "삭제분" → 추가 "X\\"\\\\\\n\\u202e"', body)
        for ch in "가나제":
            self.assertIn('"' + ch*80 + '"', body)
        self.assertNotIn("끝", body)
        self.assertNotIn("untrusted", body)
        f["state"][2][5] = "A" + "가"*100 + "숨김" + "나"*100 + "B"
        body = T._app_readback(dict(f, argument="C" + f["state"][2][5][1:-1] + "D"))
        self.assertNotIn("숨김", body)
        self.assertIn('삭제 "A" → 추가 "C"', body)
        self.assertIn('삭제 "B" → 추가 "D"', body)
        f["state"][2][5] = "가"*100
        body = T._app_readback(dict(f, argument="가"*100+"🚀"*670))
        self.assertIn("🚀"*670, body)
        self.assertLess(body.count("가"), 80)
        f["state"][2][5] = "🚀"*751
        with self.assertRaises(T.AppReviewTooLong):
            T._app_fields(TID, dict(f, argument=""))

    def test_unlabeled_fields_and_nfd_append(self):
        import unicodedata
        old = unicodedata.normalize("NFD", "장보기")
        for role, label, value in (("AXTextArea", "본문", old), ("AXTextField", "입력란", "")):
            self.live["nodes"][2].update(r=role, d="", v=value)
            self.assertIn(label, self.snap()["text"])
            ref = self.ref("")
            new = ("장보기" if value else "") + "우유"
            f = self.approve(ref, "app_type", text=new)
            self.assertEqual(f["risk"], "commit")
            self.assertEqual(f["state"][2][5], value)
            body = T._app_readback(f)
            self.assertIn(f'"{role}" "{label}" app_type', body)
            self.assertIn(f'@{len(new)-2} 삭제 "" → 추가 "우유"', body)
            self.assertNotIn("장보기", body)
            self.assertNotIn(old, body)
            self.assertFalse(self.call("app_type", ref=ref, text=new)["error"])
        self.assertEqual(T._app_diff("장보기", old + "우유"), [(3, 3, '""', '"우유"')])

    def test_fallback_unique_per_window_and_role(self):
        for role, label, sr in (("AXTextArea", "본문", ""), ("AXTextField", "입력란", "AXSearchField")):
            with self.subTest(role=role):
                other = "AXTextArea" if role == "AXTextField" else "AXTextField"
                sibling = node([0, 1, 0], role, d="제목", pc="AXGroup|다른 그룹", v="other")
                self.live["nodes"] = [NODES[0], node([0, 0], role, sr=sr, v="a"),
                                      node([0, 1], "AXGroup", "다른 그룹"), sibling,
                                      node([0, 2], other), node([1], "AXWindow", WIN),
                                      node([1, 0], role, pc="AXWindow|메모||")]
                self.sys.window_titles = lambda pid: [[WIN, ""], [WIN, ""]]
                self.snap()
                self.assertTrue(self.call("request_approval", operation="app_type", ref="e2", text="ab")["waiting"])
                p = self.ctl.facts
                shown = role + ("/" + sr if sr else "")
                self.assertIn(f'"{shown}" "{label}" app_type', T._app_fields(TID, p)["full_readback"])
                p["state"][3][3] = " "
                with self.assertRaises(ValueError):
                    T._app_fields(TID, p)
                sibling["d"] = " "
                self.snap()
                for ref in ("e2", "e4"):
                    self.assertTrue(self.ctl.refs[ref]["amb"])
                    self.assertIn("ambiguous", self.call("request_approval", operation="app_type",
                                                         ref=ref, text="ab")["text"])
                self.assertFalse(self.ctl.facts or self.acts)

    def test_unlabeled_targets_refused_on_both_sides(self):
        self.live["nodes"][0]["sr"] = "AXDialog"
        for role, op, args in (("AXButton", "app_click", {}), ("AXSearchField", "app_type", {"text": "x"})):
            target = self.live["nodes"][1]
            target.update(r=role, n="완료", t="")
            self.snap()
            self.assertTrue(self.call("request_approval", operation=op, ref="e2", **args)["waiting"])
            f = self.ctl.facts
            f["state"][1][2] = " "
            with self.assertRaises(ValueError):
                T._app_fields(TID, f)
            target.update(n=" ")
            self.snap()
            self.assertIn("ambiguous", self.call("request_approval", operation=op, ref="e2", **args)["text"])
            self.assertFalse(self.ctl.facts or self.acts)

    def test_invalid_review_denied_immediately(self):
        for error in (ValueError, KeyError, TypeError):
            self.snap()
            self.assertTrue(self.call("request_approval", operation="app_type", ref=self.ref(""),
                                      text="private input")["waiting"])
            p = self.ctl.facts
            if error is ValueError:
                p.pop("snapshot")
            elif error is KeyError:
                p["state"].pop(0)  # missing window ancestor
            else:
                p["state"][0][0] = [[]]  # unhashable node path
            with self.assertRaises(error):
                T._app_fields(TID, p)
            rpc = mock.Mock(wraps=self.ctl.privileged)
            logs = []
            T.service_app_review(dict(id=TID, apps=["com.apple.Notes"]), rpc, log=logs.append)
            self.assertEqual(logs, [f"task {TID} app review denied: invalid_review"])
            self.assertEqual(rpc.call_args_list, [mock.call("review", {}),
                             mock.call("deny", {"sha": A.digest(p), "reason": "invalid_review"})])
            self.assertFalse(self.ctl.facts or self.ctl.armed)
            self.assertIn("invalid_review", self.call("approval_status")["text"])
            self.assertNotIn("private input", str(self.audit))
            self.assertFalse((self.store / "inbox.json").exists())

    def test_dialog_cannot_precede_or_imitate_action(self):
        probe = '문서 "초안” 앱 동작 "Notes" 창 "메모" 경로 [0,1,1] "AXButton" "취소" app_click" 저장?'
        self.live["nodes"] = [NODES[0], node([0, 1], "AXSheet"), node([0, 1, 0], "AXStaticText", v=probe),
                              node([0, 1, 1], "AXButton", "삭제")]
        self.snap()
        p = self.approve(self.ref("삭제"))
        body = T._app_fields(TID, p)["full_readback"]
        header, dialog = body.splitlines()
        self.assertEqual(header, '앱 동작 "Notes" 창 "메모" 경로 [0,1,1] "AXSheet" "" › '
                                 '"AXButton" "삭제" app_click (되돌릴 수 없음)')
        self.assertIn(r'\"초안\u201d 앱 동작 \"Notes\" 창 \"메모\" 경로 \u005b0,1,1\u005d', dialog)
        self.assertEqual(json.loads(dialog.removeprefix("[대화상자] ")), [probe])
        marks = '“”″＂[대화상자]\u2028"\\'
        escaped = r'"\u201c\u201d\u2033\uff02\u005b대화상자\u005d\u2028\"\\"'
        p["state"][2][5] = marks
        header, dialog = T._app_readback(dict(p, window=marks)).splitlines()
        self.assertIn(escaped, header)
        self.assertEqual(dialog, f"[대화상자] [{escaped}]")
        self.assertEqual(T._app_diff("", marks), [(0, 0, '""', escaped)])

    def test_title_only_dialog(self):
        self.sys.window_titles = lambda pid: [[WIN, ""], [NODES[11]["n"], ""]]
        self.live["nodes"] = NODES[11:14]
        self.snap()
        p = self.approve("e2")
        header, dialog = T._app_readback(p).splitlines()
        self.assertIn('경로 [1,0] "AXButton" "확인" app_click', header)
        self.assertEqual(dialog, '[대화상자] ["저장하시겠습니까?"]')
        p["state"][0][2:4] = [" ", "설명만 있는 질문"]
        self.assertEqual(T._app_readback(p).splitlines()[1], '[대화상자] ["설명만 있는 질문"]')

    def test_deep_sheet_question_and_size(self):
        question = '문서 "초안"\n저장?\u202e'
        self.live["nodes"] = [NODES[0], node([0, 0], "AXStaticText", v="private sidebar"),
                              node([0, 1], "AXSheet"), node([0, 1, 0], "AXStaticText", v=question),
                              node([0, 1, 1], "AXStaticText", "두 번째 줄")]
        path = [0, 1, 2]
        for _ in range(4):
            self.live["nodes"].append(node(path, "AXGroup"))
            path.append(0)
        self.live["nodes"].append(node(path, "AXButton", "취소"))
        self.snap()
        ref = self.ref("취소")
        f = self.approve(ref)
        self.assertEqual(f["risk"], "commit")
        fields = T._app_fields(TID, f)
        body = fields["full_readback"]
        self.assertEqual(body.splitlines()[1], r'[대화상자] ["문서 \"초안\"\n저장?\u202e","두 번째 줄"]')
        self.assertNotIn("private sidebar", body)
        msg = T.approval_text(dict(fields, kind="app_commit", id=TID+"-a1", code="123456"))
        self.assertIn(body, msg)
        T.callreq.applescript("+12025550123", msg)  # Validate only. The sender rejects ASCII line breaks.
        with mock.patch.object(T, "DRYRUN_FLAG", self.store), mock.patch.object(T, "DRYRUN_LOG", self.store/"dry"):
            T.send_text(msg)
            self.assertNotIn("초안", T.DRYRUN_LOG.read_text())
        room = T.SMS_MAX - len(msg.encode("utf-16-le"))//2
        extra = "🚀"*(room//2) + "x"*(room%2)
        f["state"][3][5] += extra
        self.assertIn(extra, T._app_fields(TID, f)["full_readback"])
        self.live["nodes"][3]["v"] += extra + "x"
        self.snap()
        self.assertTrue(self.call("request_approval", ref=ref)["waiting"])
        logs = []
        T.service_app_review(dict(id=TID, apps=["com.apple.Notes"]), self.ctl.privileged, log=logs.append)
        self.assertEqual(logs, [f"task {TID} app review denied: review_too_long"])
        self.assertIn("review_too_long", self.call("approval_status")["text"])
        self.assertFalse(self.ctl.armed or self.ctl.facts)

    def test_dialog_window_edit(self):
        self.live["nodes"][0]["sr"] = "AXDialog"
        self.live["nodes"].append(node([0, 10], "AXStaticText", v="이름을 변경할까요?"))
        self.snap()
        f = self.approve(self.ref(""), "app_type", text="장보기 목록")
        body = T._app_readback(f)
        header, dialog = body.splitlines()
        self.assertIn('추가 " 목록"', header)
        self.assertEqual(dialog, '[대화상자] ["메모","이름을 변경할까요?"]')

    def test_review_denial_logs_only_fixed_reason(self):
        rec = dict(id=TID, apps=["com.apple.Notes"])
        for status, reason in (("denied", "not_approved"), ("approved", "approval_mismatch")):
            self.snap()
            self.assertTrue(self.call("request_approval", operation="app_type", ref=self.ref(""),
                                      text="private input")["waiting"])
            row = dict(task_id=TID, kind="app_commit", facts_sha=A.digest(self.ctl.facts), status=status)
            logs = []
            with (mock.patch.object(T, "load_approvals", return_value=[row]),
                  mock.patch.object(T.time, "time", self.wall)):
                T.service_app_review(rec, self.ctl.privileged, log=logs.append)
            self.assertEqual(logs, [f"task {TID} app review denied: {reason}"])
            self.assertFalse(self.ctl.armed or self.ctl.facts)

    def test_oversize_review_denied(self):
        self.snap()
        self.assertTrue(self.call("request_approval", operation="app_type", ref=self.ref(""),
                                  text="🚀"*751)["waiting"])
        rec = dict(id=TID, apps=["com.apple.Notes"])
        logs = []
        T.service_app_review(rec, self.ctl.privileged, log=logs.append)
        self.assertEqual(logs, [f"task {TID} app review denied: review_too_long"])
        self.assertIn("review_too_long", self.call("approval_status")["text"])
        self.assertFalse(self.ctl.armed or self.ctl.facts)
        self.assertFalse((self.store / "inbox.json").exists())

    def test_exact_utf16_envelope(self):
        self.live["nodes"][2]["v"] = ""
        self.snap()
        f = self.approve(self.ref(""), "app_type", text="🚀")
        def message():
            fields = T._app_fields(TID, f)
            return T.approval_text(dict(fields, kind="app_commit", id=TID+"-a1", code="123456"))
        f["argument"] += "a" * (T.SMS_MAX - len(message().encode("utf-16-le"))//2)
        self.assertEqual(len(message().encode("utf-16-le"))//2, T.SMS_MAX)
        self.assertIn(f["argument"], message())
        f["argument"] += "a"
        with self.assertRaises(T.AppReviewTooLong):
            message()

    def test_changed_readback_after_arm(self):
        self.snap()
        self.approve("e4")
        with T.inbox.transaction(self.store) as rows:
            row = rows[self.ctl.armed["aid"]]
            row["full_readback"] = "changed"
            row["reviewed"] = row["readback_sha256"] = A.review_digest(row["facts_sha"], "changed", False)
        self.assertIn("approval_record", self.call("app_click", ref="e4")["text"])
        self.assertFalse(self.acts)

    def test_native_refusal_and_readback(self):
        """axnative.py:282, axnative.py:375, axnative.py:439 — exercise the final writer with fake CF and AX."""
        from contextlib import nullcontext
        tree = object.__new__(AX.FocusedTree)
        tree.app, tree.window, tree.elements = "app", "win", {(0, 1): "field"}
        tree.own = mock.Mock()
        attrs = {"AXWindow": "other", "AXFocusedWindow": "win"}
        tree.own.attr.side_effect = lambda _, key: attrs.get(key)
        def settable(el, attr, result):
            result._obj.value = True
            return 0
        with mock.patch.object(AX, "_AX") as native, mock.patch.object(AX, "_CF") as cf, \
                mock.patch.object(AX, "_cfstr", side_effect=lambda s: s):
            cf.CFEqual.side_effect = lambda a, b: a == b
            native.AXUIElementIsAttributeSettable.side_effect = settable
            native.AXUIElementSetAttributeValue.return_value = 0
            with self.assertRaises(AX.AXUnavailable):
                AX.mutate(tree, [0, 1], "", nullcontext)
            native.AXUIElementSetAttributeValue.assert_not_called()
            attrs["AXWindow"] = "win"
            self.assertEqual(AX.mutate(tree, [0, 1], "", nullcontext), "mismatch")
            native.AXUIElementSetAttributeValue.assert_called_once()
            native.AXUIElementPerformAction.assert_not_called()

            # Exercise both exits from the real setter inside the grant boundary.
            self.ctl.act = lambda _, *args: AX.mutate(tree, *args)
            for status, reason in ((1, "consumed_no_action"), (0, "consumed_written_mismatch")):
                native.AXUIElementSetAttributeValue.return_value = status
                self.snap()
                ref = self.ref("")
                self.approve(ref, "app_type", text="우유")
                grant = self.ctl.armed
                self.assertTrue(self.call("app_type", ref=ref, text="우유")["error"])
                self.assertEqual(bool(grant.get("written")), status == 0)
                self.assertEqual([r["reason"] for r in self.audit if r.get("approval_id") == grant["aid"]], [reason])

    def test_generation_and_expiry(self):
        """app_ctl.py:1215, app_ctl.py:1217 — no new TTL or reused process on delayed execution."""
        self.snap()
        self.approve("e4")
        until = self.ctl.armed["expiry"]
        self.wall.t = until
        self.raw_idle += A.ARM_TTL_S
        self.assertTrue(self.call("app_click", ref="e4")["error"])
        self.approve("e4")
        self.sys.starts[101] += 1
        self.assertTrue(self.call("app_click", ref="e4")["error"])
        self.assertFalse(self.acts)

    def test_peer_separation(self):
        """app_ctl.py:1523, app_ctl.py:1519 — real RPC dispatch rejects descendants and resets generations."""
        self.ctl.act0_path.write_text(str(self.wall()))
        rec = dict(profile="app", status="running", started=1, pid=4, apps=["com.apple.Notes"])
        h = A.Helper(make_ctl=lambda *_: self.ctl, enabled=lambda: True, load=lambda _: rec,
                     descends=lambda p, r: p == 6, brain_peer=lambda p: p == 2)
        def rpc(tool, peer=6, **args):
            return h.handle(dict(task=TID, tool=tool, args=args), peer)
        rpc("app_snapshot", app="Notes")
        self.assertTrue(rpc("request_approval", ref="e4")["waiting"])
        for op in ("arm", "review", "consume", "deny"):
            self.assertTrue(rpc(op)["error"])
            self.assertNotIn(op, A.TOOL_NAMES)
        self.assertIn("proposal", rpc("review", 2))
        h.make_ctl = lambda *_: mock.Mock(call=lambda *_: {"text": "fresh"})
        rec["started"] += 1
        self.assertEqual(rpc("app_list")["text"], "fresh")
        self.assertIsNot(h.ctls[TID], self.ctl)

    def test_last_boundary(self):
        """app_ctl.py:998, app_ctl.py:824, app_ctl.py:1096, app_ctl.py:1104, app_ctl.py:821 — takeover before write or consume."""
        for mutate in (lambda: setattr(self.sys, "lock", True), lambda: setattr(self, "act_on", False),
                       lambda: setattr(self.ctl, "alive", lambda: False),
                       lambda: A.write_marker(A.act_marker(TID, "stop", self.store)),
                       lambda: setattr(self, "raw_idle", 0.01)):
            self.tmp.cleanup()
            self.setUp()
            self.snap()
            self.approve("e4")
            self.before_write = mutate
            self.assertTrue(self.call("app_click", ref="e4")["error"])
            self.assertFalse(self.acts)
            self.assertEqual(T.inbox.snapshot(self.store)[TID+"-a1"]["status"], "approved")

    def test_final_recheck_and_consumed_failure(self):
        self.snap()
        self.approve("e4")
        with mock.patch.object(self.ctl, "_last_check", side_effect=A.Refusal("locked")):
            self.assertIn("locked", self.call("app_click", ref="e4")["text"])
        self.assertEqual(T.inbox.snapshot(self.store)[TID+"-a1"]["status"], "approved")
        self.snap()
        self.approve("e4")
        path = self.store / f"{TID}.app.jsonl"
        self.ctl.audit = lambda r: A.write_audit(path, r)
        consume = A.consume_grant
        def stop_during_consume(*args, **kwargs):
            consume(*args, **kwargs)
            A.write_marker(A.act_marker(TID, "stop", self.store))
        with mock.patch.object(A, "consume_grant", stop_during_consume):
            self.assertTrue(self.call("app_click", ref="e4")["stopped"])
        self.assertFalse(self.acts)
        self.assertEqual(T.inbox.snapshot(self.store)[TID+"-a2"]["status"], "used")
        audit = json.loads(path.read_text())
        self.assertEqual((audit["approval_id"], audit["reason"]), (TID+"-a2", "consumed_no_action"))

    def test_native_failure_after_consume(self):
        self.snap()
        self.approve("e4")
        def fail(tree, path, text, boundary):
            with boundary():
                raise OSError("private text")
        self.ctl.act = fail
        self.assertTrue(self.call("app_click", ref="e4")["error"])
        self.assertTrue(any(r.get("reason") == "consumed_no_action" for r in self.audit))
        self.assertNotIn("private text", str(self.audit))

    def test_input_during_grant_write(self):
        self.snap()
        self.approve("e4")
        consume = A.consume_grant
        def input_during_consume(*args, **kwargs):
            consume(*args, **kwargs)
            self.raw_idle = 0.01
        with mock.patch.object(A, "consume_grant", input_during_consume):
            self.assertTrue(self.call("app_click", ref="e4")["paused"])
        self.assertFalse(self.acts)
        self.assertEqual(self.audit[-1]["reason"], "consumed_no_action")

    def test_open_handover(self):
        """app_ctl.py:821, app_ctl.py:876 — losing focus or a stop mid-signature blocks activation."""
        self.snap()
        self.sys.front = "com.apple.iCal"
        self.assertTrue(self.call("app_click", ref="e2")["error"])
        self.assertTrue(self.call("app_open", app="Notes")["paused"])
        self.assertTrue(self.call("app_snapshot", app="Notes")["paused"])
        A.clear_marker(A.act_marker(TID, "pause", self.store))
        self.sys.front = "com.apple.Notes"
        def sign(*args):
            A.write_marker(A.act_marker(TID, "stop", self.store))
            return True
        self.sys.signer_ok = sign
        self.assertTrue(self.call("app_open", app="Notes")["stopped"])
        self.assertFalse(self.opened)

    def test_deadline_and_modes(self):
        """app_ctl.py:1013, app_ctl.py:874 — deadline starts before first wait, effective modes."""
        self.assertIn("모드 act", self.call("app_list")["text"])
        self.snap()
        self.call("request_approval", ref="e4")
        self.wall.t += A.ACT_TIME_CAP_S
        self.assertIn("time_cap", self.call("approval_status")["text"])
        self.act_on = False
        self.assertNotIn("모드 act", self.call("app_list")["text"])

    def test_budgets(self):
        self.snap()
        ref = self.ref("새로운 메모")
        self.ctl.steps = A.ACT_MAX_STEPS
        self.assertIn("REFUSED steps", self.call("app_click", ref=ref)["text"])
        self.ctl.steps = 0
        self.assertFalse(self.call("app_click", ref=ref)["error"])
        self.assertEqual((self.store / f"{TID}.app.steps").read_text(), "1")
        self.assertEqual(oct((self.store / f"{TID}.app.act0").stat().st_mode & 0o777), "0o600")
        self.wall.t += A.ACT_TIME_CAP_S + 1
        self.assertIn("REFUSED time_cap", self.call("app_click", ref=ref)["text"])
        self.assertEqual(len(self.acts), 1)

    def test_exception_in_ax_never_leaks(self):
        self.snap()

        def boom(*a):
            raise RuntimeError("secret screen text")
        self.ctl.act = boom
        r = self.call("app_click", ref=self.ref("새로운 메모"))
        self.assertEqual(r["text"], "REFUSED error: " + A.REFUSE["error"])


class Pause(ActBase):
    def test_watcher_failure_stops_and_redacts(self):
        self.snap()
        logs = []
        A.watch_activity(TID, self.store, self.wall(), lambda: True,
                         idle=mock.Mock(side_effect=OSError("private text")), wall=self.wall, log=logs.append)
        self.assertIn(TID, str(logs))
        self.assertNotIn("private text", str(logs))
        self.assertTrue(self.call("app_click", ref="e2")["stopped"])
        self.assertFalse(self.acts)
        abort = mock.Mock()
        with mock.patch.object(A, "write_marker", side_effect=PermissionError("private text")):
            A.watch_activity(TID, self.store, self.wall(), mock.Mock(side_effect=OSError()),
                             log=logs.append, abort=abort)
        abort.assert_called_once()
        self.assertNotIn("private text", str(logs))

    def test_activity_timeline(self):
        """app_ctl.py:1086, app_ctl.py:530, app_ctl.py:515, test_app_act.py:313 — detect during waits within 150ms."""
        self.snap()
        start = self.wall()
        for phase in ("thinking", "approval", "traversal"):
            with self.subTest(phase=phase):
                self.snap()
                if phase == "approval":
                    self.call("request_approval", ref="e4")
                event = self.wall() + .10
                pause = A.act_marker(TID, "pause", self.store)
                def sleep(dt):
                    self.wall.t += dt
                def monitor():
                    A.watch_activity(TID, self.store, start, lambda: not pause.exists() and self.wall() < event+1,
                                     lambda: 60 if self.wall() < event else self.wall()-event, self.wall, sleep)
                    self.assertTrue(pause.exists())
                    self.assertLessEqual(self.wall()-event, .15)
                if phase == "traversal":
                    self.before_write = monitor
                    self.call("app_click", ref="e2")
                else:
                    monitor()
                sleep(5)
                self.raw_idle = self.wall()-event
                self.assertTrue(self.call("app_open", app="Notes")["paused"])
                A.clear_marker(pause)
                A.resume_path(TID, self.store).write_text(str(self.wall()))
        self.assertFalse(self.acts or self.opened)

    def test_idle_history_and_resume(self):
        """app_ctl.py:1618, app_ctl.py:1086 — missed polling, HUD click settles, later input relatches."""
        self.snap()
        self.wall.t += 10
        self.raw_idle = 6
        self.assertTrue(self.call("app_click", ref="e2")["paused"])
        pause = A.act_marker(TID, "pause", self.store)
        A.resume_path(TID, self.store).write_text(str(self.wall()))
        A.clear_marker(pause)
        self.raw_idle = .12
        self.assertTrue(self.call("app_open", app="Notes")["paused"])
        self.assertFalse(pause.exists())
        self.wall.t += 3
        self.raw_idle += 3
        self.snap()
        self.wall.t += .1
        self.raw_idle = .01
        self.assertTrue(self.call("app_click", ref="e2")["paused"])
        self.assertTrue(pause.exists())

    def test_marker_fail_closed(self):
        """app_ctl.py:547 — fix modes and fail closed on inaccessible markers and hardlinks."""
        import os
        p = A.act_marker(TID, "stop", self.store)
        p.touch(mode=0o644)
        p.chmod(0o644)
        A.write_marker(p)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        os.link(p, self.store/"alias")
        with self.assertRaises(PermissionError):
            A.write_marker(p)
        with mock.patch.object(Path, "lstat", side_effect=PermissionError):
            self.assertTrue(A.marker_present(p))

    def test_remote_waits_while_paused_and_returns_on_stop_or_cap(self):
        answers = []
        clock = FakeClock(0.0)
        sleeps = []

        class R(A.Remote):
            def _raw(s2, name, args):
                return answers.pop(0) if answers else {"text": "OK", "error": False}
        r = R(TID, Path("/nonexistent"), sleep=lambda s: (sleeps.append(s), setattr(clock, "t", clock.t + s)), now=clock)
        answers[:] = [{"text": "PAUSED", "error": True, "paused": True}] * 3
        self.assertEqual(r.call("app_click", {"ref": "e1"}), {"text": "OK", "error": False})
        self.assertEqual(sleeps, [A.PAUSE_POLL_S] * 3)
        answers[:] = [{"text": "STOPPED", "error": True, "stopped": True}]
        self.assertEqual(r.call("app_click", {"ref": "e1"})["text"], "STOPPED")
        self.assertEqual(len(sleeps), 3)                                   # a stop is not waited on
        answers[:] = [{"text": "PAUSED", "error": True, "paused": True}] * 100000
        r2 = R(TID, Path("/nonexistent"), sleep=lambda s: setattr(clock, "t", clock.t + s), now=clock)
        res = r2.call("app_click", {"ref": "e1"})
        self.assertEqual(res["text"], "PAUSED")                            # gave up at the time cap
        self.assertLessEqual(100000 - len(answers), A.ACT_TIME_CAP_S / A.PAUSE_POLL_S + 2)


class Markers(unittest.TestCase):
    def test_marker_helpers(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            store = Path(d)
            with self.assertRaises(ValueError):
                A.act_marker(TID, "resume", store)
            with self.assertRaises(ValueError):
                A.act_marker("../x", "pause", store)
            p = A.act_marker(TID, "pause", store)
            A.write_marker(p, "x")
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")
            A.write_act_status(TID, "Notes: 클릭", store)
            st = A.act_state(TID, store)
            self.assertEqual((st["acting"], st["paused"], st["stopped"], st["step"]), (True, True, False, "Notes: 클릭"))
            A.write_act_status(TID, "x\x00y" + "z" * 100, store)
            st = A.act_state(TID, store)["step"]
            self.assertTrue(len(st) <= 60 and "\x00" not in st and st.startswith("xy"))
            A.clear_act_files(TID, store)
            self.assertEqual(sorted(x.name for x in store.iterdir()), [])
            self.assertEqual(A.act_state(TID, store), {"acting": False, "paused": False, "stopped": False, "step": ""})


class SteerPerStep(unittest.TestCase):
    def test_app_task_steer_is_one_per_step_not_one_per_10s(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            store = Path(d)
            intent = {"hosts": [], "apps": ["com.apple.Notes"]}
            ok, sid = S.add(TID, "제목을 더 짧게", intent, store, now=100.0, per_step=True)
            self.assertTrue(ok)
            ok, why = S.add(TID, "본문도 줄여", intent, store, now=100.5, per_step=True)
            self.assertEqual((ok, why), (False, "rate"))                   # previous step's steer not yet delivered
            pend = S.take_pending(TID, store, now=101.0)                   # the next PostToolUse hook = next step
            self.assertEqual([x["text"] for x in pend], ["제목을 더 짧게"])
            ok, _ = S.add(TID, "본문도 줄여", intent, store, now=101.1, per_step=True)   # < 10 s, but one step later
            self.assertTrue(ok)
            self.assertEqual(len(S.take_pending(TID, store, now=101.2)), 1)   # delivered at the very next step
            ok, why = S.add(TID, "카톡도 열어", intent, store, now=200.0, per_step=True)
            self.assertEqual((ok, why[:8]), (False, "widening"))           # never widens
            # background tasks keep the 10 s gap
            ok, why = S.add(TID, "x", intent, store, now=101.3)
            self.assertEqual((ok, why), (False, "rate"))


class TaskWiring(test_tasks.Base):
    TAG = '<task profile="app" apps="Notes" title="메모 쓰기">메모 앱에 장보기 메모를 써 줘</task>'

    def setUp(self):
        super().setUp()
        self.l2saved = (T.APP_FLAG, T.LIVE_ACT_FLAG)
        T.APP_FLAG = Path(self.tmp.name) / "state" / "app.enabled"
        T.LIVE_ACT_FLAG = Path(self.tmp.name) / "state" / "live.act"
        T.APP_FLAG.parent.mkdir(parents=True, exist_ok=True)
        T.APP_FLAG.touch()

    def tearDown(self):
        T.APP_FLAG, T.LIVE_ACT_FLAG = self.l2saved
        super().tearDown()

    def running(self, m):
        [r] = m.handle(self.TAG)
        m.tick()
        return T.load(r["id"])

    def test_intent_tools_timeout_and_context(self):
        m = self.manager()
        r = self.running(m)
        self.assertEqual(r["status"], "running")
        intent = json.loads(T.harness.intent_path(r["id"], T.STORE).read_text())
        for n in ("app_click", "app_type", "app_select", "app_key", "request_approval"):
            self.assertIn(f"mcp__app__{n}", intent["tools"])
        proc = self.procs[-1]
        self.assertEqual(proc.kw["env"]["MCP_TOOL_TIMEOUT"], str(T.APP_ACT_TIMEOUT_MS))
        ctx = (T.STORE / f"{r['id']}.context.md").read_text()
        self.assertIn("조작(클릭·입력)이 꺼져 있어", ctx)                     # live.act absent
        T.LIVE_ACT_FLAG.touch()
        ctx = T.context_text(r)
        self.assertIn("app_click(ref)", ctx)
        self.assertIn("request_approval", ctx)
        self.assertIn("'계속'", ctx)
        self.assertNotIn("A1", ctx)

    def test_markers_stop_resume_cancel_finish(self):
        import app_ctl
        m = self.manager()
        r = self.running(m)
        self.assertIsNone(T.acting_task())                                 # nothing acted yet
        self.assertEqual(T.act_stop(), (False, "not_acting"))
        app_ctl.write_act_status(r["id"], "Notes: 클릭", T.STORE)
        self.assertEqual(T.acting_task()["id"], r["id"])
        g = T.act_global()
        self.assertEqual(g, {"on": True, "paused": False, "step": "Notes: 클릭"})
        self.assertEqual(T.act_resume(), (False, "not_paused"))
        app_ctl.write_marker(app_ctl.act_marker(r["id"], "pause", T.STORE), "user_active")
        self.assertTrue(T.act_global()["paused"])
        self.assertEqual(T.act_resume(), (True, r["id"]))
        self.assertFalse(app_ctl.act_marker(r["id"], "pause", T.STORE).exists())
        self.assertEqual(T.act_stop(), (True, r["id"]))
        self.assertTrue(app_ctl.act_marker(r["id"], "stop", T.STORE).exists())
        self.assertEqual(T.act_resume(), (False, "stopped"))
        snap = T.live_snapshot(T.load_all(), m._live, global_info=m.global_info() if m.global_info else {})
        self.assertIn("act", snap["global"])
        self.assertEqual(snap["global"]["act"]["on"], False)             # stopped = no longer acting
        # Cancellation and completion never remove handover markers.
        app_ctl.clear_act_files(r["id"], T.STORE)
        app_ctl.write_act_status(r["id"], "Notes: 입력", T.STORE)
        self.assertTrue(m.cancel(r["id"])[0])
        self.assertTrue(app_ctl.act_marker(r["id"], "stop", T.STORE).exists())
        r2 = self.running(self.manager())
        app_ctl.write_marker(app_ctl.act_marker(r2["id"], "pause", T.STORE), "x")
        app_ctl.write_act_status(r2["id"], "Notes: 입력", T.STORE)
        m2 = self.manager()
        self.finish(self.procs[-1], r2["id"])
        m2.tick()
        self.assertEqual(T.load(r2["id"])["status"], "done")
        self.assertEqual(app_ctl.act_state(r2["id"], T.STORE), {"acting": False, "paused": True, "stopped": False, "step": ""})

    def test_stale_markers_block_start(self):
        import app_ctl
        m = self.manager()
        [r] = m.handle(self.TAG)
        app_ctl.write_marker(app_ctl.act_marker(r["id"], "stop", T.STORE), "old")
        m.tick()
        self.assertTrue(app_ctl.act_marker(r["id"], "stop", T.STORE).exists())
        self.assertNotEqual(T.load(r["id"])["status"], "running")

    def test_malformed_act_start_kills_spawned_task(self):
        T.LIVE_ACT_FLAG.touch()
        for bad in ("private text", "nan", "inf", "-3", "1", None):
            with self.subTest(bad=bad):
                m = self.manager()
                [r] = m.handle(self.TAG)
                tid = r["id"]
                def spawn(*args, **kw):
                    proc = self.popen(*args, **kw)
                    path = T.STORE / f"{tid}.app.act0"
                    if bad is None:
                        path.unlink()
                    else:
                        path.write_text(bad)
                    return proc
                m.popen = spawn
                m.tick()
                self.assertIsNotNone(self.procs[-1].poll())
                self.assertNotIn(tid, m.procs)
                self.assertEqual(T.load(tid)["status"], "failed")
                self.assertTrue(A.act_marker(tid, "stop", T.STORE).exists())
                self.assertNotIn("private text", str(self.logs))

    def test_valid_start_wires_fail_closed_watcher(self):
        T.LIVE_ACT_FLAG.touch()
        m = self.manager()
        with mock.patch.object(T.threading, "Thread") as thread:
            rec = self.running(m)
        kwargs = thread.call_args.kwargs
        self.assertIs(kwargs["target"], A.watch_activity)
        with mock.patch.object(A, "check_activity", side_effect=OSError("private text")), \
                mock.patch.object(A, "write_marker", side_effect=PermissionError("private text")):
            kwargs["target"](*kwargs["args"], **kwargs["kwargs"])
        self.assertEqual(self.killed[0][0], rec["pid"])
        self.assertIn("watcher failed", str(self.logs))
        self.assertNotIn("private text", str(self.logs))

    def test_app_review_retention(self):
        m = self.manager()
        now = T.time.time()
        with T.inbox.transaction(T.STORE) as rows:
            for i, status in enumerate(("used", "pending", "denied", "expired", "approved"), 1):
                T.inbox.insert(rows, dict(id=f"{TID}-a{i}", task_id=TID, kind="app_commit",
                                          status=status, created=now-7*86400-1))
            T.inbox.insert(rows, dict(id=TID+"-a6", task_id=TID, kind="app_commit", status="used",
                                      created=now-7*86400+10))
            T.inbox.insert(rows, dict(id=TID+"-a7", task_id=TID, kind="commit", status="used",
                                      created=now-8*86400))
            T.inbox.insert(rows, dict(id=TID+"-a8", task_id=TID, kind="app_commit", status="approved",
                                      created=now, proposal={"state": "sidebar"}, full_readback="sidebar"))
        m._tick_approvals()
        rows = T.inbox.snapshot(T.STORE)
        self.assertEqual(set(rows), {TID+"-a6", TID+"-a7", TID+"-a8"})
        self.assertEqual(rows[TID+"-a8"]["status"], "expired")
        self.assertNotIn("sidebar", (T.STORE / "inbox.json").read_text())

    def test_recovery_closed(self):
        """tasks.py:2178 — terminal stops and pauses survive timeout and cannot auto-recover."""
        m = self.manager()
        r = self.running(m)
        A.write_marker(A.act_marker(r["id"], "pause", T.STORE))
        m._finish(r, status="timeout")
        self.assertTrue(A.act_state(r["id"], T.STORE)["paused"])
        self.assertFalse(T.request_resume(r["id"], via="auto")[0])
        self.assertFalse(T.resumable(T.load(r["id"])))
        with self.assertRaises(RuntimeError):
            m._start(r, resume=True)

    def test_daemon_pull(self):
        """tasks.py:3648, tasks.py:3714, tasks.py:3739, tasks.py:3712, app_ctl.py:1190, tasks.py:2009 — canonical read-back and reviewed CAS."""
        m = self.manager()
        r = self.running(m)
        with self.assertRaises(ValueError):
            T.create_approval(r["id"], "app_commit", facts_sha="a"*64, sms_only=False)
        text = "A <test@example.invalid>" + "한"*125 + "\n\t\\\u202e"
        p = dict(task=r["id"], operation="app_type", requested=T.time.time(), argument=text, ref="e2",
                 target=[0, 1], risk="irreversible", app="Notes", bundle="com.apple.Notes",
                 window=WIN, document="", state=[[[0], "AXWindow", WIN, "", "", "", "", "", "", "", "AXDialog"],
                                                [[0, 1], "AXTextArea", "본문", "", "", "", "", "", "", "", ""]],
                 pid=10, generation=100, nonce="c"*64, snapshot="b"*32, state_sha="e"*64, summary="model")
        sent = []
        def rpc(name, args):
            sent.append((name, args))
            return {"proposal": p, "facts_sha": "a"*64, "sms_only": False}
        T.service_app_review(r, rpc)
        m._tick_approvals()
        m._flush_reports()
        a, = T.load_approvals()
        self.assertTrue(a["sms_only"])
        self.assertEqual(a["facts_sha"], A.digest(p))
        reviewed = A.review_digest(A.digest(p), T._app_readback(p), True)
        self.assertEqual(a["sms_readback_sha256"], reviewed)
        self.assertNotIn("proposal", a)
        msg = T.approval_text(a)
        header, dialog = a["full_readback"].splitlines()
        self.assertIn("app_type (되돌릴 수 없음) @0", header)
        self.assertEqual(dialog, '[대화상자] ["메모"]')
        self.assertIn(a["full_readback"], msg)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(T.cli(["show", a["id"]]), 0)
        self.assertIn(header + "\n" + dialog, out.getvalue())
        legacy = dialog + " " + header
        self.assertFalse(T._app_valid(dict(a, full_readback=legacy,
                                           readback_sha256=A.review_digest(A.digest(p), legacy, True))))
        with mock.patch.object(T, "DRYRUN_FLAG") as flag:
            flag.exists.return_value = True
            T.send_text(msg)
            self.assertNotIn("test@example.invalid", T.DRYRUN_LOG.read_text())
        self.assertNotIn("model", msg)
        self.assertIn("<test@example.invalid>" + "한"*125 + r"\n\t\\\u202e", msg)
        self.assertFalse(T.approve(a["id"], log=self.logs.append)[0])
        self.assertFalse(T.approval_allowed(dict(a, full_readback="clipped"), "cli")[0])
        self.assertFalse(T.approval_allowed(dict(a, proposal=dict(p, argument="changed")), "imessage")[0])
        self.assertFalse(T.approve(a["id"], reviewed=A.digest(p), log=self.logs.append)[0])
        self.assertTrue(T.approve(a["id"], reviewed=reviewed, log=self.logs.append)[0])
        self.assertEqual(T.browser_decision(a["id"]), "expired")
        T.service_app_review(r, rpc)
        self.assertEqual(sent[-1][0], "arm")
        self.assertEqual(sent[-1][1]["expiry"], T.load_approval(a["id"])["decided_at"]+300)
        with self.assertRaises(T.AppReviewTooLong):
            T._app_fields(r["id"], dict(p, argument="한"*2000))

    def test_daemon_roundtrip(self):
        """app_ctl.py:612, app_ctl.py:1523, tasks.py:3648, tasks.py:3739 — two peers, real inbox and one AX fake."""
        self.notes_roundtrip(change_sidebar=False)

    def test_sidebar_change_after_approval(self):
        self.notes_roundtrip(change_sidebar=True)

    def notes_roundtrip(self, change_sidebar):
        m = self.manager()
        rec = self.running(m)
        tid = rec["id"]
        A.write_act_status(tid, "Notes: 준비 중", T.STORE)
        (T.STORE / f"{tid}.app.act0").write_text(str(T.time.time()))
        pressed = []
        def write(tree, path, arg, boundary):
            with boundary():
                self.assertEqual(T.load_approvals()[0]["status"], "used")
                pressed.append((path, arg))
            return "ok"
        tree = FakeTree()
        sidebar = node([0, 10], "AXStaticText", "sidebar title", v="private sidebar "*200)
        nodes = NODES[:5] + [sidebar]
        ctl = A.Controller(tid, rec["apps"], lambda _: None, enabled=lambda: True, act_enabled=lambda: True,
                           allow=A.parse_allow(ALLOW)[0], sys_state=FakeSys(), store=T.STORE, wall=T.time.time,
                           calls_path=T.STORE/f"{tid}.app.calls", act=write,
                           snap=lambda _: dict(tree=tree, nodes=nodes, complete=True))
        helper = A.Helper(make_ctl=lambda *_: ctl, enabled=lambda: True, load=T.load,
                          descends=lambda peer, _: peer == 3, brain_peer=lambda peer: peer == 1)
        def rpc(peer, name, args):
            return helper.handle(dict(task=tid, tool=name, args=args), peer)
        self.assertFalse(rpc(3, "app_snapshot", {"app": "Notes"}).get("error"))
        args = dict(ref="e3", text="장보기\n우유")
        self.assertTrue(rpc(3, "request_approval", dict(args, operation="app_type", summary="test"))["waiting"])
        self.assertTrue(rpc(3, "arm", {})["error"])
        daemon = lambda name, params: rpc(1, name, params)
        T.service_app_review(rec, daemon)
        m._tick_approvals()
        m._flush_reports()
        row, = T.load_approvals()
        msg = T.approval_text(row)
        self.assertLess(len(msg.encode("utf-16-le"))//2, T.SMS_MAX)
        self.assertIn(r'추가 "\n우유"', msg)
        self.assertNotIn("sidebar", msg)
        self.assertNotIn("sidebar", (T.STORE/"inbox.json").read_text())
        self.assertNotIn("proposal", row)
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(T.cli(["show", row["id"]]), 0)
        self.assertIn(row["full_readback"], out.getvalue())
        self.assertNotIn("sidebar", out.getvalue())
        self.assertEqual(row["facts_sha"], A.digest(ctl.facts))
        self.assertEqual(ctl.facts["state_sha"], A.digest([ctl.windows, nodes]))
        other = T._app_fields(tid, dict(ctl.facts, state_sha="0"*64))
        self.assertEqual(other["full_readback"], row["full_readback"])
        self.assertNotEqual(other["readback_sha256"], row["sms_readback_sha256"])
        self.assertEqual(T.resolve_by_code(row["code"], True, T.time.time(), log=self.logs.append)["matched"], row["id"])
        T.service_app_review(rec, daemon)
        self.assertIn("APPROVED", rpc(3, "approval_status", {})["text"])
        if change_sidebar:
            sidebar["v"] += "!"
            self.assertIn("changed", rpc(3, "app_type", args)["text"])
            self.assertFalse(pressed)
            self.assertEqual(T.load_approval(row["id"])["status"], "approved")
            return
        self.assertFalse(rpc(3, "app_type", args)["error"])
        self.assertTrue(rpc(3, "app_type", args)["error"])
        self.assertEqual(pressed, [([0, 1], "장보기\n우유")])

    def test_stream_privacy(self):
        """tasks.py:2009, harness.py:112 — tool arguments, echoes and deltas never enter persistent traces."""
        import subprocess
        secret = "비공개입력"
        m = self.manager()
        self.running(m)
        proc = self.procs[-1]
        self.assertEqual((proc.kw["stdout"], proc.kw["stderr"]), (subprocess.PIPE, subprocess.DEVNULL))
        for name, key in (("app_type", "text"), ("app_select", "option"), ("request_approval", "summary")):
            inp = {key: secret}
            tool = "mcp__app__"+name
            b = dict(type="tool_use", id="id1", name=tool, input=inp)
            events = [dict(type="assistant", message={"content": [b]}),
                      dict(type="user", message={"content": [dict(type="tool_result", tool_use_id="id1", content=secret)]}),
                      dict(type="stream_event", delta=secret), dict(type="result", result=secret,
                             permission_denials=[dict(tool_use_id="id1", tool_input=inp)])]
            path = T.STORE/"app.stdout.jsonl"
            T.drain_app_stream(io.StringIO("\n".join(map(json.dumps, events))), path.open("w"))
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            record = H.build_record("pre", TID, dict(tool_input=inp, tool_name=tool, tool_use_id="id1"), TID, 1)
            self.assertNotIn(secret, str([rows, record]))
            block = rows[0]["message"]["content"][0]
            self.assertEqual((block["id"], block["input"]["sha256"]), ("id1", record["input.sha256"]))
        self.assertEqual(H.summarize({"option": secret}), {"option": {"len": len(secret)}})


class BrainFastpaths(test_tasks.Daemon):
    def setUp(self):
        super().setUp()
        self.l2saved = (T.APP_FLAG, T.LIVE_ACT_FLAG)
        T.APP_FLAG = T.STATE_DIR / "app.enabled"
        T.LIVE_ACT_FLAG = T.STATE_DIR / "live.act"
        T.APP_FLAG.parent.mkdir(parents=True, exist_ok=True)
        T.APP_FLAG.touch()
        import app_ctl
        self.app_ctl = app_ctl
        self.b = self.brain()
        self.b.jobs = queue.Queue()
        [r] = self.b.tasks.handle('<task profile="app" apps="Notes" title="메모">메모 써 줘</task>')
        self.b.tasks.tick()
        self.rec = T.load(r["id"])

    def tearDown(self):
        T.APP_FLAG, T.LIVE_ACT_FLAG = self.l2saved
        super().tearDown()

    def imm(self, text):
        out = queue.Queue()
        hit = self.b._immediate({"text": text, "channel": "holodesk"}, out)
        evs = []
        while not out.empty():
            evs.append(out.get())
        return hit, evs

    def test_stop_and_resume_words_control_acting_only(self):
        """tasks.py:173 — only explicit 계속 forms can clear takeover."""
        for phrase in ("다시 해", "진행해", "계속?", "이어서", "계속해?", "재개"):
            self.assertFalse(T.ACT_RESUME_RE.fullmatch(phrase))
        A2 = self.app_ctl
        flag = T.STATE_DIR / "flag.on"
        flag.touch()
        import brain as B
        with mock.patch.object(B, "CANCEL_FLAG", flag), mock.patch.object(B, "INSTANT_FLAG", flag):
            self.assertFalse(self.imm("계속")[0])                           # nothing acting: ordinary turn
            A2.write_act_status(self.rec["id"], "Notes: 클릭", T.STORE)
            self.assertFalse(self.imm("계속")[0])                           # acting but not paused: still the model's
            hit, evs = self.imm("그만")
            self.assertTrue(hit)
            done = [e for e in evs if e["type"] == "done"][0]
            self.assertEqual((done["fast"], done["text"], done["daemon"]), ("act_stop", T.ACT_STOP_SAY, True))
            self.assertTrue(A2.act_marker(self.rec["id"], "stop", T.STORE).exists())
            self.assertEqual(T.load(self.rec["id"])["status"], "running")   # the task wraps up itself, no kill
            self.assertEqual(self.b.session.sent, [])
            # paused -> "계속" resumes; "멈춰" stops
            A2.clear_act_files(self.rec["id"], T.STORE)
            A2.write_act_status(self.rec["id"], "Notes: 입력", T.STORE)
            A2.write_marker(A2.act_marker(self.rec["id"], "pause", T.STORE), "user_active")
            hit, evs = self.imm("자비스 계속해 줘")
            self.assertTrue(hit)
            self.assertEqual([e for e in evs if e["type"] == "done"][0]["fast"], "act_resume")
            self.assertFalse(A2.act_marker(self.rec["id"], "pause", T.STORE).exists())
            hit, evs = self.imm("멈춰")
            self.assertEqual([e for e in evs if e["type"] == "done"][0]["fast"], "act_stop")
            # external asks never reach the fastpath
            out = queue.Queue()
            self.assertFalse(self.b._immediate({"text": "그만", "channel": "holodesk", "external": True}, out))

    def test_listener_to_helper(self):
        """holodesk/listener.py:1490, tasks.py:173, brain/tests/test_app_act.py:313 — real routing, fake audio and AX."""
        import socket
        import brain
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "holodesk"))
        self.addCleanup(sys.path.pop, 0)
        import listener
        def interrupt(text):
            a, c = socket.socketpair()
            with c:
                a.settimeout(2)
                c.sendall((json.dumps({"op": "turn_stop", "text": text})+"\n").encode())
                self.b._handle(a)
                return json.loads(c.recv(65536))
        tid = self.rec["id"]
        A.write_act_status(tid, "Notes: 클릭", T.STORE)
        assistant = listener.Assistant(listener.Bus(), lambda _: "자비스 그만", mock.Mock(), mock.Mock(),
                                       listener.NullSink, chime=False, interrupt=interrupt)
        missing = T.STORE/"absent"
        with mock.patch.object(brain, "CANCEL_FLAG", missing), mock.patch.object(listener, "CANCEL_FLAG", missing):
            self.assertEqual(assistant.handle_segment(b"fake"), "stop")
        ctl = A.Controller(tid, self.rec["apps"], lambda _: None, enabled=lambda: True,
                           sys_state=FakeSys(), store=T.STORE, act_enabled=lambda: False)
        self.assertTrue(ctl.call("app_open", {"app": "Notes"})["stopped"])
        self.assertFalse(assistant.ask.called)
        # tasks.py:173 also applies when the wake-word parser strips a trailing question mark.
        assistant.transcribe = lambda _: "자비스 계속?"
        with mock.patch.object(assistant, "run_turn") as run:
            assistant.handle_segment(b"fake")
            self.assertFalse(T.ACT_RESUME_RE.fullmatch(run.call_args.args[0]))

    def test_act_control_socket_op(self):
        """tasks.py:173 — HUD resume needs authenticated peer."""
        import socket
        A2 = self.app_ctl

        def op(req):
            a, c = socket.socketpair()
            c.sendall((json.dumps(req) + "\n").encode())
            self.b._handle(a)
            c.settimeout(2)
            data = c.recv(65536)
            c.close()
            return json.loads(data.decode().splitlines()[0])
        r = op({"op": "act_control", "action": "stop"})
        self.assertEqual((r["ok"], r["reason"], r["on"]), (False, "not_acting", False))
        A2.write_act_status(self.rec["id"], "Notes: 클릭", T.STORE)
        A2.write_marker(A2.act_marker(self.rec["id"], "pause", T.STORE), "user_active")
        with mock.patch.object(self.b, "_holo_peer", return_value=False):
            self.assertFalse(op({"op": "act_control", "action": "resume"})["ok"])
        with mock.patch.object(self.b, "_holo_peer", return_value=True):
            r = op({"op": "act_control", "action": "resume"})
        self.assertEqual((r["ok"], r["type"], r["paused"], r["step"]), (True, "act_control", False, "Notes: 클릭"))
        r = op({"op": "act_control", "action": "stop"})
        self.assertEqual((r["ok"], r["on"]), (True, False))
        self.assertTrue(A2.act_marker(self.rec["id"], "stop", T.STORE).exists())
        self.assertFalse(op({"op": "act_control", "action": "go"})["ok"])


class Doctor(unittest.TestCase):
    def test_orphan_act_scratch(self):
        with tempfile.TemporaryDirectory() as d:
            store, now = Path(d), 1_800_000_000
            cutoff = now - 7 * 86400
            record = store / f"{TID}.json"
            status = A.act_status_path(TID, store)
            old = store / f"{TID}.app.calls"
            recent = store / f"{TID}.act.stop"
            audit = store / f"{TID}.app.jsonl"
            for path in (status, old, recent, audit):
                path.touch()
                os.utime(path, (cutoff-1, cutoff-1))
            os.utime(recent, (cutoff, cutoff))
            record.write_text("broken")
            self.assertFalse(ops.clean_act_scratch(store, now))
            record.unlink()
            record.symlink_to(store / "absent")
            self.assertFalse(ops.clean_act_scratch(store, now))
            record.unlink()
            self.assertCountEqual(ops.clean_act_scratch(store, now), [status.name, old.name])
            self.assertTrue(recent.exists() and audit.exists())

    def test_clean_act_scratch(self):
        with tempfile.TemporaryDirectory() as d:
            store, now = Path(d), time.time()
            names = [TID+s for s in (".act.pause", ".act.stop", ".act.lock", ".act.resumed",
                                     ".act.json", ".app.act0", ".app.steps", ".app.calls")]
            record = store / f"{TID}.json"
            audit = store / f"{TID}.app.jsonl"
            audit.touch()
            for name in names:
                (store/name).touch()
            for status, age in (("running", 90000), ("queued", 90000), ("done", 86400), ("failed", 1)):
                record.write_text(json.dumps(dict(id=TID, profile="app", status=status, ended=now-age)))
                self.assertEqual(ops.clean_act_scratch(store, now), [])
            record.write_text(json.dumps(dict(id=TID, profile="app", status="cancelled", ended=now-86401)))
            stop = A.act_marker(TID, "stop", store)
            stop.unlink()
            stop.symlink_to(audit)
            self.assertEqual(set(ops.clean_act_scratch(store, now)), set(names)-{stop.name})
            self.assertTrue(stop.is_symlink())
            stop.unlink()
            stop.touch()
            self.assertEqual(ops.clean_act_scratch(store, now), [stop.name])
            self.assertTrue(record.exists() and audit.exists())

    def test_check_live_act(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "tasks").mkdir()
            lvl, msg = ops.check_live_act(p)
            self.assertEqual((lvl, msg), (ops.INFO, "앱 조작(실시간 동행 L2a) 꺼짐"))
            (p / "app.enabled").touch()
            self.assertIn("읽기 전용", ops.check_live_act(p)[1])
            (p / "live.act").touch()
            lvl, msg = ops.check_live_act(p)
            self.assertEqual(lvl, ops.INFO)
            self.assertIn("켜짐 (사용자가 켠 것)", msg)
            (p / "tasks" / f"{TID}.act.pause").touch()
            self.assertIn("일시정지 표식 1개", ops.check_live_act(p)[1])
            (p / "app.enabled").unlink()
            self.assertEqual(ops.check_live_act(p)[0], ops.YELLOW)
            self.assertEqual(sorted(x.name for x in p.iterdir()), ["live.act", "tasks"])   # creates nothing
            import inspect
            self.assertIn('("live_act", check_live_act)', inspect.getsource(ops.doctor_checks))


if __name__ == "__main__":
    unittest.main()
