#!/usr/bin/env python3
"""haetae eye install|uninstall|start|stop|status|grant|build|sync  (on-demand screen capture, launchd com.haetae.eye)

install   build if missing, write the blocklist, write ~/Library/LaunchAgents/com.haetae.eye.plist, load it
uninstall unload and remove the plist (app and ~/.openjarvis/eye stay)
start     load the agent (or kickstart it when already loaded)
stop      unload it for this login session (the plist stays)
status    installed / loaded / pid / Screen Recording granted? (checked without prompting)
grant     show the macOS Screen Recording prompt for HaetaeEye ONCE (run only when the user asks)
build     rebuild (bin/haetae-eye-build; keeps the installed binary when unchanged so the grant survives)
sync      rewrite ~/.openjarvis/eye/blocklist.json from brain/config/browser_highrisk.txt

The app runs from ~/.openjarvis/eye and never reads ~/Desktop (a TCC-protected folder): the high-risk
list is copied into blocklist.json here, by this script. Standard library only.
"""
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

LABEL = "com.haetae.eye"
ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
EYE_DIR = HOME / ".openjarvis" / "eye"
APP = EYE_DIR / "HaetaeEye.app"
BIN = APP / "Contents" / "MacOS" / "HaetaeEye"
PLIST = HOME / "Library" / "LaunchAgents" / f"{LABEL}.plist"
ERR = EYE_DIR / "eye.err"
BUILD = ROOT / "bin" / "haetae-eye-build"
HIGHRISK = ROOT / "brain" / "config" / "browser_highrisk.txt"
BLOCKLIST = EYE_DIR / "blocklist.json"
# Domain labels too generic to use as window-title terms (they would match ordinary pages).
GENERIC = {"pay", "naver", "google", "apple", "kakao", "microsoft", "microsoftonline", "account", "accounts", "login",
           "myaccount", "nid", "iforgot", "appleid", "gov", "toss", "hi", "kyobo"}


def title_terms(highrisk: Path = HIGHRISK) -> list[str]:
    """Each high-risk domain plus its distinctive first label (kbstar.com -> kbstar.com, kbstar)."""
    out: list[str] = []
    try:
        lines = highrisk.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for ln in lines:
        d = ln.split("#", 1)[0].strip().lower()
        if not d or "." not in d:
            continue
        out.append(d)
        label = d.split(".")[0]
        if len(label) >= 4 and label not in GENERIC:
            out.append(label)
    return sorted(set(out))


def sync() -> int:
    EYE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(EYE_DIR, 0o700)
    data = {"title_terms": title_terms(), "bundles": [], "app_names": [],
            "source": str(HIGHRISK)}
    tmp = BLOCKLIST.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BLOCKLIST)
    print(f"blocklist: {len(data['title_terms'])} title terms -> {BLOCKLIST}")
    return 0


def plist_dict() -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [str(BIN), "serve"],
        "WorkingDirectory": str(EYE_DIR),
        "RunAtLoad": True,
        "KeepAlive": {"Crashed": True},
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",
        "LimitLoadToSessionType": "Aqua",
        "EnvironmentVariables": {"LANG": "ko_KR.UTF-8", "PATH": "/usr/bin:/bin"},
        "StandardOutPath": str(ERR),
        "StandardErrorPath": str(ERR),
    }


def _lc(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def domain() -> str:
    return f"gui/{os.getuid()}"


def loaded() -> bool:
    return _lc("print", f"{domain()}/{LABEL}").returncode == 0


def pid():
    for line in _lc("print", f"{domain()}/{LABEL}").stdout.splitlines():
        line = line.strip()
        if line.startswith("pid = "):
            try:
                return int(line.split("=", 1)[1])
            except ValueError:
                return None
    return None


def granted() -> str:
    if not BIN.exists():
        return "no_app"
    r = subprocess.run([str(BIN), "--check"], capture_output=True, text=True, timeout=10)   # CGPreflight: never prompts
    return r.stdout.strip() or "unknown"


def build() -> int:
    return subprocess.run([str(BUILD)]).returncode


def bootstrap() -> int:
    r = _lc("bootstrap", domain(), str(PLIST))
    if r.returncode != 0 and not loaded():
        print(f"launchctl bootstrap 실패: {r.stderr.strip()[:200]}", file=sys.stderr)
        return 1
    return 0


def cmd_install() -> int:
    if not BIN.exists() and build() != 0:
        return 1
    sync()
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as f:
        plistlib.dump(plist_dict(), f)
    if loaded():
        _lc("bootout", f"{domain()}/{LABEL}")
    if bootstrap() != 0:
        return 1
    g = granted()
    print("자비스 눈 설치 완료 (eye.sock 대기 중)." + ("" if g == "granted" else " 화면 기록 권한은 아직 없어요: haetae eye grant"))
    return 0


def cmd_uninstall() -> int:
    if loaded():
        _lc("bootout", f"{domain()}/{LABEL}")
    if PLIST.exists():
        PLIST.unlink()
    print("자비스 눈 자동 시작을 껐어요")
    return 0


def cmd_start() -> int:
    if not PLIST.exists():
        print("먼저 설치하세요: haetae eye install", file=sys.stderr)
        return 1
    if loaded():
        r = _lc("kickstart", f"{domain()}/{LABEL}")
        if r.returncode != 0:
            print(f"launchctl kickstart 실패: {r.stderr.strip()[:200]}", file=sys.stderr)
            return 1
    elif bootstrap() != 0:
        return 1
    print("자비스 눈 시작")
    return 0


def cmd_stop() -> int:
    if loaded():
        _lc("bootout", f"{domain()}/{LABEL}")
        print("자비스 눈 종료 (다음 로그인 때 다시 떠요)")
    else:
        print("실행 중인 자비스 눈이 없어요")
    return 0


def cmd_status() -> int:
    st = {"app": BIN.exists(), "installed": PLIST.exists(), "loaded": loaded(), "pid": pid(),
          "screen_recording": granted(), "blocklist": BLOCKLIST.exists()}
    print(" ".join(f"{k}={v}" for k, v in st.items()))
    return 0


def cmd_grant() -> int:
    if not BIN.exists() and build() != 0:
        return 1
    print("macOS 화면 기록 권한 창을 띄웁니다 (HaetaeEye 한 번만).")
    return subprocess.run([str(BIN), "--grant"]).returncode


def main(argv) -> int:
    cmd = argv[0] if argv else "status"
    fn = {"install": cmd_install, "uninstall": cmd_uninstall, "start": cmd_start, "stop": cmd_stop,
          "status": cmd_status, "grant": cmd_grant, "build": build, "sync": sync}.get(cmd)
    if fn is None:
        print(__doc__)
        return 2
    return fn()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
