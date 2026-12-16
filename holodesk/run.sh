#!/usr/bin/env bash
# 자비스 Holodesk 서버(server.py). 127.0.0.1 에만 바인딩한다 (외부 접근 불가).
# openjarvis venv 의 python 으로 실행한다(마이크/스피커용 sounddevice, numpy 가 거기 있다).
# 처음 실행하면 macOS 가 이 터미널 앱의 마이크 권한을 물어본다.
# HOLODESK_TTS=on|stub|off, HOLODESK_MIC=0 (마이크 끄기), HOLODESK_WAKE="자비스,자비쓰" (호출어 변형)
set -euo pipefail
cd "$(dirname "$0")"
export PORT="${PORT:-8765}"
PY="../openjarvis/.venv/bin/python"
[[ -x "$PY" ]] || { echo "openjarvis venv 가 없어요 (uv sync). 마이크 없이 시스템 python3 로 실행합니다." >&2; PY=python3; export HOLODESK_MIC=0; }
exec "$PY" server.py
