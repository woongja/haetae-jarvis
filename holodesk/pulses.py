"""작업 흐름 지도용 펄스: 하네스 추적 파일(brain.harness.jsonl, t-*.harness.jsonl)의 새 줄을 읽어
{"type":"pulse","actor","station","outcome","t"} 만 내보낸다. 이름만: 질의, 경로, 내용은 어디에도 싣지 않는다.

- actor: "brain" 또는 작업 id(tasks_live 의 id 와 같다: 화면이 작업 노드를 찾는 키).
- station: user | memory | files | web | mail | browser | screen | mac  (도구 이름과 경로 종류로만 정한다. 경로 글자는 이 안에서만 쓰고 버린다)
- outcome: ok(통과) | deny(하네스가 막음) | wait(사용자 승인 대기: ask/defer)
- 새로 생긴 추적 파일은 처음부터, 이미 있던 파일은 끝에서부터 읽는다(지난 기록을 다시 재생하지 않는다).
stdlib 만 쓴다. 폴링은 0.5 s, 새 줄이 없으면 stat 한 번뿐이라 한가할 때 거의 비용이 없다.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

STORE = Path.home() / ".openjarvis" / "brain" / "tasks"
BRAIN_TRACE = "brain.harness.jsonl"
TASK_TRACE_RE = re.compile(r"(t-\d{8}-\d{6}(?:-\d{1,3})?)\.harness\.jsonl", re.ASCII)
STATIONS = ("user", "memory", "files", "web", "mail", "browser", "screen", "mac")
MAX_LINE = 64 * 1024
STALE_S = 30.0          # 이보다 오래된 줄은 펄스로 보내지 않는다(데몬이 멈췄다 살아났을 때 한꺼번에 쏟아지지 않게)
MAX_PER_S = 20

_FILE_TOOLS = {"Read", "Glob", "Grep", "Edit", "Write", "MultiEdit", "NotebookEdit", "LS"}
_WEB_TOOLS = {"WebSearch", "WebFetch"}
_MEMORY_PATH = re.compile(r"(?:^|/)(?:memory|domains/[^/]+/memory)(?:/|$)|(?:^|/)(?:USER|SOUL|MEMORY)\.md$|/\.openjarvis/[^/]+\.md$", re.IGNORECASE)


def _paths(summary) -> list[str]:
    if not isinstance(summary, dict):
        return []
    out = []
    for k in ("file_path", "path", "notebook_path", "pattern"):
        v = summary.get(k)
        if isinstance(v, str):
            out.append(v)
    return out


def station_for(tool: str, summary=None) -> str | None:
    """도구 이름 + (기억/파일 구분에만 쓰는) 경로 종류 -> 정거장. 모르는 도구는 None(펄스 없음)."""
    if not isinstance(tool, str) or not tool:
        return None
    if tool in _WEB_TOOLS:
        return "web"
    if tool in _FILE_TOOLS:
        paths = _paths(summary)
        return "memory" if any(_MEMORY_PATH.search(p) for p in paths) else "files"
    if tool == "Bash":
        return "files"
    if tool in ("Task", "Agent"):
        sub = summary.get("subagent_type") if isinstance(summary, dict) else None
        return "web" if isinstance(sub, str) and any(k in sub.lower() for k in ("web", "collector")) else None
    if tool.startswith("mcp__"):
        name = tool.lower()
        if any(k in name for k in ("google", "gmail", "calendar", "gworkspace", "gfetch")):
            return "mail"
        if "browser" in name or "playwright" in name:
            return "browser"
        if "eye" in name or "screen" in name:
            return "screen"
        if "macfiles" in name or "macsys" in name or "mac_" in name or "__mac" in name:
            return "mac"
        if "memory" in name:
            return "memory"
    return None


def pulse_from_record(rec, actor_hint: str | None = None, now: float | None = None) -> dict | None:
    """추적 한 줄 -> 펄스 또는 None. 호출 전 검사(pre)만 본다."""
    if not isinstance(rec, dict) or rec.get("phase") != "pre":
        return None
    tool = rec.get("gen_ai.tool.name")
    station = station_for(tool, rec.get("input.summary"))
    if station is None:
        return None
    ts = rec.get("ts")
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    if (now or time.time()) - ts > STALE_S:
        return None
    dec = rec.get("decision")
    outcome = "deny" if dec == "deny" else "wait" if dec in ("ask", "defer") else "ok"
    actor = actor_hint or rec.get("trace_id")
    if actor != "brain" and not (isinstance(actor, str) and TASK_TRACE_RE.fullmatch(f"{actor}.harness.jsonl")):
        return None
    return {"type": "pulse", "actor": actor, "station": station, "outcome": outcome, "t": round(ts, 3)}


class PulseTail:
    def __init__(self, emit, store: Path = STORE, interval: float = 0.5, clock=time.time):
        self.emit, self.store, self.interval, self.clock = emit, store, interval, clock
        self._off: dict[Path, int] = {}
        self._seen_files = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._window_start = 0.0
        self._window_n = 0
        self._last_scan = 0.0

    def _files(self) -> list[tuple[Path, str]]:
        out = [(self.store / BRAIN_TRACE, "brain")]
        now = self.clock()
        if now - self._last_scan >= 2.0 or not self._seen_files:     # 새 작업 파일은 2 s 마다 찾는다
            self._last_scan = now
            try:
                names = os.listdir(self.store)
            except OSError:
                names = []
            self._task_files = [(self.store / n, m.group(1)) for n in names for m in [TASK_TRACE_RE.fullmatch(n)] if m]
        out.extend(getattr(self, "_task_files", []))
        return out

    def poll_once(self) -> int:
        n = 0
        first = not self._seen_files
        for path, actor in self._files():
            try:
                size = path.stat().st_size
            except OSError:
                self._off.pop(path, None)
                continue
            off = self._off.get(path)
            if off is None:
                off = size if first else 0          # 시작할 때 있던 파일은 끝에서부터, 그 뒤에 생긴 파일은 처음부터
            elif size < off:
                off = 0                              # 회전/잘림
            if size == off:
                self._off[path] = off
                continue
            try:
                with open(path, "rb") as f:
                    f.seek(off)
                    data = f.read(min(size - off, 1 << 20))
            except OSError:
                continue
            cut = data.rfind(b"\n")
            if cut < 0:                              # 아직 줄이 끝나지 않았다
                if len(data) > MAX_LINE:
                    self._off[path] = off + len(data)
                continue
            self._off[path] = off + cut + 1
            for line in data[:cut].split(b"\n"):
                if not line or len(line) > MAX_LINE:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                p = pulse_from_record(rec, actor if actor != "brain" else None, self.clock())
                if p is None or not self._allow():
                    continue
                try:
                    self.emit(p)
                except Exception:  # noqa: BLE001
                    pass
                n += 1
        self._seen_files = True
        return n

    def _allow(self) -> bool:
        now = self.clock()
        if now - self._window_start >= 1.0:
            self._window_start, self._window_n = now, 0
        self._window_n += 1
        return self._window_n <= MAX_PER_S

    def start(self) -> None:
        def run():
            while not self._stop.wait(self.interval):
                try:
                    self.poll_once()
                except Exception:  # noqa: BLE001
                    pass
        self._thread = threading.Thread(target=run, daemon=True, name="pulse-tail")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
