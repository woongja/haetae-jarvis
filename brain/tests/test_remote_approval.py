"""Remote approval of needs_confirm tasks: one-time codes, iMessage replies read from a fixture
chat.db, and "1번 승인" on a verified phone call. Nothing is sent, no real chat.db is opened, no
call is placed or answered.

Run: openjarvis/.venv/bin/python -m unittest discover -s brain/tests -p 'test_remote_approval.py'
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import subprocess
import time
import unittest
from pathlib import Path

os.environ["PHONE_LAUNCHD"] = "1"  # phone.log() must not append to the live ~/.openjarvis/brain/phone.log
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tempfile  # noqa: E402
import brain as B  # noqa: E402
import callreq  # noqa: E402
import msgwatch as MW  # noqa: E402
import phone  # noqa: E402
import tasks as T  # noqa: E402
from test_tasks import NOW, Base  # noqa: E402

phone.LOG_PATH = Path(tempfile.mkdtemp(prefix="phone-log-test-")) / "phone.log"  # belt and braces

ME = "+12025550178"
VARIANTS = MW.handle_variants(ME)


def attributed(text: str) -> bytes:
    """typedstream NSAttributedString blob shaped like macOS 13+ message.attributedBody."""
    data = text.encode("utf-8")
    length = bytes([len(data)]) if len(data) < 0x80 else b"\x81" + len(data).to_bytes(2, "little")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
            b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+"
            + length + data + b"\x86\x84\x02iI\x01\x05\x92\x84\x84\x84\x0cNSDictionary\x00")


def make_chat_db(path: Path) -> sqlite3.Connection:
    """Subset of the real chat.db schema (column names/types as in macOS 14/15)."""
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, id TEXT NOT NULL,
        country TEXT, service TEXT NOT NULL, uncanonicalized_id TEXT, person_centric_id TEXT);
    CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER,
        state INTEGER, account_id TEXT, chat_identifier TEXT, service_name TEXT);
    CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT,
        attributedBody BLOB, handle_id INTEGER DEFAULT 0, service TEXT, date INTEGER, date_read INTEGER,
        is_from_me INTEGER DEFAULT 0, is_read INTEGER DEFAULT 0, cache_roomnames TEXT,
        account TEXT, destination_caller_id TEXT);
    CREATE TABLE chat_message_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE,
        message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, message_date INTEGER DEFAULT 0,
        PRIMARY KEY (chat_id, message_id));
    CREATE TABLE chat_handle_join (chat_id INTEGER, handle_id INTEGER, UNIQUE(chat_id, handle_id));
    INSERT INTO handle (id, country, service) VALUES ('+12025550178', 'kr', 'iMessage');
    INSERT INTO handle (id, country, service) VALUES ('+12025550188', 'kr', 'iMessage');
    INSERT INTO chat (guid, style, chat_identifier, service_name) VALUES ('iMessage;-;+12025550178', 45, '+12025550178', 'iMessage');
    INSERT INTO chat (guid, style, chat_identifier, service_name) VALUES ('iMessage;-;+12025550188', 45, '+12025550188', 'iMessage');
    INSERT INTO chat_handle_join VALUES (1, 1), (2, 2);
    """)
    c.commit()
    return c


def add_msg(c, ts, text=None, body=None, handle=1, chat=1, from_me=0, dest=ME):
    """dest = destination_caller_id (the Mac's local address). Default: self-chat (user's own number)."""
    cur = c.execute("INSERT INTO message (guid, text, attributedBody, handle_id, service, date, is_from_me,"
                    " destination_caller_id) VALUES (?, ?, ?, ?, 'iMessage', ?, ?, ?)",
                    (f"g-{time.time_ns()}-{text}", text, body, 0 if from_me else handle,
                     MW.unix_to_apple_ns(ts), from_me, dest))
    c.execute("INSERT INTO chat_message_join VALUES (?, ?, ?)", (chat, cur.lastrowid, MW.unix_to_apple_ns(ts)))
    c.commit()
    return cur.lastrowid


class Codes(Base):
    def test_code_only_for_tainted_six_digits_unique(self):
        m = self.manager()
        u = m.submit({"title": "u", "body": "b"}, now=NOW)
        self.assertIsNone(u["code"])
        codes = {m.submit({"title": f"m{i}", "body": "b"}, source="mail", now=NOW)["code"] for i in range(3)}
        for c in codes:
            self.assertRegex(c, r"^\d{6}$")
        self.assertEqual(len(codes), 3)

    def test_notify_text_format(self):
        rec = {"id": "t-1", "title": "메일 정리", "status": "needs_confirm", "code": "123456"}
        self.assertEqual(T.notify_text(rec),
                         "[확인 필요] '메일 정리' (46e9bc) — 승인: '승인 123456' / 거절: '거절 123456' 로 답장")
        callreq.applescript(ME, T.notify_text(rec))  # passes the sender's own text check

    def test_code_never_reaches_brain_side(self):
        m = self.manager()
        b = self._brain(m)
        out = b.handle_tasks('<task title="메일 정리" profile="private">x</task>', [{"name": "Read", "ext": True}], False)
        rec = T.load(out[0]["id"])
        code = rec["code"]
        self.assertNotIn(code, json.dumps(out, ensure_ascii=False))
        self.assertNotIn(code, T.VIEW.read_text())
        self.assertFalse(any(code in str(l) for l in self.logs))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            T.cli(["show", rec["id"]])
        self.assertNotIn(code, buf.getvalue())
        self.assertIn("(숨김)", buf.getvalue())
        # the brain session can't read the record store (settings deny ~/.openjarvis/brain/**)
        real = json.loads(self.saved["BASE_SETTINGS"].read_text())
        self.assertIn("Read(~/.openjarvis/brain/**)", real["permissions"]["deny"])

    def _brain(self, m):
        b = B.Brain.__new__(B.Brain)
        b.tasks = m
        return b

    def test_expiry_clears_code(self):
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail", now=NOW)
        r = T.load(rec["id"])
        r["created"] -= T.CONFIRM_TTL + 1
        T.save(r)
        m.tick()
        r = T.load(rec["id"])
        self.assertEqual(r["status"], "expired")
        self.assertIsNone(r["code"])
        self.assertEqual(T.resolve_by_code(rec["code"], True, time.time(), log=self.logs.append)["matched"], None)


class Resolve(Base):
    def submit(self, m, title="메일 정리"):
        rec = m.submit({"title": title, "body": "b"}, source="mail")
        m._flush_reports()
        return rec, rec["created"] + 5

    def test_right_code_approves_once_and_replies(self):
        m = self.manager()
        replies = []
        m.reply = lambda text: replies.append(text) or True
        rec, ts = self.submit(m)
        r = T.resolve_by_code(rec["code"], True, ts, log=self.logs.append)
        self.assertEqual(r["matched"], rec["id"])
        got = T.load(rec["id"])
        self.assertEqual((got["status"], got["approved_via"], got["code"]), ("queued", "imessage", None))
        self.assertEqual(T.resolve_by_code(rec["code"], True, ts, log=self.logs.append)["matched"], None)  # one-time
        m.tick()
        self.assertEqual(len(replies), 1)
        self.assertIn("승인했어요", replies[0])
        self.assertIsNone(T.load(rec["id"])["reply_pending"])
        self.assertEqual(len(self.procs), 1)  # and it started

    def test_deny_code(self):
        m = self.manager()
        rec, ts = self.submit(m)
        T.resolve_by_code(rec["code"], False, ts, log=self.logs.append)
        self.assertEqual(T.load(rec["id"])["status"], "denied")

    def test_message_before_request_ignored(self):
        m = self.manager()
        rec, _ = self.submit(m)
        r = T.resolve_by_code(rec["code"], True, rec["created"] - 10, log=self.logs.append)
        self.assertIsNone(r["matched"])
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")
        self.assertEqual(T.load(rec["id"])["code_tries"], 0)

    def test_five_wrong_codes_deny(self):
        m = self.manager()
        replies = []
        m.reply = lambda text: replies.append(text) or True
        rec, ts = self.submit(m)
        wrong = f"{(int(rec['code']) + 1) % 10 ** 6:06d}"
        for i in range(4):
            T.resolve_by_code(wrong, True, ts, log=self.logs.append)
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")
        self.assertEqual(T.load(rec["id"])["code_tries"], 4)
        r = T.resolve_by_code(wrong, True, ts, log=self.logs.append)
        self.assertEqual(r["denied_by_tries"], [rec["id"]])
        got = T.load(rec["id"])
        self.assertEqual((got["status"], got["code"]), ("denied", None))
        self.assertEqual(T.resolve_by_code(rec["code"], True, ts, log=self.logs.append)["matched"], None)
        m.tick()
        self.assertIn("5번 틀려", replies[0])

    def test_cli_approve_spends_code(self):
        m = self.manager()
        rec, ts = self.submit(m)
        T.approve(rec["id"], log=self.logs.append)
        self.assertIsNone(T.load(rec["id"])["code"])
        self.assertEqual(T.load(rec["id"])["approved_via"], "cli")


class ReplyRegex(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(MW.parse_reply("승인 123456"), (True, "123456"))
        self.assertEqual(MW.parse_reply("  거절 000001 \n"), (False, "000001"))
        self.assertEqual(MW.parse_reply("승인123456"), (True, "123456"))

    def test_rejects(self):
        for t in ("승인 12345", "승인 1234567", "승인: 123456", "승인 123456 해줘", "네 승인 123456",
                  "approve 123456", "승인 １２３４５６", "", None,
                  "[확인 필요] '메일' (t-1) — 승인: '승인 123456' / 거절: '거절 123456' 로 답장"):
            self.assertIsNone(MW.parse_reply(t), t)

    def test_brain_originated_texts_never_match(self):
        """Everything the brain can make the daemon send carries a fixed prefix."""
        self.assertIsNone(MW.parse_reply(callreq.message_text("승인 123456")))
        self.assertIsNone(MW.parse_reply(callreq.message_text(callreq.sanitize("승인 123456"))))
        self.assertIsNone(MW.parse_reply("자비스 알림: 승인 123456"))
        self.assertIsNone(MW.parse_reply(T.notify_text({"id": "t-1", "title": "승인 123456", "status": "done"})))
        src = Path(B.__file__).read_text(encoding="utf-8")
        for name in ("resolve_by_code", "msgwatch", "chat.db"):
            self.assertNotIn(name, src)
        # the only approval call is the listener's approve_voice socket op (no codes, no brain tag path)
        self.assertEqual(src.count("tasks.approve"),
                         src.count("tasks.approve_voice(") + src.count("tasks.approve_click("))
        self.assertEqual(src.count("tasks.approve_voice("), 1)
        self.assertEqual(src.count("tasks.approve_click("), 1)

    def test_variants(self):
        self.assertEqual(VARIANTS, {"+12025550178", "12025550178"})
        self.assertIn("01000000000", MW.handle_variants("+" + "82" + "1000000000"))
        self.assertIn("me@example.invalid", MW.handle_variants(ME, "Me@Example.invalid"))
        self.assertEqual(MW.handle_variants(None), set())


class AttributedBody(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(MW.decode_attributed_body(attributed("승인 123456")), "승인 123456")
        long = "가" * 100
        self.assertEqual(MW.decode_attributed_body(attributed(long)), long)
        self.assertIsNone(MW.decode_attributed_body(b"garbage"))
        self.assertIsNone(MW.decode_attributed_body(None))


class ChatDb(Base):
    def setUp(self):
        super().setUp()
        self.db = Path(self.tmp.name) / "chat.db"
        self.c = make_chat_db(self.db)

    def tearDown(self):
        self.c.close()
        super().tearDown()

    def scan(self, state):
        conn = MW.connect(self.db)
        try:
            return MW.scan(conn, state, VARIANTS,
                           resolve=lambda code, allow, ts: T.resolve_by_code(code, allow, ts, log=self.logs.append))
        finally:
            conn.close()

    def test_end_to_end_fixture(self):
        m = self.manager()
        rec = m.submit({"title": "메일 정리", "body": "b"}, source="mail")
        m._flush_reports()
        code, t0 = rec["code"], rec["created"]
        add_msg(self.c, t0 - 100, text=f"승인 {code}")                         # before the request
        add_msg(self.c, t0 + 1, text=T.notify_text(rec), from_me=1)            # our own request
        add_msg(self.c, t0 + 2, text=callreq.message_text(f"승인 {code}"), from_me=1)  # brain-made text
        add_msg(self.c, t0 + 3, text=f"승인 {code}", handle=2, chat=2)         # a stranger
        add_msg(self.c, t0 + 4, text="오늘 저녁 뭐 먹지")                        # unrelated
        state = {"last_rowid": 0}
        self.assertEqual([r["matched"] for r in self.scan(state)], [None])  # only the pre-request one parsed
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")
        self.assertEqual(T.load(rec["id"])["code_tries"], 0)
        add_msg(self.c, t0 + 5, text=None, body=attributed(f"승인 {code}"))     # text NULL (macOS 13+)
        res = self.scan(state)
        self.assertEqual([r["matched"] for r in res], [rec["id"]])
        self.assertEqual(T.load(rec["id"])["status"], "queued")
        self.assertEqual(self.scan(state), [])  # each message processed once
        self.assertEqual(state["last_rowid"], 6)

    def test_from_me_in_own_chat_counts(self):
        """Same Apple ID on Mac and iPhone: the reply shows up as is_from_me=1 in the self-chat."""
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="work")
        m._flush_reports()
        add_msg(self.c, rec["created"] + 3, text=f"거절 {rec['code']}", from_me=1)
        self.scan({"last_rowid": 0})
        self.assertEqual(T.load(rec["id"])["status"], "denied")

    def test_from_me_in_other_chat_ignored(self):
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="work")
        m._flush_reports()
        add_msg(self.c, rec["created"] + 3, text=f"승인 {rec['code']}", from_me=1, chat=2)
        self.scan({"last_rowid": 0})
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")

    def test_wrong_codes_via_db_deny_after_five(self):
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail")
        m._flush_reports()
        wrong = f"{(int(rec['code']) + 7) % 10 ** 6:06d}"
        for i in range(5):
            add_msg(self.c, rec["created"] + 1 + i, text=f"승인 {wrong}")
        self.scan({"last_rowid": 0})
        self.assertEqual(T.load(rec["id"])["status"], "denied")

    def test_message_in_two_chats_any_row_qualifies(self):
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail")
        m._flush_reports()
        rid = add_msg(self.c, rec["created"] + 2, text=f"승인 {rec['code']}", from_me=1, chat=2)
        self.c.execute("INSERT INTO chat_message_join VALUES (1, ?, 0)", (rid,))  # also in the user's chat
        self.c.commit()
        self.scan({"last_rowid": 0})
        self.assertEqual(T.load(rec["id"])["status"], "queued")

    def scan_h(self, state):
        conn = MW.connect(self.db)
        try:
            return MW.scan(conn, state, VARIANTS,
                           resolve=lambda code, allow, ts: T.resolve_by_code(code, allow, ts, log=self.logs.append),
                           hint=lambda ts: T.hint_reply(ts, log=self.logs.append))
        finally:
            conn.close()

    def pair(self, ts, text):
        """Real 2026-12-05 shape: self-chat, each message twice (from_me=1 with text NULL +
        attributedBody, then from_me=0 with text + attributedBody), ~1 s apart."""
        add_msg(self.c, ts, text=None, body=attributed(text), from_me=1)
        add_msg(self.c, ts + 1, text=text, body=attributed(text), from_me=0)

    def test_live_shape_bare_reply_then_code_with_nbsp_and_period(self):
        m = self.manager()
        replies = []
        m.reply = lambda text: replies.append(text) or True
        rec = m.submit({"title": "메일 정리", "body": "b"}, source="mail")
        m._flush_reports()
        other = m.submit({"title": "다른 작업", "body": "b"}, source="mail")
        m._flush_reports()
        t0 = rec["created"]
        self.pair(t0 + 1, T.notify_text(T.load(rec["id"])))     # the request itself, both copies
        self.pair(t0 + 16, "승인")                                # what the user actually sent
        state = {"last_rowid": 0}
        res = self.scan_h(state)
        self.assertEqual([r.get("hint") for r in res], [True])   # one hint, the copy deduped
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")
        self.assertEqual((T.load(rec["id"])["code_tries"], T.load(other["id"])["code_tries"]), (0, 0))
        m.tick()
        self.assertEqual(len(replies), 1)
        self.assertIn("코드와 함께", replies[0])
        self.pair(t0 + 30, "승인")                                # a second bare reply: no new hint
        self.scan_h(state)
        m.tick()
        self.assertEqual(len(replies), 1)
        self.pair(t0 + 40, f"\u200b승인\u00a0{rec['code']}.")    # iOS-style: NBSP, trailing period, ZW
        res = self.scan_h(state)
        self.assertEqual([r.get("matched") for r in res], [rec["id"]])
        self.assertEqual(T.load(rec["id"])["status"], "queued")
        self.assertEqual(T.load(other["id"])["code_tries"], 0)    # the duplicate copy cost no try
        m.tick()
        self.assertIn("승인했어요", replies[-1])

    def test_normalize_reply(self):
        self.assertEqual(MW.parse_reply("승인\u00a0123456."), (True, "123456"))
        self.assertEqual(MW.parse_reply("\ufffc거절 123456!"), (False, "123456"))
        self.assertIsNone(MW.parse_reply("승인 123456.."))
        self.assertIsNone(MW.parse_reply("승인 123456 감사"))
        self.assertTrue(MW.ATTEMPT_RE.match(MW.normalize_reply("승인")))
        self.assertTrue(MW.ATTEMPT_RE.match(MW.normalize_reply("승인 1234")))
        self.assertFalse(MW.ATTEMPT_RE.match(MW.normalize_reply(T.notify_text(
            {"id": "t-1", "title": "x", "status": "needs_confirm", "code": "123456"}))))

    def test_hint_reply_texts_never_match(self):
        m = self.manager()
        rec = m.submit({"title": "승인 123456", "body": "b"}, source="mail")
        m._flush_reports()
        T.hint_reply(rec["created"] + 1, log=self.logs.append)
        text = T.load(rec["id"])["reply_pending"]
        self.assertIsNone(MW.parse_reply(text))
        self.assertFalse(MW.ATTEMPT_RE.match(MW.normalize_reply(text)))

    def test_separate_haetae_account(self):
        """Mac signed in to the 자비스 Apple ID: our sends are from_me with the 자비스 address and
        are never considered; the user's reply arrives from_me=0 from MY_PHONE_NUMBER."""
        WV = "bot@example.invalid"
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail")
        m._flush_reports()
        t0 = rec["created"]
        add_msg(self.c, t0 + 1, text=f"승인 {rec['code']}", from_me=1, dest=WV)  # even an exact text we sent
        state = {"last_rowid": 0}
        self.assertEqual(self.scan_h(state), [])
        self.assertEqual(T.load(rec["id"])["status"], "needs_confirm")
        add_msg(self.c, t0 + 5, text=f"승인 {rec['code']}", from_me=0, dest="tel:" + WV)
        res = self.scan_h(state)
        self.assertEqual([r.get("matched") for r in res], [rec["id"]])

    def test_self_chat_dest_with_tel_prefix(self):
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail")
        m._flush_reports()
        add_msg(self.c, rec["created"] + 2, text=f"승인 {rec['code']}", from_me=1, dest="tel:" + ME)
        self.scan_h({"last_rowid": 0})
        self.assertEqual(T.load(rec["id"])["status"], "queued")

    def test_read_only_connection(self):
        conn = MW.connect(self.db)
        with self.assertRaises(sqlite3.OperationalError):
            conn.execute("INSERT INTO handle (id, service) VALUES ('x', 'y')")
        conn.close()

    def test_first_run_starts_at_oldest_pending(self):
        add_msg(self.c, time.time() - 3600, text="old")
        m = self.manager()
        rec = m.submit({"title": "a", "body": "b"}, source="mail")
        m._flush_reports()
        rid = add_msg(self.c, rec["created"] + 1, text=f"승인 {rec['code']}")
        state = {}
        self.scan(state)
        self.assertEqual(state["last_rowid"], rid)
        self.assertEqual(T.load(rec["id"])["status"], "queued")

    def test_first_run_includes_standalone_site_approval(self):
        m = self.manager()
        a = T.create_approval("t-20261205-200000", "site", domain="example.org")
        m._tick_approvals()
        m._flush_reports()
        a = T.load_approval(a["id"])
        add_msg(self.c, a["sent_at"] + 1, text=f"승인 {a['code']}")
        self.assertEqual([r["matched"] for r in self.scan({})], [a["id"]])
        self.assertEqual(T.browser_decision(a["id"]), "approved")
        self.assertEqual(T.browser_decision(a["id"]), "expired")

    def test_permission_denied_detected(self):
        os.chmod(self.db, 0)
        try:
            with self.assertRaises(PermissionError):
                MW.connect(self.db)
        finally:
            os.chmod(self.db, 0o600)

    def test_doctor_prints_fda_help(self):
        saved = (MW.STATUS, MW.VENV)
        MW.STATUS, MW.VENV = Path(self.tmp.name) / "st.json", Path(self.tmp.name) / "venv"
        try:
            MW._write_json(MW.STATUS, {"ok": False, "error": "no_full_disk_access", "checked_at": time.time(),
                                       "binary": "/x/python3.12"})
            buf = io.StringIO()
            from unittest import mock
            not_loaded = subprocess.CompletedProcess(["launchctl"], 113, b"", b"")
            with contextlib.redirect_stdout(buf), mock.patch.object(MW.subprocess, "run", return_value=not_loaded):
                rc = MW.doctor()   # never asks the real launchd
        finally:
            MW.STATUS, MW.VENV = saved
        out = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertIn("no_full_disk_access", out)
        self.assertIn("전체 디스크 접근 권한", out)
        self.assertIn(str(Path(self.tmp.name) / "venv"), out)
        self.assertNotIn(ME, out)


class PhoneParser(unittest.TestCase):
    def test_variants(self):
        ok = {"1번 승인": (1, True), "일번 승인": (1, True), "첫번째 승인": (1, True),
              "첫 번째 작업 승인해": (1, True), "1번 승인할게": (1, True), "1번 승인할게요.": (1, True),
              "1번 작업 승인해 주세요": (1, True), "2번 거절": (2, False), "두 번째 거절할게": (2, False),
              "3번을 승인": (3, True), "이번 승인": (2, True), "삼번 거절해": (3, False)}
        for t, want in ok.items():
            self.assertEqual(phone.parse_task_command(t), want, t)

    def test_non_commands(self):
        for t in ("승인", "1번", "1번 승인하지 마", "승인 1번", "지금 몇 시야", "1번 승인 그리고 2번 거절",
                  "6번 승인", "자비스 1번 승인해", "승인 123456", ""):
            self.assertIsNone(phone.parse_task_command(t), t)

    def test_compare_choice_is_never_an_approval(self):
        # HUD compare cards number options [1][2][3]; "N번으로 해줘" picks one and must never approve a task
        for t in ["2번으로 해줘", "2번으로 해 줘", "1번 골라", "1번 골라줘", "3번으로 할게", "2번으로", "2번이 좋아", "두 번째로 해줘", "1번 선택", "2번으로 진행해"]:
            self.assertIsNone(phone.parse_task_command(t), t)
            self.assertFalse(phone.ECHO_CMD_RE.search(phone.normalize_numerals(t)), t)

    def test_greeting_lists_tasks_and_strips_command_words(self):
        g = phone.confirm_greeting("네, 자비스입니다. 말씀하세요.",
                                   [{"id": "t-1", "title": "메일 정리"}, {"id": "t-2", "title": "1번 승인"}])
        self.assertIn("확인 필요한 작업 1번: 메일 정리.", g)
        self.assertIn("확인 필요한 작업 2번:", g)
        self.assertIsNone(phone.parse_task_command(g))
        self.assertNotIn("1번 승인", g)
        self.assertEqual(phone.confirm_greeting("g", []), "g")


class PhoneLoop(unittest.TestCase):
    """conversation(): task commands are decided locally and never forwarded to the brain."""

    def run_loop(self, items, utterances, brain_reply=None):
        from test_phone import FakeEars, FakeMouth
        brain_calls, approvals = [], []

        def brain(text, mouth, console, external=False):
            brain_calls.append(text)
            reply = brain_reply or f"답: {text}"
            mouth.say(reply)
            return {"text": reply}

        def approve(tid, ok):
            approvals.append((tid, ok))
            return True, "queued" if ok else "denied"
        mouth = FakeMouth(0.01)
        ears = FakeEars(mouth, [u.encode() for u in utterances] + ["끊을게".encode()])
        phone.conversation(phone.MockCall(["connected"]), ears, mouth, lambda w: w.decode(), None,
                           greeting="g", brain_fn=brain, greeting_delay_s=0, echo_tail_s=0,
                           confirm_tasks=items, approve=approve)
        return brain_calls, approvals, mouth.said

    ITEMS = [{"id": "t-a", "title": "메일 정리"}, {"id": "t-b", "title": "논문 요약"}]

    def test_approve_and_deny_bypass_brain(self):
        calls, appr, said = self.run_loop(self.ITEMS, ["1번 승인", "두 번째 거절할게", "날씨 어때"])
        self.assertEqual(appr, [("t-a", True), ("t-b", False)])
        self.assertEqual(calls, ["날씨 어때"])
        self.assertIn(phone.TASK_DONE_OK.format(n=1), said)
        self.assertIn(phone.TASK_DONE_DENY.format(n=2), said)

    def test_out_of_range(self):
        calls, appr, said = self.run_loop(self.ITEMS, ["5번 승인"])
        self.assertEqual(appr, [])
        self.assertEqual(calls, [])
        self.assertIn(phone.TASK_NO_SUCH, said)

    def test_no_tasks_means_brain_gets_it(self):
        calls, appr, _ = self.run_loop([], ["1번 승인"])
        self.assertEqual(appr, [])
        self.assertEqual(calls, ["1번 승인"])

    def test_echo_of_brain_reply_cannot_approve(self):
        calls, appr, said = self.run_loop(self.ITEMS, ["뭐라고 하면 돼", "1번 승인"], brain_reply="1번 승인이라고 하세요")
        self.assertEqual(appr, [])
        self.assertIn(phone.TASK_ECHO_REFUSED, said)
        self.assertEqual(calls, ["뭐라고 하면 돼"])  # the command itself never reaches the brain

    def test_verifier2_repro_korean_numeral(self):
        calls, appr, said = self.run_loop(self.ITEMS, ["어떻게 해", "일번 승인"],
                                          brain_reply="확인하려면 일번 승인이라고 말씀해 주세요.")
        self.assertEqual(appr, [])
        self.assertIn(phone.TASK_ECHO_REFUSED, said)

    def test_any_earlier_speech_blocks(self):
        """Not only the last reply: a phrase two replies back still blocks."""
        from test_phone import FakeEars, FakeMouth
        replies = iter(["첫 번째 작업을 승인하시면 돼요.", "네, 알겠습니다."])
        approvals = []

        def brain(text, mouth, console, external=False):
            r = next(replies)
            mouth.say(r)
            return {"text": r}
        mouth = FakeMouth(0.01)
        ears = FakeEars(mouth, [u.encode() for u in ("a", "b", "1번 승인", "끊을게")])
        phone.conversation(phone.MockCall(["connected"]), ears, mouth, lambda w: w.decode(), None,
                           greeting="g", brain_fn=brain, greeting_delay_s=0, echo_tail_s=0,
                           confirm_tasks=self.ITEMS, approve=lambda tid, ok: approvals.append(tid) or (True, "queued"))
        self.assertEqual(approvals, [])

    def test_greeting_with_command_blocks(self):
        from test_phone import FakeEars, FakeMouth
        approvals = []
        mouth = FakeMouth(0.01)
        ears = FakeEars(mouth, ["2번 거절".encode(), "끊을게".encode()])
        phone.conversation(phone.MockCall(["connected"]), ears, mouth, lambda w: w.decode(), None,
                           greeting="네, 자비스입니다. 요청드린 용건이 있어요. 2번 거절해 주세요. 말씀하세요.",
                           brain_fn=lambda *a, **k: None, greeting_delay_s=0, echo_tail_s=0,
                           confirm_tasks=self.ITEMS, approve=lambda tid, ok: approvals.append(tid) or (True, "x"))
        self.assertEqual(approvals, [])

    def test_real_confirm_greeting_does_not_block(self):
        g = phone.confirm_greeting("네, 자비스입니다. 말씀하세요.",
                                   [{"id": "t-a", "title": "a"}, {"id": "t-b", "title": "승인 거절"}])
        self.assertFalse(phone.speech_has_command(g))

    def test_normalize_and_search(self):
        self.assertEqual(phone.normalize_numerals("첫 번째 작업을 승인"), "1번승인")
        self.assertEqual(phone.normalize_numerals("다섯번째 거절"), "5번거절")
        self.assertEqual(phone.normalize_numerals("하나번 승인 둘번째 셋번 넷번째"), "1번승인2번3번4번")
        for t in ("확인하려면 일번 승인이라고 말씀해 주세요.", "승인은 2번", "세 번째를 거절", "3번째 승인"):
            self.assertTrue(phone.speech_has_command(t), t)
        for t in ("오늘 일정 두 개", "승인 절차를 정리했어요", "1번 메일이 왔어요"):
            self.assertFalse(phone.speech_has_command(t), t)

    def test_stale_task(self):
        from test_phone import FakeEars, FakeMouth
        mouth = FakeMouth(0.01)
        ears = FakeEars(mouth, ["1번 승인".encode(), "끊을게".encode()])
        phone.conversation(phone.MockCall(["connected"]), ears, mouth, lambda w: w.decode(), None,
                           greeting="g", brain_fn=lambda *a, **k: None, greeting_delay_s=0, echo_tail_s=0,
                           confirm_tasks=self.ITEMS, approve=lambda tid, ok: (False, "expired"))
        self.assertIn(phone.TASK_STALE.format(n=1), mouth.said)


class PhoneApprovesRealRecord(Base):
    def test_phone_path_uses_tasks_approve(self):
        m = self.manager()
        rec = self.pending_start(m, "메일 정리")
        items = T.pending_confirm()
        self.assertEqual(items, [{"id": rec["id"], "short_id": T.id_hash(rec["id"]), "title": "메일 정리"}])
        self.assertNotIn("code", items[0])
        reply = phone.handle_task_command("일번 승인", items)
        self.assertEqual(reply, phone.TASK_DONE_OK.format(n=1))
        got = T.load(rec["id"])
        self.assertEqual((got["status"], got["approved_via"], got["code"]), ("queued", "phone", None))


if __name__ == "__main__":
    unittest.main()
