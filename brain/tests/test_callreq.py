"""Tests for 통화 요청 (brain/callreq.py) and the daemon's tag filter. Nothing is sent.

Run: python3 -m unittest discover -s brain/tests -p 'test_callreq.py'   (stdlib only)
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import callreq  # noqa: E402

ME = "+12025550178"


class Parse(unittest.TestCase):
    def test_extract_attr_body_selfclosing(self):
        t = ('답입니다.<call_request reason="3시 회의가 10분 남았어요"></call_request>'
             '<call_request>메일 정리 끝났어요</call_request><call_request reason="리마인더"/>')
        self.assertEqual(callreq.extract(t), ["3시 회의가 10분 남았어요", "메일 정리 끝났어요", "리마인더"])
        self.assertEqual(callreq.strip_tags(t), "답입니다.")

    def test_no_tag(self):
        self.assertEqual(callreq.extract("그냥 답"), [])

    def test_sanitize(self):
        r = callreq.sanitize("줄\n바꿈‮뒤집기​<b>태그</b>\x07" + "가" * 200)
        self.assertNotIn("\n", r)
        self.assertNotIn("‮", r)
        self.assertNotIn("<b>", r)
        self.assertLessEqual(len(r), callreq.MAX_REASON)
        self.assertTrue(r.endswith("…"))

    def test_message_format(self):
        self.assertEqual(callreq.message_text("회의 10분 전"),
                         "자비스: 회의 10분 전 — 통화 가능하실 때 전화 주세요.")


class Recipient(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        os.environ.pop("MY_PHONE_NUMBER", None)
        self.tmp = Path(tempfile.mkdtemp())
        self.saved_env_path, self.saved_enabled = callreq.ENV_PATH, callreq.ENABLED
        callreq.ENV_PATH = self.tmp / "no.env"  # never read the real .env in tests
        callreq.ENABLED = self.tmp / "enabled"
        callreq.ENABLED.touch()

    def tearDown(self):
        callreq.ENV_PATH, callreq.ENABLED = self.saved_env_path, self.saved_enabled
        os.environ.clear()
        os.environ.update(self.env)

    def test_only_env_number(self):
        f = self.tmp / ".env"
        f.write_text(f"FOO=1\nMY_PHONE_NUMBER={ME}\n")
        self.assertEqual(callreq.my_number(f), ME)
        f.write_text("MY_PHONE_NUMBER=010 1234-5678\n")
        self.assertIsNone(callreq.my_number(f))  # not E.164 -> refuse
        f.write_text("")
        self.assertIsNone(callreq.my_number(f))

    def test_model_text_cannot_change_recipient(self):
        captured = {}

        def runner(cmd, input, **kw):
            captured["script"] = input
            captured["cmd"] = cmd

            class R:
                returncode, stdout, stderr = 0, "sent", ""
            return R()
        os.environ["MY_PHONE_NUMBER"] = ME
        evil = callreq.sanitize('x" to participant "+19999999999" of acct\nsend "y')
        ok, _ = callreq.send_imessage(callreq.message_text(evil), runner=runner)
        self.assertTrue(ok)
        script = captured["script"]
        self.assertEqual(script.count("set theNumber to"), 1)
        self.assertIn(f'set theNumber to "{ME}"', script)
        self.assertIn('\\"+19999999999\\"', script)  # stays inside the escaped message string
        self.assertEqual(captured["cmd"], ["/usr/bin/osascript", "-"])  # nothing in argv / ps

    def test_not_enabled_never_runs_osascript(self):
        callreq.ENABLED.unlink()
        os.environ["MY_PHONE_NUMBER"] = ME
        called = []
        ok, detail = callreq.send_imessage("x", runner=lambda *a, **k: called.append(1))
        self.assertFalse(ok)
        self.assertEqual(called, [])
        self.assertIn("request-test", detail)

    def test_force_for_explicit_test(self):
        callreq.ENABLED.unlink()
        os.environ["MY_PHONE_NUMBER"] = ME

        def runner(cmd, input, **kw):
            class R:
                returncode, stdout, stderr = 0, "sent", ""
            return R()
        self.assertTrue(callreq.send_imessage("x", runner=runner, force=True)[0])

    def test_applescript_rejects_bad_input(self):
        with self.assertRaises(ValueError):
            callreq.applescript("+1 202 1234", "hi")
        with self.assertRaises(ValueError):
            callreq.applescript(ME, "line\nbreak")

    def test_no_number_no_send(self):
        called = []
        os.environ["MY_PHONE_NUMBER"] = ""
        ok, detail = callreq.send_imessage("x", runner=lambda *a, **k: called.append(1))
        self.assertFalse(ok)
        self.assertEqual(called, [])

    def test_errors_do_not_leak_number(self):
        os.environ["MY_PHONE_NUMBER"] = ME

        def runner(cmd, input, **kw):
            class R:
                returncode, stdout, stderr = 1, "", f"execution error: can't get participant {ME} (-1743)"
            return R()
        ok, detail = callreq.send_imessage("x", runner=runner)
        self.assertFalse(ok)
        self.assertNotIn("1012345678", detail)
        self.assertIn("자동화", detail)


class Queue(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (callreq.QUEUE, callreq.HUD, callreq.STATE_DIR)
        callreq.STATE_DIR = self.tmp
        callreq.QUEUE = self.tmp / "q.jsonl"
        callreq.HUD = self.tmp / "requests.json"
        self.sent = []

    def tearDown(self):
        callreq.QUEUE, callreq.HUD, callreq.STATE_DIR = self.saved

    def sender(self, text):
        self.sent.append(text)
        return True, "sent"

    def test_dedup_10_min(self):
        self.assertIsNotNone(callreq.enqueue("회의 10분 전", "user", now=1000))
        self.assertIsNone(callreq.enqueue("회의 10분 전.", "user", now=1300))
        self.assertIsNotNone(callreq.enqueue("회의 10분 전", "user", now=1000 + 601))

    def test_handle_sends_with_source_prefix(self):
        raw = '<call_request reason="중요 메일이 왔어요"></call_request>'
        callreq.handle(raw, "mail", log=lambda m: None, sender=self.sender, background=False)
        callreq.handle('<call_request reason="조사 끝났어요"/>', "work", log=lambda m: None,
                       sender=self.sender, background=False)
        callreq.handle('<call_request reason="3시예요"/>', "user", log=lambda m: None,
                       sender=self.sender, background=False)
        self.assertEqual(self.sent, ["자비스: [메일·일정 기반] 중요 메일이 왔어요 — 통화 가능하실 때 전화 주세요.",
                                     "자비스: [작업·웹 기반] 조사 끝났어요 — 통화 가능하실 때 전화 주세요.",
                                     "자비스: 3시예요 — 통화 가능하실 때 전화 주세요."])
        self.assertEqual(len(callreq.pending()), 3)
        self.assertTrue(all(i["sent"] for i in callreq.pending()))
        self.assertIn('"pending": 3', callreq.HUD.read_text())

    def test_double_send_deduped(self):
        raw = '<call_request reason="같은 용건"/>'
        callreq.handle(raw, "user", log=lambda m: None, sender=self.sender, background=False)
        callreq.handle(raw, "user", log=lambda m: None, sender=self.sender, background=False)
        self.assertEqual(len(self.sent), 1)

    def test_failed_send_stays_pending(self):
        callreq.handle('<call_request reason="실패 테스트"/>', "user", log=lambda m: None,
                       sender=lambda t: (False, "no"), background=False)
        p = callreq.pending()
        self.assertEqual(len(p), 1)
        self.assertIsNone(p[0]["sent"])
        self.assertEqual(p[0]["send_error"], "no")

    def test_greeting_and_delivery(self):
        callreq.enqueue("회의 10분 전", "user", now=1)
        callreq.enqueue("메일 정리 끝", "work", now=2)
        p = callreq.pending()
        g = callreq.greeting_for(p, "네, 자비스입니다")
        self.assertEqual(g, "네, 자비스입니다. 요청드린 용건이 있어요. 회의 10분 전. 그리고 메일 정리 끝. 말씀하세요.")
        callreq.mark_delivered([i["id"] for i in p])
        self.assertEqual(callreq.pending(), [])
        self.assertIn('"pending": 0', callreq.HUD.read_text())
        self.assertEqual(callreq.greeting_for([], "기본"), "기본")


class DaemonFilter(unittest.TestCase):
    def setUp(self):
        import brain
        self.F = brain.MemoryTagFilter

    def run_chunks(self, chunks):
        f = self.F()
        out = "".join(f.feed(c) for c in chunks) + f.flush()
        return out

    def test_hides_call_request_split_across_chunks(self):
        chunks = ["네, 알려드릴게요.", "<call", '_request reason="3시', ' 회의"></call_req', "uest> 끝."]
        self.assertEqual(self.run_chunks(chunks), "네, 알려드릴게요. 끝.")

    def test_self_closing_does_not_swallow_rest(self):
        self.assertEqual(self.run_chunks(['앞 <call_request reason="x"/>', " 뒤"]), "앞  뒤")

    def test_memory_still_hidden_and_plain_lt_kept(self):
        self.assertEqual(self.run_chunks(['a<memory source="user">f</memory>b', " 1 < 2"]), "ab 1 < 2")

    def test_text_field_stripped(self):
        import brain
        raw = '답<memory source="user">f</memory><call_request reason="r"></call_request>'
        self.assertEqual(callreq.strip_tags(brain.MEMORY_TAG.sub("", raw)), "답")

    def test_source_labels(self):
        import brain
        got = {}
        orig = brain.callreq.handle
        brain.callreq.handle = lambda raw, source, log: got.setdefault("s", []).append(source) or []
        try:
            raw = '<call_request reason="r"/>'
            brain.handle_call_requests(raw, [], False)
            brain.handle_call_requests(raw, [{"name": "Read", "ext": True}], False)
            brain.handle_call_requests(raw, [{"name": "WebSearch"}], False)   # own search: user (intent.py guards)
            brain.handle_call_requests(raw, [{"name": "Agent"}], False)       # subagent: still work
            brain.handle_call_requests(raw, [], True)
            brain.handle_call_requests(raw, [], False, background=True)
            brain.handle_call_requests("no tag", [], False)
        finally:
            brain.callreq.handle = orig
        self.assertEqual(got["s"], ["user", "mail", "user", "work", "mail", "work"])


if __name__ == "__main__":
    unittest.main()
