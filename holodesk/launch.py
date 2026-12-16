#!/usr/bin/env python3
"""launchd 진입점(표준 라이브러리만): Homebrew python3 가 ~/Desktop 을 읽을 수 있으므로 이걸로 시작해서
openjarvis venv 의 python 으로 server.py 를 exec 한다. phone.py 와 같은 venv 바이너리라 macOS 마이크 권한도 같다.
(brain/run_job.py 가 phone 에 쓰는 방식과 동일.) 키는 server.py 가 ../.env 에서 ELEVENLABS_* 만 읽는다."""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def main() -> int:
    py = ROOT / "openjarvis" / ".venv" / "bin" / "python"
    if "--dry-run" in sys.argv:
        print(f"would exec {py} server.py in {HERE}" + ("" if py.exists() else " (venv missing: uv sync)"))
        return 0
    if not py.exists():
        print("openjarvis venv 가 없어요 (uv sync)", file=sys.stderr)
        return 1
    os.chdir(HERE)
    os.environ["VIRTUAL_ENV"] = str(ROOT / "openjarvis" / ".venv")
    os.environ.setdefault("PORT", "8765")
    os.execv(str(py), [str(py), str(HERE / "server.py")])


if __name__ == "__main__":
    sys.exit(main())
