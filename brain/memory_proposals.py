"""Sleep-time memory clean-up PROPOSALS (harness P5, Letta-style), pure functions, stdlib only.

The nightly dream calls propose() over the graph notes and turns the result into approval items
(memory-builder's quarantine format). Nothing here writes to the vault or changes a confirmed fact:
a proposal is only applied when the user approves it, by memory_graph's own executor (revertable).

Kinds:
  merge  two notes of the same type whose titles/aliases are near-duplicates (text_sim >= MERGE_SIM)
         or that alias each other; keep = the one with more valid facts
  split  a note with more than SPLIT_FACTS valid facts (hubs and monthly episode logs are exempt)
  stale  a valid fact older than STALE_DAYS on a note with importance <= STALE_IMPORTANCE that was not
         used in STALE_DAYS (preferences, decisions, people and hubs are never proposed as stale)

Proposal text carries note titles and fact ids only, never fact text, so an approval message
cannot smuggle note content anywhere.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re

MERGE_SIM = 0.85
SPLIT_FACTS = 40
STALE_DAYS = 180
STALE_IMPORTANCE = 0.3
MAX_PROPOSALS = 10
NEVER_STALE = {"preference", "decision", "person", "hub"}
NO_MERGE = {"person", "hub"}
USER_NOTE = {"사용자"}          # the user's own note never merges or goes stale
NO_SPLIT = {"hub"}
EPISODE_LOG = re.compile(r"^일지 \d{4}-\d{2}$")


def _days(date_s: str, today: dt.date) -> float:
    try:
        return max(0.0, (today - dt.date.fromisoformat(str(date_s)[:10])).days)
    except ValueError:
        return 0.0


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", str(s).lower())
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 1 else ({s} if s else set())


def text_sim(a: str, b: str) -> float:
    A, B = _bigrams(a), _bigrams(b)
    if not A or not B:
        return 0.0
    return len(A & B) / ((len(A) * len(B)) ** 0.5)


def _names(n) -> list[str]:
    return [n.title] + [a for a in n.aliases if a]


def _keep_key(n):
    """Which note survives a merge: more valid facts, then the older one, then the shorter id
    ("예시기업" over "예시기업-2")."""
    return (-len(n.valid), str(n.meta.get("valid_from") or "9999"), len(n.id), n.id)


def _reason(s: str) -> str:
    """memory-builder's contract: <= 80 chars, none of [ ] | < > # ^ (titles only, never fact text)."""
    return re.sub(r"[\[\]|<>#^]", "", s)[:80]


def _default_last_used():
    """memory_graph.last_used when available (frontmatter last_used, the usage sidecar, valid_from)."""
    try:
        import memory_graph
        return memory_graph.last_used
    except Exception:
        return lambda n, u: str(n.meta.get("last_used") or u.get(n.id) or n.meta.get("valid_from") or "")


def _pid(kind: str, *parts: str) -> str:
    return f"p-{kind}-" + hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:10]


def propose(notes: list, usage: dict, today, last_used=None) -> list[dict]:
    """-> [{id, kind, note_ids, fact_ids, keep, reason, score}] sorted by score, capped.
    today: dt.date or "YYYY-MM-DD" (memory_graph passes its today() string)."""
    if isinstance(today, str):
        today = dt.date.fromisoformat(today[:10])
    out: list[dict] = []
    # merge: an exact name/alias match merges across types (auto-typing often differs for the same
    # thing); a fuzzy match (>= MERGE_SIM) only within one type. Hubs never merge.
    cand = [n for n in notes if str(n.meta.get("type") or "") not in NO_MERGE
            and n.id not in USER_NOTE and n.title not in USER_NOTE][:2000]
    norm = lambda s: re.sub(r"\s+", "", str(s).lower())  # noqa: E731
    for i, a in enumerate(cand):
        for b in cand[i + 1:]:
            if a.id != b.id:
                same_type = str(a.meta.get("type") or "") == str(b.meta.get("type") or "")
                exact = bool({norm(x) for x in _names(a)} & {norm(y) for y in _names(b)})
                alias_hit = a.title in b.aliases or b.title in a.aliases
                sim = max(text_sim(x, y) for x in _names(a) for y in _names(b))
                if exact or alias_hit or (same_type and sim >= MERGE_SIM):
                    keep, drop = sorted((a, b), key=_keep_key)
                    out.append({"id": _pid("merge", *sorted((a.id, b.id))), "kind": "merge",
                                "note_ids": [keep.id, drop.id], "fact_ids": [], "keep": keep.id,
                                "reason": _reason(f"'{drop.title}'을(를) '{keep.title}'에 합치기 (이름 유사도 {sim:.2f})"),
                                "score": round(0.5 + 0.5 * min(1.0, sim if not exact else 1.0), 3)})
    # split
    for n in notes:
        t = str(n.meta.get("type") or "")
        if t in NO_SPLIT or EPISODE_LOG.match(n.title) or len(n.valid) <= SPLIT_FACTS:
            continue
        out.append({"id": _pid("split", n.id, str(len(n.valid))), "kind": "split", "note_ids": [n.id], "fact_ids": [],
                    "keep": n.id, "reason": _reason(f"'{n.title}' 사실 {len(n.valid)}개: 주제별로 나누기"),
                    "score": round(0.3 + 0.4 * min(1.0, len(n.valid) / (SPLIT_FACTS * 3)), 3)})
    # stale
    lu = last_used or _default_last_used()
    for n in notes:
        t = str(n.meta.get("type") or "")
        if t in NEVER_STALE or n.importance() > STALE_IMPORTANCE or n.id in USER_NOTE or n.title in USER_NOTE:
            continue
        used = lu(n, usage)
        if used and _days(used, today) < STALE_DAYS:
            continue
        old = [f for f in n.valid if _days(f.frm, today) >= STALE_DAYS]
        if old:
            out.append({"id": _pid("stale", n.id, *sorted(f.fid for f in old)), "kind": "stale", "note_ids": [n.id],
                        "fact_ids": sorted(f.fid for f in old)[:20], "keep": n.id,
                        "reason": _reason(f"'{n.title}'의 오래된 사실 {len(old)}개를 지난 사실로 옮기기 ({STALE_DAYS}일 넘게 안 씀)"),
                        "score": round(0.2 + 0.3 * min(1.0, len(old) / 20), 3)})
    out.sort(key=lambda p: (-p["score"], p["id"]))
    return out[:MAX_PROPOSALS]
