"""Live Steer: the user corrects a RUNNING task by voice.

Delivery (chosen in the plan): task processes get their prompt once on stdin (closed at start), so a
live channel into the session does not exist; the harness PostToolUse hook is the deterministic tool
boundary we already own. The daemon appends a steer to STORE/<id>.steer.jsonl (0600; the task cannot
read STORE); the hook returns pending steers as additionalContext labelled "사용자 수정 지시" and marks
them consumed. No new privileges: a steer is text only and can never change intent.json (sealed at
start; the harness refuses tools if the intent file changes).

Limits: <= 300 chars, <= 5 steers per task, 1 per 10 s. Steers that would widen scope (new sites,
outbound sends, payments, model/profile/path changes) are refused; the task must use the existing
request paths (request_site_access, defer approvals) for those.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

MAX_CHARS = 300
MAX_PER_TASK = 5
MIN_GAP_S = 10
LABEL = "사용자 수정 지시 (사용자 직접, 작업 범위 안에서만)"
TAG = re.compile(r'<steer\b(?P<attrs>[^>]*)>(?P<text>.*?)</steer\s*>', re.S)
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
WIDEN = re.compile(
    r"(메일\s*(보내|전송|발송)|문자\s*보내|전송해|발송해|보내\s*줘|예약해|예매해|결제|구매|주문해|송금|이체|"
    r"오퍼스|opus|fable|페이블|깊게|꼼꼼히|브라우저로|로그인|메일함|받은\s*편지|캘린더에\s*(넣|추가|등록)|"
    r"다른\s*폴더|바탕\s*화면|다운로드\s*폴더|프로필|권한|사이트\s*(추가|더)|"
    r"다른\s*앱|앱\s*(추가|더)|메모\s*앱|캘린더\s*앱|파인더|finder|카카오|카톡|터미널|설정\s*앱|시스템\s*설정)", re.I)


def steer_path(task_id: str, store: Path) -> Path:
    return store / f"{task_id}.steer.jsonl"


def seal_path(task_id: str, store: Path) -> Path:
    return store / f"{task_id}.intent.sha"


def _write_0600(p: Path, text: str, append: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(p, flags, 0o600)
    with os.fdopen(fd, "a" if append else "w", encoding="utf-8") as f:
        f.write(text)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def seal_intent(intent_file: Path, task_id: str, store: Path) -> None:
    """Called by the daemon right after writing intent.json: the intent is immutable from here on."""
    _write_0600(seal_path(task_id, store), _sha(intent_file))


def intent_intact(intent_file: Path, task_id: str, store: Path) -> bool:
    """True when no seal exists (tasks started before Live Steer) or the intent matches its seal."""
    sp = seal_path(task_id, store)
    if not sp.exists():
        return True
    try:
        return sp.read_text(encoding="utf-8").strip() == _sha(intent_file)
    except OSError:
        return False


def _lines(task_id: str, store: Path) -> list[dict]:
    try:
        raw = steer_path(task_id, store).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for l in raw:
        try:
            out.append(json.loads(l))
        except ValueError:
            continue
    return out


def state(task_id: str, store: Path) -> dict:
    """{count, last_at, consumed, last_text} for tasks_live."""
    items = [x for x in _lines(task_id, store) if x.get("kind") == "steer"]
    done = {x.get("id") for x in _lines(task_id, store) if x.get("kind") == "consumed"}
    last = items[-1] if items else {}
    return {"count": len(items), "last_at": last.get("ts"), "consumed": bool(last) and last.get("id") in done,
            "last_text": last.get("text", "")}


def clean(text: str) -> str:
    t = re.sub(r"[\x00-\x1f​-‏‪-‮⁦-⁩]", " ", text or "")
    t = re.sub(r"<[^>]{0,200}>", "", t)
    return re.sub(r"\s+", " ", t).strip()


# host-like token: letters (any script) / digits / hyphens with a dot or a Korean "점/닷", Unicode-aware
HOSTISH = re.compile(r"(?<![\w.-])[^\W_][\w-]*(?:\s*(?:\.|점|닷|\[\.\]|\(dot\))\s*[^\W_][\w-]*)+", re.U)


def _brand_names() -> dict:
    try:
        import macactions
        return {k.lower(): [d.lower() for d in v] for k, v in macactions.load_aliases().items()}
    except Exception:
        return {}


def widening(text: str, intent: dict) -> str:
    """'' if the steer only narrows/rewords; else a short reason."""
    import unicodedata
    text = unicodedata.normalize("NFKC", text or "")
    if re.search(r"수신|참조|받는\s*(?:이|사람)|참석|참가|초대|공유|보내|전송|한테|에게|invite|recipient|"
                 r"attend|participant|send|share|\b(?:cc|bcc)\b", text, re.I) or (
            intent.get("apps") and re.search(r"추가|포함|사람|넣어|\b(?:add|include)\b", text, re.I)):
        return "새 연락처"
    if WIDEN.search(text):
        return "작업 범위를 넓히는 수정"
    hosts = {h.lower() for h in intent.get("hosts") or []}

    def in_scope(dom: str) -> bool:
        return any(dom == h or dom.endswith("." + h) for h in hosts)
    for tok in HOSTISH.findall(text):
        t = re.sub(r"\s*(점|닷|\[\.\]|\(dot\))\s*", ".", tok).lower()
        if "." not in t or re.fullmatch(r"[\d.]+", t):
            continue
        if not t.isascii():
            return "새 사이트"                      # confusable / non-ASCII host spelling
        if t.rsplit(".", 1)[-1].isalpha() and len(t.rsplit(".", 1)[-1]) >= 2 and not in_scope(t):
            return "새 사이트"
    low = text.lower()
    for name, doms in _brand_names().items():      # bare brand words ("naver", "쿠팡") without a TLD
        if name and name in low and not any(in_scope(d) for d in doms):
            return "새 사이트"
    try:
        import intent as I
        ents = I.entities(text)
    except Exception:
        ents = set()
    hosts = {h.lower() for h in intent.get("hosts") or []}
    for e in ents:
        kind, val = e.split(":", 1)
        if kind == "d" and not any(val == h or val.endswith("." + h) for h in hosts):
            return "새 사이트"
        if kind in ("e", "p"):
            return "새 연락처"
    return ""


def add(task_id: str, text: str, intent: dict, store: Path, now: float | None = None,
        per_step: bool = False) -> tuple[bool, str]:
    """Append one steer (the daemon only). -> (ok, reason).
    per_step (L2a foreground app tasks): the limit is one steer per step instead of one per 10 s, i.e. a new
    steer is refused only while the previous one has not yet been delivered by the PostToolUse hook."""
    now = time.time() if now is None else now
    t = clean(text)
    if not t:
        return False, "empty"
    if len(t) > MAX_CHARS:
        return False, "too_long"
    why = widening(t, intent)
    if why:
        return False, f"widening:{why}"
    lines = _lines(task_id, store)
    items = [x for x in lines if x.get("kind") == "steer"]
    if len(items) >= MAX_PER_TASK:
        return False, "limit"
    if per_step:
        done = {x.get("id") for x in lines if x.get("kind") == "consumed"}
        if items and items[-1].get("id") not in done:
            return False, "rate"
    elif items and now - float(items[-1].get("ts", 0)) < MIN_GAP_S:
        return False, "rate"
    sid = hashlib.sha256(f"{task_id}{now}{t}".encode()).hexdigest()[:10]
    _write_0600(steer_path(task_id, store), json.dumps({"kind": "steer", "id": sid, "ts": now, "text": t},
                                                       ensure_ascii=False) + "\n", append=True)
    return True, sid


def take_pending(task_id: str, store: Path, now: float | None = None) -> list[dict]:
    """For the harness PostToolUse hook: unconsumed steers, marked consumed in the same call. An exclusive
    flock on a sidecar lock file makes read+mark atomic, so parallel hooks never deliver one steer twice."""
    import fcntl
    lock = store / f"{task_id}.steer.lock"
    fd = os.open(lock, os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        lines = _lines(task_id, store)
        done = {x.get("id") for x in lines if x.get("kind") == "consumed"}
        pend = [x for x in lines if x.get("kind") == "steer" and x.get("id") not in done]
        if pend:
            now = time.time() if now is None else now
            _write_0600(steer_path(task_id, store),
                        "".join(json.dumps({"kind": "consumed", "id": x["id"], "ts": now}) + "\n" for x in pend),
                        append=True)
        return pend
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def context_text(pend: list[dict]) -> str:
    body = "\n".join(f"- {x['text']}" for x in pend)
    return (f"[{LABEL}]\n{body}\n"
            "이 지시는 지금 작업의 범위 안에서만 따른다(사이트·전송·권한·모델을 넓히지 않는다). "
            "넓혀야 하면 하지 말고 기존 요청 절차를 쓴다. progress.md의 next 줄에 반영 내용을 적는다.")


def parse_tags(raw: str) -> list[dict]:
    out = []
    for m in TAG.finditer(raw or ""):
        a = dict(ATTR.findall(m.group("attrs")))
        out.append({"task": a.get("task", ""), "text": m.group("text")})
    return out[:2]


def strip_tags(text: str) -> str:
    return TAG.sub("", text or "")
