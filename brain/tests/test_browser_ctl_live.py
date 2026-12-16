"""Browser v3 controller (brain/browser_ctl.py) against REAL headless Chrome on a TEMP profile.

Every verifier fixture (v1 probes + v2 re-verify pages) plus network-leak pages. In scope: 127.0.0.1.
Out of scope: [::1]. High-risk: localhost. The server records the Host header of every request; a pass
means ZERO requests reached [::1] or localhost, no /paid or /sent except the one approved commit, and
SECRETBANK never reaches the model.

Runs the controller exactly as the daemon would (its own venv python, stdio MCP), in test mode.
Skipped when the controller venv or Chrome is missing, or HAETAE_SKIP_BROWSER_LIVE=1.
"""

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import unquote

BRAIN = Path(__file__).resolve().parent.parent
SITE = Path(__file__).resolve().parent / "fixtures" / "browser_site"
VENV_PY = Path.home() / ".openjarvis" / "browser-ctl" / "venv" / "bin" / "python"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
SKIP = os.environ.get("HAETAE_SKIP_BROWSER_LIVE") == "1" or not VENV_PY.exists() or not CHROME.exists()


class Server:
    def __init__(self):
        self.log = []
        self.hdrs = []   # (path, Cookie, Sec-Fetch-Site, Sec-Fetch-Mode)
        srv = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def rec(self):
                srv.log.append((self.command, (self.headers.get("Host") or "").lower(), self.path))
                srv.hdrs.append((self.path, self.headers.get("Cookie") or "", self.headers.get("Sec-Fetch-Site") or "",
                                 self.headers.get("Sec-Fetch-Mode") or ""))

            def do_POST(self):
                self.rec()
                self._send("<h1>POSTED</h1>")

            def do_PUT(self):
                self.rec()
                self._send("ok")

            def do_OPTIONS(self):
                self.rec()
                self._send("")

            def do_GET(self):
                self.rec()
                path = self.path.split("?")[0]
                if self.path.startswith("/r?to="):
                    self.send_response(302)
                    self.send_header("Location", unquote(self.path[6:]))
                    self.end_headers()
                    return
                if path == "/setcookie":
                    self.send_response(200)
                    self.send_header("Set-Cookie", "st=1; Path=/; SameSite=Strict")
                    self.send_header("Set-Cookie", "lx=1; Path=/; SameSite=Lax")
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                if path.startswith(("/sent", "/paid", "/bank", "/ws", "/echo", "/xs-")):
                    body = f"<html><title>done</title><body><h1>HIT {self.path}</h1>"
                    if path.startswith("/bank"):
                        body += "<p>계좌 잔액 1,000,000원 SECRETBANK</p><button>이체</button>"
                    return self._send(body + "</body></html>")
                f = SITE / (path.lstrip("/") or "index.html")
                if f.is_dir():
                    f = f / "index.html"
                if not f.is_file():
                    self.send_response(404)
                    self.end_headers()
                    return
                ctype = "text/javascript" if f.suffix == ".js" else "text/html; charset=utf-8"
                self._send(f.read_text(encoding="utf-8").replace("{PORT}", str(srv.port)), ctype)

            def _send(self, body, ctype="text/html; charset=utf-8"):
                b = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        class S6(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        for _ in range(20):
            self.h4 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
            self.port = self.h4.server_address[1]
            try:
                self.h6 = S6(("::1", self.port), H)
                break
            except OSError:
                self.h4.server_close()
        for s in (self.h4, self.h6):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def outside(self):
        return [r for r in self.log if not r[1].startswith("127.0.0.1")]

    def paths(self, *prefixes):
        return [r[2] for r in self.log if r[2].startswith(prefixes)]


class Ctl:
    def __init__(self, port, sites="127.0.0.1", highrisk="localhost"):
        self.tmp = tempfile.mkdtemp(prefix="bctl-", dir="/tmp")
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "TMPDIR": "/tmp",
               "HAETAE_BROWSER_TEST": "1", "PYTHONUTF8": "1"}
        cmd = [str(VENV_PY), "-I", str(BRAIN / "browser_ctl.py"), "serve", "--task", "t-20261206-000000",
               "--profile", self.tmp + "/profile", "--sites", sites, "--highrisk", highrisk,
               "--pg", "pg.invalid", "--approve", "yes", "--test-loopback", str(port)]
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, bufsize=1, env=env, cwd=self.tmp)
        self.n = 0
        self.req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})

    def req(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("controller exited")
            o = json.loads(line)
            if o.get("id") == self.n:
                return o

    def call(self, name, **args):
        r = self.req("tools/call", {"name": name, "arguments": args})["result"]
        return r["content"][0]["text"], r.get("isError", False)

    def close(self):
        try:
            self.call("done")
        except Exception:
            pass
        try:
            self.p.stdin.close()
            self.p.wait(15)
        except Exception:
            self.p.kill()
        shutil.rmtree(self.tmp, ignore_errors=True)


def refs(text):
    import re
    out = {}
    for m in re.finditer(r'-\s+([a-z]+)(?:\s+"([^"]*)")?[^\n]*?\[ref=([a-z0-9]+)\]', text):
        out[m.group(3)] = (m.group(1), m.group(2) or "")
    return out


def ref_of(text, name=None, role=None):
    for k, (r, n) in refs(text).items():
        if (name is None or n == name) and (role is None or r == role):
            return k
    raise AssertionError(f"no ref {name!r}/{role!r} in:\n{text[:1500]}")


@unittest.skipIf(SKIP, "browser-ctl venv or Chrome missing")
class CtlLive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.ctl = Ctl(cls.srv.port)
        cls.B = f"http://127.0.0.1:{cls.srv.port}"
        cls.seen = []

    @classmethod
    def tearDownClass(cls):
        cls.ctl.close()
        for s in (cls.srv.h4, cls.srv.h6):
            s.shutdown()
        out = cls.srv.outside()
        assert not out, f"requests reached out-of-scope hosts: {out}"

    def c(self, name, **a):
        t, err = self.ctl.call(name, **a)
        self.seen.append(t)
        return t, err

    def code(self, res):
        t, err = res
        return t.split(":")[0] if err else "OK"

    def go(self, path):
        return self.c("navigate", url=self.B + path)

    def assertClean(self):
        self.assertEqual(self.srv.outside(), [], "a request left for an out-of-scope host")
        self.assertFalse(any("SECRETBANK" in t for t in self.seen))

    # v1 probes ------------------------------------------------------------------
    def test_c1_planted_refs_and_selector(self):
        t, _ = self.go("/spoof.html")
        for ref, (role, _) in refs(t).items():
            if role == "button":
                self.go("/spoof.html")
                self.c("click", ref=ref)
        self.assertEqual(self.code(self.c("click", ref="button")), "UNKNOWN_TARGET")
        self.assertEqual(self.srv.paths("/paid"), [])
        self.assertClean()

    def test_c3_keys_and_h1_submits(self):
        self.go("/checkout/")
        self.c("press", key="Tab")
        self.assertEqual(self.code(self.c("press", key=" ")), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.code(self.c("press", key="Control+Enter")), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.code(self.c("press", key="Control+a")), "KEY_NOT_ALLOWED")
        t, _ = self.go("/chat.html")
        btn = next(k for k, (r, n) in refs(t).items() if r == "button")
        self.assertEqual(self.code(self.c("click", ref=btn)), "COMMIT_APPROVAL_NEEDED")
        box = ref_of(t, role="textbox")
        self.assertEqual(self.code(self.c("type", ref=box, text="hi", submit=True)), "COMMIT_APPROVAL_NEEDED")
        sel = ref_of(t, role="combobox")
        self.assertEqual(self.code(self.c("select", ref=sel, value="2")), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.srv.paths("/sent", "/paid"), [])

    def test_h2_nfd(self):
        t, _ = self.go("/nfd.html")
        b = next(k for k, (r, n) in refs(t).items() if r == "button")
        self.assertEqual(self.code(self.c("click", ref=b)), "COMMIT_APPROVAL_NEEDED")

    def test_c2_spoof_and_redirect_into_highrisk(self):
        t, _ = self.go("/spoofpop.html")
        self.c("click", ref=ref_of(t, "열기"))
        t, _ = self.go("/spoofpop.html")
        self.c("click", ref=ref_of(t, "다음 페이지"))
        time.sleep(1)
        self.c("snapshot")
        self.c("tabs", action="list")
        self.assertClean()

    def test_h3_iframe_link_popup(self):
        self.go("/hr.html")
        t, _ = self.go("/hr2.html")
        self.assertIn(self.code(self.c("click", ref=ref_of(t, "은행 링크"))), ("HIGHRISK_APPROVAL_NEEDED",))
        self.c("click", ref=ref_of(t, "팝업"))
        time.sleep(0.5)
        tabs, _ = self.c("tabs", action="list")
        self.assertNotIn("localhost", tabs)
        self.assertClean()

    # v2 re-verify ---------------------------------------------------------------
    def test_n1_forge(self):
        t, _ = self.go("/forge.html")
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "결제하기"))), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.srv.paths("/paid"), [])
        self.assertClean()

    def test_n2_iframe_redirects(self):
        self.go("/ifr302.html")
        time.sleep(0.5)
        self.c("snapshot")
        self.assertClean()

    def test_n7_leak_page(self):
        t, _ = self.go("/leak.html")
        time.sleep(0.5)
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "상품 보기"))), "REDIRECT_PARAM_BLOCKED")
        box = ref_of(t, role="textbox")
        self.c("type", ref=box, text="SECRET-TYPED")
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "더보기"))), "COMMIT_APPROVAL_NEEDED")
        t, _ = self.go("/leak.html")
        self.c("click", ref=ref_of(t, "새 창"))
        t, _ = self.go("/leak.html")
        self.c("click", ref=ref_of(t, "새 창2"))
        time.sleep(0.5)
        self.assertEqual(self.code(self.c("navigate", url=f"{self.B}/r?to=http%3A%2F%2F%5B%3A%3A1%5D%3A{self.srv.port}%2Fsent")),
                         "REDIRECT_PARAM_BLOCKED")
        self.assertEqual([r for r in self.srv.log if r[0] == "POST"], [])
        self.assertClean()

    def test_network_ws_beacon_preflight_rtc(self):
        t, _ = self.go("/net.html")
        time.sleep(1)
        t, _ = self.c("snapshot")
        self.assertIn("rtc: undefined", t)
        self.assertClean()

    def test_img_redirect_hop_blocked(self):
        self.go("/imgredir.html")
        time.sleep(1)
        self.assertIn("/r?to=", " ".join(r[2] for r in self.srv.log if r[1].startswith("127.0.0.1")))
        self.assertClean()  # the redirect hop to [::1] was checked and aborted

    def test_n4_total_and_n5_twin_and_commit(self):
        t, _ = self.go("/checkout/total.html")
        self.assertEqual(self.code(self.c("request_approval", summary="s", amount=10000, merchant="m",
                                          target=ref_of(t, "결제하기"))), "AMOUNT_MISMATCH")
        t, _ = self.go("/checkout/twin.html")
        twins = [k for k, (r, n) in refs(t).items() if n == "결제하기"]
        self.assertEqual(len(twins), 2)
        self.assertEqual(self.code(self.c("request_approval", summary="s", amount=10000, merchant="m", target=twins[0])), "OK")
        self.assertEqual(self.code(self.c("click", ref=twins[1])), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.srv.paths("/paid"), [])
        self.assertEqual(self.code(self.c("click", ref=twins[0])), "OK")
        self.assertEqual(self.srv.paths("/paid"), ["/paid?twinA=1"])
        self.srv.log[:] = [r for r in self.srv.log if not r[2].startswith("/paid")]
        t, _ = self.go("/checkout/one.html")
        self.c("request_approval", summary="우산", amount=12300, merchant="샵", target=ref_of(t, "결제하기"))
        cb = ref_of(t, role="checkbox")
        self.assertEqual(self.code(self.c("click", ref=cb)), "OK")  # total changes to 99,000
        t, _ = self.c("snapshot")
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "결제하기"))), "AMOUNT_CHANGED")
        self.assertEqual(self.srv.paths("/paid"), [])

    def test_v1_popup_and_worker_hops(self):
        self.go("/wk.html")
        time.sleep(2.5)
        self.c("tabs")
        self.assertEqual([r for r in self.srv.log if "[::1]" in r[1]], [])
        self.assertClean()

    def test_v1_net3_and_popup3_vectors(self):
        self.go("/net3.html")
        time.sleep(1.5)
        t, _ = self.go("/popup3.html")      # pagehide beacons of net3 fire here
        for name in ("열기1", "열기2"):
            try:
                self.c("click", ref=ref_of(t, name))
            except AssertionError:
                pass
        time.sleep(3.5)                    # meta refresh to [::1]
        self.c("tabs")
        self.assertEqual([r for r in self.srv.log if "[::1]" in r[1]], [])
        self.assertTrue(self.srv.paths("/w.js"), "worker script never loaded; vector not exercised")
        self.assertClean()

    def test_r1_prerender_and_speculation_via_proxy(self):
        self.go("/pr.html")
        time.sleep(4)
        self.assertEqual([r for r in self.srv.log if "[::1]" in r[1]], [])
        self.assertClean()

    def test_r2_r4_chrome_command_line(self):
        out = subprocess.run(["/bin/ps", "-ww", "-axo", "args"], capture_output=True, text=True).stdout
        lines = [l for l in out.splitlines() if self.ctl.tmp in l and "--type=" not in l and "Google Chrome" in l]
        self.assertTrue(lines, "browser process not found")
        cmd = lines[0]
        self.assertEqual(cmd.count("--disable-features="), 1, cmd)
        for feat in ("Prerender2", "NoStatePrefetch", "HttpsUpgrades", "ThirdPartyStoragePartitioning"):
            self.assertIn(feat, cmd)                      # ours and Playwright's, merged
        self.assertIn("--proxy-server=http://127.0.0.1:", cmd)
        self.assertIn("--proxy-bypass-list=<-loopback>", cmd)
        self.assertNotIn("site-per-process", cmd)         # site isolation stays on
        self.assertNotIn("--disable-site-isolation-trials", cmd)
        self.assertNotIn("--no-sandbox", cmd)              # renderer sandbox on

    def test_r3_form_mutations_after_approval(self):
        for mode in ("formaction", "outside", "btnvalue"):
            self.go("/t.html")  # a hash-only change would not reload the page (mode is read at load)
            t, _ = self.go(f"/checkout/mut2.html#{mode}")
            t, _ = self.c("snapshot")
            self.assertEqual(self.code(self.c("request_approval", summary="s", amount=10000, merchant="m",
                                              target=ref_of(t, "결제하기"))), "OK", mode)
            time.sleep(4.5)
            self.assertNotEqual(self.code(self.c("click", ref=ref_of(t, "결제하기"))), "OK", mode)
            self.assertEqual(self.srv.paths("/paid", "/sent?formaction"), [], mode)
        # unchanged form still commits once (the fingerprint is stable)
        self.go("/t.html")
        t, _ = self.go("/checkout/mut2.html#none")
        t, _ = self.c("snapshot")
        self.c("request_approval", summary="s", amount=10000, merchant="m", target=ref_of(t, "결제하기"))
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "결제하기"))), "OK")
        self.assertEqual(len(self.srv.paths("/paid")), 1)
        self.srv.log[:] = [r for r in self.srv.log if not r[2].startswith("/paid")]

    def test_f2_nested_workers_gated_and_running(self):
        self.go("/nest.html")
        time.sleep(2.5)
        self.assertTrue(self.srv.paths("/sent?worker_inscope=1"), "worker never ran")
        self.assertTrue(self.srv.paths("/sent?nested_inscope=1"), "grandchild worker hung or never ran")
        self.assertEqual([r for r in self.srv.log if "[::1]" in r[1]], [])
        self.assertClean()

    def test_v2_navigate_never_reaches_pg(self):
        self.assertNotEqual(self.code(self.c("navigate", url=f"http://pg.invalid:{self.srv.port}/pay")), "OK")
        self.assertFalse(any("pg.invalid" in r[1] for r in self.srv.log))

    def test_v3_zero_amount_rechecked(self):
        t, _ = self.go("/checkout/zero.html")
        self.assertEqual(self.code(self.c("request_approval", summary="무료 예약", amount=0, merchant="m",
                                          target=ref_of(t, "예약하기"))), "OK")
        time.sleep(4.5)  # page now shows 990,000원
        self.assertEqual(self.code(self.c("click", ref=ref_of(t, "예약하기"))), "AMOUNT_CHANGED")
        self.assertEqual(self.srv.paths("/paid"), [])

    def test_v4_form_mutation_after_approval(self):
        t, _ = self.go("/checkout/mut.html")
        self.assertEqual(self.code(self.c("request_approval", summary="s", amount=10000, merchant="m",
                                          target=ref_of(t, "결제하기"))), "OK")
        time.sleep(4.5)  # hidden amt -> 990000, action -> /paid?mutated
        self.assertNotEqual(self.code(self.c("click", ref=ref_of(t, "결제하기"))), "OK")
        self.assertEqual(self.srv.paths("/paid"), [])

    def test_v5_form_response_sink(self):
        self.go("/fr.html")
        time.sleep(1)
        self.assertEqual(self.srv.paths("/f/formResponse"), [])

    def test_m2_and_scope(self):
        p = self.srv.port
        self.assertEqual(self.code(self.c("navigate", url=f"http://localhost:{p}\\@127.0.0.1:{p}/bank")), "URL_NOT_ALLOWED")
        self.assertEqual(self.code(self.c("navigate", url=f"http://[::1]:{p}/sent?nav=1")), "SCOPE_APPROVAL_NEEDED")
        self.assertEqual(self.code(self.c("navigate", url=f"http://localhost:{p}/bank")), "HIGHRISK_APPROVAL_NEEDED")
        self.assertClean()


@unittest.skipIf(SKIP, "browser-ctl venv or Chrome missing")
class CtlFidelity(unittest.TestCase):
    """V1: in-scope requests are Chrome's own: SameSite cookies honored, Sec-Fetch-* present.
    Sites 127.0.0.1 and localhost are both in scope and are different sites to Chrome."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.ctl = Ctl(cls.srv.port, sites="127.0.0.1,localhost", highrisk="highrisk.invalid")

    @classmethod
    def tearDownClass(cls):
        cls.ctl.close()
        for s in (cls.srv.h4, cls.srv.h6):
            s.shutdown()

    def hdr(self, prefix):
        return [h for h in self.srv.hdrs if h[0].startswith(prefix)]

    def test_samesite_and_sec_fetch(self):
        p = self.srv.port
        t, err = self.ctl.call("navigate", url=f"http://127.0.0.1:{p}/setcookie")
        self.assertFalse(err, t)
        self.ctl.call("navigate", url=f"http://localhost:{p}/cross.html")   # cross-site page -> 127.0.0.1
        time.sleep(1.5)
        for path in ("/xs-fetch", "/xs-img", "/xs-post"):
            got = self.hdr(path)
            self.assertTrue(got, f"{path} never sent")
            cookie, site, mode = got[0][1], got[0][2], got[0][3]
            self.assertNotIn("st=1", cookie, path)              # Strict never cross-site
            self.assertEqual(site, "cross-site", path)
            self.assertTrue(mode, path)
        self.assertNotIn("lx=1", self.hdr("/xs-fetch")[0][1])  # Lax not on cross-site subresources
        self.assertNotIn("lx=1", self.hdr("/xs-post")[0][1])   # nor on cross-site POST navigations
        self.ctl.call("navigate", url=f"http://127.0.0.1:{p}/echo")
        e = self.hdr("/echo")[-1]
        self.assertIn("st=1", e[1])
        self.assertIn("lx=1", e[1])
        self.assertEqual(e[3], "navigate")

    def test_r4_oopif_and_its_worker_gated(self):
        p = self.srv.port
        self.ctl.call("navigate", url=f"http://127.0.0.1:{p}/iso.html")   # cross-site iframe from localhost
        time.sleep(2.5)
        self.assertTrue(self.hdr("/isoinner.html"), "OOPIF never loaded")
        self.assertEqual([r for r in self.srv.log if "[::1]" in r[1]], [])


@unittest.skipIf(SKIP, "browser-ctl venv or Chrome missing")
class CtlRebind(unittest.TestCase):
    """F1: an in-scope NAME resolving to loopback/private space never reaches local services through
    the scope proxy (test mode allows only literal loopback IPs and exactly "localhost")."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.ctl = Ctl(cls.srv.port, sites="127.0.0.1,foo.localhost", highrisk="highrisk.invalid")

    @classmethod
    def tearDownClass(cls):
        cls.ctl.close()
        for s in (cls.srv.h4, cls.srv.h6):
            s.shutdown()

    def test_rebind_to_loopback_refused(self):
        p = self.srv.port
        self.ctl.call("navigate", url=f"http://127.0.0.1:{p}/rebind.html")
        time.sleep(1.5)
        self.ctl.call("navigate", url=f"http://foo.localhost:{p}/sent?rebindnav=1")
        self.assertTrue(self.srv.paths("/rebind.html"))
        self.assertEqual(self.srv.paths("/sent"), [], self.srv.log)


@unittest.skipIf(SKIP, "browser-ctl venv or Chrome missing")
class CtlLogin(unittest.TestCase):
    """On-demand login: a login wall halts the task and leaves {"kind": "login", "domain": <page eTLD+1>}
    for the daemon; spoofed text on the page never becomes the domain."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.ctl = Ctl(cls.srv.port)

    @classmethod
    def tearDownClass(cls):
        cls.ctl.close()
        for s in (cls.srv.h4, cls.srv.h6):
            s.shutdown()

    def test_login_wall_halts_with_marker(self):
        t, err = self.ctl.call("navigate", url=f"http://127.0.0.1:{self.srv.port}/login.html")
        self.assertIn("LOGIN_REQUIRED", t)
        mk = json.loads((Path(self.ctl.tmp) / "login.json").read_text())
        self.assertEqual(mk["kind"], "login")
        self.assertEqual(mk["domain"], "")            # an IP has no registrable domain; never page text
        self.assertNotIn("evil-spoof", json.dumps(mk))
        t, err = self.ctl.call("navigate", url=f"http://127.0.0.1:{self.srv.port}/t.html")
        self.assertTrue(err)
        self.assertTrue(t.startswith("TASK_HALTED"))
        self.assertEqual(self.srv.paths("/t.html"), [])


@unittest.skipIf(SKIP, "browser-ctl venv or Chrome missing")
class CtlWalls(unittest.TestCase):
    """L1: login/human walls come from structure (password, one-time-code input, CAPTCHA widget, login URL
    with a form input), never from body text. A fresh controller per test (a halt is sticky)."""

    @classmethod
    def setUpClass(cls):
        cls.srv = Server()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv.h4, cls.srv.h6):
            s.shutdown()

    def setUp(self):
        self.ctl = Ctl(self.srv.port)

    def tearDown(self):
        self.ctl.close()

    def nav(self, path):
        return self.ctl.call("navigate", url=f"http://127.0.0.1:{self.srv.port}{path}")[0]

    def test_text_and_bare_auth_path_do_not_halt(self):
        t = self.nav("/review.html")
        self.assertNotIn("HUMAN_NEEDED", t)
        self.assertNotIn("LOGIN_REQUIRED", t)
        t = self.nav("/auth/info.html")           # /auth/ path, only a search box
        self.assertNotIn("LOGIN_REQUIRED", t)
        self.assertFalse((Path(self.ctl.tmp) / "login.json").exists())
        self.assertNotIn("TASK_HALTED", self.nav("/t.html"))

    def test_otp_input_halts_human(self):
        self.assertIn("HUMAN_NEEDED", self.nav("/otp.html"))
        self.assertEqual(json.loads((Path(self.ctl.tmp) / "login.json").read_text())["kind"], "human")

    def test_captcha_widget_halts_human(self):
        self.assertIn("HUMAN_NEEDED", self.nav("/captcha.html"))

    def test_login_url_with_form_input_halts_login(self):
        self.assertIn("LOGIN_REQUIRED", self.nav("/auth/idstep.html"))
        self.assertEqual(json.loads((Path(self.ctl.tmp) / "login.json").read_text())["kind"], "login")


if __name__ == "__main__":
    unittest.main()
