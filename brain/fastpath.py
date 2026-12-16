"""Fast-command router: deterministic, no LLM in the hot path.

Runs only on the user's own words, before a brain turn. Only short (<= 25 chars), anchored,
single-clause utterances that match one table pattern are handled; anything else goes to the brain.
Each match runs an existing daemon action and returns a fixed spoken template.
Never here: outbound messages, payments, approvals, file moves/trash, memory writes, tainted turns.
Tier 2 (a Haiku one-shot classifier) was measured at ~2.7 s per call, slower than a brain turn
(~1.6 s), so it is not used.
"""

from __future__ import annotations

import datetime as dt
import re
import subprocess
import time

KST = dt.timezone(dt.timedelta(hours=9))
MAX_LEN = 25
WD = ["월", "화", "수", "목", "금", "토", "일"]
NUM_KO = {"한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7, "여덟": 8, "아홉": 9, "열": 10,
          "십": 10, "이십": 20, "삼십": 30, "사십": 40, "오십": 50, "육십": 60}

POLITE = r"(줘|줘요|주세요|해|해줘|해줘요|해주세요|해요|요)?[\s.!?~]*"
PLAYBACK_STOP = re.compile(r"^(그만|멈춰|조용히\s*해|쉿|스톱|정지)" + POLITE + "$")
STOP_END = r"(?:해\s*(?:줘요?|주세요|요)?|줘요?|주세요|요)?[\s.!?~…]*"
STOP_RE = re.compile(r"(?:아니(?:야)?[,\s…!]*|이제\s*)?(?:됐어|됐습니다|그만|멈춰|취소|중단|하지\s*마|스톱|정지|stop)\s*" + STOP_END, re.I)
NAMED_STOP = re.compile(r"(?:작업\s+)?(?P<name>[^,\n]{1,80}?)\s+(?:작업\s*)?(?:취소|중단|그만|멈춰)\s*" + STOP_END)
STATUS_RE = re.compile(r"(?:지금\s*)?(?:작업\s*)?(?:상태|현황|진행\s*상황)(?:\s*(?:어때|알려|보여|확인))?\s*" + POLITE)
TIMER_STATUS_RE = re.compile(r"타이머(?:\s*(?:상태|목록|(?:얼마나?|몇\s*분)\s*남았어|확인))?\s*" + POLITE)


def stop_target(text: str) -> str | None:
    """Empty string for a bare stop, exact task name/id for a targeted one."""
    t = (text or "").strip()
    if STOP_RE.fullmatch(t):
        return ""
    m = NAMED_STOP.fullmatch(t)
    return m["name"].strip() if m else None


PATTERNS = [
    ("volume_up", re.compile(r"^(볼륨|소리)\s*(좀\s*)?(키워|올려|크게)" + POLITE + "$")),
    ("volume_down", re.compile(r"^(볼륨|소리)\s*(좀\s*)?(줄여|낮춰|작게)" + POLITE + "$")),
    ("volume_set", re.compile(r"^(볼륨|소리)\s*(?P<n>\d{1,3})\s*(으로|로)?\s*(맞춰|해|설정)?" + POLITE + "$")),
    ("mute", re.compile(r"^(음소거|소리\s*(꺼|끄|없애))" + POLITE + "$")),
    ("unmute", re.compile(r"^(음소거\s*(해제|풀어)|소리\s*(켜|다시\s*켜))" + POLITE + "$")),
    ("stop", PLAYBACK_STOP),
    ("lock", re.compile(r"^(화면\s*(잠가|잠궈|잠금|꺼)|맥\s*잠가|잠가)" + POLITE + "$")),
    ("time", re.compile(r"^(지금\s*)?(몇\s*시|시간)\s*(야|예요|이야|에요|지|일까|알려\s*줘)?[\s.?!]*$")),
    ("date", re.compile(r"^(오늘\s*)?(며칠|몇\s*일|날짜|무슨\s*요일)\s*(이야|야|예요|에요|지|일까)?[\s.?!]*$")),
    ("battery", re.compile(r"^(배터리|충전)\s*(얼마나?|몇\s*퍼센?트?|상태)?\s*(남았|있|돼|야|는)?\S{0,4}[\s.?!]*$")),
    ("timer", re.compile(r"^(?P<n>\d{1,3}|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|십|이십|삼십|사십|오십|육십)\s*"
                         r"(?P<u>분|시간)\s*(뒤에?\s*)?(타이머|알람|알려|깨워)\S*[\s.!]*$")),
    ("open_app", re.compile(r"^(?P<app>[\w가-힣 .]{1,20}?)\s*(앱\s*)?(열어|켜|실행해)" + POLITE + "$")),
    ("shortcut", re.compile(r"^(?P<sc>[\w가-힣 ]{1,20}?)\s*(단축어\s*)?(실행|켜|시작)" + POLITE + "$")),
    ("weather", re.compile(r"^(오늘|내일|모레)?\s*날씨\s*(어때|알려\s*줘|어떄|는)?[\s.?!]*$")),
]
APP_KO = {"사파리": "Safari", "크롬": "Google Chrome", "메모": "Notes", "캘린더": "Calendar", "달력": "Calendar",
          "메일": "Mail", "옵시디언": "Obsidian", "음악": "Music", "뮤직": "Music", "메시지": "Messages",
          "파인더": "Finder"}


def _num(s: str) -> int | None:
    if s.isdigit():
        return int(s)
    return NUM_KO.get(s)


def match(text: str) -> tuple[str, dict] | None:
    t = (text or "").strip()
    if STOP_RE.fullmatch(t):
        return "stop", {}
    if not t or len(t) > MAX_LEN or re.search(r"(그리고|하고\s|다음에|그다음|,|\n)", t):
        return None
    for intent, rx in PATTERNS:
        m = rx.fullmatch(t)
        if m:
            return intent, {k: v for k, v in m.groupdict().items() if v}
    return None


def _apps() -> list[str]:
    import macactions
    return macactions.load_apps()


def run(text: str, runner=None, now: dt.datetime | None = None, log=print) -> dict | None:
    """-> {"intent", "say", "ok"} or None (not a fast command; the brain handles it)."""
    hit = match(text)
    if not hit:
        return None
    intent, slots = hit
    now = now or dt.datetime.now(KST)
    runner = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=5))
    import macfiles
    if intent in ("volume_up", "volume_down", "volume_set", "mute", "unmute", "lock", "battery"):
        a = {"volume_up": {"op": "volume", "step": "+10"}, "volume_down": {"op": "volume", "step": "-10"},
             "volume_set": {"op": "volume", "level": slots.get("n", "")}, "mute": {"op": "mute", "on": "1"},
             "unmute": {"op": "mute", "on": "0"}, "lock": {"op": "lock"}, "battery": {"op": "status"}}[intent]
        ok, say = macfiles.sys_op(a, runner, tainted=False)
        if intent == "battery" and ok:
            m = re.search(r"배터리 \d+%[^,.]*", say)
            say = (m.group(0) + "예요.") if m else say
        return {"intent": intent, "ok": ok, "say": say}
    if intent == "stop":
        return {"intent": intent, "ok": True, "say": "", "stop": True}
    if intent == "time":
        h = now.hour
        return {"intent": intent, "ok": True,
                "say": f"지금 {'오전' if h < 12 else '오후'} {h % 12 or 12}시 {now.minute}분이에요."}
    if intent == "date":
        return {"intent": intent, "ok": True, "say": f"오늘은 {now.month}월 {now.day}일 {WD[now.weekday()]}요일이에요."}
    if intent == "timer":
        n = _num(slots.get("n", ""))
        mins = (n or 0) * (60 if slots.get("u") == "시간" else 1)
        if not 1 <= mins <= 24 * 60:
            return None
        import reminders
        at = now + dt.timedelta(minutes=mins)
        item, why = reminders.add(at.strftime("%Y-%m-%dT%H:%M"), f"{n}{slots.get('u')} 타이머", source="user")
        if not item:
            return {"intent": intent, "ok": False, "say": f"타이머를 맞추지 못했어요: {why}"}
        try:
            reminders.write_views(reminders.all_items())
        except Exception:
            pass
        return {"intent": intent, "ok": True, "say": f"{n}{slots.get('u')} 뒤에 알려 드릴게요."}
    if intent == "open_app":
        spoken = slots.get("app", "").strip()
        name = APP_KO.get(spoken.replace(" ", ""), spoken)
        allowed = {a.lower(): a for a in _apps()}
        if name.lower() not in allowed:
            return None   # not a known app: maybe a shortcut or something else; let the next rule/brain decide
        ok, say = macfiles.sys_op({"op": "open_app", "name": allowed[name.lower()]}, runner, tainted=False)
        return {"intent": intent, "ok": ok, "say": f"{allowed[name.lower()]} 열었어요." if ok else say}
    if intent == "shortcut":
        import shortcuts
        if not shortcuts.find(slots.get("sc", "")):
            return None
        r = shortcuts.run(slots.get("sc", ""), tainted=False, log=log)
        return {"intent": intent, "ok": r.get("ok", False), "say": r["say"]}
    if intent == "weather":
        import weather
        w = weather.fetch()
        if not w:
            return None   # the brain falls back to search
        i = weather.day_index(text)
        d = w["days"][min(i, len(w["days"]) - 1)]
        day = ["오늘", "내일", "모레"][min(i, 2)]
        cur = f"지금 {w['current']['temp']}도, " if i == 0 else ""
        rain = " 우산 챙기세요." if d["pop"] >= 50 else ""
        return {"intent": intent, "ok": True, "card": weather.card(w, i),
                "say": f"{w['place']} {day}은 {cur}{weather._ko(d['code'])}, 최고 {d['max']}도 최저 {d['min']}도예요.{rain}"}
    return None


def try_fast(text: str, log=print, runner=None) -> dict | None:
    """Wrapper with timing; open_app falls through to shortcut when the name is not an app."""
    t0 = time.time()
    r = run(text, runner=runner, log=log)
    if r is None:
        hit = match(text)
        if hit and hit[0] == "open_app":   # "퇴근 모드 켜": not an app, maybe an allowlisted shortcut
            import shortcuts
            if shortcuts.find(hit[1].get("app", "")):
                r = shortcuts.run(hit[1]["app"], tainted=False, log=log)
                r["intent"] = "shortcut"
    if r is not None:
        r["ms"] = int((time.time() - t0) * 1000)
    return r
