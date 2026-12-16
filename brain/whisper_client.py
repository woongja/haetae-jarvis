"""Client for a local whisper.cpp `whisper-server` on a unix socket (stdlib only).

The server (launchd com.haetae.whisper, see phone.py `whisper install`) listens ONLY on
~/.openjarvis/brain/whisper.sock (no TCP port at all), keeps the ggml model loaded and uses Metal.
transcribe(wav_bytes) -> text; raises WhisperUnavailable on any connection/HTTP error so the
caller can fall back to faster-whisper.
"""
from __future__ import annotations

import http.client
import json
import socket
import uuid
from pathlib import Path

SOCK = Path.home() / ".openjarvis" / "brain" / "whisper.sock"


class WhisperUnavailable(RuntimeError):
    pass


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def _multipart(fields: dict, wav: bytes) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                 f"Content-Type: audio/wav\r\n\r\n".encode() + wav + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def wav_seconds(wav: bytes) -> float:
    import io
    import wave
    try:
        with wave.open(io.BytesIO(wav)) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:  # noqa: BLE001
        return 30.0


def audio_ctx_for(seconds: float, floor: int = 768, margin_s: float = 3.0) -> int:
    """Encoder context for this clip (1500 = 30 s, 50 per second). Whisper's cost scales with it,
    so short phone utterances get a short window; never below `floor` (768 = 15 s: at 512/640 a
    3 s fixture lost a syllable, "결버가"; measured 2026-12-05)."""
    return int(min(1500, max(floor, (seconds + margin_s) * 50)))


def transcribe(wav: bytes, language: str = "ko", timeout: float = 10.0, sock: Path = SOCK,
               audio_ctx: int | None = None) -> str:
    ctx = audio_ctx if audio_ctx is not None else audio_ctx_for(wav_seconds(wav))
    body, ctype = _multipart({"language": language, "response_format": "json", "temperature": "0.0",
                              "temperature_inc": "0.0", "no_timestamps": "true",
                              "audio_ctx": str(ctx)}, wav)
    try:
        c = _UnixHTTP(str(sock), timeout)
        c.request("POST", "/inference", body=body, headers={"Content-Type": ctype})
        r = c.getresponse()
        data = r.read()
        c.close()
    except (OSError, http.client.HTTPException) as exc:
        raise WhisperUnavailable(f"{type(exc).__name__}: {exc}") from None
    if r.status != 200:
        raise WhisperUnavailable(f"HTTP {r.status}: {data[:200]!r}")
    try:
        return (json.loads(data).get("text") or "").strip()
    except ValueError:
        raise WhisperUnavailable(f"bad JSON: {data[:200]!r}") from None


def available(sock: Path = SOCK) -> bool:
    try:
        c = _UnixHTTP(str(sock), 2.0)
        c.request("GET", "/")
        c.getresponse().read()
        c.close()
        return True
    except (OSError, http.client.HTTPException):
        return False
