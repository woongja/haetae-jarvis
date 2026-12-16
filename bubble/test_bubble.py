#!/usr/bin/env python3
"""HaetaeBubble tests: a fake Holodesk drives the real Swift client code
through the binary's hidden --probe-* modes (env path overrides are honored only there).

Run: python3 bubble/test_bubble.py   (builds the app first if it is missing)
"""
import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# HAETAE_BUBBLE_APP: test a temp build instead of the installed app (default unchanged).
APP = Path(os.environ.get("HAETAE_BUBBLE_APP") or (Path.home() / ".openjarvis" / "bubble" / "HaetaeBubble.app"))
BIN = APP / "Contents" / "MacOS" / "HaetaeBubble"


def setUpModule():
    if not BIN.exists():
        env = dict(os.environ)
        if os.environ.get("HAETAE_BUBBLE_APP"):        # never overwrite the installed app from a temp-app run
            env["HAETAE_BUBBLE_DEST"] = str(APP.parent)
        subprocess.run([str(ROOT / "bin" / "haetae-bubble-build")], check=True, env=env)


def probe(args, env, timeout=25):
    e = {k: v for k, v in os.environ.items() if not k.startswith("HAETAE_BUBBLE_")}
    e.update(env)
    r = subprocess.run([str(BIN), *args], env=e, capture_output=True, text=True, timeout=timeout)
    return [ln for ln in r.stdout.splitlines() if ln.strip()]


class FakeHolo:
    """Minimal Holodesk: /api/events (SSE, token required) and /api/mute (token + Origin required)."""

    def __init__(self, events, token="tok-good", hud=None, hold=3):
        self.events, self.token, self.hud, self.hold = events, token, hud, hold
        self.hud_hits = []
        self.approve_posts = []
        self.click_failure = None
        self.nonce_n = 0
        self.posts = []
        self.estop_count = 2
        self.token_post_fail = False
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path not in ("/api/events", "/api/hud") or (self.path == "/api/hud" and outer.hud is None):
                    self.send_error(404)
                    return
                if self.path == "/api/hud":
                    outer.hud_hits.append(self.headers.get("X-Holodesk-Token"))
                if self.headers.get("X-Holodesk-Token") != outer.token:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                self.wfile.write(b": ping\n\n")
                for ev in (outer.hud if self.path == "/api/hud" else outer.events):
                    if isinstance(ev, (int, float)):
                        time.sleep(ev)
                        continue
                    self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode())
                    self.wfile.flush()
                    time.sleep(0.05)
                time.sleep(outer.hold)

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/approve_click":
                    outer.approve_posts.append({"body": body, "origin": self.headers.get("Origin"), "token": self.headers.get("X-Holodesk-Token")})
                    # canonical shape: {"id_hash","decision"[, "nonce"]}; extra keys -> 400 (like Holodesk)
                    code = 200
                    if set(body) - {"id_hash", "decision", "nonce"} or not {"id_hash", "decision"} <= set(body):
                        code, res = 400, {"ok": False, "say": "잘못된 요청"}
                    elif outer.click_failure == ("confirm" if "nonce" in body else "arm"):
                        res = {"ok": False, "say": "잠시 후 다시 눌러 주세요."}
                    elif "nonce" not in body:
                        outer.nonce_n += 1
                        # tasks.approve_click has not made a decision yet. Holodesk preserves ok=false.
                        res = {"ok": False, "say": "한 번 더 누르면 확정돼요", "confirm": True, "nonce": f"{outer.nonce_n:016x}"}
                    else:
                        ok = body.get("nonce") == f"{outer.nonce_n:016x}"
                        result = "거절했어요" if body["decision"] == "deny" else "승인했어요"
                        res = {"ok": ok, "say": f"1번 {result}" if ok else "확인 코드가 맞지 않아요"}
                    data = json.dumps(res, ensure_ascii=False).encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                base = f"http://127.0.0.1:{outer.port}"
                outer.posts.append({"path": self.path, "body": body, "origin": self.headers.get("Origin"),
                                    "token": self.headers.get("X-Holodesk-Token"), "host": self.headers.get("Host")})
                ok = (not outer.token_post_fail and self.headers.get("Origin") == base and self.headers.get("X-Holodesk-Token") == outer.token
                      and self.headers.get("Host") == f"127.0.0.1:{outer.port}")
                if self.path == "/api/estop":
                    data = json.dumps({"type": "estop", "ok": ok, "count": outer.estop_count}).encode()
                    self.send_response(503 if outer.estop_count is None else 200 if ok else 403)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path == "/api/live_pause":        # Holodesk: {"paused": bool} only; relays the daemon's flags
                    if ok and (set(body) != {"paused"} or not isinstance(body.get("paused"), bool)):
                        ok, res = False, {"error": "잘못된 요청"}
                    else:
                        res = {"type": "live_pause", "ok": True, "on": True, "paused": body.get("paused")} if ok else {"error": "origin"}
                    data = json.dumps(res).encode()
                    self.send_response(200 if ok else 403)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = json.dumps({"muted": True if body.get("on") is None else body["on"]} if ok else {"error": "origin"}).encode()
                self.send_response(200 if ok else 403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.dir = tempfile.mkdtemp(prefix="wbh")
        self.state = os.path.join(self.dir, "holodesk.json")
        self.write_state(token)

    def write_state(self, token):
        with open(self.state, "w") as f:
            json.dump({"port": self.port, "token": token, "pid": 1}, f)

    def close(self):
        self.httpd.shutdown()
        os.unlink(self.state)
        os.rmdir(self.dir)


SSE = [
    {"type": "snapshot", "state": "idle", "muted": False, "turns": [{"user": "비밀", "bot": "비밀"}], "tasks": [],
     "global": {"pending": [{"n": 1, "id": "abc123", "title": "t", "kind": "task"}, {"n": 2, "id": "abc124", "title": "u", "kind": "task"}], "needs_confirm": 2}},
    {"type": "level", "v": 0.3, "src": "mic"},
    {"type": "state", "state": "heard", "detail": "", "mic": True, "muted": False},
    {"type": "level", "v": 0.4, "src": "mic"},
    {"type": "state", "state": "speaking", "detail": "", "mic": True, "muted": False},
    {"type": "tasks", "tasks": [], "global": {"pending": [], "needs_confirm": 3}},
    {"type": "state", "state": "muted", "detail": "", "mic": False, "muted": True},
    {"type": "state", "state": "unavailable", "detail": "", "mic": False, "muted": False},
]


class HoloProtocol(unittest.TestCase):
    def stop_hold(self, *samples):
        # Milliseconds and held modifiers (control, option, coMmand, shift, fn, caps lock).
        args = ["--probe-estop", "hold", *(f"{ms}:{flags}" for ms, flags in samples)]
        return json.loads(probe(args, {})[-1])

    def test_estop_short_hold_cancels_progress(self):
        result = self.stop_hold((0, "com"), (399, "com"), (400, "com"), (999, "com"), (1000, ""))
        self.assertEqual(result, {"fired": [], "visible": [400, 999]})

    def test_estop_fires_once_at_one_second_or_first_poll_after(self):
        samples = [(ms, "com") for ms in range(0, 3050, 50)]
        result = self.stop_hold(*samples)
        self.assertEqual(result["fired"], [1000])
        self.assertEqual(result["visible"], list(range(400, 1000, 50)))
        self.assertEqual(self.stop_hold((0, "coml"), (999, "coml"), (1025, "coml"))["fired"], [1025])

    def test_estop_requires_uninterrupted_chord_without_shift_or_fn(self):
        for flags in ("co", "cm", "om", "coms", "comf"):
            with self.subTest(flags=flags):
                result = self.stop_hold((0, "com"), (900, flags), (2100, flags), (2200, "com"),
                                        (3199, "com"), (3200, "com"))
                self.assertEqual(result, {"fired": [3200], "visible": [3199]})

    def test_estop_rearms_only_after_all_three_are_up(self):
        for remaining in ("c", "o", "m", "coms", "comf"):
            with self.subTest(remaining=remaining):
                result = self.stop_hold((0, "com"), (1000, "com"), (1050, remaining),
                                        (1100, "com"), (2500, "com"), (2550, "s"),
                                        (3000, "com"), (3999, "com"), (4000, "com"))
                self.assertEqual(result, {"fired": [1000, 4000], "visible": [3999]})

    def test_estop_debounce_boundary_and_notices(self):
        result = json.loads(probe(["--probe-estop", "logic"], {})[-1])
        self.assertEqual(result["accepted"], [True, False, False, True, False, True])
        failure = "긴급 정지 — 정지 여부를 확인할 수 없어요"
        self.assertEqual(result["notices"], ["긴급 정지 — 2개 작업 멈춤", "정지할 작업이 없어요", failure, failure])

    def test_estop_debounces_and_clears_even_when_brain_down(self):
        for count, label in [(2, "긴급 정지 — 2개 작업 멈춤"), (0, "정지할 작업이 없어요"),
                             (None, "긴급 정지 — 정지 여부를 확인할 수 없어요")]:
            with self.subTest(count=count):
                fh = FakeHolo([], hud=[{"type": "turn_start"}, {"type": "subtitle", "text": "답변"}])
                fh.estop_count = count
                try:
                    out = probe(["--probe-estop"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
                finally:
                    fh.close()
                self.assertEqual([(p["path"], p["body"]) for p in fh.posts], [("/api/estop", {})])
                self.assertEqual(fh.approve_posts, [])
                self.assertEqual(json.loads(out[-1]), {"shown": True, "label": label, "subtitle": False, "overlay": False})

    def test_sse_states_and_pending(self):
        fh = FakeHolo(SSE)
        try:
            out = probe(["--probe-sse", "6"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        self.assertEqual(json.loads(out[0]), {"conn": True})
        evs = [json.loads(x) for x in out[1:]]
        self.assertEqual([e["type"] for e in evs], ["snapshot", "state", "state", "tasks", "state", "state"])  # level dropped
        self.assertEqual([e["orb"] for e in evs], ["idle", "listening", "speaking", "speaking", "muted", "offline"])
        self.assertEqual([e["pending"] for e in evs], [2, 2, 2, 3, 3, 3])

    def test_oversized_event_skips_only_that_event(self):
        evs_in = [SSE[0], {"type": "notice", "text": "x" * 4_200_000}, SSE[4]]
        fh = FakeHolo(evs_in)
        try:
            out = probe(["--probe-sse", "2"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        evs = [json.loads(x) for x in out[1:]]
        self.assertEqual([(e["type"], e["orb"]) for e in evs], [("snapshot", "idle"), ("state", "speaking")])

    def test_token_reread_after_401(self):
        fh = FakeHolo(SSE[:1])
        fh.write_state("stale")          # Holodesk restarted with a new token: first try gets 401
        threading.Timer(0.5, fh.write_state, args=("tok-good",)).start()
        try:
            out = probe(["--probe-sse", "1"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            time.sleep(0.6)
            fh.close()
        self.assertIn('{"conn":true}', out)
        self.assertEqual(json.loads(out[-1])["pending"], 2)

    def test_mute_toggle_and_set(self):
        fh = FakeHolo([])
        try:
            t = probe(["--probe-mute", "toggle"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
            off = probe(["--probe-mute", "off"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        self.assertEqual(t, ["MUTE true"])
        self.assertEqual(off, ["MUTE false"])
        self.assertEqual([p["body"] for p in fh.posts], [{}, {"on": False}])
        self.assertTrue(all(p["origin"] == f"http://127.0.0.1:{fh.port}" and p["token"] == "tok-good" for p in fh.posts))

    def test_live_pause_posts_like_mute(self):
        """Live companion T1 pause: POST /api/live_pause {"paused": bool} with token + Origin; nil on failure."""
        fh = FakeHolo([])
        try:
            p = probe(["--probe-live", "pause"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
            r = probe(["--probe-live", "resume"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
            fh.token_post_fail = True
            bad = probe(["--probe-live", "pause"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        self.assertEqual(p, ["LIVE on=true paused=true"])
        self.assertEqual(r, ["LIVE on=true paused=false"])
        self.assertEqual(bad, ["LIVE null"])
        self.assertEqual([(x["path"], x["body"]) for x in fh.posts],
                         [("/api/live_pause", {"paused": True}), ("/api/live_pause", {"paused": False}), ("/api/live_pause", {"paused": True})])
        self.assertTrue(all(x["origin"] == f"http://127.0.0.1:{fh.port}" and x["token"] == "tok-good" for x in fh.posts))

    def test_sse_live_flags(self):
        """global.live from Holodesk (snapshot/tasks) -> HoloStatus flags; paused only counts while on."""
        ev = [{"type": "snapshot", "state": "idle", "muted": False, "tasks": [], "global": {"pending": [], "live": {"on": True, "paused": True}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": True, "paused": False}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": False, "paused": True}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": "yes", "paused": True, "title": "x"}}},
              # L1b T2: "watching" (talking ring active) counts only while on and not paused
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": True, "paused": False, "watching": True}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": True, "paused": True, "watching": True}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "live": {"on": False, "paused": False, "watching": True}}}]
        fh = FakeHolo(ev)
        try:
            out = probe(["--probe-sse", "7"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        rows = [json.loads(x) for x in out if x.startswith("{") and "type" in x]
        self.assertEqual([(r["live_on"], r["live_paused"], r["live_watching"]) for r in rows],
                         [(True, True, False), (True, False, False), (False, False, False), (False, False, False),
                          (True, False, True), (True, True, False), (False, False, False)])

    def test_sse_act_flags(self):
        """global.act (L2a acting) -> HoloStatus flags + the fixed step line; nothing else is read from it."""
        ev = [{"type": "snapshot", "state": "idle", "muted": False, "tasks": [], "global": {"pending": [], "act": {"on": True, "paused": False, "step": "Notes: 클릭"}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "act": {"on": True, "paused": True, "step": "Notes: 입력"}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "act": {"on": False, "paused": True, "step": "x"}}},
              {"type": "tasks", "tasks": [], "global": {"pending": [], "act": {"on": True, "step": "a\u0007b\n" + "c" * 60}}},
              {"type": "tasks", "tasks": [], "global": {"pending": []}}]
        fh = FakeHolo(ev)
        try:
            out = probe(["--probe-sse", "5"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        rows = [json.loads(x) for x in out if x.startswith("{") and "type" in x]
        self.assertEqual([(r["acting"], r["act_paused"], r["act_step"]) for r in rows],
                         [(True, False, "Notes: 클릭"), (True, True, "Notes: 입력"), (False, False, ""),
                          (True, False, "ab " + "c" * 37), (False, False, "")])

    def test_click_toggles_mute(self):
        """Real UI, one synthetic click: instant 'muted', POST {"on": true} with token+Origin, then reconciled."""
        snap = dict(SSE[0], state="idle", muted=False)
        fh = FakeHolo([snap])
        try:
            out = probe(["--probe-click"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})
        finally:
            fh.close()
        r = json.loads(out[-1])
        self.assertEqual((r["state"], r["optimistic"], r["after"]), ("idle", "muted", "muted"))
        self.assertEqual([p["body"] for p in fh.posts], [{"on": True}])
        self.assertEqual(fh.posts[0]["origin"], f"http://127.0.0.1:{fh.port}")
        self.assertEqual(fh.posts[0]["token"], "tok-good")

    def test_click_unmutes_and_reverts_on_failure(self):
        snap = dict(SSE[0], state="muted", muted=True)
        fh = FakeHolo([snap])
        try:
            ok = json.loads(probe(["--probe-click"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})[-1])
            fh.token_post_fail = True
            bad = json.loads(probe(["--probe-click"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state})[-1])
        finally:
            fh.close()
        self.assertEqual((ok["state"], ok["optimistic"], ok["after"]), ("muted", "idle", "idle"))
        self.assertEqual((bad["state"], bad["optimistic"], bad["after"]), ("muted", "idle", "muted"))   # reverted
        self.assertEqual(fh.posts[0]["body"], {"on": False})

    def test_click_when_holodesk_down_does_nothing(self):
        d = tempfile.mkdtemp(prefix="wbh")
        r = json.loads(probe(["--probe-click"], {"HAETAE_BUBBLE_HOLO_STATE": os.path.join(d, "missing.json")})[-1])
        os.rmdir(d)
        self.assertEqual((r["state"], r["optimistic"], r["after"]), ("offline", "offline", "offline"))

    def test_screen_seen_flash(self):
        """The eye's Darwin notification shows "자비스가 화면을 봤어요" for 2.5 s, then hides it."""
        with tempfile.TemporaryDirectory() as d:
            r = json.loads(probe(["--probe-flash"], {"HAETAE_BUBBLE_HOLO_STATE": os.path.join(d, "missing.json")})[-1])
        self.assertEqual(r, {"shown": True, "label": "자비스가 화면을 봤어요", "hidden_after": True})

    def test_holodesk_down(self):
        d = tempfile.mkdtemp(prefix="wbh")
        out = probe(["--probe-mute"], {"HAETAE_BUBBLE_HOLO_STATE": os.path.join(d, "missing.json")})
        os.rmdir(d)
        self.assertEqual(out, ["MUTE null"])


# Schema as built by holo-touch-builder (holodesk/server.py /api/hud).
HUD_TASKS = {"type": "tasks", "pending": [{"n": 1, "title": "메일 보내기", "kind": "send"}, {"n": 2, "title": "결제", "kind": "payment"}],
             "tasks": [{"id": "t-1", "title": "비공개 작업", "next": "", "status": "running", "private": True, "elapsed_s": 12},
                       {"id": "t-2", "title": "리서치\u0007 정리", "next": "자료 3개 요약", "status": "needs_confirm", "status_ko": "승인 필요",
                        "private": False, "elapsed_s": 40},
                       {"id": "t-3", "title": "비밀 제목", "next": "비밀 다음", "status": "running", "private": True}]}
HELLO = {"type": "hello", "state": "idle", "muted": False, "tasks": [], "pending": []}


class Hud(unittest.TestCase):
    def run_hud(self, events, hud, env=None):
        fh = FakeHolo(events, hud=hud, hold=6)
        try:
            out = probe(["--probe-hud"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state, **(env or {})})
        finally:
            fh.close()
        self.assertEqual(fh.hud_hits[:1], ["tok-good"])
        return [json.loads(x) for x in out if x.startswith("{")], "\n".join(out)

    def test_flow_show_then_hide(self):
        hud = [0.4, HELLO, {"type": "wake", "t": 1}, {"type": "turn_start", "t": 1},
               {"type": "subtitle", "role": "user", "text": "오늘 날씨 어때", "seq": 1, "dim": True},
               {"type": "subtitle", "role": "assistant", "text": "맑고\u0000 기온은 " + "아주 " * 30, "seq": 2},
               {"type": "subtitle", "role": "assistant", "text": "5도예요.", "seq": 3},
               {"type": "card", "lines": ["서울 맑음, 5°C", "미세먼지 보통", "", "a", "b", "c"]},
               HUD_TASKS, 1.7, {"type": "subtitle_end"}, {"type": "turn_end", "t": 2}]   # end after t1
        (t1, t2), raw = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["subtitle"], t1["summary_pill"], t1["info"]), (True, True, True))   # redesign: idle pill, no card
        self.assertEqual((t1["tasks"], t1["overlay"]), (False, False))
        self.assertTrue(t1["subtitle_text"].endswith("5도예요."))              # sentences accumulate, tail kept
        self.assertLessEqual(len(t1["subtitle_text"]), 160)
        self.assertNotIn("\u0000", t1["subtitle_text"])
        self.assertEqual(t1["user"], "오늘 날씨 어때")
        self.assertEqual(t1["task_titles"], ["비공개 작업", "리서치 정리", "비공개 작업"])   # private: never the title
        self.assertEqual(t1["pending"], 2)                                    # pending list -> count
        self.assertEqual(t1["info_lines"], ["서울 맑음, 5°C", "미세먼지 보통", "a", "b"])  # <=4, empty dropped
        self.assertTrue(t1["click_through"])
        self.assertFalse(t1["key"])
        self.assertNotIn("비밀", raw)
        self.assertEqual((t2["subtitle"], t2["tasks"], t2["info"]), (False, False, False))   # faded + released
        self.assertEqual(t2["info_lines"], [])                                # card cleared with the panels

    def test_next_turn_clears_card(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "card", "lines": ["첫 답 요약"]},
               {"type": "subtitle_end"}, {"type": "turn_start", "t": 2},
               {"type": "subtitle", "role": "assistant", "text": "두 번째 답", "seq": 1}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["info"], t1["info_lines"]), (False, []))
        self.assertEqual((t1["subtitle"], t1["subtitle_text"]), (True, "두 번째 답"))

    def test_muted_shows_tasks_only(self):
        # mute comes from this channel (hello/state); the /api/events side says unmuted on purpose
        hud = [0.4, dict(HELLO, state="muted", muted=True), {"type": "wake", "t": 1}, {"type": "turn_start", "t": 1},
               {"type": "subtitle", "role": "assistant", "text": "말", "seq": 1}, {"type": "card", "lines": ["x"]}, HUD_TASKS]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["subtitle"], t1["summary_pill"], t1["info"]), (False, True, False))

    def test_state_event_unmutes(self):
        hud = [0.4, dict(HELLO, state="muted", muted=True), {"type": "state", "state": "idle", "muted": False},
               {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "이제 들려요", "seq": 1}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["subtitle"], t1["subtitle_text"]), (True, "이제 들려요"))


class HolodeskVisible(unittest.TestCase):
    run_hud = Hud.run_hud

    def test_visible_page_suppresses_subtitle_only(self):
        hud = [0.4, dict(HELLO, holodesk_visible=True), {"type": "turn_start", "t": 1},
               {"type": "subtitle", "role": "assistant", "text": "중복 자막", "seq": 1},
               {"type": "card", "kind": "text", "rows": [["요약"]]}, HUD_TASKS]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["subtitle"], t1["summary_pill"], t1["info"]), (False, True, True))

    def test_page_becomes_visible_hides_bar_and_back(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "a", "seq": 1},
               {"type": "state", "state": "speaking", "muted": False, "holodesk_visible": True},
               {"type": "subtitle", "role": "assistant", "text": "b", "seq": 2}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertFalse(t1["subtitle"])
        hud = [0.4, dict(HELLO, holodesk_visible=True), {"type": "state", "state": "idle", "muted": False, "holodesk_visible": False},
               {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "다시 보임", "seq": 1}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual((t1["subtitle"], t1["subtitle_text"]), (True, "다시 보임"))


class PixelSubtitleBox(unittest.TestCase):
    """The retro pixel box stays selectable (menu / HAETAE_BUBBLE_SUBTITLE=pixel in probes)."""
    def run_hud(self, events, hud, env=None):
        return Hud.run_hud(self, events, hud, env={"HAETAE_BUBBLE_SUBTITLE": "pixel", **(env or {})})

    def test_bundled_font_and_license(self):
        res = APP / "Contents" / "Resources" / "fonts"
        self.assertTrue((res / "Galmuri11.ttf").exists())
        self.assertIn("SIL Open Font License, Version 1.1", (res / "LICENSE-Galmuri.txt").read_text())
        import hashlib
        self.assertEqual(hashlib.sha256((res / "Galmuri11.ttf").read_bytes()).hexdigest(),
                         "e24256f42e43713d2ea086a1e1669d78b968f5b3cc547e5c157f0606ffa5def1")
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "안녕", "seq": 1}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertEqual(t1["pixel_font"], "Galmuri11-Regular")            # the bundled font is the one in use

    def test_typewriter_reveals_progressively(self):
        long = "가나다라마바사아자차카타파하" * 8                              # 112 chars
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, 1.45, {"type": "subtitle", "role": "assistant", "text": long, "seq": 1}]
        (t1, t2), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud, env={"HAETAE_BUBBLE_PROBE_LINGER": "9"})
        self.assertTrue(t1["subtitle"])
        self.assertTrue(long.startswith(t1["subtitle_shown"]))
        self.assertLess(len(t1["subtitle_shown"]), len(long))              # still typing at t1
        self.assertEqual(t2["subtitle_shown"], long)                       # fully revealed later
        self.assertFalse(t2["arrow"])                                      # no end yet -> no ▼

    def test_arrow_blinks_after_speech_end(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "user", "text": "날씨", "seq": 1, "dim": True},
               {"type": "subtitle", "role": "assistant", "text": "맑아요.", "seq": 2}, {"type": "subtitle_end"}]
        (t1, t2), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud, env={"HAETAE_BUBBLE_PROBE_LINGER": "1.8"})
        self.assertEqual((t1["subtitle"], t1["arrow"], t1["subtitle_shown"], t1["user"]), (True, True, "맑아요.", "날씨"))
        self.assertFalse(t2["subtitle"])                                   # faded after the linger

    def test_presence_event_hides_box(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "a", "seq": 1},
               {"type": "presence", "holodesk_visible": True}, {"type": "subtitle", "role": "assistant", "text": "b", "seq": 2}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud)
        self.assertFalse(t1["subtitle"])


class FloatSubtitle(unittest.TestCase):
    """Default subtitle (2026-12-14): box-less floating text, the user's words dim above."""
    run_hud = Hud.run_hud

    def test_close_follows_first_visible_line(self):
        hud = [0.3, HELLO, {"type": "turn_start", "t": 1},
               {"type": "subtitle", "role": "user", "text": "질문", "seq": 1},
               {"type": "subtitle", "role": "assistant", "text": "안녕", "seq": 2},
               1.9, {"type": "subtitle", "role": "assistant", "text": "가나다라마바사" * 7, "seq": 3}]
        (first, second), _ = self.run_hud([SSE[0]], hud)
        short, wrapped = first["subtitle_close"], second["subtitle_close"]
        for rect in (short, wrapped):
            self.assertGreaterEqual(min(rect["width"], rect["height"]), 24)
            self.assertAlmostEqual(rect["gap"], 6, delta=1)
            self.assertAlmostEqual(rect["dy"], 0, delta=1)
        self.assertTrue(15 < short["dx"] < 45)   # two centred syllables, well inside the panel
        self.assertGreater(wrapped["dx"], short["dx"] + 80)
        self.assertGreater(wrapped["y"], short["y"] + 15)

    def test_default_style_typewriter_and_user_line(self):
        long = "가나다라마바사아자차카타파하" * 8
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "user", "text": "날씨", "seq": 1, "dim": True},
               1.0, {"type": "subtitle", "role": "assistant", "text": long, "seq": 2}]
        (t1, t2), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud, env={"HAETAE_BUBBLE_PROBE_LINGER": "9"})
        self.assertEqual(t1["subtitle_style"], "float")
        self.assertTrue(t1["subtitle"])
        self.assertEqual(t1["subtitle_user"], "날씨")                       # user line, smaller and dimmer, above
        self.assertTrue(long.startswith(t1["subtitle_shown"]))
        self.assertLess(len(t1["subtitle_shown"]), len(long))              # typewriter still running
        self.assertEqual(t2["subtitle_shown"], long)
        self.assertTrue(t1["click_through"])
        self.assertFalse(t1["key"])

    def test_end_mark_then_fade(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "맑아요.", "seq": 1},
               {"type": "subtitle_end"}]
        (t1, t2), _ = self.run_hud([dict(SSE[0], state="idle", muted=False)], hud, env={"HAETAE_BUBBLE_PROBE_LINGER": "1.8"})
        self.assertEqual((t1["subtitle"], t1["arrow"], t1["subtitle_shown"]), (True, True, "맑아요."))
        self.assertFalse(t2["subtitle"])


def _task(i, title, status="running", elapsed=100, pct=None, private=False):
    return {"id": f"t-{i}", "title": title, "status": status, "elapsed_s": elapsed, "private": private,
            "progress": {"step": "단계", "pct": pct}}


class HudItems(unittest.TestCase):
    """HUD upgrade 2026-12-09: pills, taint chip, compare/summary cards, card timing."""
    run_hud = Hud.run_hud
    IDLE = [dict(SSE[0], state="idle", muted=False)]

    # 1. idle pills (redesign 2026-12-14)
    def test_summary_pill_average_and_profile_chip(self):
        tasks = {"type": "tasks", "pending": [{"n": 1, "title": "x", "kind": "send"}], "tasks": [
            _task(1, "아주 긴 제목의 첫 번째 리서치 작업", elapsed=300, pct=40), _task(2, "요약", elapsed=20),
            _task(3, "비밀 제목", private=True, elapsed=5, pct=70), _task(4, "끝난 일", status="done")]}
        (t1, _), raw = self.run_hud(self.IDLE, [0.4, HELLO, tasks])
        self.assertEqual((t1["overlay"], t1["tasks"]), (False, False))         # idle: pills only, no card pop-up
        self.assertTrue(t1["summary_pill"])
        self.assertEqual(t1["summary_text"], "작업 3개 진행 중 · 평균 55%")     # 3 running; average of the known pct (40, 70)
        self.assertEqual((t1["profile_chip"], t1["status_chip"]), ("Private +2", "Private +2"))   # most sensitive first
        self.assertTrue(t1["status_pill"])
        self.assertTrue(t1["approval_pill"])                                 # ineligible item: pill only, text path
        self.assertEqual(t1["approval_pill_text"], "x 승인 대기 · 문자·전화로 승인해 주세요")
        self.assertTrue(t1["pills_take_clicks"] and t1["status_pill_takes_clicks"])
        self.assertFalse(t1["pills_key"] or t1["status_pill_key"] or t1["key"])   # never focused
        self.assertTrue(t1["click_through"])                                 # everything else lets clicks through
        self.assertNotIn("비밀", raw)

    def test_profile_chip_order(self):
        def chip(ts):
            (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "tasks", "pending": [], "tasks": ts}])
            return t1["profile_chip"]
        self.assertEqual(chip([dict(_task(1, "a"), profile="web"), dict(_task(2, "b"), profile="dev"),
                               dict(_task(3, "c"), profile="browser")]), "Browser +2")
        self.assertEqual(chip([_task(1, "a")]), "Active")                     # no profile in the feed: web
        self.assertEqual(chip([dict(_task(1, "a"), profile="app"), dict(_task(2, "b"), profile="zzz")]), "App +1")
        self.assertEqual(chip([_task(1, "a", status="done")]), "")            # nothing running: no chip

    def test_summary_pill_click_opens_task_card_then_auto_collapses(self):
        tasks = {"type": "tasks", "pending": [], "tasks": [
            _task(1, "리서치", pct=40), dict(_task(2, "비밀 제목", private=True, pct=70), progress={"step": "메일 읽는 중", "pct": 70}),
            _task(3, "요약", elapsed=30), _task(4, "넷째")]}
        fh = FakeHolo(self.IDLE, hud=[0.3, HELLO, tasks], hold=6)
        try:
            out = probe(["--probe-approve"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state, "HAETAE_BUBBLE_PROBE_SCRIPT": "summary",
                                              "HAETAE_BUBBLE_PROBE_OVERLAY_IDLE": "1.0"})
        finally:
            fh.close()
        t0, t1, _, t3 = [json.loads(x) for x in out if x.startswith("{")]
        self.assertEqual((t0["overlay"], t0["summary_pill"]), (False, True))
        self.assertEqual((t1["overlay"], t1["overlay_reason"], t1["tasks"], t1["summary_pill"]), (True, "pill", True, False))
        rows = t1["task_rows"]
        self.assertEqual(len(rows), 3)                                       # up to 3 rows
        self.assertEqual((rows[0]["title"], rows[0]["pct"], rows[0]["bar"], rows[0]["icon"]), ("리서치", "40%", "pct", "globe"))
        self.assertEqual((rows[1]["title"], rows[1]["summary"], rows[1]["bar"], rows[1]["icon"]), ("메일·일정 작업", "", "shimmer", "lock.fill"))
        self.assertEqual(rows[2]["eta"], "30초째")                           # no ETA in the feed: elapsed
        self.assertTrue(t1["task_card_click_through"] and t1["overlay_frame"] and t1["frame_click_through"])
        self.assertFalse(t1["key"])
        self.assertEqual(fh.approve_posts, [])
        self.assertNotIn("비밀", "\n".join(out))
        self.assertEqual((t3["overlay"], t3["tasks"], t3["summary_pill"]), (False, False, True))   # 1 s without changes: collapsed

    def test_status_pill_click_expands(self):
        fh = FakeHolo(self.IDLE, hud=[0.3, HELLO, {"type": "tasks", "pending": [], "tasks": [_task(1, "하나")]}], hold=6)
        try:
            out = probe(["--probe-approve"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state, "HAETAE_BUBBLE_PROBE_SCRIPT": "status"})
        finally:
            fh.close()
        t0, t1 = [json.loads(x) for x in out if x.startswith("{")][:2]
        self.assertEqual((t0["overlay"], t1["overlay"], t1["tasks"]), (False, True, True))
        self.assertEqual(fh.approve_posts, [])

    def test_task_done_flashes_overlay(self):
        t = _task(1, "리서치", pct=40)
        (t1, t2), _ = self.run_hud(self.IDLE, [0.4, dict(HELLO, tasks=[t]), {"type": "tasks", "pending": [], "tasks": [dict(t, status="done")]}])
        self.assertEqual((t1["overlay"], t1["overlay_reason"], t1["tasks"], t1["overlay_dim"]), (True, "flash", True, False))
        self.assertEqual(t1["task_rows"][0]["pct"], "완료")
        self.assertEqual((t2["overlay"], t2["tasks"]), (False, False))        # 3 s later it is gone
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "tasks", "pending": [], "tasks": [dict(t, status="done")]}])
        self.assertFalse(t1["overlay"])                                      # already done when first seen: no flash

    def test_small_screen_pills_never_overlap_approval_card(self):
        tasks = {"type": "tasks", "tasks": [_task(i, f"작업{i}", elapsed=10 * i) for i in range(1, 7)],
                 "pending": [{"n": 1, "id": "a1b2c3", "title": "메일", "kind": "send", "one_click": True, "body": "\n".join(["본문"] * 30)}]}
        fh = FakeHolo(self.IDLE, hud=[0.3, HELLO, tasks], hold=6)
        try:
            out = probe(["--probe-approve"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state, "HAETAE_BUBBLE_PROBE_SCRIPT": "none",
                                              "HAETAE_BUBBLE_PROBE_SCREEN": "1280,720"})
        finally:
            fh.close()
        r = json.loads([x for x in out if x.startswith("{")][-1])
        self.assertTrue(r["approval"] and r["tasks"])
        self.assertGreaterEqual(r["task_frame"][0], r["approval_frame"][1])   # task panel bottom above the approval card top
        self.assertLessEqual(r["task_frame"][1], 720)

    # 2b. live companion pause indicator on the status pill (flag from /api/events global.live)
    def test_status_pill_shows_live_paused(self):
        sse = [dict(self.IDLE[0], **{"global": {"pending": [], "live": {"on": True, "paused": True}}})] + list(self.IDLE[1:])
        (t1, _), _ = self.run_hud(sse, [0.4, HELLO])
        self.assertTrue(t1["status_pill"])
        self.assertEqual((t1["live_on"], t1["live_paused"]), (True, True))
        self.assertTrue(t1["status_line"].endswith(" · 화면 인식 멈춤"), t1["status_line"])
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO])
        self.assertEqual((t1["live_on"], t1["live_paused"]), (False, False))
        self.assertNotIn("화면 인식", t1["status_line"])
        self.assertEqual(t1["glow_mode"], "off")
        # L2a acting: the pill shows the fixed step line and the aurora turns "acting"; paused acting shows the
        # resume hint and releases the aurora; acting wins over the live-log suffixes
        sse = [dict(self.IDLE[0], **{"global": {"pending": [], "live": {"on": True, "paused": True},
                                                 "act": {"on": True, "paused": False, "step": "Notes: 클릭"}}})] + list(self.IDLE[1:])
        (t1, _), _ = self.run_hud(sse, [0.4, HELLO])
        self.assertEqual((t1["acting"], t1["act_paused"], t1["act_step"]), (True, False, "Notes: 클릭"))
        self.assertTrue(t1["status_line"].endswith(" · 앱 조작 중: Notes: 클릭"), t1["status_line"])
        self.assertEqual(t1["glow_mode"], "acting")
        sse = [dict(self.IDLE[0], **{"global": {"pending": [], "act": {"on": True, "paused": True, "step": "Notes: 입력"}}})] + list(self.IDLE[1:])
        (t1, _), _ = self.run_hud(sse, [0.4, HELLO])
        self.assertTrue(t1["status_line"].endswith(' · 앱 조작 멈춤 ("계속"으로 재개)'), t1["status_line"])
        self.assertEqual(t1["glow_mode"], "off")
        # L1b T2: steady "보는 중" while the talking ring is active (no per-frame flash); paused wins over it
        sse = [dict(self.IDLE[0], **{"global": {"pending": [], "live": {"on": True, "paused": False, "watching": True}}})] + list(self.IDLE[1:])
        (t1, _), _ = self.run_hud(sse, [0.4, HELLO])
        self.assertEqual((t1["live_on"], t1["live_paused"], t1["live_watching"]), (True, False, True))
        self.assertTrue(t1["status_line"].endswith(" · 보는 중"), t1["status_line"])
        sse = [dict(self.IDLE[0], **{"global": {"pending": [], "live": {"on": True, "paused": True, "watching": True}}})] + list(self.IDLE[1:])
        (t1, _), _ = self.run_hud(sse, [0.4, HELLO])
        self.assertEqual(t1["live_watching"], False)
        self.assertTrue(t1["status_line"].endswith(" · 화면 인식 멈춤"), t1["status_line"])

    # 2. taint chip
    def test_taint_chip(self):
        ev = {"type": "tasks", "pending": [], "tasks": [], "taint": {"on": True, "turns_left": 2}}
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, ev])
        self.assertEqual(t1["taint_chip"], "외부 글 읽음 · 2턴 제한")
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, dict(HELLO, taint={"on": True, "turns_left": 1}), dict(ev, taint={"on": False, "turns_left": 0})])
        self.assertEqual(t1["taint_chip"], "")

    # 3. compare card
    def test_compare_card(self):
        card = {"type": "card", "kind": "compare", "title": "노트북", "rows": [["항목", "에어", "그램"], ["가격", "169만", "149만"]]}
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, card])
        self.assertEqual((t1["info"], t1["info_kind"]), (True, "compare"))
        self.assertTrue({"항목", "에어", "149만"} <= set(t1["info_text"]))
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, dict(card, rows=[["a", "b", "c", "d"], ["1", "2", "3", "4"]])])
        self.assertFalse(t1["info"])                                         # 4 columns: no card

    def test_compare_column_numbers(self):
        card = {"type": "card", "kind": "compare", "title": "노트북", "rows": [["항목", "에어", "그램"], ["가격", "169만", "149만"]]}
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, card])
        self.assertEqual(t1["info_header"], ["항목", "[1] 에어", "[2] 그램"])
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, dict(card, rows=[["A안", "B안", "C안"], ["1", "2", "3"]])])
        self.assertEqual(t1["info_header"], ["[1] A안", "[2] B안", "[3] C안"])

    # 4. summary card
    def test_summary_card_shows_even_mid_turn(self):
        card = {"type": "card", "kind": "summary", "title": "자료 조사", "rows": [["상태", "완료"], ["걸린 시간", "3분"], ["결과 파일", "2개"]]}
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "turn_start", "t": 1}, card])
        self.assertEqual((t1["info"], t1["info_kind"]), (True, "summary"))
        self.assertIn("완료", t1["info_text"])

    # 5. card timing
    def test_card_waits_for_speech_start(self):
        card = {"type": "card", "kind": "text", "rows": [["요약"]]}
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "turn_start", "t": 1}, card])
        self.assertEqual((t1["info"], t1["held_card"]), (False, True))       # answer card held until TTS starts
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "turn_start", "t": 1}, card,
                                              {"type": "state", "state": "speaking", "muted": False}])
        self.assertEqual((t1["info"], t1["held_card"]), (True, False))
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "turn_start", "t": 1},
                                              {"type": "subtitle", "role": "assistant", "text": "네", "seq": 1}, card])
        self.assertTrue(t1["info"])                                          # already speaking: at once
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, {"type": "turn_start", "t": 1}, card, {"type": "turn_end", "t": 2}])
        self.assertTrue(t1["info"])                                          # no TTS: at the answer's end


class WorkingGlow(unittest.TestCase):
    run_hud = Hud.run_hud
    IDLE = [dict(SSE[0], state="idle", muted=False)]

    def test_modes_follow_state_and_release(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "state", "state": "thinking", "muted": False},
               2.0, {"type": "state", "state": "idle", "muted": False}]
        (t1, t2), _ = self.run_hud(self.IDLE, hud)
        self.assertEqual((t1["glow"], t1["glow_mode"], t1["glow_panels"]), (True, "thinking", 4))   # aurora: 4 edge strips
        self.assertTrue(t1["glow_click_through"])
        self.assertFalse(t1["glow_key"])
        fr = t1["glow_frames"]                                              # [x, y, w, h]: left, right, bottom, top
        self.assertEqual(fr[0][2], fr[1][2])
        self.assertGreater(fr[0][2], 100)                                   # strip thickness (pt)
        self.assertEqual(fr[2][3], fr[0][2])
        self.assertLess(fr[0][2], fr[2][2] / 4)                             # thin strips, never a screen-sized panel
        self.assertEqual((t1["glow_bands"], t1["glow_blobs"]), (8, 8))      # 2 soft bands + 2 drifting blobs per edge
        if not t1["glow_reduce_motion"]:
            self.assertTrue(t1["glow_drift"] and t1["glow_hum"])            # aurora drift + hum
        self.assertEqual(t1["glow_color"], [56, 189, 248])                  # thinking: sky / violet
        self.assertEqual((t2["glow"], t2["glow_mode"], t2["glow_panels"]), (False, "off", 0))   # idle: released

    def test_searching_and_speaking(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "state", "state": "searching", "muted": False}]
        (t1, _), _ = self.run_hud(self.IDLE, hud)
        self.assertEqual((t1["glow_mode"], t1["glow_color"]), ("searching", [56, 189, 248]))
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "잠시만요.", "seq": 1}]
        (t1, _), _ = self.run_hud(self.IDLE, hud)
        self.assertEqual((t1["glow_mode"], t1["glow_color"]), ("speaking", [255, 154, 77]))   # answering -> orange #ff9a4d
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "turn_end", "t": 2}]
        (t1, _), _ = self.run_hud(self.IDLE, hud)
        self.assertEqual((t1["glow"], t1["glow_panels"]), (False, 0))

    def test_listening_follows_mic_level(self):
        events = [dict(SSE[0], state="idle", muted=False), {"type": "state", "state": "listening", "muted": False}] + \
                 [{"type": "level", "v": 0.6, "src": "mic"} for _ in range(20)]
        (t1, _), _ = self.run_hud(events, [0.2, HELLO])
        self.assertEqual((t1["glow_mode"], t1["glow_color"]), ("listening", [76, 141, 255]))   # #4c8dff
        self.assertGreater(t1["glow_level"], 0.5)
        self.assertTrue(0.25 <= t1["glow_amp"] <= 0.85)                      # clamped, normalised
        self.assertLessEqual(t1["glow_width_scale"], 1.0)

    def test_quiet_and_loud_sources_similar_size(self):
        amps = []
        for gain in (0.15, 0.9):
            events = [dict(SSE[0], state="idle", muted=False), {"type": "state", "state": "speaking", "muted": False}] + \
                     [{"type": "level", "v": gain * (0.5 + 0.5 * ((i * 7) % 10) / 10), "src": "tts"} for i in range(30)]
            (t1, _), _ = self.run_hud(events, [0.2, HELLO])
            amps.append(t1["glow_amp"])
        self.assertLess(abs(amps[0] - amps[1]), 0.2, amps)                  # rolling-peak normalisation
        self.assertEqual(t1["glow_max_frac"], 0.11)

    def test_muted_still_shows(self):
        hud = [0.4, dict(HELLO, state="muted", muted=True), {"type": "turn_start", "t": 1},
               {"type": "state", "state": "thinking", "muted": True}]
        (t1, _), _ = self.run_hud([dict(SSE[0], state="muted", muted=True)], hud)
        self.assertEqual(t1["glow_mode"], "thinking")

    def test_thinking_again_after_filler(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "assistant", "text": "찾아볼게요.", "seq": 1},
               {"type": "state", "state": "speaking", "muted": False}, {"type": "state", "state": "thinking", "muted": False}]
        (t1, _), _ = self.run_hud(self.IDLE, hud)
        self.assertEqual(t1["glow_mode"], "thinking")

    def test_background_task_alone_shows_nothing(self):
        (t1, _), _ = self.run_hud(self.IDLE, [0.4, HELLO, HUD_TASKS])
        self.assertFalse(t1["glow"])

    def test_no_user_box_in_subtitle(self):
        hud = [0.4, HELLO, {"type": "turn_start", "t": 1}, {"type": "subtitle", "role": "user", "text": "사용자 말", "seq": 1, "dim": True}]
        (t1, _), _ = self.run_hud(self.IDLE, hud)
        self.assertFalse(t1["subtitle"])                                     # user line alone shows nothing


PEND_ONE = {"n": 1, "id": "a1b2c3", "title": "메일 답장 보내기", "kind": "send", "one_click": True,
            "body": "받는 사람: 김OO\n제목: 회의 일정\n\n" + "\n".join(f"본문 {i}줄" for i in range(20))}
PEND_PAY = {"n": 2, "id": "d4e5f6", "title": "결제 12,000원", "kind": "payment", "body": ""}
PEND_NO = {"n": 3, "id": "aaaaaa", "title": "설치", "kind": "task", "one_click": False, "body": ""}
PEND_PRIV = {"n": 4, "id": "bbbbbb", "title": "비공개", "kind": "send", "private": True, "body": ""}


class HudUpgrade(unittest.TestCase):
    def run_probe(self, hud, script="none", events=None, failure=None):
        fh = FakeHolo(events or [dict(SSE[0], state="idle", muted=False)], hud=hud, hold=6)
        fh.click_failure = failure
        try:
            out = probe(["--probe-approve"], {"HAETAE_BUBBLE_HOLO_STATE": fh.state, "HAETAE_BUBBLE_PROBE_SCRIPT": script})
        finally:
            fh.close()
        return [json.loads(x) for x in out if x.startswith("{")], fh

    # -- 1. worker progress
    def test_progress_bar_now_agent_and_workers_chip(self):
        tasks = {"type": "tasks", "pending": [], "workers": {"running": 2, "max": 3}, "tasks": [
            {"id": "t-1", "title": "리서치", "status": "running",
             "progress": {"step": "논문 3편 읽는 중", "agent": "analyst", "tool": "", "n_tools": 0, "pct": 40}},
            {"id": "t-2", "title": "요약", "status": "running",
             "progress": {"step": "정리", "agent": "writer", "tool": "WebSearch", "n_tools": 3, "pct": None}},
            {"id": "t-3", "title": "비공개 작업", "status": "running", "private": True, "progress": {"step": "메일 읽는 중", "pct": 70}}]}
        (r,), _ = self.run_probe([0.3, HELLO, tasks])
        self.assertTrue(r["summary_pill"])
        self.assertFalse(r["tasks"])                                          # idle: no card pop-up
        pr = r["task_progress"]
        self.assertEqual((pr[0]["pct"], pr[0]["now"], pr[0]["agent"], pr[0]["bar"]), (40, "논문 3편 읽는 중", "analyst", True))
        self.assertEqual((pr[1]["pct"], pr[1]["bar"], pr[1]["now"]), (-1, True, "정리 · WebSearch (도구 3)"))   # shimmer
        self.assertEqual((pr[2]["pct"], pr[2]["now"], pr[2]["agent"]), (70, "메일 읽는 중", ""))  # private: step only
        self.assertEqual(r["workers"], [2, 3])
        self.assertEqual((r["chip"], r["chip_text"]), (True, "⚡ 워커 2/3"))

    def test_progress_only_change_does_not_pop_up(self):
        t = {"id": "t-1", "title": "리서치", "status": "running", "progress": {"step": "a", "pct": 10}}
        (r,), _ = self.run_probe([0.3, dict(HELLO, tasks=[t]), {"type": "tasks", "pending": [], "tasks": [dict(t, progress={"step": "b", "pct": 50})]}])
        self.assertFalse(r["tasks"])
        self.assertFalse(r["overlay"])

    # -- 2. approval card
    def test_header_dot_is_clipped_circle(self):
        (r,), _ = self.run_probe([0.3, dict(HELLO, pending=[PEND_ONE])])
        self.assertEqual(r["approval_dot"], [7, 7, 3.5])
        self.assertTrue(r["approval_dot_clipped"])

    def test_synthetic_clicks_rejected(self):
        (r,), fh = self.run_probe([0.3, dict(HELLO, pending=[PEND_ONE])], script="synthetic")
        self.assertTrue(r["approval"])
        self.assertEqual(r["approval_buttons"], 2)
        self.assertFalse(r["approval_click_through"])        # the one panel that takes clicks
        self.assertFalse(r["approval_key"])                  # but never focused
        self.assertEqual(fh.approve_posts, [])               # nothing reached the daemon
        self.assertTrue(r["rejections"])
        self.assertTrue(set(r["rejections"]) <= {"timestamp", "not_from_event_stream", "synthetic_source", "no_down", "no_cgevent", "window", "not_under_cursor", "too_early"})
        self.assertEqual(r["allow_title"], "실행 승인")
        self.assertEqual((r["allow_gauge"], r["deny_gauge"]), (1.5, 1.5))     # show -> arm delay: gauge and enforced (too_early)
        self.assertEqual((r["ring_step"], r["ring_duration"], r["step1_mark"]), (1, 1.5, "✓"))   # 1/2 ring over the show delay
        self.assertEqual((r["overlay"], r["overlay_reason"]), (True, "approval"))   # a new approval opens the overlay

    def test_two_step_confirm(self):
        (r0, r1), fh = self.run_probe([0.3, dict(HELLO, pending=[PEND_ONE])], script="twostep")
        self.assertEqual(r0["allow_title"], "한 번 더 눌러 확정 (5초)")
        self.assertEqual(r0["allow_gauge"], 0.6)                              # arm -> confirm gap gauge
        self.assertEqual((r0["ring_step"], r0["ring_duration"]), (2, 5))     # 2/2 ring counts the 5 s window down
        self.assertEqual([p["body"] for p in fh.approve_posts],
                         [{"id_hash": "a1b2c3", "decision": "approve"},
                          {"id_hash": "a1b2c3", "decision": "approve", "nonce": "0000000000000001"}])
        self.assertTrue(all(p["origin"] == f"http://127.0.0.1:{fh.port}" and p["token"] == "tok-good" for p in fh.approve_posts))
        self.assertEqual(r1["approval_say"], "1번 승인했어요")

    def test_pill_click_expands_never_approves(self):
        """Fold the card ("접기"), then click the approval pill: the card comes back with a fresh 1.5 s
        ring and nothing reaches /api/approve_click (even with probe click trust on)."""
        (t0, t1, t2, t3), fh = self.run_probe([0.3, dict(HELLO, pending=[PEND_ONE])], script="pill")
        self.assertEqual((t0["approval"], t0["overlay"]), (True, True))
        self.assertEqual((t1["approval"], t1["overlay"], t1["approval_pill"]), (False, False, True))
        self.assertEqual(t1["approval_pill_text"], "메일 답장 보내기 승인 대기 · 눌러서 내용 확인")
        self.assertEqual((t2["approval"], t2["overlay"], t2["approval_pill"]), (True, True, False))
        self.assertEqual((t2["ring_step"], t2["step1_mark"], t2["allow_title"]), (1, "검토 중", "실행 승인"))   # show delay restarts
        self.assertEqual(t3["step1_mark"], "✓")
        self.assertEqual(fh.approve_posts, [])                               # a pill click never approves
        self.assertFalse(any(r["key"] or r["approval_key"] or r["pills_key"] for r in (t0, t1, t2, t3)))

    def test_arm_expires_after_window(self):
        _, fh = self.run_probe([0.3, dict(HELLO, pending=[PEND_ONE])], script="expire")
        self.assertEqual([("nonce" in p["body"]) for p in fh.approve_posts], [False, False])   # second click re-arms, never confirms

    def test_deny_only_two_steps_never_approve(self):
        for item in (PEND_NO, PEND_PRIV, PEND_PAY):
            with self.subTest(kind=item["kind"]):
                (armed, done), fh = self.run_probe([0.3, dict(HELLO, pending=[item])], script="twostep")
                self.assertEqual((armed["approval_buttons"], armed["allow_title"]), (1, ""))
                self.assertEqual((armed["ring_step"], armed["deny_gauge"]), (2, 0.6))
                self.assertEqual([p["body"] for p in fh.approve_posts],
                                 [{"id_hash": item["id"], "decision": "deny"},
                                  {"id_hash": item["id"], "decision": "deny", "nonce": "0000000000000001"}])
                self.assertIn("거절했어요", done["approval_say"])

    def test_deny_failure_visible_and_retryable(self):
        for failure in ("arm", "confirm"):
            with self.subTest(failure=failure):
                (_, result), fh = self.run_probe([0.3, dict(HELLO, pending=[PEND_NO])], script="twostep", failure=failure)
                self.assertIn("거절 실패", result["approval_status"])
                self.assertEqual((result["approval_buttons"], result["allow_title"], result["ring_step"]), (1, "", 1))
                self.assertEqual([p["body"]["decision"] for p in fh.approve_posts], ["deny", "deny"])
                self.assertEqual("nonce" in fh.approve_posts[1]["body"], failure == "confirm")

    def test_missing_or_bad_handle_cannot_deny(self):
        (r,), fh = self.run_probe([0.3, dict(HELLO, pending=[dict(PEND_NO, id=""), dict(PEND_NO, id="bad")])], script="twostep")
        self.assertFalse(r["approval"])
        self.assertEqual(fh.approve_posts, [])

    def test_no_daemon_flag_or_altered_body_never_shows_approve(self):
        # one_click missing, or a body the HUD would change (cut / cleaned), is never one-click
        noflag = {k: v for k, v in PEND_ONE.items() if k != "one_click"}
        cut = dict(PEND_ONE, body="가" * 2500)
        dirty = dict(PEND_ONE, body=PEND_ONE["body"] + "\n\n\n\n끝")
        for item in (noflag, cut, dirty):
            with self.subTest(body=item["body"][:12]):
                (r,), fh = self.run_probe([0.3, dict(HELLO, pending=[item])])
                self.assertEqual((r["approval_buttons"], r["allow_title"]), (1, ""))
                self.assertEqual(fh.approve_posts, [])

    # -- 3. typed info cards
    def card(self, c):
        (r,), _ = self.run_probe([0.3, HELLO, {"type": "turn_start", "t": 1}, {"type": "state", "state": "speaking", "muted": False},
                                  dict({"type": "card"}, **c)])
        return r

    def test_card_kinds(self):
        r = self.card({"kind": "list", "title": "검색 결과", "rows": [["첫째"], ["둘째", "부연"], ["\u0007셋째"]]})
        self.assertEqual((r["info"], r["info_kind"]), (True, "list"))
        self.assertIn("둘째 · 부연", r["info_text"])
        self.assertIn("셋째", r["info_text"])
        r = self.card({"kind": "table", "rows": [[f"r{i}c{j}" for j in range(5)] for i in range(8)]})
        self.assertEqual(r["info_kind"], "table")
        self.assertEqual(len(r["info_text"]), 24)                                     # capped at 6 x 4
        r = self.card({"kind": "schedule", "title": "오늘", "rows": [["09:30", "팀 회의", "3층"], ["14:00", "촬영"]]})
        self.assertEqual(r["info_kind"], "schedule")
        self.assertTrue({"09:30", "팀 회의", "3층", "14:00", "촬영"} <= set(r["info_text"]))
        r = self.card({"kind": "weather", "rows": [["현재", "3°"], ["최고", "5°"], ["최저", "-2°"], ["상태", "구름 조금"]]})
        self.assertEqual(r["info_kind"], "weather")
        self.assertTrue({"3°", "5°", "-2°", "구름 조금"} <= set(r["info_text"]))
        r = self.card({"kind": "draft", "rows": [["받는 사람", "김OO"], ["제목", "회의 일정"], ["본문", "안녕하세요"],
                                                 ["본문", "내일 10시"], ["본문", "감사합니다"], ["본문", "넘침"]]})
        self.assertEqual(r["info_kind"], "draft")
        self.assertTrue({"김OO", "회의 일정", "안녕하세요"} <= set(r["info_text"]))
        self.assertNotIn("넘침", r["info_text"])                                       # <=3 body lines
        r = self.card({"kind": "text", "rows": [["그냥 텍스트"]]})
        self.assertEqual((r["info_kind"], r["info_lines"]), ("text", ["그냥 텍스트"]))
        r = self.card({"kind": "nonsense", "rows": [["대체"]]})
        self.assertEqual(r["info_kind"], "text")


class BuildAndSources(unittest.TestCase):
    def test_estop_polls_modifier_flags_without_hotkey_registration(self):
        src = "".join(p.read_text() for p in (ROOT / "bubble").glob("*.swift"))
        self.assertIn("NSEvent.modifierFlags", src)
        self.assertIn("Timer(timeInterval: 0.05, repeats: true)", src)
        self.assertNotIn("RegisterEventHotKey", src)
        self.assertNotIn("kVK_ANSI_Period", src)
        self.assertNotIn("-framework Carbon", (ROOT / "bin" / "haetae-bubble-build").read_text())
        self.assertIn('post("/api/estop", [:], timeout: 12)', src)
        self.assertIn('긴급 정지 — ', src)
        self.assertIn('개 작업 멈춤', src)

    def test_build_check(self):
        r = subprocess.run([str(ROOT / "bin" / "haetae-bubble-build"), "--check"], capture_output=True, text=True, timeout=600)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("check OK", r.stdout)

    def test_signature_and_plist(self):
        self.assertEqual(subprocess.run(["codesign", "--verify", "--strict", str(APP)]).returncode, 0)
        import plistlib
        info = plistlib.loads((APP / "Contents" / "Info.plist").read_bytes())
        self.assertTrue(info["LSUIElement"])
        self.assertEqual(info["CFBundleIdentifier"], "com.haetae.bubble")
        for k in info:   # no usage-description keys: the app never asks for mic/camera/screen/AX
            self.assertFalse(k.endswith("UsageDescription"), k)

    def test_launchd_plist(self):
        import importlib.util
        import plistlib
        spec = importlib.util.spec_from_file_location("bubblectl", ROOT / "bubble" / "bubblectl.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        d = m.plist_dict()
        self.assertEqual(d["Label"], "com.haetae.bubble")
        self.assertTrue(d["RunAtLoad"])
        self.assertEqual(d["KeepAlive"], {"Crashed": True})
        self.assertTrue(d["ProgramArguments"][0].endswith("/.openjarvis/bubble/HaetaeBubble.app/Contents/MacOS/HaetaeBubble"))
        for v in (d["ProgramArguments"][0], d["WorkingDirectory"], d["StandardOutPath"]):
            self.assertNotIn("/Desktop/", v)    # launchd context must not touch the TCC-protected Desktop
        with tempfile.NamedTemporaryFile(suffix=".plist") as f:
            f.write(plistlib.dumps(d))
            f.flush()
            self.assertEqual(subprocess.run(["plutil", "-lint", "-s", f.name]).returncode, 0)

    def test_no_tcc_apis_in_source(self):
        src = "".join(p.read_text() for p in (ROOT / "bubble").glob("*.swift"))
        for bad in ("AVFoundation", "AVCapture", "AVAudio", "SFSpeech", "ScreenCaptureKit", "CGWindowListCreateImage",
                    "AXIsProcessTrusted", "AXUIElement", "addGlobalMonitorForEvents", "CGEventTap", "CGRequestScreenCaptureAccess",
                    "approve_voice"):
            self.assertNotIn(bad, src, bad)
        self.assertNotIn("/Desktop/", src)   # runtime never touches ~/Desktop (TCC-protected folder)
        # approvals only through the two-step /api/approve_click flow; the probe trust flag is set only in probe code
        self.assertIn('"/api/approve_click"', src)
        main = (ROOT / "bubble" / "main.swift").read_text()
        probe_part = main[main.index('case "--probe-approve":'):main.index('case "--probe-flash":')]
        self.assertEqual(src.count("PROBE_TRUST_CLICKS = true"), probe_part.count("PROBE_TRUST_CLICKS = true"))
        self.assertIn("accessibilityPerformPress() -> Bool { false }", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
