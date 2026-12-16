"""ctl.py launchd 에이전트 정의 검증 (실제로 launchctl 을 부르지 않는다)."""
import plistlib
import sys
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import ctl  # noqa: E402


class T(unittest.TestCase):
    def test_estop_uses_relay_without_launchctl(self):
        for reply, rc in [({"type": "estop", "ok": True, "say": "정지할 작업이 없어요"}, 0),
                          ({"type": "estop", "ok": False}, 1), (None, 1)]:
            with mock.patch.object(ctl, "call", return_value=reply) as call, \
                    mock.patch.object(ctl, "_lc") as launch, mock.patch("builtins.print"):
                self.assertEqual(ctl.main(["estop"]), rc)
                call.assert_called_once_with("POST", "/api/estop", {})
                launch.assert_not_called()

    def test_plist(self):
        d = plistlib.loads(plistlib.dumps(ctl.plist_dict(8765)))
        self.assertEqual(d["Label"], "com.haetae.holodesk")
        self.assertIs(d["KeepAlive"], False)                    # 직접 start/stop
        self.assertEqual(d["ProgramArguments"][0], "/opt/homebrew/bin/python3")
        self.assertTrue(Path(d["ProgramArguments"][1]).exists())  # holodesk/launch.py
        self.assertEqual(d["EnvironmentVariables"]["PORT"], "8765")
        self.assertNotIn("blackhole", repr(d).lower())            # 가상 장치는 건드리지 않는다
        self.assertNotIn("ELEVENLABS", repr(d))                   # 비밀은 plist 에 넣지 않는다

    def test_launch_dry_run_targets_phone_venv_python(self):
        import subprocess
        out = subprocess.run([sys.executable, str(HERE / "launch.py"), "--dry-run"], capture_output=True, text=True)
        self.assertIn("openjarvis/.venv/bin/python", out.stdout)


if __name__ == "__main__":
    unittest.main()
