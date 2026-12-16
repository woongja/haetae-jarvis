"""Exercise estop over a socket pair with a temporary task store and fake processes."""
import json
import socket
from unittest import mock

from test_tasks import B, Base, NOW, T
import app_ctl


class EmergencyStop(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.multiple(B, STATE_DIR=T.STATE_DIR, log=mock.Mock(),
                                              CANCEL_FLAG=T.STATE_DIR / "absent"))
        self.enterContext(mock.patch.object(B.shortcuts, "PENDING", T.STATE_DIR / "plan"))
        self.b = B.Brain()
        self.b.tasks = self.manager()
        self.b.session = mock.Mock()
        self.enterContext(mock.patch.object(T, "APP_FLAG", T.STATE_DIR / "app.enabled"))
        self.enterContext(mock.patch.object(T, "LIVE_ACT_FLAG", T.STATE_DIR / "live.act"))
        T.APP_FLAG.touch()
        (T.STATE_DIR / B.live.FLAG).touch()
        (T.STATE_DIR / B.live.T2_FLAG).touch()
        self.b.live.talked()
        self.b.live.ring.add(b"frame", "Notes", "private")

    def op(self, trusted=True, **extra):
        server, client = socket.socketpair()
        with client, mock.patch.object(self.b, "_holo_peer", return_value=trusted) as check:
            client.settimeout(2)
            client.sendall(json.dumps({"op": "estop", **extra}).encode() + b"\n")
            self.b._handle(server)
            check.assert_called_once_with(server)
            return json.loads(client.recv(4096))

    def test_stop_everything_preserves_inbox_and_never_retries(self):
        m = self.b.tasks
        T.CFG["max_running"] = 2
        [app] = m.handle('<task profile="app" apps="Notes" title="메모">비밀</task>')
        web = m.submit({"title": "비밀", "body": "b"}, now=NOW)
        m.tick()
        app_ctl.write_act_status(app["id"], "Notes: 클릭", T.STORE)
        queued = m.submit({"title": "대기", "body": "b"}, now=NOW)
        self.assertEqual(T.load(queued["id"])["status"], "queued")
        pending = self.pending_start(m)
        T.create_approval(web["id"], "site", domain="example.org")
        m._tick_approvals()
        T.create_approval(app["id"], "highrisk", host="example.org")
        inbox = T._items()
        self.b.current = B.TurnControl("phone")
        self.b.waiting.append(B.TurnControl("holodesk"))
        self.logs.clear()
        B.log.reset_mock()
        self.assertEqual(self.op(), {"type": "estop", "ok": True, "count": 3,
                                     "say": "긴급 정지 — 3개 작업 멈춤"})
        B.log.assert_called_once_with("estop tasks=3 acting=1 turns=2 errors=0")
        self.assertEqual(self.logs, [])
        self.assertTrue(self.b.current.cancelled.is_set())
        self.assertTrue(self.b.waiting[0].cancelled.is_set())
        self.assertEqual(self.b.session.mock_calls, [mock.call.interrupt()])
        self.assertTrue(self.b.jobs.empty())
        self.assertTrue(self.b.live.status()["paused"])
        self.assertFalse(self.b.live.watching())
        self.assertEqual(len(self.b.live.ring), 0)
        state = app_ctl.act_state(app["id"], T.STORE)
        self.assertTrue(state["stopped"] and state["paused"])
        self.assertEqual(len(self.killed), 2)
        self.assertEqual(self.op(), {"type": "estop", "ok": True, "count": 0, "say": "정지할 작업이 없어요"})
        self.assertEqual(T._items(), inbox)
        self.assertEqual(T.load(pending["id"])["status"], "needs_confirm")
        self.b.session.interrupt.assert_called_once()
        m.tick()
        for r in (app, web, queued):
            self.assertEqual(T.load(r["id"])["status"], "cancelled")
            self.assertTrue((T.STORE / (r["id"] + ".cancelled")).exists())
        self.assertEqual(len(self.procs), 2)
        self.assertEqual(self.injected, [])
        self.assertFalse(B.ctl.Ctl(brain=self.b).op_task_retry({}, None)[0])
        self.assertIsNone(m.submit({"title": "다시", "body": "b", "retry_of": web["id"]}))

    def test_awaiting_approval_task_is_stopped_and_never_resumed_by_expiry(self):
        m = self.b.tasks
        web = m.submit({"title": "대기승인", "body": "b"}, now=NOW)
        m.tick()
        T.create_approval(web["id"], "site", domain="example.org")
        rec = T.load(web["id"])
        rec["status"] = "awaiting_approval"
        T.save(rec)
        self.assertEqual(self.op()["count"], 1)
        self.assertEqual(T.load(web["id"])["status"], "cancelled")
        for a in T.load_approvals():
            if a["task_id"] == web["id"]:
                a.update(status="expired", decided_at=NOW.timestamp())
                T.save_approval(a)
        spawned = len(self.procs)
        m.tick()
        self.assertEqual(T.load(web["id"])["status"], "cancelled")
        self.assertEqual(len(self.procs), spawned)

    def test_watch_start_decision_is_not_denied_or_consumed(self):
        m = self.b.tasks
        r = m.submit({"title": "조사", "body": "b", "profile": "private"},
                     source="watch", watch_auto=True, now=NOW)
        before = T._items()
        self.assertEqual(before[r["id"]]["status"], "pending")
        self.assertEqual(self.op()["count"], 1)
        self.assertEqual(T._items(), before)
        self.assertEqual(T.load(r["id"])["status"], "cancelled")

    def test_failed_signal_does_not_spare_other_tasks_or_report_success(self):
        m = self.b.tasks
        a, b = [m.submit({"title": title, "body": "b"}, now=NOW) for title in ("a", "b")]
        m.tick()
        def kill(pid, sig):
            self.assertTrue((T.STORE / (b["id"] + ".cancelled")).exists())
            if pid == self.procs[0].pid:
                raise PermissionError()
            self.killpg(pid, sig)
        m.killpg = kill
        reply = self.op()
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["count"], 1)
        self.assertEqual(self.killed[0][0], self.procs[1].pid)
        self.assertTrue(all(T.load(r["id"])["status"] == "cancelled" for r in (a, b)))

    def test_peer_and_request_shape_before_any_effect(self):
        self.b.current = B.TurnControl("holodesk")
        r = self.b.tasks.submit({"title": "대기", "body": "b"}, now=NOW)
        self.assertFalse(self.op(trusted=False)["ok"])
        self.assertFalse(self.op(text="계속", action="resume")["ok"])
        self.assertFalse(self.b.current.cancelled.is_set())
        self.assertFalse(self.b.live.status()["paused"])
        self.assertEqual(len(self.b.live.ring), 1)
        self.assertEqual(T.load(r["id"])["status"], "queued")
        self.assertEqual(self.b.session.mock_calls, [])
        self.assertTrue(self.b.jobs.empty())

    def test_idle_still_forgets_frames(self):
        for _ in range(2):
            self.assertEqual(self.op(), {"type": "estop", "ok": True, "count": 0, "say": "정지할 작업이 없어요"})
        self.assertEqual(self.b.session.mock_calls, [])
        self.assertEqual(len(self.b.live.ring), 0)
        self.assertTrue(self.b.live.status()["paused"])
