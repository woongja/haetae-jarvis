"""macOS Shortcuts bridge.

Only names in brain/config/shortcuts_allow.txt run ("<name> | low|confirm"), via the fixed argv
`/usr/bin/shortcuts run <name>` (no shell, timeout, output captured and capped). `shortcuts list` is shown
to the user for discovery, but listing a name never makes it runnable.
Risk "confirm" (and any run from a tainted turn) waits one turn for a bare "응", bound to name + hash.
TCC: `shortcuts list/run` itself prompts nothing for the caller; a shortcut whose actions need a
permission asks for it in the Shortcuts app the first time it runs (the user approves it there).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
import subprocess
import tempfile
import time
from pathlib import Path

import turn_control

BIN = "/usr/bin/shortcuts"
ALLOW_FILE = Path(__file__).resolve().parent / "config" / "shortcuts_allow.txt"
STATE_DIR = Path.home() / ".openjarvis" / "brain"
PENDING = STATE_DIR / "shortcut_pending.json"
TIMEOUT = 30
OUT_CAP = 300
CONFIRM_S = 120
AFFIRM = re.compile(r"^\s*(응|네|넵|예|어|그래|좋아|ㅇㅇ|오케이|ok|okay)\s*(해\s*줘|해\s*주세요|실행해|부탁해)?[\s.!~요]*$", re.I)
TAG = re.compile(r"<shortcut\b(?P<attrs>[^>]*?)/?>(?:\s*</shortcut\s*>)?", re.S)
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", (name or "")).strip().lower())


def load_allow(path: Path | None = None) -> dict[str, dict]:
    """normalized name -> {"name": exact name, "risk": low|confirm}."""
    out: dict[str, dict] = {}
    try:
        lines = (path or ALLOW_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.split("#", 1)[0].strip()
        if not line or "|" not in line:
            continue
        name, risk = (x.strip() for x in line.rsplit("|", 1))
        if name and risk in ("low", "confirm"):
            out[_norm(name)] = {"name": name, "risk": risk}
    return out


def find(spoken: str, allow: dict | None = None) -> dict | None:
    """Exact (space/case-insensitive) allowlisted name, optionally without a trailing '모드' word."""
    allow = load_allow() if allow is None else allow
    k = _norm(spoken)
    return allow.get(k) or allow.get(k + "모드") or allow.get(re.sub(r"모드$", "", k))


def _runner(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT, **kw)


def list_names(runner=None) -> list[str]:
    try:
        r = (runner or _runner)([BIN, "list"])
        return [l.strip() for l in (r.stdout or "").splitlines() if l.strip()][:200]
    except Exception:
        return []


def _exec(name: str, text_input: str | None, runner) -> tuple[bool, str]:
    argv = [BIN, "run", name]
    tmp = None
    try:
        if text_input:
            fd, tmp = tempfile.mkstemp(prefix="wv-sc-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text_input[:2000])
            argv += ["--input-path", tmp]
        r = runner(argv)
        nfd = unicodedata.normalize("NFD", name)
        if r.returncode != 0 and nfd != name:  # imported .shortcut files keep the NFD file name
            r = runner([BIN, "run", nfd] + argv[3:])
        out = re.sub(r"[\x00-\x1f]", " ", (r.stdout or "").strip())[:OUT_CAP]
        return r.returncode == 0, out
    except subprocess.TimeoutExpired:
        return False, "timeout"
    except Exception as exc:
        return False, type(exc).__name__
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _hash(name: str, text_input: str | None) -> str:
    return hashlib.sha256(f"{name}\0{text_input or ''}".encode()).hexdigest()[:16]


def run(name: str, tainted: bool = False, text_input: str | None = None, runner=None, log=print,
        now: float | None = None) -> dict:
    """-> {"ok", "say", "pending"?}. Unknown names never run."""
    now = time.time() if now is None else now
    hit = find(name)
    if not hit:
        return {"ok": False, "say": "그 단축어는 실행 목록에 없어요."}
    if hit["risk"] == "confirm" or tainted:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(PENDING, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"name": hit["name"], "input": text_input or "", "hash": _hash(hit["name"], text_input),
                       "until": now + CONFIRM_S}, f, ensure_ascii=False)
        log(f"shortcut pending confirm: {hit['name']!r}")
        return {"ok": False, "pending": True, "say": f"'{hit['name']}' 단축어를 실행할까요? 응이라고 하시면 할게요."}
    ok, out = _exec(hit["name"], text_input, runner or _runner)
    log(f"shortcut run {hit['name']!r} ok={ok}")
    return {"ok": ok, "say": f"'{hit['name']}' 실행했어요." if ok else f"'{hit['name']}' 실행에 실패했어요."}


def try_confirm(user_text: str, runner=None, log=print, now: float | None = None) -> dict | None:
    """A pending shortcut waits exactly one turn: a bare short yes runs that exact name+input; anything
    else drops it. None when nothing was pending."""
    now = time.time() if now is None else now
    try:
        p = json.loads(PENDING.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        PENDING.unlink()
    except OSError:
        pass
    if not AFFIRM.fullmatch(user_text or "") or now > float(p.get("until", 0)):
        return None   # dropped; the utterance goes on as a normal turn
    hit = find(p.get("name", ""))
    if not hit or _hash(hit["name"], p.get("input") or None) != p.get("hash"):
        return {"ok": False, "say": "단축어 목록이 바뀌어서 실행하지 않았어요."}
    ok, _ = _exec(hit["name"], p.get("input") or None, runner or _runner)
    log(f"shortcut confirmed run {hit['name']!r} ok={ok}")
    return {"ok": ok, "say": f"'{hit['name']}' 실행했어요." if ok else f"'{hit['name']}' 실행에 실패했어요."}


def strip_tags(text: str) -> str:
    return TAG.sub("", text or "")


def handle(raw: str, tainted: bool, runner=None, log=print) -> list[dict]:
    out = []
    for m in list(TAG.finditer(raw or ""))[:2]:
        turn_control.check()
        a = dict(ATTR.findall(m.group("attrs")))
        out.append(run(a.get("name", ""), tainted=tainted, runner=runner, log=log))
    return out
