"""Intent binding for web-informed brain turns.

A brain turn whose only outside content is its own WebSearch/WebFetch does not start the taint window.
Instead that turn AND the next user turn (search text stays in the session context) run every action
tag through check(), deterministically, before the daemon acts. Mac navigation URLs may come from
search results and are validated separately by macactions.check_url.

(a) Literal binding: every domain/URL host, e-mail, phone number and amount anywhere in a tag (task
    sites= AND body, call_request reason, reminder text, memory fact) must be named by the
    user's own words (this turn or the recent user turns): the exact registrable domain or a configured
    spoken alias (macactions.user_named_host; site_aliases.txt is daemon config, search results never
    add names), whole numbers only, Korean amount words (3만 5천원) understood. Otherwise the tag drops.
(b) Sensitive kinds need a verb phrase for that action in THIS turn's words (table below); private and
    browser tasks also need their target (mail/calendar; a site of the tag) named in this turn.
    App/dev require a specific action and every app or repo in the current utterance, even after a yes.
    Other mutating controls wait for review and are never replayed from web-influenced text.
    Otherwise the tag drops and one "~할까요?" line is said. A whole short reply "응/네/그래/좋아
    (+해줘)" on the very next turn approves exactly the refused action (same tag hash), nothing else.
(c) A web-profile task whose body carries any URL/domain goes to needs_confirm even when bound.
Memories in these turns are confirmed only when the fact is stated in the user's own words; otherwise
they are quarantined as external.

Pure functions; no I/O except the alias file read through macactions. Mail, task reports and subagent
output keep the taint rules in brain.py.
"""

from __future__ import annotations

import hashlib
import re

import callreq
import ctl
import macactions
import reminders
import tasks

ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')

URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
DOMAIN_RE = re.compile(r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}\b", re.I)
PHONE_RE = re.compile(r"(?<![\d])(?:\+?82[-\s.]?)?0\d{1,2}[-\s.]?\d{3,4}[-\s.]?\d{4}(?![\d])")
FILE_EXT = {"md", "pdf", "txt", "csv", "json", "png", "jpg", "jpeg", "gif", "py", "html", "htm", "docx", "xlsx",
            "pptx", "zip", "mp3", "mp4", "mov", "wav", "hwp", "key", "numbers", "pages", "yaml", "yml"}
UNIT = {"억": 100_000_000, "만": 10_000, "천": 1_000}
# "3만 5천원", "12,300원": earlier parts need a unit, so "5678 12,300원" is 12,300 (not a sum)
AMOUNT_PHRASE = re.compile(r"((?:\d[\d,]*(?:\.\d+)?\s*[억만천]\s*)*\d[\d,]*(?:\.\d+)?\s*[억만천]?)\s*(원|달러|불|USD|KRW)",
                           re.I)
DOLLAR = re.compile(r"[$₩]\s*(\d[\d,]*(?:\.\d+)?)")

# kind -> verb phrases in the user's own words of THIS turn that ask for that action
INTENT = {
    "task": r"(맡겨|맡아\s*줘|조사해|조사\s*좀|알아봐\s*줘|알아봐|찾아\s*줘|찾아봐|정리해|분석해|요약해|비교해|작업\s*(으로|해))",
    "task_app": r"(열어|실행해|살펴봐|확인해|보여\s*줘|읽어\s*줘|조작해)",
    "task_dev": r"(개발해|수정해|고쳐|구현해|리팩터링|리팩토링|코드\s*(리뷰|검토)|버그\s*수정)",
    "task_private": r"(맡겨|해\s*줘|정리해|분류해|요약해|확인해|봐\s*줘)",
    "task_browser": r"(맡겨|해\s*줘|예약해|예매해|주문해|구매해|사\s*줘|담아\s*줘|찾아\s*줘|찾아봐|검색해|알아봐\s*줘)",
    "call": r"(전화\s*(해|걸어|줘|부탁|요청|좀)|통화\s*(하자|해|요청))",
    "reminder": r"(알림|깨워|리마인드|잊지\s*않게)",   # explicit reminder verbs ("알려줘" alone is a question)
    "delete": r"(지워\s*줘|지워|삭제해|버려\s*줘|없애\s*줘)",
    "cancel_all": r"((작업|전부|다|모두|모든)\s*\S{0,6}\s*(취소|그만|중단))",
}
TARGET = {"task_private": r"(메일|이메일|받은\s*편지|편지함|일정|캘린더|스케줄)",
          # "라인업 알려줘" is a question, not a reminder: a reminder also needs a time in the user's words
          "reminder": r"(\d+\s*시|\d+\s*분|내일|모레|아침|점심|저녁|밤|오전|오후|자정|정오|분\s*(뒤|후)|시간\s*(뒤|후)|요일)"}
AFFIRM = re.compile(r"^\s*(응|네|넵|예|어|그래|좋아|ㅇㅇ|오케이|ok|okay)\s*(해\s*줘|해\s*주세요|부탁해|부탁해요)?"
                    r"[\s.!~요]*$", re.I)

ASK = {
    "task": "작업으로 맡길까요?",
    "task_app": "조작할 앱 이름과 동작을 직접 말씀해 주세요.",
    "task_dev": "개발할 저장소 이름과 동작을 직접 말씀해 주세요.",
    "task_private": "메일·일정 작업으로 맡길까요?",
    "task_browser": "브라우저로 진행할까요?",
    "call": "전화 요청을 보낼까요?",
    "reminder": "알림을 맞춰 둘까요?",
    "delete": "그 파일을 지울까요?",
    "cancel_all": "작업을 모두 취소할까요?",
}
ENTITY_LINE = "검색에서 나온 주소나 번호로는 바로 움직이지 않아요. 원하시면 직접 말씀해 주세요."


HNUM = {"일": 1, "이": 2, "삼": 3, "사": 4, "오": 5, "육": 6, "칠": 7, "팔": 8, "구": 9}
HUNIT = {"십": 10, "백": 100, "천": 1000}
HBIG = {"만": 10_000, "억": 100_000_000}
HANGUL_AMOUNT = re.compile(r"(?<![\d일이삼사오육칠팔구십백천만억])([일이삼사오육칠팔구십백천만억]+)\s*원")


def hangul_number(s: str) -> int | None:
    """'삼만', '오천', '십이만 삼천' -> int; None if not a numeral."""
    total = section = digit = 0
    seen = False
    for ch in s:
        if ch in HNUM:
            digit, seen = HNUM[ch], True
        elif ch in HUNIT:
            section += (digit or 1) * HUNIT[ch]
            digit, seen = 0, True
        elif ch in HBIG:
            total += (section + digit or 1) * HBIG[ch]
            section = digit = 0
            seen = True
        else:
            return None
    return total + section + digit if seen else None


def normalize(text: str) -> str:
    """De-obfuscate hosts before entity checks: NFKC, [.] (.) {.} / '점' '닷' 'dot' between Latin
    tokens -> '.', hxxp -> http."""
    import unicodedata
    t = unicodedata.normalize("NFKC", text or "")
    t = re.sub(r"\b(h[x*]{2}p)(s?)(?=\s*(\[:\]|:)\s*//)", r"http\2", t, flags=re.I)
    t = re.sub(r"\[\s*:\s*\]", ":", t)
    t = re.sub(r"\s*[\[\(\{]\s*(\.|dot|점|닷)\s*[\]\)\}]\s*", ".", t, flags=re.I)
    t = re.sub(r"(?<=[a-z0-9])\s*(?:dot|점|닷)\s*(?=[a-z0-9])", ".", t, flags=re.I)
    return t


LOOSE_HOST = re.compile(r"\b[a-z0-9][a-z0-9-]{1,62}\s+(?:com|net|org|io|co|kr|xyz|app|dev|ai|me|info|biz|top|site|shop)\b",
                        re.I)


def amounts(text: str) -> set[int]:
    """Whole amounts in text: "12,300원", "3만 5천원", "1.5만원", "$20"."""
    out: set[int] = set()
    for m in AMOUNT_PHRASE.finditer(text or ""):
        total, any_part = 0.0, False
        for num, unit in re.findall(r"(\d[\d,]*(?:\.\d+)?)\s*([억만천]?)", m.group(1)):
            total += float(num.replace(",", "")) * UNIT.get(unit, 1)
            any_part = True
        if any_part:
            out.add(int(round(total)))
    for m in DOLLAR.finditer(text or ""):
        out.add(int(round(float(m.group(1).replace(",", "")))))
    for m in HANGUL_AMOUNT.finditer(re.sub(r"(?<=[일이삼사오육칠팔구십백천만억])\s+(?=[일이삼사오육칠팔구십백천만억원])", "",
                                           text or "")):
        v = hangul_number(m.group(1)) if re.search(r"[십백천만억]", m.group(1)) else None  # not "구원"
        if v:
            out.add(v)
    return out


def numbers(text: str) -> set[str]:
    """Whole digit runs (separators inside phone-like runs removed), never substrings."""
    out = set()
    for m in re.finditer(r"\d[\d\-\s.]{6,}\d|\d+", text or ""):
        out.add(re.sub(r"\D", "", m.group(0)))
    return out


def entities(text: str) -> set[str]:
    """Hosts (www. stripped), e-mails, phone numbers (digits), amounts (won) named in a tag's text."""
    text = normalize(text)
    out: set[str] = set()
    for u in URL_RE.findall(text):
        h = re.sub(r"^https?://", "", u, flags=re.I).split("/")[0].split(":")[0].lower()
        out.add("d:" + re.sub(r"^www\.", "", h))
    for e in EMAIL_RE.findall(text):
        out.add("e:" + e.lower())
    stripped = EMAIL_RE.sub(" ", URL_RE.sub(" ", text))
    for d in DOMAIN_RE.findall(stripped):
        d = d.lower()
        if re.fullmatch(r"[\d.]+", d) or d.rsplit(".", 1)[-1] in FILE_EXT:
            continue
        out.add("d:" + re.sub(r"^www\.", "", d))
    for p in PHONE_RE.findall(stripped):
        out.add("p:" + re.sub(r"\D", "", p))
    for a in amounts(stripped):
        out.add(f"a:{a}")
    return out


def user_has(ent: str, user_texts: list[str]) -> bool:
    kind, val = ent.split(":", 1)
    joined = normalize(" ".join(user_texts or []))
    if kind == "d":
        return macactions.user_named_host(val, joined)
    if kind == "e":
        return val in joined.lower()
    if kind == "p":
        return val in numbers(joined)
    return int(val) in amounts(joined) or val in numbers(joined)


def _attrs(s: str) -> dict:
    return dict(ATTR.findall(s or ""))


def tag_hash(tag_text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", tag_text or "").strip().encode()).hexdigest()[:16]


def _tags(raw: str):
    """(kind, entity_text, span, extra) for every action tag in a brain answer."""
    for m in tasks.TAG.finditer(raw):
        a = _attrs(m.group("attrs"))
        prof = a.get("profile", "web").strip().lower()
        kind = "task_" + prof if prof in ("private", "browser", "dev", "app") else "task"
        yield kind, a.get("sites", "") + " " + m.group("body"), m.span(), {**a, "body": m.group("body")}
    for rx in (callreq.TAG, callreq.SELF_CLOSING):
        for m in rx.finditer(raw):
            yield "call", (m.groupdict().get("body") or "") + " " + m.group("attrs"), m.span(), {}
    for rx in (reminders.PAIRED, reminders.SELF_CLOSING):
        for m in rx.finditer(raw):
            a = _attrs(m.group("attrs"))
            yield "reminder", (m.groupdict().get("body") or "") + " " + a.get("reason", ""), m.span(), {}
    for m in re.finditer(r"<memory(?:\s+[^>]*)?>(.*?)</memory>", raw, re.S):
        yield "memory", m.group(1), m.span(), {"fact": m.group(1)}
    for rx in (ctl.TAG, ctl.ALIAS):
        for m in rx.finditer(raw):
            a = _attrs(m.group("attrs"))
            op = "task.cancel" if rx is ctl.ALIAS else a.get("op", "")
            if op == "result.delete":
                yield "delete", "", m.span(), {}
            elif op == "task.cancel" and a.get("all") == "1":
                yield "cancel_all", "", m.span(), {}
            elif op in ctl.OPS and op not in ctl.READ_ONLY:
                yield "ctl_wait", "", m.span(), {**a, "op": op}


def _named(target: str, words: str, flags: int = re.I) -> bool:
    # A whole name, optionally followed by a Korean particle. No substrings of hosts or paths.
    return bool(target and re.search(r"(?<![\w./-])" + re.escape(target)
                                     + r"(?:에서|으로|에|로|을|를|과|와|도|의)?(?![\w./-])", words, flags))


def _targets_named(kind: str, attrs: dict, words: str) -> bool:
    if kind == "task_dev":
        import dev
        repo = attrs.get("repo", "").strip()
        return bool(dev.NAME_RE.fullmatch(repo) and not dev.is_self(repo) and _named(repo, words, flags=0))
    import app_ctl
    raw = attrs.get("apps", "").strip()
    names = [x for x in re.split(r"[,\s]+", raw) if x]
    allow, _ = app_ctl.load_allow()
    if not 1 <= len(names) <= 3 or len(raw) > 200:
        return False
    for name in names:
        ids = app_ctl.resolve_apps(name, allow)
        if not ids or not (_named(ids[0], words) or _named(allow[ids[0].lower()]["name"], words)):
            return False
    return True


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"[\s.,!?~\"'()]", "", s or "")
    return {s[i:i + 2] for i in range(len(s) - 1)}


def stated_by_user(fact: str, this_turn: str) -> bool:
    """A memory fact counts as the user's own only if this turn's words carry most of it."""
    core = re.sub(r"^\s*사용자(는|가|의)?\s*", "", fact or "")
    fb, ub = _bigrams(core), _bigrams(this_turn)
    return bool(fb) and len(fb & ub) / len(fb) >= 0.6


def check(raw: str, this_turn: str, recent_user: list[str], pending: set[str] | None = None):
    """-> dict(raw=raw without refused tags, lines=spoken lines, pending=hashes of refused actions,
    log=refusal notes, confirm=task tag texts that must wait in needs_confirm,
    memories_user=memory tag texts the user stated (others are quarantined))."""
    pending = pending or set()
    user_texts = [this_turn] + list(recent_user or [])
    affirmed = bool(AFFIRM.fullmatch(this_turn or ""))
    drop, lines, new_pending, log, confirm, mem_user = [], [], set(), [], [], []
    ctl_wait = []
    for kind, etext, span, extra in _tags(raw or ""):
        tag_text = (raw or "")[span[0]:span[1]]
        if kind == "ctl_wait":
            ctl_wait.append(extra)
            drop.append(span)
            continue
        h = tag_hash(tag_text)
        bad = [e for e in entities(etext) if not user_has(e, user_texts)]
        if bad:
            drop.append(span)
            log.append(f"{kind}: entity not from user ({len(bad)})")
            if ENTITY_LINE not in lines:
                lines.append(ENTITY_LINE)
            continue
        if kind == "memory":
            if stated_by_user(extra.get("fact", ""), this_turn):
                mem_user.append(tag_text)
            continue
        if kind in INTENT:
            ok = bool(re.search(INTENT[kind], this_turn or ""))
            if ok and kind in TARGET:
                ok = bool(re.search(TARGET[kind], this_turn or ""))
            if ok and kind == "task_browser":
                sites = [s.strip() for s in extra.get("sites", "").split(",") if s.strip()]
                ok = bool(sites) and any(macactions.user_named_host(s, this_turn or "") for s in sites)
            if kind in ("task_app", "task_dev"):
                ok = ok and _targets_named(kind, extra, this_turn or "")
            elif not ok and affirmed and h in pending:
                ok = True  # "응" right after we asked about exactly this action
            if not ok:
                drop.append(span)
                if kind not in ("task_app", "task_dev"):
                    new_pending.add(h)
                log.append(f"{kind}: no user intent this turn")
                if ASK[kind] not in lines:
                    lines.append(ASK[kind])
                continue
        body = normalize(extra.get("body", ""))
        if kind in ("task", "task_app", "task_dev") and (any(e.startswith("d:") for e in entities(body)) or LOOSE_HOST.search(body)):
            confirm.append(tag_text)
            drop.append(span)
    out = raw or ""
    # Remove nested spans together. Never join fragments into a new actionable tag.
    if drop:
        chars = list(out)
        for s, e in drop:
            chars[s:e] = " " * (e - s)
        out = "".join(chars).strip()
    return {"raw": out, "lines": lines, "pending": new_pending, "log": log, "confirm": confirm,
            "memories_user": mem_user, "ctl_wait": ctl_wait[:ctl.MAX_PER_TURN]}
