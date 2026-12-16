#!/usr/bin/env python3
"""자비스 timed reminders (예약 알림): the brain schedules, the trusted daemon fires. Stdlib only.

The brain cannot send or schedule anything itself. It ends its answer with
    <reminder at="2026-12-06T09:00" reason="논문 마감"/>          (Asia/Seoul wall-clock time)
    <reminder_cancel id="a1b2c3d4"/>
The daemon strips the tags from what is spoken/shown and calls handle(): `at` must parse, lie in the
future (the current minute is still accepted) and within one year; the reason is sanitized with callreq.sanitize(); at most
200 pending; the same reason at the same minute is stored once. Reminders live in
~/.openjarvis/brain/reminders.jsonl (0600, rewritten atomically under an flock, so the CLI and the
daemon can both write). A read-only copy for the brain is written to workspace/memory/reminders.md
(the brain's settings allow Read there and no Write), and the next three go to
holodesk/data/reminders.json.

Firing: run_loop() is a thread inside the brain daemon. It wakes at most every 30 s (earlier when
something is due sooner), reloads the file, and delivers each due reminder as an iMessage to
MY_PHONE_NUMBER only (callreq.send_imessage, same gate) with the wording
    "자비스 알림: <reason>"          (late: "자비스 알림 (늦은 알림): <reason>")
and queues it in callreq's queue so the next phone greeting reads it. Due reminders found more than
2 minutes late (Mac asleep/off, daemon down) get the late note if < 12 h late, else status "missed".
Dry run: while ~/.openjarvis/brain/reminders.dryrun exists, delivery appends to
reminders.dryrun.log instead (no iMessage, no greeting queue); used by the live test.

CLI (via `haetae reminders ...`):
    reminders.py list | cancel <id> | add "YYYY-MM-DD HH:MM" "<reason>"
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import turn_control

sys.path.insert(0, str(Path(__file__).resolve().parent))
import callreq  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path.home() / ".openjarvis" / "brain"
STORE = STATE_DIR / "reminders.jsonl"
LOCKFILE = STATE_DIR / "reminders.lock"
DRYRUN_FLAG = STATE_DIR / "reminders.dryrun"
DRYRUN_LOG = STATE_DIR / "reminders.dryrun.log"
VIEW = ROOT / "brain" / "workspace" / "memory" / "reminders.md"
HUD = ROOT / "holodesk" / "data" / "reminders.json"

KST = dt.timezone(dt.timedelta(hours=9))
MAX_PENDING = 200
MAX_AHEAD = dt.timedelta(days=365)
LATE_AFTER = dt.timedelta(seconds=120)   # later than this -> "(늦은 알림)"
MISSED_AFTER = dt.timedelta(hours=12)    # later than this -> status "missed", not delivered
TICK_S = 30
KEEP_DONE = 300                          # finished entries kept in the file
WEEKDAYS = "월화수목금토일"

PAIRED = re.compile(r"<reminder\b(?P<attrs>[^>]*?)(?<!/)>(?P<body>.*?)</reminder\s*>", re.S)
SELF_CLOSING = re.compile(r"<reminder\b(?P<attrs>[^>]*)/>", re.S)
CANCEL_PAIRED = re.compile(r"<reminder_cancel\b(?P<attrs>[^>]*?)(?<!/)>.*?</reminder_cancel\s*>", re.S)
CANCEL_SELF = re.compile(r"<reminder_cancel\b(?P<attrs>[^>]*)/>", re.S)
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
ID_OK = re.compile(r"[0-9a-f]{4,16}")

_mem_lock = threading.RLock()


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


# --------------------------------------------------------------------------
# tags
# --------------------------------------------------------------------------

def strip_tags(text: str) -> str:
    t = text or ""
    for rx in (CANCEL_PAIRED, CANCEL_SELF, PAIRED, SELF_CLOSING):
        t = rx.sub("", t)
    return t


def extract(text: str) -> list[dict]:
    """[{at, reason}] raw (unvalidated) from all <reminder> tags, in order of appearance."""
    out = []
    t = text or ""
    for m in sorted(list(PAIRED.finditer(t)) + list(SELF_CLOSING.finditer(t)), key=lambda m: m.start()):
        attrs = dict(ATTR.findall(m.group("attrs")))
        out.append({"at": attrs.get("at", ""), "reason": attrs.get("reason") or (m.groupdict().get("body") or "")})
    return out


def extract_cancels(text: str) -> list[str]:
    ids = []
    for m in list(CANCEL_PAIRED.finditer(text or "")) + list(CANCEL_SELF.finditer(text or "")):
        i = dict(ATTR.findall(m.group("attrs"))).get("id", "").strip().lower()
        if i and i not in ids:
            ids.append(i)
    return ids


def parse_at(raw: str) -> dt.datetime | None:
    """'2026-12-06T09:00' / '2026-12-06 09:00[:SS]' = Seoul wall-clock; an explicit offset or Z is
    converted to Seoul. Returns an aware KST datetime floored to the minute, or None."""
    s = (raw or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:?\d{2})?", s):
        return None
    try:
        d = dt.datetime.fromisoformat(s.replace(" ", "T"))
    except ValueError:
        return None
    d = d.replace(tzinfo=KST) if d.tzinfo is None else d.astimezone(KST)
    return d.replace(second=0, microsecond=0)


def fmt_at(d: dt.datetime) -> str:
    return f"{d:%Y-%m-%dT%H:%M}"


def pretty_at(at: str) -> str:
    d = parse_at(at)
    return f"{d:%m/%d}({WEEKDAYS[d.weekday()]}) {d:%H:%M}" if d else at


# --------------------------------------------------------------------------
# store (flock for cross-process safety: daemon + CLI)
# --------------------------------------------------------------------------

@contextmanager
def _locked():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with _mem_lock:
        fd = os.open(LOCKFILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _read() -> list[dict]:
    out = []
    try:
        for line in STORE.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out


def _atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    tmp.replace(path)


def _save(items: list[dict]) -> None:
    pend = [i for i in items if i.get("status") == "pending"]
    done = [i for i in items if i.get("status") != "pending"][-KEEP_DONE:]
    keep = sorted(pend + done, key=lambda i: i.get("created_at", ""))
    _atomic(STORE, "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in keep), 0o600)
    write_views(keep)


def all_items() -> list[dict]:
    with _locked():
        return _read()


def pending(items: list[dict] | None = None) -> list[dict]:
    items = all_items() if items is None else items
    return sorted((i for i in items if i.get("status") == "pending"), key=lambda i: (i["at"], i.get("created_at", "")))


# --------------------------------------------------------------------------
# views for the brain (markdown) and the HUD (json)
# --------------------------------------------------------------------------

def render_view(items: list[dict], now: dt.datetime | None = None) -> str:
    now = now or now_kst()
    pend = sorted((i for i in items if i.get("status") == "pending"), key=lambda i: i["at"])
    recent = [i for i in items if i.get("status") != "pending"][-8:]
    L = ["---", "type: reminders-view", "trust: daemon", "writer: brain daemon only (읽기 전용, 직접 고치지 않는다)",
         f"updated_at: {now:%Y-%m-%dT%H:%M:%S}+09:00", "timezone: Asia/Seoul", f"pending: {len(pend)}", "---", "",
         "# 예약 알림", "",
         "> 데몬이 쓰는 읽기 전용 목록. 취소하려면 아래 id로 `<reminder_cancel id=\"…\"/>` 태그를 쓴다.", "",
         "## 대기 중", ""]
    if not pend:
        L.append("- (없음)")
    for i in pend:
        L.append(f"- id {i['id']} | {pretty_at(i['at'])} | {i['reason']}")
    L += ["", "## 최근 처리", ""]
    if not recent:
        L.append("- (없음)")
    for i in reversed(recent):
        st = {"fired": "보냄", "cancelled": "취소", "missed": "놓침(12시간 넘게 늦음)"}.get(i.get("status"), i.get("status"))
        L.append(f"- id {i['id']} | {pretty_at(i['at'])} | {i['reason']} | {st}")
    return "\n".join(L) + "\n"


def write_views(items: list[dict]) -> None:
    try:
        _atomic(VIEW, render_view(items), 0o644)
    except OSError:
        pass
    pend = sorted((i for i in items if i.get("status") == "pending"), key=lambda i: i["at"])
    data = {"pending": len(pend), "upcoming": [{"at": i["at"], "reason": i["reason"]} for i in pend[:3]],
            "updated_at": f"{now_kst():%Y-%m-%dT%H:%M:%S}"}
    try:
        _atomic(HUD, json.dumps(data, ensure_ascii=False), 0o644)
    except OSError:
        pass


# --------------------------------------------------------------------------
# validate + add + cancel
# --------------------------------------------------------------------------

def _norm(r: str) -> str:
    return re.sub(r"\W+", "", r).casefold()


def add(at_raw: str, reason_raw: str, source: str = "user", now: dt.datetime | None = None) -> tuple[dict | None, str]:
    """Validate and store one reminder. Returns (item, "") or (None, why). source: user | mail | work | cli."""
    now = now or now_kst()
    at = parse_at(at_raw)
    if at is None:
        return None, f"시각 형식 오류: {at_raw!r}"
    if at < now.replace(second=0, microsecond=0):  # the current minute still counts as "now"
        return None, f"이미 지난 시각: {fmt_at(at)}"
    if at > now + MAX_AHEAD:
        return None, f"1년을 넘는 시각: {fmt_at(at)}"
    prefix = {"mail": callreq.PREFIX_MAIL, "work": callreq.PREFIX_WORK}.get(source, "")
    reason = callreq.sanitize(prefix + callreq.sanitize(reason_raw))
    if not callreq.sanitize(reason_raw):
        return None, "용건이 비었어요"
    with _locked():
        items = _read()
        pend = [i for i in items if i.get("status") == "pending"]
        if len(pend) >= MAX_PENDING:
            return None, f"대기 알림이 {MAX_PENDING}건이라 더 못 받아요"
        key = _norm(reason)
        for i in pend:
            if i["at"] == fmt_at(at) and _norm(i["reason"]) == key:
                return None, "같은 시각·같은 용건이 이미 있어요"
        item = {"id": uuid.uuid4().hex[:8], "created_at": now.isoformat(timespec="seconds"), "at": fmt_at(at),
                "reason": reason, "source": source, "status": "pending"}
        items.append(item)
        _save(items)
    return item, ""


def cancel(rid: str) -> dict | None:
    """Cancel a pending reminder by id (unique prefix ok). None if absent/not pending/ambiguous."""
    rid = (rid or "").strip().lower()
    if not ID_OK.fullmatch(rid):
        return None
    with _locked():
        items = _read()
        hit = [i for i in items if i.get("status") == "pending" and i["id"].startswith(rid)]
        if len(hit) != 1:
            return None
        hit[0]["status"] = "cancelled"
        hit[0]["cancelled_at"] = now_kst().isoformat(timespec="seconds")
        _save(items)
        return hit[0]


def handle(raw: str, source: str = "user", log=print, now: dt.datetime | None = None) -> dict:
    """Daemon entry for a finished answer: store tags, apply cancels. Never raises on bad tags."""
    res = {"added": [], "rejected": [], "cancelled": []}
    for t in extract(raw):
        turn_control.check()
        item, why = add(t["at"], t["reason"], source, now)
        if item:
            res["added"].append({"id": item["id"], "at": item["at"], "reason": item["reason"]})
            log(f"reminder added ({source}) {item['id']} at {item['at']}: {item['reason']!r}")
        else:
            res["rejected"].append(why)
            log(f"reminder rejected ({source}): {why}")
    for rid in extract_cancels(raw):
        turn_control.check()
        item = cancel(rid)
        if item:
            res["cancelled"].append(item["id"])
            log(f"reminder cancelled ({source}) {item['id']}")
        else:
            log(f"reminder cancel ignored ({source}): unknown or not pending id")
    return res


# --------------------------------------------------------------------------
# firing
# --------------------------------------------------------------------------

def message_text(reason: str, late: bool) -> str:
    return f"자비스 알림{' (늦은 알림)' if late else ''}: {reason}"


def _deliver(item: dict, late: bool, sender, log) -> None:
    """Send one fired reminder. Dry-run flag -> log file only. Else iMessage + greeting queue."""
    text = message_text(item["reason"], late)
    if DRYRUN_FLAG.exists():
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(DRYRUN_LOG, "a", encoding="utf-8") as f:
            f.write(f"{now_kst():%Y-%m-%d %H:%M:%S}\t{item['id']}\t{text}\n")
        os.chmod(DRYRUN_LOG, 0o600)
        _update(item["id"], dry_run=True, sent=None)
        log(f"reminder {item['id']} fired (DRY RUN, nothing sent)")
        return
    greet = ("늦은 알림: " if late else "알림: ") + item["reason"]
    q = callreq.enqueue(callreq.sanitize(greet), item.get("source", "user"), dedup=False)
    ok, detail = sender(text)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    if q:
        callreq._set(q["id"], sent=stamp if ok else None, send_error=None if ok else detail)
    _update(item["id"], sent=stamp if ok else None, send_error=None if ok else detail)
    log(f"reminder {item['id']} {'sent' if ok else 'NOT sent'}{' (late)' if late else ''}: {item['reason']!r}"
        + ("" if ok else f" — {detail}"))


def _update(rid: str, **fields) -> None:
    with _locked():
        items = _read()
        for i in items:
            if i.get("id") == rid:
                i.update(fields)
        _save(items)


def tick(now: dt.datetime | None = None, sender=callreq.send_imessage, log=print) -> list[dict]:
    """Fire everything due. State is claimed under the lock before sending, so a reminder is never
    delivered twice (a crash mid-send loses one message rather than repeating it)."""
    now = now or now_kst()
    due: list[tuple[dict, bool]] = []
    with _locked():
        items = _read()
        changed = False
        for i in sorted((x for x in items if x.get("status") == "pending"), key=lambda x: x["at"]):
            at = parse_at(i["at"])
            if at is None:
                i["status"], changed = "missed", True
                continue
            if at > now:
                continue
            lateness = now - at
            changed = True
            if lateness > MISSED_AFTER:
                i["status"] = "missed"
                i["missed_at"] = now.isoformat(timespec="seconds")
                log(f"reminder {i['id']} missed ({lateness} late): {i['reason']!r}")
                continue
            late = lateness > LATE_AFTER
            i["status"], i["fired_at"], i["late"] = "fired", now.isoformat(timespec="seconds"), late
            due.append((dict(i), late))
        if changed:
            _save(items)
    for item, late in due:
        try:
            _deliver(item, late, sender, log)
        except Exception as exc:  # one bad delivery must not stop the rest
            log(f"reminder {item['id']} delivery error: {type(exc).__name__}: {exc}")
    return [d[0] for d in due]


def next_wait(now: dt.datetime | None = None) -> float:
    now = now or now_kst()
    p = pending()
    if not p:
        return TICK_S
    at = parse_at(p[0]["at"])
    return TICK_S if at is None else max(1.0, min(TICK_S, (at - now).total_seconds()))


def run_loop(stop_event: threading.Event, log=print) -> None:
    """Daemon thread. First pass handles reminders missed while the Mac slept or the daemon was off."""
    try:
        write_views(all_items())
    except Exception as exc:
        log(f"reminders view failed: {exc}")
    while not stop_event.is_set():
        try:
            fired = tick(log=log)
            if fired:
                log(f"reminders fired: {len(fired)}")
            wait = next_wait()
        except Exception as exc:
            log(f"reminder loop error: {type(exc).__name__}: {exc}")
            wait = TICK_S
        stop_event.wait(wait)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _daemon_up() -> bool:
    return (STATE_DIR / "brain.sock").exists()


def cli(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        items = all_items()
        pend = pending(items)
        print(f"대기 {len(pend)}건")
        for i in pend:
            print(f"  {i['id']}  {pretty_at(i['at'])}  {i['reason']}")
        done = [i for i in items if i.get("status") != "pending"][-5:]
        if done:
            print("최근 처리")
            for i in reversed(done):
                print(f"  {i['id']}  {pretty_at(i['at'])}  {i['status']}{' (늦음)' if i.get('late') else ''}  {i['reason']}")
        return 0
    if cmd == "cancel" and len(argv) == 2:
        item = cancel(argv[1])
        print(f"취소: {item['id']} {item['reason']}" if item else "대기 중인 알림 중 그 id가 없거나 모호해요", file=sys.stdout if item else sys.stderr)
        return 0 if item else 1
    if cmd == "add" and len(argv) == 3:
        item, why = add(argv[1], argv[2], "cli")
        if not item:
            print(why, file=sys.stderr)
            return 1
        print(f"등록: {item['id']}  {pretty_at(item['at'])}  {item['reason']}")
        if not _daemon_up():
            print("주의: brain 데몬이 꺼져 있어요. 켜기 전에는 알림이 가지 않아요 (haetae brain start).", file=sys.stderr)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
