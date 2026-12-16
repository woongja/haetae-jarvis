#!/usr/bin/env python3
"""자비스 iMessage approval watcher: approve/deny needs_confirm tasks from the user's iMessage reply.

Reads ~/Library/Messages/chat.db READ-ONLY (sqlite URI mode=ro) and looks only at messages in the
user's own conversation (handle or chat identifier = MY_PHONE_NUMBER or a listed variant). A
message counts only if its whole text, trimmed, is exactly

    승인 123456   or   거절 123456        (regex ^(승인|거절)\\s*([0-9]{6})$)

and it arrived after that task's request was sent. Matching and the decision are deterministic
(tasks.resolve_by_code): right code -> queued/denied; a wrong code costs one try on every waiting
task, the 5th wrong try denies it. The confirmation iMessage is sent by the brain daemon
(reply_pending in the task record), so this process needs no Automation permission and no
network. Message text is never logged, stored or passed to the brain; only rowids and results.

It runs as its own launchd agent (com.haetae.msgwatch) with its own Python binary, a copy at
~/.openjarvis/msgwatch/venv/bin/python3.12, so Full Disk Access is granted to exactly that file
and to nothing else (not the brain daemon, not the claude processes it spawns, not Homebrew python).

Usage:  msgwatch.py serve | once | doctor | install | uninstall | status
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import callreq  # noqa: E402
import tasks  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CHAT_DB = Path.home() / "Library" / "Messages" / "chat.db"
STATE_DIR = Path.home() / ".openjarvis" / "brain"
STATUS = STATE_DIR / "msgwatch.status.json"
STATE = STATE_DIR / "msgwatch.state.json"
LOG = STATE_DIR / "msgwatch.log"
MW_DIR = Path.home() / ".openjarvis" / "msgwatch"
VENV = MW_DIR / "venv"
LABEL = "com.haetae.msgwatch"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
UV_PYTHON_LINK = ROOT / "openjarvis" / ".venv" / "bin" / "python"

REPLY_RE = re.compile(r"^(승인|거절)\s*([0-9]{6})$")  # ASCII digits only (\d would take fullwidth)
APPLE_EPOCH = 978307200  # 2001-01-01 UTC
POLL_S = 3.0
DENIED_POLL_S = 30.0
KST = dt.timezone(dt.timedelta(hours=9))


def log(msg: str) -> None:
    print(f"{dt.datetime.now(KST):%Y-%m-%d %H:%M:%S} {msg}", file=sys.stderr, flush=True)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

_ZW = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\ufffc]")
ATTEMPT_RE = re.compile(r"^(승인|거절)\s*([0-9]{0,5}|[0-9]{7,})$")  # command word, code missing/malformed
DUP_WINDOW_S = 5.0  # a self-chat shows each message twice (is_from_me 1 and 0, ~1 s apart)


def normalize_reply(text: str | None) -> str:
    """Strip invisible characters (zero-width, bidi, U+FFFC), NBSP -> space, trim, drop one trailing
    period/exclamation mark (iOS keyboards add one). Everything else stays exact."""
    t = _ZW.sub("", text or "").replace("\u00a0", " ").strip()
    t = re.sub(r"[.!。]$", "", t).strip()
    return t


def parse_reply(text: str | None) -> tuple[bool, str] | None:
    """(allow, code) if the whole normalized text is exactly '승인|거절 NNNNNN', else None."""
    m = REPLY_RE.match(normalize_reply(text))
    if not m:
        return None
    return m.group(1) == "승인", m.group(2)


def handle_variants(number: str | None, extra: str = "") -> set[str]:
    """The user's own handles: E.164, without '+', Korean local form; plus MY_IMESSAGE_HANDLES."""
    out: set[str] = set()
    if number:
        out |= {number, number.lstrip("+")}
        if number.startswith("+") and number[1:3] == "82":
            out.add("0" + number[3:])
    for h in (extra or "").split(","):
        if h.strip():
            out.add(h.strip().lower() if "@" in h else h.strip())
    return out


def decode_attributed_body(blob: bytes | None) -> str | None:
    """Plain text from message.attributedBody (typedstream NSAttributedString), used when
    message.text is NULL on newer macOS. Reads the first NSString payload."""
    if not blob:
        return None
    i = blob.find(b"NSString")
    if i < 0:
        return None
    j = blob.find(b"+", i + 8)  # 0x2B: type tag before the length
    if j < 0 or j + 1 >= len(blob):
        return None
    n, k = blob[j + 1], j + 2
    if n == 0x81:
        n, k = int.from_bytes(blob[k:k + 2], "little"), k + 2
    elif n == 0x82:
        n, k = int.from_bytes(blob[k:k + 4], "little"), k + 4
    try:
        return blob[k:k + n].decode("utf-8")
    except UnicodeDecodeError:
        return None


def apple_to_unix(date) -> float:
    d = float(date or 0)
    if d > 1e12:  # nanoseconds since 2001 (macOS 10.13+)
        d /= 1e9
    return d + APPLE_EPOCH


def unix_to_apple_ns(ts: float) -> int:
    return int((ts - APPLE_EPOCH) * 1e9)


# --------------------------------------------------------------------------
# chat.db
# --------------------------------------------------------------------------

def connect(path: Path = None) -> sqlite3.Connection:
    """Read-only connection. Raises PermissionError when TCC (Full Disk Access) blocks it."""
    path = path or CHAT_DB
    with open(path, "rb"):  # EPERM here = no Full Disk Access (sqlite would only say "unable to open")
        pass
    return sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=2.0)


SQL = """
SELECT m.ROWID, m.date, m.is_from_me, m.text, m.attributedBody, h.id, c.chat_identifier,
       m.destination_caller_id
FROM message m
LEFT JOIN handle h ON h.ROWID = m.handle_id
LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
LEFT JOIN chat c ON c.ROWID = cmj.chat_id
WHERE m.ROWID > ?
ORDER BY m.ROWID
LIMIT 500
"""


def fetch(conn: sqlite3.Connection, after_rowid: int, variants: set[str]) -> list[dict]:
    """New messages, as {rowid, ts, text, from_me, mine}. A message joined to several chats yields
    several rows; it is the user's if ANY row qualifies (handle or chat identifier)."""
    by_id: dict[int, dict] = {}
    for rowid, date, from_me, text, body, hid, chat_id, dest in conn.execute(SQL, (after_rowid,)):
        hid_n = (hid or "").lower() if hid and "@" in hid else (hid or "")
        in_chat = (chat_id or "") in variants
        dest_n = re.sub(r"^(tel|mailto):", "", dest or "")
        dest_n = dest_n.lower() if "@" in dest_n else dest_n
        # is_from_me=1 counts only in a true self-chat (Mac signed in to the user's own Apple ID):
        # the local address is the user's own. With a separate 자비스 account the daemon's own
        # sends carry the 자비스 address and are never considered; replies arrive as is_from_me=0.
        ok = (in_chat and dest_n in variants) if from_me else (hid_n in variants or in_chat)
        m = by_id.get(rowid)
        if m is None:
            by_id[rowid] = {"rowid": rowid, "ts": apple_to_unix(date), "from_me": bool(from_me), "mine": ok,
                            "text": text if text is not None else decode_attributed_body(body)}
        else:
            m["mine"] = m["mine"] or ok
    return [by_id[k] for k in sorted(by_id)]


def start_rowid(conn: sqlite3.Connection, pending_only: bool = False) -> int | None:
    """First run: begin just before the oldest waiting request (or at the newest message).
    pending_only: None when no request is waiting (used for the one-time rescan)."""
    pend = [a for a in tasks.pending_items() if a.get("code")]
    if pend:
        since = min(r.get("created", time.time()) for r in pend) - 60
        row = conn.execute("SELECT MIN(ROWID) FROM message WHERE date >= ?",
                           (unix_to_apple_ns(since),)).fetchone()
        if row and row[0]:
            return int(row[0]) - 1
    if pending_only:
        return None
    row = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()
    return int(row[0] or 0)


def scan(conn: sqlite3.Connection, state: dict, variants: set[str], resolve=None, hint=None) -> list[dict]:
    """Process new messages once. Returns results (rowid, action) without any message text."""
    resolve = resolve or (lambda code, allow, ts: tasks.resolve_by_code(code, allow, ts, via="imessage",
                                                                        log=log))
    if "last_rowid" not in state:
        state["last_rowid"] = start_rowid(conn)
    hint = hint or (lambda ts: tasks.hint_reply(ts, log=log))
    now = time.time()
    seen = [x for x in state.get("seen", []) if len(x) == 3 and now - x[1] < 120]  # [hash, ts, from_me]
    results = []
    while True:
        batch = fetch(conn, state["last_rowid"], variants)
        if not batch:
            break
        for m in batch:
            state["last_rowid"] = max(state["last_rowid"], m["rowid"])
            if not m["mine"]:
                continue
            norm = normalize_reply(m["text"])
            p = parse_reply(norm)
            attempt = not p and ATTEMPT_RE.match(norm)
            if not p and not attempt:
                continue
            h = hashlib.sha256(norm.encode()).hexdigest()[:16]
            if any(x[0] == h and abs(x[1] - m["ts"]) <= DUP_WINDOW_S and x[2] != m["from_me"] for x in seen):
                continue  # the self-chat copy (other direction) of a message already handled
            seen.append([h, m["ts"], m["from_me"]])
            if attempt:  # "승인" without a valid code: tell the user once, no try counted
                hint(m["ts"])
                results.append({"rowid": m["rowid"], "hint": True})
                continue
            allow, code = p
            r = resolve(code, allow, m["ts"])
            results.append({"rowid": m["rowid"], "allow": allow, "matched": r.get("matched"),
                            "denied_by_tries": r.get("denied_by_tries", []),
                            **({"reason": r["reason"]} if r.get("reason") else {})})
        if len(batch) < 500:
            break
    state["seen"] = seen
    return results


# --------------------------------------------------------------------------
# Daemon
# --------------------------------------------------------------------------

def status_update(ok: bool, error: str = "", **kw) -> None:
    _write_json(STATUS, {"ok": ok, "error": error, "binary": sys.executable,
                         "checked_at": time.time(), "pid": os.getpid(), **kw})


def serve() -> int:
    variants = handle_variants(callreq.my_number(), os.environ.get("MY_IMESSAGE_HANDLES", ""))
    if not variants:
        status_update(False, "MY_PHONE_NUMBER missing or not E.164")
        log("MY_PHONE_NUMBER missing; watcher idle")
    try:
        os.chmod(LOG, 0o600)  # launchd creates it 0644
    except OSError:
        pass
    state = _read_json(STATE)
    conn = None
    last_err = None
    while True:
        if not variants:
            time.sleep(DENIED_POLL_S)
            continue
        try:
            if conn is None:
                conn = connect()
            if not state.get("rescan_v2_done"):  # once after the 2026-12-05 normalization fix
                back = start_rowid(conn, pending_only=True)
                if back is not None and back < state.get("last_rowid", back):
                    log(f"one-time rescan from rowid {back + 1} (waiting requests within 24 h)")
                    state["last_rowid"] = back
                state["rescan_v2_done"] = True
            res = scan(conn, state, variants)
            _write_json(STATE, state)
            for r in res:
                log(f"reply rowid={r['rowid']} " + ("hint (code missing)" if r.get("hint") else
                    f"allow={r['allow']} matched={r['matched']} denied_by_tries={r['denied_by_tries']}"))
            status_update(True, last_rowid=state.get("last_rowid"))
            if last_err:
                log("chat.db readable again")
                last_err = None
            time.sleep(POLL_S)
        except PermissionError:
            conn = None
            err = "no_full_disk_access"
            if last_err != err:
                log(f"chat.db not readable: Full Disk Access missing for {sys.executable}")
            last_err = err
            status_update(False, err)
            time.sleep(DENIED_POLL_S)
        except sqlite3.Error as exc:
            conn = None
            err = f"sqlite: {type(exc).__name__}: {exc}"[:200]
            if last_err != err:
                log(err)
            last_err = err
            status_update(False, err)
            time.sleep(DENIED_POLL_S)


# --------------------------------------------------------------------------
# Install / doctor
# --------------------------------------------------------------------------

def venv_python() -> Path:
    for name in ("python3.12", "python3", "python"):
        p = VENV / "bin" / name
        if p.exists() and not p.is_symlink():
            return p
    return VENV / "bin" / "python3"


def install() -> int:
    """Own Python copy (distinct file -> its own TCC entry) + launchd agent."""
    import plistlib
    src = Path(os.path.realpath(UV_PYTHON_LINK))
    if not src.exists():
        print(f"uv python not found at {UV_PYTHON_LINK}", file=sys.stderr)
        return 1
    if not VENV.exists():
        MW_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(MW_DIR, 0o700)
        r = subprocess.run([str(src), "-m", "venv", "--copies", "--without-pip", str(VENV)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"venv failed: {r.stderr.strip()}", file=sys.stderr)
            return 1
    py = venv_python()
    if py.is_symlink():
        print(f"{py} is a symlink; FDA would land on the shared interpreter. Aborting.", file=sys.stderr)
        return 1
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": [str(py), str(Path(__file__).resolve()), "serve"],
            "WorkingDirectory": str(ROOT / "brain"),
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
            "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG),
            "EnvironmentVariables": {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "PYTHONUTF8": "1"},
        }, f)
    dom = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{dom}/{LABEL}"], capture_output=True)
    r = subprocess.run(["launchctl", "bootstrap", dom, str(PLIST)], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"launchctl bootstrap failed: {r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"installed {LABEL}; binary for Full Disk Access: {py}")
    return 0


def uninstall() -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    if PLIST.exists():
        PLIST.unlink()
    print(f"removed {LABEL} (the Python copy in {VENV} is kept; delete it by hand if wanted)")
    return 0


FDA_HELP = """Full Disk Access (one time, by the user):
  1. 시스템 설정 > 개인정보 보호 및 보안 > 전체 디스크 접근 권한
  2. '+' 를 누르고, 파일 선택 창에서 Cmd+Shift+G 를 눌러 아래 경로를 붙여 넣고 '열기':
       {py}
  3. 목록에 생긴 python3.12 항목을 켠다.
  4. 터미널에서: haetae tasks msgwatch install   (권한을 준 다음에 켠다)
  5. 확인: haetae tasks doctor  (watcher: ok 가 나와야 함)
  Terminal이나 Homebrew python, 자비스 brain에는 권한을 주지 않는다(이 파일 하나만).
  권한 없이 켜 두면 이 프로세스는 Desktop 폴더(스크립트, .env)를 여는 순간 macOS 확인 창에서 멈춘다.
  전체 디스크 접근 권한에는 Desktop 접근도 포함된다."""


def doctor() -> int:
    st = _read_json(STATUS)
    py = venv_python()
    loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"],
                            capture_output=True).returncode == 0
    num = callreq.my_number()
    rows = [
        ("MY_PHONE_NUMBER", "set" if num else "MISSING (.env)"),
        ("chat.db", str(CHAT_DB) + (" (exists)" if CHAT_DB.exists() else " (not found)")),
        ("watcher binary", f"{py}" + ("" if py.exists() else " (not installed: haetae tasks msgwatch install)")),
        ("launchd agent", f"{LABEL} {'loaded' if loaded else 'NOT loaded'}"),
    ]
    if st:
        age = int(time.time() - st.get("checked_at", 0))
        rows.append(("watcher", ("ok" if st.get("ok") else f"FAIL: {st.get('error')}") + f" ({age}s ago, {st.get('binary')})"))
    elif loaded:
        rows.append(("watcher", "no status yet: probably stopped at a macOS privacy prompt "
                                "(Desktop / Full Disk Access) -> grant FDA, then reinstall"))
    else:
        rows.append(("watcher", "not running (grant Full Disk Access, then: haetae tasks msgwatch install)"))
    for k, v in rows:
        print(f"{k:16} {v}")
    good = bool(num and loaded and st.get("ok") and time.time() - st.get("checked_at", 0) < 120)
    if st.get("error") == "no_full_disk_access" or not st.get("ok"):
        print()
        print(FDA_HELP.format(py=py))
    return 0 if good else 1


def _mask(v) -> str:
    v = str(v or "")
    if not v:
        return "-"
    if "@" in v:
        return v.split("@")[0][:1] + "…@…"
    return (v[:3] + "…" + v[-2:]) if len(v) > 5 else "…"


_INVISIBLE = re.compile("[\u00a0\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\ufffc]")


def diag(since: float, out_path: Path) -> int:
    """Metadata only (never message text): rows at or after `since` from a fresh connection."""
    lines = [f"diag at {dt.datetime.now(KST):%H:%M:%S} since {dt.datetime.fromtimestamp(since, KST):%H:%M:%S}"
             f" binary={sys.executable}"]
    try:
        conn = connect()
    except PermissionError:
        lines.append("chat.db: PermissionError (no FDA in this context)")
        out_path.write_text("\n".join(lines) + "\n")
        return 1
    mx = conn.execute("SELECT MAX(ROWID) FROM message").fetchone()[0]
    lines.append(f"max_rowid={mx} watcher_state={_read_json(STATE)}")
    q = """SELECT m.ROWID, m.date, m.is_from_me, m.service, m.text IS NULL, m.attributedBody IS NOT NULL,
                  m.text, m.attributedBody, h.id, c.chat_identifier, c.service_name
           FROM message m LEFT JOIN handle h ON h.ROWID = m.handle_id
           LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
           LEFT JOIN chat c ON c.ROWID = cmj.chat_id
           WHERE m.date >= ? ORDER BY m.ROWID DESC LIMIT 20"""
    variants = handle_variants(callreq.my_number(), os.environ.get("MY_IMESSAGE_HANDLES", ""))
    for rowid, date, fm, svc, tnull, hasab, text, body, hid, chat, csvc in conn.execute(q, (unix_to_apple_ns(since),)):
        dec = decode_attributed_body(body) if hasab else None
        t = text if text is not None else dec
        lines.append(
            f"rowid={rowid} t={dt.datetime.fromtimestamp(apple_to_unix(date), KST):%H:%M:%S} from_me={fm} svc={svc}"
            f" handle={_mask(hid)} handle_in_variants={(hid or '') in variants} chat={_mask(chat)}"
            f" chat_in_variants={(chat or '') in variants} chat_svc={csvc} text_null={bool(tnull)} ab={bool(hasab)}"
            f" ab_decoded={dec is not None} match={parse_reply(t) is not None} len={len(t or '')}"
            f" edge_ws={bool(t) and t != t.strip()} invisible={bool(_INVISIBLE.search(t or ''))}"
            f" ends_period={bool(t) and t.rstrip().endswith('.')}"
            f" bare_command={(t or '').strip() in ('승인', '거절')} has_6_digits={bool(re.search(r'[0-9]{6}', t or ''))}")
    try:  # which local account sent/received (masked): self-chat if it is the user's own address
        q2 = """SELECT m.ROWID, m.is_from_me, m.account, m.destination_caller_id, c.account_login, c.last_addressed_handle
                FROM message m LEFT JOIN chat_message_join cmj ON cmj.message_id = m.ROWID
                LEFT JOIN chat c ON c.ROWID = cmj.chat_id WHERE m.date >= ? ORDER BY m.ROWID DESC LIMIT 20"""
        for rowid, fm, acct, dest, login, last in conn.execute(q2, (unix_to_apple_ns(since),)):
            def own(v):
                v = (v or "").split(":", 1)[-1]
                return v in variants
            lines.append(f"rowid={rowid} from_me={fm} account={_mask((acct or '').split(':', 1)[-1])}"
                         f" account_is_user={own(acct)} dest_caller={_mask(dest)} dest_is_user={own(dest)}"
                         f" chat_login={_mask((login or '').split(':', 1)[-1])} chat_login_is_user={own(login)}"
                         f" last_addressed_is_user={own(last)}"
                         f" account_is_user_email={(acct or '').split(':', 1)[-1].lower() == os.environ.get('MSGDIAG_USER_EMAIL', '').lower()}")
    except sqlite3.Error as exc:
        lines.append(f"account columns unavailable: {exc}")
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 0


def cli(argv: list[str]) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "serve":
        return serve()
    if cmd == "once":
        variants = handle_variants(callreq.my_number(), os.environ.get("MY_IMESSAGE_HANDLES", ""))
        try:
            conn = connect()
        except PermissionError:
            print("chat.db not readable from this process (no Full Disk Access here)")
            return 1
        state = _read_json(STATE)
        for r in scan(conn, state, variants):
            print(json.dumps(r, ensure_ascii=False))
        _write_json(STATE, state)
        return 0
    if cmd == "diag" and len(argv) > 1:
        return diag(float(argv[1]), STATE_DIR / "msgwatch.diag.txt")
    if cmd == "install":
        return install()
    if cmd == "uninstall":
        return uninstall()
    if cmd in ("doctor", "status"):
        return doctor()
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
