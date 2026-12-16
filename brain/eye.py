"""Daemon-side client for HaetaeEye (overlay-builder's helper app; "부를 때만 보기").

eye.sock speaks one JSON line per request:
  {"op": "front"}   -> {"ok": true, "app": "<frontmost app name>"}        (no TCC)
  {"op": "capture"} -> {"ok": true, "path": "<jpeg>"} | {"ok": false, "reason": "<code>"}
  {"op": "peek"}    -> same shape, own rate, no bubble flash (L1b T2 talking ring; live.py keeps frames in memory)
The daemon reads the JPEG, deletes it, and attaches it to one brain message as image data.
Screen intent is decided here, deterministically, from the user's own utterance only.
"""

from __future__ import annotations

import json
import os
import re
import socket
from pathlib import Path

EYE_SOCK = Path.home() / ".openjarvis" / "eye" / "eye.sock"   # protocol v1 (overlay-builder), 0600 in a 0700 dir
EYE_TMP = Path.home() / ".openjarvis" / "eye" / "tmp"
MAX_JPEG = 5 * 1024 * 1024

# the user's own words must name the screen AND ask to look (search/mail text never reaches this)
# an explicit screen noun is required ("이거/여기" alone never triggers a capture), plus a look/explain verb
SCREEN_NOUN = (r"(화면|스크린|모니터|이\s*창|지금\s*창|열린\s*창|이\s*페이지|지금\s*페이지|지금\s*보이는|"
               r"내가\s*보고\s*있는|띄워\s*놓은|띄워\s*둔|떠\s*있는)")
LOOK_VERB = r"(봐|보여|읽어|확인|뭐야|뭐지|뭔지|무슨|설명|알려|어때|찾아|요약|정리|해\s*놔|해\s*둬|맡겨|하고\s*있어)"
SCREEN_INTENT = re.compile(SCREEN_NOUN + r".{0,20}?" + LOOK_VERB)

# daemon-owned lines per eye refusal code (eye's own "say" is not needed; codes are enough)
REFUSE = {
    "no_intent": "화면은 '화면 봐줘'처럼 말씀하실 때만 볼게요.",
    "down": "화면 보기 도우미가 꺼져 있어요.",
    "no_permission": "화면 기록 권한이 아직 없어요. 시스템 설정에서 HaetaeEye 화면 기록을 켜 주세요.",
    "locked": "화면이 잠겨 있어서 볼 수 없어요.",
    "screensaver": "화면 보호기가 켜져 있어서 볼 수 없어요.",
    "secure_input": "비밀번호 입력 중이라 화면을 보지 않았어요.",
    "blocked_app": "이 앱은 화면을 보지 않도록 되어 있어요.",
    "blocked_site": "이 사이트는 화면을 보지 않도록 되어 있어요.",
    "rate_limited": "방금 화면을 봤어요. 잠시 후 다시 말씀해 주세요.",
    "indicator_off": "화면을 봤다는 표시(버블)가 꺼져 있어서 보지 않을게요.",
    "capture_failed": "화면을 가져오지 못했어요.",
    "bad_request": "화면을 가져오지 못했어요.",
    "error": "화면을 가져오지 못했어요.",
}


# the screen noun as the TOPIC of a how-to/shopping ask, not "look at my screen"
SCREEN_TOPIC = re.compile(r"(스크린샷|(화면|스크린|모니터)\s*(공유|녹화|캡처|캡쳐|밝기|보호기|해상도|분할|크기|회전|잠금|"
                          r"추천|인치|가격|구매|사|고장|청소|연결|설정))|(방법|하는\s*법|어떻게\s*(해|하는)|추천|사야|살까)")


def has_intent(user_text: str) -> bool:
    t = user_text or ""
    return bool(SCREEN_INTENT.search(t)) and not SCREEN_TOPIC.search(t)


NOTIFY_NAME = b"com.haetae.eye.captured"   # eye posts it per capture; the daemon posts it when a RING frame is attached


def flash(post=None) -> bool:
    """Darwin notification the bubble turns into "자비스가 화면을 봤어요". eye itself posts it for every capture; a
    talking-ring frame (peek, no flash at shot time) gets it here when it is attached to a turn (review #8)."""
    try:
        if post is None:
            import ctypes
            post = ctypes.CDLL("/usr/lib/libSystem.B.dylib").notify_post
        return post(NOTIFY_NAME) == 0
    except Exception:
        return False


def _ask(req: dict, timeout: float, sock_path: Path | None = None) -> dict | None:
    p = str(sock_path or EYE_SOCK)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(p)
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while b"\n" not in buf and len(buf) < 65536:
                d = s.recv(4096)
                if not d:
                    break
                buf += d
        return json.loads(buf.decode("utf-8", "replace").splitlines()[0]) if buf else None
    except (OSError, ValueError, IndexError):
        return None


def front(timeout: float = 0.3, sock_path: Path | None = None) -> str:
    """Frontmost app name, or '' if the helper is down (the turn simply omits it)."""
    r = _ask({"op": "front"}, timeout, sock_path)
    if not r or not r.get("ok"):
        return ""
    return re.sub(r"[\x00-\x1f\[\]<>]", "", str(r.get("app") or ""))[:40].strip()


def _meta(r: dict) -> dict:
    """App name + title from an eye reply, control chars and brackets removed, bounded (daemon-side RAM only)."""
    clean = lambda v, n: re.sub(r"[\x00-\x1f\x7f\[\]<>]", "", str(v or ""))[:n].strip()  # noqa: E731
    return {"app": clean(r.get("app"), 40), "title": clean(r.get("title"), 80)}


def capture(timeout: float = 6.0, sock_path: Path | None = None) -> tuple[bytes | None, str]:
    """-> (jpeg bytes, '') or (None, refusal code). The file is deleted after reading, always."""
    data, reason, _ = grab("capture", timeout, sock_path)
    return data, reason


def peek(timeout: float = 6.0, sock_path: Path | None = None) -> tuple[bytes | None, str, dict]:
    """One talking-ring frame: (jpeg bytes, '', {app, title}) or (None, code, {app}) (the app a blocked_*
    refusal names, so the ring can drop that app's frames). Same read-and-unlink path as capture."""
    return grab("peek", timeout, sock_path)


def grab(op: str, timeout: float = 6.0, sock_path: Path | None = None) -> tuple[bytes | None, str, dict]:
    r = _ask({"op": op}, timeout, sock_path)
    if r is None:
        return None, "down", {}
    meta = _meta(r)
    if not r.get("ok"):
        reason = str(r.get("reason") or "error")
        return None, (reason if reason in REFUSE else "error"), meta
    path = Path(str(r.get("path") or ""))
    try:
        import pathguard
        inside = pathguard.same(path.parent, EYE_TMP)   # only eye's own tmp dir (case/Unicode-insensitive)
        if not inside or not path.is_file() or path.is_symlink() or path.stat().st_size > MAX_JPEG:
            return None, "error", meta
        data = path.read_bytes()
    except OSError:
        return None, "error", meta
    finally:
        try:
            import pathguard
            if path.is_file() and not path.is_symlink() and pathguard.same(path.parent, EYE_TMP):
                os.unlink(path)
        except OSError:
            pass
    if not data.startswith(b"\xff\xd8"):
        return None, "error", meta
    return data, "", meta
