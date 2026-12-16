#!/usr/bin/env python3
"""Add a new 자비스 domain tag (folder template + index line + Home link).

Domains are plain tags since 2026-12-05: there are no domain lead agents. A task started with
<task domain="<name>"> reads this domain's guide and memory, and its memory candidates go to
this domain's quarantine. Only the brain daemon writes domain memory (approve flow).

Usage:
  add_domain.py <name> "<한글 이름>" "<한 줄 설명>"
  e.g. add_domain.py research "연구" "연구: 논문, 실험, 아이디어"

Creates (never overwrites existing files):
  workspace/domains/<name>/CLAUDE.md               domain guide (user edits; tasks read it)
  workspace/domains/<name>/memory/{facts,decisions,active-projects,quarantine}.md
  workspace/domains/<name>/knowledge/index.md      notes
and appends one line to workspace/memory/index.md and a link to workspace/Home.md.
Task folders are always workspace/tasks/<id>/ (brain/tasks.py). A running brain session sees the
new tag after its next restart/rotation (index.md is loaded at session start).
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from brain import _Locked  # noqa: E402  same lock files as the daemon

WS = Path(__file__).resolve().parents[1] / "brain/workspace"
TODAY = dt.date.today().isoformat()


def fm(**kw) -> str:
    lines = ["---"]
    for k, v in kw.items():
        lines.append(f"{k}: {v}")
    lines.append("---\n")
    return "\n".join(lines)


def write_new(path: Path, body: str, created: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as f:
            f.write(body)
        created.append(str(path.relative_to(WS)))
    except FileExistsError:
        pass


def memory_file(kind: str, name: str, title: str, intro: str, trust: str = "confirmed") -> str:
    return (fm(type=kind, domain=name, source_task="[]", created=TODAY, updated=TODAY,
               trust=trust)
            + f"# {title}\n\n{intro}\n\n")


def domain_claude(name: str, label: str, desc: str) -> str:
    return (fm(type="domain-guide", domain=name, source_task="[]", created=TODAY,
               updated=TODAY, trust="confirmed")
            + f"""# {label} 도메인 지침

{desc}

> 이 파일은 사용자가 채운다. `domain="{name}"` 태그가 붙은 작업 오케스트레이터가 먼저 읽는다.

## 목표
- TODO: 이 도메인에서 이루고 싶은 것

## 규칙과 선호
- TODO: 형식, 말투, 피해야 할 것

## 참고 링크
- 기억 허브: [[{name} 기록]] (확정 기억은 `domains/{name}/memory/notes/`의 노트, [[링크]]로 이어짐)
- 승인 대기: `domains/{name}/memory/quarantine/` (승인 전에는 사실이 아님)
- 지식 노트: [[domains/{name}/knowledge/index|지식 노트]]
""")


def add_domain(name: str, label: str, desc: str) -> list[str]:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", name):
        raise SystemExit("name must be lowercase letters/digits/-")
    created: list[str] = []
    d = WS / "domains" / name
    write_new(d / "CLAUDE.md", domain_claude(name, label, desc), created)
    write_new(d / "memory" / "facts.md",
              memory_file("facts", name, f"{label} — 사실", "형식: `- YYYY-MM-DD [[작업ID]] 사실`"), created)
    write_new(d / "memory" / "decisions.md",
              memory_file("decisions", name, f"{label} — 결정 기록", "형식: `- YYYY-MM-DD [[작업ID]] 결정 — 이유`"), created)
    write_new(d / "memory" / "active-projects.md",
              memory_file("active-projects", name, f"{label} — 진행 중 프로젝트",
                          "형식: `- [ ] 프로젝트 — 상태 ([[작업ID]])`, 끝나면 `- [x]`"), created)
    write_new(d / "memory" / "quarantine.md",
              memory_file("quarantine", name, f"{label} — 승인 대기 (외부 출처)",
                          "작업이 남긴 사실·결정 후보(`#사실`, `#결정`, 웹·에이전트를 쓴 작업이면 `#외부`). 데몬만 쓴다. 사용자가 승인하면 데몬이 facts.md나 decisions.md로 옮긴다.",
                          trust="quarantined"), created)
    (d / "memory" / "notes").mkdir(parents=True, exist_ok=True)   # graph memory notes (daemon writes)
    write_new(d / "knowledge" / "index.md",
              memory_file("knowledge-index", name, f"{label} — 지식 노트", "주제별 노트를 [[링크]]로 모은다."), created)

    index = WS / "memory" / "index.md"
    line = (f"- **{label}** (`{name}`): {desc} → "
            f"[[{name} 기록|기억]] · [[domains/{name}/CLAUDE|지침]]\n")
    with _Locked(index):
        text = index.read_text(encoding="utf-8")
        if f"(`{name}`)" not in text:
            marker = "## 도메인\n"
            text = text.replace(marker, marker + line, 1) if marker in text else text + line
            index.write_text(text, encoding="utf-8")
            created.append("memory/index.md (+1 line)")
    home = WS / "Home.md"
    link = f"- [[domains/{name}/CLAUDE|{label}]] — {desc}\n"
    with _Locked(home):
        htext = home.read_text(encoding="utf-8")
        if link not in htext:
            marker = "## 도메인\n"
            htext = htext.replace(marker, marker + link, 1) if marker in htext else htext + link
            home.write_text(htext, encoding="utf-8")
            created.append("Home.md (+1 link)")
    return created


if __name__ == "__main__":
    if len(sys.argv) != 4:
        print(__doc__)
        sys.exit(2)
    for c in add_domain(*sys.argv[1:]):
        print("created", c)
