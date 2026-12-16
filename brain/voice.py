#!/usr/bin/env python3
"""자비스 voice loop on the Claude brain.

Ears and mouth come from OpenJarvis (faster-whisper STT, ElevenLabs TTS via
openjarvis.cli._voice_chat.VoiceSession); the brain daemon does the thinking.
Replies are spoken sentence by sentence while the brain is still streaming.

Run inside the openjarvis venv (bin/haetae talk does this):
  voice.py                       interactive: type, or press Enter to speak
  voice.py --text "..."          one turn, no microphone
  voice.py --text "..." --tts-to DIR   write each spoken chunk to DIR/*.wav (no playback)
  voice.py --no-tts              print only
  voice.py --wav FILE [--tts-to DIR]   use a recorded question instead of the mic (latency test)
  voice.py --tts-mode nonstream  old per-sentence POST path (default: stream)

TTS: ElevenLabs /v1/text-to-speech/{voice}/stream, output pcm_24000, model from
ELEVENLABS_MODEL. Playback starts on the first bytes; the next sentence is fetched
while the current one plays; one output stream keeps order with no overlap.
End-of-speech silence wait: HAETAE_SILENCE_S (default 1.0 s; OpenJarvis default 1.5).
STT: HAETAE_STT=whispercpp (default; local whisper.cpp server, brain/whisper_client.py) with
automatic fallback to OpenJarvis faster-whisper; HAETAE_STT=faster-whisper forces the latter.

If the brain daemon is unreachable, falls back to the local qwen3:8b path
(`jarvis chat --voice`, or `jarvis ask` for --text).
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain  # noqa: E402  (stdlib-only client + daemon)
import haetae_env  # noqa: E402

SENTENCE_END = re.compile(r"([.!?…。]|다\.|요\.)(\s+|$)|\n+")
MIN_CHUNK = 6  # merge very short fragments ("네." alone adds a pause)


class SentenceSplitter:
    def __init__(self):
        self.buf = ""

    def feed(self, text: str) -> list[str]:
        self.buf += text
        out = []
        start = 0
        for m in SENTENCE_END.finditer(self.buf):
            piece = self.buf[start:m.end()].strip()
            if len(piece) >= MIN_CHUNK:
                out.append(piece)
                start = m.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> list[str]:
        rest, self.buf = self.buf.strip(), ""
        return [rest] if rest else []


def speakable(text: str) -> str:
    """Strip markdown/URLs that should not be read aloud."""
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[`*_#>|]+", "", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.M)
    return " ".join(text.split())


class Mouth:
    """Synthesize sentences in order, play (or save) them in order, pipelined."""

    def __init__(self, session, console, tts_dir: Path | None, enabled: bool = True):
        self.session = session
        self.console = console
        self.tts_dir = tts_dir
        self.enabled = enabled
        self.texts: queue.Queue = queue.Queue()
        self.audio: queue.Queue = queue.Queue(maxsize=2)
        self.backend = None
        self.kwargs = None
        self.count = 0
        self.first_audio_at: float | None = None
        self.first_byte_abs: float | None = None
        self.t0 = time.time()
        self.idle = threading.Event()
        self.idle.set()
        self.pending = 0
        self.lock = threading.Lock()
        if enabled:
            threading.Thread(target=self._synth_loop, daemon=True).start()
            threading.Thread(target=self._play_loop, daemon=True).start()

    def reset_clock(self):
        self.t0 = time.time()
        self.first_audio_at = None
        self.first_byte_abs = None

    def say(self, text: str):
        text = speakable(text)
        if not self.enabled or not text:
            return
        with self.lock:
            self.pending += 1
            self.idle.clear()
        self.texts.put(text)

    def wait(self, timeout: float = 120):
        self.idle.wait(timeout)

    def _done_one(self):
        with self.lock:
            self.pending -= 1
            if self.pending <= 0:
                self.pending = 0
                self.idle.set()

    def _synth_loop(self):
        while True:
            text = self.texts.get()
            try:
                if self.backend is None:
                    self.backend = self.session.get_tts_backend()
                    if self.backend is None:
                        raise RuntimeError("no TTS backend")
                    self.kwargs = self.session.synth_kwargs_for(self.backend, self.console)
                result = self.session._synthesize(self.backend, text, self.kwargs)
                if self.first_audio_at is None:
                    self.first_byte_abs = time.time()
                    self.first_audio_at = self.first_byte_abs - self.t0
                self.audio.put((text, result))
            except Exception as exc:
                self.console.print(f"[dim yellow]TTS 실패: {exc}[/dim yellow]")
                self._done_one()

    def _play_loop(self):
        from openjarvis.speech.voice_io import play_wav
        while True:
            text, result = self.audio.get()
            try:
                if self.tts_dir is not None:
                    self.count += 1
                    path = self.tts_dir / f"chunk{self.count:02d}.wav"
                    path.write_bytes(result.audio)
                    self.console.print(f"[dim]TTS -> {path} ({len(result.audio)} B): {text}[/dim]")
                elif result.audio:
                    play_wav(result.audio, sample_rate=result.sample_rate)
            except Exception as exc:
                self.console.print(f"[dim yellow]재생 실패: {exc}[/dim yellow]")
            finally:
                self._done_one()


PCM_RATE = 24000
SILENCE_S = float(os.environ.get("HAETAE_SILENCE_S", "1.0"))


def _wav_to_pcm(wav: bytes) -> bytes:
    import io
    import wave
    with wave.open(io.BytesIO(wav)) as w:
        return w.readframes(w.getnframes())


class StreamMouth:
    """ElevenLabs streaming TTS: play on first bytes, prefetch next sentence, in order.

    Fetcher thread: one sentence at a time, streaming into its own chunk queue
    (streaming finishes faster than real-time, so sentence N+1 downloads while N
    plays). Player thread: consumes segment queues strictly in order and writes to
    one persistent output stream, so there is no overlap and no reordering.
    On an error before the first byte, that sentence uses the old non-stream path."""

    def __init__(self, session, console, tts_dir: Path | None, enabled: bool = True):
        self.session = session
        self.console = console
        self.tts_dir = tts_dir
        self.enabled = enabled
        self.texts: queue.Queue = queue.Queue()
        self.segments: queue.Queue = queue.Queue()
        self.count = 0
        self.first_byte_abs: float | None = None
        self.first_audio_at: float | None = None
        self.t0 = time.time()
        self.idle = threading.Event()
        self.idle.set()
        self.pending = 0
        self.lock = threading.Lock()
        self.playback_failed = False
        self.fallbacks = 0
        self.key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        self.model = os.environ.get("ELEVENLABS_MODEL", "").strip() or "eleven_multilingual_v2"
        self.voice = os.environ.get("ELEVENLABS_VOICE_ID", "").strip()
        self._out = None
        if enabled:
            threading.Thread(target=self._fetch_loop, daemon=True, name="tts-fetch").start()
            threading.Thread(target=self._play_loop, daemon=True, name="tts-play").start()

    def reset_clock(self):
        self.t0 = time.time()
        self.first_byte_abs = None
        self.first_audio_at = None

    def say(self, text: str):
        text = speakable(text)
        if not self.enabled or not text:
            return
        with self.lock:
            self.pending += 1
            self.idle.clear()
        self.texts.put(text)

    def wait(self, timeout: float = 120):
        self.idle.wait(timeout)

    def _done_one(self):
        with self.lock:
            self.pending -= 1
            if self.pending <= 0:
                self.pending = 0
                self.idle.set()

    def _mark_first(self):
        if self.first_byte_abs is None:
            self.first_byte_abs = time.time()
            self.first_audio_at = self.first_byte_abs - self.t0

    def _stream(self, text: str, seg: queue.Queue) -> int:
        import httpx
        if not self.key:
            raise RuntimeError("ELEVENLABS_API_KEY not set")
        voice = self.voice or "6WwXjDDEMyNmFG95zycZ"
        n = 0
        try:
            with httpx.stream(
                "POST", f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream",
                headers={"xi-api-key": self.key},
                params={"output_format": f"pcm_{PCM_RATE}"},
                json={"text": text, "model_id": self.model},
                timeout=httpx.Timeout(30.0, connect=10.0),
            ) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"ElevenLabs stream HTTP {resp.status_code}")
                for chunk in resp.iter_bytes():
                    if chunk:
                        self._mark_first()
                        seg.put(chunk)
                        n += len(chunk)
        except httpx.HTTPError as exc:  # never echo URLs/headers (key)
            if n == 0:
                raise RuntimeError(f"ElevenLabs stream failed ({type(exc).__name__})") from None
            self.playback_failed = True
            self.console.print(f"[dim yellow]TTS 스트림 중단 ({type(exc).__name__})[/dim yellow]")
        return n

    def _nonstream(self, text: str, seg: queue.Queue):
        backend = self.session.get_tts_backend()
        if backend is None:
            raise RuntimeError("no TTS backend")
        kwargs = self.session.synth_kwargs_for(backend, self.console)
        result = self.session._synthesize(backend, text, kwargs)  # wav, pcm 24 kHz
        self._mark_first()
        seg.put(_wav_to_pcm(result.audio))

    def _fetch_loop(self):
        while True:
            text = self.texts.get()
            seg: queue.Queue = queue.Queue()
            self.segments.put((text, seg))  # order fixed at enqueue time
            try:
                try:
                    if self._stream(text, seg) == 0:
                        raise RuntimeError("empty stream")
                except Exception as exc:
                    self.fallbacks += 1
                    self.console.print(f"[dim yellow]TTS 스트림 실패, 일반 합성으로: {exc}[/dim yellow]")
                    self._nonstream(text, seg)
            except Exception as exc:
                self.playback_failed = True
                self.console.print(f"[dim yellow]TTS 실패: {exc}[/dim yellow]")
            finally:
                seg.put(None)

    def _output(self):
        if self._out is None:
            import sounddevice as sd
            self._out = sd.RawOutputStream(samplerate=PCM_RATE, channels=1, dtype="int16")
            self._out.start()
        return self._out

    def _play_loop(self):
        import wave
        while True:
            text, seg = self.segments.get()
            carry = b""
            wf = None
            try:
                if self.tts_dir is not None:
                    self.count += 1
                    path = self.tts_dir / f"chunk{self.count:02d}.wav"
                    wf = wave.open(str(path), "wb")
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(PCM_RATE)
                while True:
                    chunk = seg.get()
                    if chunk is None:
                        break
                    data = carry + chunk
                    cut = len(data) - (len(data) % 2)  # int16 alignment
                    data, carry = data[:cut], data[cut:]
                    if wf is not None:
                        wf.writeframes(data)
                    elif data:
                        self._output().write(data)
                if wf is not None:
                    wf.close()
                    self.console.print(f"[dim]TTS -> {path} ({path.stat().st_size} B): {text}[/dim]")
                elif self._out is not None and self.segments.empty() and self.texts.empty():
                    time.sleep(self._out.latency + 0.05)  # let the buffer play out
            except Exception as exc:
                self.playback_failed = True
                self.console.print(f"[dim yellow]재생 실패: {exc}[/dim yellow]")
                while seg.get() is not None:  # drain
                    pass
            finally:
                self._done_one()


def record_and_transcribe(console, session, wav: Path | None = None):
    """Mic (or a wav file) -> faster-whisper text. Returns (text, stt_seconds)."""
    backend = session.get_stt_backend()
    if backend is None:
        console.print("[red]STT 백엔드가 없습니다.[/red]")
        return None, 0.0
    if wav is not None:
        audio = wav.read_bytes()
    else:
        from openjarvis.speech.voice_io import record_until_silence
        console.print(f"[dim cyan]듣는 중… (말이 끝나고 {SILENCE_S:.1f}초 조용하면 멈춤)[/dim cyan]")
        try:
            audio = record_until_silence(silence_seconds=SILENCE_S)
        except KeyboardInterrupt:
            return VOICE_EXIT_SENTINEL, 0.0
        except Exception as exc:
            console.print(f"[red]마이크 오류: {type(exc).__name__}[/red]")
            return VOICE_EXIT_SENTINEL, 0.0
    t = time.time()
    text = None
    if os.environ.get("HAETAE_STT", "whispercpp") == "whispercpp":
        try:  # local whisper.cpp server (Metal, unix socket); falls back to faster-whisper
            import whisper_client
            text = whisper_client.transcribe(audio, language=session.get_stt_language() or haetae_env.stt_language())
        except Exception as exc:
            console.print(f"[dim yellow]whisper.cpp 사용 불가({type(exc).__name__}), faster-whisper로[/dim yellow]")
    if text is None:
        try:
            text = backend.transcribe(audio, format="wav", language=session.get_stt_language() or haetae_env.stt_language()).text
        except Exception as exc:
            console.print(f"[red]받아쓰기 오류: {type(exc).__name__}[/red]")
            return None, 0.0
    stt_s = time.time() - t
    text = text.strip()
    if text:
        console.print("[bold]You (voice):[/bold] ", end="")
        console.print(text, markup=False, highlight=False)
    return (text or None), stt_s


VOICE_EXIT_SENTINEL = object()


def brain_turn(text: str, mouth, console, external: bool = False, channel: str = "mac") -> dict | None:
    """Stream one brain turn; speak sentences as they complete.

    external=True tells the daemon the turn carries untrusted data (mail, calendar):
    any <memory> tag is quarantined whatever its source label says."""
    splitter = SentenceSplitter()
    mouth.reset_clock()
    t0 = time.time()
    done = None
    marks = {"first_chunk_abs": None, "first_sentence_abs": None}
    console.print("[bold cyan]자비스:[/bold cyan] ", end="")
    for ev in brain.request({"op": "ask", "text": text, "external": external, "channel": channel}):
        kind = ev.get("type")
        if kind == "chunk":
            if marks["first_chunk_abs"] is None:
                marks["first_chunk_abs"] = time.time()
            console.print(ev["text"], end="", markup=False, highlight=False)
            for sentence in splitter.feed(ev["text"]):
                if marks["first_sentence_abs"] is None:
                    marks["first_sentence_abs"] = time.time()
                mouth.say(sentence)
        elif kind == "tool":
            tag = "서브에이전트 " if ev.get("subagent") else ""
            console.print(f"\n[dim]  ({tag}{ev['name']} {ev.get('input', '')})[/dim]")
        elif kind == "queued":
            console.print("[dim](대기 중…)[/dim]", end="")
        elif kind == "error":
            console.print(f"\n[red]brain 오류: {ev['error']}[/red]")
            return None
        elif kind == "done":
            if ev.get("is_error"):  # claude itself failed (offline, API error)
                console.print(f"\n[red]brain 오류: {ev.get('text', '')[:200]}[/red]")
                return None
            done = ev
    for sentence in splitter.flush():
        if marks["first_sentence_abs"] is None:
            marks["first_sentence_abs"] = time.time()
        mouth.say(sentence)
    console.print()
    if done:
        done["wall_s"] = round(time.time() - t0, 2)
        done["t0_abs"] = t0
        done.update(marks)
    return done


def fallback_ask(text: str, mouth: Mouth, console):
    console.print("[yellow]brain에 연결할 수 없어 로컬 qwen3:8b로 답합니다.[/yellow]")
    out = subprocess.run(["uv", "run", "--no-dev", "jarvis", "ask", "--json", text],
                         capture_output=True, text=True,
                         cwd=str(brain.ROOT / "openjarvis"))
    try:
        import json
        answer = json.loads(out.stdout[out.stdout.index("{"):]).get("content", "").strip()
    except (ValueError, AttributeError):
        answer = ""
    if not answer:
        answer = "지금은 답할 수 없습니다."
    console.print(f"[bold cyan]자비스(로컬):[/bold cyan] {answer}")
    for s in SentenceSplitter().feed(answer + "\n") or [answer]:
        mouth.say(s)


class Notifier:
    """Collect background task reports from the daemon (op=listen)."""

    def __init__(self):
        self.items: queue.Queue = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                for ev in brain.request({"op": "listen"}, timeout=None):
                    if ev.get("type") == "notification":
                        self.items.put(ev)
            except OSError:
                pass
            time.sleep(3)

    def drain(self) -> list[dict]:
        out = []
        while not self.items.empty():
            out.append(self.items.get_nowait())
        return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", help="one turn with this text, no microphone")
    ap.add_argument("--tts-to", type=Path, help="save TTS chunks as wav files instead of playing")
    ap.add_argument("--no-tts", action="store_true")
    ap.add_argument("--wav", type=Path, help="recorded question (instead of the mic)")
    ap.add_argument("--tts-mode", choices=("stream", "nonstream"), default="stream")
    args = ap.parse_args()

    from rich.console import Console
    from openjarvis.cli._voice_chat import VoiceSession

    console = Console()
    session = VoiceSession()
    if args.tts_to:
        args.tts_to.mkdir(parents=True, exist_ok=True)
    cls = StreamMouth if args.tts_mode == "stream" else Mouth
    mouth = cls(session, console, args.tts_to, enabled=not args.no_tts)

    if not brain.reachable():
        if args.text:
            fallback_ask(args.text, mouth, console)
            mouth.wait()
            return 0
        console.print("[yellow]brain 데몬이 꺼져 있어 로컬 qwen3:8b 음성 모드로 전환합니다.[/yellow]")
        os.chdir(brain.ROOT / "openjarvis")
        os.execvp("uv", ["uv", "run", "--no-dev", "jarvis", "chat", "--voice"])

    if args.wav:
        stt = session.get_stt_backend()
        getattr(stt, "_ensure_model", lambda: None)()  # model load is once per session
        text, stt_s = record_and_transcribe(console, session, args.wav)
        if not text or text is VOICE_EXIT_SENTINEL:
            return 1
        res = brain_turn(text, mouth, console)
        mouth.wait()
        if res and mouth.first_byte_abs and res.get("first_chunk_abs") and res.get("first_sentence_abs"):
            fc, fs, fb = res["first_chunk_abs"], res["first_sentence_abs"], mouth.first_byte_abs
            brain_first = fc - res["t0_abs"]
            print(json.dumps({
                "wav": args.wav.name, "tts_mode": args.tts_mode, "text": text,
                "stt_s": round(stt_s, 2), "brain_first_chunk_s": round(brain_first, 2),
                "first_chunk_to_first_sentence_s": round(fs - fc, 2),
                "first_chunk_to_first_audio_byte_s": round(fb - fc, 2),
                "first_sentence_to_first_audio_byte_s": round(fb - fs, 2),
                "silence_wait_s": SILENCE_S,
                "end_of_speech_to_first_audio_s": round(SILENCE_S + stt_s + (fb - res["t0_abs"]), 2),
                "fallbacks": getattr(mouth, "fallbacks", 0),
            }, ensure_ascii=False))
        return 0

    if args.text:
        res = brain_turn(args.text, mouth, console)
        if res is None:
            fallback_ask(args.text, mouth, console)
        mouth.wait()
        if res:
            console.print(f"[dim]첫 글자 {res.get('first_chunk_s', '-')}s, 첫 음성 준비 "
                          f"{mouth.first_audio_at and round(mouth.first_audio_at, 2)}s, "
                          f"전체 {res['wall_s']}s[/dim]")
        return 0

    session.warm_up()
    notifier = Notifier()
    console.print("[bold]자비스 (Claude brain)[/bold] — 입력하거나 Enter 후 말하세요. 종료: Ctrl-D")
    while True:
        for note in notifier.drain():
            console.print(f"[bold magenta]알림:[/bold magenta] {note['text']}")
            mouth.say(note["text"])
        mouth.wait()
        try:
            typed = input("You> [입력하거나 Enter 후 말하기] ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if typed:
            user = typed
        else:
            user, _ = record_and_transcribe(console, session)
            if user is VOICE_EXIT_SENTINEL:
                break
            if not user:
                console.print("[dim]못 들었어요. 다시 말씀해 주세요.[/dim]")
                continue
        if user.strip() in ("/quit", "/exit", "종료"):
            break
        try:
            res = brain_turn(user, mouth, console)
        except OSError:
            res = None
        if res is None:
            fallback_ask(user, mouth, console)
        mouth.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
