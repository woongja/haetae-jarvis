"""호출어 · 상시 청취 · 반이중 · 개인정보 테스트. 마이크/스피커를 실제로 열지 않는다.
실행: openjarvis/.venv/bin/python holodesk/test/test_listener.py   (numpy 필요)"""
import array
import json
import fcntl
import math
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "brain"))
import listener  # noqa: E402
import wakeword as wake  # noqa: E402


class WakeTests(unittest.TestCase):
    def test_variants_and_rest(self):
        g = wake.WakeGate()
        for text, want in [("해태 지금 몇 시야", ("command", "지금 몇 시야")),
                           ("해태야, 오늘 일정 뭐야?", ("command", "오늘 일정 뭐야")),
                           ("헤태 불 꺼줘", ("command", "불 꺼줘")),
                           ("헤이 해태 날씨 알려줘", ("command", "날씨 알려줘")),
                           ("Haetae, what time is it", ("command", "what time is it")),
                           ("저기 해태야 시간 알려줘", ("command", "시간 알려줘")),
                           ("해태", ("wake", "")), ("해태야.", ("wake", "")),
                           ("오늘 저녁 뭐 먹지", ("discard", "")), ("", ("discard", ""))]:
            g.close()
            self.assertEqual(g.process(text, 100.0), want, text)

    def test_followup_window_and_hallucination(self):
        g = wake.WakeGate(followup_s=12)
        g.open_followup(100.0)
        self.assertEqual(g.process("그럼 내일은?", 105.0), ("command", "그럼 내일은?"))
        self.assertEqual(g.process("시청해주셔서 감사합니다", 106.0)[0], "discard")
        self.assertEqual(g.process("네", 107.0)[0], "discard")           # 너무 짧음
        self.assertEqual(g.process("그럼 내일은?", 112.5)[0], "discard")  # 창이 닫힘

    def test_bare_wake_then_command_without_wake(self):
        g = wake.WakeGate(await_s=10)
        self.assertEqual(g.process("해태", 50.0)[0], "wake")
        self.assertEqual(g.process("지금 몇 시야", 53.0), ("command", "지금 몇 시야"))
        self.assertEqual(g.process("지금 몇 시야", 70.0)[0], "discard")  # 대기 창(10 s)이 지나면 다시 호출어 필요

    def test_tight_variants_accepted(self):
        g = wake.WakeGate()
        for text, want in [("헤태 지금 몇 시야?", ("command", "지금 몇 시야")),   # STT 변형: 헤태, 해테 (자모 1 차이)
                           ("해테야 불 꺼줘", ("command", "불 꺼줘")), ("헤태", ("wake", "")),
                           ("해태, 과자 주문해 줘", ("command", "과자 주문해 줘"))]:   # 쉼표로 끊으면 상표 말이 아니다
            g.close()
            self.assertEqual(g.process(text, 1.0), want, text)

    def test_addressed_forms_accepted_and_particles_rejected(self):
        g = wake.WakeGate()
        for text, want in [("해태야 시간 알려줘", ("command", "시간 알려줘")), ("해태님 시간 알려줘", ("command", "시간 알려줘")),
                           ("해태, 시간 알려줘", ("command", "시간 알려줘")), ("해태야", ("wake", "")), ("해태님", ("wake", ""))]:
            g.close()
            self.assertEqual(g.process(text, 1.0), want, text)
        for text in ["해태는 뭘까", "해태가 좋아", "해태에게 물어봐", "해태라고 불러", "해태를 켜줘"]:
            g.close()
            self.assertEqual(g.process(text, 1.0)[0], "discard", text)

    def test_standalone_misspelling_wakes_only_when_it_is_the_whole_segment(self):
        g = wake.WakeGate()
        for text in ["헤테", "해 태", "헤테야", "해대님"]:
            g.close()
            self.assertEqual(g.process(text, 1.0), ("wake", ""), text)
        for text in ["헤테를", "헤테 지금 몇 시야", "오늘 헤테", "해도", "행태"]:
            g.close()
            self.assertEqual(g.process(text, 1.0)[0], "discard", text)

    def test_short_standalone_relaxed_rule(self):
        g = wake.WakeGate()
        for text in ["해태", "해테", "해태야", "해채님", "해태아"]:        # 2글자, 자모 거리 <= 1 (+ 야/님/아)
            g.close()
            self.assertEqual(g.process(text, 1.0)[0], "wake", text)
        for text in ["해도", "해서", "새해", "해요", "태양", "행태", "해태는", "해태가", "해태를", "해태에게", "해태라고", "네", "오늘 날씨"]:
            g.close()
            self.assertEqual(g.process(text, 1.0)[0], "discard", text)

    def test_wake_debug_window_only_when_flag_set(self):
        g = wake.WakeGate()
        g.process("오늘 아침에 해태 켜줘", 1.0)
        self.assertNotIn("_near_window", g.stats)
        os.environ["HOLODESK_WAKE_DEBUG"] = "1"
        try:
            g.process("오늘 아침에 해태 켜줘", 1.0)
            self.assertEqual(g.stats["_near_window"], "해태")      # 문장 전체가 아니라 호출어 길이 창
        finally:
            del os.environ["HOLODESK_WAKE_DEBUG"]

    def test_rejections_and_near_miss_counts(self):
        g = wake.WakeGate()
        for text in ["헤테를", "해도", "해태제과 과자 사줘", "해태 과자 사 줘", "행태 분석해 줘", "오늘 아침에 해태 켜줘", "해태켜줘"]:
            g.close()
            self.assertEqual(g.process(text, 1.0)[0], "discard", text)
        self.assertGreaterEqual(g.stats["near_dist"], 3)      # 개수만 (글자 없음)
        self.assertGreaterEqual(g.stats["near_far"], 1)
        self.assertEqual(g.stats["accepted"], 0)
        self.assertTrue(all(isinstance(v, int) for v in g.stats.values()))

    def test_tv_and_ordinary_speech_never_wakes(self):
        corpus = """오늘 서울의 낮 최고기온은 영하 일 도로 어제보다 낮겠습니다
공부 시작하자 내일 시험이야
다음 소식입니다 정부는 오늘 물가 안정 대책을 발표했습니다
비스킷이랑 커피 주문할게요
응원합니다 여러분 끝까지 힘내세요
웅장한 음악이 흐르며 영화가 시작됩니다
공비 간첩이 침투했다는 기록이 남아 있다
비스킷 한 봉지 주세요
군비 경쟁이 갈수록 심해지고 있다
군비 확충 논의가 이어졌다
이번 경기에서 손흥민 선수가 결승 골을 넣었습니다
구독과 좋아요 알림 설정 부탁드립니다
자 이제 반죽을 넣고 이십 분 동안 구워 주세요
국민 여러분 안녕하십니까 대통령입니다
공비 공작 비서 비상 스위스 비스듬히
요즘 우웅 비 오는 소리가 좋아서 창문을 열었어
내일 날씨 알려줘 그리고 일정도 확인해 줘
그 사람이 웅얼거리듯 말했다
콩비스트로에서 점심 먹자
여기는 비스트로 앞입니다
우비 스스로 챙기세요
강원도 지역에는 대설 특보가 내려졌습니다
오늘의 운세 말띠 구 사 오 년생 뜻밖의 행운이 따릅니다
저는 웅 비 같은 건 모르겠어요
해 뜨면 깨워 줘
해도 돼 그럼 해서 보내
새해 복 많이 받으세요
내가 해 태워 줄게
이거 해 대신 저거 하자
태양이 뜨겁다 해가 진다
이해태도가 중요합니다
해태제과 신제품이 나왔습니다
해태 타이거즈 시절 이야기를 했다
소비 행태가 바뀌고 있다
해태상이 광화문 앞에 있습니다""".splitlines()
        g = wake.WakeGate()
        hits = [t for t in corpus if (g.close() or g.process(t, 1.0))[0] != "discard"]
        self.assertEqual(hits, [])

    def test_env_override(self):
        os.environ["HOLODESK_WAKE"] = "프라이데이, 헤이 비스"
        try:
            self.assertEqual(wake.WakeGate().process("헤이 비스 안녕하세요", 1.0), ("command", "안녕하세요"))
            self.assertEqual(wake.WakeGate().process("해태 안녕하세요", 1.0)[0], "discard")
        finally:
            del os.environ["HOLODESK_WAKE"]


class FakeEars:
    def __init__(self):
        self.open = True
        self.deaf = []

    def deaf_for(self, s):
        self.deaf.append(s)

    def start(self): self.open = True
    def stop(self): self.open = False
    def alive(self): return False
    barge_enabled = True
    def begin_speaking(self): self.speaking_started = getattr(self, 'speaking_started', 0) + 1
    def end_speaking(self): self.speaking_ended = getattr(self, 'speaking_ended', 0) + 1
    def note_ref(self, r): pass
    deaf_until = 0.0


def make_assistant(texts, ears=None, clock=None, ask_events=None):
    bus = listener.Bus(keep_turns=True)
    q = bus.subscribe()
    asked, spoken, sinks = [], [], []

    def transcribe(wav):
        return texts[wav]

    def ask(text):
        asked.append(text)
        for ev in (ask_events or [{"type": "chunk", "text": "지금은 오후 아홉 시예요. "},
                                  {"type": "chunk", "text": "좋은 저녁이에요.\n"},
                                  {"type": "done", "model": "claude-haiku", "is_error": False}]):
            yield ev

    def tts(text):
        spoken.append(text)
        yield b"\x10\x00" * 2400

    def make_sink():
        s = listener.NullSink()
        sinks.append(s)
        return s

    a = listener.Assistant(bus, transcribe, ask, tts, make_sink, ears=ears, chime=False,
                           clock=clock or time.time, call_probe=lambda: False)
    return a, bus, q, asked, spoken, sinks


def drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


class HudChannelTests(unittest.TestCase):
    def test_clean_and_card(self):
        self.assertEqual(listener.hud_clean("a\x00b\x1b[31m c\u202e d\n e"), "a b [31m c d e")
        self.assertEqual(listener.hud_clean(5), ""); self.assertEqual(len(listener.hud_clean("가" * 500)), 200)
        self.assertEqual(listener.hud_card("서울 맑음\n최고 21도 https://evil.example/x?y=1\n\n내일 비\n넷째\n다섯째"), ["서울 맑음", "최고 21도", "내일 비", "넷째"])   # 4줄, URL 제거
        self.assertLessEqual(sum(len(x) for x in listener.hud_card(["가" * 60] * 4)), 160)
        self.assertEqual(listener.hud_card(None), []); self.assertEqual(listener.hud_card({"a": 1}), []); self.assertEqual(listener.hud_card([1, "ok"]), ["ok"])

    def test_private_task_is_kind_only_on_hud(self):
        raw = {"schema": 2, "tasks": [{"id": "t-20261205-101526", "title": "엄마 메일 정리", "status": "running", "profile": "private", "next": "답장 초안", "summary": "비밀"},
                                      {"id": "t-20261205-101527", "title": "시장 조사", "status": "running", "profile": "web", "next": "정리"}]}
        h = listener.hud_tasks(listener.sanitize_tasks(raw))
        self.assertEqual((h[0]["title"], h[0]["next"], h[0]["private"]), ("비공개 작업", "", True))
        self.assertNotIn("엄마", repr(h[0])); self.assertNotIn("비밀", repr(h[0]))
        self.assertEqual((h[1]["title"], h[1]["next"]), ("시장 조사", "정리"))

    def test_turn_emits_subtitles_in_play_order_and_card_on_separate_channel(self):
        ev = [{"type": "chunk", "text": "오늘은 맑아요. "}, {"type": "chunk", "text": "우산은 필요 없어요.\n"},
              {"type": "done", "model": "m", "is_error": False, "card": "서울 맑음\n21도 https://x.example"}]
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 날씨 알려줘"}, FakeEars(), ask_events=ev)
        hq = bus.hud_subscribe()
        a.handle_segment(b"w")
        got = drain(hq)
        subs = [e for e in got if e["type"] == "subtitle"]
        self.assertTrue(all(e["role"] == "assistant" for e in subs))                                   # 사용자 말은 자막으로 나가지 않는다
        self.assertNotIn("날씨 알려줘", repr(got))
        self.assertEqual([e["text"] for e in subs], ["오늘은 맑아요.", "우산은 필요 없어요."])
        self.assertEqual([e["seq"] for e in subs], sorted(e["seq"] for e in subs))
        self.assertTrue(all(len(e["text"]) <= 200 for e in subs))
        self.assertEqual([e["lines"] for e in got if e["type"] == "card"], [["서울 맑음", "21도"]])
        types = [e["type"] for e in got]
        self.assertGreater(types.index("subtitle_end"), max(i for i, x in enumerate(types) if x == "subtitle"))     # 끝 신호는 마지막 자막 뒤
        self.assertTrue(all(e["type"] not in ("subtitle", "card", "subtitle_end") for e in drain(q)))   # 기존 events 채널은 그대로

    def test_wake_turn_start_turn_end_are_timestamp_only(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태", b"c": "해태 날씨", b"n": "그냥 잡담이에요 오늘은"}, FakeEars())
        hq = bus.hud_subscribe()
        a.handle_segment(b"n"); self.assertEqual([e for e in drain(hq) if e["type"] == "wake"], [])      # 호출어 없으면 없다
        a.handle_segment(b"w"); evs = drain(hq)
        self.assertEqual([e["type"] for e in evs if e["type"] in ("wake", "turn_start")], ["wake"])
        a.gate.close(); a.handle_segment(b"c"); evs = drain(hq)
        order = [e["type"] for e in evs if e["type"] in ("wake", "turn_start", "turn_end", "subtitle_end")]
        self.assertEqual(order, ["wake", "turn_start", "subtitle_end", "turn_end"])
        for e in evs:
            if e["type"] in ("wake", "turn_start", "turn_end"):
                self.assertEqual(set(e), {"type", "t"})                                              # 글자 없음

    def test_no_card_when_muted_midway_and_none_without_subscribers(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 날씨"}, FakeEars(),
            ask_events=[{"type": "chunk", "text": "맑아요.\n"}, {"type": "done", "card": "요약"}])
        a.handle_segment(b"w")                                           # 구독자가 없어도 오류 없이 끝난다
        self.assertEqual(bus.hud_subs, [])

    def test_progress_and_workers_and_private_step_only(self):
        raw = {"schema": 2, "global": {"workers": {"running": 2, "max": 3}}, "tasks": [
            {"id": "t-20261205-101526", "status": "running", "profile": "web", "progress": {"step": "자료 수집", "agent": "main", "tool": "WebSearch", "n_tools": 7, "pct": None}},
            {"id": "t-20261205-101527", "status": "running", "profile": "private", "progress": {"step": "메일 분류", "agent": "mail-x", "tool": "gmail.read", "n_tools": 4, "pct": 90}},
            {"id": "t-20261205-101528", "status": "running", "progress": {"step": "가" * 200, "pct": 250, "n_tools": "x", "tool": "<b>" * 30}}, 
            {"id": "t-20261205-101529", "status": "running", "progress": "nope"}]}
        ts = listener.sanitize_tasks(raw)
        self.assertEqual(ts[0]["progress"], {"step": "자료 수집", "agent": "main", "tool": "WebSearch", "n_tools": 7, "pct": None})
        self.assertEqual(ts[1]["progress"], {"step": "메일 분류"})                                    # 비공개는 단계만
        self.assertLessEqual(len(ts[2]["progress"]["step"]), 60); self.assertIsNone(ts[2]["progress"]["pct"]); self.assertEqual(ts[2]["progress"]["n_tools"], 0)
        self.assertLessEqual(len(ts[2]["progress"]["tool"]), 24); self.assertEqual(ts[3]["progress"], {})
        hud = listener.hud_tasks(ts)
        self.assertNotIn("mail-x", repr(hud)); self.assertNotIn("gmail", repr(hud))
        self.assertEqual(listener.sanitize_global(raw)["workers"], {"running": 2, "max": 3})
        self.assertEqual(listener.sanitize_workers(3), 3)
        self.assertEqual(listener.sanitize_workers(["수집", "<x>" * 40, 5, {"role": "writer"}]), ["수집", ("<x>" * 40)[:30], "", "writer"])
        self.assertIsNone(listener.sanitize_workers(True)); self.assertIsNone(listener.sanitize_workers("x"))
        bus = listener.Bus(); hq = bus.hud_subscribe()
        bus.set_tasks(ts, listener.sanitize_global(raw))
        e = hq.get_nowait(); self.assertEqual((e["type"], e["workers"]), ("tasks", {"running": 2, "max": 3})); self.assertEqual(e["tasks"][0]["progress"]["agent"], "main")
        self.assertEqual(bus.hud_snapshot()["workers"], {"running": 2, "max": 3})

    def test_compare_card_validated(self):
        ok = listener.hud_card_typed({"kind": "compare", "title": "노트북", "rows": [["항목", "에어", "그램"], ["가격", "169만", "149만 https://x.example"], ["무게", "1.24", "1.19"]]})
        self.assertEqual((ok["kind"], ok["rows"][0], ok["rows"][1][2]), ("compare", ["항목", "에어", "그램"], "149만"))
        self.assertEqual(listener.hud_card_typed({"kind": "compare", "rows": [["머리" * 15, "B"], ["a", "b"]]})["rows"][0][0], ("머리" * 15)[:20])
        for bad in ([["a", "b", "c", "d"], ["1", "2", "3", "4"]],      # 4 columns
                    [["a", "b"], ["1", "2", "3"]],                    # ragged
                    [["a", "b"]],                                     # header only
                    [["a", "b"]] + [["1", "2"]] * 6):                 # 6 data rows
            self.assertIsNone(listener.hud_card_typed({"kind": "compare", "rows": bad}), bad)
        self.assertEqual(listener.hud_card_typed({"kind": "summary", "rows": [["상태", "완료"]]})["kind"], "text")   # answers can't fake a summary

    def test_card_markdown_links_stripped(self):
        c = listener.hud_card_typed({"kind": "compare", "title": "[비교](https://x.example)",
                                     "rows": [["항목", "A", "B"], ["링크", "[클릭](https://evil.example/a)", "![img](http://y) 끝 [반쪽](x"]]})
        flat = " ".join(x for r in c["rows"] for x in r) + c["title"] + " ".join(c["lines"])
        self.assertEqual(c["title"], "비교")
        self.assertEqual(c["rows"][1][1], "클릭")
        for bad in ("](", "[", "]", "http", "evil"):
            self.assertNotIn(bad, flat)
        self.assertEqual(listener.hud_card_typed({"kind": "list", "rows": [["[클릭](https://a.example)"]]})["rows"], [["클릭"]])

    def test_task_summary_card_on_transition_only(self):
        bus = listener.Bus(); hq = bus.hud_subscribe()
        run = {"id": "t-1", "title": "자료 조사", "status": "running", "status_ko": "진행 중", "elapsed_s": 70, "profile": "web",
               "exported": [], "exported_n": 0, "summary": "본문 비밀"}
        bus.set_tasks([dict(run, status="done")], {})        # first sight: already done -> no card (restart)
        self.assertEqual(hq.get_nowait()["type"], "tasks"); self.assertTrue(hq.empty())
        bus.set_tasks([run], {}); hq.get_nowait()
        bus.set_tasks([dict(run, status="done", elapsed_s=200, exported=["a.md", "b.pdf"], exported_n=2)], {})
        evs = [hq.get_nowait(), hq.get_nowait()]
        card = evs[1]
        self.assertEqual((card["type"], card["kind"], card["title"]), ("card", "summary", "자료 조사"))
        self.assertEqual(card["rows"], [["상태", "완료"], ["걸린 시간", "3분 20초"], ["결과 파일", "2개"]])
        self.assertNotIn("본문 비밀", json.dumps(card, ensure_ascii=False))
        priv = dict(run, id="t-2", title="받은 메일 정리", profile="private")
        bus.set_tasks([priv], {}); hq.get_nowait()
        bus.set_tasks([dict(priv, status="login_required")], {}); hq.get_nowait()
        c2 = hq.get_nowait()
        self.assertEqual((c2["title"], c2["rows"][0]), ("비공개 작업", ["상태", "로그인 필요"]))
        self.assertNotIn("메일 정리", json.dumps(c2, ensure_ascii=False))
        bus.set_tasks([dict(priv, status="login_required")], {}); hq.get_nowait()
        self.assertTrue(hq.empty())                          # same status again: no second card

    def test_taint_flag_and_count_only(self):
        g = listener.sanitize_global({"global": {"tainted": True, "taint_turns": 2, "brain_state": "idle"}})
        self.assertEqual(g["taint"], {"on": True, "turns_left": 2})
        self.assertEqual(listener.sanitize_global({"global": {"tainted": "yes", "taint_turns": 2}})["taint"], {"on": False, "turns_left": 0})
        self.assertEqual(listener.sanitize_global({"global": {"tainted": True, "taint_turns": 99}})["taint"]["turns_left"], 9)
        bus = listener.Bus(); hq = bus.hud_subscribe()
        bus.set_tasks([], g)
        self.assertEqual(hq.get_nowait()["taint"], {"on": True, "turns_left": 2})
        self.assertEqual(bus.hud_snapshot()["taint"], {"on": True, "turns_left": 2})

    def test_act_flags_and_fixed_step_only(self):
        g = listener.sanitize_global({"global": {"act": {"on": True, "paused": False, "step": "Notes: 클릭\x07" + "x" * 100}}})
        self.assertEqual((g["act"]["on"], g["act"]["paused"]), (True, False))
        self.assertTrue(g["act"]["step"].startswith("Notes: 클릭") and len(g["act"]["step"]) <= listener.ACT_STEP_MAX)
        self.assertNotIn("\x07", g["act"]["step"])
        self.assertEqual(listener.sanitize_global({"global": {"act": {"on": True, "paused": True, "step": "Notes: 입력"}}})["act"],
                         {"on": True, "paused": True, "step": "Notes: 입력"})
        self.assertEqual(listener.sanitize_global({"global": {"act": {"on": False, "paused": True, "step": "x"}}})["act"],
                         {"on": False, "paused": False, "step": ""})                 # off: nothing else leaks
        self.assertEqual(listener.sanitize_global({"global": {"act": "yes"}})["act"], {"on": False, "paused": False, "step": ""})
        self.assertEqual(listener.sanitize_global({"global": {}})["act"], {"on": False, "paused": False, "step": ""})

    def test_typed_card_sanitized_and_legacy_still_works(self):
        c = listener.hud_card_typed({"kind": "table", "title": "비교 https://x.example\x07" + "가" * 60,
                                     "rows": [["이름", "값", "c", "d", "초과 칸"], ["맑음\u202e", 5, "x" * 90], [], 5, {"label": "기온", "value": "21도"}, "문자열 행"] + [["행"]] * 10})
        self.assertEqual(c["kind"], "table"); self.assertLessEqual(len(c["title"]), 40); self.assertNotIn("http", c["title"])
        self.assertEqual(c["rows"][0], ["이름", "값", "c", "d"])                                 # 행당 4칸
        self.assertEqual(c["rows"][1][:2], ["맑음", ""])                                         # 숫자 칸은 빈 칸으로(위치 유지)
        self.assertEqual(listener.hud_card_typed({"kind": "schedule", "rows": [["09:30", "회의", ""], ["", "점심", "식당"]]})["rows"], [["09:30", "회의"], ["", "점심", "식당"]])
        self.assertEqual(c["rows"][1][0], "맑음"); self.assertTrue(all(len(x) <= 40 for r in c["rows"] for x in r))
        self.assertIn(["기온", "21도"], c["rows"]); self.assertLessEqual(len(c["rows"]), 6); self.assertLessEqual(len(c["lines"]), 4)
        for k in ("list", "table", "schedule", "weather", "draft", "text"):
            self.assertEqual(listener.hud_card_typed({"kind": k, "rows": [["a"]]})["kind"], k)
        self.assertEqual(listener.hud_card_typed({"kind": "evil", "rows": [["a"]]})["kind"], "text")
        self.assertIsNone(listener.hud_card_typed({"kind": "list", "rows": []})); self.assertIsNone(listener.hud_card_typed(None)); self.assertIsNone(listener.hud_card_typed(7))
        old = listener.hud_card_typed("서울 맑음\n21도"); self.assertEqual((old["kind"], old["rows"], old["lines"]), ("text", [["서울 맑음"], ["21도"]], ["서울 맑음", "21도"]))
        self.assertLessEqual(sum(len(x) for r in listener.hud_card_typed({"rows": [["가" * 40] * 4] * 6})["rows"] for x in r), 600)

    def test_compare_choice_is_never_an_approval(self):
        for t in ["2번으로 해줘", "2번으로 해 줘", "1번 골라", "1번 골라줘", "3번으로 할게", "2번으로", "2번이 좋아", "두 번째로 해줘", "1번 선택", "2번으로 진행해"]:
            self.assertIsNone(listener.parse_approval(t), t)
            self.assertIsNone(listener.parse_approval("해태 " + t), t)
        self.assertEqual(listener.parse_approval("2번 승인"), (2, "approve"))   # the real command still works

    def test_card_first_published_once(self):
        card = {"kind": "compare", "title": "비교", "rows": [["항목", "A", "B"], ["무게", "1kg", "2kg"]]}
        ev = [{"type": "card", "card": card}, {"type": "chunk", "text": "A가 가벼워요.\n"}, {"type": "done", "card": card}]
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 비교해줘"}, FakeEars(), ask_events=ev)
        hq = bus.hud_subscribe(); a.handle_segment(b"w")
        got = drain(hq)
        types = [e["type"] for e in got]
        self.assertEqual(types.count("card"), 1)                       # early card, no duplicate at done
        self.assertLess(types.index("card"), types.index("subtitle"))  # before the first spoken sentence
        ev2 = [{"type": "chunk", "text": "네.\n"}, {"type": "done", "card": card}]   # no early card: end-of-turn fallback
        a2, bus2, *_ = make_assistant({b"w": "해태 비교해줘"}, FakeEars(), ask_events=ev2)
        hq2 = bus2.hud_subscribe(); a2.handle_segment(b"w")
        self.assertEqual([e["type"] for e in drain(hq2)].count("card"), 1)

    def test_typed_card_event_on_hud_and_pending_body(self):
        ev = [{"type": "chunk", "text": "맑아요.\n"}, {"type": "done", "card": {"kind": "weather", "title": "서울", "rows": [["기온", "21도"]]}}]
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 날씨"}, FakeEars(), ask_events=ev)
        hq = bus.hud_subscribe(); a.handle_segment(b"w")
        cards = [e for e in drain(hq) if e["type"] == "card"]
        self.assertEqual((cards[0]["kind"], cards[0]["title"], cards[0]["rows"]), ("weather", "서울", [["기온", "21도"]]))
        raw = {"global": {"pending": [{"n": 1, "id": "0f3c9b", "title": "파일 저장", "kind": "tool", "body": "다음 파일을 씁니다\x07 결과.md"},
                                       {"n": 2, "id": "aaaaaa", "title": "비밀", "kind": "task", "private": True, "body": "엄마 병원"},
                                       {"n": 3, "id": "bbbbbb", "title": "결제", "kind": "payment"}]}}
        h = listener.hud_pending(listener.sanitize_global(raw))
        self.assertEqual(h[0]["body"], "다음 파일을 씁니다 결과.md"); self.assertEqual(h[0]["id"], "0f3c9b")
        self.assertEqual(h[1]["body"], ""); self.assertNotIn("엄마", repr(h)); self.assertEqual(h[2]["body"], "")                 # 비공개/본문 없음
        raw2 = {"global": {"pending": [{"n": 1, "id": "0f3c9b", "title": "t", "kind": "tool", "body": "가" * 3000, "one_click": True},
                                        {"n": 2, "id": "aaaaaa", "title": "p", "kind": "task", "private": True, "body": "x", "one_click": True},
                                        {"n": 3, "id": "bbbbbb", "title": "n", "kind": "tool", "one_click": "yes"}]}}
        h2 = listener.hud_pending(listener.sanitize_global(raw2))
        self.assertEqual(len(h2[0]["body"]), 2400); self.assertIs(h2[0]["one_click"], True)
        self.assertIs(h2[1]["one_click"], False); self.assertEqual(h2[1]["body"], "")                                       # 비공개는 버튼 없음
        self.assertIs(h2[2]["one_click"], False)                                                                             # 불리언 true 만 인정

    def test_bare_wake_speaks_cached_greeting_without_brain_then_window(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태", b"c": "해태 날씨"}, FakeEars())
        a.chime = True
        hq = bus.hud_subscribe()
        self.assertEqual(a.handle_segment(b"w"), "wake")
        self.assertEqual((asked, a.brain_calls), ([], 0))                                       # brain 은 부르지 않는다
        self.assertEqual(spoken, [a.GREETING]); self.assertGreater(sinks[0].bytes, 0)
        self.assertEqual([e["text"] for e in drain(hq) if e["type"] == "subtitle"], [a.GREETING])
        self.assertGreater(bus.snapshot()["window"], 0)                                          # 인사 뒤 후속 창이 열린다
        a.gate.close(); a.handle_segment(b"w")
        self.assertEqual(spoken, [a.GREETING])                                                   # 두 번째부터는 캐시: 다시 합성하지 않는다
        self.assertGreater(len(sinks), 1)
        n = len(sinks)
        a.gate.close(); self.assertEqual(a.handle_segment(b"c"), "command")                      # 호출어+명령: 인사 없음
        self.assertNotIn(a.GREETING, spoken[1:])

    def test_greeting_skipped_when_muted_or_tts_fails(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태"}, FakeEars())
        a.chime = True
        a.tts = lambda text: (_ for _ in ()).throw(RuntimeError("tts down"))
        self.assertEqual(a.handle_segment(b"w"), "wake")                                          # 합성 실패: 차임으로 대신하고 죽지 않는다
        self.assertGreater(sinks[0].bytes, 0)

    def test_searching_state_when_brain_tool_runs_while_thinking(self):
        bus = listener.Bus(); hq = bus.hud_subscribe()
        bus.set_state("listening", "x", mic=True, muted=False)
        bus.pulse({"type": "pulse", "actor": "brain", "station": "web", "outcome": "ok", "t": 1})
        self.assertEqual(bus.state["state"], "listening")                                         # 생각 중이 아니면 바꾸지 않는다
        bus.set_state("thinking", "x", mic=True, muted=False)
        bus.pulse({"type": "pulse", "actor": "t-20261205-101526", "station": "web", "outcome": "ok", "t": 1})
        self.assertEqual(bus.state["state"], "thinking")                                          # 작업의 도구는 brain 상태가 아니다
        bus.pulse({"type": "pulse", "actor": "brain", "station": "web", "outcome": "ok", "t": 1})
        self.assertEqual(bus.state["state"], "searching")
        states = [e["state"] for e in drain(hq) if e["type"] == "state"]
        self.assertEqual(states, ["listening", "thinking", "searching"])

    def test_daemon_fast_stream_events(self):
        ev = [{"type": "turn_start", "fast": "time"}, {"type": "chunk", "text": "지금은 열두 시예요.\n"},
              {"type": "done", "fast": "time", "daemon": True}]
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 몇 시야"}, FakeEars(), ask_events=ev)
        self.assertEqual(a.handle_segment(b"w"), "command")
        self.assertEqual(spoken, ["지금은 열두 시예요."]); self.assertGreater(sinks[0].bytes, 0)
        a2, bus2, q2, asked2, spoken2, sinks2 = make_assistant({b"w": "해태 그만 말해"}, FakeEars(),
            ask_events=[{"type": "turn_start", "fast": "stop"}, {"type": "stop"}, {"type": "chunk", "text": "안 읽혀야 해요.\n"}, {"type": "done"}])
        a2.handle_segment(b"w")
        self.assertEqual(spoken2, [])                                                            # stop 이면 말하지 않는다
        self.assertEqual(bus2.state["state"], "idle")

    def test_pulse_reaches_events_and_hud_channels(self):
        bus = listener.Bus(); q = bus.subscribe(); hq = bus.hud_subscribe()
        p = {"type": "pulse", "actor": "brain", "station": "web", "outcome": "ok", "t": 1.0}
        bus.pulse(p)
        self.assertEqual((q.get_nowait(), hq.get_nowait()), (p, p))

    def test_private_pending_title_is_fixed_on_hud(self):
        raw = {"global": {"pending": [{"n": 1, "id": "aaaaaa", "title": "엄마 병원 예약 메일", "kind": "task", "private": True},
                                       {"n": 2, "id": "bbbbbb", "title": "메일·일정 작업", "kind": "tool"},
                                       {"n": 3, "id": "cccccc", "title": "시장 조사 저장", "kind": "task"}]}}
        h = listener.hud_pending(listener.sanitize_global(raw))
        self.assertEqual([x["title"] for x in h], ["aaaaaa · 메일·일정 작업", "bbbbbb · 메일·일정 작업", "cccccc · 시장 조사 저장"])
        self.assertNotIn("엄마", repr(h)); self.assertNotIn("병원", repr(h))

    def test_tasks_event_follows_set_tasks(self):
        bus = listener.Bus(); hq = bus.hud_subscribe()
        bus.set_tasks(listener.sanitize_tasks({"schema": 2, "tasks": [{"id": "t-20261205-101526", "title": "x", "status": "running"}]}),
                      {"pending": [{"n": 1, "id": "aaaaaa", "title": "대기", "kind": "payment"}]})
        e = hq.get_nowait()
        self.assertEqual((e["type"], e["tasks"][0]["id"], e["pending"]), ("tasks", "t-20261205-101526", [{"n": 1, "id": "aaaaaa", "title": "aaaaaa · 대기", "kind": "payment", "body": "", "one_click": False}]))


class VoiceApprovalTests(unittest.TestCase):
    ACCEPT = {"승인": (None, "approve"), "승인해": (None, "approve"), "오케이 승인": (None, "approve"), "거절": (None, "deny"), "거절해": (None, "deny"),
              "1번 승인": (1, "approve"), "2번 거절해줘": (2, "deny"), "3번 승인할게": (3, "approve"), "승인해줘.": (None, "approve"),
              "1번승인": (1, "approve"), "  승인!  ": (None, "approve"), "12번 거절": (12, "deny")}
    REJECT = ["승인 부탁해요 그리고 메일도 보내줘", "승인해도 될까", "1번 승인하고 2번 거절", "승인 안 해", "번 승인", "０번 승인", "１번 승인", "0번 승인", "100번 승인",
              "승인했어요", "승인 거절", "결제 승인", "내일 승인 받을 거야", "", "그냥 승인이 뭐야"]

    def test_parser_table(self):
        for text, want in self.ACCEPT.items():
            self.assertEqual(listener.parse_approval(text), want, text)
        for text in self.REJECT:
            self.assertIsNone(listener.parse_approval(text), text)

    def mk(self, texts, now=None, say="제목 승인했어요", ears=None):
        sent = []
        clock = (lambda: now[0]) if now else time.time
        a, bus, q, asked, spoken, sinks = make_assistant(texts, ears or FakeEars(), clock=clock)

        def approve(n, d, pid=None):
            sent.append((n, d) if pid is None else (n, d, pid))
            return {"ok": True, "say": say}
        a.approve = approve
        return a, bus, q, asked, spoken, sent

    def test_matched_command_goes_to_daemon_not_brain_and_speaks_fixed_text(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 1번 승인"})
        self.assertEqual(a.handle_segment(b"a"), "approval")
        self.assertEqual(sent, [(1, "approve")])
        self.assertEqual((asked, a.brain_calls), ([], 0))                      # brain 은 부르지 않는다
        self.assertEqual("".join(spoken).strip(), "제목 승인했어요")             # 데몬이 정한 문장만 말한다
        self.assertFalse(a.gate.is_open(a.clock()) if hasattr(a.gate, "is_open") else a.gate.open_until > a.clock())   # 후속 창을 열지 않는다

    def test_numbered_command_carries_the_displayed_items_id(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 2번 승인", b"b": "해태 승인", b"c": "해태 5번 거절"})
        bus.set_tasks([], {"pending": [{"n": 1, "id": "aaaaaa", "title": "x", "kind": "task"}, {"n": 2, "id": "0f3c9b", "title": "y", "kind": "tool"}]})
        a.handle_segment(b"a"); self.assertEqual(sent[-1], (2, "approve", "0f3c9b"))
        a._tts_end = -1e9
        a.handle_segment(b"b"); self.assertEqual(sent[-1], (None, "approve"))          # 2단계 확인: 번호 없이, id 없이
        a._tts_end = -1e9
        a.handle_segment(b"c"); self.assertEqual(sent[-1], (5, "deny"))                # 목록에 없는 번호: id 없이 보내 데몬이 거절하게 한다

    def test_deny_and_unnumbered(self):
        a, *_, sent = self.mk({b"a": "해태, 거절해줘"})
        a.handle_segment(b"a"); self.assertEqual(sent, [(None, "deny")])

    def test_long_utterance_still_goes_to_brain(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인 메일 좀 정리해 줘"})
        self.assertEqual(a.handle_segment(b"a"), "command")
        self.assertEqual(sent, []); self.assertEqual(asked, ["승인 메일 좀 정리해 줘"])

    def test_wake_word_required_followup_window_is_not_enough(self):
        now = [1000.0]
        a, bus, q, asked, spoken, sent = self.mk({b"1": "해태 날씨", b"2": "승인"}, now=now)
        a.handle_segment(b"1"); now[0] += 5
        self.assertEqual(a.handle_segment(b"2"), "ignored")                    # 호출어 없는 후속 창
        self.assertEqual(sent, []); self.assertEqual(asked, ["날씨"])            # 승인 안 됨, brain 에도 안 감
        self.assertTrue(any(e["type"] == "notice" for e in drain(q)))

    def test_ignored_while_tts_playing_and_for_1s_after(self):
        now = [1000.0]
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인"}, now=now)
        a.busy.acquire()                                                      # 말하는 중
        self.assertEqual(a.handle_segment(b"a"), "ignored"); self.assertEqual(sent, [])
        a.busy.release()
        a._tts_end = now[0] - 0.4                                             # 끝난 지 0.4 s: 아직 에코 구간
        self.assertEqual(a.handle_segment(b"a"), "ignored"); self.assertEqual(sent, [])
        a._tts_end = now[0] - 1.2
        self.assertEqual(a.handle_segment(b"a"), "approval"); self.assertEqual(sent, [(None, "approve")])

    def test_barge_in_segment_never_approves(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인"})
        a.barge_pending = True
        self.assertEqual(a.handle_segment(b"a"), "ignored"); self.assertEqual(sent, []); self.assertEqual(asked, [])

    def test_muted_or_paused_never_approves(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인"})
        a.muted = True; self.assertEqual(a.handle_segment(b"a"), "ignored"); a.muted = False
        a.paused = True; self.assertEqual(a.handle_segment(b"a"), "ignored")
        self.assertEqual(sent, [])

    def test_daemon_down_speaks_failure_and_never_asks_brain(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인"}, say="")
        a.approve = lambda n, d, pid=None: {"ok": False, "say": ""}
        self.assertEqual(a.handle_segment(b"a"), "approval")
        self.assertEqual(asked, []); self.assertIn("못했어요", "".join(spoken))

    def test_off_when_no_approve_hook(self):
        a, bus, q, asked, spoken, sent = self.mk({b"a": "해태 승인"})
        a.approve = None
        self.assertEqual(a.handle_segment(b"a"), "command"); self.assertEqual(asked, ["승인"])   # 훅이 없으면 예전처럼 brain 으로

    def test_pending_list_sanitized(self):
        raw = {"schema": 2, "tasks": [], "global": {"pending": [{"n": 1, "id": "0F3C9B; x", "title": "<b>" * 40, "kind": "payment"}, {"n": 0, "title": "x"}, {"n": "2"}, {"n": True}, "z", {"n": 100}, {"n": 2, "title": "ok", "kind": "tool"}] + [{"n": 3}] * 20}}
        p = listener.sanitize_global(raw)["pending"]
        self.assertEqual([x["n"] for x in p][:2], [1, 2]); self.assertLessEqual(len(p), 10); self.assertLessEqual(len(p[0]["title"]), 60)
        self.assertEqual(p[0]["id"], ""); self.assertEqual(p[1]["id"], "")                       # 6자리 소문자 16진이 아니면 비운다
        ok = listener.sanitize_global({"global": {"pending": [{"n": 1, "id": "0f3c9b", "title": "t"}]}})["pending"]
        self.assertEqual(ok[0]["id"], "0f3c9b")
        self.assertEqual(listener.sanitize_global({"global": {"pending": "nope"}})["pending"], [])


class AssistantTests(unittest.TestCase):
    def test_wake_command_reaches_brain_and_speaks(self):
        ears = FakeEars()
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 지금 몇 시야"}, ears)
        self.assertEqual(a.handle_segment(b"w"), "command")
        self.assertEqual(asked, ["지금 몇 시야"])
        self.assertTrue(spoken and sinks[0].bytes > 0)
        evs = drain(q)
        states = [e["state"] for e in evs if e["type"] == "state"]
        self.assertEqual(states[:2], ["thinking", "speaking"]); self.assertEqual(states[-1], "idle")
        self.assertTrue(any(e["type"] == "partial" and e["text"] == "지금 몇 시야" for e in evs))
        self.assertTrue(any(e["type"] == "reply" for e in evs))
        self.assertTrue(any(e["type"] == "level" and e["src"] == "tts" for e in evs))
        self.assertEqual(len(bus.turns), 1); self.assertEqual(bus.turns[0]["model"], "claude-haiku")
        # 반이중: 소리 내는 동안 귀를 막고(None=무기한), 끝나면 꼬리(0.3 s)로 바꿨다
        self.assertEqual(ears.deaf[0], None); self.assertEqual(ears.deaf[-1], listener.TAIL_S)

    def test_non_wake_never_reaches_brain_or_events(self):
        secret = "오늘 저녁 뭐 먹을까 비밀이야"
        a, bus, q, asked, spoken, sinks = make_assistant({b"n": secret}, FakeEars())
        self.assertEqual(a.handle_segment(b"n"), "discard")
        self.assertEqual(asked, []); self.assertEqual(a.brain_calls, 0); self.assertEqual(spoken, [])
        blob = repr(drain(q)) + repr(bus.snapshot())
        self.assertNotIn("저녁", blob); self.assertNotIn("비밀", blob)  # 글자는 어디에도 남지 않는다

    def test_followup_window_then_closes(self):
        now = [1000.0]
        a, bus, q, asked, *_ = make_assistant({b"1": "해태 날씨", b"2": "내일은?", b"3": "그럼 모레는?"}, FakeEars(), clock=lambda: now[0])
        a.handle_segment(b"1")
        now[0] += 5
        self.assertEqual(a.handle_segment(b"2"), "command")      # 호출어 없이 12 s 안
        now[0] += 13
        self.assertEqual(a.handle_segment(b"3"), "discard")      # 창 닫힘
        self.assertEqual(asked, ["날씨", "내일은?"])

    def test_bare_wake_cues_then_next_is_command(self):
        a, bus, q, asked, *_ = make_assistant({b"1": "해태", b"2": "지금 몇 시야"}, FakeEars())
        self.assertEqual(a.handle_segment(b"1"), "wake")
        self.assertTrue(any(e["type"] == "wake" for e in drain(q)))
        self.assertEqual(asked, [])
        self.assertEqual(a.handle_segment(b"2"), "command")
        self.assertEqual(asked, ["지금 몇 시야"])

    def test_mute_closes_mic_and_ignores_segments(self):
        ears = FakeEars()
        a, bus, q, asked, *_ = make_assistant({b"w": "해태 시간"}, ears)
        a.set_muted(True)
        self.assertFalse(ears.open)
        self.assertEqual(bus.state["state"], "muted"); self.assertFalse(bus.state["mic"])
        self.assertEqual(a.handle_segment(b"w"), "ignored"); self.assertEqual(asked, [])
        a.set_muted(False)
        self.assertTrue(ears.open); self.assertEqual(bus.state["state"], "idle")

    def test_call_pause(self):
        ears = FakeEars()
        a, bus, q, asked, *_ = make_assistant({b"w": "해태 시간"}, ears)
        a.set_paused(True)
        self.assertFalse(ears.open); self.assertEqual(bus.state["state"], "paused-call")
        self.assertEqual(a.handle_segment(b"w"), "ignored")
        a.set_paused(False)
        self.assertTrue(ears.open); self.assertEqual(bus.state["state"], "idle")

    def test_stop_speaking_cancels(self):
        bus = listener.Bus(keep_turns=True)
        started = threading.Event()
        release = threading.Event()

        def tts(text):
            started.set()
            release.wait(2)
            yield b"\x10\x00" * 2400

        a = listener.Assistant(bus, lambda w: "해태 길게 말해줘", lambda t: iter([{"type": "chunk", "text": "아주 긴 문장입니다. "}, {"type": "done"}]),
                               tts, listener.NullSink, ears=None, chime=False, call_probe=lambda: False)
        th = threading.Thread(target=a.handle_segment, args=(b"x",)); th.start()
        self.assertTrue(started.wait(2))
        a.stop_speaking(); release.set(); th.join(5)
        self.assertFalse(th.is_alive()); self.assertEqual(bus.state["state"], "idle")

    def test_empty_reply_gets_fallback_text(self):
        a, bus, q, asked, *_ = make_assistant({b"w": "해태 시간"}, FakeEars(), ask_events=[{"type": "done", "is_error": False}])
        a.handle_segment(b"w")
        self.assertEqual(bus.turns[0]["bot"], "(빈 답이 왔어요)")

    def test_head_rescue_only_for_near_misses(self):
        import io as _io
        import wave as _wave
        b = _io.BytesIO()
        with _wave.open(b, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\x00\x00" * 16000 * 3)
        wavb = b.getvalue()
        heads = []
        a, bus, q, asked, *_ = make_assistant({wavb: "군비 지금 몇 시야"}, FakeEars())
        a.head_transcribe = lambda w: (heads.append(len(w)) or "해태")
        self.assertEqual(a.handle_segment(wavb), "command")                  # near-miss -> 앞 1.5초 재판정 -> 호출어
        self.assertEqual(asked, ["지금 몇 시야"]); self.assertEqual(a.gate.stats["head_rescued"], 1)
        self.assertLess(heads[0], len(wavb))                                  # 잘라 낸 구간만 다시 받아쓴다
        a2, bus2, q2, asked2, *_ = make_assistant({wavb: "군비 지금 몇 시야"}, FakeEars())
        a2.head_transcribe = lambda w: "안녕하세요"
        self.assertEqual(a2.handle_segment(wavb), "discard"); self.assertEqual(asked2, [])
        a3, bus3, q3, asked3, *_ = make_assistant({wavb: "오늘 저녁 뭐 먹을까"}, FakeEars())
        a3.head_transcribe = lambda w: (_ for _ in ()).throw(AssertionError("near-miss 가 아니면 부르지 않는다"))
        self.assertEqual(a3.handle_segment(wavb), "discard")

    def test_mute_between_stt_and_turn_is_dropped(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, FakeEars())
        a.transcribe = lambda w: (setattr(a, "muted", True) or "해태 시간")   # STT 가 끝나는 순간 음소거
        self.assertEqual(a.handle_segment(b"w"), "ignored")
        self.assertEqual((asked, spoken, a.brain_calls), ([], [], 0))
        self.assertEqual(len(bus.turns), 0)

    def test_mute_before_run_turn_check(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, FakeEars())
        a.muted = True
        a.run_turn("시간", 0.0)           # 직접 호출해도 마지막 확인에서 버린다
        self.assertEqual((asked, spoken, a.brain_calls), ([], [], 0))

    def test_mute_during_brain_stream_turn_finishes_and_speaks(self):
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, FakeEars())

        def ask(text):
            a.set_muted(True)             # 답이 오는 도중 음소거: 듣기만 끈다
            yield {"type": "chunk", "text": "첫 문장입니다. "}
            yield {"type": "chunk", "text": "둘째 문장입니다. "}
            yield {"type": "done"}
        a.ask = ask
        a.handle_segment(b"w")
        self.assertGreater(sinks[0].bytes, 0)                                  # 답은 끝까지 재생된다
        self.assertEqual(len(spoken), 2); self.assertEqual(len(bus.turns), 1); self.assertFalse(bus.turns[0].get("stopped"))
        self.assertEqual(bus.state["state"], "muted")                          # 끝나면 음소거 표시
        states = [(e["state"], e["muted"]) for e in drain(q) if e["type"] == "state"]
        self.assertIn(("speaking", True), states)                              # 말하는 동안에도 상태는 speaking, muted 표시만 켜졌다
        self.assertFalse(a.gate.is_open(a.clock()))                            # 음소거면 후속 창은 열지 않는다

    def test_mute_while_speaking_keeps_turn_and_hud_and_closes_only_the_mic(self):
        gate_play, started = threading.Event(), threading.Event()
        ears = FakeEars()
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, ears)
        hq = bus.hud_subscribe()

        def tts(text):
            started.set(); gate_play.wait(3)
            yield b"\x10\x00" * 2400
        a.tts = tts
        th = threading.Thread(target=a.handle_segment, args=(b"w",)); th.start()
        self.assertTrue(started.wait(3))
        turn = a.turn
        a.set_muted(True)
        self.assertFalse(turn.cancelled.is_set())                              # 턴을 취소하지 않는다
        self.assertFalse(ears.open)                                            # 마이크 스트림은 닫힌다
        gate_play.set(); th.join(5)
        self.assertGreater(sinks[0].bytes, 0)
        evs = drain(hq)
        self.assertTrue(any(e["type"] == "subtitle" and e["role"] == "assistant" for e in evs))   # HUD 자막은 계속 나온다
        self.assertIn("subtitle_end", [e["type"] for e in evs])

    def test_unmute_during_turn_reopens_mic_only_after_it_ends(self):
        started, gate_play = threading.Event(), threading.Event()
        ears = FakeEars()
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, ears)

        def tts(text):
            started.set(); gate_play.wait(3)
            yield b"\x10\x00" * 2400
        a.tts = tts
        th = threading.Thread(target=a.handle_segment, args=(b"w",)); th.start()
        self.assertTrue(started.wait(3))
        a.set_muted(True)
        self.assertFalse(ears.open)
        a.set_muted(False)
        self.assertFalse(ears.open)                                             # 말하는 중에는 마이크를 다시 열지 않는다(에코)
        gate_play.set(); th.join(5)
        self.assertTrue(ears.open)                                              # 끝나면 연다

    def test_call_pause_still_stops_playback(self):
        started, gate_play = threading.Event(), threading.Event()
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, FakeEars())

        def tts(text):
            started.set(); gate_play.wait(3)
            yield b"\x10\x00" * 2400
        a.tts = tts
        th = threading.Thread(target=a.handle_segment, args=(b"w",)); th.start()
        self.assertTrue(started.wait(3))
        turn = a.turn
        a.set_paused(True)                                                      # FaceTime 통화: 소리는 멈춘다
        self.assertTrue(turn.cancelled.is_set()); gate_play.set(); th.join(5)
        self.assertEqual(len(bus.turns), 0)

    def test_mute_after_synthesis_before_playback_still_plays(self):
        ready = threading.Event(); go = threading.Event()
        a, bus, q, asked, spoken, sinks = make_assistant({b"w": "해태 시간"}, FakeEars())

        def tts(text):
            ready.set(); go.wait(2)
            yield b"\x10\x00" * 2400
        a.tts = tts
        th = threading.Thread(target=a.handle_segment, args=(b"w",)); th.start()
        self.assertTrue(ready.wait(2))
        a.set_muted(True); go.set(); th.join(5)
        self.assertGreater(sinks[0].bytes, 0)                                   # 음소거는 재생을 막지 않는다

    def test_followup_window_is_announced_and_closes_on_mute(self):
        now = [1000.0]
        a, bus, q, asked, *_ = make_assistant({b"1": "해태 날씨", b"2": "해태"}, FakeEars(), clock=lambda: now[0])
        a.handle_segment(b"1")
        wins = [e["remaining"] for e in drain(q) if e["type"] == "window"]
        self.assertEqual(wins[0], 0.0); self.assertEqual(wins[-1], 12.0)       # 시작할 때 0, 답이 끝나면 12초
        a.set_muted(True)
        self.assertEqual([e["remaining"] for e in drain(q) if e["type"] == "window"][-1], 0.0)
        a.set_muted(False)
        a.handle_segment(b"2")                                                    # 호출어만 -> 10초 대기 창
        self.assertEqual([e["remaining"] for e in drain(q) if e["type"] == "window"][-1], 10.0)
        self.assertGreater(bus.snapshot()["window"], 0)

    def test_brain_failure_is_a_notice_not_a_crash(self):
        def ask(_t):
            raise OSError("down")
            yield
        bus = listener.Bus(keep_turns=True); q = bus.subscribe()
        a = listener.Assistant(bus, lambda w: "해태 시간", ask, lambda t: iter(()), listener.NullSink, chime=False, call_probe=lambda: False)
        a.handle_segment(b"x")
        self.assertTrue(any(e["type"] == "notice" for e in drain(q))); self.assertEqual(bus.state["state"], "idle")


class FakeSD(types.ModuleType):
    """sounddevice 대역: 미리 정한 블록열을 콜백으로 흘린다. 실제 마이크는 열지 않는다."""

    def __init__(self, blocks, devices=None):
        super().__init__("sounddevice")
        self.blocks = blocks
        self._devices = devices or [{"name": "MacBook Air 마이크", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0}]
        self.default = types.SimpleNamespace(device=[0, 0])
        outer = self

        class InputStream:
            def __init__(self, device, samplerate, channels, dtype, blocksize, callback):
                self.cb, self.n = callback, blocksize
                outer.opened = device

            def __enter__(self):
                def feed():
                    for b in outer.blocks:
                        time.sleep(0.002)
                        self.cb(b, self.n, None, None)
                threading.Thread(target=feed, daemon=True).start()
                return self

            def __exit__(self, *a):
                return False
        self.InputStream = InputStream

    def query_devices(self):
        return self._devices


def tone_block(n, amp):
    import numpy as np
    t = np.arange(n) / 16000.0
    return (amp * np.sin(2 * np.pi * 220 * t)).astype("<i2").reshape(-1, 1)


class EarsTests(unittest.TestCase):
    def run_ears(self, blocks, deaf=False, devices=None):
        import numpy as np
        fake = FakeSD(blocks, devices)
        sys.modules["sounddevice"] = fake
        got, acts = [], []
        ears = listener.Ears(lambda wav, job, t: got.append((len(wav), t)), lambda v, s: None, lambda k, d: acts.append(k))
        if deaf:
            ears.deaf_for(None)
        ears.start()
        time.sleep(1.2)
        ears.stop()
        sys.modules.pop("sounddevice", None)
        return got, acts, fake

    def test_vad_segments_speech_only(self):
        n = 800  # 50 ms @16k
        quiet = tone_block(n, 5)
        loud = tone_block(n, 4000)
        blocks = [quiet] * 10 + [loud] * 14 + [quiet] * 30   # 0.7 s 말 + 1.5 s 조용 -> 구간 1개
        got, acts, fake = self.run_ears(blocks)
        self.assertEqual(len(got), 1); self.assertIn("speech", acts); self.assertIn("mic-open", acts)

    def test_only_noise_gives_no_segment(self):
        got, acts, _ = self.run_ears([tone_block(800, 8)] * 60)
        self.assertEqual(got, [])

    def test_click_shorter_than_min_speech_is_dropped(self):
        blocks = [tone_block(800, 5)] * 8 + [tone_block(800, 4000)] * 3 + [tone_block(800, 5)] * 30
        got, *_ = self.run_ears(blocks)
        self.assertEqual(got, [])

    def test_deaf_drops_audio(self):
        blocks = [tone_block(800, 5)] * 5 + [tone_block(800, 4000)] * 14 + [tone_block(800, 5)] * 30
        got, *_ = self.run_ears(blocks, deaf=True)
        self.assertEqual(got, [])

    def test_blackhole_is_never_picked(self):
        sys.modules["sounddevice"] = FakeSD([], [{"name": "BlackHole 16ch", "max_input_channels": 16, "max_output_channels": 16, "default_samplerate": 48000.0},
                                                 {"name": "MacBook Air 마이크", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 48000.0}])
        try:
            idx, dev = listener.pick_device("input")
            self.assertIn("MacBook", dev["name"])
            os.environ["HOLODESK_IN"] = "blackhole"
            with self.assertRaises(listener.DeviceMissing):
                listener.pick_device("input")
        finally:
            os.environ.pop("HOLODESK_IN", None); sys.modules.pop("sounddevice", None)


class FakeSD2(types.ModuleType):
    """재연결/중복 스트림 검증용 sounddevice 대역."""

    def __init__(self, fail_first=0, feed=None, exit_delay_first=0.0, devices=None, pace=0.002, hook=None):
        super().__init__("sounddevice")
        self.pace, self.hook = pace, hook
        self.devices = devices or [{"name": "MacBook Air 마이크", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0}]
        self.default = types.SimpleNamespace(device=[0, 0])
        self.fail_first, self.feed, self.exit_delay_first = fail_first, feed or [], exit_delay_first
        self.opens = self.active = self.max_active = 0
        self.lock = threading.Lock()
        outer = self

        class InputStream:
            def __init__(s, device, samplerate, channels, dtype, blocksize, callback):
                s.cb, s.n = callback, blocksize

            def __enter__(s):
                with outer.lock:
                    outer.opens += 1
                    k = outer.opens
                    if k <= outer.fail_first:
                        raise OSError("device gone")
                    outer.active += 1
                    outer.max_active = max(outer.max_active, outer.active)
                s.k = k
                def feed():
                    for i, b in enumerate(outer.feed):
                        time.sleep(outer.pace)
                        if outer.hook:
                            outer.hook(i)
                        s.cb(b, s.n, None, None)
                threading.Thread(target=feed, daemon=True).start()
                return s

            def __exit__(s, *a):
                if s.k == 1 and outer.exit_delay_first:
                    time.sleep(outer.exit_delay_first)
                with outer.lock:
                    outer.active -= 1
                return False
        self.InputStream = InputStream

    def query_devices(self):
        return self.devices


class EarsResilienceTests(unittest.TestCase):
    def setUp(self):
        self.saved = (listener.BACKOFF_BASE, listener.BACKOFF_MAX, listener.STALL_S, listener.STOP_JOIN_S)
        listener.BACKOFF_BASE, listener.BACKOFF_MAX, listener.STALL_S, listener.STOP_JOIN_S = 0.05, 0.2, 0.3, 0.1

    def tearDown(self):
        listener.BACKOFF_BASE, listener.BACKOFF_MAX, listener.STALL_S, listener.STOP_JOIN_S = self.saved
        sys.modules.pop("sounddevice", None)

    def mk(self, fake):
        sys.modules["sounddevice"] = fake
        self.got, self.acts = [], []
        return listener.Ears(lambda wav, job, t: self.got.append(1), lambda v, s: None, lambda k, d: self.acts.append(k))

    SPEECH = [tone_block(800, 5)] * 10 + [tone_block(800, 4000)] * 14 + [tone_block(800, 5)] * 30

    def test_b1_retries_after_open_failure_and_recovers(self):
        fake = FakeSD2(fail_first=2, feed=self.SPEECH)
        ears = self.mk(fake); ears.start(); time.sleep(1.8); ears.stop()
        self.assertGreaterEqual(fake.opens, 3)
        self.assertGreaterEqual(len(self.got), 1)                # 재연결 뒤 정상 청취
        self.assertIn("unavailable", self.acts); self.assertIn("mic-open", self.acts)
        self.assertLess(self.acts.index("unavailable"), self.acts.index("mic-open"))   # 상태가 순서대로 정직하다

    def test_periodic_diagnostics_numbers_only(self):
        lines = []
        orig = listener.log
        listener.log = lines.append
        try:
            fake = FakeSD2(feed=[tone_block(800, 5)] * 30 + [tone_block(800, 4000)] * 14 + [tone_block(800, 5)] * 30)
            ears = self.mk(fake); ears.diag_every = 0.2
            ears.stats_hook = lambda: {"segments": 3, "accepted": 0, "near_dist": 1, "near_far": 0, "_near_window": "비밀창"}
            ears.start(); time.sleep(1.5); ears.stop()
        finally:
            listener.log = orig
        diag = [l for l in lines if l.startswith("mic stats")]
        self.assertTrue(diag)
        self.assertIn("max_rms=", diag[0]); self.assertIn("dev='MacBook", diag[0]); self.assertIn("segments=", diag[-1])
        self.assertTrue(all("비밀창" not in l for l in lines))     # 글자는 찍지 않는다

    def test_b1_no_retry_after_stop(self):
        fake = FakeSD2(fail_first=999)
        ears = self.mk(fake); ears.start(); time.sleep(0.3); ears.stop()
        n = fake.opens
        time.sleep(0.6)
        self.assertEqual(fake.opens, n)                          # 음소거/통화 중(=stop)에는 다시 열지 않는다
        self.assertFalse(ears.alive())

    def test_b1_backoff_grows_and_is_capped(self):
        fake = FakeSD2(fail_first=999)
        ears = self.mk(fake); ears.start(); time.sleep(1.2); ears.stop()
        # 대기 0.05, 0.1, 0.2, 0.2 … : 1.2초에 최대 ~8번, 고정 0.05 간격이면 ~24번
        self.assertLess(fake.opens, 14); self.assertGreaterEqual(fake.opens, 4)

    def test_b1_repicks_device_on_each_retry(self):
        black = [{"name": "BlackHole 16ch", "max_input_channels": 16, "max_output_channels": 16, "default_samplerate": 48000.0}]
        fake = FakeSD2(feed=[], devices=list(black))
        ears = self.mk(fake); ears.start(); time.sleep(0.3)
        self.assertEqual(fake.opens, 0)                           # 쓸 장치가 없다(BlackHole 은 거부)
        fake.devices.append({"name": "MacBook Air 마이크", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0})
        time.sleep(0.8)
        self.assertGreaterEqual(fake.opens, 1); self.assertIn("mic-open", self.acts)
        ears.stop()

    def test_b1_stalled_input_reopens(self):
        fake = FakeSD2(feed=[tone_block(800, 5)] * 5)             # 블록 5개 뒤로 입력이 멎는다
        ears = self.mk(fake); ears.start(); time.sleep(2.2); ears.stop()
        self.assertGreaterEqual(fake.opens, 2)

    def test_b2_slow_stop_never_opens_two_streams(self):
        fake = FakeSD2(exit_delay_first=0.7, feed=[tone_block(800, 5)] * 400)
        ears = self.mk(fake); ears.start(); time.sleep(0.3)
        self.assertEqual(fake.opens, 1)
        ears.stop()                                               # join(0.1) 이 시간 초과
        self.assertTrue(ears.alive())                             # 스레드를 놓치지 않는다
        ears.start()                                              # 거절되어야 한다
        self.assertEqual(fake.opens, 1)
        time.sleep(1.5)                                           # 첫 스레드가 내려간 뒤 정확히 한 번 다시 열린다
        self.assertEqual(fake.opens, 2); self.assertEqual(fake.max_active, 1)
        ears.stop(); time.sleep(0.4)
        self.assertEqual(fake.max_active, 1)

    def test_b2_muted_mic_stays_closed_if_stop_follows_slow_start(self):
        fake = FakeSD2(exit_delay_first=0.5, feed=[tone_block(800, 5)] * 400)
        ears = self.mk(fake); ears.start(); time.sleep(0.2)
        ears.stop(); ears.start(); ears.stop()                    # 끄기-켜기-끄기가 빠르게 이어져도
        time.sleep(1.2)
        self.assertEqual(fake.opens, 1)                           # 다시 열리지 않는다
        self.assertEqual(fake.active, 0); self.assertFalse(ears.alive())


class PacedSink:
    """실시간으로 재생되는 것처럼 write 가 50 ms 걸리는 가짜 스피커. 마지막 write 시각을 기록한다."""

    def __init__(self):
        self.times, self.aborted, self.ended = [], False, False

    def write(self, data):
        if self.aborted:
            raise OSError("aborted")
        time.sleep(0.05)
        self.times.append(time.time())

    def abort(self):
        self.aborted = True

    def end(self):
        self.ended = True


class StopTests(unittest.TestCase):
    def mk(self, ask, tts, sink, ears=None, barge=True):
        bus = listener.Bus(keep_turns=True)
        a = listener.Assistant(bus, lambda w: "해태 길게 말해줘", ask, tts, lambda: sink, ears=ears, chime=False,
                               call_probe=lambda: False, barge=barge)
        return a, bus

    @staticmethod
    def long_ask(_t):
        yield {"type": "chunk", "text": "아주 긴 이야기를 시작합니다. "}
        yield {"type": "chunk", "text": "그리고 계속 이어집니다. "}
        yield {"type": "done", "is_error": False}

    @staticmethod
    def long_tts(_t, *a):
        for _ in range(60):                           # 약 3초 분량
            yield b"\x10\x00" * 1200

    def test_stop_during_playback_ends_writes_within_150ms(self):
        sink = PacedSink()
        a, bus = self.mk(self.long_ask, self.long_tts, sink)
        th = threading.Thread(target=a.run_turn, args=("길게 말해줘", time.time())); th.start()
        deadline = time.time() + 3
        while len(sink.times) < 3 and time.time() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(len(sink.times), 3)
        t0 = time.time()
        a.stop_speaking()
        th.join(3)
        self.assertFalse(th.is_alive())
        self.assertLess(time.time() - t0, 0.4)                       # 턴 전체가 곧 끝난다
        self.assertLess(max(sink.times) - t0, 0.15)                  # 멈춘 뒤 150 ms 안에 마지막 write
        self.assertTrue(sink.aborted and sink.ended)
        self.assertEqual(bus.state["state"], "idle")
        self.assertTrue(bus.turns[-1].get("stopped")); self.assertGreater(bus.snapshot()["window"], 0)   # 후속 창이 바로 열린다

    def test_stop_does_not_wait_for_the_brain_stream(self):
        sink = PacedSink()

        def ask(_t):
            yield {"type": "chunk", "text": "첫 문장입니다. "}
            time.sleep(5)                                              # brain 이 오래 걸린다
            yield {"type": "chunk", "text": "늦은 문장입니다. "}
        a, bus = self.mk(ask, self.long_tts, sink)
        th = threading.Thread(target=a.run_turn, args=("x", time.time())); th.start()
        while len(sink.times) < 2:
            time.sleep(0.01)
        t0 = time.time(); a.stop_speaking(); th.join(3)
        self.assertFalse(th.is_alive()); self.assertLess(time.time() - t0, 0.5)    # 5초를 기다리지 않는다
        self.assertEqual(bus.state["state"], "idle"); self.assertTrue(bus.turns[-1]["stopped"])

    def test_stop_closes_the_in_flight_tts_response(self):
        closed = threading.Event()
        started = threading.Event()

        def tts(text, reg=None):
            if reg:
                reg(closed.set)                                        # HTTP 응답을 닫는 함수
            started.set()
            closed.wait(5)                                             # 응답이 닫힐 때까지 막혀 있다
            raise OSError("response closed")
            yield
        sink = PacedSink()
        a, bus = self.mk(self.long_ask, tts, sink)
        th = threading.Thread(target=a.run_turn, args=("x", time.time())); th.start()
        self.assertTrue(started.wait(3))
        t0 = time.time(); a.stop_speaking(); th.join(3)
        self.assertTrue(closed.is_set()); self.assertLess(time.time() - t0, 0.5)

    def _fake_output_sd(self, hang_stop=False):
        """콜백 방식 출력 스트림 대역: 별도 스레드가 20 ms 마다 콜백으로 소리를 가져간다. stop/close 가 영원히 막히는 장치도 흉내."""
        calls = []
        outer = self

        class RawOut:
            def __init__(self, **kw):
                self.cb = kw["callback"]; self.run = False; calls.append("open")

            def start(self):
                calls.append("start"); self.run = True
                def drive():
                    while self.run:
                        time.sleep(0.02)
                        self.cb(bytearray(960 * 2), 960, None, None)    # 24 kHz 20 ms = 480 frame; 넉넉히 960
                threading.Thread(target=drive, daemon=True).start()

            def stop(self):
                calls.append("stop")
                if hang_stop:
                    time.sleep(30)                                       # 멈춘 CoreAudio 흉내
                self.run = False

            def close(self): calls.append("close")

            def abort(self): calls.append("ABORT-called-on-stream")      # 이 구현은 부르면 안 된다
        fake = FakeSD([], [{"name": "MacBook Air 스피커", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0}])
        fake.RawOutputStream = RawOut
        sys.modules["sounddevice"] = fake
        return calls

    def test_device_sink_abort_is_instant_and_never_calls_portaudio_abort(self):
        calls = self._fake_output_sd()
        try:
            s = listener.DeviceSink()
            blocked = []

            def writer():
                try:
                    for _ in range(200):
                        s.write(b"\x01\x00" * 1200)                      # 50 ms 씩. 버퍼(250 ms)가 차면 기다린다
                except OSError:
                    blocked.append(time.time())
            th = threading.Thread(target=writer); th.start()
            time.sleep(0.5)
            self.assertTrue(th.is_alive())                               # 실시간 속도로 소리가 소비되는 동안 write 가 기다린다
            t0 = time.time(); s.abort(); th.join(1)
            self.assertFalse(th.is_alive()); self.assertLess(blocked[0] - t0, 0.1)          # abort 뒤 100 ms 안에 write 가 풀린다
            s.end(); time.sleep(0.2)
            self.assertNotIn("ABORT-called-on-stream", calls)
            self.assertIn("close", calls)
        finally:
            sys.modules.pop("sounddevice", None)

    def test_device_sink_end_never_blocks_even_if_the_device_hangs_on_stop(self):
        self._fake_output_sd(hang_stop=True)
        try:
            s = listener.DeviceSink()
            s.write(b"\x01\x00" * 480)
            t0 = time.time(); s.end()
            self.assertLess(time.time() - t0, 1.5)                        # 닫기는 별도 스레드: 멈춘 장치가 호출자를 잡지 못한다
        finally:
            sys.modules.pop("sounddevice", None)


class StuckStateRecoveryTests(unittest.TestCase):
    """실제 사고: 끼어들기 뒤 재생 스레드가 PortAudio write 에서 멈춰 상태가 'speaking' 에 갇히고 새 말이 처리되지 않았다."""

    class HungSink:
        """write 가 풀리지 않고 abort 도 소용없는 멈춘 장치."""
        def __init__(self):
            self.release = threading.Event(); self.n = 0
        def write(self, data):
            self.n += 1
            if self.n >= 2:
                self.release.wait(30)
        def abort(self): pass
        def end(self): pass

    def mk(self, sinks, texts, asked, ears=None):
        bus = listener.Bus(keep_turns=True)
        it = iter(sinks)
        a = listener.Assistant(bus, lambda w: texts[w], lambda t: (asked.append(t) or iter([{"type": "chunk", "text": "긴 답을 이어서 말합니다. "}, {"type": "done"}])),
                               StopTests.long_tts, lambda: next(it), ears=ears, chime=False, call_probe=lambda: False, barge=True)
        return a, bus

    def test_hung_speaker_write_is_reset_by_the_watchdog_and_next_wake_works(self):
        hung = self.HungSink(); good = PacedSink(); asked = []
        a, bus = self.mk([hung, good], {b"1": "해태 길게 말해줘", b"2": "해태 시간 알려줘"}, asked, ears=FakeEars())
        a.watchdog_s = 0.4
        a._watchdog_thread = threading.Thread(target=a._watchdog, daemon=True); a._watchdog_thread.start()
        th = threading.Thread(target=a.handle_segment, args=(b"1",)); th.start()
        time.sleep(0.3)
        self.assertEqual(bus.state["state"], "speaking")
        th.join(6)
        self.assertFalse(th.is_alive())                                   # 워치독이 턴을 끝냈다 (예전엔 120초 매달림)
        self.assertEqual(bus.state["state"], "idle"); self.assertFalse(a.busy.locked()); self.assertIsNone(a.turn)
        self.assertEqual(a.gate.stats["watchdog_resets"], 1)
        self.assertEqual(a.handle_segment(b"2"), "command")               # 다음 호출이 바로 먹는다
        self.assertEqual(asked[-1], "시간 알려줘")
        hung.release.set(); a._poll_stop.set()

    def test_barge_with_stop_word_returns_to_idle_and_next_wake_works(self):
        sink = PacedSink(); asked = []; ears = FakeEars()
        a, bus = self.mk([sink, PacedSink()], {b"1": "해태 길게 말해줘", b"s": "그만", b"2": "해태 날씨 알려줘"}, asked, ears=ears)
        th = threading.Thread(target=a.handle_segment, args=(b"1",)); th.start()
        while len(sink.times) < 3:
            time.sleep(0.01)
        a.on_barge(); th.join(3)
        self.assertFalse(th.is_alive()); self.assertEqual(bus.state["state"], "idle"); self.assertFalse(a.busy.locked())
        self.assertEqual(a.handle_segment(b"s"), "stop")                  # 멈춤 말: brain 으로 안 감
        self.assertEqual(asked, ["길게 말해줘"]); self.assertEqual(bus.state["state"], "idle")
        self.assertEqual(a.handle_segment(b"2"), "command")               # 다음 호출도 정상
        self.assertEqual(asked[-1], "날씨 알려줘"); self.assertEqual(bus.state["state"], "idle")

    def test_barge_with_command_runs_the_command_and_state_returns(self):
        sink = PacedSink(); asked = []
        a, bus = self.mk([sink, PacedSink()], {b"1": "해태 길게 말해줘", b"c": "아니 날씨 알려줘"}, asked, ears=FakeEars())
        th = threading.Thread(target=a.handle_segment, args=(b"1",)); th.start()
        while len(sink.times) < 3:
            time.sleep(0.01)
        a.on_barge(); th.join(3)
        self.assertEqual(a.handle_segment(b"c"), "command")
        self.assertEqual(asked[-1], "아니 날씨 알려줘"); self.assertEqual(bus.state["state"], "idle"); self.assertFalse(a.busy.locked())

    def test_utterance_during_a_busy_turn_is_retried_not_dropped(self):
        asked = []
        a, bus = self.mk([PacedSink()], {b"1": "해태 시간 알려줘"}, asked, ears=FakeEars())
        a.busy.acquire()                                           # 다른 턴이 아직 끝나는 중
        threading.Timer(0.4, a.busy.release).start()
        self.assertEqual(a.handle_segment(b"1"), "command")        # 예전엔 "command" 라고 하면서 말을 버렸다
        self.assertEqual(asked, ["시간 알려줘"])
        self.assertFalse(a.busy.locked())

    def test_busy_beyond_the_grace_reports_busy_and_does_not_start_a_turn(self):
        asked = []
        a, bus = self.mk([PacedSink()], {b"1": "해태 시간 알려줘"}, asked, ears=FakeEars())
        a.busy_grace_s = 0.2
        a.busy.acquire()
        try:
            self.assertEqual(a.handle_segment(b"1"), "busy")
            self.assertEqual(asked, [])
        finally:
            a.busy.release()

    def test_sink_is_closed_when_turn_construction_fails(self):
        class Sink(PacedSink):
            pass
        sink = Sink(); asked = []
        a, bus = self.mk([sink], {b"1": "해태 시간 알려줘"}, asked, ears=FakeEars())
        orig = listener.Turn
        listener.Turn = lambda *a_, **k: (_ for _ in ()).throw(RuntimeError("no threads"))
        try:
            with self.assertRaises(RuntimeError):
                a.run_turn("시간", time.time())
        finally:
            listener.Turn = orig
        self.assertTrue(sink.aborted and sink.ended)              # 스트림을 닫았다
        self.assertFalse(a.busy.locked()); self.assertEqual(bus.state["state"], "idle")

    def test_exception_in_cleanup_still_resets_everything(self):
        class BadEars(FakeEars):
            def end_speaking(self): raise RuntimeError("boom")
        asked = []
        a, bus = self.mk([PacedSink(), PacedSink()], {b"1": "해태 시간", b"2": "해태 날씨"}, asked, ears=BadEars())
        a.handle_segment(b"1")
        self.assertFalse(a.busy.locked()); self.assertIsNone(a.turn); self.assertEqual(bus.state["state"], "idle")
        self.assertEqual(a.handle_segment(b"2"), "command")               # 정리 중 예외가 나도 다음 턴이 돈다

    def test_turn_wait_returns_soon_after_cancel_even_if_playback_thread_is_stuck(self):
        hung = self.HungSink()
        turn = listener.Turn(StopTests.long_tts, hung, lambda v, s: None, lambda: None)
        turn.say("문장입니다."); turn.finish()
        time.sleep(0.4)
        t0 = time.time(); turn.cancel("stop"); turn.wait(120)
        self.assertLess(time.time() - t0, 3.0)                            # 120초가 아니라 취소 후 2초 안에 놓아준다
        hung.release.set()


class BargeTests(unittest.TestCase):
    ECHO_K = 0.15            # 스피커 -> 마이크 결합 (합성 에코)
    REF_RMS = 3000.0

    def setUp(self):
        self.saved = (listener.BACKOFF_BASE,)
        sys.modules.pop("sounddevice", None)

    def tearDown(self):
        sys.modules.pop("sounddevice", None)

    def run_mix(self, seconds, user_from=None, user_amp=3000.0, ref_on=True, enabled=True, user_to=None, echo_until=None):
        """50 ms 블록을 실시간으로 흘린다. 마이크 = 에코(0.15 x 출력) + (user_from 이후) 사용자 목소리. 가짜 스피커 출력은 note_ref 로 알린다."""
        import numpy as np
        n = int(seconds / 0.05)
        rng = np.random.default_rng(1)
        t = np.arange(800) / 16000.0
        blocks = []
        for i in range(n):
            echo_amp = self.ECHO_K * self.REF_RMS * 1.414 * (0.9 + 0.2 * rng.random())
            if echo_until is not None and i * 0.05 >= echo_until:
                echo_amp = 5.0                                           # 재생이 끊긴 뒤에는 에코가 사라진다
            amp = echo_amp * np.sin(2 * np.pi * 300 * t)
            if user_from is not None and i * 0.05 >= user_from and (user_to is None or i * 0.05 < user_to):
                amp = amp + user_amp * np.sin(2 * np.pi * 180 * t + 1.0)
            blocks.append(amp.astype("<i2").reshape(-1, 1))
        got, trig = [], []
        holder = {}
        ears = listener.Ears(lambda wav, job, tt: got.append(1), lambda v, s: None, lambda k, d: None)
        ears.barge_enabled = enabled
        ears.on_barge = lambda: trig.append(time.time())
        holder["e"] = ears
        fake = FakeSD2(feed=blocks, pace=0.05, hook=lambda i: ears.note_ref(self.REF_RMS) if ref_on else None)
        sys.modules["sounddevice"] = fake
        ears.start(); time.sleep(0.2)
        ears.begin_speaking()
        t_start = time.time()
        time.sleep(seconds + 0.3)
        ears.stop()
        return ears, trig, got, t_start

    def test_echo_only_never_triggers(self):
        ears, trig, got, _ = self.run_mix(3.2)
        self.assertEqual(trig, []); self.assertEqual(ears.barge_stats["triggers"], 0)
        self.assertEqual(ears.barge_stats["learned"], 1)
        self.assertGreater(ears.k, 0.1); self.assertLess(ears.k, 0.25)       # 결합계수를 제대로 배웠다 (~0.15)

    def test_user_voice_over_echo_triggers_after_250ms(self):
        ears, trig, got, t0 = self.run_mix(4.5, user_from=1.5, user_to=2.6, echo_until=2.0)
        self.assertEqual(len(trig), 1)
        delay = trig[0] - t0 - 1.5
        self.assertGreater(delay, 0.2); self.assertLess(delay, 0.75)           # 250 ms 유지 + 블록 지연
        self.assertEqual(ears.barge_stats["triggers"], 1)
        self.assertGreaterEqual(len(got), 1)                                   # 끼어든 말이 구간으로 이어졌다

    def test_user_speaking_during_learning_window_disables_barge_for_that_reply(self):
        ears, trig, got, _ = self.run_mix(3.0, user_from=0.0)
        self.assertEqual(trig, [])                                             # 알려진 한계: 에코로 오인해 둔감해진다
        self.assertGreater(ears.k, 0.5)

    def test_barge_disabled_ignores_speaking_state(self):
        ears, trig, got, _ = self.run_mix(3.0, user_from=1.0, enabled=False)
        self.assertEqual(trig, []); self.assertEqual(ears.barge_stats["triggers"], 0)

    def test_quiet_output_cannot_be_learned_so_no_barge(self):
        self.REF_RMS = 100.0                                                   # BARGE_REF_MIN(200) 미만
        ears, trig, got, _ = self.run_mix(3.0, user_from=1.5, user_amp=4000.0)
        self.assertEqual(trig, [])                                              # 출력이 너무 작아 배우지 못하면 끼어들기 없음


class BargeAssistantTests(unittest.TestCase):
    def test_barge_cuts_playback_and_next_segment_needs_no_wake_word(self):
        sink = PacedSink()
        ears = FakeEars()
        bus = listener.Bus(keep_turns=True)
        texts = {b"w": "해태 길게 말해줘", b"b": "아니 그거 말고 날씨 알려줘"}
        asked = []

        def ask(t):
            asked.append(t)
            yield {"type": "chunk", "text": "아주 긴 이야기를 시작합니다. "}
            yield {"type": "done", "is_error": False}
        a = listener.Assistant(bus, lambda w: texts[w], ask, StopTests.long_tts, lambda: sink, ears=ears, chime=False,
                               call_probe=lambda: False, barge=True)
        th = threading.Thread(target=a.handle_segment, args=(b"w",)); th.start()
        while len(sink.times) < 3:
            time.sleep(0.01)
        self.assertEqual(getattr(ears, "speaking_started", 0), 1)           # 소리가 나기 시작하면 끼어들기 감시로 전환
        t0 = time.time(); a.on_barge(); th.join(3)
        self.assertFalse(th.is_alive()); self.assertLess(max(sink.times) - t0, 0.15)
        self.assertTrue(bus.turns[-1]["stopped"]); self.assertEqual(ears.deaf_until, 0.0)   # 끼어든 말을 놓치지 않게 바로 듣는다
        self.assertEqual(a.handle_segment(b"b"), "command")                 # 호출어 없이 명령
        self.assertEqual(asked[-1], "아니 그거 말고 날씨 알려줘"); self.assertEqual(a.gate.stats["barge_ok"], 1)

    def test_stop_word_only_stops_and_false_trigger_is_counted(self):
        ears = FakeEars()
        bus = listener.Bus(keep_turns=True)
        texts = {b"s": "그만", b"n": "", b"h": "시청해주셔서 감사합니다"}
        asked = []
        a = listener.Assistant(bus, lambda w: texts[w], lambda t: (asked.append(t) or iter(())), lambda t: iter(()), listener.NullSink,
                               ears=ears, chime=False, call_probe=lambda: False, barge=True)
        a.gate.open_followup(time.time()); a.barge_pending = True               # on_barge 가 하는 일
        self.assertEqual(a.handle_segment(b"s"), "stop")                    # 멈추기만: brain 에 보내지 않는다
        self.assertEqual(asked, [])
        a.gate.open_followup(time.time()); a.barge_pending = True
        a.handle_segment(b"h")                                              # 환각 문장: 끼어들기 오탐
        self.assertEqual(a.gate.stats["barge_false"], 1)
        self.assertEqual(a.gate.stats["barge_ok"], 1)                  # 처음의 "그만" 은 정상적인 끼어들기

    def test_thinking_accepts_only_stop_on_mic(self):
        from unittest import mock
        ready, release = threading.Event(), threading.Event()
        ears, bus, stops = FakeEars(), listener.Bus(), []
        def slow(text):
            ready.set()
            release.wait(3)
            yield {"type": "done"}
        def interrupt(cmd):
            stops.append(cmd)
            release.set()
            return {"say": "멈췄어요."}
        a = listener.Assistant(bus, lambda w: w.decode(), slow, lambda t: iter(()), listener.NullSink,
                               ears=ears, chime=False, call_probe=lambda: False, interrupt=interrupt, approve=mock.Mock())
        with mock.patch.object(listener, "CANCEL_FLAG") as flag:
            flag.exists.return_value = True
            try:
                self.assertEqual(a.handle_segment("해태 길게 말해줘".encode(), mic=True), "command")
                self.assertTrue(ready.wait(1))
                self.assertEqual(ears.deaf[-1], 0)
                self.assertEqual(a.handle_segment("해태 1번 승인".encode(), mic=True), "discard")
                self.assertEqual(a.handle_segment("취소하지 마".encode(), mic=True), "discard")
                start = time.monotonic()
                self.assertEqual(a.handle_segment("아니, 됐어".encode(), mic=True), "stop")
                self.assertLess(time.monotonic() - start, 0.3)
                self.assertEqual(stops, ["아니, 됐어"])
                a.approve.assert_not_called()
                self.assertEqual(a.brain_calls, 1)
            finally:
                release.set()
                if a.busy.acquire(timeout=2):
                    a.busy.release()

    def test_barge_off_keeps_half_duplex(self):
        sink = PacedSink(); ears = FakeEars()
        a = listener.Assistant(listener.Bus(keep_turns=True), lambda w: "해태 말해줘", StopTests.long_ask, lambda t: iter([b"\x10\x00" * 2400]), lambda: sink,
                               ears=ears, chime=False, call_probe=lambda: False, barge=False)
        a.handle_segment(b"x")
        self.assertEqual(getattr(ears, "speaking_started", 0), 0)


class NoConversationStoreTests(unittest.TestCase):
    def test_default_bus_keeps_no_turns_and_turn_events_carry_no_text(self):
        bus = listener.Bus(); q = bus.subscribe()
        a = listener.Assistant(bus, lambda w: "해태 비밀 질문이에요", lambda t: iter([{"type": "chunk", "text": "비밀 답변입니다. "}, {"type": "done"}]),
                               lambda t: iter(()), listener.NullSink, chime=False, call_probe=lambda: False)
        a.handle_segment(b"x")
        evs = drain(q)
        turn = [e for e in evs if e["type"] == "turn"]
        self.assertEqual(len(turn), 1); self.assertNotIn("user", turn[0]); self.assertNotIn("bot", turn[0])
        self.assertEqual(bus.snapshot()["turns"], []); self.assertEqual(len(bus.turns), 0)      # 서버에 대화 기록이 남지 않는다


class TasksFeedTests(unittest.TestCase):
    RAW = {"schema": 1, "tasks": [
        {"id": "t-20261205-101526", "title": "내보내기 점검 " * 20, "summary": "전역 인덱스 줄 수 세기", "status": "running", "status_ko": "진행 중",
         "elapsed_s": 75, "steps": 12, "current": "파일을 읽는 중", "recent": [f"단계 {i}" for i in range(9)], "exported": []},
        {"id": "../evil", "title": "x", "status": "running"},                                   # 잘못된 id 는 버린다
        {"id": "t-2", "title": "<img src=x onerror=alert(1)>", "status": "weird", "elapsed_s": -5, "steps": "many",
         "exported": ["/home/me/Desktop/Haetae Results/2026-12-05_a.md", "../../../etc/passwd"]},
    ]}

    def test_sanitize(self):
        out = listener.sanitize_tasks(self.RAW)
        self.assertEqual([t["id"] for t in out], ["t-20261205-101526", "t-2"])
        a, b = out
        self.assertLessEqual(len(a["title"]), 80); self.assertEqual(len(a["recent"]), 5); self.assertEqual(a["recent"][-1], "단계 8")
        self.assertEqual((a["elapsed_s"], a["steps"], a["current"]), (75, 12, "파일을 읽는 중"))
        self.assertEqual(b["status"], "running"); self.assertEqual((b["elapsed_s"], b["steps"]), (0, 0))   # 이상한 값은 안전한 기본값
        self.assertEqual(b["exported"], ["2026-12-05_a.md", "passwd"])                                   # 경로가 아니라 파일 이름만
        self.assertEqual(listener.sanitize_tasks({"schema": 2, "tasks": []}), [])
        self.assertEqual(listener.sanitize_tasks("nope"), [])

    def test_next_line_passes_through_clipped_and_private_is_blank(self):
        mk = lambda **kw: listener.sanitize_tasks({"schema": 2, "tasks": [{"id": "t-20261205-101526", "status": "running", **kw}]})[0]["next"]
        self.assertEqual(mk(next="결과를 정리한다"), "결과를 정리한다")
        self.assertLessEqual(len(mk(next="가" * 200)), 60)
        self.assertEqual(mk(), ""); self.assertEqual(mk(next=5), "")
        self.assertEqual(mk(next="비밀 내용", next_private=True), "")                  # 비공개 작업은 보여 주지 않는다

    def test_partial_and_awaiting_approval_statuses_pass_through(self):
        for st in ("partial", "awaiting_approval"):
            out = listener.sanitize_tasks({"schema": 2, "tasks": [{"id": "t-20261205-101526", "status": st}]})
            self.assertEqual(out[0]["status"], st)

    def test_login_required_carries_a_sanitized_domain_only(self):
        mk = lambda login, st="login_required": listener.sanitize_tasks({"schema": 2, "tasks": [{"id": "t-20261205-101526", "status": st, "login": login}]})[0]
        self.assertEqual(mk({"kind": "login", "domain": "Naver.com"})["login"], {"kind": "login", "domain": "naver.com"})
        self.assertEqual(mk({"kind": "human", "domain": "coupang.com"})["login"]["kind"], "human")
        for bad in ("<img src=x>", "evil.com/path", "a.com\n", "naver.com ", "", "x", "한글.com", "\uff4eaver.com"):
            self.assertEqual(mk({"kind": "login", "domain": bad})["login"]["domain"], "", bad)    # 도메인 형식이 아니면 비운다
        self.assertEqual(mk({"kind": "zzz", "domain": "a.com"})["login"]["kind"], "login")
        self.assertEqual(mk("nope")["login"], {"kind": "login", "domain": ""})
        self.assertEqual(mk(None)["login"], {"kind": "login", "domain": ""})
        self.assertIsNone(mk({"kind": "login", "domain": "a.com"}, st="done")["login"])           # 로그인 필요가 아니면 싣지 않는다
        self.assertEqual(mk({"kind": "login", "domain": "a.com"})["status"], "login_required")

    def test_expired_heartbeat_removes_approval_and_recovers(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(listener.time, "time", return_value=1000) as clock:
            bus = listener.Bus()
            p = Path(d) / "feed"
            feed = listener.TasksFeed(bus, p)
            raw = {**self.RAW, "heartbeat": 1000,
                   "global": {"pending": [{"n": 1, "id": "aaaaaa", "one_click": True}], "needs_confirm": 1}}
            p.write_text(json.dumps(raw))
            feed.poll_once()
            self.assertTrue(bus.hud_snapshot()["pending"][0]["one_click"])
            clock.return_value = 1031
            feed.poll_once()
            self.assertTrue(bus.snapshot()["global"]["stale"])
            self.assertEqual(bus.hud_snapshot()["pending"], [])
            self.assertEqual(bus.hud_snapshot()["tasks"][0]["status_ko"], "갱신 중단")
            for invalid in (None, "now", 1100, 10 ** 500):
                p.write_text(json.dumps({**raw, "heartbeat": invalid}))
                feed.poll_once()
                self.assertTrue(bus.hud_snapshot()["stale"])
            p.write_text(json.dumps({**raw, "heartbeat": 1031}))
            feed.poll_once()
            self.assertFalse(bus.hud_snapshot()["stale"])
            self.assertEqual(len(bus.hud_snapshot()["pending"]), 1)

    def test_feed_publishes_only_on_change_and_survives_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tasks_live.json"
            bus = listener.Bus(keep_turns=True); q = bus.subscribe()
            feed = listener.TasksFeed(bus, p)
            feed.poll_once()                                           # 파일 없음 -> 빈 목록 (한 번)
            p.write_text(json.dumps(self.RAW)); feed.poll_once(); feed.poll_once()   # 두 번째는 변화 없음
            evs = [e for e in drain(q) if e["type"] == "tasks"]
            self.assertEqual([len(e["tasks"]) for e in evs], [0, 2])
            self.assertEqual(len(bus.snapshot()["tasks"]), 2)           # 새 구독자는 스냅샷으로 현재 목록을 받는다
            p.write_text("{broken"); feed.poll_once()
            self.assertEqual(len([e for e in drain(q) if e["type"] == "tasks"]), 1)    # 깨진 파일 = 빈 목록으로


class OpsSchemaV2Tests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fixtures_v2
        self.fx = fixtures_v2

    def test_v2_agents_and_global_are_sanitised(self):
        raw = self.fx.confirm()
        out = listener.sanitize_tasks(raw)
        self.assertEqual(out[0]["status"], "needs_confirm"); self.assertEqual(out[0]["agents"][0]["role"], "orchestrator")
        self.assertEqual(out[0]["agents"][1]["status"], "waiting")
        g = listener.sanitize_global(raw)
        self.assertEqual((g["running"], g["queued"], g["needs_confirm"], g["brain"], g["session_token_pct"]), (2, 1, 1, "idle", 12.5))

    def test_stress_fixture_8_tasks_20_agents_survive(self):
        out = listener.sanitize_tasks(self.fx.stress())
        self.assertEqual(len(out), 8)
        self.assertEqual(sum(1 for t in out for a in t["agents"] if a["role"] != "orchestrator"), 20)         # 일꾼 20개(+ 작업마다 오케스트레이터)
        self.assertEqual(len(json.dumps(out)), len(json.dumps(out)))                      # 직렬화 가능

    def test_hostile_agent_fields_are_clamped(self):
        raw = {"schema": 2, "tasks": [{"id": "t-1", "title": "x", "status": "running", "agents": [
            {"id": "a1", "role": "evil", "status": "pwned", "current": "<script>" * 50, "steps": -3, "model": "m" * 99, "recent": ["r" * 400] * 9},
            {"id": "bad id", "role": "writer"}] + [{"id": f"b{i}", "role": "writer"} for i in range(30)]}], "global": {"running": "many", "brain_state": "<b>" * 20, "session_token_pct": "x"}}
        t = listener.sanitize_tasks(raw)[0]
        a = t["agents"][0]
        self.assertEqual((a["role"], a["status"], a["steps"]), ("worker", "running", 0))
        self.assertLessEqual(len(a["current"]), 80); self.assertLessEqual(len(a["model"]), 24)
        self.assertEqual(len(a["recent"]), 5); self.assertLessEqual(len(a["recent"][0]), 100)
        self.assertLessEqual(len(t["agents"]), 12)                                           # 에이전트 수 상한
        g = listener.sanitize_global(raw)
        self.assertEqual(g["running"], 0); self.assertLessEqual(len(g["brain"]), 20); self.assertIsNone(g["session_token_pct"])

    def test_real_v2_agent_ids_and_fields(self):
        raw = {"schema": 2, "global": {"running": 1, "brain_state": "thinking", "session_token_pct": None}, "tasks": [{"id": "t-20261205-101526", "title": "x", "status": "running", "agents": [
            {"id": "main", "role": "orchestrator", "model": "claude-sonnet-5-5", "status": "running", "steps": 2, "current": "보조 에이전트 작업 중", "recent": ["a", "b"], "description": ""},
            {"id": "toolu_01A2B3C4D5E6F7G8H9I0J1K2L3M4N5", "role": "general", "model": "", "status": "done", "steps": 2, "current": "", "recent": ["웹 검색: 예시기업"], "description": "예시기업 회사 정보 수집" * 5}]}]}
        t = listener.sanitize_tasks(raw)[0]
        self.assertEqual([a["role"] for a in t["agents"]], ["orchestrator", "general"])
        self.assertLessEqual(len(t["agents"][1]["description"]), 40)
        self.assertEqual(listener.sanitize_global(raw)["brain"], "thinking")

    def test_v1_still_accepted_without_agents(self):
        out = listener.sanitize_tasks({"schema": 1, "tasks": [{"id": "t-1", "title": "a", "status": "running"}]})
        self.assertEqual(out[0]["agents"], [])


class CallProbeTests(unittest.TestCase):
    def test_probe_is_read_only_and_detects_lock(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "phone.lock"
            self.assertFalse(listener.call_active(p))
            self.assertFalse(p.exists())                     # 만들지 않는다
            p.write_text("x")
            self.assertFalse(listener.call_active(p))
            self.assertEqual(p.read_text(), "x")             # 자르지 않는다
            fd = os.open(p, os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                self.assertTrue(listener.call_active(p))
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)
            self.assertFalse(listener.call_active(p))


class PcmTests(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(listener.rms_level(0), 0.0)
        self.assertEqual(listener.rms_level(1e9), 1.0)
        self.assertAlmostEqual(listener.pcm_rms(array.array("h", [1000, -1000] * 10).tobytes()), 1000.0)
        self.assertGreater(len(listener.chime_pcm()), 1000)


if __name__ == "__main__":
    unittest.main()
