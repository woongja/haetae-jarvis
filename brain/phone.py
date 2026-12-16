#!/usr/bin/env python3
"""자비스 phone: talk to the brain from the user's iPhone over FaceTime Audio.

Run inside the openjarvis venv with .env loaded (bin/haetae phone ... does both):
  phone.py doctor                 prerequisite checklist (prints no secrets)
  phone.py test-ax                read-only dump of the incoming-call banner area, the FaceTime
                                  windows and FaceTime's 비디오 menu (needs Accessibility)
  phone.py test-audio [--tts "문장"]  BlackHole loopback test (tone, optional TTS -> STT); no call
  phone.py watch [--dry-run]      incoming-call watcher (launchd runs this). --dry-run logs the
                                  decision but never presses anything
  phone.py call                   removed (refuses): 자비스 never places calls; see callreq.py
  phone.py request-test           the brain daemon sends ONE test 통화 요청 iMessage (user's OK first)
  phone.py install | uninstall | status  launchd agent com.haetae.phone (KeepAlive)
  phone.py probe                  short self-check (AX trust, AX read, input stream, loopback)
  phone.py probe-launchd          run `probe` once as a temporary launchd job (same TCC context
                                  as the watcher), print its output, remove the job

Design (see brain/PHONE_SETUP.md):
- Detection: native Accessibility polling (brain/axnative.py, ctypes AXUIElement, ~0.05 s per
  poll, hard time budget) of the NotificationCenter process, where macOS 26 shows both the
  incoming FaceTime banner (수락/거절) and the in-call HUD (소리 끔/종료, timer). Unified-log
  messages carry the caller as <private>, so logs are not used. phone_ax.js (osascript) is used
  only for FaceTime's 비디오 menu and for hiding FaceTime's window.
- Caller check: the banner's texts must contain MY_PHONE_NUMBER (digits compared in national
  form) or exactly one of MY_CALLER_LABEL (comma separated display names / Apple ID emails as
  the banner shows them). Everything else is ignored (never answered; not declined unless
  PHONE_DECLINE_OTHERS=1, so a relayed cellular call to the user's iPhone is never touched).
- Audio, without touching the Mac's global devices: FaceTime's own 비디오 menu has 마이크 and
  출력 sections (each "시스템 설정값 사용" + one item per device). Measured on macOS 26.6.2: the
  items are disabled while no call exists and FaceTime.app does not run on a banner-answered
  call, so: allowed banner -> start FaceTime hidden while it rings -> 수락 -> HUD 소리 끔 ->
  pick BlackHole 2ch (mic) + BlackHole 16ch (output) by name -> verify ✓ -> unmute.
  Unverified routing -> hang up. 자비스 never places calls; it
  sends 통화 요청 texts instead (callreq.py) and greets with pending requests on the next call.
  Before 자비스 hangs up it mutes and puts both back to 시스템 설정값 사용 (PHONE_RESTORE_ROUTING=0
  keeps BlackHole); after a remote hang-up the items are disabled, so nothing can be restored.
  자비스 speaks into BlackHole 2ch and listens on BlackHole 16ch (sounddevice, by exact name),
  at each device's native rate with software resampling.
- Turn taking is half-duplex: the input stream is opened only after the mouth is idle plus a
  short tail, so 자비스 never transcribes itself. No barge-in.
- Phone turns are ordinary user turns (brain_turn external=False); the brain sandbox is unchanged.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import io
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

STATE_DIR = Path.home() / ".openjarvis" / "brain"
LOG_PATH = STATE_DIR / "phone.log"
LOCK_PATH = STATE_DIR / "phone.lock"
AX_JS = HERE / "phone_ax.js"
LABEL = "com.haetae.phone"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
PY = "/opt/homebrew/bin/python3"
VENV_PY = ROOT / "openjarvis" / ".venv" / "bin" / "python"

OUT_DEVICE = os.environ.get("PHONE_OUT_DEVICE", "BlackHole 2ch")   # 자비스 voice -> FaceTime mic
IN_DEVICE = os.environ.get("PHONE_IN_DEVICE", "BlackHole 16ch")    # FaceTime output -> 자비스 ears
GREETING_DELAY_S = float(os.environ.get("PHONE_GREETING_DELAY_S", "1.5"))
IDLE_HANGUP_S = float(os.environ.get("PHONE_IDLE_HANGUP_S", "60"))
MAX_CALL_S = float(os.environ.get("PHONE_MAX_CALL_S", "1800"))
ECHO_TAIL_S = float(os.environ.get("PHONE_ECHO_TAIL_S", "0.4"))
VAD_RMS = float(os.environ["PHONE_VAD_RMS"]) if os.environ.get("PHONE_VAD_RMS") else None  # fixed override
VAD_MIN = float(os.environ.get("PHONE_VAD_MIN", "100"))      # adaptive: max(VAD_MIN, VAD_MULT x floor)
VAD_MULT = float(os.environ.get("PHONE_VAD_MULT", "8"))
SILENCE_S = float(os.environ.get("PHONE_SILENCE_S", os.environ.get("HAETAE_SILENCE_S", "1.0")))
RING_TIMEOUT_S = float(os.environ.get("PHONE_RING_TIMEOUT_S", "45"))
# FaceTime remembers its per-app mic/output choice (measured 2026-12-05 after call 2) and this
# FaceTime account is 자비스-only, so BlackHole stays selected between calls by default.
RESTORE_ROUTING = os.environ.get("PHONE_RESTORE_ROUTING", "0") == "1"
STT_RATE = 16000
STT_BACKEND = os.environ.get("PHONE_STT", os.environ.get("HAETAE_STT", "whispercpp"))  # | faster-whisper
PCM_RATE = 24000

GREETING_BASE = "네, 자비스입니다"
GREETING_IN = GREETING_BASE + ". 말씀하세요."
BYE_REPLY = "네, 끊을게요. 다음에 또 불러 주세요."
IDLE_BYE = "말씀이 없으셔서 통화를 끊을게요."
BRAIN_DOWN = "지금은 두뇌에 연결할 수 없어요. 잠시 뒤에 다시 걸어 주세요."

# UI labels, Korean first (system language), English fallback. Sources: ConversationKit,
# TelephonyUtilities, FaceTimeMac and FaceTimeTouchBarSupport .loctable files on macOS 26.6.2.
ACCEPT_WORDS = ("수락", "응답", "Accept", "Answer")
FORBIDDEN_ACCEPT = ("메시지", "Message", "Voicemail", "음성 사서함")  # Live Voicemail, decline+message
DECLINE_WORDS = ("거절", "Decline")
END_WORDS = ("통화 종료", "종료", "End Call", "End", "통화 연결 중단", "Hang Up", "나가기", "Leave")
AUDIO_WORDS = ("음성", "Audio", "오디오")
VIDEO_WORDS = ("영상", "Video", "비디오")
MENU_VIDEO = ("비디오", "Video")
SEC_MIC = ("마이크", "Microphone")
SEC_OUT = ("출력", "Output")
SEC_CAM = ("카메라", "Camera")
USE_SYSTEM = ("시스템 설정값 사용", "Use System Setting")
TIMER_RE = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
BYE_RE = re.compile(r"(끊어|끊자|끊을게|끊습니다|끊을께|잘\s*가|잘\s*있어|통화\s*끝|바이\s*바이|그만\s*끊)")
SIGNIN_HINT = re.compile(r"FaceTime에 로.?그.?인|Sign in to FaceTime|Sign In with your Apple")
WHISPER_JUNK = re.compile(r"^(시청해\s*주셔서\s*감사합니다|구독과\s*좋아요|MBC\s*뉴스)")


# ----------------------------------------------------------------------------------------
# small utilities
# ----------------------------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_NUM = re.compile(r"\+?\d[\d\s().-]{5,}\d")


def redact(text: str) -> str:
    """Mask phone numbers and emails in anything that goes to a log or the terminal."""
    text = _EMAIL.sub("<email>", str(text))

    def mask(m):
        d = re.sub(r"\D", "", m.group())
        return m.group() if len(d) < 8 else "<num…" + d[-2:] + ">"  # keep versions like 3.12.13
    return _NUM.sub(mask, text)


def log(msg: str) -> None:
    """stdout (launchd sends it to phone.log) and, outside launchd, phone.log as well, so a
    background or piped run never loses its record. A closed stdout never kills the caller."""
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + redact(msg)
    try:
        print(line, flush=True)
    except (BrokenPipeError, OSError):
        pass
    if os.environ.get("PHONE_LAUNCHD") != "1":
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def rotate_log(path: Path = LOG_PATH, limit: int = 5_000_000) -> None:
    try:
        if path.stat().st_size > limit:
            path.replace(path.with_suffix(".log.1"))
    except OSError:
        pass


def digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def national(d: str) -> str:
    """Convert Korean international digits to domestic form; other numbers stay as digits."""
    if d.startswith("82") and len(d) >= 10:
        rest = d[2:]
        return rest if rest.startswith("0") else "0" + rest
    return d


def same_number(a: str, b: str) -> bool:
    da, db = digits(a), digits(b)
    if len(da) < 9 or len(db) < 9:
        return False
    na, nb = national(da), national(db)
    if na == nb:
        return True
    return len(na) >= 10 and len(nb) >= 10 and na[-10:] == nb[-10:]


def valid_e164(s: str) -> bool:
    return bool(re.fullmatch(r"\+[1-9]\d{7,14}", (s or "").strip()))


def _norm_label(s: str) -> str:
    s = " ".join((s or "").split()).casefold()
    return s[:-1].rstrip() if s.endswith("님") else s


def caller_allowed(texts: list[str], my_number: str, labels: list[str]) -> bool:
    """True only if a banner text carries the user's number, or equals an allowed label."""
    wanted = {_norm_label(x) for x in labels if x.strip()}
    for t in texts:
        if not t:
            continue
        if my_number:
            for m in _NUM.finditer(t):
                if same_number(m.group(), my_number):
                    return True
        if wanted and _norm_label(t) in wanted:
            return True
    return False


def env_labels() -> list[str]:
    return [x.strip() for x in os.environ.get("MY_CALLER_LABEL", "").split(",") if x.strip()]


# ----------------------------------------------------------------------------------------
# Accessibility (osascript + phone_ax.js)
# ----------------------------------------------------------------------------------------

class AXError(RuntimeError):
    pass


def ax(*args: str, timeout: float = 20.0) -> dict:
    """Run one phone_ax.js command. The script goes in on stdin (no file read by osascript)."""
    try:
        r = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-", *args],
                           input=AX_JS.read_text(encoding="utf-8"), capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AXError("osascript timeout") from None
    line = (r.stdout.strip().splitlines() or [""])[-1]
    try:
        res = json.loads(line)
    except ValueError:
        raise AXError(f"osascript rc={r.returncode}: {redact(r.stderr.strip())[:300]}") from None
    if not res.get("ok"):
        raise AXError(f"{res.get('error')} (code {res.get('code')})")
    return res


def node_texts(nodes: list[dict]) -> list[str]:
    out = []
    for n in nodes:
        for k in ("n", "d", "t", "v"):
            v = (n.get(k) or "").strip()
            if v and v not in out:
                out.append(v)
    return out


def _label_hit(value: str, words) -> bool:
    v = (value or "").strip()
    return any(v == w or v.startswith(w + " ") for w in words)


def find_control(nodes: list[dict], words) -> tuple[list[int], str] | None:
    """A button whose name/description/title is one of `words`, or a custom AX action named so.
    Returns (path, action-name-to-perform or '')."""
    for n in nodes:
        if n.get("r") in ("AXButton", "AXMenuButton") and any(
                _label_hit(n.get(k, ""), words) for k in ("n", "d", "t")):
            return n["p"], ""
    for n in nodes:
        for a in n.get("a") or []:
            name, _, desc = a.partition("|")
            label = name[5:] if name.startswith("Name:") else ""
            if _label_hit(label, words) or (desc and _label_hit(desc, words)):
                return n["p"], (label or desc)
    return None


CONTAINER_TEXTS = {"Notification Center", "widgets-overlay-view", "AXNotificationListItems",
                   "FACETIME_NOTIFICATION", "알림 센터"}


def facetime_subtree(nodes: list[dict]) -> list[dict]:
    """Only the FaceTime notification group (desc FACETIME_NOTIFICATION) and its descendants, so
    another notification in the same stack (e.g. a Messages alert that shows the user's number,
    or macOS's "로그인 항목 백그라운드 활동") can never make a stranger's call look allowed.
    Falls back to all nodes when no such group exists (older layouts, tests)."""
    roots = [n["p"] for n in nodes if n.get("d") == "FACETIME_NOTIFICATION" or n.get("n") == "FACETIME_NOTIFICATION"]
    if not roots:
        return nodes
    for root in roots:  # the group that holds the 수락 control
        sub = [n for n in nodes if n["p"][:len(root)] == root]
        if find_control(sub, ACCEPT_WORDS):
            return sub
    return [n for n in nodes if n["p"][:len(roots[0])] == roots[0]]


def classify_banner(nodes: list[dict]) -> dict | None:
    """Incoming FaceTime call banner -> {kind, texts, accept, decline}; None if not a call."""
    nodes = facetime_subtree(nodes)
    texts = [t for t in node_texts(nodes) if t not in CONTAINER_TEXTS]
    if not any("FaceTime" in t for t in texts):
        return None
    acc, dec = find_control(nodes, ACCEPT_WORDS), find_control(nodes, DECLINE_WORDS)
    if not acc or not dec:
        return None
    # Call type from texts only, never from button labels: the in-call HUD has a button
    # "FaceTime 영상 통화" (switch to video) even on an audio call (measured 2026-12-05).
    joined = " ".join(node_texts([n for n in nodes if n.get("r") not in ("AXButton", "AXMenuButton")]))
    video = "영상 통화" in joined or "FaceTime Video" in joined
    audio = any(w in joined for w in AUDIO_WORDS)
    kind = "audio" if audio and not video else ("video" if video else "unknown")
    by_path = {tuple(n["p"]): n for n in nodes}
    an = by_path.get(tuple(acc[0]), {})
    label = acc[1] or an.get("d") or an.get("n") or ""
    if any(w in label for w in FORBIDDEN_ACCEPT):  # never 실시간 음성 메시지 / 메시지 보내기
        return None
    return {"kind": kind, "texts": texts, "accept": acc, "decline": dec,
            "accept_desc": {"label": label, "role": an.get("r"), "actions": an.get("a")}}


def call_state_from(snaps: dict) -> str:
    """'none' | 'ringing' | 'connected' from FaceTime + NotificationCenter snapshots.
    connected = an end-call control plus a running timer text; ringing = end control only."""
    nodes = []
    for s in snaps.values():
        nodes += s.get("nodes", [])
    end = find_control(nodes, END_WORDS)
    if not end:
        return "none"
    texts = node_texts(nodes)
    if any(t.endswith("종료됨") or t.endswith(" ended") for t in texts) and not any(TIMER_RE.search(t) for t in texts):
        return "none"
    return "connected" if any(TIMER_RE.search(t) for t in texts) else "ringing"


def snap(procs=("NotificationCenter", "FaceTime"), cap: int = 4000, budget_s: float = 3.0) -> dict:
    """Native AX snapshot (brain/axnative.py): ~1 ms per element, hard time budget per process.
    NotificationCenter: only the banner/dialog windows, never the desktop widgets."""
    import axnative
    out = {}
    for name in procs:
        try:
            out[name] = axnative.snapshot(name, budget_s=budget_s, max_nodes=cap,
                                          only_dialogs=(name == "NotificationCenter"))
        except axnative.AXUnavailable as exc:
            raise AXError(str(exc)) from None
    return out


def ax_press(proc_name: str, path: list[int], action: str = "") -> None:
    """Press by path with the native API; raises AXError if the element/action is gone."""
    import axnative
    try:
        ok = axnative.press(proc_name, path, action)
    except axnative.AXUnavailable as exc:
        raise AXError(str(exc)) from None
    if not ok:
        raise AXError(f"press failed: {proc_name} {path} {action or 'AXPress'}")


def ax_trusted() -> bool | None:
    """AXIsProcessTrusted() for this process (no prompt)."""
    try:
        lib = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except OSError:
        return None


# ----------------------------------------------------------------------------------------
# FaceTime per-app audio routing (비디오 menu)
# ----------------------------------------------------------------------------------------

def plan_menu_click(items: list[dict], sections, target_names) -> list[int] | None:
    """Find the menu path for `target_names` inside the section titled one of `sections`.
    Handles a submenu (마이크 ▸ devices) and a flat menu (header item, then its items)."""
    all_headers = SEC_MIC + SEC_OUT + SEC_CAM
    for it in items:
        if it.get("name") in sections and it.get("sub"):
            for s in it["sub"]:
                if s.get("name") in target_names:
                    return [it["i"], s["i"]]
            return None
    start = None
    for k, it in enumerate(items):
        if it.get("name") in sections:
            start = k
            break
    if start is None:
        return None
    for it in items[start + 1:]:
        name = it.get("name") or ""
        if name in all_headers:
            break
        if name in target_names:
            return [it["i"]]
    return None


def _menu_item(items: list[dict], path: list[int]) -> dict | None:
    it = next((x for x in items if x["i"] == path[0]), None)
    if it and len(path) > 1:
        it = next((x for x in it.get("sub") or [] if x["i"] == path[1]), None)
    return it


def menu_marked(items: list[dict], path: list[int]) -> bool:
    it = _menu_item(items, path)
    return bool(it and (it.get("mark") or "").strip())


def menu_enabled(items: list[dict], path: list[int]) -> bool:
    it = _menu_item(items, path)
    return bool(it and it.get("enabled"))


def facetime_running() -> bool:
    return subprocess.run(["pgrep", "-x", "FaceTime"], capture_output=True).returncode == 0


def hide_facetime() -> None:
    """Hide FaceTime's window (process keeps running) so it does not sit on the user's screen."""
    with contextlib.suppress(AXError):
        ax("hide", "FaceTime", timeout=10)


def ensure_facetime_running(wait_s: float = 8.0) -> float:
    """FaceTime.app must run for its 비디오 menu (routing). A banner-answered call does not start
    it (measured 2026-12-05), so the watcher calls this as soon as an allowed banner appears.
    Launches in the background, waits until System Events sees the menu, hides the window.
    Returns seconds spent (0 if it was already running)."""
    if facetime_running():
        return 0.0
    t0 = time.time()
    subprocess.run(["open", "-g", "-a", "FaceTime"], check=False)
    while time.time() - t0 < wait_s:
        try:
            if read_video_menu():
                break
        except AXError:
            pass
        time.sleep(0.3)
    hide_facetime()
    return round(time.time() - t0, 2)


def read_video_menu() -> list[dict]:
    """FaceTime 비디오 menu items. Native AX first (~0.06 s, measured), System Events fallback."""
    try:
        import axnative
        items = axnative.menu_items("FaceTime", MENU_VIDEO)
        if items:
            return items
    except Exception as exc:  # noqa: BLE001
        log(f"menu (native) read failed: {type(exc).__name__}: {exc}")
    return ax("menu", "FaceTime", ",".join(MENU_VIDEO), ",".join(SEC_MIC + SEC_OUT))["items"]


def click_video_menu(path: list[int], activate: bool = False, expect: str | None = None) -> None:
    """Press a 비디오-menu item: native AXPress (checks the title is still `expect`), System
    Events click as fallback. activate=True brings FaceTime forward first (last resort)."""
    if activate:
        with contextlib.suppress(AXError):
            ax("activate", "FaceTime")
        time.sleep(0.3)
    if len(path) == 1 and expect and not activate:
        try:
            import axnative
            if axnative.menu_press("FaceTime", MENU_VIDEO, path[0], expect):
                time.sleep(0.15)
                return
        except Exception as exc:  # noqa: BLE001
            log(f"menu (native) press failed: {type(exc).__name__}: {exc}")
    ax("menuclick", "FaceTime", ",".join(MENU_VIDEO), json.dumps(path))
    time.sleep(0.4)


def set_routing(phone: bool, dry_run: bool = False, wait_enabled_s: float = 8.0) -> bool:
    """phone=True: FaceTime mic = BlackHole 2ch, output = BlackHole 16ch; False: both back to
    시스템 설정값 사용. Measured on macOS 26.6.2: these 비디오-menu items are disabled while no
    call is active, so this runs once a call exists (ringing or connected) and waits up to
    `wait_enabled_s` for the items to enable. True when both check marks are verified."""
    ensure_facetime_running()
    wanted = [(SEC_MIC, (OUT_DEVICE,) if phone else USE_SYSTEM),
              (SEC_OUT, (IN_DEVICE,) if phone else USE_SYSTEM)]
    ok = True
    activated = False
    for sections, names in wanted:
        deadline = time.time() + wait_enabled_s
        clicked = 0
        while True:
            items = read_video_menu()
            path = plan_menu_click(items, sections, names)
            if path is None:
                log(f"route: '{names[0]}' not found under {sections[0]} in FaceTime 비디오 menu")
                ok = False
                break
            if menu_marked(items, path):
                break
            if dry_run:
                log(f"route (dry-run): would click {sections[0]} > {names[0]} (enabled={menu_enabled(items, path)})")
                break
            if menu_enabled(items, path) and clicked < 2:
                click_video_menu(path, activate=clicked == 1,  # 2nd try brings FaceTime forward
                                 expect=_menu_item(items, path)["name"])
                clicked += 1
                activated = activated or clicked == 2
                continue
            if time.time() > deadline:
                log(f"route: {sections[0]} > {names[0]} " + ("clicked but not checked" if clicked else
                                                            "stays disabled (no active call?)"))
                ok = False
                break
            time.sleep(0.3)
    if activated:
        hide_facetime()
    return ok


MUTE_NAMES = ("소리 끔", "Mute")
UNMUTE_NAMES = ("소리 켬", "Unmute")


def menu_muted(items: list[dict]) -> bool | None:
    it = next((x for x in items if x.get("name") in MUTE_NAMES + UNMUTE_NAMES), None)
    if not it:
        return None
    return (it["name"] in UNMUTE_NAMES) or bool((it.get("mark") or "").strip())


def set_mute(on: bool) -> bool:
    """Mute/unmute via FaceTime's 비디오 > 소리 끔 item and VERIFY by its check mark.
    (First live call 2026-12-05: the HUD 소리 끔 button exposes no state, so a HUD toggle left
    the call muted and the iPhone heard nothing. The HUD is no longer used for mute.)"""
    try:
        for attempt in range(3):
            items = read_video_menu()
            state = menu_muted(items)
            if state is None:
                log("mute: 소리 끔 item not found")
                return False
            if state == on:
                log(f"mute: {'muted' if on else 'unmuted'} (verified)")
                return True
            it = next(x for x in items if x.get("name") in MUTE_NAMES + UNMUTE_NAMES)
            if not it.get("enabled"):
                time.sleep(0.5)
                continue
            click_video_menu([it["i"]], activate=attempt == 2, expect=it["name"])
        log(f"mute: could not {'mute' if on else 'unmute'} (state not verified)")
        return False
    except AXError as exc:
        log(f"mute: {exc}")
        return False


# ----------------------------------------------------------------------------------------
# Audio: device selection, resampling, mouth, ears
# ----------------------------------------------------------------------------------------

class DeviceMissing(RuntimeError):
    pass


def find_device(devices, name: str, kind: str) -> int:
    """Exact-name match (never substring); kind 'input' or 'output'."""
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for i, d in enumerate(devices):
        if d.get("name") == name and d.get(key, 0) > 0:
            return i
    raise DeviceMissing(f"{kind} device '{name}' not found")


class LinearResampler:
    """Stateful linear resampler for streamed mono float32 blocks."""

    def __init__(self, src: float, dst: float):
        self.step = src / dst
        self.pos = 0.0
        self.prev = None

    def process(self, x):
        import numpy as np
        x = np.asarray(x, dtype=np.float32)
        if self.step == 1.0:
            return x
        buf = x if self.prev is None else np.concatenate(([self.prev], x))
        if len(buf) < 2:
            self.prev = buf[-1] if len(buf) else self.prev
            return np.zeros(0, dtype=np.float32)
        last = len(buf) - 1
        idx = np.arange(self.pos, last, self.step)
        y = np.interp(idx, np.arange(len(buf)), buf).astype(np.float32)
        self.pos = (idx[-1] + self.step - last) if len(idx) else self.pos - last
        self.prev = buf[-1]
        return y


def resample(x, src: float, dst: float):
    return LinearResampler(src, dst).process(x)


def normalize(x, target_peak: float = 0.6 * 32767, max_gain: float = 30.0):
    """Quiet FaceTime output (peak rms ~400 in call 2) -> louder for whisper; never clips."""
    import numpy as np
    x = np.asarray(x, dtype=np.float32)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    if peak <= 0:
        return x
    return x * min(max_gain, target_peak / peak)


def to_wav(pcm16: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm16)
    return buf.getvalue()


class ResampledOut:
    """Write 24 kHz mono int16 bytes to a device at its native rate (stereo duplicated)."""

    def __init__(self, device: int, rate: float, channels: int):
        import sounddevice as sd
        self.rs = LinearResampler(PCM_RATE, rate)
        self.channels = min(channels, 2)
        self.stream = sd.RawOutputStream(device=device, samplerate=rate, channels=self.channels,
                                         dtype="int16")
        self.stream.start()
        self.latency = self.stream.latency
        self.stream.write(bytes(int(rate * 0.3) * 2 * self.channels))  # 0.3 s pre-roll

    frames_written = 0

    def write(self, data: bytes) -> None:
        import numpy as np
        y = self.rs.process(np.frombuffer(data, dtype="<i2").astype(np.float32))
        self.frames_written += len(y)
        y = np.clip(np.round(y), -32768, 32767).astype("<i2")
        if self.channels == 2:
            y = np.repeat(y, 2)
        self.stream.write(y.tobytes())


def make_phone_mouth(session, console, tts_dir: Path | None, device: int | None, rate: float, channels: int):
    import voice

    class PhoneMouth(voice.StreamMouth):
        def _output(self):
            if self._out is None:
                self._out = ResampledOut(device, rate, channels)
            return self._out

    return PhoneMouth(session, console, tts_dir)


SPEC_QUIET_BLOCKS = int(float(os.environ.get("PHONE_SPEC_QUIET_S", "0.3")) / 0.05)


class Heard(bytes):
    """Utterance wav whose transcription already started (speculative). text() waits for it."""

    def __new__(cls, wav: bytes, job: dict):
        obj = super().__new__(cls, wav)
        obj.job = job
        return obj

    def text(self, timeout: float = 20.0) -> str | None:
        self.job["done"].wait(timeout)
        return self.job["text"]


class DeviceEars:
    """Half-duplex listener on the FaceTime output device. Opens the stream per utterance.
    Callback stream + queue with timeouts: a stalled device can never block the loop."""

    def __init__(self, device: int, rate: float, channels: int, vad_rms: float | None = VAD_RMS,
                 silence_s: float = SILENCE_S, window_s: float = 8.0, max_utt_s: float = 30.0):
        self.device, self.rate, self.channels = device, rate, min(channels, 2)
        self.vad_rms, self.silence_s, self.window_s, self.max_utt_s = vad_rms, silence_s, window_s, max_utt_s
        self.last_stats: dict = {}
        self.floor = None  # noise floor (rms) carried across listens
        self.transcribe = None  # set by build_audio: enables speculative decoding

    def threshold(self) -> float:
        """Fixed PHONE_VAD_RMS if set, else max(VAD_MIN, VAD_MULT x noise floor). Call 2:
        floor ~6, the user's speech peaked ~400 -> the old fixed 350 missed it."""
        if self.vad_rms is not None:
            return self.vad_rms
        return max(VAD_MIN, VAD_MULT * (self.floor or 0.0))

    def _update_floor(self, rms: float) -> None:
        if self.floor is None:
            self.floor = rms
        elif rms < self.floor:
            self.floor = 0.7 * self.floor + 0.3 * rms   # follow quiet quickly
        else:
            self.floor = min(self.floor * 1.002 + 0.01, rms)  # creep up slowly

    def listen(self, should_stop=lambda: False) -> bytes | None:
        import queue as q_
        import numpy as np
        import sounddevice as sd
        block = int(self.rate * 0.05)
        qu: q_.Queue = q_.Queue()
        frames, pre = [], []
        spec: dict = {}
        loud = speech = quiet_blocks = blocks = 0
        peak = 0.0
        t0 = last_check = time.time()
        result = None

        def cb(indata, n, t, status):
            qu.put(indata.copy())

        with sd.InputStream(device=self.device, samplerate=self.rate, channels=self.channels,
                            dtype="int16", blocksize=block, callback=cb):
            while True:
                now = time.time()
                if now - t0 > self.max_utt_s + self.window_s:
                    break
                try:
                    data = qu.get(timeout=1.0)
                except q_.Empty:
                    log("listen: no audio blocks from the input device for 1 s")
                    if should_stop() or now - t0 > self.window_s:
                        break
                    continue
                blocks += 1
                mono = data.astype(np.float32).mean(axis=1) if data.ndim == 2 else data.astype(np.float32)
                rms = float(np.sqrt(np.mean(mono ** 2))) if len(mono) else 0.0
                peak = max(peak, rms)
                thr = self.threshold()
                if not speech:
                    pre.append(mono)
                    pre = pre[-6:]  # 0.3 s pre-roll
                    loud = loud + 1 if rms > thr else 0
                    if loud < 1:
                        self._update_floor(rms)
                    if loud >= 3:  # 150 ms above threshold
                        speech = True
                        frames = list(pre)
                    elif now - t0 > self.window_s:
                        break
                else:
                    frames.append(mono)
                    was_quiet = quiet_blocks
                    quiet_blocks = quiet_blocks + 1 if rms <= 0.7 * thr else 0
                    if quiet_blocks == 0 and was_quiet and spec:
                        spec.clear()  # speech resumed: the speculative result is stale
                    if quiet_blocks == SPEC_QUIET_BLOCKS and self.transcribe and not spec:
                        spec["job"] = self._speculate(list(frames))
                    if quiet_blocks * 0.05 >= self.silence_s or now - t0 > self.max_utt_s:
                        result = frames
                        break
                if now - last_check > 1.0:
                    last_check = now
                    if should_stop():
                        break
        self.last_stats = {"blocks": blocks, "peak_rms": round(peak, 1), "speech": bool(speech),
                           "secs": round(time.time() - t0, 1), "threshold": round(self.threshold(), 1),
                           "floor": round(self.floor or 0.0, 1)}
        if result is None:
            log(f"listen: no speech {self.last_stats}")
            return None
        log(f"listen: speech {self.last_stats}")
        if spec.get("job"):
            return Heard(spec["job"]["wav"], spec["job"])
        return self._wav(result)

    def _wav(self, frames) -> bytes:
        import numpy as np
        audio = normalize(resample(np.concatenate(frames), self.rate, STT_RATE))
        return to_wav(np.clip(np.round(audio), -32768, 32767).astype("<i2").tobytes(), STT_RATE)

    def _speculate(self, frames) -> dict:
        """Start decoding what was said so far while the silence wait runs (whisper's cost is
        mostly fixed, ~2.4 s on this M1, so overlapping it with the 1 s wait saves ~0.7 s)."""
        job = {"wav": self._wav(frames), "done": threading.Event(), "text": None, "t0": time.time()}

        def run():
            try:
                job["text"] = self.transcribe(job["wav"])
            finally:
                job["done"].set()
        threading.Thread(target=run, daemon=True, name="stt-spec").start()
        return job


class FileEars:
    """Test double: returns recorded wav files in order, then 'no speech'."""

    def __init__(self, paths):
        self.items = [Path(p).read_bytes() for p in paths]

    def listen(self, should_stop=lambda: False):
        return self.items.pop(0) if self.items else None


# ----------------------------------------------------------------------------------------
# Calls
# ----------------------------------------------------------------------------------------

class FaceTimeCall:
    """Call state from Accessibility, polled by a background thread (an AX snapshot of the
    FaceTime window takes 0.3-3 s, which must never block the audio reader). A drop to 'none'
    after the call was seen active needs two polls in a row, so a UI redraw is not a hang-up."""

    def __init__(self, interval: float = 1.0):
        self._s = "none"
        self._none_polls = 0
        self.seen_active = False
        self._fresh = threading.Event()
        self._stop = threading.Event()
        self.interval = interval
        threading.Thread(target=self._run, daemon=True, name="call-state").start()

    def _poll(self) -> None:
        try:
            raw = call_state_from(snap(("FaceTime", "NotificationCenter"), 400))
        except AXError as exc:
            log(f"state: AX error {exc}")
            return
        if raw == "none":
            self._none_polls += 1
            if not self.seen_active or self._none_polls >= 2:
                self._s = "none"
        else:
            self._none_polls = 0
            self.seen_active = True
            self._s = raw
        self._fresh.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._poll()
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> str:
        self._fresh.wait(10)
        return self._s

    def active(self) -> bool:
        return self.state() != "none"

    def hangup(self) -> None:
        """Mute, put FaceTime's devices back to 시스템 설정값 사용 (only possible while the call
        exists), then press 통화 종료."""
        if RESTORE_ROUTING:
            set_mute(True)
            with contextlib.suppress(AXError):
                set_routing(False, wait_enabled_s=0)
        try:
            snaps = snap(("FaceTime", "NotificationCenter"), 400)
            for proc_name, s in snaps.items():
                c = find_control(s.get("nodes", []), END_WORDS)
                if c:
                    ax_press(proc_name, c[0], c[1])
                    log("hung up")
                    return
        except AXError as exc:
            log(f"hangup failed: {exc}")


class MockCall:
    """Test double: a list of states consumed one per active() call; last one repeats."""

    def __init__(self, states):
        self.states = list(states)
        self.hung_up = False

    def active(self) -> bool:
        s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return s != "none" and not self.hung_up

    def hangup(self) -> None:
        self.hung_up = True


def wait_until(pred, timeout: float, step: float = 0.5) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


@contextlib.contextmanager
def call_lock(block: bool = False):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    f = open(LOCK_PATH, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))
    except BlockingIOError:
        f.close()
        yield False
        return
    try:
        yield True
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


# ----------------------------------------------------------------------------------------
# Conversation loop
# ----------------------------------------------------------------------------------------

SPEAK_TIMEOUT_S = float(os.environ.get("PHONE_SPEAK_TIMEOUT_S", "90"))


def speak_wait(mouth, what: str, timeout: float = SPEAK_TIMEOUT_S) -> bool:
    """Wait for the mouth to finish; log how much audio actually went to the device.
    False (watchdog) if playback did not finish in time -> the caller hangs up cleanly."""
    t0 = time.time()
    mouth.wait(timeout)
    idle = getattr(mouth, "idle", None)
    done = idle.is_set() if idle is not None else True
    out = getattr(mouth, "_out", None)
    frames = getattr(out, "frames_written", None)
    rate = getattr(getattr(out, "stream", None), "samplerate", None)
    audio = f", {frames / rate:.1f} s audio written" if frames is not None and rate else ""
    log(f"{what} {'spoken' if done else 'NOT finished (watchdog)'} in {time.time() - t0:.1f} s{audio}"
        f", tts fallbacks={getattr(mouth, 'fallbacks', 0)}")
    return done


def is_bye(text: str) -> bool:
    return bool(BYE_RE.search(text or ""))


# --------------------------------------------------------------------------
# Task confirmation by voice (verified caller only; never forwarded to the brain)
# --------------------------------------------------------------------------

_NUM_WORDS = {"일": 1, "첫": 1, "한": 1, "이": 2, "두": 2, "삼": 3, "세": 3, "사": 4, "네": 4,
              "오": 5, "다섯": 5}
TASK_CMD_RE = re.compile(
    r"^(?P<n>[1-5]|다섯|일|이|삼|사|오|첫|한|두|세|네)\s*(번째|번)\s*(작업)?\s*(을|은|는|이)?\s*"
    r"(?P<act>승인|거절)\s*(해|해요|할게|할게요|할께|할께요|해줘|해 줘|해주세요|해 주세요|합니다|이요|요)?$")
TASK_DONE_OK = "{n}번 작업을 승인했어요. 곧 시작합니다."
TASK_DONE_DENY = "{n}번 작업을 거절했어요."
TASK_NO_SUCH = "그 번호의 확인 필요한 작업은 없어요."
TASK_STALE = "{n}번 작업은 이미 처리됐거나 만료됐어요."
TASK_ECHO_REFUSED = "이 통화에서는 음성 승인을 받을 수 없어요. 문자로 온 코드로 답장해 주세요."
_NUMERAL_SUBS = ((r"(다섯)(번째|번)", "5번"), (r"(하나|일|첫|한)(번째|번)", "1번"), (r"(둘|이|두)(번째|번)", "2번"),
                 (r"(셋|삼|세)(번째|번)", "3번"), (r"(넷|사|네)(번째|번)", "4번"), (r"(오)(번째|번)", "5번"),
                 (r"([1-5])번째", r"\1번"), (r"번(작업)?(을|를|은|는|이)?", "번"))
ECHO_CMD_RE = re.compile(r"[1-5]번.{0,4}(승인|거절)|(승인|거절).{0,4}[1-5]번")


def normalize_numerals(text: str) -> str:
    """Compact Korean text with spoken numerals as digits: '일번 작업을 승인' -> '1번승인'."""
    t = re.sub(r"[^0-9가-힣]", "", text or "")
    for pat, rep_ in _NUMERAL_SUBS:
        t = re.sub(pat, rep_, t)
    return t


def speech_has_command(text: str) -> bool:
    """True if spoken text contains a 승인/거절 phrase next to a task number (search, not match)."""
    return bool(ECHO_CMD_RE.search(normalize_numerals(text)))


def parse_task_command(text: str) -> tuple[int, bool] | None:
    """'1번 승인', '일번 승인해', '첫번째 작업 승인할게', '2번 거절' -> (n, allow). Whole utterance
    must be the command (STT punctuation and spaces tolerated); anything else -> None."""
    t = re.sub(r"[.,!?~…\"']", " ", text or "")
    t = " ".join(t.split())
    m = TASK_CMD_RE.match(t)
    if not m:
        return None
    raw = m.group("n")
    n = int(raw) if raw.isdigit() else _NUM_WORDS[raw]
    return n, m.group("act") == "승인"


def _compact(text: str) -> str:
    return re.sub(r"[^0-9가-힣]", "", text or "")


def confirm_greeting(greeting: str, items: list[dict]) -> str:
    """Add the waiting tasks by number. Titles are brain-written, so the words 승인/거절 are
    removed from them (an echo of the greeting must never sound like a command)."""
    if not items:
        return greeting
    head = greeting.rstrip()
    if head.endswith("말씀하세요."):
        head = head[: -len("말씀하세요.")].rstrip()
    parts = []
    for i, it in enumerate(items, 1):
        title = re.sub(r"(승인|거절)", "", it.get("title", "")).strip() or "제목 없음"
        handle = it["short_id"] + " " if it.get("short_id") else ""
        parts.append(f"확인 필요한 작업 {i}번: {handle}{title[:40]}.")
    return (head + " " + " ".join(parts)
            + " 전화로 가능한 항목은 번호와 승인을, 버리려면 번호와 거절을 말씀해 주세요. 다른 일도 말씀하세요.")


def handle_task_command(text: str, items: list[dict], brain_speech=(), approve=None) -> str | None:
    """Fixed TTS reply if `text` is a task command for the listed tasks, else None (-> brain).
    brain_speech: everything spoken to the caller during this call (greeting, brain replies). If
    any of it contains a numbered 승인/거절 phrase, voice approval is refused for the call: a
    speaker echo of that speech must never approve. The command is still not forwarded."""
    cmd = parse_task_command(text)
    if not cmd or not items:
        return None
    n, allow = cmd
    if isinstance(brain_speech, str):
        brain_speech = [brain_speech]
    if any(speech_has_command(sp) for sp in brain_speech if sp):
        log("task command refused: earlier speech in this call contained a numbered 승인/거절 phrase")
        return TASK_ECHO_REFUSED
    if not 1 <= n <= len(items):
        return TASK_NO_SUCH
    import tasks
    if approve is None:
        approve = lambda tid, ok: tasks.approve(tid, allow=ok, log=log, via="phone")  # noqa: E731
    ok, status = approve(items[n - 1]["id"], allow)
    log(f"task {items[n - 1]['id']} {'approve' if allow else 'deny'} by phone: ok={ok} {status}")
    if not ok:
        if status in (tasks.inbox.ALREADY, tasks.MAC_REVIEW, tasks.NO_REVIEW, tasks.TEXT_ONLY, tasks.RISK_ONLY, tasks.SECURITY_ONLY, tasks.WATCH_ONLY):
            return status
        return TASK_STALE.format(n=n)
    return (TASK_DONE_OK if allow else TASK_DONE_DENY).format(n=n)


def conversation(call, ears, mouth, transcribe, console, *, greeting: str,
                 brain_fn=None, idle_hangup_s: float = IDLE_HANGUP_S, max_call_s: float = MAX_CALL_S,
                 greeting_delay_s: float = GREETING_DELAY_S, echo_tail_s: float = ECHO_TAIL_S,
                 first_prompt: str | None = None, on_greeted=None,
                 confirm_tasks: list[dict] | None = None, approve=None) -> str:
    """Half-duplex loop. Returns why it ended: remote | bye | idle | max.
    on_greeted: called once the greeting has been spoken (marks call requests delivered).
    confirm_tasks: needs_confirm tasks listed in the greeting; "1번 승인" utterances are decided
    here (deterministic, verified caller) and never reach the brain."""
    if brain_fn is None:
        import functools
        import voice
        brain_fn = functools.partial(voice.brain_turn, channel="phone")  # phone turns: no trash confirms
    time.sleep(greeting_delay_s)  # the far end needs a moment after connect, or the start is cut
    start = idle_since = time.time()
    log(f"greeting: {greeting}")
    spoken = [greeting]  # everything said to the caller this call (echo guard for task commands)
    if first_prompt:
        res = brain_fn(first_prompt, mouth, console, external=True)
        if res is None:
            mouth.say(greeting)
        else:
            spoken.append((res or {}).get("text") or "")
    else:
        mouth.say(greeting)
    if not speak_wait(mouth, "greeting"):
        call.hangup()
        return "stuck"
    if isinstance(call, FaceTimeCall):
        audio_diag("after greeting")
    if on_greeted:
        on_greeted()
    while True:
        if not call.active():
            return "remote"
        if time.time() - start > max_call_s:
            mouth.say(BYE_REPLY)
            mouth.wait()
            call.hangup()
            return "max"
        time.sleep(echo_tail_s)
        wav = ears.listen(should_stop=lambda: not call.active())
        if wav is None:
            if not call.active():
                return "remote"
            if time.time() - idle_since > idle_hangup_s:
                mouth.say(IDLE_BYE)
                mouth.wait()
                call.hangup()
                return "idle"
            continue
        t_stt = time.time()
        if isinstance(wav, Heard):
            text = (wav.text() or "").strip()
            log(f"stt {time.time() - t_stt:.1f} s after end of speech (speculative, decode "
                f"{time.time() - wav.job['t0']:.1f} s): {text!r}")
        else:
            text = (transcribe(wav) or "").strip()
            log(f"stt {time.time() - t_stt:.1f} s: {text!r}")
        if not text or WHISPER_JUNK.match(text):
            continue
        idle_since = time.time()
        log(f"user: {text}")
        if confirm_tasks:
            reply = handle_task_command(text, confirm_tasks, spoken, approve=approve)
            if reply is not None:
                mouth.say(reply)
                if not speak_wait(mouth, "task confirmation"):
                    call.hangup()
                    return "stuck"
                idle_since = time.time()
                continue
        if is_bye(text):
            mouth.say(BYE_REPLY)
            mouth.wait()
            call.hangup()
            return "bye"
        t_b = time.time()
        try:
            res = brain_fn(text, mouth, console, external=False)
        except OSError:
            res = None
        log(f"brain turn {'ok' if res else 'failed'} {time.time() - t_b:.1f} s")
        spoken.append((res or {}).get("text") or "")
        if res is None:
            mouth.say(BRAIN_DOWN)
        if not speak_wait(mouth, "reply"):
            call.hangup()
            return "stuck"
        idle_since = time.time()


class _LogConsole:
    """rich-Console stand-in for headless runs: buffers printed text into log lines."""

    def __init__(self):
        self.buf = ""

    def print(self, *parts, end="\n", **_):
        self.buf += " ".join(str(p) for p in parts) + end
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = re.sub(r"\[/?[a-z ]+\]", "", line).strip()
            if line:
                log(line)


def build_audio(tts_dir: Path | None = None):
    """-> (session, mouth, ears|None, transcribe). Raises DeviceMissing without BlackHole."""
    import sounddevice as sd
    from openjarvis.cli._voice_chat import VoiceSession
    session = VoiceSession()
    console = _LogConsole()
    devs = sd.query_devices()
    if tts_dir is None:
        oi = find_device(devs, OUT_DEVICE, "output")
        ii = find_device(devs, IN_DEVICE, "input")
        mouth = make_phone_mouth(session, console, None, oi, devs[oi]["default_samplerate"],
                                 devs[oi]["max_output_channels"])
        ears = DeviceEars(ii, devs[ii]["default_samplerate"], devs[ii]["max_input_channels"])
    else:
        mouth = make_phone_mouth(session, console, tts_dir, None, PCM_RATE, 1)
        ears = None
    import haetae_env
    lang = session.get_stt_language() or haetae_env.stt_language()
    lock = threading.Lock()  # one decode at a time (a stale speculative decode may still run)
    fw = {"stt": None, "model": None}

    def load_faster_whisper():
        if fw["stt"] is None:
            fw["stt"] = session.get_stt_backend()
            fw["model"] = getattr(fw["stt"], "_ensure_model", lambda: None)()
        return fw["stt"], fw["model"]

    use_cpp = STT_BACKEND == "whispercpp"
    if use_cpp:
        import whisper_client
        if not whisper_client.available():
            log("STT: whisper.cpp server not reachable -> faster-whisper (haetae phone stt install)")
            load_faster_whisper()
    else:
        load_faster_whisper()

    def transcribe(wav: bytes) -> str:
        if use_cpp:
            try:
                import whisper_client
                return whisper_client.transcribe(wav, language=lang)
            except Exception as exc:  # noqa: BLE001 - fall back, never lose the turn
                log(f"STT: whisper.cpp failed ({exc}) -> faster-whisper")
        return transcribe_fw(wav)

    def transcribe_fw(wav: bytes) -> str:
        """Fallback: greedy decode on the faster-whisper model (loaded only when needed).
        Measured (small int8, M1 under load): OpenJarvis default 2.7-3.7 s -> tuned 2.35-2.45 s."""
        stt, model = load_faster_whisper()
        try:
            if model is None:
                return stt.transcribe(wav, format="wav", language=lang).text
            import numpy as np
            with wave.open(io.BytesIO(wav)) as w:
                pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
            with lock:
                segs, _ = model.transcribe(pcm, language=lang, beam_size=1, best_of=1, temperature=0.0,
                                           without_timestamps=True, condition_on_previous_text=False,
                                           vad_filter=False)
                return "".join(x.text for x in segs).strip()
        except Exception as exc:
            log(f"STT error {type(exc).__name__}: {exc}")
            return ""

    t0 = time.time()
    transcribe(to_wav(bytes(STT_RATE * 2), STT_RATE))  # warm-up: first decode pays extra setup
    log(f"audio stack ready (STT={STT_BACKEND}, warm-up {time.time() - t0:.1f} s)")
    if ears is not None:
        ears.transcribe = transcribe
    return session, console, mouth, ears, transcribe


# ----------------------------------------------------------------------------------------
# Commands: watch / call
# ----------------------------------------------------------------------------------------

_AUDIO = None
_AUDIO_LOCK = threading.Lock()


def audio_stack():
    """Built once per process (whisper model load + warm-up, BlackHole streams) and reused.
    The watcher builds it in the background at start, so a call never waits for it."""
    global _AUDIO
    with _AUDIO_LOCK:
        if _AUDIO is None:
            _AUDIO = build_audio()
        return _AUDIO


def prewarm_audio() -> None:
    def run():
        try:
            audio_stack()
        except Exception as exc:  # noqa: BLE001 - retried on the first call
            log(f"audio prewarm failed: {type(exc).__name__}: {exc}")
    threading.Thread(target=run, daemon=True, name="audio-prewarm").start()


def audio_diag(tag: str) -> None:
    try:
        import coreaudio_diag
        log(f"audio [{tag}]: {coreaudio_diag.summary()}")
    except Exception as exc:  # noqa: BLE001
        log(f"audio [{tag}]: n/a {type(exc).__name__}")


def route_call(call) -> bool:
    """Make sure FaceTime's mic = BlackHole 2ch and output = BlackHole 16ch. FaceTime remembers
    the choice, so usually this is a verify only (fast path, no clicks). No mute dance: native
    clicks take well under a second (call 2's mute/unmute via System Events cost 16 s)."""
    audio_diag("before routing")
    if not set_routing(True, wait_enabled_s=5.0):
        return False
    if menu_muted(read_video_menu()):  # left muted by an earlier version or by hand
        if not set_mute(False):
            log("routing ok but call is muted and unmute not verified -> treating as failure")
            return False
    audio_diag("after routing")
    return True


def keep_facetime() -> None:
    """FaceTime.app stays running, hidden (call 3: it had quit, and the call waited 6.6 s for
    its launch). Relaunched hidden in the background if it quits; never brought to the front."""
    if not facetime_running():
        log(f"FaceTime not running -> launching hidden ({ensure_facetime_running()} s)")


def ensure_persistent_routing() -> None:
    """Outside calls: pre-select BlackHole in FaceTime's 비디오 menu if FaceTime runs and the
    items are enabled, so a call starts routed. Never launches or activates FaceTime."""
    if not facetime_running():
        return
    try:
        items = read_video_menu()
        mic = plan_menu_click(items, SEC_MIC, (OUT_DEVICE,))
        out = plan_menu_click(items, SEC_OUT, (IN_DEVICE,))
        state = {"mic": bool(mic and menu_marked(items, mic)), "out": bool(out and menu_marked(items, out))}
        log(f"routing at start: {state}")
        for path, ok in ((mic, state["mic"]), (out, state["out"])):
            if path and not ok and menu_enabled(items, path):
                click_video_menu(path, expect=_menu_item(items, path)["name"])
        if not all(state.values()):
            items = read_video_menu()
            log(f"routing at start after select: mic={bool(mic and menu_marked(items, mic))} "
                f"out={bool(out and menu_marked(items, out))}")
    except AXError as exc:
        log(f"routing at start: {exc}")


def fresh_banner() -> tuple[str, dict] | None:
    """Re-read right before acting; never press a path from an old event. Looks in
    NotificationCenter and, since FaceTime.app was just launched, in FaceTime too."""
    for name, s_ in snap(("NotificationCenter", "FaceTime"), budget_s=2.0).items():
        info = classify_banner(s_["nodes"])
        if info:
            return name, info
    return None


def handle_banner(proc_name: str, info: dict, dry_run: bool) -> str:
    """-> 'ignored' | 'declined' | 'video' | 'dry-run' | 'busy' | 'gone' | 'answered'."""
    my_number = os.environ.get("MY_PHONE_NUMBER", "").strip()
    allowed = caller_allowed(info["texts"], my_number, env_labels())
    log(f"incoming FaceTime ({info['kind']}), caller allowed={allowed}, texts={info['texts'][:6]}")
    if not allowed:
        if os.environ.get("PHONE_DECLINE_OTHERS") == "1" and not dry_run:
            ax_press(proc_name, info["decline"][0], info["decline"][1])
            log("declined (not the user)")
            return "declined"
        log("ignored (not the user)")
        return "ignored"
    if info["kind"] == "video":
        log("ignored: video call (voice only). Call 자비스 with FaceTime 음성 통화.")
        return "video"
    if dry_run:
        log(f"dry-run: would press 수락 {info['accept']}, mute, route to BlackHole, unmute, converse")
        return "dry-run"
    with call_lock() as got:
        if not got:
            log("busy: another phone session holds the lock")
            return "busy"
        t_banner = time.time()
        ft = {"s": None}
        ft_thread = threading.Thread(target=lambda: ft.update(s=ensure_facetime_running()), daemon=True)
        ft_thread.start()  # only needed if FaceTime quit; the routing itself is remembered
        found = fresh_banner()  # answer first; audio stack and FaceTime catch up in parallel
        if found:
            proc_name, info = found
        if not found or info["kind"] == "video" or not caller_allowed(info["texts"], my_number, env_labels()):
            log("banner gone or changed before 수락; not answering")
            return "gone"
        try:
            ax_press(proc_name, info["accept"][0], info["accept"][1])
        except AXError as exc:
            log(f"수락 not pressed: {exc}")
            return "gone"
        log(f"answered ({time.time() - t_banner:.1f} s after the banner) via {info['accept']} "
            f"{info.get('accept_desc')}")
        call = FaceTimeCall()
        try:
            t_wait = time.time()
            _, console, mouth, ears, transcribe = audio_stack()  # normally prewarmed: instant
            ft_thread.join(10)
            log(f"audio stack + FaceTime ready {time.time() - t_wait:.1f} s after 수락 "
                f"(FaceTime launch {ft['s']} s)")
            if not wait_until(call.active, 10):
                log("WARNING: call not detected as active after 수락 (in-call AX layout unknown?) "
                    "-> hanging up so the Mac's own mic/speaker are not left on a call")
                call.hangup()
                return "answered"
            t_route = time.time()
            ok = route_call(call)
            log(f"routing {'ok' if ok else 'FAILED'} in {time.time() - t_route:.1f} s")
            if not ok:
                log("routing to BlackHole not verified -> hanging up (safety)")
                call.hangup()
                return "answered"
            import callreq
            pend = callreq.pending()
            greeting = callreq.greeting_for(pend, GREETING_BASE) if pend else GREETING_IN
            if pend:
                log(f"greeting with {len(pend)} pending call request(s)")
            try:  # caller verified above (caller_allowed twice): tasks waiting for the user
                import tasks
                confirm = tasks.pending_confirm()
            except Exception as exc:
                log(f"pending tasks unavailable: {type(exc).__name__}: {exc}")
                confirm = []
            if confirm:
                greeting = confirm_greeting(greeting, confirm)
                log(f"greeting with {len(confirm)} task(s) waiting for confirmation")
            why = conversation(call, ears, mouth, transcribe, console, greeting=greeting,
                               on_greeted=lambda: callreq.mark_delivered([i["id"] for i in pend]),
                               confirm_tasks=confirm)
            log(f"call ended: {why}")
            return "answered"
        finally:
            call.stop()
            hide_facetime()


STALE_EVENT_S = 5.0
REPEAT_S = 90.0


def process_event(ev: dict, handled: dict, now: float, dry_run: bool, handler=handle_banner) -> str | None:
    """One watcher event -> handler result, or None if skipped. Events older than 5 s are
    dropped (a call blocks the reader, so the pipe can hold a backlog). The same ringing banner
    is handled once per 90 s, except after a call was answered: a callback is handled again."""
    if not ev.get("ok") or ev.get("ev") != "nc":
        return None
    if now - ev.get("ts", 0) / 1000.0 > STALE_EVENT_S:
        return None
    info = classify_banner(ev.get("snap", {}).get("nodes", []))
    if not info:
        return None
    sig = "|".join(info["texts"])
    if sig in handled and now - handled[sig] < REPEAT_S:
        return None
    handled[sig] = now
    try:
        res = handler("NotificationCenter", info, dry_run)
    except (AXError, DeviceMissing, OSError) as exc:
        log(f"call handling failed: {exc}")
        res = "error"
    if res in ("answered", "gone", "busy", "error"):
        handled.pop(sig, None)
    return res


def watch(dry_run: bool, interval: float = 0.8) -> int:
    """Poll NotificationCenter's banner window natively every 0.8 s (2 s budget per poll).
    Never exits on its own: every error is logged and the loop goes on."""
    import signal
    import traceback
    signal.signal(signal.SIGHUP, signal.SIG_IGN)   # survive a closed terminal / background shell
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)  # a closed stdout pipe must not kill it
    rotate_log()
    log(f"watcher start (dry_run={dry_run}, python={os.path.realpath(sys.executable)})")
    handled: dict[str, float] = {}
    last_sig = None
    first = True
    errors = 0
    last_keep = time.time()
    while True:
        try:
            s_ = snap(("NotificationCenter",), cap=400, budget_s=2.0)["NotificationCenter"]
            if first:
                first = False
                log(f"AX watcher running (NotificationCenter windows={s_['windows']}, "
                    f"{s_.get('elapsed')} s per poll)")
                prewarm_audio()
                keep_facetime()
                ensure_persistent_routing()
            sig = json.dumps([[n["r"], n["n"], n["d"], n["v"], len(n["a"])] for n in s_["nodes"]],
                             ensure_ascii=False)
            if sig != last_sig:
                last_sig = sig
                process_event({"ok": True, "ev": "nc", "ts": time.time() * 1000, "snap": s_},
                              handled, time.time(), dry_run)
            errors = 0
            if time.time() - last_keep > 60:
                last_keep = time.time()
                keep_facetime()
        except Exception as exc:  # noqa: BLE001 - the watcher must not die
            errors += 1
            if errors <= 3 or errors % 100 == 0:
                log(f"watcher error #{errors}: {type(exc).__name__}: {exc}")
                if errors == 1:
                    log(traceback.format_exc().strip().splitlines()[-1])
            last_sig = None
            time.sleep(min(10.0, interval * errors))
        time.sleep(interval)


def call_out(*_args, **_kwargs) -> int:
    """Removed 2026-12-05 by the user's decision: 자비스 never places calls. It sends a 통화 요청
    (iMessage to MY_PHONE_NUMBER, brain/callreq.py) and the user calls back."""
    print("자비스는 전화를 걸지 않습니다. 대신 brain이 <call_request>로 "
          "통화 요청 문자를 보내고, 사용자가 전화를 걸면 받습니다. 테스트: haetae phone request-test")
    return 2


def request_test() -> int:
    """Ask the brain daemon to send ONE fixed test iMessage to MY_PHONE_NUMBER (its own TCC
    context: Automation python3 -> Messages). Run only with the user's OK."""
    import brain
    try:
        for ev in brain.request({"op": "callreq_test"}, timeout=60):
            if ev.get("type") == "callreq_test":
                print(f"{'보냄' if ev['ok'] else '실패'}: {ev.get('detail', '')}")
                return 0 if ev["ok"] else 1
            if ev.get("type") == "error":
                print(f"brain 오류: {ev.get('error')} (데몬이 새 코드로 재시작됐는지 확인)")
                return 1
    except OSError as exc:
        print(f"brain 데몬에 연결할 수 없습니다: {exc}")
        return 3
    return 1


# ----------------------------------------------------------------------------------------
# doctor / test-ax / test-audio / probe
# ----------------------------------------------------------------------------------------

def facetime_accounts() -> int | None:
    try:
        with open(Path.home() / "Library/Preferences/com.apple.imservice.ids.FaceTime.plist", "rb") as f:
            return len(plistlib.load(f).get("ActiveAccounts", []))
    except (OSError, plistlib.InvalidFileException):
        return None


def focus_active() -> bool | None:
    """Best effort: a Focus menu-bar item (com.apple.menuextra.focusmode) appears in Control
    Center's extras while a Focus is on (default 'show when active'). None if unreadable."""
    try:
        import axnative
        pid = axnative.pid_of("ControlCenter")
        if pid is None or not axnative.trusted():
            return None
        own = axnative._Owner()
        app = axnative._app(pid, 1.0)
        try:
            ids = [axnative._text(own.attr(c, "AXIdentifier"))
                   for c in own.children(own.attr(app, "AXExtrasMenuBar") or 0)]
        finally:
            own.release()
            axnative._CF.CFRelease(app)
        return any("focus" in i.lower() for i in ids)
    except Exception:
        return None


def doctor() -> int:
    ok_all = True

    def row(ok, name, detail=""):
        nonlocal ok_all
        mark = "OK " if ok else ("-- " if ok is None else "NO ")
        if ok is False:
            ok_all = False
        print(f"[{mark}] {name}" + (f": {detail}" if detail else ""))

    print(f"python: {os.path.realpath(sys.executable)}")
    print("  (launchd runs this interpreter; it is the binary that needs 손쉬운 사용 and 마이크)")
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        for name, kind in ((OUT_DEVICE, "output"), (IN_DEVICE, "input")):
            try:
                i = find_device(devs, name, kind)
                rate = devs[i]["default_samplerate"]
                try:
                    (sd.check_output_settings if kind == "output" else sd.check_input_settings)(
                        device=i, samplerate=rate, channels=1, dtype="int16")
                    row(True, f"{name} ({kind})", f"{rate:.0f} Hz")
                except Exception as exc:
                    row(False, f"{name} ({kind})", f"settings rejected: {exc}")
            except DeviceMissing:
                row(False, f"{name} ({kind})", "없음 (brew install --cask blackhole-2ch blackhole-16ch)")
        try:
            i = find_device(devs, IN_DEVICE, "input")
            with sd.InputStream(device=i, samplerate=devs[i]["default_samplerate"], channels=1, dtype="int16") as st:
                st.read(int(devs[i]["default_samplerate"] * 0.2))
            row(True, "마이크 권한(입력 스트림 열기)", "열림. 실제 신호는 test-audio로 확인")
        except DeviceMissing:
            row(None, "마이크 권한", "BlackHole 16ch가 없어 건너뜀")
        except Exception as exc:
            row(False, "마이크 권한(입력 스트림 열기)", str(exc)[:120])
    except ImportError:
        row(False, "sounddevice", "openjarvis venv에서 실행하세요 (haetae phone doctor)")

    num = os.environ.get("MY_PHONE_NUMBER", "").strip()
    row(bool(num), "MY_PHONE_NUMBER", "채워짐" if num else "비어 있음")
    if num:
        row(valid_e164(num), "MY_PHONE_NUMBER 형식", "E.164 맞음" if valid_e164(num) else "국가번호 포함 E.164 형식이 아님")
    row(bool(env_labels()) or None, "MY_CALLER_LABEL (선택)",
        f"{len(env_labels())}개" if env_labels() else "비어 있음. 배너에 이름이 뜨면 필요 (test-ax로 확인)")
    row(bool(os.environ.get("ELEVENLABS_API_KEY")), "ELEVENLABS_API_KEY", "채워짐" if os.environ.get("ELEVENLABS_API_KEY") else "비어 있음")
    trusted = ax_trusted()
    row(trusted, "손쉬운 사용(AXIsProcessTrusted, 이 프로세스)", "" if trusted else
        "터미널에서 실행하면 터미널 앱 기준, launchd에서는 위 python 기준")
    try:
        r = ax("probe", timeout=15)
        row(True, "System Events 접근(AX 읽기, 메뉴용)", f"알림 창 {r.get('notification_windows')}개")
    except AXError as exc:
        msg = str(exc)
        hint = "손쉬운 사용 권한 필요" if "-25211" in msg else ("자동화(System Events) 권한 필요" if "-1743" in msg else "")
        row(False, "System Events 접근(AX 읽기)", f"{hint} {msg[:120]}".strip())
    running = subprocess.run(["pgrep", "-x", "FaceTime"], capture_output=True).returncode == 0
    signin = None
    if running:
        try:
            texts = node_texts(snap(("FaceTime",), 200)["FaceTime"]["nodes"])
            signin = any(SIGNIN_HINT.search(t) for t in texts)
        except AXError:
            pass
    n = facetime_accounts()
    if signin:
        row(False, "FaceTime 로그인", "FaceTime에 로그인 창이 떠 있음 (로그인 안 됨)")
    elif running and signin is False:
        row(True, "FaceTime 로그인", "로그인 창 없음 (어느 Apple ID인지는 FaceTime > 설정에서 확인)")
    else:
        row(None, "FaceTime 로그인(추정)", f"IDS 활성 계정 {n}개. 확실히 보려면 FaceTime을 연 채로 다시 실행"
            if n is not None else "알 수 없음")
    if running:
        try:
            items = read_video_menu()
            mic = plan_menu_click(items, SEC_MIC, (OUT_DEVICE,))
            out = plan_menu_click(items, SEC_OUT, (IN_DEVICE,))
            row(bool(mic and out), "FaceTime 비디오 메뉴에 BlackHole", f"마이크 {bool(mic)}, 출력 {bool(out)}")
        except AXError as exc:
            row(None, "FaceTime 비디오 메뉴", f"읽지 못함: {str(exc)[:100]}")
    else:
        row(None, "FaceTime 비디오 메뉴", "FaceTime이 꺼져 있어 건너뜀")
    try:
        import whisper_client
        up = whisper_client.available()
        row(up if STT_BACKEND == "whispercpp" else None, f"STT ({STT_BACKEND})",
            "whisper.cpp 서버 응답 (unix socket)" if up else "whisper.cpp 서버 없음 -> faster-whisper로 대체 (phone stt install)")
    except Exception:
        row(None, "STT", "확인 불가")
    focus = focus_active()
    row(None if focus is None else (not focus), "집중 모드(방해금지)",
        "켜져 있음: 전화 배너가 늦거나 안 뜰 수 있음" if focus else ("꺼져 있음" if focus is False else "알 수 없음"))
    try:
        import brain
        row(brain.reachable(), "brain 데몬")
    except Exception:
        row(False, "brain 데몬")
    loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{LABEL}"], capture_output=True).returncode == 0
    row(None if not PLIST.exists() else loaded, "launchd com.haetae.phone",
        ("설치됨, " + ("실행 중" if loaded else "안 올라감")) if PLIST.exists() else "설치 안 됨 (설정 끝난 뒤 phone install)")
    return 0 if ok_all else 1


IN_CALL_HINT = re.compile(r"종료|통화 종료|음소거|소리 끔|소리 켬|End|Mute|Leave|나가기|스피커|오디오")


def test_ax() -> int:
    """Read-only, 5 s budget per process. Prints what the code would see, saves the full
    (redacted) tree to ~/.openjarvis/brain/phone-ax-<time>.json, presses nothing."""
    print(f"AXIsProcessTrusted: {ax_trusted()}")
    try:
        snaps = snap(("NotificationCenter", "FaceTime"), cap=4000, budget_s=5.0)
    except AXError as exc:
        print(f"AX 읽기 실패: {exc}")
        return 1
    dump = STATE_DIR / time.strftime("phone-ax-%Y%m%d-%H%M%S.json")
    with contextlib.suppress(OSError):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        dump.write_text(redact(json.dumps(snaps, ensure_ascii=False, indent=1)), encoding="utf-8")
        os.chmod(dump, 0o600)
        print(f"saved: {dump}")
    for name, s in snaps.items():
        print(f"== {name}: running={s['running']} windows={s['windows']} nodes={len(s['nodes'])} "
              f"complete={s.get('complete')} {s.get('elapsed')} s")
        for n in s["nodes"][:300]:
            label = " / ".join(x for x in (n["n"], n["d"], n["t"], n["v"]) if x)
            acts = [a for a in n["a"] if not a.startswith("AXShowMenu") and not a.startswith("AXScroll")]
            hit = "  <==" if (IN_CALL_HINT.search(label + " " + " ".join(acts)) or TIMER_RE.search(label)) else ""
            if label or n["r"] in ("AXButton",) or acts:
                print(f"  {n['p']} {n['r']}{'/' + n['sr'] if n['sr'] else ''} {redact(label)[:90]} "
                      f"{acts if acts else ''}{hit}")
        info = classify_banner(s["nodes"])
        if info:
            print(f"  -> incoming call banner: kind={info['kind']} "
                  f"allowed={caller_allowed(info['texts'], os.environ.get('MY_PHONE_NUMBER', ''), env_labels())}")
        end = find_control(s["nodes"], END_WORDS)
        print(f"  end control in {name}: {end}")
    print(f"call state: {call_state_from(snaps)}")
    if snaps.get("FaceTime", {}).get("running"):
        try:
            items = read_video_menu()
            print("== FaceTime 비디오 menu (items are disabled outside a call)")
            for it in items:
                print(f"  [{it['i']}] {it['mark'] or ' '} {it['name']!r} enabled={it['enabled']}")
                for s in it.get("sub") or []:
                    print(f"      [{s['i']}] {s['mark'] or ' '} {s['name']!r}")
            for sec, names in ((SEC_MIC, (OUT_DEVICE,)), (SEC_OUT, (IN_DEVICE,)),
                               (SEC_MIC, USE_SYSTEM), (SEC_OUT, USE_SYSTEM)):
                print(f"  plan {sec[0]} > {names[0]}: {plan_menu_click(items, sec, names)}")
        except AXError as exc:
            print(f"비디오 메뉴 읽기 실패: {exc}")
    return 0


def inspect_call(launch_facetime: bool, more: bool) -> int:
    """One batched in-call inspection (run only with the orchestrator's OK, during a call the
    user accepted). Always: read the HUD and call state. --launch-facetime: start FaceTime in the
    background if it is not running (a window may appear) and read its 비디오 menu, to see
    whether the BlackHole items are enabled during a banner-answered call. --more: press the
    HUD's 더 보기, read what opens, then close it with AXCancel. Never presses 종료/수락."""
    out = {"t": time.strftime("%H:%M:%S")}
    snaps = snap(("NotificationCenter", "FaceTime"), budget_s=5.0)
    out["state"] = call_state_from(snaps)
    out["hud"] = [n for n in snaps["NotificationCenter"]["nodes"] if n["r"] in ("AXButton", "AXGenericElement", "AXStaticText")]
    print(f"call state: {out['state']}")
    if out["state"] == "none":
        print("통화 중이 아닙니다. 사용자가 수락한 뒤 실행하세요.")
    if launch_facetime and out["state"] != "none":
        out["facetime_was_running"] = snaps["FaceTime"]["running"]
        if not snaps["FaceTime"]["running"]:
            subprocess.run(["open", "-g", "-a", "FaceTime"], check=False)
            time.sleep(3.0)
        try:
            items = read_video_menu()
            out["video_menu"] = items
            for sec, names in ((SEC_MIC, (OUT_DEVICE,)), (SEC_OUT, (IN_DEVICE,)), (SEC_MIC, USE_SYSTEM)):
                path = plan_menu_click(items, sec, names)
                print(f"menu {sec[0]} > {names[0]}: path={path} enabled={path and menu_enabled(items, path)} "
                      f"marked={path and menu_marked(items, path)}")
            mute = next((x for x in items if x.get("name") in MUTE_NAMES + UNMUTE_NAMES), None)
            print(f"menu 소리 끔: {mute}")
        except AXError as exc:
            out["video_menu_error"] = str(exc)
            print(f"비디오 메뉴 읽기 실패: {exc}")
        out["facetime_after"] = snap(("FaceTime",), budget_s=3.0)["FaceTime"]
    if more and out["state"] != "none":
        nodes = snap(("NotificationCenter",), budget_s=2.0)["NotificationCenter"]["nodes"]
        btn = next((n for n in nodes if n["r"] == "AXButton" and n.get("d") in ("더 보기", "More")), None)
        if btn:
            ax_press("NotificationCenter", btn["p"])
            time.sleep(1.0)
            after = snap(("NotificationCenter", "ControlCenter", "FaceTime"), budget_s=5.0)
            out["more"] = after
            for name, s_ in after.items():
                for n in s_["nodes"]:
                    label = " / ".join(x for x in (n["n"], n["d"], n["v"]) if x)
                    if n["r"] in ("AXMenuItem", "AXButton", "AXCheckBox", "AXRadioButton") or "Menu" in n["r"]:
                        print(f"  more[{name}] {n['p']} {n['r']} {redact(label)[:80]}")
            with contextlib.suppress(AXError):
                ax_press("NotificationCenter", btn["p"], "AXCancel")
        else:
            print("더 보기 버튼 없음")
    dump = STATE_DIR / time.strftime("phone-inspect-%Y%m%d-%H%M%S.json")
    dump.write_text(redact(json.dumps(out, ensure_ascii=False, indent=1)), encoding="utf-8")
    os.chmod(dump, 0o600)
    print(f"saved: {dump}")
    return 0


def tone(rate: float, freq: float, secs: float):
    import numpy as np
    t = np.arange(int(rate * secs)) / rate
    return (0.3 * 32767 * np.sin(2 * np.pi * freq * t)).astype("<i2")


def dominant_freq(x, rate: float) -> float:
    import numpy as np
    x = np.asarray(x, dtype=np.float32)
    if len(x) < 16:
        return 0.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    return float(np.fft.rfftfreq(len(x), 1 / rate)[int(np.argmax(spec[1:])) + 1])


def loopback(dev_name: str, freq: float, secs: float = 1.0) -> dict:
    """Play a tone into a BlackHole device and record the same device's input."""
    import numpy as np
    import sounddevice as sd
    devs = sd.query_devices()
    o = find_device(devs, dev_name, "output")
    i = find_device(devs, dev_name, "input")
    rate = devs[o]["default_samplerate"]
    rec = sd.playrec(tone(rate, freq, secs).reshape(-1, 1), samplerate=rate, channels=1, dtype="int16",
                     device=(i, o))
    sd.wait()
    y = rec[:, 0].astype(np.float32)[int(rate * 0.2):]
    return {"device": dev_name, "rate": rate, "rms": round(float(np.sqrt(np.mean(y ** 2))), 1),
            "freq": round(dominant_freq(y, rate), 1), "sent_freq": freq}


def test_audio(tts_text: str | None) -> int:
    rc = 0
    for name, f in ((OUT_DEVICE, 440.0), (IN_DEVICE, 660.0)):
        try:
            r = loopback(name, f)
            good = r["rms"] > 500 and abs(r["freq"] - f) < 15
            rc |= 0 if good else 1
            print(f"[{'OK ' if good else 'NO '}] loopback {json.dumps(r, ensure_ascii=False)}")
        except DeviceMissing as exc:
            print(f"[NO ] {exc}")
            rc = 1
        except Exception as exc:
            print(f"[NO ] {name}: {type(exc).__name__}: {exc}")
            rc = 1
    if tts_text and rc == 0:
        import numpy as np
        import sounddevice as sd
        _, console, mouth, _, transcribe = build_audio()
        devs = sd.query_devices()
        i = find_device(devs, OUT_DEVICE, "input")  # what FaceTime's mic would hear
        rate = devs[i]["default_samplerate"]
        chunks = []
        with sd.InputStream(device=i, samplerate=rate, channels=1, dtype="int16",
                            callback=lambda d, *_: chunks.append(d.copy())):
            mouth.say(tts_text)
            mouth.wait()
            time.sleep(0.5)
        audio = resample(np.concatenate(chunks)[:, 0].astype(np.float32), rate, STT_RATE)
        wav = to_wav(np.clip(np.round(audio), -32768, 32767).astype("<i2").tobytes(), STT_RATE)
        print(f"TTS -> {OUT_DEVICE} -> STT: {transcribe(wav)!r}")
    return rc


def probe() -> int:
    """For `launchctl kickstart` checks: same interpreter/TCC context as the watcher."""
    rotate_log()
    log(f"probe: python={os.path.realpath(sys.executable)} AXIsProcessTrusted={ax_trusted()}")
    try:
        nc = snap(("NotificationCenter",), budget_s=2.0)["NotificationCenter"]
        log(f"probe: AX native read ok (windows={nc['windows']}, {nc['elapsed']} s)")
    except AXError as exc:
        log(f"probe: AX native read failed {exc}")
    try:
        log(f"probe: AX read ok (System Events, for menus) {ax('probe', timeout=15)}")
    except AXError as exc:
        log(f"probe: AX read failed (System Events) {exc}")
    try:
        import sounddevice as sd
        devs = sd.query_devices()
        i = find_device(devs, IN_DEVICE, "input")
        with sd.InputStream(device=i, samplerate=devs[i]["default_samplerate"], channels=1, dtype="int16") as st:
            st.read(int(devs[i]["default_samplerate"] * 0.2))
        log("probe: input stream opened")
        log(f"probe: loopback {loopback(IN_DEVICE, 660.0)}")
        log(f"probe: loopback {loopback(OUT_DEVICE, 440.0)}")
        audio_diag("probe")
    except Exception as exc:
        log(f"probe: audio {type(exc).__name__}: {exc}")
    log("probe: done")
    return 0


# ----------------------------------------------------------------------------------------
# launchd
# ----------------------------------------------------------------------------------------

OWN_PY = Path.home() / ".openjarvis/phone/venv/bin/python3.12"   # own TCC entry (Accessibility, mic, FDA)


def plist_dict(mode: str = "watch") -> dict:
    # launchd must start the own copy directly: macOS judges Accessibility by the binary launchd
    # spawned, not by what run_job.py execs into (shared Homebrew python3 has no AX grant).
    own = OWN_PY.is_file() and not OWN_PY.is_symlink()
    py = str(OWN_PY) if own else PY
    return {
        "Label": LABEL,
        "ProgramArguments": [py, str(HERE / "run_job.py"), "phone", mode],
        "WorkingDirectory": str(ROOT),
        "RunAtLoad": mode == "watch",
        "KeepAlive": mode == "watch",
        "ThrottleInterval": 10,
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
        "EnvironmentVariables": {"PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin",
                                 "LANG": "en_US.UTF-8", "PYTHONUTF8": "1", "PHONE_LAUNCHD": "1",
                                 **({"PHONE_PY": str(OWN_PY)} if own else {})},
        "ProcessType": "Interactive",
    }


def lc(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


WHISPER_LABEL = "com.haetae.whisper"
WHISPER_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{WHISPER_LABEL}.plist"
WHISPER_MODEL = Path(os.environ.get("PHONE_WHISPER_MODEL",
                                    str(Path.home() / ".openjarvis" / "models" / "ggml-small-q8_0.bin")))
WHISPER_BIN = "/opt/homebrew/bin/whisper-server"


def whisper_plist() -> dict:
    """whisper.cpp server: unix socket only (no TCP listener), Metal, model kept loaded, greedy,
    Korean. Its own launchd job so a phone-watcher restart never reloads the model, and both
    the phone loop and `haetae talk` can use it."""
    import whisper_client
    sock = whisper_client.SOCK
    cmd = (f"rm -f '{sock}'; exec {WHISPER_BIN} -m '{WHISPER_MODEL}' -l ko --host '{sock}' "
           f"-nt -bs 1 -bo 1 -nf -mc 0 -t 4")
    return {
        "Label": WHISPER_LABEL,
        "ProgramArguments": ["/bin/sh", "-c", cmd],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(STATE_DIR / "whisper.log"),
        "StandardErrorPath": str(STATE_DIR / "whisper.log"),
        "ProcessType": "Interactive",
    }


def stt_cmd(action: str) -> int:
    domain = f"gui/{os.getuid()}"
    import whisper_client
    if action == "install":
        if not Path(WHISPER_BIN).exists() or not WHISPER_MODEL.exists():
            print(f"whisper-server or model missing ({WHISPER_BIN}, {WHISPER_MODEL})")
            return 1
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(STATE_DIR, 0o700)  # the socket lives here; only this user can reach it
        if lc("print", f"{domain}/{WHISPER_LABEL}").returncode == 0:
            lc("bootout", f"{domain}/{WHISPER_LABEL}")
        with open(WHISPER_PLIST, "wb") as f:
            plistlib.dump(whisper_plist(), f)
        r = lc("bootstrap", domain, str(WHISPER_PLIST))
        ok = wait_until(whisper_client.available, 30, 0.3)
        print(f"bootstrap rc={r.returncode} {r.stderr.strip()} server={'up' if ok else 'NOT up'}")
        return 0 if ok else 1
    if action == "uninstall":
        lc("bootout", f"{domain}/{WHISPER_LABEL}")
        WHISPER_PLIST.unlink(missing_ok=True)
        print("removed")
        return 0
    if action == "status":
        r = lc("print", f"{domain}/{WHISPER_LABEL}")
        print("launchd: " + ("loaded" if r.returncode == 0 else "not loaded"))
        for line in r.stdout.splitlines():
            if any(k in line for k in ("state =", "pid =", "runs =", "last exit code")):
                print("  " + line.strip())
        print(f"socket: {whisper_client.SOCK} reachable={whisper_client.available()}")
        return 0
    if action == "bench":
        wav = to_wav(bytes(STT_RATE * 4), STT_RATE)
        t = time.time()
        try:
            whisper_client.transcribe(wav)
            print(f"whisper.cpp 2 s silence: {time.time() - t:.2f} s")
        except whisper_client.WhisperUnavailable as exc:
            print(f"whisper.cpp unavailable: {exc}")
            return 1
        return 0
    return 2


def probe_launchd() -> int:
    """Run `phone probe` once under launchd (temporary job com.haetae.phone-probe, removed
    afterwards) so the TCC context is exactly the watcher's. Prints the probe log lines."""
    label = "com.haetae.phone-probe"
    domain = f"gui/{os.getuid()}"
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out = STATE_DIR / "phone-probe.log"
    out.unlink(missing_ok=True)
    tmp = STATE_DIR / f"{label}.plist"
    d = plist_dict("probe")
    d.update({"Label": label, "StandardOutPath": str(out), "StandardErrorPath": str(out)})
    with open(tmp, "wb") as f:
        plistlib.dump(d, f)
    lc("bootout", f"{domain}/{label}")
    try:
        r = lc("bootstrap", domain, str(tmp))
        if r.returncode != 0:
            print(f"bootstrap failed: {r.stderr.strip()}")
            return 1
        lc("kickstart", f"{domain}/{label}")
        wait_until(lambda: "probe: done" in (out.read_text() if out.exists() else ""), 60, 1.0)
        time.sleep(1)
    finally:
        lc("bootout", f"{domain}/{label}")
        tmp.unlink(missing_ok=True)
    text = out.read_text() if out.exists() else "(no output)"
    print(text)
    return 0 if ("AX native read ok" in text and "AX read ok" in text) else 1


def install(force: bool) -> int:
    if not force and doctor() != 0:
        print("doctor에 NO 항목이 있어 설치하지 않습니다 (--force로 무시).")
        return 1
    # doctor runs in the terminal's privacy context; launchd's can differ (measured 2026-12-05)
    if not force and probe_launchd() != 0:
        print("launchd 안에서 손쉬운 사용 읽기가 안 됩니다 (probe-launchd). 권한을 준 뒤 다시 설치하세요.")
        return 1
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    if lc("print", f"{domain}/{LABEL}").returncode == 0:
        lc("bootout", f"{domain}/{LABEL}")
    with open(PLIST, "wb") as f:
        plistlib.dump(plist_dict(), f)
    r = lc("bootstrap", domain, str(PLIST))
    print(f"bootstrap rc={r.returncode} {r.stderr.strip()}")
    return r.returncode


def uninstall() -> int:
    lc("bootout", f"gui/{os.getuid()}/{LABEL}")
    PLIST.unlink(missing_ok=True)
    print("removed")
    return 0


def status() -> int:
    r = lc("print", f"gui/{os.getuid()}/{LABEL}")
    if r.returncode != 0:
        print("not loaded" + (" (plist exists)" if PLIST.exists() else ""))
        return 1
    for line in r.stdout.splitlines():
        if any(k in line for k in ("state =", "pid =", "runs =", "last exit code")):
            print(line.strip())
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="자비스 FaceTime phone")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    sub.add_parser("test-ax")
    sub.add_parser("probe")
    sub.add_parser("probe-launchd")
    p = sub.add_parser("inspect-call")
    p.add_argument("--launch-facetime", action="store_true")
    p.add_argument("--more", action="store_true")
    p = sub.add_parser("test-audio")
    p.add_argument("--tts")
    p = sub.add_parser("watch")
    p.add_argument("--dry-run", action="store_true")
    sub.add_parser("call")  # removed: refuses (자비스 never places calls)
    sub.add_parser("request-test")
    p = sub.add_parser("stt")
    p.add_argument("action", choices=("install", "uninstall", "status", "bench"))
    p = sub.add_parser("install")
    p.add_argument("--force", action="store_true")
    sub.add_parser("uninstall")
    sub.add_parser("status")
    a = ap.parse_args()
    if a.cmd == "doctor":
        return doctor()
    if a.cmd == "test-ax":
        return test_ax()
    if a.cmd == "probe":
        return probe()
    if a.cmd == "probe-launchd":
        return probe_launchd()
    if a.cmd == "inspect-call":
        return inspect_call(a.launch_facetime, a.more)
    if a.cmd == "test-audio":
        return test_audio(a.tts)
    if a.cmd == "watch":
        return watch(a.dry_run or os.environ.get("PHONE_DRY_RUN") == "1")
    if a.cmd == "call":
        return call_out()
    if a.cmd == "request-test":
        return request_test()
    if a.cmd == "stt":
        return stt_cmd(a.action)
    if a.cmd == "install":
        return install(a.force)
    if a.cmd == "uninstall":
        return uninstall()
    return status()


if __name__ == "__main__":
    sys.exit(main())
