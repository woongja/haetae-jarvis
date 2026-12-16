"""server.py 단위 테스트: openjarvis/.venv/bin/python holodesk/test/test_server.py (파일 경로로 실행)."""
import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
from unittest import mock
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "brain"))
import server  # noqa: E402

TOKEN = "t" * 43


def make_wav(seconds=0.2, rate=16000):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds))
    return b.getvalue()


class Fake(server.Backends):
    calls = []
    text = "자비스 지금 몇 시야"

    @staticmethod
    def transcribe(wav):
        Fake.calls.append(("stt", len(wav)))
        return Fake.text

    @staticmethod
    def ask(text):
        Fake.calls.append(("ask", text))
        yield {"type": "chunk", "text": "지금은 오후 아홉 시예요. "}
        yield {"type": "done", "is_error": False}

    @staticmethod
    def tts(text, mode):
        Fake.calls.append(("tts", mode))
        yield b"\x01\x00" * 10

    @staticmethod
    def dismiss(kind, a, b):
        Fake.calls.append(("dismiss", kind, a, b))
        return {"ok": True}

    @staticmethod
    def task_cancel(tid):
        Fake.calls.append(("cancel", tid))
        if tid.endswith("-000000"):
            raise server.VoiceError(503, "brain 데몬에 연결할 수 없어요")
        return {"ok": not tid.endswith("999999"), "detail": "cancelled" if not tid.endswith("999999") else "no such task"}

    live_down = False

    @staticmethod
    def live_pause(paused):
        Fake.calls.append(("live_pause", paused))
        if Fake.live_down:
            raise server.VoiceError(503, "brain 데몬에 연결할 수 없어요")
        return {"ok": True, "on": True, "paused": paused, "detail": "화면 인식을 멈췄어요." if paused else "화면 인식을 다시 켰어요."}

    @staticmethod
    def act_control(action):
        Fake.calls.append(("act_control", action))
        if Fake.live_down:
            raise server.VoiceError(503, "brain 데몬에 연결할 수 없어요")
        return {"ok": True, "on": action == "resume", "paused": False, "detail": "앱 조작을 멈췄어요." if action == "stop" else "앱 조작을 이어서 해요."}

    @staticmethod
    def approve_click(idh, dec, nonce=None):
        Fake.calls.append(("approve_click", idh, dec, nonce))
        if idh == "ffffff":                                   # 결제 항목: 데몬이 거절한다(목)
            return {"ok": False, "say": "결제 승인은 문자나 전화로 해 주세요"}
        if idh == "000000":
            raise server.VoiceError(503, "brain 데몬에 연결할 수 없어요")
        if nonce is None:
            return {"ok": False, "nonce": "abcd1234ef", "say": "읽어 드릴게요. 한 번 더 누르면 승인돼요"}
        return {"ok": nonce == "abcd1234ef", "say": "승인했어요" if nonce == "abcd1234ef" else "확인이 만료됐어요"}

    @staticmethod
    def browser_login(tid):
        Fake.calls.append(("login", tid))
        if tid.endswith("-000000"):
            raise server.VoiceError(503, "brain 데몬에 연결할 수 없어요")
        return {"ok": not tid.endswith("999999"), "detail": "로그인 창을 열었어요" if not tid.endswith("999999") else "로그인이 필요한 작업이 아니에요"}

    @staticmethod
    def status():
        return {"whisper": True, "brain": True}

    @staticmethod
    def usage_sync(manual):
        Fake.calls.append(("usage_sync", manual))
        return {"status": "started", "ingested": False}


def drain_q(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


class T(unittest.TestCase):
    debug = True

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        (root / "index.html").write_text('<meta name="holodesk-token" content="__HOLODESK_TOKEN__">')
        (root / "app.js").write_text("//js")
        (root / "server.py").write_text("secret")
        (root / "listener.py").write_text("secret")
        (root / ".env").write_text("K=V")
        (root / "test").mkdir(); (root / "test" / "x.json").write_text("{}")
        import listener
        sys.path.insert(0, str(server.BRAIN_DIR))
        import memory_graph
        cls.mg = memory_graph
        cls.mg_dirs = (tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory())
        def no_embed(texts, timeout):
            raise OSError("no embeddings in tests")
        cls.mg_prev = memory_graph.configure(workspace=cls.mg_dirs[0].name, state_dir=cls.mg_dirs[1].name, embed=no_embed)   # 진짜 vault 는 건드리지 않는다
        cls.bus = listener.Bus(keep_turns=True)
        cls.assistant = server.build_assistant(cls.bus, Fake, "stub", mic=False, sink_spec="null")
        cls.srv = server.Server(("127.0.0.1", 0), TOKEN, backends=Fake, tts_mode="stub", root=root,
                                assistant=cls.assistant, bus=cls.bus, debug=cls.debug)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close(); cls.tmp.cleanup()
        cls.mg.configure(workspace=cls.mg_prev[0], state_dir=cls.mg_prev[1], oj_dir=cls.mg_prev[2], embed=cls.mg_prev[3])
        for d in cls.mg_dirs:
            d.cleanup()

    def setUp(self):
        Fake.calls.clear(); Fake.text = "자비스 지금 몇 시야"
        self.assistant.brain_calls = 0
        self.assistant.gate.close()
        self.assistant.set_muted(False)

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": host or f"127.0.0.1:{self.port}"}
        h.update(headers or {})
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in h.items():
            c.putheader(k, v)
        if body is not None and "Content-Length" not in h:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse(); data = r.read(); c.close()
        return r.status, data

    def good(self, **extra):
        h = {"Origin": f"http://127.0.0.1:{self.port}", server.TOKEN_HEADER: TOKEN, "Content-Type": "application/json"}
        h.update(extra)
        return h

    # -- 토큰/출처/호스트
    def test_bind_only_loopback(self):
        with self.assertRaises(ValueError):
            server.Server(("0.0.0.0", 0), TOKEN)

    def test_index_gets_token(self):
        s, b = self.req("GET", "/")
        self.assertEqual(s, 200); self.assertIn(TOKEN.encode(), b); self.assertNotIn(b"__HOLODESK_TOKEN__", b)

    def test_post_requires_token_and_origin(self):
        for path in ("/api/mute", "/api/stop", "/api/estop", "/api/dismiss", "/api/task_cancel", "/api/live_pause", "/api/act_control", "/api/hands", "/api/usage/sync", "/api/debug/inject"):
            h = self.good(); del h[server.TOKEN_HEADER]
            self.assertEqual(self.req("POST", path, b"{}", h)[0], 401, path)
            h = self.good(); del h["Origin"]
            self.assertEqual(self.req("POST", path, b"{}", h)[0], 403, path)
            self.assertEqual(self.req("POST", path, b"{}", self.good(Origin="http://evil.example"))[0], 403, path)
        self.assertEqual(Fake.calls, [])

    def test_non_ascii_token_is_401_not_500(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.putrequest("GET", "/api/status", skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", f"127.0.0.1:{self.port}"); c.putheader(server.TOKEN_HEADER, "t\u00e9ken"); c.endheaders()
        self.assertEqual(c.getresponse().status, 401); c.close()

    def test_host_rebinding_rejected(self):
        self.assertEqual(self.req("GET", "/", host="evil.example")[0], 403)
        self.assertEqual(self.req("GET", "/api/events", host=f"evil.example:{self.port}", headers={server.TOKEN_HEADER: TOKEN})[0], 403)
        self.assertEqual(self.req("POST", "/api/mute", b"{}", self.good(), host="evil.example")[0], 403)

    def test_get_api_needs_token(self):
        self.assertEqual(self.req("GET", "/api/status")[0], 401)
        self.assertEqual(self.req("GET", "/api/events")[0], 401)
        s, b = self.req("GET", "/api/status", headers={server.TOKEN_HEADER: TOKEN})
        self.assertEqual(s, 200); self.assertTrue(json.loads(b)["whisper"])

    def test_status_reports_muted_for_heal(self):
        h = self.good()
        st = lambda: json.loads(self.req("GET", "/api/status", headers={server.TOKEN_HEADER: TOKEN})[1])["muted"]
        self.req("POST", "/api/mute", json.dumps({"on": True}).encode(), h)
        self.assertIs(st(), True)
        self.req("POST", "/api/mute", json.dumps({"on": False}).encode(), h)
        self.assertIs(st(), False)

    def test_events_stream_snapshot_and_updates(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("GET", "/api/events", skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", f"127.0.0.1:{self.port}"); c.putheader(server.TOKEN_HEADER, TOKEN); c.endheaders()
        r = c.getresponse()
        self.assertEqual(r.status, 200); self.assertIn("text/event-stream", r.getheader("Content-Type"))
        def read_event():
            line = r.fp.readline().decode()
            while not line.startswith("data:"):
                line = r.fp.readline().decode()
            r.fp.readline()
            return json.loads(line[5:])
        snap = read_event()
        self.assertEqual(snap["type"], "snapshot"); self.assertIn("turns", snap)
        self.bus.set_state("listening", "x", mic=True)
        ev = read_event()
        self.assertEqual((ev["type"], ev["state"]), ("state", "listening"))
        c.close()

    def hud_open(self, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("GET", "/api/hud", skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host or f"127.0.0.1:{self.port}")
        for k, v in (headers if headers is not None else {server.TOKEN_HEADER: TOKEN}).items():
            c.putheader(k, v)
        c.endheaders()
        return c, c.getresponse()

    def test_hud_guards_token_host_origin(self):
        for kw in ({"headers": {}}, {"headers": {server.TOKEN_HEADER: "wrong"}}, {"host": "evil.example"},
                   {"headers": {server.TOKEN_HEADER: TOKEN, "Origin": "http://evil.example"}}):
            c, r = self.hud_open(**kw); r.read(); c.close()
            self.assertIn(r.status, (401, 403), kw)
        c, r = self.hud_open({server.TOKEN_HEADER: TOKEN})          # Origin 없는 네이티브 클라이언트는 허용
        self.assertEqual(r.status, 200); c.close()

    def test_hud_stream_carries_text_events_and_events_stream_does_not(self):
        c, r = self.hud_open()
        self.assertEqual(r.status, 200); self.assertIn("text/event-stream", r.getheader("Content-Type"))

        def read_event():
            line = r.fp.readline().decode()
            while not line.startswith("data:"):
                line = r.fp.readline().decode()
            r.fp.readline()
            return json.loads(line[5:])
        hello = read_event()
        self.assertEqual(hello["type"], "hello"); self.assertIn("tasks", hello); self.assertIn("pending", hello)
        q = self.bus.subscribe()                                            # 기존 /api/events 쪽 구독자
        self.bus.hud_subtitle("assistant", "안녕하세요\x07 \u202e반가워요")
        ev = read_event()
        self.assertEqual((ev["type"], ev["role"], ev["text"]), ("subtitle", "assistant", "안녕하세요 반가워요"))
        self.assertTrue(all(e["type"] not in ("subtitle", "card") for e in drain_q(q)))      # 자막은 events 채널로 가지 않는다
        self.bus.unsubscribe(q)
        c.close()

    # -- 제어
    def test_mute_does_not_cancel_tasks_or_stop_playback(self):
        h = self.good()
        before = len(Fake.calls)
        cancelled = []
        orig = self.assistant.stop_speaking
        self.assistant.stop_speaking = lambda *a, **k: cancelled.append(a)
        try:
            self.req("POST", "/api/mute", json.dumps({"on": True}).encode(), h)
            self.req("POST", "/api/mute", json.dumps({"on": False}).encode(), h)
        finally:
            self.assistant.stop_speaking = orig
        self.assertEqual(cancelled, [])                                                     # 음소거는 말하기를 멈추지 않는다
        self.assertEqual([c for c in Fake.calls[before:] if c[0] in ("cancel", "login")], [])   # 작업 취소 호출 없음

    def test_mute_toggle_and_explicit(self):
        h = self.good()
        s, b = self.req("POST", "/api/mute", json.dumps({"on": True}).encode(), h)
        self.assertEqual((s, json.loads(b)["muted"]), (200, True)); self.assertEqual(self.bus.state["state"], "muted")
        s, b = self.req("POST", "/api/mute", b"{}", h)          # 토글
        self.assertFalse(json.loads(b)["muted"])
        self.assertEqual(self.req("POST", "/api/mute", b"nojson", h)[0], 400)

    def test_size_cap_and_chunked(self):
        h = self.good(**{"Content-Length": str(server.MAX_JSON_BYTES + 1)})
        self.assertEqual(self.req("POST", "/api/dismiss", b"", h)[0], 413)
        h = self.good(**{"Content-Length": str(server.MAX_DEBUG_BYTES + 1), "Content-Type": "audio/wav"})
        self.assertEqual(self.req("POST", "/api/debug/inject", b"", h)[0], 413)
        h = self.good(**{"Transfer-Encoding": "chunked"})
        self.assertEqual(self.req("POST", "/api/mute", b"0\r\n\r\n", h)[0], 411)

    def test_routing(self):
        self.assertEqual(self.req("GET", "/api/nope", headers={server.TOKEN_HEADER: TOKEN})[0], 404)
        self.assertEqual(self.req("POST", "/api/nope", b"", self.good())[0], 404)
        self.assertEqual(self.req("POST", "/api/voice", b"", self.good())[0], 404)   # 브라우저 녹음 경로는 없다
        self.assertEqual(self.req("GET", "/api/mute", headers={server.TOKEN_HEADER: TOKEN})[0], 404)

    def test_static_deny_dirs_and_ext_ignore_case_and_unicode_form(self):
        for p in ("/TEST/test_server.py", "/Test/x.json", "/test/FIXTURES_V2.PY", "/__PYCACHE__/x.json", "/.GIT/config",
                  "/SERVER.PY", "/Listener.Py", "/t%C3%A9st/x.json", "/te%CC%81st/x.json"):
            self.assertEqual(self.req("GET", p)[0], 404, p)
        self.assertEqual(self.req("GET", "/INDEX.HTML")[0], 200)                      # 허용 파일은 대소문자가 달라도 같은 파일

    def test_static_serves_vendored_pixel_font_from_repo_root(self):
        import hashlib
        real = server.HERE / "vendor" / "fonts" / "Galmuri11.ttf"
        want = "e24256f42e43713d2ea086a1e1669d78b968f5b3cc547e5c157f0606ffa5def1"
        self.assertEqual(hashlib.sha256(real.read_bytes()).hexdigest(), want)                  # 고정한 글꼴 그대로(OFL, vendor/fonts/OFL.txt 와 함께)
        self.assertTrue((server.HERE / "vendor" / "fonts" / "OFL.txt").is_file())
        sums = (server.HERE / "vendor" / "SHA256SUMS").read_text()
        self.assertIn(want, sums)

    def test_static_whitelist(self):
        self.assertEqual(self.req("GET", "/app.js")[0], 200)
        for p in ("/server.py", "/listener.py", "/.env", "/test/x.json", "/../etc/passwd", "/%2e%2e/etc/passwd"):
            self.assertEqual(self.req("GET", p)[0], 404, p)

    # -- 호출어 흐름 (디버그 주입)
    def inject(self, wav=None):
        return self.req("POST", "/api/debug/inject", wav or make_wav(), self.good(**{"Content-Type": "audio/wav"}))

    def test_wake_segment_reaches_brain(self):
        s, b = self.inject()
        self.assertEqual((s, json.loads(b)["verdict"]), (200, "command"))
        self.assertIn(("ask", "지금 몇 시야"), Fake.calls)
        self.assertTrue(any(c[0] == "tts" for c in Fake.calls))

    def test_non_wake_segment_never_reaches_brain(self):
        Fake.text = "오늘 저녁 뭐 먹을까"
        s, b = self.inject()
        d = json.loads(b)
        self.assertEqual((s, d["verdict"], d["brain_calls"]), (200, "discard", 0))
        self.assertFalse(any(c[0] in ("ask", "tts") for c in Fake.calls))
        self.assertNotIn("저녁", repr(self.bus.snapshot()))

    def test_muted_segment_ignored(self):
        self.assistant.set_muted(True)
        self.assertEqual(json.loads(self.inject()[1])["verdict"], "ignored")
        self.assertFalse(any(c[0] == "ask" for c in Fake.calls))

    def test_debug_state_injection(self):
        s, _ = self.req("POST", "/api/debug/state", json.dumps({"state": "thinking", "detail": "d"}).encode(), self.good())
        self.assertEqual(s, 200); self.assertEqual(self.bus.state["state"], "thinking")

    def test_debug_tasks_injection_is_sanitised_and_reaches_snapshot(self):
        body = json.dumps({"tasks": [{"id": "t-1", "title": "점검", "status": "done", "exported": ["/a/b/c.md"]}, {"id": "bad id", "title": "x"}]}).encode()
        self.assertEqual(self.req("POST", "/api/debug/state", body, self.good())[0], 200)
        snap = self.bus.snapshot()["tasks"]
        self.assertEqual([t["id"] for t in snap], ["t-1"]); self.assertEqual(snap[0]["exported"], ["c.md"])
        self.bus.set_tasks([])

    def test_usage_sync_needs_auth_and_passes_manual_flag_strictly(self):
        h = self.good()
        post = lambda d, hh=h: self.req("POST", "/api/usage/sync", json.dumps(d).encode(), hh)
        s, b = post({"manual": True})
        self.assertEqual((s, json.loads(b)["status"]), (200, "started"))
        post({"manual": "yes"}); post({})
        self.assertEqual([c for c in Fake.calls if c[0] == "usage_sync"], [("usage_sync", True), ("usage_sync", False), ("usage_sync", False)])
        self.assertEqual(post({}, {"Content-Type": "application/json"})[0], 403)                     # Origin 없음
        self.assertEqual(post({}, {k: v for k, v in h.items() if k != server.TOKEN_HEADER})[0], 401)  # 토큰 없음
        self.assertEqual(self.req("GET", "/api/usage/sync", None, h)[0], 404)

    def test_live_pause_route_takes_only_a_bool_and_relays(self):
        h = self.good()
        post = lambda d: self.req("POST", "/api/live_pause", json.dumps(d).encode(), h)
        Fake.calls.clear()
        for bad in ({}, {"paused": "yes"}, {"paused": 1}, {"paused": True, "title": "x"}, {"on": True}):
            self.assertEqual(post(bad)[0], 400, bad)
        self.assertEqual(Fake.calls, [])                       # nothing reached the daemon
        s, b = post({"paused": True})
        d = json.loads(b)
        self.assertEqual((s, d["type"], d["ok"], d["on"], d["paused"]), (200, "live_pause", True, True, True))
        self.assertNotIn("title", json.dumps(d))
        s, b = post({"paused": False})
        self.assertEqual((s, json.loads(b)["paused"]), (200, False))
        self.assertEqual(Fake.calls, [("live_pause", True), ("live_pause", False)])
        Fake.live_down = True
        try:
            s, b = post({"paused": True})
        finally:
            Fake.live_down = False
        self.assertEqual((s, json.loads(b)["ok"]), (503, False))

    def test_sanitize_global_live_flags_only(self):
        import listener
        g = listener.sanitize_global({"global": {"live": {"on": True, "paused": True, "title": "secret"}}})
        self.assertEqual(g["live"], {"on": True, "paused": True, "watching": False})
        self.assertEqual(listener.sanitize_global({"global": {"live": {"on": "yes", "paused": True}}})["live"], {"on": False, "paused": True, "watching": False})
        self.assertEqual(listener.sanitize_global({"global": {}})["live"], {"on": False, "paused": False, "watching": False})
        self.assertEqual(listener.sanitize_global({"global": {"live": "on"}})["live"], {"on": False, "paused": False, "watching": False})
        # L1b T2: "watching" (talking ring active) only while on and not paused; never a title
        self.assertEqual(listener.sanitize_global({"global": {"live": {"on": True, "paused": False, "watching": True, "title": "x"}}})["live"], {"on": True, "paused": False, "watching": True})
        self.assertEqual(listener.sanitize_global({"global": {"live": {"on": True, "paused": True, "watching": True}}})["live"], {"on": True, "paused": True, "watching": False})
        bus = listener.Bus()
        bus.set_tasks([], listener.sanitize_global({"global": {"live": {"on": True, "paused": False}}}))
        self.assertEqual(bus.hud_snapshot()["live"], {"on": True, "paused": False, "watching": False})
        self.assertEqual(listener.Bus().hud_snapshot()["live"], {"on": False, "paused": False, "watching": False})

    def test_act_control_route_takes_stop_or_resume_only_and_relays(self):
        h = self.good()
        post = lambda d: self.req("POST", "/api/act_control", json.dumps(d).encode(), h)
        Fake.calls.clear()
        for bad in ({}, {"action": "go"}, {"action": True}, {"action": "stop", "step": "x"}, {"paused": True}):
            self.assertEqual(post(bad)[0], 400, bad)
        self.assertEqual(Fake.calls, [])
        s, b = post({"action": "stop"})
        d = json.loads(b)
        self.assertEqual((s, d["type"], d["ok"], d["on"]), (200, "act_control", True, False))
        self.assertNotIn("step", json.dumps(d))                 # flags + say only: no step text, no typed text
        s, b = post({"action": "resume"})
        self.assertEqual((s, json.loads(b)["on"]), (200, True))
        self.assertEqual(Fake.calls, [("act_control", "stop"), ("act_control", "resume")])
        Fake.live_down = True
        try:
            s, b = post({"action": "stop"})
            self.assertEqual((s, json.loads(b)["ok"]), (503, False))
        finally:
            Fake.live_down = False

    def test_brain_act_control_speaks_the_daemon_protocol(self):
        import socket
        got = []
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        with tempfile.TemporaryDirectory() as d:
            sock = Path(d) / "b.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock)); srv.listen(1)

            def serve():
                c, _ = srv.accept()
                got.append(json.loads(c.makefile("rb").readline()))
                c.sendall(json.dumps({"type": "act_control", "ok": True, "on": False, "paused": False, "step": "", "say": "앱 조작을 멈췄어요."}).encode() + b"\n"); c.close()
            threading.Thread(target=serve, daemon=True).start()
            with mock.patch.object(brain, "SOCK_PATH", sock):
                r = server.brain_act_control("stop")
            self.assertEqual(got[0], {"op": "act_control", "action": "stop"})
            self.assertEqual((r["ok"], r["on"], r["paused"]), (True, False, False))
            self.assertIn("멈췄어요", r["detail"])
            srv.close()
        with self.assertRaises(ValueError):
            server.brain_act_control("go")

    def test_brain_live_pause_speaks_the_daemon_protocol(self):
        import socket
        got = []
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        with tempfile.TemporaryDirectory() as d:
            sock = Path(d) / "b.sock"
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock)); srv.listen(1)

            def serve():
                c, _ = srv.accept()
                got.append(json.loads(c.makefile("rb").readline()))
                c.sendall(b'{"type": "live_pause", "ok": true, "on": true, "paused": true, "say": "\xed\x99\x94\xeb\xa9\xb4 \xec\x9d\xb8\xec\x8b\x9d\xec\x9d\x84 \xeb\xa9\x88\xec\xb7\x84\xec\x96\xb4\xec\x9a\x94."}\n'); c.close()
            threading.Thread(target=serve, daemon=True).start()
            with mock.patch.object(brain, "SOCK_PATH", sock):
                r = server.brain_live_pause(True)
            self.assertEqual(got[0], {"op": "live_pause", "paused": True})
            self.assertEqual((r["ok"], r["on"], r["paused"]), (True, True, True))
            self.assertIn("멈췄어요", r["detail"])
            srv.close()
            with mock.patch.object(brain, "SOCK_PATH", sock), self.assertRaises(server.VoiceError):
                server.brain_live_pause(False)                              # daemon gone -> 503
            with self.assertRaises(ValueError):
                server.brain_live_pause("yes")

    def test_task_cancel_validates_id_and_relays_brain_reply(self):
        h = self.good()
        post = lambda d: self.req("POST", "/api/task_cancel", json.dumps(d).encode(), h)
        for bad in ({}, {"id": "t-２０２６１２０５-２３１９２６"}, {"id": 5}, {"id": "t-1"}, {"id": "../etc"}, {"id": "t-20261205-101526; rm"}, {"id": "t-20261205-101526-1234"}, {"id": "T-20261205-101526"}):
            self.assertEqual(post(bad)[0], 400, bad)
        self.assertEqual([c for c in Fake.calls if c[0] == "cancel"], [])                 # 잘못된 id 는 brain 에 가지 않는다
        s, b = post({"id": "t-20261205-101526"}); d = json.loads(b)
        self.assertEqual((s, d["type"], d["ok"], d["detail"]), (200, "task_cancel", True, "cancelled"))
        self.assertEqual(Fake.calls[-1], ("cancel", "t-20261205-101526"))
        s, b = post({"id": "t-20261205-101526-7"}); self.assertEqual(s, 200)               # 접미 번호 허용
        d = json.loads(post({"id": "t-20261205-999999"})[1]); self.assertEqual((d["ok"], d["detail"]), (False, "no such task"))
        s, b = post({"id": "t-20261205-000000"}); self.assertEqual(s, 503); self.assertFalse(json.loads(b)["ok"])   # 데몬 꺼짐

    def test_browser_login_validates_id_and_never_takes_a_domain(self):
        h = self.good()
        post = lambda d: self.req("POST", "/api/browser_login", json.dumps(d).encode(), h)
        for bad in ({}, {"id": "t-２０２６１２０５-２３１９２６"}, {"id": 5}, {"id": "../etc"}, {"id": "t-20261205-101526; rm"}, {"id": "T-20261205-101526"},
                    {"id": "t-20261205-101526", "domain": "evil.com"}):                  # 도메인 필드는 거절: 데몬이 기록에서 정한다
            self.assertEqual(post(bad)[0], 400, bad)
        self.assertEqual([c for c in Fake.calls if c[0] == "login"], [])
        s, b = post({"id": "t-20261205-101526"}); d = json.loads(b)
        self.assertEqual((s, d["type"], d["ok"]), (200, "browser_login", True))
        self.assertEqual(Fake.calls[-1], ("login", "t-20261205-101526"))
        d = json.loads(post({"id": "t-20261205-999999"})[1]); self.assertFalse(d["ok"])
        s, b = post({"id": "t-20261205-000000"}); self.assertEqual(s, 503); self.assertFalse(json.loads(b)["ok"])

    def native(self, **extra):
        h = {server.TOKEN_HEADER: TOKEN, "Content-Type": "application/json"}      # 네이티브 거품: Origin 없음
        h.update(extra)
        return h

    def test_approve_click_auth_matrix(self):
        body = json.dumps({"id_hash": "0f3c9b", "decision": "approve"}).encode()
        before = len(Fake.calls)
        self.assertEqual(self.req("POST", "/api/approve_click", body, {"Content-Type": "application/json"})[0], 401)            # 토큰 없음
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native(**{server.TOKEN_HEADER: "bad"}))[0], 401)
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native(), host="evil.example")[0], 403)            # Host
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native(Origin="http://evil.example"))[0], 403)      # 남의 Origin
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native(**{"Sec-Fetch-Site": "cross-site"}))[0], 403)   # 브라우저 교차 출처
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native(**{"Sec-Fetch-Site": "same-site"}))[0], 403)
        self.assertEqual([c for c in Fake.calls[before:] if c[0] == "approve_click"], [])                                       # 막힌 요청은 데몬에 안 간다
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.native())[0], 200)                                   # Origin 없는 네이티브: 허용
        self.assertEqual(self.req("POST", "/api/approve_click", body, self.good())[0], 200)                                     # 같은 출처 Origin: 허용

    def test_approve_click_rejects_bad_bodies(self):
        post = lambda d: self.req("POST", "/api/approve_click", json.dumps(d).encode(), self.native())
        before = len(Fake.calls)
        good = {"id_hash": "0f3c9b", "decision": "approve"}
        for bad in ({}, {"decision": "approve"}, {"id_hash": "0f3c9b"}, {**good, "decision": "yes"}, {**good, "id_hash": "0F3C9B"}, {**good, "id_hash": "12345"},
                    {**good, "id_hash": "0f3c9bz"}, {**good, "id_hash": 123456}, {**good, "id_hash": "０f3c9b"}, {**good, "nonce": "short"}, {**good, "nonce": "a b c d e f g h"},
                    {**good, "nonce": 12345678}, {**good, "nonce": "x" * 65}, {**good, "extra": 1}, {**good, "domain": "evil.com"}, {**good, "n": 1}):
            self.assertEqual(post(bad)[0], 400, bad)
        self.assertEqual(self.req("POST", "/api/approve_click", b"nojson", self.native())[0], 400)
        self.assertEqual([c for c in Fake.calls[before:] if c[0] == "approve_click"], [])

    def test_approve_click_two_step_and_payment_refused_by_daemon(self):
        post = lambda d: json.loads(self.req("POST", "/api/approve_click", json.dumps(d).encode(), self.native())[1])
        r1 = post({"id_hash": "0f3c9b", "decision": "approve"})
        self.assertEqual((r1["type"], r1["ok"], r1["nonce"]), ("approve_click", False, "abcd1234ef"))                         # 1단계: 읽어 주고 nonce
        r2 = post({"id_hash": "0f3c9b", "decision": "approve", "nonce": r1["nonce"]})
        self.assertEqual((r2["ok"], r2["say"]), (True, "승인했어요"))                                                            # 2단계
        self.assertFalse(post({"id_hash": "0f3c9b", "decision": "approve", "nonce": "wrongnonce1"})["ok"])
        pay = post({"id_hash": "ffffff", "decision": "approve"})
        self.assertFalse(pay["ok"]); self.assertIn("문자나 전화", pay["say"]); self.assertNotIn("nonce", pay)                  # 결제: 데몬이 거절
        self.assertEqual(Fake.calls[-1][:3], ("approve_click", "ffffff", "approve"))
        s, b = self.req("POST", "/api/approve_click", json.dumps({"id_hash": "000000", "decision": "deny"}).encode(), self.native())
        self.assertEqual(s, 503); self.assertFalse(json.loads(b)["ok"])                                                         # 데몬 꺼짐

    def test_presence_heartbeat_guards_validation_and_hud_field(self):
        post = lambda d, h=None: self.req("POST", "/api/presence", json.dumps(d).encode(), h or self.good())
        self.assertEqual(self.req("POST", "/api/presence", b'{"visible": true}', {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json"})[0], 401)
        self.assertEqual(self.req("POST", "/api/presence", b'{"visible": true}', self.good(Origin="http://evil.example"))[0], 403)
        self.assertEqual(self.req("POST", "/api/presence", b'{"visible": true}', self.good(), host="evil.example")[0], 403)
        for bad in ({}, {"visible": 1}, {"visible": "true"}, {"visible": None}, {"visible": True, "x": 1}):
            self.assertEqual(post(bad)[0], 400, bad)
        self.bus.presence_visible, self.bus.presence_at = False, 0.0
        self.assertFalse(self.bus.holodesk_visible())
        self.assertEqual(self.bus.hud_snapshot()["holodesk_visible"], False)
        hq = self.bus.hud_subscribe()
        self.assertEqual(post({"visible": True})[0], 200)
        self.assertTrue(self.bus.holodesk_visible()); self.assertEqual(self.bus.hud_snapshot()["holodesk_visible"], True)
        self.assertEqual(hq.get_nowait(), {"type": "presence", "holodesk_visible": True})            # 바뀔 때 HUD 로 알린다
        post({"visible": True}); self.assertTrue(hq.empty())                                         # 같은 값이면 다시 보내지 않는다
        self.bus.presence_at -= 11                                                                  # 하트비트가 끊김: 10 s 뒤 저절로 False
        self.assertFalse(self.bus.holodesk_visible())
        post({"visible": False}); self.assertFalse(self.bus.holodesk_visible())
        self.bus.hud_unsubscribe(hq)

    def test_hud_stream_reports_presence_expiry(self):
        self.bus.set_presence(True)
        old, self.srv.hud_poll_s = self.srv.hud_poll_s, 0.2
        self.addCleanup(setattr, self.srv, "hud_poll_s", old)
        c, r = self.hud_open()
        def read_event():
            line = r.fp.readline().decode()
            while not line.startswith("data:"):
                line = r.fp.readline().decode()
            r.fp.readline()
            return json.loads(line[5:])
        self.assertTrue(read_event()["holodesk_visible"])                                           # hello 에 값이 들어 있다
        self.bus.presence_visible = False                                                           # 하트비트 없이 만료/숨김
        ev = read_event()
        self.assertEqual(ev, {"type": "presence", "holodesk_visible": False})                       # 폴링이 알아챈다
        c.close()

    def test_browser_login_rejects_bad_token_origin_host(self):
        body = json.dumps({"id": "t-20261205-101526"}).encode()
        before = len(Fake.calls)
        self.assertEqual(self.req("POST", "/api/browser_login", body, {"Content-Type": "application/json"})[0], 403)      # 토큰 없음
        h = dict(self.good()); h["Origin"] = "http://evil.example"
        self.assertEqual(self.req("POST", "/api/browser_login", body, h)[0], 403)
        h = dict(self.good()); h["Host"] = "evil.example"
        self.assertEqual(self.req("POST", "/api/browser_login", body, h)[0], 403)
        self.assertEqual(len(Fake.calls), before)

    def test_hands_endpoint_pushes_state_over_sse(self):
        q = self.bus.subscribe()
        try:
            h = self.good()
            for on in (True, False):
                s, b = self.req("POST", "/api/hands", json.dumps({"on": on}).encode(), h)
                self.assertEqual((s, json.loads(b)["on"]), (200, on))
                ev = [e for e in drain_q(q) if e["type"] == "hands"]
                self.assertEqual([e["on"] for e in ev], [on])
            for bad in (b"{}", json.dumps({"on": "yes"}).encode(), json.dumps({"on": 1}).encode(), b"nojson"):
                self.assertEqual(self.req("POST", "/api/hands", bad, h)[0], 400)
        finally:
            self.bus.unsubscribe(q)

    # -- 기억 승인 (격리 큐): 물리 클릭만, 두 단계 nonce
    def fact(self, text):
        r = self.mg.quarantine(text, task="t-20261205-000001", domain="", origin="mail")
        self.assertEqual(r["op"], "QUARANTINE", r)
        return r["id"]

    def mem_post(self, body, **hdr):
        if body.get("approve") is True and "hashes" not in body:
            ids = body.get("ids", [body.get("id")])
            shown = {q["id"]: q["change_hash"] for q in self.mg.quarantine_list()}
            body = dict(body, hashes={q: shown.get(q, "0" * 64) for q in ids})
        h = self.good(**{"Sec-Fetch-Site": "same-origin", **hdr})
        for k in [k for k, v in h.items() if v is None]:
            del h[k]
        return self.req("POST", "/api/memory/resolve", json.dumps(body).encode(), h)

    def test_memory_pending_lists_items_without_paths_and_needs_token(self):
        qid = self.fact("테스트 사실 하나 <b>굵게</b> 입니다")
        self.assertEqual(self.req("GET", "/api/memory/pending")[0], 401)
        self.assertEqual(self.req("GET", "/api/memory/pending", headers={server.TOKEN_HEADER: TOKEN}, host="evil.example")[0], 403)
        s, b = self.req("GET", "/api/memory/pending", headers={server.TOKEN_HEADER: TOKEN})
        items = json.loads(b)["items"]
        self.assertEqual(s, 200)
        hit = [i for i in items if i["id"] == qid][0]
        self.assertNotIn("path", hit); self.assertIn("<b>", hit["text"])               # 본문은 그대로 보내고(화면이 textContent 로 그린다), 경로는 지운다
        self.assertTrue(all("path" not in i for i in items))

    def test_memory_resolve_guards(self):
        qid = self.fact("가드 테스트 사실입니다 알파")
        body = {"id": qid, "approve": True}
        h = self.good(**{"Sec-Fetch-Site": "same-origin"}); del h[server.TOKEN_HEADER]
        self.assertEqual(self.req("POST", "/api/memory/resolve", json.dumps(body).encode(), h)[0], 401)           # 토큰 없음
        self.assertEqual(self.mem_post(body, Origin="http://evil.example")[0], 403)                                # 잘못된 Origin
        self.assertEqual(self.mem_post(body, **{"Sec-Fetch-Site": None})[0], 403)                                  # Sec-Fetch-Site 없음 (urllib/ctl)
        self.assertEqual(self.mem_post(body, **{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.mem_post(body, **{"Sec-Fetch-Site": "same-site"})[0], 403)
        for bad in ({"id": "q-xyz", "approve": True}, {"id": "../q-12345678", "approve": True}, {"id": "q-1234567", "approve": True},
                    {"id": "Q-12345678", "approve": True}, {"id": "q-１２３４５６７８", "approve": True}, {"id": qid, "approve": "yes"}, {"id": qid}, {"approve": True}):
            self.assertEqual(self.mem_post(bad)[0], 400, bad)
        # 아무것도 처리되지 않았다
        self.assertIn(qid, [i["id"] for i in self.mg.quarantine_list()])

    def test_memory_nonce_binds_displayed_change(self):
        qid = self.fact("첫 번째 변경")
        q = next(x for x in server.memory_pending() if x["id"] == qid)
        self.assertIn("첫 번째 변경", q["new_text"])
        body = {"id": qid, "approve": True, "hashes": {qid: q["change_hash"]}}
        self.assertEqual(self.mem_post(dict(body, hashes={}))[0], 400)
        nonce = json.loads(self.mem_post(body)[1])["confirm"]
        self.assertEqual(self.mem_post(dict(body, nonce=nonce, hashes={qid: "0" * 64}))[0], 403)
        nonce = json.loads(self.mem_post(body)[1])["confirm"]
        path = Path(next(x["path"] for x in self.mg.quarantine_list() if x["id"] == qid))
        path.write_text(path.read_text().replace("첫 번째 변경", "두 번째 변경"))
        self.assertEqual(self.mem_post(dict(body, nonce=nonce))[0], 409)

    def test_memory_apply_failure_is_not_reported_as_already_resolved(self):
        qid = self.fact("기억 적용 오류 확인")
        body = {"id": qid, "approve": True}
        nonce = json.loads(self.mem_post(body)[1])["confirm"]
        with mock.patch.object(self.mg, "apply_fact", side_effect=OSError("private detail")), \
                self.assertLogs(self.mg.__name__, "ERROR"):
            status, response = self.mem_post(dict(body, nonce=nonce))
        self.assertEqual(status, 503)
        self.assertIn("처리하지 못했어요", json.loads(response)["error"])
        self.assertNotIn("private detail", response.decode())
        self.assertNotIn(qid, [q["id"] for q in self.mg.quarantine_list()])

    def test_memory_resolve_two_step_nonce(self):
        qid = self.fact("두 단계 승인 테스트 사실입니다 베타")
        s, b = self.mem_post({"id": qid, "approve": True})
        nonce = json.loads(b)["confirm"]
        self.assertEqual(s, 200); self.assertGreaterEqual(len(nonce), 16)
        self.assertIn(qid, [i["id"] for i in self.mg.quarantine_list()])                                          # 첫 단계는 아무것도 바꾸지 않는다
        self.assertEqual(self.mem_post({"id": qid, "approve": True, "nonce": "wrong"})[0], 403)                   # 틀린 nonce
        self.assertEqual(self.mem_post({"id": qid, "approve": False, "nonce": nonce})[0], 403)                    # 결정에 묶여 있다(승인용을 거절에 못 씀)
        self.assertEqual(self.mem_post({"id": qid, "approve": True, "nonce": nonce})[0], 403)                     # 위 시도로 이미 소진(일회용)
        nonce2 = json.loads(self.mem_post({"id": qid, "approve": True})[1])["confirm"]
        other = self.fact("다른 항목의 사실입니다 감마")
        self.assertEqual(self.mem_post({"id": other, "approve": True, "nonce": nonce2})[0], 403)                  # id 에 묶여 있다
        nonce3 = json.loads(self.mem_post({"id": qid, "approve": True})[1])["confirm"]
        old, server.NONCE_TTL_S = server.NONCE_TTL_S, -1
        try:
            expired = json.loads(self.mem_post({"id": qid, "approve": True})[1])["confirm"]
        finally:
            server.NONCE_TTL_S = old
        self.assertEqual(self.mem_post({"id": qid, "approve": True, "nonce": expired})[0], 403)                   # 60초 지나면 만료
        s, b = self.mem_post({"id": qid, "approve": True, "nonce": nonce3})
        self.assertEqual((s, json.loads(b)["ok"], json.loads(b)["approved"]), (200, True, True))
        self.assertNotIn("text", json.loads(b))                                                                   # 본문을 돌려보내지 않는다
        self.assertNotIn(qid, [i["id"] for i in self.mg.quarantine_list()])                                       # 격리에서 빠졌다
        again = json.loads(self.mem_post({"id": qid, "approve": True})[1])["confirm"]
        s, b = self.mem_post({"id": qid, "approve": True, "nonce": again})
        self.assertEqual(s, 409); self.assertIn("이미 처리", json.loads(b)["error"])                               # 이미 처리된 항목

    def test_memory_reject_and_no_voice_route(self):
        qid = self.fact("거절 테스트 사실입니다 델타")
        n = json.loads(self.mem_post({"id": qid, "approve": False})[1])["confirm"]
        s, b = self.mem_post({"id": qid, "approve": False, "nonce": n})
        self.assertEqual((s, json.loads(b)["approved"]), (200, False))
        self.assertNotIn(qid, [i["id"] for i in self.mg.quarantine_list()])
        ctl_src = (Path(server.HERE) / "ctl.py").read_text(); js = "".join((Path(server.HERE) / f).read_text() for f in ("voice.js", "hands.js", "gesture.js"))
        self.assertNotIn("memory", ctl_src); self.assertNotIn("/api/memory", js)                                   # ctl/음성/손동작에는 연결하지 않는다

    def test_memory_batch_select_and_reject_rest(self):
        a, b_, c = self.fact("배치 사실 하나 엡실론"), self.fact("배치 사실 둘 제타"), self.fact("배치 사실 셋 에타")
        for bad in ({"ids": [], "approve": True}, {"ids": [a, a], "approve": True}, {"ids": [a, "q-xyz"], "approve": True},
                    {"ids": [f"q-{i:08x}" for i in range(server.MEM_BATCH_MAX + 1)], "approve": False}, {"ids": a, "approve": True}):
            self.assertEqual(self.mem_post(bad)[0], 400, bad)
        n = json.loads(self.mem_post({"ids": [a, b_], "approve": True})[1])["confirm"]
        self.assertEqual(self.mem_post({"ids": [a], "approve": True, "nonce": n})[0], 403)                       # 묶인 집합과 다르면 거절
        n = json.loads(self.mem_post({"ids": [b_, a], "approve": True})[1])["confirm"]
        s, body = self.mem_post({"ids": [a, b_], "approve": True, "nonce": n})                                    # 순서는 상관없다
        self.assertEqual((s, json.loads(body)["done"]), (200, 2))
        n = json.loads(self.mem_post({"ids": [a, c], "approve": False})[1])["confirm"]
        s, body = self.mem_post({"ids": [a, c], "approve": False, "nonce": n})                                    # a 는 이미 처리됨
        self.assertEqual((s, json.loads(body)["done"], json.loads(body)["gone"]), (200, 1, 1))
        left = [i["id"] for i in self.mg.quarantine_list()]
        self.assertFalse({a, b_, c} & set(left))

    def test_dismiss(self):
        h = self.good()
        body = json.dumps({"kind": "reminder", "a": "2026-12-06T09:00", "b": "약"}).encode()
        s, b = self.req("POST", "/api/dismiss", body, h)
        self.assertEqual(s, 200); self.assertEqual(Fake.calls[-1], ("dismiss", "reminder", "2026-12-06T09:00", "약"))
        for bad in (b"{}", b"nojson", json.dumps({"kind": "x", "a": "1", "b": "2"}).encode()):
            self.assertEqual(self.req("POST", "/api/dismiss", bad, h)[0], 400)

    def test_whisper_prefers_holo_socket_then_falls_back(self):
        sys.path.insert(0, str(server.BRAIN_DIR))
        import whisper_client as W
        calls = []
        orig, orig_sock = W.transcribe, server.HOLO_SOCK
        try:
            W.transcribe = lambda wav, language="ko", timeout=10.0, sock=W.SOCK, audio_ctx=None: (calls.append(str(sock)) or "ok")
            server.HOLO_SOCK = Path(self.tmp.name) / "none.sock"                 # 없으면 공용 소켓
            self.assertEqual(server.whisper_transcribe(b"x"), "ok"); self.assertEqual(calls[-1], str(W.SOCK))
            server.HOLO_SOCK = Path(self.tmp.name) / "holo.sock"; server.HOLO_SOCK.write_text("")
            self.assertEqual(server.whisper_transcribe(b"x"), "ok"); self.assertEqual(calls[-1], str(server.HOLO_SOCK))
        finally:
            W.transcribe, server.HOLO_SOCK = orig, orig_sock

    def test_load_env_keys_only_reads_allowed_keys(self):
        import os
        p = Path(self.tmp.name) / "e.env"
        p.write_text('ELEVENLABS_MODEL="m1"\nMY_PHONE_NUMBER=+1202\nOTHER=1\n')
        for k in ("ELEVENLABS_MODEL", "MY_PHONE_NUMBER", "OTHER"):
            os.environ.pop(k, None)
        server.load_env_keys(p)
        self.assertEqual(os.environ.get("ELEVENLABS_MODEL"), "m1")
        self.assertNotIn("MY_PHONE_NUMBER", os.environ); self.assertNotIn("OTHER", os.environ)
        os.environ.pop("ELEVENLABS_MODEL", None)


class Stage4Requests(unittest.TestCase):
    def test_estop_stops_listener_before_relay_even_if_daemon_down(self):
        import listener
        for down in (False, True):
            with self.subTest(down=down):
                bus = listener.Bus()
                hud = bus.hud_subscribe()
                assistant = server.build_assistant(bus, Fake, "stub", mic=False, sink_spec="null")
                assistant.turn = mock.Mock()
                handler = server.Handler.__new__(server.Handler)
                handler.path = "/api/estop"
                handler._api_guard = mock.Mock(return_value=True)
                handler._json = mock.Mock()
                handler._json_body = mock.Mock(return_value={"action": "resume"})
                handler.server = mock.Mock(bus=bus, assistant=assistant)
                handler.do_POST()
                handler._json.assert_called_once_with(400, mock.ANY)
                assistant.turn.cancel.assert_not_called()
                handler.server.backends.estop.assert_not_called()

                def relay():
                    assistant.turn.cancel.assert_called_once_with("stop")
                    self.assertEqual(hud.get_nowait(), {"type": "estop"})
                    if down:
                        raise server.VoiceError(503, "offline")
                    return {"type": "estop", "ok": True, "count": 2}

                handler._json_body.return_value = {}
                handler.server.backends.estop.side_effect = relay
                handler.do_POST()
                handler.server.backends.estop.assert_called_once_with()
                status, result = handler._json.call_args.args
                self.assertEqual((status, result["ok"]), (503, False) if down else (200, True))
                self.assertEqual(assistant.brain_calls, 0)

    def test_estop_protocol(self):
        import brain
        reply = {"type": "estop", "ok": True, "count": 0}
        with mock.patch.object(brain, "request", return_value=iter([reply])) as send:
            self.assertEqual(server.brain_estop(), reply)
            send.assert_called_once_with({"op": "estop"}, timeout=10)
        with mock.patch.object(brain, "request", side_effect=ConnectionRefusedError()):
            with self.assertRaises(server.VoiceError) as error:
                server.brain_estop()
            self.assertEqual(error.exception.status, 503)

    def test_stale_file_cannot_arm_or_confirm(self):
        from unittest import mock
        import listener
        bus = listener.Bus()
        handler = server.Handler.__new__(server.Handler)
        handler.path = "/api/approve_click"
        handler.headers = {}
        handler._api_guard = mock.Mock(return_value=True)
        handler._json = mock.Mock()
        handler.server = mock.Mock(bus=bus)
        bus.set_tasks([], {"stale": True})
        for nonce in (None, "abcd1234ef"):
            handler._json_body = lambda: {"id_hash": "0f3c9b", "decision": "approve", "nonce": nonce}
            handler.do_POST()
            self.assertEqual(handler._json.call_args.args[0], 409)
        handler.server.backends.approve_click.assert_not_called()

    def test_interrupt_has_separate_operation(self):
        from unittest import mock
        import brain
        with mock.patch.object(brain, "request", return_value=iter([{"ok": True}])) as send:
            self.assertTrue(server.brain_interrupt("그만")["ok"])
        send.assert_called_once_with({"op": "turn_stop", "text": "그만"}, timeout=10)


class BrainSocketCancel(unittest.TestCase):
    def test_brain_task_cancel_speaks_the_daemon_protocol(self):
        import socket
        import tempfile
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        d = tempfile.mkdtemp(dir="/tmp")
        path = Path(d) / "b.sock"
        got = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(path)); srv.listen(1)

        def serve():
            c, _ = srv.accept()
            got.append(json.loads(c.makefile("rb").readline()))
            c.sendall(b'{"type": "task_cancel", "ok": true, "detail": "cancelled"}\n'); c.close()
        threading.Thread(target=serve, daemon=True).start()
        orig = brain.SOCK_PATH
        brain.SOCK_PATH = path
        try:
            r = server.brain_task_cancel("t-20261205-101526")
            self.assertEqual(r, {"ok": True, "detail": "cancelled"})
            self.assertEqual(got[0], {"op": "task_cancel", "id": "t-20261205-101526"})      # 한 줄 {"op":"task_cancel","id":...}
            brain.SOCK_PATH = Path(d) / "missing.sock"
            with self.assertRaises(server.VoiceError):
                server.brain_task_cancel("t-20261205-101526")                              # 데몬이 없으면 503
        finally:
            brain.SOCK_PATH = orig; srv.close()


class BrainSocketLogin(unittest.TestCase):
    def test_brain_browser_login_sends_only_op_and_id_and_maps_say(self):
        import socket
        import tempfile
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        d = tempfile.mkdtemp(dir="/tmp")
        path = Path(d) / "b.sock"
        got = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(path)); srv.listen(1)

        def serve():
            c, _ = srv.accept()
            got.append(json.loads(c.makefile("rb").readline()))
            c.sendall('{"type": "browser_login", "ok": true, "say": "naver.com 로그인 창을 열었어요"}\n'.encode()); c.close()
        threading.Thread(target=serve, daemon=True).start()
        orig = brain.SOCK_PATH
        brain.SOCK_PATH = path
        try:
            r = server.brain_browser_login("t-20261205-101526")
            self.assertEqual(got[0], {"op": "browser_login", "id": "t-20261205-101526"})
            self.assertEqual(r, {"ok": True, "detail": "naver.com 로그인 창을 열었어요"})
            brain.SOCK_PATH = Path(d) / "missing.sock"
            with self.assertRaises(server.VoiceError):
                server.brain_browser_login("t-20261205-101526")
        finally:
            brain.SOCK_PATH = orig; srv.close()


class BrainSocketApprove(unittest.TestCase):
    def test_brain_approve_voice_line_and_validation(self):
        import socket
        import tempfile
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        d = tempfile.mkdtemp(dir="/tmp"); path = Path(d) / "b.sock"; got = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(path)); srv.listen(2)

        def serve():
            for _ in range(2):
                c, _a = srv.accept(); got.append(json.loads(c.makefile("rb").readline()))
                c.sendall('{"type": "approve_voice", "ok": true, "say": "결제 승인은 문자나 전화로 해 주세요"}\n'.encode()); c.close()
        threading.Thread(target=serve, daemon=True).start()
        orig = brain.SOCK_PATH; brain.SOCK_PATH = path
        try:
            self.assertEqual(server.brain_approve_voice(2, "deny")["say"], "결제 승인은 문자나 전화로 해 주세요")
            server.brain_approve_voice(None, "approve")
            self.assertEqual(got, [{"op": "approve_voice", "n": 2, "decision": "deny"}, {"op": "approve_voice", "n": None, "decision": "approve"}])
            self.assertEqual(server.brain_approve_voice.__defaults__, (None,))
            for bad in ((0, "approve"), (100, "approve"), ("1", "approve"), (True, "approve"), (1, "maybe")):
                with self.assertRaises(ValueError):
                    server.brain_approve_voice(*bad)
            brain.SOCK_PATH = Path(d) / "missing.sock"
            self.assertFalse(server.brain_approve_voice(1, "approve")["ok"])               # 데몬 꺼짐: 실패 문장, 예외 없음
        finally:
            brain.SOCK_PATH = orig; srv.close()


class BrainSocketApproveId(unittest.TestCase):
    def test_id_is_sent_with_a_number_only_and_must_be_6_hex(self):
        import socket
        import tempfile
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        d = tempfile.mkdtemp(dir="/tmp"); path = Path(d) / "b.sock"; got = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(path)); srv.listen(2)

        def serve():
            for _ in range(2):
                c, _a = srv.accept(); got.append(json.loads(c.makefile("rb").readline()))
                c.sendall(b'{"type": "approve_voice", "ok": false, "say": "x"}\n'); c.close()
        threading.Thread(target=serve, daemon=True).start()
        orig = brain.SOCK_PATH; brain.SOCK_PATH = path
        try:
            server.brain_approve_voice(2, "approve", "0f3c9b")
            server.brain_approve_voice(None, "approve", "0f3c9b")                       # 번호 없으면 id 는 보내지 않는다
            self.assertEqual(got, [{"op": "approve_voice", "n": 2, "decision": "approve", "id": "0f3c9b"},
                                   {"op": "approve_voice", "n": None, "decision": "approve"}])
            for bad in ("0F3C9B", "12345", "0f3c9bz", "../abc", "０f3c9b"):
                with self.assertRaises(ValueError):
                    server.brain_approve_voice(2, "approve", bad)
        finally:
            brain.SOCK_PATH = orig; srv.close()


class BrainSocketApproveClick(unittest.TestCase):
    def test_line_sent_and_reply_sanitized(self):
        import socket
        import tempfile
        sys.path.insert(0, str(server.BRAIN_DIR))
        import brain
        d = tempfile.mkdtemp(dir="/tmp"); path = Path(d) / "b.sock"; got = []
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); srv.bind(str(path)); srv.listen(2)
        replies = ['{"type": "approve_click", "ok": false, "confirm": true, "nonce": "abcd1234ef", "say": "한 번 더\\n누르세요"}\n',
                   '{"type": "approve_click", "ok": true, "nonce": "bad nonce!", "say": "승인했어요"}\n']

        def serve():
            for rep in replies:
                c, _a = srv.accept(); got.append(json.loads(c.makefile("rb").readline())); c.sendall(rep.encode()); c.close()
        threading.Thread(target=serve, daemon=True).start()
        orig = brain.SOCK_PATH; brain.SOCK_PATH = path
        try:
            r1 = server.brain_approve_click("0f3c9b", "approve")
            r2 = server.brain_approve_click("0f3c9b", "deny", "abcd1234ef")
            self.assertEqual(got, [{"op": "approve_click", "id": "0f3c9b", "decision": "approve"},
                                   {"op": "approve_click", "id": "0f3c9b", "decision": "deny", "nonce": "abcd1234ef"}])
            self.assertEqual((r1["ok"], r1["nonce"], r1["say"], r1["confirm"]), (False, "abcd1234ef", "한 번 더 누르세요", True))
            self.assertNotIn("nonce", r2)                                           # 모양이 다른 nonce 는 돌려주지 않는다
            brain.SOCK_PATH = Path(d) / "missing.sock"
            with self.assertRaises(server.VoiceError):
                server.brain_approve_click("0f3c9b", "approve")
        finally:
            brain.SOCK_PATH = orig; srv.close()


class StartMutedFlag(unittest.TestCase):
    def test_flag_is_one_shot_regular_file_only(self):
        import tempfile
        d = Path(tempfile.mkdtemp(dir="/tmp"))
        f = d / "flag"
        self.assertFalse(server.consume_start_muted(f))                 # 없으면 False
        f.write_bytes(b""); self.assertTrue(server.consume_start_muted(f))
        self.assertFalse(f.exists())                                    # 한 번 쓰면 사라진다
        self.assertFalse(server.consume_start_muted(f))
        target = d / "t"; target.write_bytes(b""); link = d / "link"; link.symlink_to(target)
        self.assertFalse(server.consume_start_muted(link)); self.assertTrue(target.exists())   # 심볼릭 링크는 따라가지 않는다
        (d / "dir").mkdir(); self.assertFalse(server.consume_start_muted(d / "dir"))

    def test_muted_assistant_does_not_open_the_mic_on_start(self):
        sys.path.insert(0, str(server.HERE))
        import listener
        opened = []

        class E:
            open = False
            def start(self): opened.append(1)
            def stop(self): pass
            def alive(self): return False
        a = server.build_assistant(listener.Bus(), Fake, "stub", mic=False, sink_spec="null")
        a.ears = E(); a.muted = True; a.start()
        self.assertEqual(opened, []); self.assertEqual(a.bus.state["state"], "muted")
        a.shutdown()
        b = server.build_assistant(listener.Bus(), Fake, "stub", mic=False, sink_spec="null")
        b.ears = E(); b.start(); self.assertEqual(opened, [1]); b.shutdown()          # 음소거 아니면 평소처럼 연다


class HoloWhisperSocketTests(unittest.TestCase):
    """실제 사고: 늦게 끝나는 옛 서버가 새 서버의 whisper-holo.sock 을 지워 STT 가 조용히 공용 서버로 떨어졌다."""

    def setUp(self):
        import socket
        import tempfile
        self.socket = socket
        self.d = tempfile.mkdtemp(dir="/tmp")
        self.path = Path(self.d) / "h.sock"
        self.saved = (server.HOLO_SOCK, dict(server._holo))
        server.HOLO_SOCK = self.path
        server._holo.clear()
        self.listeners = []

    def tearDown(self):
        server.HOLO_SOCK = self.saved[0]
        server._holo.clear(); server._holo.update(self.saved[1])
        for s in self.listeners:
            s.close()

    def listen(self):
        s = self.socket.socket(self.socket.AF_UNIX, self.socket.SOCK_STREAM)
        s.bind(str(self.path)); s.listen(4)
        self.listeners.append(s)
        return s

    def test_old_server_shutdown_does_not_unlink_a_socket_it_does_not_own(self):
        self.listen()
        server._holo["ino"] = self.path.stat().st_ino + 12345      # 내 소켓이 아님(다른 서버가 만든 새 inode)
        server.stop_holo_whisper()
        self.assertTrue(self.path.exists())                           # 남의 소켓은 그대로

    def test_shutdown_unlinks_its_own_socket(self):
        self.listen()
        server._holo["ino"] = self.path.stat().st_ino
        server.stop_holo_whisper()
        self.assertFalse(self.path.exists())

    def test_start_reuses_a_live_socket_instead_of_unlinking_it(self):
        self.listen()
        orig = (server.shutil.which, server.subprocess.Popen)
        server.shutil.which = lambda _n: sys.executable
        server.subprocess.Popen = lambda *a, **k: (_ for _ in ()).throw(AssertionError("살아 있는 소켓이 있으면 새로 띄우지 않는다"))
        os_env = __import__("os").environ
        os_env["HOLODESK_WHISPER_MODEL"] = sys.executable
        try:
            self.assertTrue(server.start_holo_whisper())
            self.assertTrue(server._holo["reused"]); self.assertTrue(self.path.exists())
        finally:
            server.shutil.which, server.subprocess.Popen = orig
            os_env.pop("HOLODESK_WHISPER_MODEL", None)

    def test_supervisor_restarts_when_the_socket_file_is_gone(self):
        calls = []
        orig = server.start_holo_whisper
        server.start_holo_whisper = lambda: calls.append("start") or True
        try:
            self.assertFalse(self.path.exists())
            self.assertTrue(server.ensure_holo_whisper())
            self.assertEqual(calls, ["start"])                          # 소켓이 없으면 다시 띄운다
            self.listen(); calls.clear()
            self.assertTrue(server.ensure_holo_whisper()); self.assertEqual(calls, [])   # 살아 있으면 건드리지 않는다
        finally:
            server.start_holo_whisper = orig

    def test_sock_alive_distinguishes_live_stale_and_missing(self):
        self.assertFalse(server.sock_alive(self.path))
        s = self.listen(); self.assertTrue(server.sock_alive(self.path))
        s.close(); self.assertFalse(server.sock_alive(self.path))      # 파일만 남은 죽은 소켓


class NoDebug(unittest.TestCase):
    def test_debug_routes_are_404_unless_enabled(self):
        srv = server.Server(("127.0.0.1", 0), TOKEN, backends=Fake, tts_mode="stub", debug=False)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for path in ("/api/debug/inject", "/api/debug/state"):
                c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                c.request("POST", path, b"{}", {"Origin": f"http://127.0.0.1:{srv.server_address[1]}", server.TOKEN_HEADER: TOKEN})
                self.assertEqual(c.getresponse().status, 404); c.close()
        finally:
            srv.shutdown(); srv.server_close()


class RealDismiss(unittest.TestCase):
    """brain/reminders.py, brain/callreq.py 의 실제 코드를 임시 폴더로 돌려서 dismiss_item 이 큐를 바꾸는지 확인."""

    def test_reminder_and_request_dismiss(self):
        import datetime as dt
        sys.path.insert(0, str(server.BRAIN_DIR))
        import callreq
        import reminders as R
        with tempfile.TemporaryDirectory() as d:
            t = Path(d)
            keys = ("STATE_DIR", "STORE", "LOCKFILE", "VIEW", "HUD")
            saved = {k: getattr(R, k) for k in keys}
            csaved = {k: getattr(callreq, k) for k in ("STATE_DIR", "QUEUE", "HUD")}
            try:
                R.STATE_DIR, R.STORE, R.LOCKFILE = t, t / "r.jsonl", t / "r.lock"
                R.VIEW, R.HUD = t / "v.md", t / "rh.json"
                callreq.STATE_DIR, callreq.QUEUE, callreq.HUD = t, t / "c.jsonl", t / "ch.json"
                at = R.fmt_at(R.now_kst() + dt.timedelta(days=3))
                item, err = R.add(at, "테스트 알림")
                self.assertIsNotNone(item, err)
                self.assertEqual(len(R.pending()), 1)
                self.assertFalse(server.dismiss_item("reminder", at, "다른 사유")["ok"])
                self.assertTrue(server.dismiss_item("reminder", at, "테스트 알림")["ok"])
                self.assertEqual(len(R.pending()), 0)
                self.assertFalse(server.dismiss_item("reminder", at, "테스트 알림")["ok"])
                self.assertEqual(json.loads((t / "rh.json").read_text())["pending"], 0)  # HUD 도 갱신
                it = callreq.enqueue("병원 전화", "user")
                self.assertTrue(server.dismiss_item("request", it["ts"], "병원 전화")["ok"])
                self.assertEqual(callreq.pending(), [])
                self.assertEqual(json.loads((t / "ch.json").read_text())["pending"], 0)
            finally:
                for k, v in saved.items():
                    setattr(R, k, v)
                for k, v in csaved.items():
                    setattr(callreq, k, v)


    def test_callreq_lock_is_cross_process(self):
        """4 프로세스가 동시에 enqueue/mark_delivered 해도 항목이 사라지지 않는다 (call_requests.lock flock)."""
        import subprocess
        code = (
            "import sys, pathlib; sys.path.insert(0, BRAIN); import callreq\n"
            "t = pathlib.Path(sys.argv[1]); callreq.STATE_DIR = t; callreq.QUEUE = t / 'c.jsonl'; callreq.HUD = t / 'h.json'\n"
            "for i in range(25):\n"
            "    it = callreq.enqueue('p%s-%d' % (sys.argv[2], i), 'user', dedup=False)\n"
            "    if i % 5 == 0: callreq.mark_delivered([it['id']])\n"
        ).replace('BRAIN', repr(str(server.BRAIN_DIR)))
        with tempfile.TemporaryDirectory() as d:
            ps = [subprocess.Popen([sys.executable, "-c", code, d, str(n)]) for n in range(4)]
            for p in ps:
                self.assertEqual(p.wait(60), 0)
            lines = [json.loads(x) for x in (Path(d) / "c.jsonl").read_text().splitlines() if x.strip()]
            self.assertEqual(len(lines), 100)
            self.assertEqual(sum(1 for x in lines if x["delivered"]), 20)


if __name__ == "__main__":
    unittest.main()
