"""Tests for brain/macfiles.py (Mac files & system actions). Temp dirs only; osascript/pmset are fakes.

Run: python3 -m unittest discover -s brain/tests -p 'test_macfiles.py'   (stdlib only)
"""

import json
import os
import stat
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import macactions  # noqa: E402
import macfiles as M  # noqa: E402

OLD = time.time() - 3600


class R:
    def __init__(self, rc=0, out=""):
        self.returncode, self.stdout = rc, out


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        t = self.t = Path(self._tmp.name).resolve()
        self.home = t / "home"
        for d in ("Downloads", "Desktop", "Documents", ".Trash", "Desktop/haetae/brain/workspace/memory"):
            (self.home / d).mkdir(parents=True)
        self.saved = {k: getattr(M, k) for k in ("HOME", "ROOT", "VAULT", "EXPORT", "STATE_DIR", "PLAN_FILE", "AUDIT",
                                                 "TRASH", "ROOTS_FILE", "ROOT_PATHS")}
        M.HOME = self.home
        M.ROOT = self.home / "Desktop" / "haetae"
        M.VAULT = M.ROOT / "brain" / "workspace"
        M.EXPORT = self.home / "Desktop" / "Haetae Results"
        M.EXPORT.mkdir()
        M.STATE_DIR = t / "state"
        M.PLAN_FILE, M.AUDIT = M.STATE_DIR / "macplan.json", M.STATE_DIR / "mac-actions.jsonl"
        M.TRASH = self.home / ".Trash"
        M.ROOTS_FILE = t / "roots.txt"
        M.ROOTS_FILE.write_text("desktop\nexport\nvault\ndownloads\ndocuments\n")
        M.ROOT_PATHS = {"downloads": self.home / "Downloads", "desktop": self.home / "Desktop",
                        "documents": self.home / "Documents", "export": M.EXPORT, "vault": M.VAULT}
        self.dl = self.home / "Downloads"
        self.calls = []
        self.logs = []

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(M, k, v)
        self._tmp.cleanup()

    def f(self, rel, text="x", age=True):
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        if age:
            os.utime(p, (OLD, OLD))
        return p

    def runner(self, argv):
        self.calls.append(argv)
        if argv[-1] == "output volume of (get volume settings)":
            return R(0, "40\n")
        if argv[:3] == ["/usr/bin/pmset", "-g", "batt"]:
            return R(0, "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t87%; charging; 0:40 remaining\n")
        if "networksetup" in argv[0]:
            return R(0, "Wi-Fi Power (en0): On\n")
        if "ipconfig" in argv[0]:
            return R(0, "192.168.0.10\n")
        return R(0, "")

    def handle(self, raw, tainted=False):
        return M.handle(raw, tainted, log=self.logs.append, runner=self.runner)

    def audit(self):
        return [json.loads(l) for l in M.AUDIT.read_text().splitlines()] if M.AUDIT.exists() else []


class PathRules(Base):
    def test_outside_roots_and_code_tree_and_vault(self):
        self.f("Library/x.txt")
        with self.assertRaises(M.Refused):
            M.resolve(str(self.home / "Library" / "x.txt"))
        code = self.f("Desktop/haetae/brain/heal.py")
        with self.assertRaises(M.Refused):
            M.resolve(str(code))
        note = self.f("Desktop/haetae/brain/workspace/memory/facts.md")
        self.assertEqual(M.resolve(str(note), mutate=False)[1], "vault")  # list/zip ok
        with self.assertRaises(M.Refused):
            M.resolve(str(note))  # mutation refused
        with self.assertRaises(M.Refused):
            M.resolve(str(self.home / "Downloads" / ".." / "Library"))

    def test_symlink_escape_refused(self):
        secret = self.f("Library/secret.txt")
        (self.dl / "link").symlink_to(secret.parent)
        (self.dl / "file-link.txt").symlink_to(secret)
        for p in ("link/secret.txt", "file-link.txt", "link"):
            with self.assertRaises(M.Refused):
                M.resolve(str(self.dl / p))
        r = self.handle(f'<macfile op="trash" path="{self.dl / "file-link.txt"}"/>')
        self.assertEqual(r[0]["tier"], "refused")
        self.assertTrue(secret.exists())

    def test_default_roots_exclude_tcc_folders(self):
        M.ROOTS_FILE.unlink()
        self.assertEqual(set(M.enabled_roots()), {"desktop", "export", "vault"})
        r = self.handle(f'<macfile op="list" path="{self.dl}"/>')
        self.assertEqual(r[0]["tier"], "refused")


class AutoOps(Base):
    def test_list_and_mkdir_auto(self):
        self.f("Downloads/a.pdf")
        self.f("Downloads/b.png")
        r = self.handle(f'<macfile op="list" path="{self.dl}"/>')
        self.assertEqual(r[0]["tier"], "auto")
        self.assertIn("파일 2개", r[0]["say"])
        r = self.handle(f'<macfile op="mkdir" path="{self.dl / "새 폴더"}"/>')
        self.assertTrue(r[0]["ok"])
        self.assertTrue((self.dl / "새 폴더").is_dir())
        self.assertFalse(M.PLAN_FILE.exists())

    def test_small_zip_in_downloads_auto_and_unzip(self):
        self.f("Downloads/사진/1.png")
        self.f("Downloads/사진/2.png")
        r = self.handle(f'<macfile op="zip" path="{self.dl / "사진"}"/>')
        self.assertEqual(r[0]["tier"], "auto", r)
        z = self.dl / "사진.zip"
        self.assertEqual(sorted(zipfile.ZipFile(z).namelist()), ["사진/1.png", "사진/2.png"])
        r = self.handle(f'<macfile op="unzip" path="{z}"/>')
        self.assertEqual(r[0]["tier"], "auto")
        self.assertTrue((self.dl / "사진 (2)" / "사진" / "1.png").exists())

    def test_zip_outside_downloads_needs_confirm(self):
        self.f("Desktop/글/a.md")
        r = self.handle(f'<macfile op="zip" path="{self.home / "Desktop" / "글"}"/>')
        self.assertEqual(r[0]["tier"], "confirm")

    def test_unzip_safety(self):
        evil = self.dl / "evil.zip"
        with zipfile.ZipFile(evil, "w") as z:
            z.writestr("../../escape.txt", "x")
        r = self.handle(f'<macfile op="unzip" path="{evil}"/>')
        self.assertEqual(r[0]["tier"], "refused")
        self.assertFalse((self.home / "escape.txt").exists())
        link = self.dl / "link.zip"
        with zipfile.ZipFile(link, "w") as z:
            info = zipfile.ZipInfo("l")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, "/etc/passwd")
        self.assertEqual(self.handle(f'<macfile op="unzip" path="{link}"/>')[0]["tier"], "refused")
        exe = self.dl / "exe.zip"
        with zipfile.ZipFile(exe, "w") as z:
            info = zipfile.ZipInfo("run.sh")
            info.external_attr = (stat.S_IFREG | 0o755) << 16
            z.writestr(info, "#!/bin/sh\n")
        self.handle(f'<macfile op="unzip" path="{exe}"/>')
        out = self.dl / "exe" / "run.sh"
        self.assertTrue(out.exists())
        self.assertFalse(os.access(out, os.X_OK))


class ConfirmFlow(Base):
    def test_move_needs_yes_then_runs_exactly_the_plan(self):
        a = self.f("Downloads/a.pdf")
        (self.home / "Documents" / "논문").mkdir()
        r = self.handle(f'<macfile op="move" path="{a}" to="{self.home / "Documents" / "논문"}"/>')
        self.assertEqual(r[0]["tier"], "confirm")
        self.assertIn("할까요", r[0]["say"])
        self.assertTrue(a.exists())  # nothing done yet
        self.assertEqual(stat.S_IMODE(M.PLAN_FILE.stat().st_mode), 0o600)
        c = M.try_confirm("응 해줘")
        self.assertTrue(c["ok"], c)
        self.assertEqual(c["hash"], r[0]["hash"])
        self.assertTrue((self.home / "Documents" / "논문" / "a.pdf").exists())
        self.assertIsNone(M.try_confirm("응"))  # plan consumed: a second yes does nothing

    def test_other_reply_drops_plan(self):
        a = self.f("Downloads/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        self.assertIsNone(M.try_confirm("아니 잠깐, 다른 거 먼저"))
        self.assertIsNone(M.try_confirm("응"))
        self.assertTrue(a.exists())
        self.assertIsNone(M.try_confirm("응 그리고 메일도 지워줘"))  # not a bare yes

    def test_expired_plan(self):
        a = self.f("Downloads/a.pdf")
        M.handle(f'<macfile op="trash" path="{a}"/>', False, log=self.logs.append, runner=self.runner, now=time.time() - 700)
        self.assertIsNone(M.try_confirm("응"))
        self.assertTrue(a.exists())

    def test_changed_file_is_skipped(self):
        a = self.f("Downloads/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        a.write_text("changed content")
        c = M.try_confirm("네")
        self.assertFalse(c["ok"])
        self.assertTrue(a.exists())

    def test_tampered_plan_refused(self):
        a = self.f("Downloads/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        plan = json.loads(M.PLAN_FILE.read_text())
        plan["steps"][0]["src"] = str(self.f("Downloads/other.pdf"))
        M.PLAN_FILE.write_text(json.dumps(plan))
        c = M.try_confirm("응")
        self.assertFalse(c["ok"])
        self.assertTrue((self.dl / "other.pdf").exists())

    def test_trash_goes_to_trash_never_deleted(self):
        a = self.f("Downloads/a.pdf")
        self.f(".Trash/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        M.try_confirm("응")
        self.assertFalse(a.exists())
        self.assertTrue((M.TRASH / "a (2).pdf").exists())

    def test_rename_and_no_overwrite(self):
        a = self.f("Downloads/a.pdf")
        self.f("Downloads/b.pdf")
        r = self.handle(f'<macfile op="rename" path="{a}" name="b.pdf"/>')
        self.assertEqual(r[0]["tier"], "refused")
        for bad in ("../x.pdf", ".hidden", ""):
            self.assertEqual(self.handle(f'<macfile op="rename" path="{a}" name="{bad}"/>')[0]["tier"], "refused")
        self.handle(f'<macfile op="rename" path="{a}" name="논문.pdf"/>')
        M.try_confirm("응")
        self.assertTrue((self.dl / "논문.pdf").exists())

    def test_tidy_plan_by_type_skips_fresh_partial_hidden(self):
        for n in ("a.pdf", "b.png", "c.mp4", "d.zip", "e.xyz", ".hidden.pdf", "f.crdownload"):
            self.f(f"Downloads/{n}")
        self.f("Downloads/fresh.pdf", age=False)
        r = self.handle(f'<macfile op="tidy" path="{self.dl}" by="type"/>')
        self.assertEqual(r[0]["tier"], "confirm")
        self.assertIn("파일 5개", r[0]["say"])
        M.try_confirm("응")
        for rel in ("문서/a.pdf", "이미지/b.png", "영상/c.mp4", "압축/d.zip", "기타/e.xyz"):
            self.assertTrue((self.dl / rel).exists(), rel)
        for rel in (".hidden.pdf", "f.crdownload", "fresh.pdf"):
            self.assertTrue((self.dl / rel).exists(), rel)

    def test_tidy_by_date(self):
        p = self.f("Downloads/a.pdf")
        r = self.handle(f'<macfile op="tidy" path="{self.dl}" by="date"/>')
        M.try_confirm("응")
        self.assertTrue((self.dl / time.strftime("%Y-%m", time.localtime(OLD)) / "a.pdf").exists())

    def test_bulk_over_ten_needs_confirm_even_for_zip(self):
        for i in range(11):
            self.f(f"Downloads/many/{i}.txt")
        self.assertEqual(self.handle(f'<macfile op="zip" path="{self.dl / "many"}"/>')[0]["tier"], "confirm")

    def test_tainted_turn_confirms_everything_with_plan(self):
        self.f("Downloads/a.pdf")
        r = self.handle(f'<macfile op="list" path="{self.dl}"/>', tainted=True)
        self.assertEqual(r[0]["tier"], "confirm")
        self.assertIn("할까요", r[0]["say"])
        c = M.try_confirm("응")
        self.assertIn("파일 1개", c["say"])
        r = self.handle(f'<macfile op="mkdir" path="{self.dl / "x"}"/>', tainted=True)
        self.assertEqual(r[0]["tier"], "confirm")
        self.assertFalse((self.dl / "x").exists())

    def test_one_plan_for_several_tags(self):
        a, b = self.f("Downloads/a.pdf"), self.f("Downloads/b.pdf")
        r = self.handle(f'<macfile op="trash" path="{a}"/><macfile op="trash" path="{b}"/>')
        says = [x["say"] for x in r if x["say"]]
        self.assertEqual(len(says), 1)
        c = M.try_confirm("좋아")
        self.assertIn("2/2", c["say"])

    def test_vault_not_moved_into(self):
        a = self.f("Downloads/a.pdf")
        r = self.handle(f'<macfile op="move" path="{a}" to="{M.VAULT}"/>')
        self.assertEqual(r[0]["tier"], "refused")

    def test_audit_written_0600(self):
        a = self.f("Downloads/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        M.try_confirm("응")
        kinds = [x.get("tier") for x in self.audit()]
        self.assertIn("confirm", kinds)
        self.assertIn("confirmed", kinds)
        self.assertEqual(stat.S_IMODE(M.AUDIT.stat().st_mode), 0o600)
        self.assertNotIn(str(self.home), M.AUDIT.read_text().replace(str(self.home) + "/", "~/"))


class SystemOps(Base):
    def test_volume_mute_status_lock(self):
        r = self.handle('<macsys op="volume" level="30"/>')
        self.assertEqual(self.calls[-1], ["/usr/bin/osascript", "-e", "set volume output volume 30"])
        self.assertIn("30", r[0]["say"])
        self.handle('<macsys op="volume" step="+10"/>')
        self.assertEqual(self.calls[-1][-1], "set volume output volume 50")
        self.handle('<macsys op="mute" on="1"/>')
        self.assertEqual(self.calls[-1][-1], "set volume output muted true")
        r = self.handle('<macsys op="status"/>')
        self.assertIn("배터리 87% 충전 중", r[0]["say"])
        self.assertIn("와이파이 연결됨", r[0]["say"])
        self.handle('<macsys op="lock"/>')
        self.assertEqual(self.calls[-1], ["/usr/bin/pmset", "displaysleepnow"])

    def test_bad_volume_and_unavailable_ops(self):
        self.assertFalse(self.handle('<macsys op="volume" level="150"/>')[0]["ok"])
        self.assertFalse(self.handle('<macsys op="volume" level="30; do shell script"/>')[0]["ok"])
        n = len(self.calls)
        for op in ("quit_app", "brightness", "do_not_disturb", "shutdown", "restart", "logout"):
            r = self.handle(f'<macsys op="{op}"/>')
            self.assertEqual(r[0]["say"], M.NOT_AVAILABLE_LINE)
        self.assertEqual(len(self.calls), n)  # nothing executed

    def test_no_tcc_apis_used(self):
        import ast
        tree = ast.parse(Path(M.__file__).read_text())
        tree.body = tree.body[1:]  # code only, without the module docstring
        strings = " ".join(n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str))
        code = ast.unparse(tree)
        for bad in ("System Events", "tell application", "defaults write", "shutdown -", "/sbin/shutdown", "/usr/bin/sudo",
                    "rm -", "/bin/rm", "launchctl"):
            self.assertNotIn(bad, strings, bad)
        argv0 = {"/usr/bin/osascript", "/usr/bin/pmset", "/usr/sbin/networksetup", "/usr/sbin/ipconfig"}
        self.assertTrue({M.OSASCRIPT, M.PMSET} <= argv0)
        for bad in ("os.remove", "shutil.rmtree", "os.system", "shell=True"):
            self.assertNotIn(bad, code, bad)

    def test_tainted_system_ops_refused_except_status(self):
        self.assertEqual(self.handle('<macsys op="volume" level="10"/>', tainted=True)[0]["tier"], "refused")
        self.assertTrue(self.handle('<macsys op="status"/>', tainted=True)[0]["ok"])

    def test_open_app_uses_allowlist(self):
        r = self.handle('<macsys op="open_app" name="Terminal"/>')
        self.assertFalse(r[0]["ok"])
        r = self.handle('<macsys op="open_app" name="Notes"/>')
        self.assertTrue(r[0]["ok"])
        self.assertEqual(Path(self.calls[-1][0]).name, "open")
        self.assertEqual(self.calls[-1][1:], ["-a", "Notes"])

    def test_strip_and_limit(self):
        raw = "네<macfile op=\"list\" path=\"~/Downloads\"/> 끝<macsys op=\"status\"></macsys>"
        self.assertEqual(M.strip_tags(raw), "네 끝")
        self.assertEqual(len(M.parse("<macsys op=\"status\"/>" * 5)), 3)


if __name__ == "__main__":
    unittest.main()


class CaseAndUnicode(Base):  # verifier HIGH: APFS is case/normalisation-insensitive
    def test_code_tree_and_vault_case_bypass_refused(self):
        code = self.f("Desktop/haetae/secret.py")
        note = self.f("Desktop/haetae/brain/workspace/memory/facts.md")
        for raw in (str(self.home / "Desktop" / "HAETAE" / "secret.py"),
                    str(self.home / "Desktop" / "Haetae" / "BRAIN" / "workspace" / "memory" / "facts.md"),
                    str(self.home / "Desktop" / "haetae" / "brain" / "WORKSPACE" / "memory" / "facts.md")):
            with self.assertRaises(M.Refused, msg=raw):
                M.resolve(raw)
            r = self.handle(f'<macfile op="trash" path="{raw}"/>')
            self.assertEqual(r[0]["tier"], "refused", raw)
        r = self.handle(f'<macfile op="mkdir" path="{self.home / "Desktop" / "HAETAE" / "evil"}"/>')
        self.assertEqual(r[0]["tier"], "refused")
        self.assertFalse((self.home / "Desktop" / "haetae" / "evil").exists())
        self.assertTrue(code.exists() and note.exists())

    def test_move_into_vault_case_variant_refused(self):
        a = self.f("Downloads/a.pdf")
        r = self.handle(f'<macfile op="move" path="{a}" to="{self.home / "Desktop" / "HAETAE" / "brain" / "Workspace"}"/>')
        self.assertEqual(r[0]["tier"], "refused")

    def test_nfd_spelling_matches(self):
        import unicodedata
        folder = self.home / "Desktop" / "Haetae Results"
        nfd = unicodedata.normalize("NFD", str(folder / "x"))
        self.assertTrue(M.pathguard.within(nfd, folder))
        self.assertEqual(M.resolve(nfd, must_exist=False)[1], "export")

    def test_execute_time_recheck_uses_guard(self):
        a = self.f("Downloads/a.pdf")
        (self.home / "Documents" / "d").mkdir()
        self.handle(f'<macfile op="move" path="{a}" to="{self.home / "Documents" / "d"}"/>')
        plan = json.loads(M.PLAN_FILE.read_text())
        plan["steps"][0]["dst"] = str(self.home / "Desktop" / "HAETAE" / "a.pdf")
        plan["hash"] = M.plan_hash(plan["steps"])  # even a consistent forged plan is re-checked at run time
        M.PLAN_FILE.write_text(json.dumps(plan))
        c = M.try_confirm("응")
        self.assertFalse(c["ok"])
        self.assertTrue(a.exists())
        self.assertFalse((self.home / "Desktop" / "haetae" / "a.pdf").exists())


class ZipHardening(Base):
    def test_ratio_bomb_refused(self):
        z = self.dl / "bomb.zip"
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros.bin", b"\0" * (5 * 1024 * 1024))  # ~1000:1
        r = self.handle(f'<macfile op="unzip" path="{z}"/>')
        self.assertEqual(r[0]["tier"], "refused")
        self.assertIn("압축률", r[0]["say"])

    def test_total_cap_and_disk_margin(self):
        z = self.dl / "ok.zip"
        with zipfile.ZipFile(z, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("a.txt", os.urandom(2048))
        old = M.UNZIP_MAX_BYTES
        M.UNZIP_MAX_BYTES = 1024
        try:
            self.assertIn("500MB", self.handle(f'<macfile op="unzip" path="{z}"/>')[0]["say"])
        finally:
            M.UNZIP_MAX_BYTES = old
        old_m = M.UNZIP_DISK_MARGIN
        M.UNZIP_DISK_MARGIN = 10**18
        try:
            self.assertIn("디스크", self.handle(f'<macfile op="unzip" path="{z}"/>')[0]["say"])
        finally:
            M.UNZIP_DISK_MARGIN = old_m

    def test_control_chars_in_names_refused(self):
        z = self.dl / "ctl.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("a\x1b[31m.txt", "x")
        self.assertEqual(self.handle(f'<macfile op="unzip" path="{z}"/>')[0]["tier"], "refused")

    def test_quarantine_copied_to_every_extracted_item(self):
        z = self.dl / "q.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("d/a.txt", "x")
            zf.writestr("b.txt", "y")
        qv = b"0083;65f00000;Safari;"
        if not M.set_xattr(z, M.QUARANTINE, qv):
            self.skipTest("xattrs not supported here")
        self.handle(f'<macfile op="unzip" path="{z}"/>')
        out = self.dl / "q"
        for p in (out, out / "d", out / "d" / "a.txt", out / "b.txt"):
            self.assertEqual(M.get_xattr(p, M.QUARANTINE), qv, p)

    def test_downloads_zip_without_flag_gets_one(self):
        z = self.dl / "n.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("a.txt", "x")
        if not M.set_xattr(z, "com.example.probe", b"1"):
            self.skipTest("xattrs not supported here")
        self.handle(f'<macfile op="unzip" path="{z}"/>')
        q = M.get_xattr(self.dl / "n" / "a.txt", M.QUARANTINE)
        self.assertTrue(q and q.endswith(b";haetae;"), q)


class RaceAndConfirmText(Base):
    def test_rename_excl_never_overwrites(self):
        a, b = self.f("Downloads/a.txt", "A"), self.f("Downloads/b.txt", "B")
        with self.assertRaises(OSError):
            M.rename_excl(a, b)
        self.assertEqual(b.read_text(), "B")
        M.rename_excl(a, self.dl / "c.txt")
        self.assertEqual((self.dl / "c.txt").read_text(), "A")

    def test_trash_race_does_not_overwrite_existing_trash_item(self):
        a = self.f("Downloads/a.pdf", "new")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        orig_unique = M._unique
        (M.TRASH / "a.pdf").write_text("old")  # appears after planning; _unique picks a free name at run time
        M.try_confirm("응")
        self.assertEqual((M.TRASH / "a.pdf").read_text(), "old")
        self.assertEqual((M.TRASH / "a (2).pdf").read_text(), "new")
        self.assertIs(M._unique, orig_unique)

    def test_tainted_plan_names_files_and_destination(self):
        files = [self.f(f"Downloads/f{i}.pdf") for i in range(5)]
        (self.home / "Documents" / "보관").mkdir()
        r = self.handle(f'<macfile op="move" path="{"|".join(map(str, files))}" to="{self.home / "Documents" / "보관"}"/>',
                        tainted=True)
        say = r[0]["say"]
        for n in ("f0.pdf", "f1.pdf", "f2.pdf", "외 2개", "보관"):
            self.assertIn(n, say)
        M.try_confirm("아니")
        r = self.handle(f'<macfile op="trash" path="{files[0]}|{files[1]}"/>', tainted=True)
        self.assertIn("f0.pdf, f1.pdf", r[0]["say"])
        self.assertIn("휴지통", r[0]["say"])

    def test_phone_cannot_confirm_trash_but_can_confirm_move(self):
        a = self.f("Downloads/a.pdf")
        self.handle(f'<macfile op="trash" path="{a}"/>')
        c = M.try_confirm("응", channel="phone")
        self.assertFalse(c["ok"])
        self.assertTrue(a.exists())
        (self.home / "Documents" / "d").mkdir()
        self.handle(f'<macfile op="move" path="{a}" to="{self.home / "Documents" / "d"}"/>')
        self.assertTrue(M.try_confirm("응", channel="phone")["ok"])


class PathGuardTests(unittest.TestCase):
    def test_helper(self):
        import pathguard as G
        self.assertTrue(G.within("/home/X/Desktop/HAETAE/a", "/home/x/desktop/haetae", follow_symlinks=False))
        self.assertFalse(G.within("/home/x/Desktop/haetae2/a", "/home/x/Desktop/haetae", follow_symlinks=False))
        self.assertTrue(G.within("/a/b/../c", "/a/c", follow_symlinks=False))
        self.assertTrue(G.same("/A/ß", "/a/ss", follow_symlinks=False))  # casefold
        self.assertEqual(G.rel_parts("/A/b/C", "/a", follow_symlinks=False), ("b", "C"))
        self.assertIsNone(G.rel_parts("/x/y", "/a", follow_symlinks=False))


class MacActionsGuard(unittest.TestCase):
    def test_check_path_uses_case_insensitive_guard(self):
        import inspect
        self.assertIn("pathguard.within", inspect.getsource(macactions._within))
        with tempfile.TemporaryDirectory() as d:
            base = Path(d).resolve() / "Allowed"
            (base / "sub").mkdir(parents=True)
            self.assertTrue(macactions._within(Path(str(base).upper()) / "SUB", base))
            self.assertFalse(macactions._within(base.parent / "Other", base))


class ReverifyLows(Base):
    def test_auto_step_rechecks_source_path_at_run_time(self):
        (self.home / "Desktop" / "haetae" / "x").mkdir(parents=True, exist_ok=True)
        forged = [{"kind": "zip", "src": str(self.home / "Desktop" / "HAETAE" / "x"),
                   "dst": str(self.dl / "x.zip")}]  # no fp: auto-style step
        done, problems = M.run_steps(forged, recheck=False)
        self.assertEqual(done, 0)
        self.assertFalse((self.dl / "x.zip").exists())

    def test_failed_unzip_leaves_no_partial_output(self):
        z = self.dl / "p.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("a.txt", "x" * 100)
            zf.writestr("b.txt", "y" * 100)
        real = M.Refused
        calls = []
        orig = M.set_xattr

        def boom(*a, **k):
            raise OSError(28, "No space left on device")
        old_q = M._quarantine_value
        M._quarantine_value = lambda src: b"0081;0;t;"
        M.set_xattr = boom
        try:
            r = self.handle(f'<macfile op="unzip" path="{z}"/>')
        finally:
            M.set_xattr, M._quarantine_value = orig, old_q
        self.assertFalse(r[0]["ok"])
        self.assertFalse((self.dl / "p").exists())
        self.assertTrue(any(x.name.startswith("p (풀기 실패)") for x in M.TRASH.iterdir()))
