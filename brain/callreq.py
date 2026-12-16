"""자비스 call requests (통화 요청): the brain asks, the trusted daemon texts the user. Stdlib only.

The brain cannot send anything itself. When it has something worth telling the user it ends its
answer with
    <call_request reason="짧은 용건 한 문장"></call_request>
The daemon strips the tag from what is spoken/shown and calls handle(): the reason is sanitized,
deduplicated (same reason within 10 min), queued in ~/.openjarvis/brain/call_requests.jsonl and
sent as an iMessage from this Mac's Messages app:
    "자비스: <reason> — 통화 가능하실 때 전화 주세요."
The recipient is ALWAYS MY_PHONE_NUMBER from .env (read here, only that key). Nothing from the
model can change it. Turns that touched mail/calendar/web/subagent output still may request,
but the reason gets a source prefix ("[메일·일정 기반]" / "[작업·웹 기반]").
Sending starts only after one successful `haetae phone request-test` (it creates
~/.openjarvis/brain/callreq.enabled); before that requests are queued but not texted.
When the user next calls 자비스, the phone greeting reads the pending reasons and marks them
delivered (pending(), mark_delivered()). holodesk/data/requests.json mirrors the pending count.
No rate limit (user's choice, 2026-12-05).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

import turn_control

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
STATE_DIR = Path.home() / ".openjarvis" / "brain"
QUEUE = STATE_DIR / "call_requests.jsonl"
HUD = ROOT / "holodesk" / "data" / "requests.json"
ENABLED = STATE_DIR / "callreq.enabled"  # created by a successful `phone request-test`
DEDUP_S = 600
MAX_REASON = 120
SUFFIX = " — 통화 가능하실 때 전화 주세요."
PREFIX_MAIL = "[메일·일정 기반] "
PREFIX_WORK = "[작업·웹 기반] "

TAG = re.compile(r"<call_request\b(?P<attrs>[^>]*)>(?P<body>.*?)</call_request\s*>", re.S)
SELF_CLOSING = re.compile(r"<call_request\b(?P<attrs>[^>]*)/>", re.S)
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
_BAD = re.compile("[\u0000-\u001f\u007f-\u009f​-‏‪-‮⁠-⁩﻿]")
_E164 = re.compile(r"\+[1-9]\d{7,14}")


class _Lock:
    """Thread lock + flock on call_requests.lock: the daemon, phone.py and the Holodesk server are
    different processes that all read-modify-write the queue file. The path follows STATE_DIR at
    call time (tests redirect it). Not reentrant, like the threading.Lock it replaces."""

    def __init__(self):
        self._t = threading.Lock()
        self._fd = None

    def __enter__(self):
        self._t.acquire()
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(STATE_DIR / "call_requests.lock", os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except BaseException:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._t.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None
            self._t.release()
        return False


_lock = _Lock()


def strip_tags(text: str) -> str:
    return SELF_CLOSING.sub("", TAG.sub("", text or ""))


def sanitize(reason: str, limit: int = MAX_REASON) -> str:
    """One line, no control/zero-width/bidi chars, no markup, at most `limit` (default 120) chars."""
    r = re.sub(r"<[^>]*>", "", reason or "")
    r = _BAD.sub(" ", r)
    r = " ".join(r.split())
    if len(r) > limit:
        r = r[:limit - 1].rstrip() + "…"
    return r


def extract(text: str) -> list[str]:
    """Reasons from all call_request tags (attribute reason=, else the tag body)."""
    out = []
    for m in list(TAG.finditer(text or "")) + list(SELF_CLOSING.finditer(text or "")):
        attrs = dict(ATTR.findall(m.group("attrs")))
        r = sanitize(attrs.get("reason") or m.groupdict().get("body") or "")
        if r and r not in out:
            out.append(r)
    return out


def my_number(env_path: Path | None = None) -> str | None:
    """MY_PHONE_NUMBER from .env, validated E.164; the only recipient there can ever be."""
    env_path = ENV_PATH if env_path is None else env_path
    val = os.environ.get("MY_PHONE_NUMBER", "")
    if not val and env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            if line.startswith("MY_PHONE_NUMBER="):
                val = line.split("=", 1)[1].strip().strip("'\"")
                break
    val = val.strip()
    return val if _E164.fullmatch(val) else None


def message_text(reason: str) -> str:
    return f"자비스: {reason}{SUFFIX}"


def _as_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def applescript(number: str, text: str) -> str:
    """Script fed to osascript on stdin (so neither the number nor the text shows up in `ps`).
    macOS 14+ dictionary: account/participant; older names service/buddy as a fallback."""
    if not _E164.fullmatch(number or ""):
        raise ValueError("recipient is not E.164")
    if _BAD.search(text):
        raise ValueError("unsanitized text")
    return f"""set theNumber to {_as_string(number)}
set theText to {_as_string(text)}
tell application "Messages"
  try
    set acct to 1st account whose service type = iMessage
    send theText to participant theNumber of acct
  on error errA
    try
      set svc to 1st service whose service type = iMessage
      send theText to buddy theNumber of svc
    on error errB
      error "send failed: " & errA & " / " & errB
    end try
  end try
end tell
return "sent"
"""


def _redact(s: str, number: str | None) -> str:
    s = s or ""
    if number:
        s = s.replace(number, "<num>").replace(number.lstrip("+"), "<num>")
    return re.sub(r"\+?\d[\d -]{7,}\d", "<num>", s)


def send_imessage(text: str, runner=subprocess.run, force: bool = False) -> tuple[bool, str]:
    """Send `text` to MY_PHONE_NUMBER via Messages. Returns (ok, detail without the number).
    Refuses until ENABLED exists, except for the explicit test (force=True)."""
    if not force and not ENABLED.exists():
        return False, "sending not enabled yet (run `haetae phone request-test` with the user's OK)"
    number = my_number()
    if not number:
        return False, "MY_PHONE_NUMBER missing or not E.164"
    try:
        r = runner(["/usr/bin/osascript", "-"], input=applescript(number, text),
                   capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return False, "osascript timeout"
    detail = _redact((r.stdout or "").strip() + " " + (r.stderr or "").strip(), number).strip()
    if "-1743" in detail:
        detail += " (자동화 권한: 시스템 설정 > 개인정보 보호 및 보안 > 자동화에서 python3 → Messages 허용)"
    return r.returncode == 0 and "sent" in (r.stdout or ""), detail[:300]


def _read() -> list[dict]:
    try:
        return [json.loads(x) for x in QUEUE.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []


def _write(items: list[dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items[-200:]), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(QUEUE)
    write_hud(items)


def write_hud(items: list[dict] | None = None) -> None:
    items = _read() if items is None else items
    pend = [i for i in items if not i.get("delivered")]
    data = {"pending": len(pend), "items": [{"ts": i["ts"], "reason": i["reason"]} for i in pend[-5:]],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    try:
        HUD.parent.mkdir(parents=True, exist_ok=True)
        tmp = HUD.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(HUD)
    except OSError:
        pass


def _norm(r: str) -> str:
    return re.sub(r"\W+", "", r).casefold()


def enqueue(reason: str, source: str, now: float | None = None, dedup: bool = True) -> dict | None:
    """Queue one request; None if the same reason was queued within 10 minutes (dedup=False: always
    queue, used by timed reminders that are already deduplicated by their own store)."""
    now = time.time() if now is None else now
    with _lock:
        items = _read()
        key = _norm(reason)
        for i in reversed(items if dedup else []):
            if now - i.get("t", 0) > DEDUP_S:
                break
            if _norm(i.get("reason", "")) == key:
                return None
        item = {"id": uuid.uuid4().hex[:8], "t": now, "ts": time.strftime("%Y-%m-%d %H:%M", time.localtime(now)),
                "reason": reason, "source": source, "sent": None, "delivered": False}
        items.append(item)
        _write(items)
        return item


def _set(item_id: str, **fields) -> None:
    with _lock:
        items = _read()
        for i in items:
            if i.get("id") == item_id:
                i.update(fields)
        _write(items)


def handle(raw: str, source: str = "user", log=print, sender=send_imessage, background: bool = True) -> list[dict]:
    """Daemon entry: parse tags from a finished answer, queue and send each request.
    source: 'user' (clean turn) | 'mail' (touched inbox/calendar data) | 'work' (web/subagent)."""
    prefix = {"mail": PREFIX_MAIL, "work": PREFIX_WORK}.get(source, "")
    done = []
    for r in extract(raw):
        turn_control.check()
        reason = sanitize(prefix + r)
        item = enqueue(reason, source)
        if item is None:
            log(f"call request deduped: {reason!r}")
            continue
        done.append(item)

        def go(item=item, control=getattr(turn_control.worker, "current", None)):
            if control and control.cancelled.is_set():
                return
            ok, detail = sender(message_text(item["reason"]))
            _set(item["id"], sent=time.strftime("%Y-%m-%d %H:%M:%S") if ok else None,
                 send_error=None if ok else detail)
            log(f"call request {'sent' if ok else 'NOT sent'} ({item['source']}): {item['reason']!r}"
                + ("" if ok else f" — {detail}"))
        if background:
            threading.Thread(target=go, daemon=True, name="call-request").start()
        else:
            go()
    return done


def pending() -> list[dict]:
    return [i for i in _read() if not i.get("delivered")]


def mark_delivered(ids: list[str]) -> None:
    with _lock:
        items = _read()
        for i in items:
            if i.get("id") in ids:
                i["delivered"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _write(items)


def greeting_for(items: list[dict], base: str) -> str:
    """Phone greeting that first states pending call requests."""
    if not items:
        return base
    def short(r: str) -> str:  # keep the spoken part brief
        r = r.rstrip(".")
        return r if len(r) <= 40 else r[:39].rstrip() + "…"
    reasons = [short(i["reason"]) for i in items[-2:]]
    more = len(items) - len(reasons)
    head = base.rstrip(". ") + ". "
    text = head + "요청드린 용건이 있어요. " + " 그리고 ".join(r + "." for r in reasons)
    if more > 0:
        text += f" 이전 요청 {more}건이 더 있어요."
    return text + " 말씀하세요."
