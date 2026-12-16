"""자비스 Holodesk 상시 음성: 마이크 -> VAD -> whisper -> 호출어 판정 -> brain -> TTS -> 스피커.

서버(server.py)가 노트북 마이크를 직접 연다(탭 포커스와 무관). phone.py 의 적응형 VAD 와 투기적 STT
방식을 복사해 썼다(phone.py 는 수정하지 않는다). 개인정보 규칙:
  - 호출어가 없는 구간의 받아쓰기는 버린다. 어디에도 보내거나 기록하지 않는다.
  - 로그에는 글자를 남기지 않는다(상태와 길이만).
  - 음소거/통화 중에는 마이크 스트림 자체를 닫는다(화면의 마이크 표시와 실제가 항상 같다).
반이중: 소리를 내는 동안과 끝난 뒤 0.3 초는 듣지 않는다. 호출어/그만 으로 끊는 barge-in 은
스피커 소리를 되먹임으로 호출어로 오인할 수 있어 만들지 않았다(화면의 '그만' 버튼/키로 멈춘다).
numpy/sounddevice 는 필요할 때만 불러온다(테스트는 가짜 소스를 쓴다).
"""
from __future__ import annotations

import collections
import fcntl
import inspect
import json
import io
import os
import queue
import re
import sys
import threading
import unicodedata
import time
import wave
from pathlib import Path

import wakeword as wakemod

STT_RATE = 16000
PCM_RATE = 24000
BLOCK_S = 0.05
VAD_MIN = float(os.environ.get("HOLODESK_VAD_MIN", "100"))      # 적응형: max(VAD_MIN, VAD_MULT x 잡음 바닥)
VAD_MULT = float(os.environ.get("HOLODESK_VAD_MULT", "8"))
VAD_FIXED = float(os.environ["HOLODESK_VAD_RMS"]) if os.environ.get("HOLODESK_VAD_RMS") else None
SILENCE_S = float(os.environ.get("HOLODESK_SILENCE_S", "1.0"))
SPEC_QUIET_BLOCKS = int(0.3 / BLOCK_S)
MIN_SPEECH_S = 0.35
MAX_UTT_S = 20.0
TAIL_S = 0.3                                                      # 소리 끝난 뒤 듣지 않는 꼬리
PHONE_LOCK = Path.home() / ".openjarvis" / "brain" / "phone.lock"
HISTORY = 10
BACKOFF_BASE = 1.0       # 마이크 재연결 대기(초): 1, 2, 4 … 최대 30
BACKOFF_MAX = 30.0
STABLE_S = 10.0          # 이만큼 열려 있었으면 대기시간을 처음부터
STALL_S = 4.0            # 입력 블록이 이만큼 안 오면 장치가 사라진 것으로 보고 다시 연다
STOP_JOIN_S = 3.0
BARGE = os.environ.get("HOLODESK_BARGE_IN", "1") != "0"   # 0 = 반이중(답하는 동안 듣지 않음)으로 되돌린다
BARGE_MARGIN = 10 ** (8 / 20)   # 예상 에코보다 +8 dB 이상 커야 사용자 말로 본다
BARGE_HOLD_S = 0.25             # 그 상태가 250 ms 이상 이어져야 끼어들기
BARGE_LEARN_S = 0.5             # 답 첫 0.5초 동안 스피커->마이크 결합계수를 배운다
BARGE_REF_MIN = 200.0           # 이보다 작은 TTS 출력(무음 구간)은 배우는 데 쓰지 않는다
# 음성 승인: 호출어 뒤의 말 전체가 이 짧은 명령과 같을 때만(긴 말은 그냥 brain 으로 간다). 결정은 데몬 코드가 한다. brain 은 보지도 정하지도 않는다.
# re.ASCII: 전각 숫자 거절. 결제 승인은 데몬이 거절한다(문자/전화로만).
APPROVE_RE = re.compile(r"(?:(\d{1,2})번\s*)?(승인|승인해|오케이 승인|거절|거절해)(?:해줘|할게)?", re.ASCII)
APPROVE_QUIET_S = 1.0       # 말하기(TTS)가 끝난 뒤 이 시간 안의 승인 말은 버린다(에코)


def parse_approval(cmd: str):
    """-> (n | None, 'approve'|'deny') 또는 None. 문장 부호는 지우고 공백은 하나로 모은다."""
    s = " ".join(re.sub(r"[^\w\s]", " ", unicodedata.normalize("NFC", cmd or ""), flags=re.UNICODE).split())
    m = APPROVE_RE.fullmatch(s)
    if not m:
        return None
    n = int(m.group(1)) if m.group(1) else None
    if n is not None and not 1 <= n <= 99:
        return None
    return n, ("deny" if m.group(2).startswith("거절") else "approve")


CANCEL_FLAG = Path.home() / ".openjarvis" / "brain" / "cancel.enabled"


def stop_target(text):
    brain_dir = str(Path(__file__).resolve().parent.parent / "brain")
    if brain_dir not in sys.path:
        sys.path.insert(0, brain_dir)
    import fastpath
    return fastpath.stop_target(text)


STOP_WORDS = {"그만", "그만해", "그만해줘", "멈춰", "멈춰줘", "잠깐", "잠깐만", "스톱", "정지", "stop"}
WATCHDOG_S = 3.0           # 스피커 write 한 번이 이보다 오래 막히면 장치가 멈춘 것: 턴을 강제로 끝낸다
DIAG_S = 10.0            # 진단 로그 간격(초): 장치 이름, 최대 RMS 등 숫자만


def log(msg: str) -> None:  # 글자(받아쓰기)는 절대 넘기지 않는다
    sys.stderr.write(f"holodesk-voice {msg}\n")
    sys.stderr.flush()


# ---------------------------------------------------------------- 오디오 도우미 (brain/phone.py 에서 복사)

class LinearResampler:
    def __init__(self, src: float, dst: float):
        self.step = src / dst
        self.pos = 0.0
        self.prev = None

    def process(self, x):
        import numpy as np
        x = np.asarray(x, dtype=np.float32)
        if self.step == 1.0:
            return x
        buf = x if self.prev is None else np.concatenate(([self.prev], x))
        if len(buf) < 2:
            self.prev = buf[-1] if len(buf) else self.prev
            return np.zeros(0, dtype=np.float32)
        last = len(buf) - 1
        idx = np.arange(self.pos, last, self.step)
        y = np.interp(idx, np.arange(len(buf)), buf).astype(np.float32)
        self.pos = (idx[-1] + self.step - last) if len(idx) else self.pos - last
        self.prev = buf[-1]
        return y


def normalize(x, target_peak: float = 0.6 * 32767, max_gain: float = 30.0):
    import numpy as np
    x = np.asarray(x, dtype=np.float32)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak <= 0:
        return x
    return x * min(max_gain, target_peak / peak)


def to_wav(pcm16: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16)
    return buf.getvalue()


def head_wav(wav: bytes, seconds: float = 1.5) -> bytes:
    """구간 앞 seconds 초만 잘라 wav 로 (호출어는 말머리에 있다)."""
    with wave.open(io.BytesIO(wav)) as w:
        n = min(w.getnframes(), int(w.getframerate() * seconds))
        return to_wav(w.readframes(n), w.getframerate())


def rms_level(rms: float) -> float:
    """int16 RMS -> 0..1 (화면용, 완만한 곡선)."""
    return max(0.0, min(1.0, (rms / 2500.0) ** 0.6))


def pcm_rms(pcm: bytes) -> float:
    n = len(pcm) // 2
    if not n:
        return 0.0
    import array
    a = array.array("h")
    a.frombytes(pcm[: n * 2])
    return (sum(v * v for v in a) / n) ** 0.5


# ---------------------------------------------------------------- 상태 버스 (SSE 로 나간다)

_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2064\ufeff]")
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_MD_LINK = re.compile(r"!?\[([^\[\]]{0,200})\]\([^)]*\)?")     # [글](주소) -> 글 (주소는 버린다)
_MD_LEFT = re.compile(r"\]\(|\[\]|[\[\]]")                       # 남은 링크 기호


def card_text(v, n: int) -> str:
    """카드 칸: 마크다운 링크는 글만 남기고, URL 과 남은 링크 기호를 지운다."""
    if not isinstance(v, str):
        return ""
    return hud_clean(_MD_LEFT.sub("", _URL.sub("", _MD_LINK.sub(r"\1", v))), n)


def hud_clean(v, n: int = 200) -> str:
    """HUD 로 나가는 글: 문자열만, 제어/방향 문자 제거, 공백 정리, 길이 제한."""
    if not isinstance(v, str):
        return ""
    return " ".join(_CTRL.sub(" ", unicodedata.normalize("NFC", v)).split())[:n]


def hud_card(raw) -> list[str]:
    """데몬이 답에 붙이는 정보 카드 -> 최대 4줄, 합계 160자. URL 은 지운다(웹 원문이 아니라 짧은 요약만)."""
    if isinstance(raw, str):
        items = raw.splitlines()
    elif isinstance(raw, list):
        items = [x for x in raw if isinstance(x, str)]
    else:
        return []
    out, budget = [], 160
    for x in items:
        s = hud_clean(_URL.sub("", x), 60)
        if not s:
            continue
        s = s[:budget]
        out.append(s)
        budget -= len(s)
        if len(out) == 4 or budget <= 0:
            break
    return out


CARD_KINDS = ("list", "table", "schedule", "weather", "draft", "text", "compare")


def hud_compare_rows(src) -> list[list[str]] | None:
    """compare 카드: 머리 행(칸 20자) + 데이터 행 5개 이하(칸 40자), 모든 행이 같은 칸 수(2~3). 어기면 None."""
    if len(src) > 6:
        return None
    rows = []
    for i, x in enumerate(src):
        if not isinstance(x, list) or not all(isinstance(c, str) for c in x):
            return None
        row = [card_text(c, 20 if i == 0 else 40) for c in x]
        rows.append(row)
    if len(rows) < 2 or not 2 <= len(rows[0]) <= 3 or any(len(r) != len(rows[0]) for r in rows):
        return None
    return rows


def hud_card_typed(raw):
    """데몬이 보내는 정보 카드 -> {kind, title, rows[[cell]], lines} 또는 None.
    typed: {kind: list|table|schedule|weather|draft|text, title, rows: [[cell x<=4] x<=6]}. 예전 형식(문자열/문자열 목록/{label,value} 행)은 줄 하나짜리 행으로 올린다.
    길이 제한은 여기서 다시 건다: title 40, 칸 40, 행당 4칸, 6행, 합계 600. URL/제어/방향 문자 제거. 모르는 kind 는 text."""
    if isinstance(raw, dict):
        kind = raw.get("kind") if raw.get("kind") in CARD_KINDS else "text"    # "summary" never comes from an answer
        title = card_text(raw.get("title"), 40)
        src = raw.get("rows") if isinstance(raw.get("rows"), list) else []
        if kind == "compare":
            rows = hud_compare_rows(src)
            if rows is None:
                return None
            return {"kind": "compare", "title": title, "rows": rows, "lines": [" · ".join(r) for r in rows][:4]}
    else:
        old = hud_card(raw)
        if not old:
            return None
        kind, title, src = "text", "", old
    rows, budget = [], 600
    for x in src:
        if isinstance(x, str):
            cells = [x]
        elif isinstance(x, dict):
            cells = [x.get("label"), x.get("value")]
        elif isinstance(x, list):
            cells = x
        else:
            continue
        row = [card_text(c, 40) for c in cells[:4]]   # 칸 위치를 지킨다: 가운데 빈 칸은 그대로
        while row and not row[-1]:
            row.pop()                                                                        # 끝의 빈 칸만 뺀다
        if not row:
            continue
        cost = sum(len(c) for c in row)
        if cost > budget:
            break
        rows.append(row)
        budget -= cost
        if len(rows) == 6:
            break
    if not rows and not title:
        return None
    return {"kind": kind, "title": title, "rows": rows, "lines": [" ".join(c for c in r if c) for r in rows][:4]}


HUD_PROFILES = ("web", "private", "browser", "app", "dev", "watch")


def hud_tasks(tasks: list) -> list[dict]:
    """작업 카드(정리된 사본) -> HUD 용. 비공개 작업은 종류만: 제목/다음 줄을 비운다."""
    out = []
    for t in tasks or []:
        private = t.get("profile") == "private"
        out.append({"id": t["id"], "title": "비공개 작업" if private else hud_clean(t.get("title"), 80),
                    "status": t["status"], "status_ko": t.get("status_ko", ""), "elapsed_s": t.get("elapsed_s", 0),
                    "next": "" if private else hud_clean(t.get("next"), 60), "private": private,
                    "progress": t.get("progress") or {},
                    # profile name only (no content): drives the HUD profile chip
                    "profile": t.get("profile") if t.get("profile") in HUD_PROFILES else "web"})
    return out


SUMMARY_STATUS = {"done": "완료", "partial": "일부 완료", "login_required": "로그인 필요", "awaiting_approval": "승인 대기"}


def fmt_elapsed(s: int) -> str:
    s = max(0, int(s or 0))
    if s < 60:
        return f"{s}초"
    if s < 3600:
        return f"{s // 60}분 {s % 60}초" if s % 60 else f"{s // 60}분"
    return f"{s // 3600}시간 {(s % 3600) // 60}분"


def task_summary_card(t: dict) -> dict:
    """작업이 끝나거나 멈췄을 때 HUD 에 띄우는 요약 카드. 정리된 작업 기록의 정해진 필드만 쓴다(작업 결과 글은 없음).
    비공개 작업은 제목 대신 '비공개 작업'."""
    private = t.get("profile") == "private"
    n = t.get("exported_n", len(t.get("exported") or []))
    return {"kind": "summary", "title": "비공개 작업" if private else hud_clean(t.get("title"), 40),
            "rows": [["상태", SUMMARY_STATUS.get(t.get("status"), "")], ["걸린 시간", fmt_elapsed(t.get("elapsed_s", 0))],
                     ["결과 파일", f"{n}개"]]}


def hud_pending(glob: dict) -> list[dict]:
    # Bubble renders only the title in its heading. Keep the read-back body intact.
    def heading(p):
        title = PRIVATE_TITLE if p.get("private") else hud_clean(p.get("title"), 60)
        handle = p.get("id")
        return f"{handle} · {title}" if isinstance(handle, str) and PENDING_ID_RE.fullmatch(handle) else title

    return [{"n": p["n"], "id": p.get("id", ""), "title": heading(p),
             "kind": p.get("kind", ""), "body": "" if p.get("private") else p.get("body", ""),
             "one_click": bool(p.get("one_click")) and not p.get("private")}
            for p in (glob or {}).get("pending") or [] if isinstance(p, dict) and isinstance(p.get("n"), int)]


class Bus:
    """마지막 상태와 최근 대화를 들고 있다가 구독자(SSE)에게 이벤트를 나눠 준다."""

    def __init__(self, keep_turns: bool = False):
        # 대화 기록은 서버에 쌓아 두지 않는다(프라이버시). 테스트만 keep_turns=True 로 확인용 사본을 둔다.
        self.keep_turns = keep_turns
        self.lock = threading.Lock()
        self.subs: list[queue.Queue] = []
        self.state = {"state": "starting", "detail": "", "mic": False, "muted": False, "barge": False}
        self.turns: collections.deque = collections.deque(maxlen=HISTORY)
        self.telemetry = {"latency_ms": None, "model": None, "stt_ms": None}
        self._last_level = 0.0
        self.tasks_global: dict = {}
        self.tasks: list = []      # 위임된 작업 현황(정리된 사본). 새 구독자에게 스냅샷으로 준다
        self.hud_subs: list[queue.Queue] = []   # 데스크톱 HUD(/api/hud) 구독자: 자막/카드 글자는 이 채널로만 나간다(/api/events 와 분리)
        self.hud_seq = 0
        self.presence_visible = False       # Holodesk 화면이 보이고 포커스가 있다고 마지막으로 알려 온 값
        self.presence_at = 0.0              # 그 하트비트 시각(time.time)
        self.window_until = 0.0    # 호출어 없이 듣는 시간이 끝나는 시각(time.time)
        self.task_status: dict = {}  # id -> 마지막으로 본 상태 (요약 카드는 상태가 바뀔 때만)

    def snapshot(self) -> dict:
        with self.lock:
            return {"type": "snapshot", **self.state, "turns": list(self.turns), "telemetry": dict(self.telemetry),
                    "window": max(0.0, round(self.window_until - time.time(), 1)), "tasks": list(self.tasks), "global": dict(self.tasks_global)}

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=400)
        with self.lock:
            self.subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subs:
                self.subs.remove(q)

    def hud_subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=100)
        with self.lock:
            self.hud_subs.append(q)
        return q

    def hud_unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.hud_subs:
                self.hud_subs.remove(q)

    PRESENCE_TTL_S = 10.0

    def set_presence(self, visible: bool) -> None:
        with self.lock:
            before = self._holodesk_visible_locked(time.time())
            self.presence_visible, self.presence_at = bool(visible), time.time()
            after = self._holodesk_visible_locked(self.presence_at)
        if before != after:
            self.hud_publish({"type": "presence", "holodesk_visible": after})

    def _holodesk_visible_locked(self, now: float) -> bool:
        return self.presence_visible and now - self.presence_at < self.PRESENCE_TTL_S

    def holodesk_visible(self, now: float | None = None) -> bool:
        """하트비트가 10 s 안에 '보임' 이라고 했을 때만 True. 하트비트가 끊기면(창을 닫음) 저절로 False."""
        with self.lock:
            return self._holodesk_visible_locked(now if now is not None else time.time())

    def hud_snapshot(self) -> dict:
        with self.lock:
            return {"type": "hello", "state": self.state.get("state"), "muted": bool(self.state.get("muted")),
                    "stale": bool(self.tasks_global.get("stale")),
                    "tasks": hud_tasks(self.tasks), "pending": hud_pending(self.tasks_global), "workers": self.tasks_global.get("workers"),
                    "holodesk_visible": self._holodesk_visible_locked(time.time()),
                    "taint": (self.tasks_global or {}).get("taint") or {"on": False, "turns_left": 0},
                    "live": (self.tasks_global or {}).get("live") or {"on": False, "paused": False, "watching": False}}

    def hud_publish(self, ev: dict) -> None:
        with self.lock:
            subs = list(self.hud_subs)
            if ev.get("type") == "subtitle":
                self.hud_seq += 1
                ev = {**ev, "seq": self.hud_seq}
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass

    def pulse(self, p: dict) -> None:
        if p.get("actor") == "brain" and p.get("outcome") != "deny":      # 생각하는 중에 도구가 돌기 시작하면 "찾는 중"
            with self.lock:
                cur = self.state.get("state")
                det = self.state.get("detail", "")
                mic, muted = self.state.get("mic", False), self.state.get("muted", False)
            if cur == "thinking":
                self.set_state("searching", det, mic=mic, muted=muted)
        """작업 흐름 지도 펄스(이름만). 화면(/api/events)과 HUD(/api/hud) 둘 다 받는다."""
        self.publish(p)
        self.hud_publish(p)

    def hud_subtitle(self, role: str, text: str) -> None:
        text = hud_clean(text, 4000)
        for i in range(0, len(text), 200):                     # 한 이벤트 200자 이하
            piece = text[i:i + 200].strip()
            if piece and self.hud_subs:
                self.hud_publish({"type": "subtitle", "role": role, "text": piece, **({"dim": True} if role == "user" else {})})

    def publish(self, ev: dict) -> None:
        with self.lock:
            subs = list(self.subs)
        for q in subs:
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass  # 느린 화면은 이벤트를 건너뛴다

    def set_state(self, state: str, detail: str = "", **kw) -> None:
        with self.lock:
            self.state.update({"state": state, "detail": detail, "barge": False, **kw})
            ev = {"type": "state", **self.state}
        self.publish(ev)
        self.hud_publish({"type": "state", "state": ev.get("state"), "muted": bool(ev.get("muted"))})

    def level(self, v: float, src: str) -> None:
        now = time.time()
        if now - self._last_level < 0.04:  # 최대 ~25 Hz
            return
        self._last_level = now
        self.publish({"type": "level", "v": round(v, 3), "src": src})

    def set_tasks(self, tasks: list, glob: dict | None = None) -> None:
        with self.lock:
            self.tasks = tasks
            self.tasks_global = glob or {}
            summaries = []
            seen = {}
            for t in tasks or []:
                st, before = t.get("status"), self.task_status.get(t.get("id"))
                seen[t.get("id")] = st
                if not self.tasks_global.get("stale") and st in SUMMARY_STATUS and before is not None and before != st:   # a change we saw happen, not a restart
                    summaries.append(task_summary_card(t))
            self.task_status = seen
        self.publish({"type": "tasks", "tasks": tasks, "global": glob or {}})
        self.hud_publish({"type": "tasks", "stale": bool((glob or {}).get("stale")), "tasks": hud_tasks(tasks), "pending": hud_pending(glob or {}), "workers": (glob or {}).get("workers"),
                          "taint": (glob or {}).get("taint") or {"on": False, "turns_left": 0}})
        for c in summaries[-1:]:                            # newest one only: one info card at a time
            self.hud_publish({"type": "card", **c, "lines": [" ".join(r) for r in c["rows"]]})

    def set_window(self, remaining: float) -> None:
        """호출어 없이 듣는 창(후속 12 s / 호출어만 말한 뒤 10 s). 0 이면 닫힘. 화면이 카운트다운을 그린다."""
        with self.lock:
            self.window_until = time.time() + max(0.0, remaining)
        self.publish({"type": "window", "remaining": round(max(0.0, remaining), 1)})

    def add_turn(self, turn: dict) -> None:
        if self.keep_turns:
            with self.lock:
                self.turns.append(turn)
        # 이벤트에는 글자(명령/답)를 싣지 않는다: 화면은 자막 페이드 타이밍과 텔레메트리만 필요하다
        self.publish({"type": "turn", **{k: v for k, v in turn.items() if k not in ("user", "bot")}})


# ---------------------------------------------------------------- 마이크

class DeviceMissing(RuntimeError):
    pass


def _bad_name(name: str) -> bool:
    return "blackhole" in name.lower()  # phone.py 의 가상 장치는 절대 건드리지 않는다


def pick_device(kind: str):
    """kind: input|output. 환경변수 HOLODESK_IN/OUT(이름 일부) > 기본 장치 > MacBook. BlackHole 은 거부."""
    import sounddevice as sd
    devs = sd.query_devices()
    ch = "max_input_channels" if kind == "input" else "max_output_channels"
    want = os.environ.get("HOLODESK_IN" if kind == "input" else "HOLODESK_OUT", "").lower()
    if want:
        for i, d in enumerate(devs):
            if want in d["name"].lower() and d[ch] > 0 and not _bad_name(d["name"]):
                return i, d
        raise DeviceMissing(f"{kind} 장치 '{want}' 없음")
    default = sd.default.device[0 if kind == "input" else 1]
    if default is not None and default >= 0 and devs[default][ch] > 0 and not _bad_name(devs[default]["name"]):
        return default, devs[default]
    for i, d in enumerate(devs):
        if "macbook" in d["name"].lower() and d[ch] > 0:
            return i, d
    raise DeviceMissing(f"사용할 {kind} 장치를 찾지 못했어요")


class Ears:
    """연속 청취. 말이 끝나면 on_segment(wav16k, job|None, t_end) 를 부른다(별도 스레드)."""

    def __init__(self, on_segment, on_level, on_activity, transcribe=None, silence_s: float = SILENCE_S):
        self.on_segment, self.on_level, self.on_activity = on_segment, on_level, on_activity
        self.transcribe = transcribe
        self.silence_s = silence_s
        self.floor = None
        self.deaf_until = 0.0
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self.barge_enabled = BARGE
        self.speaking = False          # 답하는 중: 마이크를 열어 둔 채 에코 기준으로 끼어들기를 감시한다
        self.on_barge = None           # () -> None : 끼어들기가 감지되면 부른다
        self.ref_hist: collections.deque = collections.deque()
        self.k = None                  # 스피커->마이크 결합계수(이번 답에서 배운 값)
        self.learn: list = []
        self.speak_t0 = None
        self.hit_since = None
        self.barge_stats = {"triggers": 0, "learned": 0, "unlearned": 0}
        self.stats_hook = None     # () -> dict : 호출어 판정 개수(글자 없음)를 진단 로그에 같이 찍는다
        self.diag_every = DIAG_S
        self._deaf_by_stop = False
        self._want_start = False   # 이전 스레드가 내려가는 중에 start 가 오면, 끝난 뒤 한 번만 다시 연다
        self._segq: queue.Queue = queue.Queue()
        self._worker = None
        self.open = False

    # -- 제어
    def deaf_for(self, seconds: float | None) -> None:
        """None = 풀릴 때까지, 숫자 = 지금부터 그만큼."""
        self._deaf_by_stop = False
        self.deaf_until = float("inf") if seconds is None else time.time() + seconds

    def start(self) -> None:
        with self._lock:
            t = self._thread
            if t and t.is_alive():
                if self._stop.is_set():      # 아직 닫히는 중: 겹쳐서 열지 않는다. 끝나면 한 번만 다시 연다.
                    self._want_start = True
                return
            self._launch()

    def _launch(self) -> None:
        if self._deaf_by_stop:           # stop() 이 걸어 둔 귀막기만 푼다
            self.deaf_until, self._deaf_by_stop = 0.0, False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), daemon=True, name="ears")
        self._thread.start()
        if not self._worker or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._segment_loop, daemon=True, name="ears-seg")
            self._worker.start()

    def stop(self) -> None:
        with self._lock:
            self._want_start = False
            self._stop.set()
            self.deaf_until, self._deaf_by_stop = float("inf"), True   # 스레드가 늦게 내려가도 그 사이 소리는 버린다
            t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=STOP_JOIN_S)
            if t.is_alive():
                log("mic close is slow; keeping the thread, start() will not open a second stream")
                return                        # _thread 를 지우지 않는다: 스트림은 하나만
        with self._lock:
            if self._thread is t and not (t and t.is_alive()):
                self._thread = None
            if not (self._thread and self._thread.is_alive()):
                self.open = False

    # -- 끼어들기(barge-in): 답하는 동안에도 마이크를 열어 두고, TTS 출력으로 예상한 에코보다 충분히 큰 소리만 사용자 말로 본다
    def begin_speaking(self) -> None:
        self.speaking = True
        self.deaf_until, self._deaf_by_stop = 0.0, False
        self.k, self.learn, self.speak_t0, self.hit_since = None, [], None, None
        self.ref_hist.clear()

    def end_speaking(self) -> None:
        self.speaking = False

    def note_ref(self, rms: float) -> None:
        """TTS 출력 조각(50 ms)의 RMS. 재생 직전에 부른다."""
        now = time.time()
        self.ref_hist.append((now, rms))
        while self.ref_hist and now - self.ref_hist[0][0] > 1.0:
            self.ref_hist.popleft()
        if self.speak_t0 is None and rms > BARGE_REF_MIN:
            self.speak_t0 = now

    def _ref_recent(self, now: float) -> float:
        # 출력 버퍼 지연을 감안해 최근 0.35초의 최대값을 기준으로 삼는다
        return max((r for t, r in self.ref_hist if now - 0.35 <= t <= now + 0.05), default=0.0)

    def _barge_check(self, now: float, rms: float) -> bool:
        t0 = self.speak_t0
        if t0 is None:
            return False
        ref = self._ref_recent(now)
        if self.k is None:
            if now - t0 < BARGE_LEARN_S:
                if ref > BARGE_REF_MIN:
                    self.learn.append(rms / ref)
                return False
            if len(self.learn) < 4:                      # 배울 수 없었다: 이번 답은 끼어들기 없음(반이중)
                self.barge_stats["unlearned"] += 1
                self.k = float("inf")
                return False
            s = sorted(self.learn)
            self.k = s[len(s) // 2]                      # 중앙값: 일시적인 소리에 휘둘리지 않는다
            self.barge_stats["learned"] += 1
        if self.k == float("inf"):
            return False
        thr = max(BARGE_MARGIN * self.k * ref, self.threshold())
        if rms > thr:
            self.hit_since = self.hit_since or now
            if now - self.hit_since >= BARGE_HOLD_S:
                self.hit_since = None
                return True
        else:
            self.hit_since = None
        return False

    def alive(self) -> bool:
        t = self._thread
        return bool(t and t.is_alive())

    # -- VAD
    def threshold(self) -> float:
        return VAD_FIXED if VAD_FIXED is not None else max(VAD_MIN, VAD_MULT * (self.floor or 0.0))

    def _update_floor(self, rms: float) -> None:
        if self.floor is None:
            self.floor = rms
        elif rms < self.floor:
            self.floor = 0.7 * self.floor + 0.3 * rms
        else:
            self.floor = min(self.floor * 1.002 + 0.01, rms)

    def _segment_loop(self) -> None:
        while True:
            item = self._segq.get()
            try:
                self.on_segment(*item)
            except Exception as exc:  # noqa: BLE001
                log(f"segment error {type(exc).__name__}")

    def _wav(self, frames, rate) -> bytes:
        import numpy as np
        audio = normalize(LinearResampler(rate, STT_RATE).process(np.concatenate(frames)))
        return to_wav(np.clip(np.round(audio), -32768, 32767).astype("<i2").tobytes(), STT_RATE)

    def _speculate(self, frames, rate) -> dict:
        job = {"wav": self._wav(frames, rate), "done": threading.Event(), "text": None, "t0": time.time()}

        def run():
            try:
                job["text"] = self.transcribe(job["wav"])
            except Exception:  # noqa: BLE001
                job["text"] = None
            finally:
                job["done"].set()
        threading.Thread(target=run, daemon=True, name="stt-spec").start()
        return job

    def _run(self, stop: threading.Event) -> None:
        """장치가 없거나 끊기면(AirPods 연결/해제 등) 1,2,4 … 30초 간격으로 다시 고른 장치로 열어 본다.
        stop 이 서면(음소거·통화 중) 재시도하지 않는다."""
        delay = BACKOFF_BASE
        try:
            while not stop.is_set():
                t0 = time.time()
                err = self._session(stop)
                self.open = False
                if stop.is_set():
                    break
                if time.time() - t0 >= STABLE_S:
                    delay = BACKOFF_BASE
                self.on_activity("unavailable", f"{err} — {delay:.0f}초 뒤 다시 시도해요")
                log(f"mic retry in {delay:.0f}s")
                if stop.wait(delay):
                    break
                delay = min(BACKOFF_MAX, delay * 2)
        finally:
            self.open = False
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None
                    if self._want_start:
                        self._want_start = False
                        self._launch()

    def _session(self, stop: threading.Event) -> str | None:
        """마이크 하나를 열어 stop 이 설 때까지 듣는다. 정상 종료는 None, 실패는 사유 문장."""
        import numpy as np
        import sounddevice as sd
        try:
            idx, dev = pick_device("input")      # 매번 다시 고른다 (장치가 바뀌었을 수 있다)
        except Exception as exc:  # noqa: BLE001
            log(f"mic unavailable: {exc}")
            return str(exc)
        rate = float(dev["default_samplerate"])
        block = int(rate * BLOCK_S)
        qu: queue.Queue = queue.Queue()

        def cb(indata, n, t, status):
            qu.put(indata.copy())

        frames, pre, spec = [], [], {}
        loud = speech = quiet = 0
        t_start = 0.0
        last_block = time.time()
        d_t0, d_blocks, d_deaf, d_max, d_segs, d_short = time.time(), 0, 0, 0.0, 0, 0

        def diag(now, t0, blocks, deaf, mx, segs, short):
            """DIAG_S 마다 숫자만 한 줄: 장치 이름, 블록 수, 최대 RMS, VAD 문턱, 구간 수, 호출어 판정 개수."""
            if not self.diag_every or now - t0 < self.diag_every:
                return t0, blocks, deaf, mx, segs, short
            wk = self.stats_hook() if self.stats_hook else {}
            log(f"mic stats dev={dev['name']!r} rate={rate:.0f} blocks={blocks} deaf={deaf} max_rms={mx:.0f} "
                f"thr={self.threshold():.0f} floor={(self.floor or 0):.0f} segments={segs} short={short} "
                f"wake={ {k: v for k, v in wk.items() if not k.startswith('_')} } barge={self.barge_stats}")
            return now, 0, 0, 0.0, 0, 0
        try:
            with sd.InputStream(device=idx, samplerate=rate, channels=1, dtype="int16", blocksize=block, callback=cb):
                self.open = True
                self.on_activity("mic-open", "")
                log("mic open")
                while not stop.is_set():
                    try:
                        data = qu.get(timeout=0.5)
                        last_block = time.time()
                    except queue.Empty:
                        d_t0, d_blocks, d_deaf, d_max, d_segs, d_short = diag(time.time(), d_t0, d_blocks, d_deaf, d_max, d_segs, d_short)
                        if time.time() - last_block > STALL_S:
                            log("mic stalled")
                            return "마이크 입력이 끊겼어요"
                        continue
                    now = time.time()
                    mono = data.astype(np.float32).mean(axis=1) if data.ndim == 2 else data.astype(np.float32)
                    rms = float(np.sqrt(np.mean(mono ** 2))) if len(mono) else 0.0
                    d_blocks += 1
                    d_t0, d_blocks, d_deaf, d_max, d_segs, d_short = diag(now, d_t0, d_blocks, d_deaf, d_max, d_segs, d_short)
                    if self.speaking and self.barge_enabled:
                        pre.append(mono)
                        pre = pre[-8:]
                        d_max = max(d_max, rms)
                        if self._barge_check(now, rms):
                            self.speaking = False
                            self.barge_stats["triggers"] += 1
                            speech, frames, quiet, t_start = 1, list(pre), 0, now      # 끼어든 말을 이어서 받는다
                            loud = 3
                            self.on_activity("speech", "")
                            if self.on_barge:
                                self.on_barge()
                        continue
                    if now < self.deaf_until:
                        d_deaf += 1  # 반이중: 소리 내는 동안/꼬리 동안은 버린다
                        frames, pre, spec, loud, speech, quiet = [], [], {}, 0, 0, 0
                        continue
                    d_max = max(d_max, rms)
                    thr = self.threshold()
                    self.on_level(rms_level(rms), "mic")
                    if not speech:
                        pre.append(mono)
                        pre = pre[-6:]
                        loud = loud + 1 if rms > thr else 0
                        if loud < 1:
                            self._update_floor(rms)
                        if loud >= 3:  # 150 ms
                            speech, frames, quiet, t_start = 1, list(pre), 0, now
                            self.on_activity("speech", "")
                    else:
                        frames.append(mono)
                        was_quiet = quiet
                        quiet = quiet + 1 if rms <= 0.7 * thr else 0
                        if quiet == 0 and was_quiet and spec:
                            spec.clear()
                        if quiet == SPEC_QUIET_BLOCKS and self.transcribe and not spec:
                            spec["job"] = self._speculate(list(frames), rate)
                        if quiet * BLOCK_S >= self.silence_s or now - t_start > MAX_UTT_S:
                            dur = len(frames) * BLOCK_S - quiet * BLOCK_S
                            if dur >= MIN_SPEECH_S:
                                job = spec.get("job")
                                wav = job["wav"] if job else self._wav(frames, rate)
                                self._segq.put((wav, job, now - quiet * BLOCK_S))
                                d_segs += 1
                            else:
                                d_short += 1
                                self.on_activity("idle", "")
                            frames, pre, spec, loud, speech, quiet = [], [], {}, 0, 0, 0
        except Exception as exc:  # noqa: BLE001
            log(f"mic error {type(exc).__name__}")
            return f"마이크 오류 ({type(exc).__name__})"
        finally:
            self.open = False
            log("mic closed")
        return None




# ---------------------------------------------------------------- 입(TTS) -> 스피커

class DeviceSink:
    """콜백 방식 출력 스트림 + 자체 버퍼. PortAudio 의 블로킹 write 는 다른 스레드의 abort()/stop() 과 만나면 영원히 막힐 수 있다
    (실제로 끼어들기 뒤 재생 스레드 두 개가 _raw_write 에서 멈춰 상태가 'speaking' 에 갇혔다). 그래서:
    write() 는 버퍼가 비기를 조건변수로 기다릴 뿐 PortAudio 를 부르지 않고, abort() 는 버퍼를 비우고 깨우기만 한다.
    스트림을 닫는 일은 별도 스레드에서 하므로 장치가 멈춰도 어떤 작업 스레드도 붙잡히지 않는다."""

    MAX_BUFFER_S = 0.25

    def __init__(self):
        import sounddevice as sd
        idx, _ = pick_device("output")
        self.cv = threading.Condition()
        self.pending = bytearray()
        self.aborted = False
        self.closed = False
        self.maxbytes = int(PCM_RATE * 2 * self.MAX_BUFFER_S)
        self.out = sd.RawOutputStream(samplerate=PCM_RATE, channels=1, dtype="int16", device=idx, callback=self._callback)
        self.out.start()

    def _callback(self, outdata, frames, time_info, status):      # 오디오 스레드: 짧게, 막지 않는다
        need = frames * 2
        with self.cv:
            n = min(len(self.pending), need)
            outdata[:n] = bytes(self.pending[:n])
            del self.pending[:n]
            if n < need:
                outdata[n:need] = bytes(need - n)                   # 모자란 부분은 무음
            self.cv.notify_all()

    def write(self, data: bytes) -> None:
        with self.cv:
            while len(self.pending) > self.maxbytes and not self.aborted and not self.closed:
                self.cv.wait(0.05)
            if self.aborted or self.closed:
                raise OSError("sink aborted")
            self.pending += data

    def abort(self) -> None:
        """즉시 멈춘다: 남은 소리를 버리고 write 를 깨운다. PortAudio 는 부르지 않는다."""
        with self.cv:
            self.aborted = True
            self.pending.clear()
            self.cv.notify_all()

    def end(self) -> None:
        if self.closed:
            return
        deadline = time.time() + 5.0
        with self.cv:
            while self.pending and not self.aborted and time.time() < deadline:   # 남은 소리를 재생하고 닫는다(중단했으면 바로)
                self.cv.wait(0.05)
            self.closed = True
            self.cv.notify_all()

        def close():
            try:
                self.out.stop()
                self.out.close()
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=close, daemon=True, name="sink-close").start()


class FileSink:
    """테스트용: 스피커 대신 wav 파일로 쓴다."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.buf = bytearray()

    def write(self, data: bytes) -> None:
        self.buf += data

    def abort(self) -> None:
        self.buf.clear()

    def end(self) -> None:
        if self.buf:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_bytes(to_wav(bytes(self.buf), PCM_RATE))


class NullSink:
    def __init__(self):
        self.bytes = 0

    def write(self, data: bytes) -> None:
        self.bytes += len(data)

    def abort(self) -> None:
        pass

    def end(self) -> None:
        pass


def chime_pcm() -> bytes:
    """호출어를 알아들었다는 짧은 두 음(작게)."""
    import array
    import math
    out = array.array("h")
    for f, ms in ((880.0, 70), (1175.0, 90)):
        n = int(PCM_RATE * ms / 1000)
        for i in range(n):
            env = min(1.0, i / 200, (n - i) / 400)
            out.append(int(0.18 * 32767 * env * math.sin(2 * math.pi * f * i / PCM_RATE)))
    return out.tobytes()


class Turn:
    """한 번의 답변을 문장 단위로 합성해 순서대로 재생한다. 합성은 앞서 가고 재생은 순서를 지킨다.
    cancel() 은 즉시 듣는다: 출력 스트림 abort, 진행 중인 TTS HTTP 응답 닫기, 대기 큐 깨우기."""

    def __init__(self, tts, sink, on_level, on_first_audio, allow=lambda: True, on_ref=None, on_text=None):
        self.tts, self.sink, self.on_level, self.on_first_audio = tts, sink, on_level, on_first_audio
        self.allow = allow   # 음소거/통화 중이면 False: 합성도 재생도 시작하지 않는다
        self.on_ref = on_ref  # 재생 직전 출력 RMS (끼어들기의 에코 기준)
        self.on_text = on_text  # 문장 재생이 시작될 때 그 문장(HUD 자막)
        self.texts: queue.Queue = queue.Queue()
        self.chunks: queue.Queue = queue.Queue()
        self.cancelled = threading.Event()
        self.reason = None
        self.write_started = 0.0     # 지금 진행 중인 sink.write 의 시작 시각(0 = 없음): 워치독이 본다
        self.first = False
        self.errors = 0
        self._closers: list = []
        self._lock = threading.Lock()
        try:
            self._reg = "reg" in inspect.signature(tts).parameters
        except (TypeError, ValueError):
            self._reg = False
        self._fetch = threading.Thread(target=self._fetch_loop, daemon=True, name="tts-fetch")
        self._play = threading.Thread(target=self._play_loop, daemon=True, name="tts-play")
        self._fetch.start()
        self._play.start()

    def say(self, text: str) -> None:
        if text and not self.cancelled.is_set():
            self.texts.put(text)

    def finish(self) -> None:
        self.texts.put(None)

    def wait(self, timeout: float = 120.0) -> None:
        """재생이 끝나기를 기다린다. 취소되면 2초만 더 기다리고 놓아준다(멈춘 장치 때문에 영원히 매달리지 않게)."""
        end = time.time() + timeout
        grace = None
        while self._play.is_alive():
            self._play.join(0.1)
            now = time.time()
            if self.cancelled.is_set():
                grace = grace or now + 2.0
                if now >= grace:
                    return
            if now >= end:
                return

    def register(self, closer) -> None:
        """TTS 가 열어 둔 HTTP 응답을 닫는 함수. 이미 취소됐으면 바로 닫는다."""
        with self._lock:
            if not self.cancelled.is_set():
                self._closers.append(closer)
                return
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass

    def cancel(self, reason: str = "stop") -> None:
        with self._lock:
            if self.cancelled.is_set():
                return
            self.reason = reason
            self.cancelled.set()
            closers, self._closers = self._closers, []
        self.sink.abort()
        for c in closers:
            try:
                c()
            except Exception:  # noqa: BLE001
                pass
        self.chunks.put(None)     # 재생/합성 스레드가 큐에서 기다리고 있어도 깨운다
        self.texts.put(None)

    def _fetch_loop(self) -> None:
        while True:
            text = self.texts.get()
            if text is None or self.cancelled.is_set():
                break
            if not self.allow():
                self.cancel("mute")
                break
            self.chunks.put(("txt", text))     # 이 문장의 첫 소리 바로 앞에 표시: 재생 순서대로 자막이 나온다
            try:
                gen = self.tts(text, self.register) if self._reg else self.tts(text)
                for pcm in gen:
                    if self.cancelled.is_set():
                        break
                    self.chunks.put(pcm)
            except Exception as exc:  # noqa: BLE001
                if not self.cancelled.is_set():   # 취소하며 응답을 닫아 생긴 오류는 오류가 아니다
                    self.errors += 1
                    log(f"tts error {type(exc).__name__}")
        self.chunks.put(None)

    def _play_loop(self) -> None:
        step = PCM_RATE // 20 * 2  # 50 ms
        try:
            while True:
                pcm = self.chunks.get()
                if pcm is None or self.cancelled.is_set():
                    break
                if isinstance(pcm, tuple):
                    if self.on_text:
                        try:
                            self.on_text(pcm[1])
                        except Exception:  # noqa: BLE001
                            pass
                    continue
                for i in range(0, len(pcm), step):
                    if self.cancelled.is_set():
                        break
                    piece = pcm[i:i + step]
                    if not self.allow():
                        self.cancel("mute")
                        break
                    if not self.first:
                        self.first = True
                        self.on_first_audio()
                    r = pcm_rms(piece)
                    self.on_level(rms_level(r), "tts")
                    if self.on_ref:
                        self.on_ref(r)
                    try:
                        self.write_started = time.time()
                        self.sink.write(piece)
                    except Exception:  # noqa: BLE001
                        if self.cancelled.is_set():   # abort 로 write 가 깨졌다: 정상
                            break
                        raise
                    finally:
                        self.write_started = 0.0
        finally:
            self.sink.end()


# ---------------------------------------------------------------- 작업 현황 (brain 데몬이 쓰는 tasks_live.json)

TASKS_LIVE = Path.home() / ".openjarvis" / "brain" / "tasks_live.json"
TASK_STATUSES = ("queued", "running", "needs_confirm", "done", "failed", "timeout", "cancelled", "interrupted", "denied", "expired", "login_required", "partial", "awaiting_approval")
_TASK_ID = __import__("re").compile(r"[A-Za-z0-9_-]{1,40}")


def _clip(v, n: int) -> str:
    return " ".join(str(v if v is not None else "").split())[:n]


AGENT_ROLES = ("orchestrator", "collector", "writer", "analyst", "deep", "web-fetch", "general", "worker")
_AGENT_ID = __import__("re").compile(r"[A-Za-z0-9_-]{1,64}")
AGENT_STATUSES = ("queued", "running", "waiting", "done", "failed")


def _int(v, cap: int) -> int:
    return min(int(v), cap) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else 0


def sanitize_agents(raw) -> list[dict]:
    out = []
    for a in (raw or [])[:12]:
        if not isinstance(a, dict) or not _AGENT_ID.fullmatch(str(a.get("id", ""))):
            continue
        out.append({
            "id": str(a["id"]), "role": a.get("role") if a.get("role") in AGENT_ROLES else "worker",
            "status": a.get("status") if a.get("status") in AGENT_STATUSES else "running",
            "current": _clip(a.get("current"), 80), "steps": _int(a.get("steps"), 10 ** 6), "model": _clip(a.get("model"), 24),
            "description": _clip(a.get("description"), 40),
            "recent": [_clip(x, 100) for x in (a.get("recent") or [])[-5:] if isinstance(x, str)],
        })
    return out


PRIVATE_TITLE = "메일·일정 작업"      # 데몬이 비공개 작업 항목에 붙이는 고정 제목
PENDING_ID_RE = re.compile(r"[0-9a-f]{6}", re.ASCII)   # 데몬이 항목마다 붙이는 6자리 16진 해시


def sanitize_pending(raw) -> list[dict]:
    """데몬이 보내는 음성 승인 대기 목록 [{n, title, kind}] -> 화면용. n 은 데몬이 approve_voice 에서 받는 번호와 같다. kind: payment 면 음성 승인 불가 표시."""
    out = []
    for p in (raw if isinstance(raw, list) else [])[:10]:
        if not isinstance(p, dict):
            continue
        n = p.get("n")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 99:
            continue
        pid = p.get("id")
        out.append({"n": n, "id": pid if isinstance(pid, str) and PENDING_ID_RE.fullmatch(pid) else "",
                    "title": _clip(p.get("title"), 60), "kind": _clip(p.get("kind"), 12),
                    "private": p.get("private") is True or _clip(p.get("title"), 60) == PRIVATE_TITLE,
                    "body": hud_clean(p.get("body"), 2400) if isinstance(p.get("body"), str) else "",
                    "one_click": p.get("one_click") is True})
    return out


def sanitize_global(raw) -> dict:
    g = raw.get("global") if isinstance(raw, dict) else None
    if not isinstance(g, dict):
        return {}
    pct = g.get("session_token_pct")
    return {"running": _int(g.get("running"), 999), "queued": _int(g.get("queued"), 999),
            "needs_confirm": _int(g.get("needs_confirm"), 999),
            "pending": sanitize_pending(g.get("pending")),
            "workers": sanitize_workers(g.get("workers")),
            "brain": _clip(g.get("brain_state") or g.get("brain"), 20),            # 데몬은 brain_state(idle|thinking)로 보낸다
            "session_token_pct": round(float(pct), 1) if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 <= pct <= 1000 else None,
            "taint": sanitize_taint(g),
            "live": sanitize_live(g),
            "act": sanitize_act(g)}


def sanitize_live(g: dict) -> dict:
    """화면 인식(live companion) 상태: 켜짐/일시정지/보는 중(T2 ring) 플래그만 (앱 이름·창 제목은 절대 오지 않는다)."""
    lv = g.get("live") if isinstance(g.get("live"), dict) else {}
    on, pz = lv.get("on") is True, lv.get("paused") is True
    return {"on": on, "paused": pz, "watching": on and not pz and lv.get("watching") is True}


ACT_STEP_MAX = 60


def sanitize_act(g: dict) -> dict:
    """앱 조작(L2a) 상태: 켜짐/일시정지 플래그 + 데몬의 고정 어휘 한 줄("Notes: 클릭")만. 입력한 글·창 제목은 오지 않는다."""
    a = g.get("act") if isinstance(g.get("act"), dict) else {}
    on = a.get("on") is True
    step = hud_clean(a.get("step"), ACT_STEP_MAX) if on else ""
    return {"on": on, "paused": on and a.get("paused") is True, "step": step}


def sanitize_taint(g: dict) -> dict:
    """brain 이 외부 글을 읽은 뒤 남은 제한 턴 수: on + turns_left 만 (내용 없음)."""
    left = _int(g.get("taint_turns"), 9)
    return {"on": g.get("tainted") is True and left > 0, "turns_left": left if g.get("tainted") is True else 0}


_LOGIN_DOMAIN = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


def sanitize_login(raw) -> dict | None:
    """작업 기록의 login {kind: login|human, domain} -> 화면용. 도메인은 ASCII 도메인 형식일 때만(아니면 빈 문자열). 화면은 textContent 로만 쓴다."""
    if not isinstance(raw, dict):
        return {"kind": "login", "domain": ""}
    dom = str(raw.get("domain") or "").lower()
    return {"kind": raw.get("kind") if raw.get("kind") in ("login", "human") else "login",
            "domain": dom if len(dom) <= 100 and _LOGIN_DOMAIN.fullmatch(dom) else ""}


def sanitize_progress(raw, private: bool) -> dict:
    """작업 진행 {step, agent, tool, n_tools, pct}. 비공개 작업은 단계(step)만."""
    if not isinstance(raw, dict):
        return {}
    step = _clip(raw.get("step"), 60)
    if private:
        return {"step": step} if step else {}
    pct = raw.get("pct")
    return {"step": step, "agent": _clip(raw.get("agent"), 20), "tool": _clip(raw.get("tool"), 24),
            "n_tools": _int(raw.get("n_tools"), 9999),
            "pct": int(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) and 0 <= pct <= 100 else None}


def sanitize_workers(raw):
    """global.workers: {running, max}(데몬 형식). 정수나 이름 목록도 받는다(최대 8)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, dict):
        return {"running": _int(raw.get("running"), 99), "max": _int(raw.get("max"), 99)}
    if isinstance(raw, int):
        return max(0, min(raw, 999))
    if isinstance(raw, list):
        return [_clip(x if isinstance(x, str) else (x.get("role") if isinstance(x, dict) else ""), 30) for x in raw[:8]]
    return None


def sanitize_tasks(raw) -> list[dict]:
    """tasks_live.json(schema 1 또는 2) -> 화면에 보낼 안전한 사본. 필드는 허용 목록만, 길이 제한, 파일은 이름만.
    schema 2 는 작업마다 agents[] 가 더 있다(없으면 빈 목록: 화면이 작업 하나짜리 그래프로 그린다)."""
    out = []
    if not isinstance(raw, dict) or raw.get("schema") not in (1, 2) or not isinstance(raw.get("tasks"), list):
        return out
    for t in raw["tasks"][:24]:
        if not isinstance(t, dict) or not _TASK_ID.fullmatch(str(t.get("id", ""))):
            continue
        st = t.get("status") if t.get("status") in TASK_STATUSES else "running"
        out.append({
            "id": str(t["id"]), "title": _clip(t.get("title"), 80), "summary": _clip(t.get("summary"), 160),
            "status": st, "status_ko": _clip(t.get("status_ko"), 12), "profile": _clip(t.get("profile"), 8), "elapsed_s": _int(t.get("elapsed_s"), 10 ** 7),
            "steps": _int(t.get("steps"), 10 ** 6), "current": _clip(t.get("current"), 120),
            "recent": [_clip(x, 120) for x in (t.get("recent") or [])[-5:] if isinstance(x, str)],
            "exported": [_clip(Path(str(x)).name, 120) for x in (t.get("exported") or [])[:4]],
            "exported_n": _int(len(t.get("exported") or []) if isinstance(t.get("exported"), list) else 0, 999),
            "agents": sanitize_agents(t.get("agents")),
            "progress": sanitize_progress(t.get("progress"), t.get("profile") == "private"),
            "login": sanitize_login(t.get("login")) if st == "login_required" else None,
            "next": _clip(t["next"], 60) if isinstance(t.get("next"), str) and not t.get("next_private") else "",       # 다음: 한 줄(데몬이 이미 거름). 비공개 작업은 항상 빈 문자열
        })
    return out


class TasksFeed:
    """tasks_live.json 을 1 Hz 로 읽어 바뀌면 bus 로 보낸다 (파일이 없으면 빈 목록)."""

    def __init__(self, bus: Bus, path: Path = TASKS_LIVE, interval: float = 1.0):
        self.bus, self.path, self.interval = bus, path, interval
        self._stop = threading.Event()
        self._last = None
        self._thread = None

    def poll_once(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            raw = None
        tasks = sanitize_tasks(raw)
        glob = sanitize_global(raw)
        beat = raw.get("heartbeat") if isinstance(raw, dict) else None
        now = time.time()
        if not (type(beat) in (int, float) and now - 30 <= beat <= now):
            glob.update(stale=True, brain="stale", pending=[], needs_confirm=0)
            for task in tasks:
                task["status_ko"] = "갱신 중단"
        if (tasks, glob) != self._last:
            self._last = (tasks, glob)
            self.bus.set_tasks(tasks, glob)

    def start(self) -> None:
        def run():
            while not self._stop.wait(self.interval):
                try:
                    self.poll_once()
                except Exception:  # noqa: BLE001
                    pass
        self.poll_once()
        self._thread = threading.Thread(target=run, daemon=True, name="tasks-feed")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------- 조립

def call_active(lock: Path = PHONE_LOCK) -> bool:
    """phone.py 가 통화 중이면 phone.lock 에 flock 을 쥐고 있다. 읽기 전용으로 살짝 확인만 한다
    (파일을 만들거나 자르지 않는다)."""
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


class Assistant:
    """segment -> (호출어 판정) -> brain -> TTS. 상태는 bus 로 내보낸다."""

    def __init__(self, bus: Bus, transcribe, ask, tts, make_sink, ears: Ears | None = None,
                 gate: wakemod.WakeGate | None = None, call_probe=call_active, chime: bool = True, clock=time.time,
                 head_transcribe=None, barge: bool = BARGE, approve=None, interrupt=None):
        self.interrupt = interrupt
        self.bus, self.transcribe, self.ask, self.tts, self.make_sink = bus, transcribe, ask, tts, make_sink
        self.ears = ears
        self.gate = gate or wakemod.WakeGate()
        self.call_probe = call_probe
        self.barge = barge
        self.barge_pending = False    # 끼어들기로 시작된 구간이 다음 handle_segment 로 온다
        for k in ("barge_ok", "barge_false"):
            self.gate.stats.setdefault(k, 0)
        self.head_transcribe = head_transcribe   # 호출어가 아슬아슬하게 빗나갔을 때 앞 1.5초만 한 번 더 받아쓴다(구조적 구원)
        self.chime = chime
        self.clock = clock
        self.muted = False
        self.paused = False
        self.turn: Turn | None = None
        self.busy = threading.Lock()
        self.brain_calls = 0           # 테스트: 호출어 없는 구간이 brain 에 가지 않았는지 센다
        self._poll_stop = threading.Event()
        self.watchdog_s = WATCHDOG_S
        self.busy_grace_s = 3.0
        self.approve = approve               # (n, decision) -> {ok, say}: 데몬에 한 줄 보낸다. None 이면 음성 승인 꺼짐
        self._tts_end = -1e9
        self._greet_pcm = None
        self.watchdog_resets = 0

    # -- 상태 표시
    def _mic(self) -> bool:
        return bool(self.ears and self.ears.open)

    def idle(self, detail: str = "") -> None:
        if self.muted and self.busy.locked():       # 음소거 중에도 진행 중인 턴은 계속된다: 상태는 그대로 두고 muted 표시만
            cur = self.bus.state.get("state")
            self.bus.set_state(cur if cur in ("heard", "thinking", "searching", "speaking") else "thinking", self.bus.state.get("detail", ""), mic=False, muted=True)
        elif self.muted:
            self.bus.set_state("muted", "음소거 — 마이크가 꺼져 있어요", mic=False, muted=True)
        elif self.paused:
            self.bus.set_state("paused-call", "FaceTime 통화 중 — 마이크를 껐어요", mic=False, muted=False)
        else:
            hint = detail or ("후속 질문 대기 — 호출어 없이 말하세요" if self.gate.is_open(self.clock()) else "“자비스”라고 불러 주세요")
            self.bus.set_state("idle", hint, mic=self._mic(), muted=False)

    def on_activity(self, kind: str, detail: str) -> None:
        if kind == "speech" and not (self.muted or self.paused) and not self.busy.locked():
            self.bus.set_state("listening", "듣는 중 (호출어 확인)", mic=True, muted=False)
        elif kind == "idle" and not self.busy.locked():
            self.idle()
        elif kind == "mic-open":
            self.idle()
        elif kind == "unavailable":
            self.bus.set_state("unavailable", detail, mic=False, muted=False)

    # -- 제어
    def start(self) -> None:
        if self.ears and not self.muted:          # 음소거로 시작하면 마이크 스트림을 아예 열지 않는다
            self.ears.start()
        self.idle()
        threading.Thread(target=self._poll_call, daemon=True, name="call-poll").start()
        threading.Thread(target=self._watchdog, daemon=True, name="turn-watchdog").start()

    def shutdown(self) -> None:
        self._poll_stop.set()
        if self.ears:
            self.ears.stop()

    def set_muted(self, on: bool) -> None:
        """음소거는 듣기만 끈다(마이크 스트림을 닫고 입력을 버린다). 진행 중인 턴/말하기/작업은 건드리지 않는다. 멈추기는 stop_speaking 이 따로 한다."""
        self.muted = on
        if on:
            self.gate.close()
            self.bus.set_window(0)
            if self.ears:
                self.ears.stop()           # 마이크 스트림을 실제로 닫는다
                if self.ears.alive():
                    self.bus.publish({"type": "notice", "text": "마이크 스트림을 닫는 중이에요 (소리는 버려요)"})
        elif not self.paused and self.ears and not self.busy.locked():   # 말하는 중이면 턴이 끝날 때 다시 연다(자기 소리 에코 방지)
            self.ears.start()
        self.idle()

    def _resume_ears(self) -> None:
        if self.ears and not self.muted and not self.paused and not self.ears.alive():
            self.ears.start()

    def set_paused(self, on: bool) -> None:
        if on == self.paused:
            return
        self.paused = on
        if on:
            self.gate.close()
            self.bus.set_window(0)
            self.stop_speaking("mute")
            if self.ears:
                self.ears.stop()
        elif not self.muted and self.ears:
            self.ears.start()
        self.idle()

    def stop_speaking(self, reason: str = "stop") -> None:
        t = self.turn
        if t:
            t.cancel(reason)

    def on_barge(self) -> None:
        """Ears 가 에코보다 충분히 큰 사용자 소리를 250 ms 이상 감지했다: 재생을 바로 끊고, 이어지는 말을 호출어 없이 명령으로 받는다."""
        self.barge_pending = True
        self.gate.open_followup(self.clock())
        self.stop_speaking("barge")

    def _barge_ready(self) -> bool:
        return bool(self.barge and self.ears and hasattr(self.ears, "begin_speaking") and getattr(self.ears, "barge_enabled", False))

    def _watchdog(self) -> None:
        """스피커 write 한 번이 watchdog_s 넘게 막혀 있으면(장치/드라이버가 멈춤) 그 턴을 강제로 취소한다.
        취소하면 run_turn 이 풀려 상태가 idle 로 돌아오고 듣기·후속 창이 다시 열린다. 횟수는 숫자로만 기록한다."""
        while not self._poll_stop.wait(0.25):
            try:
                t = self.turn
                if t and t.write_started and time.time() - t.write_started > self.watchdog_s and not t.cancelled.is_set():
                    self.watchdog_resets += 1
                    self.gate.stats["watchdog_resets"] = self.watchdog_resets
                    log(f"watchdog: speaker write stuck > {self.watchdog_s:.0f}s -> turn reset (count={self.watchdog_resets})")
                    t.cancel("stop")
            except Exception:  # noqa: BLE001
                pass

    def _poll_call(self) -> None:
        while not self._poll_stop.wait(2.0):
            try:
                self.set_paused(bool(self.call_probe()))
            except Exception:  # noqa: BLE001
                pass

    # -- segment 처리
    def _stop_command(self, cmd):
        self.stop_speaking("stop")
        try:
            result = self.interrupt(cmd)
            if result and result.get("say"):
                self.bus.publish({"type": "notice", "text": result["say"]})
        except Exception:
            self.bus.publish({"type": "notice", "text": "중단 여부를 확인할 수 없어요."})
        return "stop"

    def handle_segment(self, wav: bytes, job: dict | None = None, t_end: float | None = None, *, mic=False) -> str:
        """-> 'discard' | 'wake' | 'command' | 'ignored'. 받아쓴 글은 변수에만 있고 버려진다."""
        if self.muted or self.paused:
            return "ignored"
        t_end = t_end or self.clock()
        t0 = self.clock()
        text = None
        if job is not None:
            job["done"].wait(15)
            text = job.get("text")
        if text is None:
            text = self.transcribe(wav)
        stt_ms = int((self.clock() - t0) * 1000)
        barge = self.barge_pending
        self.barge_pending = False
        interruptible = self.interrupt is not None
        if interruptible and (self.busy.locked() or barge):
            if self.muted or self.paused:
                return "ignored"
            wake, rest = wakemod.find_wake(text or "", self.gate.words)
            cmd = rest if wake else text or ""
            target = stop_target(cmd)
            # No wake window is opened while thinking. Discard everything except a stop.
            if wakemod._norm(cmd) in STOP_WORDS and target != "":
                return self._stop_command("멈춰")
            if target == "" or (CANCEL_FLAG.exists() and target and (wake or "작업" in cmd or target.startswith("t-"))):
                return self._stop_command(cmd)
            if self.busy.locked():
                return "discard"
        near0 = self.gate.stats["near_dist"] + self.gate.stats["near_far"]
        verdict, cmd = self.gate.process(text or "", self.clock())
        if (verdict == "discard" and self.head_transcribe and text
                and self.gate.stats["near_dist"] + self.gate.stats["near_far"] > near0):
            verdict, cmd = self._rescue_by_head(wav, text, verdict, cmd)
        # find_wake strips punctuation. Never turn a question into a resume command.
        if cmd.startswith("계속") and "?" in unicodedata.normalize("NFKC", text or "") and "?" not in cmd:
            cmd += "?"
        del text
        st = self.gate.stats
        nw = st.pop("_near_window", None)
        if nw:
            log(f"wake-debug near-miss window={nw!r} (HOLODESK_WAKE_DEBUG=1)")
        if st["segments"] % 20 == 0:  # 개수만 남긴다 (글자 없음): 감도 조정용
            log(f"wake stats segments={st['segments']} accepted={st['accepted']} near_dist={st['near_dist']} near_far={st['near_far']}")
        if verdict == "discard":
            if barge:                      # 끼어들기로 잡았지만 쓸 만한 말이 아니었다: 오탐 (개수만)
                self.gate.stats["barge_false"] += 1
            if not self.busy.locked():
                self.idle()
            return "discard"
        self.bus.telemetry["stt_ms"] = stt_ms
        if verdict == "wake":
            if self.muted or self.paused:
                return "ignored"
            self.bus.publish({"type": "wake"})
            self.bus.hud_publish({"type": "wake", "t": round(self.clock(), 3)})
            self.bus.set_state("heard", "네, 말씀하세요", mic=self._mic(), muted=False)
            self._cue()
            self.gate.open_until = max(self.gate.open_until, self.clock() + self.gate.await_s)   # 인사가 끝난 시점부터 다시 센다
            self.bus.set_window(self.gate.open_until - self.clock())
            return "wake"
        if self.muted or self.paused:      # STT 하는 사이 음소거/통화가 시작됐다: 조용히 버린다
            self.gate.close()
            return "ignored"
        if self.gate.last_wake:            # 호출어와 명령을 한 번에 말했다: HUD 는 바로 나타난다
            self.bus.hud_publish({"type": "wake", "t": round(self.clock(), 3)})
        if barge:                          # 끼어들기로 잡은 구간이 실제 말이었나 (개수만 센다)
            self.gate.stats["barge_ok" if verdict == "command" else "barge_false"] += 1
        if interruptible and (stop_target(cmd) == "" or wakemod._norm(cmd) in STOP_WORDS):
            return self._stop_command(cmd if stop_target(cmd) == "" else "멈춰")
        if wakemod._norm(cmd) in STOP_WORDS:   # "그만/멈춰/잠깐": 멈추기만 하고 brain 에는 보내지 않는다
            self.gate.open_followup(self.clock())
            self.bus.set_window(self.gate.followup_s)
            self.idle()
            return "stop"
        ap = parse_approval(cmd)
        if ap is not None and self.approve is not None:       # 음성 승인: brain 보다 먼저, 정해진 짧은 말만. brain 은 부르지 않는다
            return self._voice_approval(ap, cmd, t_end, barge)
        if mic and interruptible:
            # Keep Ears' single segment consumer free to transcribe a stop during the response.
            threading.Thread(target=self.run_turn, args=(cmd, t_end), daemon=True, name="voice-turn").start()
            return "command"
        if self.run_turn(cmd, t_end) == "busy":     # 다른 턴이 아직 끝나는 중: 말을 버리지 않고 잠깐(grace) 기다렸다가 한 번 더
            deadline = time.time() + self.busy_grace_s
            while self.busy.locked() and time.time() < deadline:
                time.sleep(0.05)
            if self.run_turn(cmd, t_end) == "busy":
                return "busy"
        return "command"

    def _voice_approval(self, ap, cmd: str, t_end: float, barge: bool) -> str:
        """호출어와 같은 말 안에 있고, 말하는 중이 아니고, TTS 가 끝난 지 1 s 가 지났을 때만. 아니면 조용히 버린다(brain 으로도 보내지 않는다)."""
        n, decision = ap
        if (decision == "approve" and self.bus.tasks_global.get("stale")) or barge or self.busy.locked() or self.turn is not None or self.clock() - self._tts_end < APPROVE_QUIET_S:
            self.gate.close()
            self.idle()
            return "ignored"
        if not self.gate.last_wake:                           # 호출어 없이 후속 창에서 들어온 말은 승인으로 쓰지 않는다
            self.bus.publish({"type": "notice", "text": "승인은 \"자비스, 1번 승인\"처럼 호출어와 함께 말해 주세요"})
            self.gate.close()
            self.idle()
            return "ignored"
        self.gate.close()

        def reply(_cmd):                                      # 데몬이 정한 고정 문장만 말한다
            if decision == "approve" and self.bus.tasks_global.get("stale"):
                yield {"type": "done"}
                return
            pid = None
            if n is not None:                                  # 화면에 보이는 목록에서 그 번호의 id 를 붙인다: 목록이 바뀌었으면 데몬이 거절한다
                with self.bus.lock:
                    items = list((self.bus.tasks_global or {}).get("pending") or [])
                pid = next((p.get("id") for p in items if p.get("n") == n and p.get("id")), None)
            r = self.approve(n, decision, pid) or {}
            say = " ".join(str(r.get("say") or "").split())[:120] or "승인 처리를 하지 못했어요"
            yield {"type": "chunk", "text": say}
            yield {"type": "done"}
        if self.run_turn(cmd, t_end, ask=reply, followup=False) == "busy":
            return "ignored"
        return "approval"

    def _rescue_by_head(self, wav: bytes, full: str, verdict: str, cmd: str):
        """near-miss 구간만: 앞 1.5초를 다시 받아써서 호출어 규칙으로 판정한다. 맞으면 첫 낱말(호출어)을 뺀 나머지가 명령."""
        try:
            head = self.head_transcribe(head_wav(wav, 1.5)) or ""
        except Exception:  # noqa: BLE001
            return verdict, cmd
        found, _ = wakemod.find_wake(head)
        if not found:
            return verdict, cmd
        self.gate.stats["head_rescued"] = self.gate.stats.get("head_rescued", 0) + 1
        toks = full.split()
        rest = " ".join(toks[1:]) if toks and len(wakemod._norm(toks[0])) <= 5 else ""
        if len(wakemod._norm(rest)) >= wakemod.MIN_COMMAND_CHARS:
            self.gate.awaiting = False
            self.gate.last_wake = True
            return "command", rest
        self.gate.awaiting = True
        self.gate.open_until = self.clock() + self.gate.await_s
        return "wake", ""

    GREETING = "네, 말씀하세요."

    def prewarm_greeting(self) -> None:
        """인사 음성을 한 번만 합성해 둔다(서버가 시작할 때 백그라운드로). 이후 호출어만 말하면 바로 재생한다."""
        if self._greet_pcm is None:
            try:
                self._greet_pcm = b"".join(self.tts(self.GREETING)) or b""
            except Exception as exc:  # noqa: BLE001
                log(f"greeting prewarm failed {type(exc).__name__}")
                self._greet_pcm = b""

    def _greet(self) -> bool:
        """호출어만 들렸을 때의 고정 인사(brain 호출 없음). 캐시가 없으면 한 번 합성한다. 못 하면 False(예전 차임으로 돌아간다)."""
        if not self.chime or self.muted or self.paused:
            return False
        self.prewarm_greeting()
        pcm = self._greet_pcm
        if not pcm:
            return False
        sink = self.make_sink()
        if self.ears:
            self.ears.deaf_for(None)
        try:
            self.bus.hud_subtitle("assistant", self.GREETING)
            step = PCM_RATE // 20 * 2
            for i in range(0, len(pcm), step):
                if self.paused:
                    break
                sink.write(pcm[i:i + step])
        finally:
            sink.end()
            self.bus.hud_publish({"type": "subtitle_end"})
            if self.ears:
                self.ears.deaf_for(TAIL_S)
        return True

    def _cue(self) -> None:
        if not self.chime or self.muted or self.paused:
            return
        if self._greet():
            return
        sink = self.make_sink()
        if self.ears:
            self.ears.deaf_for(None)
        try:
            sink.write(chime_pcm())
        finally:
            sink.end()
            if self.ears:
                self.ears.deaf_for(TAIL_S)

    def run_turn(self, cmd: str, t_end: float, ask=None, followup: bool = True) -> str:
        """'busy' = 다른 턴이 진행 중이라 시작하지 못했다(호출한 쪽이 다시 시도한다), 그 밖에는 'ran'."""
        if not self.busy.acquire(blocking=False):
            return "busy"
        turn = None
        try:
            if self.muted or self.paused:   # 마지막 확인: 조용히 버린다 (brain 에도 가지 않는다)
                return
            self.bus.set_window(0)
            listen_stop = ask is None and self.interrupt is not None
            if self.ears:
                self.ears.deaf_for(0 if listen_stop else None)
            self.bus.publish({"type": "partial", "text": cmd})
            self.bus.hud_publish({"type": "turn_start", "t": round(self.clock(), 3)})
            self.bus.set_state("thinking", "생각하는 중…", mic=self._mic(), muted=self.muted)
            first_audio = {}
            sink = self.make_sink()
            use_barge = self._barge_ready()

            def on_first():
                first_audio["t"] = self.clock()
                if use_barge and not self.muted:
                    self.ears.begin_speaking()
                    self.bus.set_state("speaking", "말하는 중… (끼어들 수 있어요)", mic=True, muted=False, barge=True)
                else:
                    if listen_stop and self.ears:
                        self.ears.deaf_for(None)
                    self.bus.set_state("speaking", "말하는 중…", mic=self._mic(), muted=self.muted)

            try:
                turn = self.turn = Turn(self.tts, sink, self.bus.level, on_first,
                                        allow=lambda: not self.paused,
                                        on_ref=self.ears.note_ref if use_barge else None,
                                        on_text=lambda s: self.bus.hud_subtitle("assistant", s))
            except BaseException:
                try:
                    sink.abort()
                finally:
                    sink.end()                  # Turn 을 못 만들면 방금 연 스피커 스트림을 닫는다(누수 방지)
                raise
            splitter = _splitter()
            reply, model, failed = [], None, False
            shown_card = None                    # card already sent early in this turn
            if ask is None:
                self.brain_calls += 1
            events: queue.Queue = queue.Queue()

            def pump():                      # brain 스트림은 따로 읽는다: 멈춤이 brain 응답을 기다리지 않게
                try:
                    for ev in (ask or self.ask)(cmd):
                        events.put(ev)
                except Exception as exc:  # noqa: BLE001
                    events.put(exc)
                events.put(None)
            threading.Thread(target=pump, daemon=True, name="brain-pump").start()

            while True:
                try:
                    ev = events.get(timeout=0.05)
                except queue.Empty:
                    if turn.cancelled.is_set() or self.paused:      # 통화(FaceTime) 중에는 소리를 멈춘다. 음소거는 멈추지 않는다
                        turn.cancel("mute" if self.paused else turn.reason or "stop")
                        break
                    continue
                if ev is None:
                    break
                if isinstance(ev, Exception):
                    failed = True
                    self.bus.publish({"type": "notice", "text": "brain 에 연결하지 못했어요. 데몬이 켜져 있는지 확인하세요"})
                    break
                if turn.cancelled.is_set() or self.paused:
                    turn.cancel("mute" if self.paused else turn.reason or "stop")
                    break      # 나머지는 pump 스레드가 버린다 (brain 은 건드리지 않는다)
                k = ev.get("type")
                if k == "chunk":
                    reply.append(ev.get("text", ""))
                    self.bus.publish({"type": "reply", "text": ev.get("text", "")})
                    for sent in splitter.feed(ev.get("text", "")):
                        turn.say(sent)
                elif k == "stop":                       # 데몬이 "그만/멈춰"를 직접 처리했다: 말하기만 멈춘다(턴은 끝낸다)
                    turn.cancel("stop")
                    break
                elif k == "turn_start":                 # 빠른 명령(fast): 생각 단계 없이 바로 답이 온다. 상태는 그대로 두고 표시만
                    pass
                elif k == "card":                       # card-first: brain 이 답 앞머리에 둔 카드 (말보다 먼저 도착)
                    card = hud_card_typed(ev.get("card"))
                    if card and not (turn.cancelled.is_set() or self.paused):
                        self.bus.hud_publish({"type": "card", **card})
                        shown_card = card
                elif k == "error":
                    self.bus.publish({"type": "notice", "text": str(ev.get("error", ""))[:160]})
                elif k == "done":
                    model = ev.get("model") or model
                    card = hud_card_typed(ev.get("card"))
                    if card and card != shown_card and not (turn.cancelled.is_set() or self.paused):   # end-of-turn fallback
                        self.bus.hud_publish({"type": "card", **card})
                    if ev.get("is_error"):
                        self.bus.publish({"type": "notice", "text": str(ev.get("text", ""))[:160]})
            if not turn.cancelled.is_set():
                for sent in splitter.flush():
                    turn.say(sent)
            turn.finish()
            turn.wait(2.0 if turn.cancelled.is_set() else 120.0)
            if self.paused or turn.reason == "mute":    # 도중에 통화가 시작됐다: 기록도 남기지 않고 버린다
                self.turn = None
                return
            stopped = turn.cancelled.is_set()                       # 사용자가 멈추게 했다(그만 / Space / Esc / 끼어들기)
            if turn.errors and "t" not in first_audio:
                self.bus.publish({"type": "notice", "text": "음성 합성에 실패해 글로만 답했어요"})
            lat = int((first_audio["t"] - t_end) * 1000) if "t" in first_audio else None
            self.bus.telemetry.update({"latency_ms": lat, "model": model or "brain"})
            bot = "".join(reply).strip() or ("(답을 받지 못했어요)" if failed else "(중단됨)" if stopped else "(빈 답이 왔어요)")
            self.bus.add_turn({"user": cmd, "bot": bot, "at": time.strftime("%H:%M"),
                               "latency_ms": lat, "model": model or "brain", **({"stopped": True} if stopped else {})})
            self.bus.publish({"type": "telemetry", **self.bus.telemetry})
            self.turn = None
            if followup and not self.muted:
                self.gate.open_followup(self.clock())
                self.bus.set_window(self.gate.followup_s)
        finally:
            self._tts_end = self.clock()
            self.bus.hud_publish({"type": "subtitle_end"})
            self.bus.hud_publish({"type": "turn_end", "t": round(self.clock(), 3)})
            # 어떤 경로로 끝나든(정상, 그만, Space/Esc, 음성 정지어, 끼어들기, 예외) 여기서 한 번에 정리한다:
            # 귀 상태 복구 -> 턴 표시 해제 -> 잠금 해제 -> 상태 이벤트. 앞 단계가 예외를 던져도 뒤 단계는 반드시 실행된다.
            try:
                if self.ears:
                    try:
                        if hasattr(self.ears, "end_speaking"):
                            self.ears.end_speaking()
                    finally:
                        if turn is not None and turn.reason == "barge":
                            self.ears.deaf_until = 0.0         # 끼어든 말을 놓치지 않게 바로 듣는다
                        else:
                            self.ears.deaf_for(TAIL_S)
            except Exception as exc:  # noqa: BLE001
                log(f"turn cleanup error {type(exc).__name__}")
            finally:
                self.turn = None
                self.busy.release()
                try:
                    self._resume_ears()            # 말하는 사이 음소거를 풀었다면 이제 마이크를 연다
                    self.idle()
                except Exception:  # noqa: BLE001
                    pass


def _splitter():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "brain"))
    from voice import SentenceSplitter, speakable

    class S:
        def __init__(self):
            self.s = SentenceSplitter()

        def feed(self, t):
            return [speakable(x) for x in self.s.feed(t) if speakable(x)]

        def flush(self):
            return [speakable(x) for x in self.s.flush() if speakable(x)]
    return S()
