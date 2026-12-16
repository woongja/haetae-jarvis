"""자비스 self-control by voice: the brain ends an answer with <ctl op="..." .../> and the daemon runs it.

    <ctl op="task.cancel" id="t-…"/>   <ctl op="task.cancel" last="1"/>   <ctl op="task.cancel" all="1"/>
    <ctl op="task.retry"/>  <ctl op="task.status"/>  <ctl op="task.show" last="1"/>
    <ctl op="result.list"/>  <ctl op="result.open" last="1"/>  <ctl op="result.reveal" name="…"/>  <ctl op="result.delete" name="…"/>
    <ctl op="reminder.add" at="YYYY-MM-DDTHH:MM" reason="…"/>  <ctl op="reminder.list"/>
    <ctl op="reminder.cancel" id="…"/>  <ctl op="reminder.snooze" id="…" minutes="10"/>
    <ctl op="callreq.list"/>  <ctl op="callreq.clear"/>  <ctl op="approval.list"/>
    <ctl op="memory.quarantine"/>  <ctl op="memory.forget" text="…"/>  <ctl op="memory.about" topic="…"/>
    <ctl op="holo.mute" on="1"/>  <ctl op="holo.hands" on="0"/>  <ctl op="holo.stop"/>
    <ctl op="sys.status"/>  <ctl op="sys.rotate"/>  <ctl op="sys.incidents"/>  <ctl op="sys.fix"/>
    (<task_cancel id="…"/> / <task_cancel last="1"/> are accepted as aliases of task.cancel.)

Safety: user turns run everything; tainted turns (mail/web/task output in context, incl. the 1-turn
window) run read-only ops only, mutating ops (and result.reveal, which pops Finder) are refused with
a fixed line. Destructive ops are recoverable: result.delete moves to ~/.Trash, memory.forget keeps the
fact as a past fact, task.cancel keeps the record and "다시 해" (task.retry) restarts a cancelled task. Approvals (tasks, payments, quarantined memory) are never done by voice: SMS code, verified
phone call or CLI only (an injected brain must not approve or promote anything).
Each op returns a short Korean line that the daemon appends to the spoken answer (fixed text, no
page/mail content except task result summaries, which are already data from the user's own task).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import turn_control

TAG = re.compile(r"<ctl\b(?P<attrs>[^>]*?)/?>(?:\s*</ctl\s*>)?", re.S)
ALIAS = re.compile(r"<task_cancel\b(?P<attrs>[^>]*?)/?>(?:\s*</task_cancel\s*>)?", re.S)
CLOSE = re.compile(r"</(ctl|task_cancel)\s*>")
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
MAX_PER_TURN = 5
READ_ONLY = {"shortcut.list", "task.status", "task.list", "task.show", "result.list", "reminder.list", "callreq.list",
             "approval.list", "memory.quarantine", "memory.about", "sys.status",
             "sys.incidents"}
MUTATING = {"dev.merge", "task.cancel", "task.retry", "task.resume", "result.open", "result.reveal", "result.delete", "reminder.add", "reminder.cancel",
            "reminder.snooze", "callreq.clear", "memory.forget", "holo.mute", "holo.hands", "holo.stop", "sys.rotate",
            "sys.fix"}
# runs on tainted turns too: the only input it acts on is the domain stored in the task record
RECORD_BOUND = {"browser.login", "shortcut.run"}   # shortcut.run: tainted turns always confirm (shortcuts.py)
LOGIN_COOLDOWN_S = 60
_LOGIN_OPENED: dict[str, float] = {}   # task id -> last login-window open (process-wide)
OPS = READ_ONLY | MUTATING | RECORD_BOUND
TAINT_NOTE = "그 조작은 아직 하지 않았어요. 하시려면 한 번 더 말씀해 주세요."
HOLO_STATE = Path.home() / ".openjarvis" / "holodesk.json"
TRASH = Path.home() / ".Trash"


def strip_tags(text: str) -> str:
    return CLOSE.sub("", ALIAS.sub("", TAG.sub("", text or "")))


def parse(raw: str) -> list[dict]:
    out = []
    for m in TAG.finditer(raw or ""):
        a = dict(ATTR.findall(m.group("attrs")))
        if a.get("op") in OPS:
            out.append(a)
    for m in ALIAS.finditer(raw or ""):
        a = dict(ATTR.findall(m.group("attrs")))
        a["op"] = "task.cancel"
        out.append(a)
    return out[:MAX_PER_TURN]


def _clean(s, n=60) -> str:
    import callreq
    return callreq.sanitize(str(s or ""))[:n]


class Ctl:
    """Executes ops against the live daemon (brain), tasks, reminders, callreq, memory, Holodesk."""

    def __init__(self, brain=None, log=print, runner=None, holo_post=None, spawn=None):
        self.brain = brain
        self.spawn = spawn or (lambda argv: subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                             stderr=subprocess.DEVNULL, start_new_session=True))
        self.log = log
        self.runner = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=10))
        self.holo_post = holo_post or self._holo_post
        self._detail = ""
        self._login_opened = False   # one login-window open per turn (one Ctl per turn)

    # -- entry --------------------------------------------------------------------
    def handle(self, raw: str, tainted: bool, user_text: str = "") -> list[dict]:
        results = []
        for a in parse(raw):
            turn_control.check()
            op = a["op"]
            if tainted and op in MUTATING:
                self.log(f"ctl {op} refused: tainted turn")
                results.append({"op": op, "ok": False, "say": TAINT_NOTE, "tainted": True})
                continue
            self._detail = ""
            self._tainted = tainted
            try:
                ok, say = getattr(self, "op_" + op.replace(".", "_"))(a, user_text)
            except Exception as exc:  # never break a turn
                ok, say = False, "그 조작을 하다 문제가 생겼어요."
                self.log(f"ctl {op} failed: {type(exc).__name__}: {exc}")
            # destructive ops name their target in the log (audit trail for a wrong voice command)
            self.log(f"ctl {op} {'ok' if ok else 'not done'}" + (f" {self._detail}" if self._detail else ""))
            results.append({"op": op, "ok": ok, "say": say})
        return results

    # -- tasks ---------------------------------------------------------------------
    def _tasks(self):
        import tasks
        return tasks

    def _mgr(self):
        return self.brain.tasks if self.brain is not None else self._tasks().Manager(log=self.log)

    def _active(self):
        T = self._tasks()
        return [r for r in T.load_all() if r["status"] in ("running", "queued", "needs_confirm", "awaiting_approval")]

    def op_task_cancel(self, a, _):
        T = self._tasks()
        if a.get("all") == "1":
            targets = self._active()
        elif a.get("last") == "1":
            act = self._active()
            targets = act[-1:] if act else []
        else:
            r = T.load(a.get("id", ""))
            targets = [r] if r else []
        if not targets:
            return False, "취소할 작업이 없어요."
        done, ids = [], []
        for r in targets:
            turn_control.check()
            ok, _ = self._mgr().cancel(r["id"])
            if ok:
                done.append(_clean(r["title"], 30))
                ids.append(f"{r['id']}:{_clean(r['title'], 30)}")
        self._detail = "targets=" + ",".join(ids)
        return bool(done), (f"작업 {', '.join(done)} 취소했어요." if done else "그 작업은 이미 끝났어요.")

    def op_task_retry(self, a, _):
        T = self._tasks()
        # cancelled included: a wrong voice cancel is undone by "다시 해"; the most recently ended one
        bad = [r for r in T.load_all() if not r.get("ctl_review") and r["status"] in ("failed", "timeout", "interrupted", "cancelled",
                                                           "login_required", "partial")]
        if not bad:
            return False, "다시 할 실패하거나 취소한 작업이 없어요."
        r = max(bad, key=lambda x: (x.get("ended") or x.get("created") or 0))
        if r.get("cancel_reason") == "estop":
            return False, "긴급 정지한 작업이에요. 새 작업으로 요청해 주세요."
        self._detail = f"from={r['id']}"
        spec = {k: r.get(k) for k in ("title", "body", "domain", "profile", "save", "summary", "model", "effort")}
        spec["sites"] = r.get("sites") or []
        spec["apps"] = ",".join(r.get("apps") or [])   # sealed bundle ids; re-resolved against today's allowlist
        spec["retry_of"] = r["id"]
        spec["title_note"], spec["hud_block"] = bool(r.get("title_note")), bool(r.get("hud_block"))   # daemon marks carry over
        if r.get("project"):
            spec["project"] = r["project"]
        deferred = T.harness.read_defer(r["id"], T.STORE) or {}
        spec["strict_body"] = bool(r.get("strict_body") or r.get("inbox") or r.get("external_read")
                                   or deferred.get("strict_body") or T.gworkspace.external_read(r["id"], T.STORE)
                                   or any(a.get("task_id") == r["id"] and a.get("strict_body")
                                          for a in T.load_approvals()))
        spec["tainted"] = bool(r.get("tainted") or spec["strict_body"])
        # Screen tasks keep user attribution but stay tainted. Watch's narrower
        # tool set is only available to the daemon's watch tick.
        origin = r.get("origin", "")
        src = r.get("source")
        if src == "watch":
            return False, "자동 감시 작업은 다시 시작할 수 없어요."
        if src not in ("user", "work", "mail") or (src == "user" and spec["tainted"] and origin != "screen"):
            src = "work"
        new = self._mgr().submit(spec, source=src, origin=origin)
        return bool(new), (f"'{_clean(r['title'], 30)}' 다시 시작했어요." if new else "대기 작업이 많아 지금은 못 넣었어요.")

    def op_browser_login(self, a, _):
        """Open the dedicated Chrome profile at https://<domain>/ for a task stopped at a login/CAPTCHA
        wall. The domain comes ONLY from that task's record (set by the daemon from the controller's
        marker); any domain/url in the brain's tag is ignored."""
        T = self._tasks()
        if a.get("id"):
            r = T.load(a.get("id", ""))
            cands = [r] if r else []
        else:
            cands = sorted((x for x in T.load_all() if x.get("status") == "login_required"),
                           key=lambda x: x.get("ended") or 0)[-1:]
        r = cands[0] if cands else None
        if not r or r.get("status") != "login_required":
            return False, "로그인이 필요한 작업이 없어요."
        dom = (r.get("login") or {}).get("domain", "")
        if not T.login_domain_ok(dom, r):
            return False, "어느 사이트인지 확인되지 않아 열지 않았어요. Mac에서 haetae browser login 사이트주소 로 열 수 있어요."
        import browser_gate as G
        now = time.time()
        if self._login_opened or now - _LOGIN_OPENED.get(r["id"], 0) < LOGIN_COOLDOWN_S:
            return False, "로그인 창은 방금 열었어요. 열린 창에서 로그인해 주세요."
        if G.chrome_using_profile():
            return False, "자비스 전용 Chrome이 이미 쓰이고 있어요. 작업이나 창이 끝난 뒤 다시 말씀해 주세요."
        G.PROFILE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._login_opened = True
        _LOGIN_OPENED[r["id"]] = now   # pgrep misses a Chrome that is still starting: one open per turn + cooldown
        res = self.runner(G.login_argv(dom))
        self._detail = f"task={r['id']} domain={dom}"
        ok = getattr(res, "returncode", 0) == 0
        return ok, (f"{dom} 로그인 창을 열었어요. 로그인하고 창을 닫은 뒤 '다시 해줘'라고 하세요." if ok
                    else "로그인 창을 열지 못했어요.")

    def op_task_resume(self, a, _):
        """One resume of a timed-out/interrupted task (harness P3). User tasks queue; mail/work tasks
        get an SMS code approval first (tasks.request_resume decides)."""
        T = self._tasks()
        if a.get("id"):
            r = T.load(a.get("id", ""))
        else:
            cands = [x for x in T.load_all() if x.get("status") in ("timeout", "interrupted")]
            r = max(cands, key=lambda x: x.get("ended") or 0) if cands else None
        if not r:
            return False, "이어서 할 작업이 없어요."
        ok, msg = T.request_resume(r["id"], via="holodesk")
        self._detail = f"task={r['id']} result={_clean(msg, 40)}"
        title = _clean(r.get("title", ""), 30)
        if not ok:
            return False, f"'{title}'은(는) 이어서 할 수 없어요."
        if msg.startswith("approval"):
            return True, f"'{title}' 이어서 하려면 문자로 온 코드로 승인해 주세요."
        return True, f"'{title}' 이어서 시작했어요."

    def op_shortcut_list(self, a, _):
        import shortcuts
        names = shortcuts.list_names(runner=self.runner)
        allow = shortcuts.load_allow()
        if not names:
            return True, "단축어를 찾지 못했어요."
        ok = [n for n in names if shortcuts.find(n, allow)]
        line = f"단축어 {len(names)}개가 있어요. 자비스가 실행할 수 있는 건 {', '.join(_clean(n, 20) for n in ok[:5]) or '아직 없어요'}."
        return True, line

    def op_shortcut_run(self, a, _):
        import shortcuts
        r = shortcuts.run(a.get("name", ""), tainted=bool(getattr(self, "_tainted", False)), log=self.log)
        self._detail = f"name={_clean(a.get('name', ''), 40)} pending={bool(r.get('pending'))}"
        return bool(r.get("ok") or r.get("pending")), r["say"]

    def op_dev_merge(self, a, _):
        """Merge request for a finished dev task: never merges here; creates the approval (SMS code or
        voice read-back of the diff stat). The HUD click path cannot approve it."""
        T = self._tasks()
        tid = a.get("id", "")
        if not tid:
            cands = [r for r in T.load_all() if r.get("profile") == "dev" and (r.get("dev") or {}).get("state") == "unmerged"]
            tid = max(cands, key=lambda r: r.get("ended") or 0)["id"] if cands else ""
        r = self._mgr().request_dev_merge(tid)
        self._detail = f"task={tid}"
        return r["ok"], r["say"]

    def op_task_status(self, a, _):
        act = self._active()
        if not act:
            return True, "진행 중인 작업은 없어요."
        T = self._tasks()
        parts = [f"{_clean(r['title'], 24)} {T.STATUS_KO.get(r['status'], r['status'])}" for r in act[:4]]
        return True, f"작업 {len(act)}개: " + ", ".join(parts) + "."

    op_task_list = op_task_status

    def op_task_show(self, a, _):
        T = self._tasks()
        r = T.load(a.get("id", "")) if a.get("id") else None
        if r is None:
            fin = [x for x in T.load_all() if x["status"] in T.FINAL]
            r = fin[-1] if fin else None
        if r is None:
            return False, "보여 드릴 작업 결과가 없어요."
        ex = T.result_excerpt(r, limit=400)
        first = " ".join(l.strip() for l in ex.splitlines()[:3] if l.strip())[:200]
        return True, f"'{_clean(r['title'], 30)}' 결과: {_clean(first, 200) or '요약이 없어요'}"

    # -- results ---------------------------------------------------------------------
    def _results(self) -> list[Path]:
        d = self._tasks().EXPORT_DIR
        if not d.is_dir():
            return []
        return sorted((p for p in d.iterdir() if p.is_file() and not p.name.startswith(".")),
                      key=lambda p: p.stat().st_mtime, reverse=True)

    def _pick(self, a) -> Path | None:
        files = self._results()
        if a.get("last") == "1" or not a.get("name"):
            return files[0] if files else None
        name = a["name"].strip()
        hit = [p for p in files if p.name == name] or [p for p in files if name and name in p.name]
        return hit[0] if len(hit) == 1 else None

    def op_result_list(self, a, _):
        files = self._results()[:5]
        if not files:
            return True, "Haetae Results 폴더가 비어 있어요."
        return True, "최근 결과: " + ", ".join(_clean(p.name, 50) for p in files) + "."

    def _mac(self, action, path, tainted=False):
        import macactions
        raw = f'<mac action="{action}" path="{path}"/>'
        r = macactions.handle(raw, tainted, log=self.log, runner=self.runner)
        return bool(r and r[0]["ok"])

    def op_result_open(self, a, _):
        p = self._pick(a)
        if not p:
            return False, "그 결과 파일을 못 찾았어요."
        ok = self._mac("open_path", p)
        return ok, (f"{_clean(p.name, 50)} 열었어요." if ok else "그 파일 형식은 열 수 없어서 Finder에서 보여 드릴게요." if self._mac("reveal", p) else "열지 못했어요.")

    def op_result_reveal(self, a, _):
        p = self._pick(a)
        if not p:
            return False, "그 결과 파일을 못 찾았어요."
        ok = self._mac("reveal", p, tainted=False)
        return ok, (f"Finder에서 {_clean(p.name, 50)} 보여 드렸어요." if ok else "보여 드리지 못했어요.")

    def op_result_delete(self, a, _):
        p = self._pick(a)
        if not p:
            return False, "지울 결과 파일을 하나로 못 정했어요. 이름을 말씀해 주세요."
        TRASH.mkdir(exist_ok=True)
        dest = TRASH / p.name
        n = 2
        while dest.exists():
            dest = TRASH / f"{p.stem} {n}{p.suffix}"
            n += 1
        shutil.move(str(p), str(dest))
        self._detail = f"name={_clean(p.name, 80)} trash={_clean(dest.name, 80)}"
        return True, f"{_clean(p.name, 50)} 휴지통으로 옮겼어요. 휴지통에서 되돌릴 수 있어요."

    # -- reminders ---------------------------------------------------------------------
    def op_reminder_add(self, a, _):
        import reminders
        item, why = reminders.add(a.get("at", ""), a.get("reason", ""), source="user")
        if not item:
            return False, f"알림을 못 넣었어요({_clean(why, 40)})."
        reminders.write_views(reminders.all_items())
        return True, f"{reminders.pretty_at(item['at'])}에 '{_clean(item['reason'], 30)}' 알려 드릴게요."

    def op_reminder_list(self, a, _):
        import reminders
        pend = reminders.pending()
        if not pend:
            return True, "예약된 알림이 없어요."
        return True, "알림: " + ", ".join(f"{reminders.pretty_at(i['at'])} {_clean(i['reason'], 20)}" for i in pend[:5]) + "."

    def op_reminder_cancel(self, a, _):
        import reminders
        rid = a.get("id", "")
        if a.get("last") == "1":
            pend = reminders.pending()
            rid = pend[-1]["id"] if pend else ""
        hit = reminders.cancel(rid)
        if hit:
            reminders.write_views(reminders.all_items())
        return bool(hit), (f"'{_clean(hit['reason'], 30)}' 알림 취소했어요." if hit else "그 알림을 못 찾았어요.")

    def op_reminder_snooze(self, a, _):
        import reminders
        try:
            minutes = max(1, min(24 * 60, int(a.get("minutes") or 10)))
        except ValueError:
            minutes = 10
        items = reminders.all_items()
        rid = (a.get("id") or "").lower()
        now = reminders.now_kst()
        recent = [i for i in items if (not rid or i["id"].startswith(rid)) and i.get("status") in ("pending", "fired")]
        if not recent:
            return False, "미룰 알림이 없어요."
        it = recent[-1]
        if it.get("status") == "pending":
            reminders.cancel(it["id"])
        new, why = reminders.add(reminders.fmt_at(now + dt.timedelta(minutes=minutes)), it["reason"], source="user")
        reminders.write_views(reminders.all_items())
        return bool(new), (f"'{_clean(it['reason'], 30)}' {minutes}분 뒤로 미뤘어요." if new else "미루지 못했어요.")

    # -- call requests / approvals --------------------------------------------------------
    def op_callreq_list(self, a, _):
        import callreq
        p = callreq.pending()
        if not p:
            return True, "대기 중인 통화 요청이 없어요."
        return True, "통화 요청: " + ", ".join(_clean(i["reason"], 30) for i in p[:5]) + "."

    def op_callreq_clear(self, a, _):
        import callreq
        p = callreq.pending()
        callreq.mark_delivered([i["id"] for i in p])
        return True, f"통화 요청 {len(p)}건을 정리했어요."

    def op_approval_list(self, a, _):
        items = self._tasks().pending_confirm()
        if not items:
            return True, "승인을 기다리는 것은 없어요."
        return True, ("승인 대기: " + ", ".join(f"{i['short_id']} {_clean(i['title'], 30)}" for i in items)
                      + ". 항목에 따라 문자 답장이나 전화 등 가능한 승인 방법이 달라요.")

    # -- memory --------------------------------------------------------------------------
    def op_memory_quarantine(self, a, _):
        import brain as B
        q = B.quarantine_entries()
        if not q:
            return True, "승인을 기다리는 기억 후보는 없어요."
        return True, f"기억 후보 {len(q)}개가 승인을 기다려요. Holodesk 기억 패널에서 골라 승인하거나 남은 것을 한 번에 거절할 수 있어요."

    def op_memory_forget(self, a, _):
        text = (a.get("text") or "").strip()
        if len(text) < 2:
            return False, "어떤 기억을 지울지 말씀해 주세요."
        import memory_graph
        removed = memory_graph.forget(text)  # valid_to + "## 지난 사실"; records forgotten.md itself
        self._detail = "facts=" + " | ".join(_clean(x, 60) for x in removed[:5])
        if not removed:
            return False, "그 내용의 기억을 하나로 못 찾았어요. 조금 더 정확히 말씀해 주세요."
        return True, f"그 기억을 지웠어요({len(removed)}줄). 복구용 기록은 남겨 뒀어요."

    def op_memory_about(self, a, _):
        topic = (a.get("topic") or "").strip()
        if not topic:
            return False, "어떤 주제인지 말씀해 주세요."
        import memory_graph
        hits = memory_graph.search(topic)  # "title: fact" strings
        if not hits:
            return True, f"'{_clean(topic, 20)}'에 대해 기억하는 건 없어요."
        return True, f"'{_clean(topic, 20)}' 관련 기억 {len(hits)}개: " + " / ".join(_clean(h, 60) for h in hits[:3])

    # -- holodesk -------------------------------------------------------------------------
    def _holo_post(self, path: str, body: dict) -> tuple[bool, dict]:
        try:
            st = json.loads(HOLO_STATE.read_text(encoding="utf-8"))
            port, token = int(st["port"]), str(st["token"])
        except (OSError, ValueError, KeyError):
            return False, {"error": "holodesk not running"}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Holodesk-Token": token,
                                              "Origin": f"http://127.0.0.1:{port}", "Host": f"127.0.0.1:{port}"})
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return True, json.loads(r.read() or b"{}")
        except Exception as exc:
            return False, {"error": type(exc).__name__}

    def op_holo_mute(self, a, _):
        ok, r = self.holo_post("/api/mute", {"on": a.get("on", "1") == "1"})
        return ok, ("마이크를 껐어요." if ok and r.get("muted") else "마이크를 켰어요." if ok else "홀로데스크가 켜져 있지 않아요.")

    def op_holo_stop(self, a, _):
        ok, _ = self.holo_post("/api/stop", {})
        return ok, ("말을 멈췄어요." if ok else "홀로데스크가 켜져 있지 않아요.")

    def op_holo_hands(self, a, _):
        ok, r = self.holo_post("/api/hands", {"on": a.get("on", "1") == "1"})
        if not ok:
            return False, "손 인식 켜고 끄기는 홀로데스크 화면에서 할 수 있어요. 음성 제어는 곧 연결할게요."
        return True, ("손 인식을 켰어요." if r.get("on") else "손 인식을 껐어요.")

    # -- system ---------------------------------------------------------------------------
    def op_sys_status(self, a, _):
        T = self._tasks()
        parts = []
        try:
            u = json.loads((T.ROOT / "holodesk" / "data" / "usage.json").read_text(encoding="utf-8"))
            sys.path.insert(0, str(T.ROOT / "holodesk"))
            import collect_usage as cu  # UI 와 같은 기준: 창이 초기화됐으면 0%, 30분 넘으면 "오래됨"
            st = cu.staleness(u)
            pct = st["five_hour"]["pct"]
            if pct is not None:
                note = "초기화됨" if st["five_hour"]["expired"] else ("오래된 값" if st["stale"] else "")
                parts.append(f"5시간 사용량 {int(pct)}%" + (f"({note})" if note else ""))
        except Exception:
            pass
        act = self._active()
        parts.append(f"작업 {len(act)}개 진행·대기")
        uid = os.getuid()
        phone = self.runner(["/bin/launchctl", "print", f"gui/{uid}/com.haetae.phone"])
        parts.append("전화 대기 " + ("켜짐" if getattr(phone, "returncode", 1) == 0 else "꺼짐"))
        try:
            st = json.loads(HOLO_STATE.read_text(encoding="utf-8"))
            os.kill(int(st["pid"]), 0)
            parts.append("홀로데스크 켜짐")
        except Exception:
            parts.append("홀로데스크 꺼짐")
        parts.append("웹 조작 " + ("켜짐" if T.browser_enabled() else "꺼짐(보안 점검 중)"))
        return True, ", ".join(parts) + "."

    def op_sys_incidents(self, a, _):
        """"뭐 고장났었어?": last 7 days of self-recovery, counts only (no log text)."""
        import heal
        return True, heal.summary_ko()

    def op_sys_fix(self, a, _):
        """Run the tier-1 whitelist now, in its own process; the brain itself is never restarted from here."""
        import heal
        if not heal.sys_fix_allowed():
            return False, "방금 점검했어요. 5분 뒤에 다시 말씀해 주세요."
        self.spawn([sys.executable, str(Path(heal.__file__).resolve().parent / "ops.py"), "fix", "--from-brain"])
        self._detail = "spawned ops.py fix --from-brain"
        return True, "점검과 자동 복구를 시작했어요. 결과는 \"뭐 고장났었어?\"라고 물어보시면 알려드려요."

    def op_sys_rotate(self, a, _):
        if self.brain is None:
            return False, "지금은 새 대화를 시작할 수 없어요."
        import queue
        try:
            self.brain.jobs.put_nowait(("rotate", "voice", queue.Queue()))
        except queue.Full:
            return False, "잠시 뒤에 다시 말씀해 주세요."
        return True, "이 대화를 정리하고 새 대화로 넘어갈게요."
