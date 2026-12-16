"""collect_usage + UsageSync 테스트: python3 holodesk/test/test_usage.py (진짜 claude/usage.json 은 건드리지 않는다)."""
import datetime as dt
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import collect_usage as cu  # noqa: E402
import server  # noqa: E402

UTC = dt.timezone.utc


def ev(five, seven, at="2026-12-07T01:00:00.000Z", r5=1796600000, r7=1796900000):
    return {"type": "rate_limit_event", "written_at": at, "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": five, "resetsAt": r5}, "seven_day": {"utilization": seven, "resetsAt": r7}}}}


class Collect(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.t = Path(self.d.name)
        self.out = str(self.t / "usage.json")

    def tearDown(self):
        self.d.cleanup()

    def test_staleness_and_expired_window(self):
        now = dt.datetime(2026, 12, 7, 1, 0, tzinfo=UTC)
        data = {"updated_at": "2026-12-07T09:50:00+09:00",
                "five_hour": {"used_pct": 86, "resets_at": "2026-12-07T00:30:00+00:00"},
                "seven_day": {"used_pct": 40, "resets_at": "2026-12-09T00:00:00+00:00"}}
        st = cu.staleness(data, now)
        self.assertEqual((st["age_min"], st["stale"]), (10, False))
        self.assertTrue(st["five_hour"]["expired"])
        self.assertEqual(st["five_hour"]["pct"], 0.0)          # 초기화됨 -> 0% 간주
        self.assertEqual(st["seven_day"]["pct"], 40.0)
        data["updated_at"] = "2026-12-07T09:20:00+09:00"        # 40분 전
        self.assertTrue(cu.staleness(data, now)["stale"])
        self.assertTrue(cu.staleness({}, now)["stale"])          # 파일 없음 = 오래됨

    def test_write_usage_at_does_not_regress(self):
        new = dt.datetime(2026, 12, 7, 1, 0, tzinfo=UTC)
        self.assertIsNotNone(cu.write_usage(ev(0.5, 0.2), self.out, at=new))
        self.assertIsNone(cu.write_usage(ev(0.9, 0.9), self.out, at=new - dt.timedelta(minutes=5)))
        self.assertEqual(json.load(open(self.out))["five_hour"]["used_pct"], 50.0)
        self.assertIsNotNone(cu.write_usage(ev(0.6, 0.2), self.out, at=new + dt.timedelta(minutes=5)))
        self.assertEqual(json.load(open(self.out))["five_hour"]["used_pct"], 60.0)

    def test_ingest_picks_newest_event_across_logs(self):
        logs = self.t / "logs"
        logs.mkdir()
        (logs / "a.stdout.jsonl").write_text("garbage\n" + json.dumps(ev(0.3, 0.1, "2026-12-07T01:00:00.000Z")) + "\n")
        (logs / "b.stdout.jsonl").write_text(json.dumps(ev(0.7, 0.2, "2026-12-07T02:00:00.000Z")) + "\n"
                                             + json.dumps({"type": "result"}) + "\n")
        d = cu.ingest_logs(str(logs), self.out)
        self.assertEqual(d["five_hour"]["used_pct"], 70.0)
        self.assertTrue(d["updated_at"].startswith("2026-12-07T11:00:00"))  # 이벤트 시각(02:00Z)=11:00 KST, 지금 아님
        self.assertIsNone(cu.ingest_logs(str(logs), self.out))              # 같은 이벤트는 다시 안 쓴다
        self.assertIsNone(cu.ingest_logs(str(self.t / "none"), self.out))

    def test_ingest_tail_only_cap_cache_and_mtime_fallback(self):
        logs = self.t / "logs"
        logs.mkdir()
        # 1) 앞쪽(1MB 밖)에만 있는 이벤트는 못 본다: 끝 1MB 만 읽음
        big = logs / "big.stdout.jsonl"
        big.write_text(json.dumps(ev(0.9, 0.9, "2026-12-07T05:00:00.000Z")) + "\n" + ("x" * 100 + "\n") * 12000)
        self.assertGreater(big.stat().st_size, cu.TAIL_BYTES)
        self.assertIsNone(cu.ingest_logs(str(logs), self.out))
        # 2) written_at 없으면 파일 mtime
        e = ev(0.4, 0.1); del e["written_at"]
        f = logs / "nowritten.stdout.jsonl"
        f.write_text(json.dumps(e) + "\n")
        os.utime(f, (1796600000, 1796600000))
        d = cu.ingest_logs(str(logs), self.out)
        self.assertEqual(d["five_hour"]["used_pct"], 40.0)
        self.assertEqual(dt.datetime.fromisoformat(d["updated_at"]).timestamp(), 1796600000)
        # 3) 캐시: 같은 (path, mtime, size) 면 다시 읽지 않는다
        key = [k for k in cu._ingest_cache if k[0] == str(f)][0]
        cu._ingest_cache[key] = (ev(0.55, 0.1), dt.datetime.fromtimestamp(1796600100, UTC))
        self.assertEqual(cu.ingest_logs(str(logs), self.out)["five_hour"]["used_pct"], 55.0)
        # 4) 크기 상한 초과 파일은 건너뜀
        old = cu.MAX_LOG_BYTES
        cu.MAX_LOG_BYTES = 10
        try:
            f2 = logs / "z.stdout.jsonl"
            f2.write_text(json.dumps(ev(0.99, 0.99, "2026-12-08T00:00:00.000Z")) + "\n")
            self.assertIsNone(cu.ingest_logs(str(logs), self.out))
        finally:
            cu.MAX_LOG_BYTES = old

    def test_extra_whitelist_simple_types_and_length_cap(self):
        e = ev(0.1, 0.1)
        e["rate_limit_info"].update({"status": "allowed" * 20, "overageStatus": {"x": 1}, "isUsingOverage": False,
                                     "overageDisabledReason": "secret", "weird": "z", "rateLimitType": "five_hour"})
        extra = cu.parse_event(e)[2]
        self.assertEqual(sorted(extra), ["isUsingOverage", "rateLimitType", "status"])
        self.assertEqual(len(extra["status"]), 40)

    def test_run_probe_minimal_env_and_temp_cwd(self):
        fake = self.t / "claude"
        fake.write_text("#!/bin/sh\necho '%s'\n" % json.dumps(ev(0.2, 0.1)))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        os.environ["CLAUDE_BIN"] = str(fake)
        os.environ["LEAKME"] = "secret"
        seen = {}
        import subprocess as sp
        real = sp.run
        def spy(cmd, **kw):
            seen.update(kw)
            return real(cmd, **kw)
        cu.subprocess.run = spy
        try:
            self.assertIsNotNone(cu.run_probe(10, self.out))
        finally:
            cu.subprocess.run = real
            del os.environ["CLAUDE_BIN"], os.environ["LEAKME"]
        self.assertEqual(sorted(seen["env"]), ["HOME", "LANG", "LOGNAME", "PATH", "USER"])   # USER: keychain login
        self.assertNotIn(str(HERE), seen["cwd"])
        self.assertTrue(os.path.basename(seen["cwd"]).startswith("usage-probe-"))

    def test_run_probe_uses_last_event_from_cli(self):
        fake = self.t / "claude"
        fake.write_text("#!/bin/sh\necho '{\"type\":\"system\"}'\necho '%s'\n" % json.dumps(ev(0.42, 0.11)))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        os.environ["CLAUDE_BIN"] = str(fake)
        try:
            d = cu.run_probe(10, self.out)
        finally:
            del os.environ["CLAUDE_BIN"]
        self.assertEqual((d["five_hour"]["used_pct"], d["seven_day"]["used_pct"]), (42.0, 11.0))

    def test_run_probe_without_event_leaves_file_alone(self):
        fake = self.t / "claude"
        fake.write_text("#!/bin/sh\necho '{\"type\":\"system\"}'\n")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        os.environ["CLAUDE_BIN"] = str(fake)
        try:
            self.assertIsNone(cu.run_probe(10, self.out))
        finally:
            del os.environ["CLAUDE_BIN"]
        self.assertFalse(Path(self.out).exists())


class Sync(unittest.TestCase):
    def make(self, stale=True, ingest=False):
        self.now = 10000.0
        self.probes = 0
        self.jobs = []

        def probe():
            self.probes += 1
        s = server.UsageSync(lambda: ingest, probe, lambda: {"stale": stale}, clock=lambda: self.now, spawn=lambda fn: self.jobs.append(fn))
        return s

    def run_jobs(self):
        for j in self.jobs:
            j()
        self.jobs.clear()

    def test_fresh_auto_never_probes(self):
        s = self.make(stale=False)
        self.assertEqual(s.sync(False)["status"], "fresh")
        self.assertEqual(self.jobs, [])

    def test_auto_probe_once_per_30_min(self):
        s = self.make(stale=True)
        self.assertEqual(s.sync(False)["status"], "started")
        self.assertEqual(s.sync(False)["status"], "running")        # 실행 중 중복 방지
        self.run_jobs()
        self.assertEqual(self.probes, 1)
        self.now += 29 * 60
        r = s.sync(False)
        self.assertEqual(r["status"], "rate_limited")
        self.assertGreater(r["retry_after"], 0)
        self.now += 2 * 60
        self.assertEqual(s.sync(False)["status"], "started")

    def test_manual_limited_to_5_min_even_when_fresh_and_failure_counts(self):
        s = self.make(stale=False)
        self.assertEqual(s.sync(True)["status"], "started")
        self.jobs[0] = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        s.running = False                                            # 실패한 probe 도 시도로 센다
        self.now += 60
        self.assertEqual(s.sync(True)["status"], "rate_limited")
        self.now += 5 * 60
        self.assertEqual(s.sync(True)["status"], "started")

    def test_probe_exception_is_swallowed_and_clears_running(self):
        s = server.UsageSync(lambda: False, lambda: 1 / 0, lambda: {"stale": True}, clock=lambda: 1e6, spawn=lambda fn: fn())
        self.assertEqual(s.sync(False)["status"], "started")
        self.assertFalse(s.running)

    def test_ingest_failure_does_not_break_sync(self):
        s = server.UsageSync(lambda: 1 / 0, lambda: None, lambda: {"stale": False}, clock=lambda: 1e6, spawn=lambda fn: fn())
        self.assertEqual(s.sync(False)["status"], "fresh")


if __name__ == "__main__":
    unittest.main()
