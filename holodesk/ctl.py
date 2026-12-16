#!/usr/bin/env python3
"""실행 중인 Holodesk 서버를 제어한다 (표준 라이브러리만): ctl.py start|stop (launchd)|estop (모두 정지)|mute|unmute|toggle|status
포트와 토큰은 서버가 쓰는 ~/.openjarvis/holodesk.json (0600)에서 읽는다. 127.0.0.1 로만 보낸다."""
import json
import os
import plistlib
import subprocess
import sys
import time
import webbrowser
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path.home() / ".openjarvis" / "holodesk.json"
ROOT = Path(__file__).resolve().parent.parent
LABEL = "com.haetae.holodesk"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG = Path.home() / ".openjarvis" / "brain" / "holodesk.log"


def call(method: str, path: str, body=None):
    try:
        st = json.loads(STATE.read_text())
    except (OSError, ValueError):
        print("Holodesk 서버가 실행 중이 아니에요 (holodesk/run.sh)", file=sys.stderr)
        return None
    base = f"http://127.0.0.1:{st['port']}"
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Holodesk-Token": st["token"], "Origin": base, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"서버에 연결하지 못했어요 ({type(e).__name__})", file=sys.stderr)
        return None


def plist_dict(port: int = 8765) -> dict:
    """launchd 에이전트: KeepAlive 꺼짐(직접 start/stop), 로그인 때 자동 시작도 안 한다(RunAtLoad 는 start 때만 의미)."""
    return {
        "Label": LABEL,
        "ProgramArguments": ["/opt/homebrew/bin/python3", str(ROOT / "holodesk" / "launch.py")],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {"PORT": str(port), "PYTHONUTF8": "1", "LANG": "en_US.UTF-8",
                                 "PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/bin:/bin"},
        "KeepAlive": False,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }


def _lc(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def start(port: int = 8765) -> int:
    if STATE.exists() and call("GET", "/api/status") is not None:
        print("이미 실행 중이에요")
        webbrowser.open(f"http://127.0.0.1:{port}/")
        return 0
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(plist_dict(port), f)
    uid = os.getuid()
    _lc("bootout", f"gui/{uid}/{LABEL}")
    r = _lc("bootstrap", f"gui/{uid}", str(PLIST))
    if r.returncode != 0:
        print(f"launchctl bootstrap 실패: {r.stderr.strip()[:200]}", file=sys.stderr)
        return 1
    for _ in range(40):
        if STATE.exists() and call("GET", "/api/status") is not None:
            break
        time.sleep(0.25)
    else:
        print(f"서버가 뜨지 않았어요. 로그: {LOG}", file=sys.stderr)
        return 1
    webbrowser.open(f"http://127.0.0.1:{port}/")
    print(f"Holodesk 시작 (로그: {LOG})")
    return 0


def stop() -> int:
    r = _lc("bootout", f"gui/{os.getuid()}/{LABEL}")
    print("Holodesk 종료" if r.returncode == 0 else "실행 중인 에이전트가 없어요")
    return 0


def main(argv) -> int:
    cmd = argv[0] if argv else "status"
    if cmd == "start":
        return start()
    if cmd == "stop":
        return stop()
    if cmd in ("mute", "unmute", "toggle"):
        r = call("POST", "/api/mute", {} if cmd == "toggle" else {"on": cmd == "mute"})
        if r is None:
            return 1
        print("음소거 켜짐 (마이크 꺼짐)" if r.get("muted") else "음소거 해제 (마이크 켜짐)")
        return 0
    if cmd == "estop":
        r = call("POST", "/api/estop", {})
        if not r or r.get("type") != "estop" or not r.get("ok"):
            print("긴급 정지 — 정지 여부를 확인할 수 없어요", file=sys.stderr)
            return 1
        print(r["say"])
        return 0
    if cmd == "status":
        r = call("GET", "/api/status")
        if r is None:
            return 1
        print(json.dumps(r, ensure_ascii=False))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
