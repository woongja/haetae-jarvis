"""Read-only references for one successfully spoken briefing. No model or action dispatch."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import unicodedata
from pathlib import Path

from google_fetch import atomic_write

FILE = "brief-refs.json"
TTL = 24 * 3600
UNKNOWN = "어떤 항목인지 모르겠어요. 브리핑에서 들은 이름이나 제목을 알려 주세요."


def enabled(state: Path) -> bool:
    return (state / "brief_followup.enabled").is_file()


def _hash(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def save(state: Path, items: list[dict], transcript: str, day: str) -> None:
    data = {"read_at": time.time(), "day": day, "items": items, "transcript": _hash(transcript)}
    atomic_write(state / FILE, json.dumps({"data": data, "sha256": _hash(data)}, ensure_ascii=False), 0o600)


def _load(state: Path) -> list[dict]:
    try:
        with os.fdopen(os.open(state / FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "r", encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
                return []
            record = json.load(f)
        data = record["data"]
        if record["sha256"] != _hash(data) or not 0 <= time.time() - data["read_at"] < TTL:
            return []
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data["day"]):
            return []
        saved = state / f"brief-{data['day']}.txt"
        if saved.is_symlink():
            return []
        transcript = saved.read_text(encoding="utf-8").strip()
        if _hash(transcript) != data["transcript"]:
            return []  # replay file replaced, e.g. by a text-only preview
        items = data["items"]
        seen = set()
        for it in items:
            if (it["kind"] not in ("mail", "event") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,1024}", it["id"])
                    or not all(isinstance(v, str) for v in it.values()) or not it["title"]
                    or not it["line"] or (it["kind"], it["id"]) in seen):
                return []
            _, found, transcript = transcript.partition(it["line"])
            if not found:
                return []
            seen.add((it["kind"], it["id"]))
        return items
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


_ORD = {"첫": 1, "한": 1, "두": 2, "세": 3, "네": 4, "다섯": 5, "여섯": 6, "일곱": 7,
        "여덟": 8, "아홉": 9, "열": 10}
_POSITION = re.compile(r"(?:맨\s*)?(?:(?P<last>마지막|맨끝)|처음|"
                       r"(?P<number>첫|한|두|세|네|다섯|여섯|일곱|여덟|아홉|열|[0-9]{1,2})\s*(?:번\s*째|째|번)|첫)")
_NOUN = re.compile(r"이?메일|편지|일정|회의|미팅")
_PREFIX = re.compile(r"^(?:(?:아까|아침에?|오늘|방금|좀 전에|브리핑(?:에서|에|의|때)?|읽어\s*준|말한|알려\s*준|그)\s+)+")
_SUFFIX = re.compile(r"^(?:은|는|이|가|을|를|에|로|에서)?\s*(?:뭐(?:였어|야|지)|어떤 거야|다시|알려|읽어|보여|확인|"
                     r"제목|내용|언제|몇 시|답장|보내|전송|삭제|취소|설명|말해|요약|찾아|기억|맞아|어디|누가|좀|궁금|해줘|해 줘)")


def lookup(state: Path, text: str) -> dict | None:
    """None = ordinary question. {} = unresolved reference, never fall through to the model."""
    words = " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" ?!.,~")
    nouns = list(_NOUN.finditer(words))
    if not nouns:
        return None
    prefix = _PREFIX.match(words)
    pos = list(_POSITION.finditer(words))
    if (not prefix or prefix.group().strip() in ("오늘", "아침", "아침에")) and not pos and not re.search(
            r"보낸|에서 온|한테 온|제목|관련", words):
        return None
    if len(nouns) != 1 or len(pos) > 1 or re.search(r"말고|아니[고라]|제외|빼고", words):
        return {}
    noun = nouns[0]
    kind = "mail" if noun.group() in ("메일", "이메일", "편지") else "event"
    rows = [it for it in _load(state) if it["kind"] == kind]
    if noun.group() in ("회의", "미팅"):
        rows = [it for it in rows if re.search("회의|미팅|meeting", it["title"], re.I)]
    before = words[prefix.end() if prefix else 0:noun.start()].strip()
    after = words[noun.end():].strip()
    if pos:
        marker = pos[0].group()
        if marker == after or after.startswith(marker + " "):
            after = after[len(marker):].strip()
        elif before == marker:
            before = ""
        else:
            return {}
        number = pos[0].group("number") or "첫"
        idx = int(number) if number.isdigit() else _ORD[number]
        if pos[0].group("last"):
            idx = len(rows)
        rows = rows[idx - 1:idx] if idx >= 1 else []
    if after and after not in ("은", "는", "이", "가", "을", "를", "요") and not _SUFFIX.match(after):
        return {}
    if before:
        sender = re.search(r"(?:이|가|님이|님께서|께서)?\s*보낸$|(?:에서|한테|에게서)\s*온$", before)
        title = re.search(r"^제목(?:이|에)?\s+|\s+관련$", before)
        key = before[:sender.start()] if sender else re.sub(r"^제목(?:이|에)?\s+|\s+관련$", "", before)
        key = key.strip(" '‘’\"")
        if len(key) < 2 or not re.fullmatch(r"[\w .-]+", key):
            return {}

        def matches(it):
            name = it.get("sender", "").split(" (")[0].casefold()
            return ((not title and key == name) or
                    (not sender and key in re.findall(r"[\w.-]+", it["title"].casefold())))

        rows = [it for it in rows if matches(it)]
    return rows[0] if len(rows) == 1 else {}
