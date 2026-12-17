"""해태 호출어 판정 (순수 파이썬, 표준 라이브러리만).

받아쓴 글(segment)마다 gate.process() 로 판정한다.
  discard : 호출어 없음 -> 버린다 (어디로도 보내지 않고, 기록하지 않는다)
  wake    : 호출어만 말함 -> 신호음/표시 후 다음 말을 명령으로 기다린다
  command : 명령이다 (호출어 뒤의 말, 또는 후속 대화 창 안의 말)

호출어 규칙(오작동 방지로 좁게):
  - 글자(음절) 창이 호출어와 편집거리 1 이하
  - 자모 단위로도 가깝다: 2글자 호출어("해태")는 자모 1 이하(헤태, 해테, 해대 …), 더 긴 호출어는 2 이하
  - 문장 맨 앞에서 4글자 안에서 시작 (뉴스·영상 속 문장 중간의 말은 제외)
  - 2글자 호출어는 한 단어여야 한다: 창 안에 띄어쓰기가 없고(해 태워 X) 앞 글자에 붙어 있지 않다(이해태 X)
  - 차단 목록(행태 같은 실제 단어), 바로 뒤에 다른 글자가 붙은 더 긴 단어(해태제과, 해태는),
    띄어 쓴 상표 말(해태 과자, 해태 타이거즈)은 제외. 쉼표로 끊으면("해태, 과자 주문해 줘") 부른 것으로 본다
거절했지만 가까웠던 경우는 글자 없이 개수만 센다(gate.stats) — 감도 조정용.
호출어는 HOLODESK_WAKE(쉼표 구분)로 바꿀 수 있고 같은 규칙으로 맞춘다.
"""
from __future__ import annotations

import os
import re
import unicodedata

DEFAULT_WAKE = ["해태", "haetae"]
WAKE_KO = "해태"
# 호출어만 따로 말한 짧은 구간("헤테")은 whisper 가 철자를 바꾸는 일이 많다. 구간 전체가 정확히 2글자일 때만
# 비슷한 글자로 바꾼 형태를 받는다 (문장 속에서는 적용하지 않는다).
STANDALONE = re.compile("[해헤햬][태테대때]")
MAX_LEAD = 4          # 호출어 앞에 올 수 있는 글자 수 (예: "저기 해태야")
MAX_EDIT = 1          # 음절 편집거리
MAX_JAMO_EDIT = 2     # 자모 편집거리 (3글자 이상 호출어)
SHORT_WORD = 2        # 이 글자 수 이하의 호출어(해태)는 더 좁게 맞춘다
SHORT_WORD_JAMO = 1   # 2글자 호출어의 자모 편집거리. 2면 해도·해서 같은 흔한 말이 깨운다
ATTACHED_OK = "야님"   # 호출어 바로 뒤에 붙어도 되는 호격 표현(해태야, 해태님). 는/가/에게/라고 …는 거절
BLOCKLIST = ("행태",)   # 해태와 자모 1 차이인 실제 단어
# 호출어 뒤에 띄어 쓴 상표 말이 오면 부른 게 아니다 (해태 과자, 해태 아이스크림). 쉼표가 끼면 적용하지 않는다.
BRAND_AFTER = re.compile(r"\s*(제과|과자|타이거즈|아이스|음료|크라운)")

FOLLOWUP_S = 12.0     # 답이 끝난 뒤 호출어 없이 받는 시간
AWAIT_S = 10.0        # 호출어만 말한 뒤 명령을 기다리는 시간
MIN_COMMAND_CHARS = 2

# 말이 없을 때 whisper 가 지어내는 문장. 후속 대화 창에서 명령으로 보내지 않는다.
HALLUCINATIONS = ("시청해주셔서감사합니다", "구독과좋아요", "다음영상에서만나요", "mbc뉴스", "자막제공", "감사합니다")

_PUNCT = re.compile(r"[\s,.!?~…·\-_'\"“”‘’()\[\]{}:;/\\]+")
_LEAD_PARTICLE = re.compile(r"^(야|님)(?=[\s,.!?~]|$)[\s,.!?~]*")

_L = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_V = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
_T = " ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"


def _norm(s: str) -> str:
    return _PUNCT.sub("", unicodedata.normalize("NFC", s)).casefold()


def _jamo(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch) - 0xAC00
        if 0 <= o < 11172:
            out.append(_L[o // 588] + _V[(o % 588) // 28] + _T[o % 28].strip())
        else:
            out.append(ch)
    return "".join(out)


def _lev(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


SHORT_JAMO_MAX = 1   # 해태 = 자모 4개. 2면 해도·해서·새해 같은 흔한 말도 깨운다
SHORT_TAILS = "야님아"
PARTICLES = "는은가이를을도만에로와과의께"   # 이런 조사가 끝에 붙은 4글자 이하는 이름을 부른 게 아니다 (해태는/가/를…)


def short_wake(flat: str) -> bool:
    """구간 전체가 2글자(끝에 야/님/아가 붙어도 됨)이고 자모 거리가 해태와 1 이하이면 호출어.
    whisper 가 이름을 다르게 적는 경우를 위한 완화(문장 속에서는 쓰지 않는다).
    알려진 부작용: 따로 한 단어로 말한 '해대', '개태' 같은 말도 깨울 수 있다."""
    if len(flat) >= 3 and flat[-1] in PARTICLES:
        return False
    if any(flat.startswith(b) for b in BLOCKLIST):
        return False
    core = flat[:-1] if len(flat) >= 3 and flat[-1] in SHORT_TAILS else flat
    return len(core) == len(WAKE_KO) and _lev(_jamo(core), _jamo(WAKE_KO)) <= SHORT_JAMO_MAX


def custom_words() -> bool:
    return bool(os.environ.get("HOLODESK_WAKE", "").strip())


def wake_words() -> list[str]:
    raw = os.environ.get("HOLODESK_WAKE", "")
    words = [w.strip() for w in raw.split(",") if w.strip()] or DEFAULT_WAKE
    return sorted({_norm(w) for w in words if _norm(w)}, key=len, reverse=True)


def find_wake(text: str, words: list[str] | None = None, stats: dict | None = None) -> tuple[bool, str]:
    """-> (호출어를 찾았나, 호출어 뒤의 나머지 말). stats 가 있으면 가까웠다가 거절된 횟수만 센다."""
    words = words or wake_words()
    nfc = unicodedata.normalize("NFC", text)
    kept, pos = [], []
    for i, ch in enumerate(nfc):
        n = _norm(ch)
        if n:
            kept.append(n)
            pos.append(i)
    flat = "".join(kept)
    accepted = None            # (시작, 길이)
    best_d, best_win = 99, None
    near = None                # 거절 사유
    for w in words:
        n = len(w)
        for i in range(0, len(flat) - n + 1):
            win = flat[i:i + n]
            d = _lev(win, w)
            if d > MAX_EDIT + 1:
                continue
            short = n <= SHORT_WORD
            ok_dist = d <= MAX_EDIT and _lev(_jamo(win), _jamo(w)) <= (SHORT_WORD_JAMO if short else MAX_JAMO_EDIT)
            blocked = any(flat[i:].startswith(b) for b in BLOCKLIST)
            end_i = pos[i + n - 1] + 1               # 창 바로 뒤 글자가 한 단어로 붙어 있으면 다른 단어다 (해태제과, 해태는)
            nxt = nfc[end_i:end_i + 1]
            if "가" <= nxt <= "힣" and nxt not in ATTACHED_OK:
                blocked = True
            if BRAND_AFTER.match(nfc[end_i:]):       # 해태 과자, 해태 타이거즈 …
                blocked = True
            if short:                                # 2글자 호출어는 한 단어로 말해야 한다
                start_i = pos[i]
                if pos[i + n - 1] - start_i != n - 1:          # 창 안에 띄어쓰기/문장부호 (해 태워, 해 대)
                    blocked = True
                prv = nfc[start_i - 1:start_i] if start_i else ""
                if "가" <= prv <= "힣":                        # 앞 글자에 붙은 단어의 일부 (이해태도)
                    blocked = True
            if ok_dist and i <= MAX_LEAD and not blocked:
                if accepted is None or i < accepted[0]:
                    accepted = (i, n)
                break
            kind = "far" if ok_dist and not blocked and i > MAX_LEAD else "dist"
            if (kind == "far" or d < best_d) and os.environ.get("HOLODESK_WAKE_DEBUG") == "1":
                best_d, best_win = (-1 if kind == "far" else d), win   # 튜닝용(기본 꺼짐): 가장 가까운 호출어 길이 창만
            near = "far" if near == "far" else kind
    if accepted is None and words is not None and not custom_words():
        core = flat[:-1] if len(flat) == len(WAKE_KO) + 1 and flat[-1] in ATTACHED_OK else flat   # 해태야/님 형태
        if len(core) == len(WAKE_KO) and STANDALONE.fullmatch(core) and core not in BLOCKLIST:
            accepted = (0, len(WAKE_KO))
        elif short_wake(flat):
            accepted = (0, len(flat))
    if accepted is None:
        if stats is not None and best_win:
            stats["_near_window"] = best_win
        if stats is not None and near:
            stats["near_" + near] = stats.get("near_" + near, 0) + 1
        return False, ""
    j, n = accepted
    end_char = pos[j + n - 1] + 1
    rest = nfc[end_char:].strip(" \t,.!?~…-")
    rest = _LEAD_PARTICLE.sub("", rest)
    return True, rest.strip(" \t,.!?~…-")


def is_hallucination(text: str) -> bool:
    n = _norm(text)
    return len(n) < MIN_COMMAND_CHARS or any(n == h or (len(n) <= len(h) + 2 and h in n) for h in HALLUCINATIONS)


class WakeGate:
    def __init__(self, followup_s: float = FOLLOWUP_S, await_s: float = AWAIT_S, words: list[str] | None = None):
        self.followup_s, self.await_s = followup_s, await_s
        self.words = words
        self.open_until = 0.0      # 이 시각까지는 호출어 없이 명령으로 받는다
        self.awaiting = False
        self.last_wake = False
        self.stats = {"segments": 0, "accepted": 0, "near_dist": 0, "near_far": 0}   # 개수만. 글자는 없다

    def open_followup(self, now: float) -> None:
        self.open_until = now + self.followup_s

    def close(self) -> None:
        self.open_until = 0.0
        self.awaiting = False

    def is_open(self, now: float) -> bool:
        return now < self.open_until

    def process(self, text: str, now: float) -> tuple[str, str]:
        text = (text or "").strip()
        self.stats["segments"] += 1
        found, rest = find_wake(text, self.words, self.stats)
        self.last_wake = bool(found)       # 이 구간 안에 호출어가 있었나(음성 승인은 이것을 요구한다)
        if found:
            self.stats["accepted"] += 1
            if len(_norm(rest)) >= MIN_COMMAND_CHARS:
                self.awaiting = False
                return "command", rest
            self.awaiting = True
            self.open_until = now + self.await_s
            return "wake", ""
        if now < self.open_until and not is_hallucination(text):
            self.awaiting = False
            return "command", text
        return "discard", ""
