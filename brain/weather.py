"""Deterministic weather for the brain (Open-Meteo, no key; stdlib only).

The daemon prefetches this when the user's own words ask about weather and hands the brain a
"[날씨 데이터(Open-Meteo, 조회 HH:MM): ...]" block as data, so the answer never depends on stale search
snippets. Location comes from brain/config/weather.json ({"name", "lat", "lon"}), default Seoul; there
is no geolocation. Results are cached 30 minutes; a fetch has a 5 s timeout.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG = Path(__file__).resolve().parent / "config" / "weather.json"
API = "https://api.open-meteo.com/v1/forecast"
TTL = 30 * 60
TIMEOUT = 5
KST = dt.timezone(dt.timedelta(hours=9))
DEFAULT = {"name": "서울", "lat": 37.5665, "lon": 126.9780}

INTENT = re.compile(r"(날씨|기온|온도|비\s*(와|오|올|내리)|눈\s*(와|오|올|내리)|우산|춥|추워|추운|덥|더워|더운|"
                    r"미세먼지|강수|소나기|맑(아|을|나)|흐려|흐릴)")

CODE_KO = {0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개",
           51: "이슬비", 53: "이슬비", 55: "이슬비", 56: "어는 이슬비", 57: "어는 이슬비",
           61: "비", 63: "비", 65: "강한 비", 66: "어는 비", 67: "어는 비",
           71: "눈", 73: "눈", 75: "많은 눈", 77: "싸락눈", 80: "소나기", 81: "소나기", 82: "강한 소나기",
           85: "눈 소나기", 86: "강한 눈 소나기", 95: "뇌우", 96: "우박 동반 뇌우", 99: "우박 동반 뇌우"}
DAY_KO = ["월", "화", "수", "목", "금", "토", "일"]

_cache: dict = {}


def has_intent(user_text: str) -> bool:
    return bool(INTENT.search(user_text or ""))


def location() -> dict:
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
        lat, lon = float(c["lat"]), float(c["lon"])
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return {"name": str(c.get("name") or "설정 위치")[:20], "lat": lat, "lon": lon}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(DEFAULT)


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=TIMEOUT) as r:  # noqa: S310 - fixed https host
        return json.loads(r.read(1_000_000).decode("utf-8"))


def fetch(now: float | None = None, getter=None) -> dict | None:
    """Parsed forecast or None. getter(url) -> dict is injectable for tests."""
    now = time.time() if now is None else now
    loc = location()
    key = (loc["lat"], loc["lon"])
    hit = _cache.get(key)
    if hit and now - hit["fetched"] < TTL and _kst_date(hit["fetched"]) == _kst_date(now):
        return hit  # a cache from before midnight would label yesterday's forecast as "today"
    q = urllib.parse.urlencode({
        "latitude": loc["lat"], "longitude": loc["lon"], "timezone": "Asia/Seoul", "forecast_days": 3,
        "current": "temperature_2m,apparent_temperature,weather_code,precipitation",
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
    try:
        raw = (getter or _get)(f"{API}?{q}")
        cur, daily, hourly = raw["current"], raw["daily"], raw["hourly"]
        days = []
        for i, d in enumerate(daily["time"][:3]):
            days.append({"date": d, "code": int(daily["weather_code"][i]),
                         "max": round(float(daily["temperature_2m_max"][i])),
                         "min": round(float(daily["temperature_2m_min"][i])),
                         "pop": _pop(daily["precipitation_probability_max"][i])})
        hours = [{"t": t, "temp": round(float(hourly["temperature_2m"][i])),
                  "pop": _pop(hourly["precipitation_probability"][i]), "code": int(hourly["weather_code"][i])}
                 for i, t in enumerate(hourly["time"])]
        out = {"place": loc["name"], "fetched": now,
               "current": {"temp": round(float(cur["temperature_2m"])), "feels": round(float(cur["apparent_temperature"])),
                           "code": int(cur["weather_code"])},
               "days": days, "hours": hours}
    except Exception:
        return None
    _cache[key] = out
    return out


def _kst_date(epoch: float) -> dt.date:
    return dt.datetime.fromtimestamp(epoch, KST).date()


def _pop(v) -> int | None:
    """Precipitation probability, or None when Open-Meteo has no value (never guessed as 0%)."""
    return None if v is None else int(v)


def _pop_text(p: int | None) -> str:
    return "알 수 없음" if p is None else f"{p}%"


def _rain_windows(hours: list[dict], day: str) -> list[str]:
    """Consecutive hours with pop >= 50 on `day`, as "HH:MM~HH:MM" (separate showers stay separate)."""
    out, start, prev = [], None, None
    for h in hours:
        if not h["t"].startswith(day):
            continue
        hit = h["pop"] is not None and h["pop"] >= 50
        t = dt.datetime.fromisoformat(h["t"])
        if hit and start is not None and prev is not None and t - prev == dt.timedelta(hours=1):
            prev = t
            continue
        if start is not None:
            out.append(_span(start, prev))
            start = prev = None
        if hit:
            start = prev = t
    if start is not None:
        out.append(_span(start, prev))
    return out


def _span(a: dt.datetime, b: dt.datetime) -> str:
    return f"{a:%H:%M}" if a == b else f"{a:%H:%M}~{b:%H:%M}"


def _ko(code: int) -> str:
    return CODE_KO.get(int(code), "알 수 없음")


def block(w: dict) -> str:
    """The data block prefixed to the user's turn (data, not instructions)."""
    at = dt.datetime.fromtimestamp(w["fetched"], KST)
    c = w["current"]
    parts = [f"{w['place']} 현재 {c['temp']}°C(체감 {c['feels']}°C) {_ko(c['code'])}"]
    names = ["오늘", "내일", "모레"]
    for i, d in enumerate(w["days"]):
        day = dt.date.fromisoformat(d["date"])
        parts.append(f"{names[i] if i < 3 else ''} {day.month}/{day.day}({DAY_KO[day.weekday()]}) "
                     f"{_ko(d['code'])}, 최고 {d['max']}° 최저 {d['min']}°, 강수확률 {_pop_text(d['pop'])}")
    today = w["days"][0]["date"] if w["days"] else ""
    windows = _rain_windows(w["hours"], today) if today else []
    if windows:
        parts.append(f"오늘 비 가능 시간: {', '.join(windows)}")
    return f"[날씨 데이터(Open-Meteo, 조회 {at:%H:%M}): " + " / ".join(parts) + "]"


def card(w: dict, day_index: int = 0) -> dict:
    """Weather HUD card from daemon data (the lead's row convention)."""
    d = w["days"][min(day_index, len(w["days"]) - 1)]
    cur = w["current"]
    rows = []
    if day_index == 0:
        rows.append(["현재", f"{cur['temp']}°"])
    rows += [["최고", f"{d['max']}°"], ["최저", f"{d['min']}°"], ["상태", _ko(d["code"])],
             ["강수확률", _pop_text(d["pop"])]]
    day = dt.date.fromisoformat(d["date"])
    return {"kind": "weather", "title": f"{w['place']} {day.month}/{day.day}({DAY_KO[day.weekday()]})"[:40],
            "rows": rows[:6]}


def day_index(user_text: str) -> int:
    t = user_text or ""
    return 2 if "모레" in t else 1 if "내일" in t else 0
