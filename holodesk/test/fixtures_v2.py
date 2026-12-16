"""tasks_live schema 2 합성 픽스처 (화면/테스트용). 작업마다 agents[] 와 global 구역이 있다."""
import json


def agent(i, role, status, current="", steps=0, model="claude-haiku-5-5", recent=None):
    return {"id": f"a{i}", "role": role, "status": status, "current": current, "steps": steps, "model": model, "recent": recent or [], "description": "모라텍 회사 정보 수집" if role == "collector" else ""}


def task(tid, title, status, agents, summary="", elapsed=60, exported=None):
    main = {"id": "main", "role": "orchestrator", "status": "running" if status in ("running", "queued", "needs_confirm") else status if status in ("done", "failed") else "done",
            "model": "claude-sonnet-5-5", "steps": 2, "current": "보조 에이전트 작업 중" if status == "running" else "", "recent": [], "description": ""}
    agents = [main] + agents
    return {"id": tid, "title": title, "summary": summary, "status": status, "status_ko": "", "elapsed_s": elapsed,
            "steps": sum(a["steps"] for a in agents), "current": "", "recent": [], "exported": exported or [], "agents": agents}


def one():
    return {"schema": 2, "tasks": [task("t-1", "모라텍 회사 조사", "running", [
        agent(1, "collector", "running", "웹 검색: 모라텍 회사 정보", 5, "haiku", ["웹 검색: 모라텍", "페이지 읽는 중: moratech.example"]),
        agent(2, "writer", "queued", "", 0, "claude-sonnet-5-5")], "공개 자료로 회사 개요 정리", 95)],
        "global": {"running": 1, "queued": 0, "needs_confirm": 0, "brain_state": "thinking", "session_token_pct": 12.5}}


def three():
    return {"schema": 2, "tasks": [
        task("t-1", "모라텍 회사 조사", "running", [agent(1, "collector", "running", "웹 검색: 모라텍 회사 정보", 5), agent(2, "writer", "queued", "", 0, "claude-sonnet-5-5")], "공개 자료로 회사 개요 정리", 95),
        task("t-2", "보고서 아이디어 정리", "running", [agent(3, "analyst", "running", "자료 분석 중", 3, "claude-opus-5-5"), agent(4, "writer", "done", "", 4, "claude-sonnet-5-5")], "이번 주 주제 3개", 40),
        task("t-3", "논문 요약", "queued", [agent(5, "deep", "queued", "", 0, "claude-fable-5-2")], "arXiv 3편", 0)],
        "global": {"running": 2, "queued": 1, "needs_confirm": 0, "brain_state": "thinking", "session_token_pct": 12.5}}


def confirm():
    t = three()
    t["tasks"].insert(0, task("t-9", "항공권 가격 확인", "needs_confirm", [agent(9, "web-fetch", "waiting", "", 6, "haiku")], "다음 주 부산행 가격 비교", 64))
    t["global"] = {"running": 2, "queued": 1, "needs_confirm": 1, "brain_state": "idle", "session_token_pct": 12.5}
    return t


def stress():
    """8개 작업 / 20개 에이전트."""
    roles = ["collector", "writer", "analyst", "deep", "web-fetch"]
    tasks, n = [], 0
    for i in range(8):
        k = 3 if i < 4 else 2
        ags = []
        for j in range(k):
            n += 1
            ags.append(agent(n, roles[(i + j) % 5], "running" if (i + j) % 3 else "done" if j else "queued", f"작업 {i + 1}-{j + 1} 진행", (i + 1) * (j + 2), ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"][j % 3]))
        st = "needs_confirm" if i == 2 else "queued" if i == 7 else "running"
        tasks.append(task(f"t-{i + 1}", f"작업 {i + 1}: 자료 조사와 정리", st, ags, f"요약 {i + 1}", 30 * (i + 1)))
    assert n == 20
    return {"schema": 2, "tasks": tasks, "global": {"running": 6, "queued": 1, "needs_confirm": 1, "brain_state": "thinking", "session_token_pct": 41.0}}


if __name__ == "__main__":
    print(json.dumps(stress(), ensure_ascii=False)[:200])
