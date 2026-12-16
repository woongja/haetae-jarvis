"""Opt-in latency and usage accounting. Never serialize a request or stream event."""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import gzip
import json
import math
import os
import re
import stat
import statistics
import time
import uuid
import zlib
from pathlib import Path

LOG = "latency.jsonl"
PATHS = ("fastpath", "brain", "task")
TOKENS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
MODEL = re.compile(r"(?:claude-)?(?:haiku|sonnet|opus|fable)(?:-[0-9]+)*(?:\[1m\])?")
_current = contextvars.ContextVar("turn_measurement", default=None)


def enabled(directory):
    try:
        return (directory / "stats.enabled").is_file()
    except OSError:
        return False


def _counts(usage):
    if not isinstance(usage, dict):
        return {}
    return {k: usage[k] for k in TOKENS if type(usage.get(k)) is int and 0 <= usage[k] < 2**63}


class Sample:
    def __init__(self, start, task_id=None):
        self.start, self.first = start, None
        self.path = "task" if task_id else "fastpath"
        self.id = (task_id if isinstance(task_id, str) and re.fullmatch(r"t-[0-9]{8}-[0-9]{6}(-[0-9]{1,3})?", task_id)
                   else uuid.uuid4().hex)
        self.model = self.effort = "none"
        self.totals = {}
        self.messages = {}
        self.partial = {}

    def model_info(self, model, effort):
        if self.path != "task":
            self.path = "brain"
        self.model = model if isinstance(model, str) and len(model) <= 64 and MODEL.fullmatch(model) else "unknown"
        self.effort = effort if effort in ("low", "medium", "high", "xhigh", "max") else "unknown"

    def observe(self, ev, now):
        if not isinstance(ev, dict) or ev.get("parent_tool_use_id"):
            return
        kind = ev.get("type")
        if kind == "stream_event":
            inner = ev.get("event")
            if not isinstance(inner, dict):
                return
            if inner.get("type") == "message_start":
                msg = inner.get("message")
                if isinstance(msg, dict):
                    self.partial = _counts(msg.get("usage"))
            elif inner.get("type") == "message_delta":
                self.partial.update(_counts(inner.get("usage")))
            elif inner.get("type") == "content_block_delta":
                delta = inner.get("delta")
                if isinstance(delta, dict) and any(delta.get(k) for k in ("text", "thinking", "partial_json")):
                    self.first = self.first or now
        elif kind == "assistant":
            msg = ev.get("message")
            if isinstance(msg, dict):
                model = msg.get("model")
                if isinstance(model, str) and len(model) <= 64 and MODEL.fullmatch(model):
                    self.model = model
                if msg.get("content"):
                    self.first = self.first or now
                # Multiple content blocks can repeat the same message's usage.
                mid = msg.get("id")
                counts = _counts(msg.get("usage"))
                if counts:
                    self.messages[mid if isinstance(mid, str) else len(self.messages)] = counts
        elif kind == "result":
            if ev.get("result"):
                self.first = self.first or now
            counts = _counts(ev.get("usage"))
            cost = ev.get("total_cost_usd")
            if type(cost) in (float, int) and 0 <= cost < 1e9:
                counts["cost_usd"] = cost
            self._flush(counts)

    def _flush(self, counts):
        # Prefer the top-level result (includes worker usage). Fall back to message counts.
        if not self.messages and self.partial:
            self.messages[0] = self.partial
        self.partial = {}
        for k in TOKENS:
            if k not in counts and any(k in m for m in self.messages.values()):
                counts[k] = sum(m.get(k, 0) for m in self.messages.values())
        self.messages.clear()
        for k, n in counts.items():
            self.totals[k] = self.totals.get(k, 0) + n

    def finish(self, directory, end):
        if not enabled(directory) or any(type(t) not in (float, int, type(None)) for t in (self.start, self.first, end)):
            return
        self._flush({})
        row = {"id": self.id, "path": self.path, "start": self.start, "end": end,
               "first_token": end if self.path == "fastpath" else self.first,
               "model": self.model, "effort": self.effort, **self.totals}
        try:
            line = (json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n").encode()
            fd = os.open(directory / LOG, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid():
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    os.fchmod(fd, 0o600)
                    os.write(fd, line)
            finally:
                os.close(fd)
        except (OSError, ValueError, TypeError):
            pass  # a missing metric must never change execution or approval


@contextlib.contextmanager
def turn(directory, start=None):
    """One sample across a queued request, retries and screen follow-up. Also covers standalone turns."""
    active = _current.get()
    if active or not enabled(directory):
        yield active
        return
    sample = Sample(start or time.time())
    token = _current.set(sample)
    try:
        yield sample
    finally:
        _current.reset(token)
        sample.finish(directory, time.time())


def _rows(directory):
    for path in [directory / LOG, *directory.glob(LOG + ".[0-9]*.gz")]:
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            with (gzip.open if path.suffix == ".gz" else open)(path, "rb") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                        if (isinstance(r, dict) and r.get("path") in PATHS
                                and all(type(r.get(k)) in (float, int) and 0 < r[k] < 1e11 for k in ("start", "end"))
                                and r["start"] <= r["end"]):
                            yield r
                    except (ValueError, RecursionError):
                        continue
        except (OSError, EOFError, zlib.error):
            continue


def _latency(values):
    if not values:
        return "—"
    values.sort()
    return f"{statistics.median(values)*1000:.1f}/{values[math.ceil(.9*len(values))-1]*1000:.1f}"


def summary(directory, now=None):
    if not enabled(directory):
        return "측정 꺼짐 (stats.enabled 없음)"
    now = now or time.time()
    rows = [r for r in _rows(directory) if 0 <= now - r["end"] <= 7 * 86400]
    lines = ["기간 경로 건수  전체 중앙값/p90(ms)  첫 토큰 중앙값/p90(ms)  보고된 비용(USD)"]
    for label, days in (("24h", 1), ("7d", 7)):
        for path in PATHS:
            group = [r for r in rows if r["path"] == path and now - r["end"] <= days * 86400]
            full = _latency([r["end"] - r["start"] for r in group])
            first = _latency([r["first_token"] - r["start"] for r in group
                              if type(r.get("first_token")) in (float, int) and r["start"] <= r["first_token"] <= r["end"]])
            costs = [r["cost_usd"] for r in group if type(r.get("cost_usd")) in (float, int) and 0 <= r["cost_usd"] < 1e9]
            usd = f"{sum(costs):.5f} ({len(costs)}건)" if costs else "—"
            lines.append(f"{label} {path} {len(group)}  {full}  {first}  {usd}")
    return "\n".join(lines)


if __name__ == "__main__":
    print(summary(Path.home() / ".openjarvis" / "brain"))
