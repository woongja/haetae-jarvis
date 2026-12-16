#!/usr/bin/env python3
"""HaetaeEye tests with the fake capture backend (--test-serve). No Screen Recording, no prompt.

The fake backend re-reads a JSON "world" file on every call, and the real image pipeline
(downscale -> JPEG -> 0600 file) runs on a synthetic image.
Run: python3 eye/test_eye.py
"""
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# HAETAE_EYE_APP: test a temp build instead of the installed app (default unchanged). A review tree
# (worktree) must set it: bin/haetae-eye-build refuses to install from a non-live tree.
APP = Path(os.environ.get("HAETAE_EYE_APP") or (Path.home() / ".openjarvis" / "eye" / "HaetaeEye.app"))
BIN = APP / "Contents" / "MacOS" / "HaetaeEye"
TEMP_APP = bool(os.environ.get("HAETAE_EYE_APP"))

WORLD = {"perm": True, "locked": False, "screensaver": False, "secure": False,
         "app": "Safari", "bundle": "com.apple.Safari", "title": "자비스 설계 노트 - Notion", "w": 3024, "h": 1964}


def build_env():
    env = dict(os.environ)
    if TEMP_APP:        # never overwrite the installed app from a temp-app run
        env["HAETAE_EYE_DEST"] = str(APP.parent)
    return env


def setUpModule():
    if not BIN.exists():
        subprocess.run([str(ROOT / "bin" / "haetae-eye-build")], check=True, env=build_env())


class EyeServer(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="we", dir="/tmp")          # short: sun_path limit is 104 bytes
        self.world = os.path.join(self.dir, "world.json")
        self.log = os.path.join(self.dir, "eye.log")
        self.set_world()
        env = {k: v for k, v in os.environ.items() if not k.startswith("HAETAE_EYE_")}
        env.update({"HAETAE_EYE_FAKE": self.world, "HAETAE_EYE_DIR": self.dir, "HAETAE_EYE_LOG": self.log,
                    "HAETAE_EYE_RATE": "0.6", "HAETAE_EYE_PEEK_RATE": "0.3"})
        self.proc = subprocess.Popen([str(BIN), "--test-serve"], env=env, stdout=subprocess.PIPE, text=True)
        self.assertEqual(self.proc.stdout.readline().strip(), "READY")

    def tearDown(self):
        self.proc.kill()
        self.proc.wait()
        self.proc.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def set_world(self, **kw):
        with open(self.world, "w") as f:
            json.dump({**WORLD, **kw}, f, ensure_ascii=False)

    def req(self, obj, raw=None):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(15)
        s.connect(os.path.join(self.dir, "eye.sock"))
        s.sendall(raw if raw is not None else (json.dumps(obj) + "\n").encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        return json.loads(data)

    def capture(self, **world):
        if world:
            self.set_world(**world)
        time.sleep(0.65)                       # past the (test) rate window
        return self.req({"op": "capture"})

    def peek(self, **world):
        if world:
            self.set_world(**world)
        time.sleep(0.35)                       # past the (test) peek rate window
        return self.req({"op": "peek"})

    # -- tests
    def test_socket_and_dirs_private(self):
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "eye.sock")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "tmp")).st_mode), 0o700)

    def test_front_name_only(self):
        r = self.req({"op": "front"})
        self.assertEqual(r, {"ok": True, "app": "Safari"})

    def test_capture_ok(self):
        r = self.capture()
        self.assertTrue(r["ok"], r)
        p = Path(r["path"])
        self.assertEqual(p.parent, Path(self.dir) / "tmp")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        data = p.read_bytes()
        self.assertEqual(data[:3], b"\xff\xd8\xff")                      # JPEG
        self.assertEqual((r["width"], r["height"]), (1568, 1018))         # 3024x1964 -> long edge 1568
        self.assertEqual(r["bytes"], len(data))
        self.assertLess(len(data), 5 * 1024 * 1024)
        self.assertEqual((r["app"], r["title"]), ("Safari", "자비스 설계 노트 - Notion"))
        log = Path(self.log).read_text()
        self.assertIn("capture app=Safari ok", log)
        self.assertNotIn("Notion", log)                                    # never titles in the log
        self.assertEqual(stat.S_IMODE(os.stat(self.log).st_mode), 0o600)

    def test_no_upscale(self):
        r = self.capture(w=800, h=600)
        self.assertEqual((r["width"], r["height"]), (800, 600))

    def test_rate_limit(self):
        self.assertTrue(self.capture()["ok"])
        r = self.req({"op": "capture"})                                   # immediately again
        self.assertEqual((r["ok"], r["reason"]), (False, "rate_limited"))
        self.assertNotIn("path", r)

    def test_refusals(self):
        cases = [
            ({"perm": False}, "no_permission"),
            ({"locked": True}, "locked"),
            ({"screensaver": True}, "screensaver"),
            ({"secure": True}, "secure_input"),
            ({"app": "1Password", "bundle": "com.1password.1password"}, "blocked_app"),
            ({"app": "키체인 접근", "bundle": "com.example.renamed"}, "blocked_app"),
            ({"app": "Passwords", "bundle": "com.apple.Passwords"}, "blocked_app"),
            ({"title": "KB국민은행 인터넷뱅킹"}, "blocked_site"),
            ({"title": "로그인 - Google 계정"}, "blocked_site"),
            ({"title": "업비트 | 거래소"}, "blocked_site"),
            ({"fail": True}, "capture_failed"),
        ]
        for world, reason in cases:
            r = self.capture(**world)
            self.assertEqual((r["ok"], r["reason"]), (False, reason), world)
            self.assertNotIn("path", r)
            self.assertNotIn("title", r)
            self.assertTrue(r["say"])
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])   # no image for any refusal

    def test_blocklist_file_adds_terms(self):
        with open(os.path.join(self.dir, "blocklist.json"), "w") as f:
            json.dump({"title_terms": ["kbstar.com", "kiwoom"], "bundles": ["com.example.bankapp"]}, f)
        self.assertEqual(self.capture(title="Welcome | kbstar.com")["reason"], "blocked_site")
        self.assertEqual(self.capture(title="KIWOOM 영웅문")["reason"], "blocked_site")
        self.assertEqual(self.capture(app="Bank X", bundle="com.example.bankapp", title="")["reason"], "blocked_app")
        self.assertEqual(self.capture(app="Safari", bundle="com.apple.Safari", title="로그인")["reason"], "blocked_site")  # built-ins stay

    def test_switch_to_blocked_app_during_capture(self):
        r = self.capture(app_after="1Password", bundle_after="com.1password.1password")
        self.assertEqual((r["ok"], r["reason"]), (False, "blocked_app"))
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])

    def excluded(self):
        return json.loads(Path(self.dir, "excluded.json").read_text())["excluded"]

    def test_blocked_and_system_apps_cut_out_of_image(self):
        wins = [{"app": "Safari", "bundle": "com.apple.Safari", "title": "자비스 설계 노트"},
                {"app": "1Password", "bundle": "com.1password.1password", "title": "KB국민은행 로그인 정보"},
                {"app": "Notification Center", "bundle": "com.apple.notificationcenterui", "title": "인증번호 482913"},
                {"app": "SecurityAgent", "bundle": "com.apple.SecurityAgent", "title": "비밀번호 입력"},
                {"app": "자비스 버블", "bundle": "com.haetae.bubble", "title": ""}]
        r = self.capture(windows=wins)
        self.assertTrue(r["ok"], r)                      # titles of excluded apps do not matter
        self.assertEqual(self.excluded(), sorted(["com.1password.1password", "com.apple.notificationcenterui",
                                                  "com.apple.SecurityAgent", "com.haetae.bubble"]))

    def test_background_bank_window_refuses(self):
        wins = [{"app": "Safari", "bundle": "com.apple.Safari", "title": "자비스 설계 노트"},
                {"app": "Google Chrome", "bundle": "com.google.Chrome", "title": "KB국민은행 - 인터넷뱅킹"}]
        r = self.capture(windows=wins)                   # front app is fine, a window behind it is not
        self.assertEqual((r["ok"], r["reason"], r["app"]), (False, "blocked_site", "Google Chrome"))
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])

    def test_post_shot_window_recheck(self):
        r = self.capture(windows=[{"app": "Safari", "bundle": "com.apple.Safari", "title": "뉴스"}],
                         windows_after=[{"app": "Safari", "bundle": "com.apple.Safari", "title": "업비트 | 거래소"}])
        self.assertEqual((r["ok"], r["reason"]), (False, "blocked_site"))
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])

    def test_blocked_window_appearing_during_shot_refuses(self):
        safari = {"app": "Safari", "bundle": "com.apple.Safari", "title": "뉴스"}
        pw = {"app": "1Password", "bundle": "com.1password.1password", "title": "Vault"}
        banner = {"app": "Notification Center", "bundle": "com.apple.notificationcenterui", "title": "인증번호 1234"}
        r = self.capture(windows=[safari], windows_after=[safari, pw])
        self.assertEqual((r["ok"], r["reason"], r["app"]), (False, "blocked_app", "1Password"))
        r = self.capture(windows=[safari], windows_after=[safari, banner])
        self.assertEqual((r["ok"], r["reason"]), (False, "blocked_app"))
        r = self.capture(windows=[safari, pw], windows_after=[safari, pw])      # was there before: excluded, fine
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(os.listdir(os.path.join(self.dir, "tmp"))), 1)

    def test_window_list_failure_fails_closed(self):
        self.assertEqual(self.capture(windows_fail=True)["reason"], "capture_failed")

    def test_indicator_off(self):
        r = self.capture(bubble=False)
        self.assertEqual((r["ok"], r["reason"]), (False, "indicator_off"))

    def test_stale_tmp_swept(self):
        old = Path(self.dir) / "tmp" / "eye-1-deadbeef.jpg"
        old.write_bytes(b"x")
        t = time.time() - 1200
        os.utime(old, (t, t))
        fresh = Path(self.dir) / "tmp" / "eye-2-cafebabe.jpg"
        fresh.write_bytes(b"y")
        self.req({"op": "front"})
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_bad_requests(self):
        self.assertEqual(self.req(None, raw=b"not json\n")["reason"], "bad_request")
        self.assertEqual(self.req({"op": "screenshot_all"})["reason"], "bad_request")
        self.assertEqual(self.req({"nope": 1})["reason"], "bad_request")

    # -- L1b T2: peek (talking ring frames) -------------------------------------------------------
    def test_peek_ok_same_shape_as_capture_no_flash(self):
        w = subprocess.Popen(["/usr/bin/notifyutil", "-1", "com.haetae.eye.captured"], stdout=subprocess.PIPE, text=True)
        time.sleep(0.3)
        r = self.peek()
        self.assertTrue(r["ok"], r)
        p = Path(r["path"])
        self.assertEqual(p.parent, Path(self.dir) / "tmp")
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(p.read_bytes()[:3], b"\xff\xd8\xff")
        self.assertEqual((r["app"], r["title"]), ("Safari", "자비스 설계 노트 - Notion"))
        self.assertEqual((r["width"], r["height"]), (1568, 1018))
        try:                                                              # no per-frame flash: notifyutil never fires
            w.communicate(timeout=1.0)
            self.fail("peek posted the capture notification")
        except subprocess.TimeoutExpired:
            w.kill()
            w.wait()
        w.stdout.close()
        log = Path(self.log).read_text()
        self.assertIn("peek app=Safari ok", log)
        self.assertNotIn("Notion", log)

    def test_peek_own_rate_independent_of_capture(self):
        self.assertTrue(self.peek()["ok"])
        r = self.req({"op": "peek"})                                     # immediately again
        self.assertEqual((r["ok"], r["reason"]), (False, "rate_limited"))
        self.assertNotIn("path", r)
        r = self.req({"op": "capture"})                                  # a peek never blocks "화면 봐줘"
        self.assertTrue(r["ok"], r)
        time.sleep(0.35)
        self.assertTrue(self.req({"op": "peek"})["ok"])                 # ... and a capture never blocks the ring

    def test_peek_refusals_same_as_capture(self):
        cases = [
            ({"perm": False}, "no_permission"),
            ({"bubble": False}, "indicator_off"),
            ({"locked": True}, "locked"),
            ({"screensaver": True}, "screensaver"),
            ({"secure": True}, "secure_input"),
            ({"app": "1Password", "bundle": "com.1password.1password"}, "blocked_app"),
            ({"title": "KB국민은행 인터넷뱅킹"}, "blocked_site"),
            ({"windows": [{"app": "Safari", "bundle": "com.apple.Safari", "title": "뉴스"},
                          {"app": "Google Chrome", "bundle": "com.google.Chrome", "title": "KB국민은행 - 인터넷뱅킹"}]}, "blocked_site"),
            ({"app_after": "1Password", "bundle_after": "com.1password.1password"}, "blocked_app"),
            ({"windows": [{"app": "Safari", "bundle": "com.apple.Safari", "title": "뉴스"}],
              "windows_after": [{"app": "Safari", "bundle": "com.apple.Safari", "title": "업비트 | 거래소"}]}, "blocked_site"),
            ({"windows_fail": True}, "capture_failed"),
            ({"fail": True}, "capture_failed"),
        ]
        for world, reason in cases:
            r = self.peek(**world)
            self.assertEqual((r["ok"], r["reason"]), (False, reason), world)
            self.assertNotIn("path", r)
            self.assertNotIn("title", r)
        self.assertEqual(os.listdir(os.path.join(self.dir, "tmp")), [])   # no image for any refusal
        wins = [{"app": "Safari", "bundle": "com.apple.Safari", "title": "뉴스"},
                {"app": "1Password", "bundle": "com.1password.1password", "title": "Vault"}]
        self.assertTrue(self.peek(windows=wins)["ok"])                   # blocked apps cut out of the image, like capture
        self.assertEqual(self.excluded(), ["com.1password.1password"])

    def test_darwin_notification_on_capture(self):
        w = subprocess.Popen(["/usr/bin/notifyutil", "-1", "com.haetae.eye.captured"], stdout=subprocess.PIPE, text=True)
        time.sleep(0.3)
        self.assertTrue(self.capture()["ok"])
        out, _ = w.communicate(timeout=5)
        self.assertIn("com.haetae.eye.captured", out)


class EyeBuild(unittest.TestCase):
    def test_check_never_prompts_and_reports(self):
        r = subprocess.run([str(BIN), "--check"], capture_output=True, text=True, timeout=10)
        self.assertIn(r.stdout.strip(), ("granted", "not_granted"))

    def test_rebuild_keeps_binary(self):
        r = subprocess.run([str(ROOT / "bin" / "haetae-eye-build")], capture_output=True, text=True, timeout=600, env=build_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unchanged", r.stdout)                               # same cdhash -> TCC grant survives

    def test_review_tree_never_builds_into_installed_dir(self):
        """Opus #10: from a non-live tree, HAETAE_EYE_DEST naming ~/.openjarvis/eye (even via symlink) is refused."""
        if not os.getenv("HAETAE_EYE_DEST"):
            self.skipTest("live tree: the installed dir is its legitimate destination")
        with tempfile.TemporaryDirectory() as d:
            link = Path(d) / "eye-link"
            installed = Path.home() / ".openjarvis" / "eye"
            if not installed.is_dir():
                self.skipTest("no installed eye dir to protect")
            link.symlink_to(installed)
            for dest in (str(installed), str(link)):
                env = {**os.environ, "HAETAE_EYE_DEST": dest}
                r = subprocess.run([str(ROOT / "bin" / "haetae-eye-build")], capture_output=True, text=True, timeout=60, env=env)
                self.assertEqual(r.returncode, 1, dest)
                self.assertIn("installed dir", r.stderr)
        r = subprocess.run([str(ROOT / "bin" / "haetae-eye-build")], capture_output=True, text=True, timeout=60,
                           env={k: v for k, v in os.environ.items() if k != "HAETAE_EYE_DEST"})
        self.assertEqual(r.returncode, 1)                                # no dest at all: refused too
        self.assertIn("not the live tree", r.stderr)

    def test_plist_and_sources(self):
        import importlib.util
        import plistlib
        spec = importlib.util.spec_from_file_location("eyectl", ROOT / "eye" / "eyectl.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        d = m.plist_dict()
        self.assertEqual((d["Label"], d["KeepAlive"], d["RunAtLoad"]), ("com.haetae.eye", {"Crashed": True}, True))
        self.assertEqual(d["ProgramArguments"][1], "serve")
        for v in (d["ProgramArguments"][0], d["WorkingDirectory"], d["StandardErrorPath"]):
            self.assertNotIn("/Desktop/", v)
        terms = m.title_terms()
        self.assertIn("kbstar.com", terms)
        self.assertIn("kbstar", terms)
        self.assertNotIn("google", terms)
        info = plistlib.loads((APP / "Contents" / "Info.plist").read_bytes())
        self.assertTrue(info["LSUIElement"])
        src = (ROOT / "eye" / "main.swift").read_text()
        self.assertNotIn("/Desktop/", src)
        # the prompt API appears exactly once, behind --grant
        self.assertEqual(src.count("CGRequestScreenCaptureAccess("), 1)
        # the bubble flash is posted exactly once, and only for capture (peek frames never flash)
        self.assertEqual(src.count("CFNotificationCenterPostNotification("), 1)
        self.assertIn("if !peek {", src)
        # bubble stays TCC-free
        bsrc = "".join(p.read_text() for p in (ROOT / "bubble").glob("*.swift"))
        self.assertNotIn("ScreenCaptureKit", bsrc)
        self.assertNotIn("CGRequestScreenCaptureAccess", bsrc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
