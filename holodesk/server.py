#!/usr/bin/env python3
"""해태 Holodesk 로컬 서버 (표준 라이브러리 + openjarvis venv 의 sounddevice/numpy). 127.0.0.1 에만 바인딩한다.

- 정적 파일: holodesk/ 안의 허용된 확장자만. index.html 에는 실행마다 새로 만든 토큰을 끼워 넣는다.
- 상시 음성(listener.py): 서버가 마이크를 직접 열어 호출어 "해태" 를 기다리고, 명령만 whisper -> brain -> ElevenLabs -> 스피커로 보낸다.
- GET  /api/events   상태/마이크 음량/받아쓴 명령/답 글자를 SSE 로 밀어 준다 (토큰 필요).
- POST /api/mute     음소거(마이크 스트림을 실제로 닫는다). POST /api/stop 말하는 중이면 멈춤.
- POST /api/estop    음성을 먼저 끊고 brain 에 모두 정지를 요청한다.
- POST /api/dismiss  예약 알림/통화 요청을 brain 의 큐에서 실제로 완료 처리한다.
- POST /api/usage/sync  Claude 사용량 갱신 (usage.json 만 읽고 오래됐을 때만 probe; 자동 30분/수동 5분 제한).
- GET  /api/status   구성요소 상태.
- HOLODESK_DEBUG=1 일 때만: POST /api/debug/inject (wav 를 마이크 구간처럼 주입), /api/debug/state (화면 상태 주입).

보안: Host/Origin 은 127.0.0.1:<port> 또는 localhost:<port> 만, 모든 /api 는 X-Holodesk-Token 필요,
본문 크기 상한. 토큰·키·받아쓴 글은 로그에 남기지 않는다.
환경: HOLODESK_TTS=on|stub|off, HOLODESK_MIC=1|0, HOLODESK_SINK=device|null|file:<폴더>, HOLODESK_WAKE=변형,쉼표.
"""
from __future__ import annotations

import base64
import hmac
import io
import json
import mimetypes
import os
import queue
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import wave
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BRAIN_DIR = ROOT / "brain"

MAX_DEBUG_BYTES = 4 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024
TOKEN_HEADER = "X-Holodesk-Token"
PCM_RATE = 24000
STATIC_EXT = {".html", ".js", ".mjs", ".css", ".json", ".wasm", ".task", ".png", ".ico", ".svg", ".woff2", ".ttf", ".otf", ".txt"}
STATIC_DENY_DIRS = {"test", "__pycache__", ".git"}
ENV_KEYS = ("ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "ELEVENLABS_MODEL")  # 이 키만 .env 에서 읽는다
DEFAULT_VOICE = "6WwXjDDEMyNmFG95zycZ"


def load_env_keys(path: Path = ROOT / ".env", keys=ENV_KEYS) -> None:
    """run_job.py 와 같은 파싱이지만 TTS 에 필요한 키만 환경에 올린다. 값은 출력하지 않는다."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key not in keys:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, val)


# ---------------------------------------------------------------- 오디오 / STT / brain / TTS (주입 가능)

class VoiceError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


WAKE_PROMPT = "해태, 해태야."   # holodesk 전용 whisper 서버의 초기 프롬프트 (HOLODESK_WHISPER_PROMPT 로 바꾸거나 비울 수 있다)
HOLO_SOCK = Path.home() / ".openjarvis" / "brain" / "whisper-holo.sock"
_holo = {"proc": None}


def start_holo_whisper() -> bool:
    """holodesk 전용 whisper-server 를 하나 더 띄운다 (같은 모델, 자기 소켓).
    공용 서버(phone 이 쓰는 whisper.sock)는 `-mc 0` 이라 프롬프트가 무시된다. 건드리지 않고 별도로 둔다:
    `-mc 64 --prompt "해태, 해태야." --carry-initial-prompt` 로 이름 철자를 "해태" 로 끌어당긴다.
    측정(합성 음성, 이전 3글자 호출어 기준): 공용 서버는 이름 철자를 틀렸고, 전용 서버는 맞게 적었으며 무음/잡음에서 호출어가 지어지지 않았다."""
    if os.environ.get("HOLODESK_WHISPER_OWN", "1") == "0":
        return False
    binary = shutil.which("whisper-server") or "/opt/homebrew/bin/whisper-server"
    model = os.environ.get("HOLODESK_WHISPER_MODEL", str(Path.home() / ".openjarvis" / "models" / "ggml-small-q8_0.bin"))
    prompt = os.environ.get("HOLODESK_WHISPER_PROMPT", WAKE_PROMPT)
    if not (Path(binary).exists() and Path(model).exists()):
        return False
    if HOLO_SOCK.exists():
        if sock_alive():                    # 다른 Holodesk 서버가 이미 쓰고 있는 살아 있는 소켓: 지우지 않고 그대로 쓴다
            _holo["reused"] = True
            return True
        try:                                 # 죽은 소켓 파일만 치운다
            HOLO_SOCK.unlink()
        except OSError:
            pass
    cmd = [binary, "-m", model, "-l", "ko", "--host", str(HOLO_SOCK), "-nt", "-bs", "1", "-bo", "1", "-nf", "-t", "4"]
    if prompt:
        cmd += ["-mc", "64", "--prompt", prompt, "--carry-initial-prompt"]
    else:
        cmd += ["-mc", "0"]
    logf = open(Path.home() / ".openjarvis" / "brain" / "holodesk-whisper.log", "ab")
    _holo["reused"] = False
    _holo["proc"] = subprocess.Popen(cmd, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL)
    for _ in range(100):                     # 모델 로드를 기다린다 (최대 20 s)
        if HOLO_SOCK.exists() or _holo["proc"].poll() is not None:
            break
        time.sleep(0.2)
    try:
        _holo["ino"] = HOLO_SOCK.stat().st_ino   # 내가 만든 소켓의 inode: 종료할 때 내 것일 때만 지운다
    except OSError:
        _holo["ino"] = None
    return HOLO_SOCK.exists()


def sock_alive(path: Path | None = None) -> bool:
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.0)
    try:
        s.connect(str(path or HOLO_SOCK))
        return True
    except OSError:
        return False
    finally:
        s.close()


def stop_holo_whisper() -> None:
    p = _holo.get("proc")
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    # 내가 만든 소켓일 때만 지운다. 다른(새) 서버가 같은 경로에 만든 소켓을 늦게 끝나는 옛 서버가 지우면 안 된다.
    try:
        if _holo.get("ino") is not None and HOLO_SOCK.stat().st_ino == _holo["ino"]:
            HOLO_SOCK.unlink()
    except OSError:
        pass


def ensure_holo_whisper() -> bool:
    """감독: 소켓이 죽었거나 파일이 사라졌으면(다른 프로세스가 지웠거나 whisper-server 가 죽음) 내 자식을 정리하고 다시 띄운다."""
    if os.environ.get("HOLODESK_WHISPER_OWN", "1") == "0" or sock_alive():
        return True
    p = _holo.get("proc")
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    _holo["ino"] = None
    sys.stderr.write("holodesk whisper socket lost -> restarting dedicated whisper\n")
    return start_holo_whisper()


def _stt_lang() -> str:
    """HAETAE_LANG=ko|en (environment or .env) -> whisper language."""
    sys.path.insert(0, str(BRAIN_DIR))
    try:
        import haetae_env
        return haetae_env.stt_language()
    except Exception:
        return "ko"


def whisper_transcribe(wav: bytes) -> str:
    """전용(프롬프트) 서버를 먼저, 안 되면 공용 whisper.sock 으로."""
    sys.path.insert(0, str(BRAIN_DIR))
    import whisper_client as W
    if HOLO_SOCK.exists():
        try:
            return W.transcribe(wav, language=_stt_lang(), sock=HOLO_SOCK)
        except W.WhisperUnavailable:
            pass
    try:
        return W.transcribe(wav, language=_stt_lang())
    except W.WhisperUnavailable:
        raise VoiceError(503, "받아쓰기 서버(whisper)에 연결할 수 없어요") from None


def brain_events(text: str):
    """brain 데몬에 한 턴 묻고 이벤트를 흘린다 (voice.py 와 같은 프로토콜)."""
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    try:
        yield from brain.request({"op": "ask", "text": text, "external": False, "channel": "holodesk"})
    except OSError:
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None


def tts_pcm(text: str, mode: str, register=None):
    """text -> pcm16(24 kHz) 바이트 조각. mode: on | stub | off."""
    if mode == "off":
        return
    if mode == "stub":
        yield b"\x00\x00" * (PCM_RATE // 20)  # 50 ms 무음
        return
    import urllib.error
    import urllib.request
    key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY 없음")
    voice = os.environ.get("ELEVENLABS_VOICE_ID", "").strip() or DEFAULT_VOICE
    model = os.environ.get("ELEVENLABS_MODEL", "").strip() or "eleven_multilingual_v2"
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream?output_format=pcm_{PCM_RATE}",
        data=json.dumps({"text": text, "model_id": model}).encode(),
        headers={"xi-api-key": key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if register:
                register(r.close)            # 멈추면 이 응답을 닫아 ElevenLabs 스트림을 끊는다
            carry = b""
            while True:
                chunk = r.read(4800)
                if not chunk:
                    break
                data = carry + chunk
                cut = len(data) - (len(data) % 2)
                data, carry = data[:cut], data[cut:]
                if data:
                    yield data
    except urllib.error.HTTPError as exc:  # URL/헤더(키)는 절대 싣지 않는다
        raise RuntimeError(f"ElevenLabs HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"ElevenLabs 연결 실패 ({type(exc).__name__})") from None


TASK_ID_RE = __import__("re").compile(r"t-\d{8}-\d{6}(-\d{1,3})?", __import__("re").ASCII)   # ASCII: 전각 숫자 거절


def brain_interrupt(text):
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    return next(brain.request({"op": "turn_stop", "text": text}, timeout=10))


def brain_estop() -> dict:
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    try:
        result = next(brain.request({"op": "estop"}, timeout=10))
        if isinstance(result, dict) and result.get("type") == "estop":
            return result
    except (OSError, StopIteration, ValueError):
        pass
    raise VoiceError(503, "brain 정지 여부를 확인할 수 없어요")


def brain_task_cancel(task_id: str) -> dict:
    """brain 데몬 소켓에 한 줄 {"op":"task_cancel","id":...} 를 보내고 한 줄 응답을 돌려받는다."""
    import socket
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        s.sendall((json.dumps({"op": "task_cancel", "id": task_id}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None
    finally:
        s.close()
    return {"ok": bool(r.get("ok")), "detail": str(r.get("detail", ""))[:40]}


def brain_approve_voice(n, decision: str, pid: str | None = None) -> dict:
    """brain 데몬 소켓에 한 줄 {"op":"approve_voice","n":<번호|null>,"decision":"approve|deny"} 을 보낸다.
    결정과 말할 문장은 데몬이 정한다(결제는 거절하고 문자/전화로 안내). 응답 {type, ok, say} 의 say 만 읽는다."""
    import socket
    if pid is not None and not (isinstance(pid, str) and __import__("re").fullmatch(r"[0-9a-f]{6}", pid, __import__("re").ASCII)):
        raise ValueError("bad approval")
    if decision not in ("approve", "deny") or not (n is None or (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= 99)):
        raise ValueError("bad approval")
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        msg = {"op": "approve_voice", "n": n, "decision": decision}
        if n is not None and pid:                  # 번호와 함께 그 항목의 id (오래된 번호를 데몬이 걸러낸다)
            msg["id"] = pid
        s.sendall((json.dumps(msg) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        return {"ok": False, "say": "brain 데몬에 연결할 수 없어요"}
    finally:
        s.close()
    return {"ok": bool(r.get("ok")), "say": str(r.get("say") or "")[:120]}


APPROVE_ID_RE = __import__("re").compile(r"[0-9a-f]{6}", __import__("re").ASCII)
APPROVE_NONCE_RE = __import__("re").compile(r"[A-Za-z0-9_-]{8,64}", __import__("re").ASCII)


def brain_approve_click(id_hash: str, decision: str, nonce: str | None = None) -> dict:
    """brain 데몬 소켓에 한 줄 {"op":"approve_click","id","decision"[,"nonce"]} 을 보내고 {ok, confirm?, nonce?, say} 를 돌려준다.
    승인할 수 있는지, 두 단계 확인, 결제 거절은 모두 데몬이 정한다. 여기서는 모양만 검사한다."""
    import socket
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    msg = {"op": "approve_click", "id": id_hash, "decision": decision}      # 소켓 필드 이름은 id (HTTP 본문은 id_hash)
    if nonce:
        msg["nonce"] = nonce
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        s.sendall((json.dumps(msg) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None
    finally:
        s.close()
    out = {"ok": bool(r.get("ok")), "say": " ".join(str(r.get("say") or "").split())[:120]}
    if r.get("confirm") is True:
        out["confirm"] = True
    n = r.get("nonce")
    if isinstance(n, str) and APPROVE_NONCE_RE.fullmatch(n):
        out["nonce"] = n
    return out


def brain_browser_login(task_id: str) -> dict:
    """brain 데몬 소켓에 한 줄 {"op":"browser_login","id":...} 를 보낸다. 도메인은 데몬이 작업 기록에서 정한다(UI 는 id 만 보낸다).
    데몬 응답은 {type, ok, say}: 화면에는 detail 로 돌려준다."""
    import socket
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        s.sendall((json.dumps({"op": "browser_login", "id": task_id}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None
    finally:
        s.close()
    return {"ok": bool(r.get("ok")), "detail": str(r.get("say") or r.get("detail") or "")[:80]}


def brain_live_pause(paused: bool) -> dict:
    """brain 데몬 소켓에 한 줄 {"op":"live_pause","paused":bool} 을 보낸다 (화면 인식 일시정지/다시 켜기, 거품 메뉴).
    상태 파일은 데몬이 쓴다. 응답 {type, ok, on, paused, say} 에서 플래그와 say 만 돌려준다."""
    import socket
    if not isinstance(paused, bool):
        raise ValueError("bad paused")
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        s.sendall((json.dumps({"op": "live_pause", "paused": paused}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None
    finally:
        s.close()
    return {"ok": bool(r.get("ok")), "on": r.get("on") is True, "paused": r.get("paused") is True,
            "detail": str(r.get("say") or "")[:80]}


def brain_act_control(action: str) -> dict:
    """brain 데몬 소켓에 {"op":"act_control","action":"stop"|"resume"} 한 줄 (거품 메뉴: 앱 조작 멈추기/계속).
    표식 파일은 데몬이 쓴다. 응답에서 플래그와 say 만 돌려준다 (단계 글·입력 내용은 오지 않는다)."""
    import socket
    if action not in ("stop", "resume"):
        raise ValueError("bad action")
    sys.path.insert(0, str(BRAIN_DIR))
    import brain
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10.0)
    try:
        s.connect(str(brain.SOCK_PATH))
        s.sendall((json.dumps({"op": "act_control", "action": action}) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        r = json.loads(buf.split(b"\n", 1)[0] or b"{}")
    except (OSError, ValueError):
        raise VoiceError(503, "brain 데몬에 연결할 수 없어요") from None
    finally:
        s.close()
    return {"ok": bool(r.get("ok")), "on": r.get("on") is True, "paused": r.get("paused") is True,
            "detail": str(r.get("say") or "")[:80]}


QID_RE = __import__("re").compile(r"q-[0-9a-f]{8}", __import__("re").ASCII)
NONCE_TTL_S = 60.0
MEM_BATCH_MAX = 20       # 기억 후보 한 번에 처리하는 최대 개수 (골라 승인 / 남은 것 모두 거절)


def memory_pending() -> list[dict]:
    """대기 중인 기억 후보(격리). 파일 경로는 화면에 보내지 않는다."""
    sys.path.insert(0, str(BRAIN_DIR))
    import memory_graph
    return [{k: str(v) for k, v in it.items() if k != "path"} for it in memory_graph.quarantine_list()]


def memory_resolve(qid: str, approve: bool, change_hash: str = "") -> dict:
    sys.path.insert(0, str(BRAIN_DIR))
    import memory_graph
    try:
        r = memory_graph.quarantine_resolve_id(qid, approve, actor="holodesk", change_hash=change_hash)
    except memory_graph.MemoryApplyError as exc:
        raise RuntimeError(str(exc)) from None  # count as failed, not already resolved
    return {"id": qid, "approved": bool(r.get("approved", approve))}   # 본문(text)은 돌려보내지 않는다


def dismiss_item(kind: str, a: str, b: str) -> dict:
    """kind=reminder: a=at(YYYY-MM-DDTHH:MM) b=reason / kind=request: a=ts b=reason.
    홀로데스크 HUD 파일에는 id 가 없어서 (시각, 사유)로 대기 중인 항목을 찾는다."""
    sys.path.insert(0, str(BRAIN_DIR))
    if kind == "reminder":
        import reminders
        hits = [i for i in reminders.pending() if i.get("at") == a and i.get("reason") == b]
        if not hits:
            return {"ok": False, "error": "해당 알림이 이미 없어요"}
        done = reminders.cancel(hits[0]["id"])  # flock 아래에서 상태 변경
        return {"ok": bool(done)}
    if kind == "request":
        import callreq
        hits = [i for i in callreq.pending() if i.get("ts") == a and i.get("reason") == b]
        if not hits:
            return {"ok": False, "error": "해당 통화 요청이 이미 없어요"}
        callreq.mark_delivered([hits[0]["id"]])  # 같은 모듈의 API (프로세스 내 락)
        return {"ok": True}
    raise VoiceError(400, "알 수 없는 종류")


def default_status() -> dict:
    sys.path.insert(0, str(BRAIN_DIR))
    out = {"whisper": False, "brain": False, "whisper_holo": sock_alive() if HOLO_SOCK.exists() or _holo.get("proc") else None}
    try:
        import whisper_client
        out["whisper"] = whisper_client.available()
    except Exception:  # noqa: BLE001
        pass
    try:
        import brain
        out["brain"] = brain.reachable()
    except Exception:  # noqa: BLE001
        pass
    return out


class UsageSync:
    """Claude 사용량 갱신. 화면이 열려 있을 때만 호출된다. usage.json 만 읽고(작업 로그는 읽지 않는다: brain 데몬이 ingest),
    오래됐을 때만 probe(작은 haiku 호출 1회, 구독 사용량을 조금 씀)를 백그라운드로 돌린다.
    probe 는 자동 30분, 수동 5분에 한 번 (시도 기준, 실패해도 센다)."""
    AUTO_GAP_S = 30 * 60
    MANUAL_GAP_S = 5 * 60

    def __init__(self, ingest, probe, load, clock=time.time, spawn=None):
        self.ingest, self.probe, self.load, self.clock = ingest, probe, load, clock
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.lock = threading.Lock()
        self.last_probe = 0.0
        self.running = False

    def _run_probe(self):
        try:
            self.probe()
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"holodesk usage probe failed: {type(e).__name__}\n")
        finally:
            self.running = False

    def sync(self, manual: bool) -> dict:
        ingested = False
        try:
            ingested = bool(self.ingest())
        except Exception:  # noqa: BLE001
            pass
        try:
            stale = bool(self.load()["stale"])
        except Exception:  # noqa: BLE001
            stale = True
        if not manual and not stale:
            return {"status": "fresh", "ingested": ingested}
        with self.lock:
            now = self.clock()
            if self.running:
                return {"status": "running", "ingested": ingested}
            gap = self.MANUAL_GAP_S if manual else self.AUTO_GAP_S
            wait = self.last_probe + gap - now
            if wait > 0:
                return {"status": "rate_limited", "retry_after": int(wait) + 1, "ingested": ingested}
            self.last_probe = now
            self.running = True
        self.spawn(self._run_probe)
        return {"status": "started", "ingested": ingested}


def _default_usage_sync() -> UsageSync:
    sys.path.insert(0, str(HERE))
    import collect_usage as cu

    def load():
        try:
            with open(cu.OUT, encoding="utf-8") as f:
                return cu.staleness(json.load(f))
        except (OSError, ValueError):
            return cu.staleness({})
    return UsageSync(lambda: False, cu.run_probe, load)  # 로그 ingest 는 brain 데몬 몫 (작업 종료 때)


_usage_sync = None
_usage_sync_lock = threading.Lock()


def usage_sync(manual: bool) -> dict:
    global _usage_sync
    with _usage_sync_lock:
        if _usage_sync is None:
            _usage_sync = _default_usage_sync()
    return _usage_sync.sync(manual)


class Backends:
    """테스트에서 바꿔 끼울 수 있는 외부 의존성 묶음."""
    transcribe = staticmethod(whisper_transcribe)
    ask = staticmethod(brain_events)
    interrupt = staticmethod(brain_interrupt)
    estop = staticmethod(brain_estop)
    tts = staticmethod(tts_pcm)
    dismiss = staticmethod(dismiss_item)
    task_cancel = staticmethod(brain_task_cancel)
    browser_login = staticmethod(brain_browser_login)
    live_pause = staticmethod(brain_live_pause)
    act_control = staticmethod(brain_act_control)
    approve_click = staticmethod(brain_approve_click)
    approve_voice = staticmethod(brain_approve_voice)
    mem_pending = staticmethod(memory_pending)
    mem_resolve = staticmethod(memory_resolve)
    status = staticmethod(default_status)
    usage_sync = staticmethod(usage_sync)


def _tts_with_closer(backends, tts_mode):
    def tts(text, reg=None):
        try:
            return backends.tts(text, tts_mode, reg)
        except TypeError:                    # 테스트 대역처럼 reg 를 받지 않는 구현
            return backends.tts(text, tts_mode)
    return tts


START_MUTED = Path.home() / ".openjarvis" / "brain" / "holodesk.start_muted"


def consume_start_muted(path: Path | None = None) -> bool:
    """heal.py 가 재시작 전에 만드는 일회용 표식. 일반 파일(lstat, 심볼릭 링크 아님)이면 지우고 True: 마이크를 열기 전에 음소거로 시작한다."""
    p = path or START_MUTED
    try:
        if not stat.S_ISREG(os.lstat(p).st_mode):
            return False
        os.unlink(p)
    except OSError:
        return False
    return True


def build_assistant(bus, backends, tts_mode: str, mic: bool, sink_spec: str):
    """마이크/스피커 구성을 만들어 Assistant 를 돌려준다. 테스트는 mic=False, sink=null|file 로 호출한다."""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import listener
    if sink_spec.startswith("file:"):
        folder = Path(sink_spec[5:])
        counter = {"n": 0}

        def make_sink():
            counter["n"] += 1
            return listener.FileSink(folder / f"reply{counter['n']:02d}.wav")
    elif sink_spec == "null":
        make_sink = listener.NullSink
    else:
        make_sink = listener.DeviceSink
    holder = {}
    ears = None
    assistant = listener.Assistant(
        bus, backends.transcribe, backends.ask, _tts_with_closer(backends, tts_mode), make_sink,
        chime=(sink_spec == "device"), head_transcribe=backends.transcribe,
        interrupt=getattr(backends, "interrupt", None),
        approve=(lambda n, d, pid=None: backends.approve_voice(n, d, pid)) if hasattr(backends, "approve_voice") else None)
    if mic:
        ears = listener.Ears(
            lambda wav, job, t_end: assistant.handle_segment(wav, job, t_end, mic=True),
            bus.level, assistant.on_activity, transcribe=backends.transcribe)
        assistant.ears = ears
        ears.on_barge = assistant.on_barge
        ears.stats_hook = lambda: assistant.gate.stats
    holder["a"] = assistant
    return assistant


# ---------------------------------------------------------------- HTTP

class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, token: str, backends=Backends, tts_mode: str = "on", root: Path = HERE,
                 assistant=None, bus=None, debug: bool = False):
        if addr[0] != "127.0.0.1":
            raise ValueError("127.0.0.1 에만 바인딩할 수 있어요")
        super().__init__(addr, Handler)
        self.token = token
        self.backends = backends
        self.tts_mode = tts_mode
        self.root = root.resolve()
        self.assistant = assistant
        self.bus = bus
        self.hud_poll_s = 2.0        # HUD 스트림이 '보임' 만료를 확인하는 간격(테스트는 줄인다)
        self.debug = debug
        self.nonces: dict[str, tuple[str, bool, float]] = {}   # 승인 확인용 일회용 nonce: id/결정에 묶이고 60초 뒤 만료
        self.nonce_lock = threading.Lock()

    def issue_nonce(self, qid: str, approve: bool) -> str:
        now = time.time()
        with self.nonce_lock:
            for k in [k for k, v in self.nonces.items() if v[2] < now]:
                del self.nonces[k]
            while len(self.nonces) >= 50:
                self.nonces.pop(next(iter(self.nonces)))
            n = secrets.token_urlsafe(16)
            self.nonces[n] = (qid, approve, now + NONCE_TTL_S)
            return n

    def use_nonce(self, nonce, qid: str, approve: bool) -> bool:
        """일회용: 맞든 틀리든 한 번 쓰면 사라진다."""
        if not isinstance(nonce, str):
            return False
        with self.nonce_lock:
            v = self.nonces.pop(nonce, None)
        return bool(v) and v[0] == qid and v[1] == approve and v[2] >= time.time()

    @property
    def allowed_hosts(self) -> set[str]:
        port = self.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}


class Handler(BaseHTTPRequestHandler):
    server_version = "Holodesk"
    sys_version = ""

    def log_message(self, fmt, *args):  # 경로만 남긴다 (토큰/쿼리/본문 없음)
        sys.stderr.write("holodesk %s %s\n" % (self.command, urlsplit(self.path).path))

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Permissions-Policy", "microphone=(), camera=(self)")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: dict):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "") in self.server.allowed_hosts

    def _origin_ok(self, required: bool) -> bool:
        o = self.headers.get("Origin")
        if o is None:
            return not required
        return o in {f"http://{h}" for h in self.server.allowed_hosts}

    def _api_guard(self, post: bool) -> bool:
        if not self._host_ok():
            self._json(403, {"error": "host"})
            return False
        if not self._origin_ok(required=post):
            self._json(403, {"error": "origin"})
            return False
        if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode("utf-8", "replace"), self.server.token.encode()):
            self._json(401, {"error": "token"})
            return False
        return True

    def _body(self, limit: int) -> bytes | None:
        raw = self.headers.get("Content-Length")
        if raw is None or self.headers.get("Transfer-Encoding"):
            self._json(411, {"error": "Content-Length 필요"})
            return None
        try:
            n = int(raw)
        except ValueError:
            n = -1
        if n < 0:
            self._json(400, {"error": "Content-Length"})
            return None
        if n > limit:
            self.close_connection = True
            self._json(413, {"error": f"본문이 너무 커요 (최대 {limit} 바이트)"})
            return None
        return self.rfile.read(n)

    def _json_body(self, limit: int = MAX_JSON_BYTES) -> dict | None:
        raw = self._body(limit)
        if raw is None:
            return None
        try:
            d = json.loads(raw or b"{}")
            if not isinstance(d, dict):
                raise ValueError
            return d
        except ValueError:
            self._json(400, {"error": "잘못된 요청"})
            return None

    # -- GET
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/api/events":
            if self._api_guard(post=False):
                self._events()
            return
        if path == "/api/hud":
            if self._api_guard(post=False):
                self._hud()
            return
        if path == "/api/memory/pending":
            if self._api_guard(post=False):
                try:
                    self._json(200, {"items": self.server.backends.mem_pending()})
                except Exception:  # noqa: BLE001
                    self._json(503, {"items": [], "error": "기억 저장소를 읽지 못했어요"})
            return
        if path == "/api/status":
            if self._api_guard(post=False):
                a = self.server.assistant
                self._json(200, {**self.server.backends.status(), "tts": self.server.tts_mode,
                                 "mic": bool(a and a.ears), "muted": (bool(a.muted) if a else None), "debug": self.server.debug,
                                 "wake_stats": dict(a.gate.stats) if a else None})
            return
        if path.startswith("/api/debug/fixture/") and self.server.debug:      # 스크린샷용 합성 작업 픽스처 (디버그 전용)
            if self._api_guard(post=False):
                import importlib.util
                spec = importlib.util.spec_from_file_location("fixtures_v2", HERE / "test" / "fixtures_v2.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                fn = getattr(mod, path.rsplit("/", 1)[1], None) if path.rsplit("/", 1)[1] in ("one", "three", "confirm", "stress") else None
                self._json(200, fn()) if fn else self._json(404, {"error": "no fixture"})
            return
        if path.startswith("/api/"):
            self._json(404, {"error": "not found"})
            return
        if not self._host_ok():
            self._json(403, {"error": "host"})
            return
        self._static(path)

    def _events(self):
        bus = self.server.bus
        if bus is None:
            self._json(503, {"error": "voice off"})
            return
        q = bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(("data: " + json.dumps(bus.snapshot(), ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if ev is None:
                    break
                self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(q)

    def _hud(self):
        """데스크톱 HUD(네이티브 거품)용 글 채널. 토큰 + Host/Origin 검사는 호출 전에 끝났다. 자막/작업 카드/정보 카드만 나가고 오디오는 없다."""
        bus = self.server.bus
        if bus is None:
            self._json(503, {"error": "voice off"})
            return
        q = bus.hud_subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            snap = bus.hud_snapshot()
            seen_vis = snap["holodesk_visible"]
            self.wfile.write(("data: " + json.dumps(snap, ensure_ascii=False) + "\n\n").encode())
            self.wfile.flush()
            last_ping = time.time()
            while True:
                try:
                    ev = q.get(timeout=self.server.hud_poll_s)
                except queue.Empty:
                    ev = None
                    vis = bus.holodesk_visible()
                    if vis != seen_vis:                     # 하트비트가 끊겨 '보임'이 만료됐다
                        seen_vis = vis
                        ev = {"type": "presence", "holodesk_visible": vis}
                    elif time.time() - last_ping >= 15:
                        last_ping = time.time()
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    else:
                        continue
                if ev.get("type") == "presence":
                    seen_vis = ev["holodesk_visible"]
                self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.hud_unsubscribe(q)

    def _static(self, path: str):
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        sys.path.insert(0, str(BRAIN_DIR))
        import pathguard                       # APFS 는 대소문자/유니코드 형태를 구분하지 않는다: 폴더 안 판정과 이름 비교는 접어서 한다
        target = (self.server.root / rel).resolve()
        parts = pathguard.rel_parts(target, self.server.root) if pathguard.within(target, self.server.root) else None
        if parts is None:
            self._json(404, {"error": "not found"})
            return
        deny = {pathguard._fold(d) for d in STATIC_DENY_DIRS}
        if (not target.is_file() or target.suffix.lower() not in STATIC_EXT
                or any(pathguard._fold(p) in deny or p.startswith(".") for p in parts)):
            self._json(404, {"error": "not found"})
            return
        body = target.read_bytes()
        if target.name.lower() == "index.html" and len(parts) == 1:
            body = body.replace(b"__HOLODESK_TOKEN__", self.server.token.encode())
        ctype = {".mjs": "text/javascript", ".js": "text/javascript", ".wasm": "application/wasm",
                 ".task": "application/octet-stream"}.get(target.suffix) or mimetypes.guess_type(target.name)[0] \
            or "application/octet-stream"
        self._send(200, body, ctype)

    # -- POST
    ROUTES = ("/api/mute", "/api/stop", "/api/estop", "/api/dismiss", "/api/task_cancel", "/api/browser_login", "/api/live_pause", "/api/act_control", "/api/approve_click", "/api/presence", "/api/hands", "/api/memory/resolve", "/api/usage/sync", "/api/debug/inject", "/api/debug/state")

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in self.ROUTES or (path.startswith("/api/debug/") and not self.server.debug):
            self._json(404, {"error": "not found"})
            return
        if path == "/api/approve_click":
            sfs = self.headers.get("Sec-Fetch-Site")
            if sfs is not None and sfs != "same-origin":
                self._json(403, {"error": "same-origin"})
                return
            if not self._api_guard(post=False):         # Origin 은 없어도 되고, 있으면 허용 호스트여야 한다
                return
        elif not self._api_guard(post=True):
            return
        a = self.server.assistant
        if path == "/api/dismiss":
            self._dismiss()
        elif path == "/api/mute":
            d = self._json_body()
            if d is None:
                return
            if a is None:
                self._json(503, {"error": "voice off"})
                return
            on = (not a.muted) if d.get("on") is None else bool(d.get("on"))
            a.set_muted(on)
            self._json(200, {"muted": a.muted})
        elif path == "/api/memory/resolve":
            # 브라우저가 보낸 요청만(방해물): brain 데몬도 토큰을 갖고 있으므로 토큰만으로는 사람임을 증명하지 못하고,
            # 손쉬운 사용 권한이 있는 프로세스는 브라우저 클릭도 위조할 수 있다. 진짜 방어선은 데몬의 두 단계/속도 제한이다.
            # (1) 브라우저가 붙이는 Sec-Fetch-Site: same-origin 필수 (urllib/ctl 은 안 보냄) (2) 두 단계 nonce
            if self.headers.get("Sec-Fetch-Site") != "same-origin":
                self._json(403, {"error": "same-origin 브라우저 요청만 받아요"})
                return
            d = self._json_body()
            if d is None:
                return
            approve = d.get("approve")
            # one item ("id") or a batch ("ids", 1..MEM_BATCH_MAX distinct ids); the nonce is bound to the exact set
            ids = d.get("ids") if "ids" in d else [d.get("id")]
            if (not isinstance(ids, list) or not 1 <= len(ids) <= MEM_BATCH_MAX or len(set(map(str, ids))) != len(ids)
                    or not all(isinstance(q, str) and QID_RE.fullmatch(q) for q in ids) or not isinstance(approve, bool)):
                self._json(400, {"error": "잘못된 요청"})
                return
            hashes = d.get("hashes", {}) if approve else {}
            if approve and (not isinstance(hashes, dict) or set(hashes) != set(ids)
                            or not all(isinstance(h, str) and len(h) == 64 for h in hashes.values())):
                self._json(400, {"error": "변경 내역을 다시 확인해 주세요"})
                return
            key = json.dumps(sorted((q, hashes.get(q)) for q in ids))
            if "nonce" not in d:
                self._json(200, {"confirm": self.server.issue_nonce(key, approve)})
                return
            if not self.server.use_nonce(d.get("nonce"), key, approve):
                self._json(403, {"error": "확인이 만료됐거나 맞지 않아요. 다시 눌러 주세요"})
                return
            done, gone, failed = 0, 0, 0
            for qid in ids:
                try:
                    self.server.backends.mem_resolve(qid, approve, hashes.get(qid, ""))
                    done += 1
                except ValueError:
                    gone += 1
                except Exception:  # noqa: BLE001
                    failed += 1
            if "ids" not in d and done == 0:   # single-item callers keep the old status codes
                self._json(409 if gone else 503, {"error": "이미 처리됐거나 없는 항목" if gone else "처리하지 못했어요"})
                return
            self._json(200 if done else 409, {"ok": bool(done), "done": done, "gone": gone, "failed": failed,
                                              "approved": approve})
        elif path == "/api/task_cancel":
            d = self._json_body()
            if d is None:
                return
            tid = d.get("id")
            if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid):
                self._json(400, {"error": "잘못된 작업 id"})
                return
            try:
                self._json(200, {"type": "task_cancel", **self.server.backends.task_cancel(tid)})
            except VoiceError as e:
                self._json(e.status, {"type": "task_cancel", "ok": False, "detail": e.message})
        elif path == "/api/browser_login":
            d = self._json_body()
            if d is None:
                return
            tid = d.get("id")
            if not isinstance(tid, str) or not TASK_ID_RE.fullmatch(tid) or set(d) - {"id"}:   # id 외 필드(도메인 등)는 받지 않는다
                self._json(400, {"error": "잘못된 작업 id"})
                return
            try:
                self._json(200, {"type": "browser_login", **self.server.backends.browser_login(tid)})
            except VoiceError as e:
                self._json(e.status, {"type": "browser_login", "ok": False, "detail": e.message})
        elif path == "/api/live_pause":
            # 거품 메뉴 "화면 인식 일시정지/다시 켜기": {"paused": bool} 만 받는다(토글 없음). 결정과 상태 파일은 데몬이 맡는다.
            d = self._json_body(1024)
            if d is None:
                return
            want = d.get("paused")
            if set(d) - {"paused"} or not isinstance(want, bool):
                self._json(400, {"error": "잘못된 요청"})
                return
            try:
                self._json(200, {"type": "live_pause", **self.server.backends.live_pause(want)})
            except VoiceError as e:
                self._json(e.status, {"type": "live_pause", "ok": False, "detail": e.message})
        elif path == "/api/act_control":
            # 거품 메뉴 "앱 조작 멈추기 / 계속" (L2a): {"action": "stop"|"resume"} 만 받는다. 표식 파일과 결정은 데몬이 맡는다.
            d = self._json_body(1024)
            if d is None:
                return
            action = d.get("action")
            if set(d) - {"action"} or action not in ("stop", "resume"):
                self._json(400, {"error": "잘못된 요청"})
                return
            try:
                self._json(200, {"type": "act_control", **self.server.backends.act_control(action)})
            except VoiceError as e:
                self._json(e.status, {"type": "act_control", "ok": False, "detail": e.message})
        elif path == "/api/presence":
            # Holodesk 화면이 5 s 마다 보내는 하트비트: 보이는지(+포커스). 거품은 이 값이 true 인 동안 자막 패널을 숨긴다.
            d = self._json_body(1024)
            if d is None:
                return
            vis = d.get("visible")
            if set(d) - {"visible"} or not isinstance(vis, bool):
                self._json(400, {"error": "잘못된 요청"})
                return
            if self.server.bus is None:
                self._json(503, {"error": "voice off"})
                return
            self.server.bus.set_presence(vis)
            self._json(200, {"ok": True})
        elif path == "/api/approve_click":
            # 네이티브 거품은 Origin 이 없다: Origin 이 있으면 허용 호스트여야 하고, 브라우저가 보낸 요청(Sec-Fetch-Site 있음)은 same-origin 만.
            # 토큰 + Host 는 _api_guard 가 이미 확인했다. 여기서는 모양만 검사하고 결정은 모두 데몬이 한다.
            d = self._json_body()
            if d is None:
                return
            idh, dec, nonce = d.get("id_hash"), d.get("decision"), d.get("nonce")
            if (set(d) - {"id_hash", "decision", "nonce"} or not isinstance(idh, str) or not APPROVE_ID_RE.fullmatch(idh)
                    or dec not in ("approve", "deny") or (nonce is not None and not (isinstance(nonce, str) and APPROVE_NONCE_RE.fullmatch(nonce)))):
                self._json(400, {"error": "잘못된 요청"})
                return
            if self.server.bus and self.server.bus.tasks_global.get("stale"):
                self._json(409, {"type": "approve_click", "ok": False, "say": "작업 상태 갱신을 기다려 주세요."})
                return
            try:
                self._json(200, {"type": "approve_click", **self.server.backends.approve_click(idh, dec, nonce)})
            except VoiceError as e:
                self._json(e.status, {"type": "approve_click", "ok": False, "say": e.message})
        elif path == "/api/usage/sync":
            d = self._json_body()
            if d is None:
                return
            try:
                self._json(200, self.server.backends.usage_sync(d.get("manual") is True))
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": f"처리하지 못했어요 ({type(e).__name__})"})
        elif path == "/api/hands":
            d = self._json_body()
            if d is None:
                return
            if not isinstance(d.get("on"), bool):
                self._json(400, {"error": "on 은 true/false"})
                return
            bus = self.server.bus
            n = len(bus.subs) if bus else 0
            if bus:
                bus.publish({"type": "hands", "on": d["on"]})        # 화면(app.js)이 카메라/핸드 트래킹을 켜고 끈다
            self._json(200, {"on": d["on"], "listeners": n})
        elif path == "/api/estop":
            d = self._json_body(1024)
            if d is None:
                return
            if d:
                self._json(400, {"error": "잘못된 요청"})
                return
            speech_ok = True
            if a:
                try:
                    a.stop_speaking("stop")
                except Exception:
                    speech_ok = False  # still stop the daemon even if the audio device failed
            if self.server.bus:
                self.server.bus.hud_publish({"type": "estop"})
            try:
                result = self.server.backends.estop()
                if not speech_ok:
                    result = {**result, "ok": False, "say": "음성 정지 여부를 확인할 수 없어요"}
                self._json(200, result)
            except VoiceError as e:
                self._json(e.status, {"type": "estop", "ok": False, "say": e.message})
        elif path == "/api/stop":
            if a:
                a.stop_speaking()
            self._json(200, {"ok": True})
        elif path == "/api/debug/inject":
            data = self._body(MAX_DEBUG_BYTES)
            if data is None:
                return
            if a is None:
                self._json(503, {"error": "voice off"})
                return
            try:
                verdict = a.handle_segment(data)
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": type(e).__name__})
                return
            self._json(200, {"verdict": verdict, "brain_calls": a.brain_calls})
        else:  # debug/state: 화면 상태 주입 (스크린샷용, 합성 작업 목록은 커서 64 KB 까지)
            d = self._json_body(64 * 1024)
            if d is None:
                return
            bus = self.server.bus
            if "state" in d:
                bus.set_state(str(d["state"])[:20], str(d.get("detail", ""))[:120],
                              mic=bool(d.get("mic", True)), muted=bool(d.get("muted", False)), barge=bool(d.get("barge", False)))
            if "tasks" in d:                     # 스크린샷/테스트용: 합성 작업 목록 주입 (정리 후)
                import listener
                bus.set_tasks(listener.sanitize_tasks({"schema": 2, "tasks": d["tasks"]}), listener.sanitize_global({"global": d.get("global")}))
            if "window" in d:
                bus.set_window(float(d["window"]))
            if "level" in d:
                bus.publish({"type": "level", "v": float(d["level"]), "src": str(d.get("src", "mic"))})
            for k in ("partial", "reply"):
                if k in d:
                    bus.publish({"type": k, "text": str(d[k])[:400]})
            self._json(200, {"ok": True})

    def _dismiss(self):
        d = self._json_body()
        if d is None:
            return
        try:
            kind, a, b = d["kind"], str(d["a"]), str(d["b"])
            if kind not in ("reminder", "request") or len(a) > 40 or len(b) > 300:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            self._json(400, {"error": "잘못된 요청"})
            return
        try:
            self._json(200, self.server.backends.dismiss(kind, a, b))
        except VoiceError as e:
            self._json(e.status, {"error": e.message})
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"처리하지 못했어요 ({type(e).__name__})"})


STATE_FILE = Path.home() / ".openjarvis" / "holodesk.json"  # haetae holo mute 가 포트/토큰을 읽는다 (0600)


def write_state_file(port: int, token: str) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        sys.path.insert(0, str(BRAIN_DIR))
        import app_ctl
        os.fchmod(f.fileno(), 0o600)
        try:
            started = app_ctl.proc_start(os.getpid())
        except OSError:
            started = None  # daemon refuses resume without a process generation
        json.dump({"port": port, "token": token, "pid": os.getpid(), "started": started}, f)
    tmp.replace(STATE_FILE)


def serve(port: int) -> None:
    load_env_keys()
    sys.path.insert(0, str(HERE))
    import listener
    own = start_holo_whisper()
    print(f"holodesk whisper(전용·프롬프트): {'켜짐' if own else '꺼짐(공용 서버 사용)'}", flush=True)
    token = secrets.token_urlsafe(32)
    tts_mode = os.environ.get("HOLODESK_TTS", "on")
    mic = os.environ.get("HOLODESK_MIC", "1") != "0"
    sink = os.environ.get("HOLODESK_SINK", "device")
    bus = listener.Bus()
    assistant = build_assistant(bus, Backends, tts_mode, mic, sink)
    srv = Server(("127.0.0.1", port), token, tts_mode=tts_mode, assistant=assistant, bus=bus,
                 debug=os.environ.get("HOLODESK_DEBUG") == "1")
    if not srv.debug:                      # 디버그/테스트 서버는 실제 서버의 제어 파일(holodesk.json)을 건드리지 않는다
        write_state_file(port, token)
    print(f"해태 Holodesk: http://127.0.0.1:{port}/  (종료: Ctrl+C)  tts={tts_mode} mic={'on' if mic else 'off'} "
          f"sink={sink}", flush=True)
    import signal
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))  # kill 로 끌 때도 정리
    feed = listener.TasksFeed(bus)
    feed.start()
    import pulses
    ptail = pulses.PulseTail(bus.pulse)
    if os.environ.get("HOLODESK_PULSES", "1") != "0":
        ptail.start()
    sup_stop = threading.Event()
    if own:
        def supervise():
            while not sup_stop.wait(5.0):
                try:
                    ensure_holo_whisper()
                except Exception:  # noqa: BLE001
                    pass
        threading.Thread(target=supervise, daemon=True, name="whisper-supervisor").start()
    if not srv.debug and consume_start_muted():
        assistant.muted = True             # assistant.start() 가 마이크 스트림을 열기 전에
        print("holodesk: holodesk.start_muted 표식 -> 음소거로 시작", flush=True)
    assistant.start()
    if tts_mode != "off":
        threading.Thread(target=assistant.prewarm_greeting, daemon=True, name="greeting-prewarm").start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ptail.stop()
        sup_stop.set()
        feed.stop()
        assistant.shutdown()
        srv.server_close()
        stop_holo_whisper()
        if not srv.debug:
            try:
                STATE_FILE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "8765")))
