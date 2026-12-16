#!/usr/bin/env python3
"""haetae bubble install|uninstall|start|stop|status|build  (floating 자비스 orb, launchd com.haetae.bubble)

install   build if missing, write ~/Library/LaunchAgents/com.haetae.bubble.plist, load it (starts now + at login)
uninstall unload and remove the plist (the app stays in ~/.openjarvis/bubble; delete it by hand if wanted)
start     load the agent (or kickstart it when already loaded)
stop      unload it for this login session (the plist stays, so it comes back at next login)
status    installed / loaded / pid
build     rebuild the app (bin/haetae-bubble-build)

The agent runs the app from ~/.openjarvis/bubble (never from ~/Desktop, a TCC-protected folder).
KeepAlive restarts it only after a crash; "버블 끄기" in the right-click menu exits cleanly and stays off.
Standard library only.
"""
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.haetae.bubble"
ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
APP_DIR = HOME / ".openjarvis" / "bubble"
APP = APP_DIR / "HaetaeBubble.app"
BIN = APP / "Contents" / "MacOS" / "HaetaeBubble"
PLIST = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG = HOME / ".openjarvis" / "brain" / "bubble.log"
BUILD = ROOT / "bin" / "haetae-bubble-build"


def plist_dict() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(BIN)],
        "WorkingDirectory": str(APP_DIR),
        "RunAtLoad": True,
        "KeepAlive": {"Crashed": True},       # restart on crash only
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "EnvironmentVariables": {"LANG": "ko_KR.UTF-8", "PATH": "/usr/bin:/bin"},
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
    }


def _lc(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def domain() -> str:
    return f"gui/{os.getuid()}"


def loaded() -> bool:
    return _lc("print", f"{domain()}/{LABEL}").returncode == 0


def pid() -> int | None:
    r = _lc("print", f"{domain()}/{LABEL}")
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            try:
                return int(line.split("=", 1)[1])
            except ValueError:
                return None
    return None


def build() -> int:
    return subprocess.run([str(BUILD)]).returncode


def write_plist() -> None:
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if not LOG.exists():
        LOG.touch(mode=0o600)
    with open(PLIST, "wb") as f:
        plistlib.dump(plist_dict(), f)


def bootstrap() -> int:
    r = _lc("bootstrap", domain(), str(PLIST))
    if r.returncode != 0 and not loaded():
        print(f"launchctl bootstrap 실패: {r.stderr.strip()[:200]}", file=sys.stderr)
        return 1
    return 0


def cmd_install() -> int:
    if not BIN.exists() and build() != 0:
        return 1
    write_plist()
    if loaded():
        _lc("bootout", f"{domain()}/{LABEL}")
    if bootstrap() != 0:
        return 1
    print(f"자비스 버블 설치 완료: 로그인할 때마다 화면 왼쪽 위에 떠요 (로그: {LOG})")
    return 0


def cmd_uninstall() -> int:
    if loaded():
        _lc("bootout", f"{domain()}/{LABEL}")
    if PLIST.exists():
        PLIST.unlink()
    print("자비스 버블 자동 시작을 껐어요 (앱은 ~/.openjarvis/bubble 에 남아 있어요)")
    return 0


def cmd_start() -> int:
    if not PLIST.exists():
        print("먼저 설치하세요: haetae bubble install", file=sys.stderr)
        return 1
    if not BIN.exists() and build() != 0:
        return 1
    if loaded():
        r = _lc("kickstart", f"{domain()}/{LABEL}")    # no -k: does nothing if it is already running
        if r.returncode != 0:
            print(f"launchctl kickstart 실패: {r.stderr.strip()[:200]}", file=sys.stderr)
            return 1
    elif bootstrap() != 0:
        return 1
    print("자비스 버블 시작")
    return 0


def cmd_stop() -> int:
    if not loaded():
        print("실행 중인 버블 에이전트가 없어요")
        return 0
    _lc("bootout", f"{domain()}/{LABEL}")
    print("자비스 버블 종료 (다음 로그인 때 다시 떠요; 아예 끄려면 haetae bubble uninstall)")
    return 0


def cmd_status() -> int:
    st = {"app": BIN.exists(), "installed": PLIST.exists(), "loaded": loaded(), "pid": pid(), "log": str(LOG)}
    print(" ".join(f"{k}={v}" for k, v in st.items()))
    return 0


def main(argv) -> int:
    cmd = argv[0] if argv else "status"
    fn = {"install": cmd_install, "uninstall": cmd_uninstall, "start": cmd_start, "stop": cmd_stop,
          "status": cmd_status, "build": build}.get(cmd)
    if fn is None:
        print(__doc__)
        return 2
    return fn()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
