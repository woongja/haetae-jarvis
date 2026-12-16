"""Non-secret Haetae-JARVIS settings (standard library only).

Each value comes from the process environment first, then from the repo's `.env` (only the one
requested key is parsed; nothing else from `.env` is loaded or returned).

    HAETAE_LANG         ko (default) | en   -> brain prompt (workspace/CLAUDE.md or CLAUDE.en.md) and STT language
    HAETAE_RESULTS_DIR  results folder (default ~/Desktop/Haetae Results)
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
LANGS = ("ko", "en")


def setting(key: str, default: str = "", env_path: Path | None = None) -> str:
    val = os.environ.get(key, "")
    path = ENV_PATH if env_path is None else env_path
    if not val:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for raw in lines:
            line = raw.strip()
            if line.startswith("export "):
                line = line[7:].lstrip()
            if line.startswith(key + "="):
                val = line.split("=", 1)[1].split(" #", 1)[0].strip().strip("'\"")
                break
    return val.strip() or default


def lang(env_path: Path | None = None) -> str:
    v = setting("HAETAE_LANG", "ko", env_path).lower()
    return v if v in LANGS else "ko"


def stt_language(env_path: Path | None = None) -> str:
    return lang(env_path)


def results_dir(env_path: Path | None = None) -> Path:
    v = setting("HAETAE_RESULTS_DIR", "", env_path)
    return Path(v).expanduser() if v else Path.home() / "Desktop" / "Haetae Results"
