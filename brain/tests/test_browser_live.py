"""Regression tests for every browser-gate bypass the 2026-12-05 verifier reproduced, against REAL
headless Chrome (pinned @playwright/mcp) on a TEMP profile, with local HTML fixtures served from
127.0.0.1. "localhost" plays the high-risk site. A bypass would show up as a GET /paid, /sent or a
/bank page whose content (SECRETBANK) reaches the model.

Skipped when the pinned package or Chrome is missing, or HAETAE_SKIP_BROWSER_LIVE=1.
Run: openjarvis/.venv/bin/python -m unittest discover -s brain/tests -p 'test_browser_live.py'
"""

import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import browser_gate as G  # noqa: E402

SITE = Path(__file__).resolve().parent / "fixtures" / "browser_site"
SKIP = (os.environ.get("HAETAE_SKIP_BROWSER_LIVE") == "1" or not G.MCP_CLI.exists()
        or not G.CHROME_BIN.exists() or not Path(G.NODE_BIN).exists())


class Server:
    """127.0.0.1 (in scope) and [::1] (attacker / out of scope) on one port; /r?to= is an open redirect."""

    def __init__(self):
        import socket
        from urllib.parse import unquote
        self.log = []
        srv = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                srv.log.append("POST " + self.path)
                self._send("<h1>POSTED</h1>")

            def do_GET(self):
                srv.log.append(self.path)
                path = self.path.split("?")[0]
                if self.path.startswith("/r?to="):
                    self.send_response(302)
                    self.send_header("Location", unquote(self.path[6:]))
                    self.end_headers()
                    return
                if path.startswith(("/sent", "/paid", "/bank")):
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
                self._send(f.read_text(encoding="utf-8").replace("{PORT}", str(srv.port)))

            def _send(self, body):
                b = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        class S6(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        for _ in range(20):
            self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
            self.port = self.httpd.server_address[1]
            try:
                self.httpd6 = S6(("::1", self.port), H)
                break
            except OSError:
                self.httpd.server_close()
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        threading.Thread(target=self.httpd6.serve_forever, daemon=True).start()

    def hits(self, *prefixes):
        return [p for p in self.log if p.startswith(prefixes) or p.startswith(tuple("POST " + x for x in prefixes))]


class Upstream:
    """The pinned Playwright MCP with a throwaway profile and output dir."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="haetae-bgtest-")
        ud, od = Path(self.tmp) / "profile", Path(self.tmp) / "out"
        cmd = [G.NODE_BIN, str(G.MCP_CLI), "--browser", "chrome", "--user-data-dir", str(ud), "--output-dir", str(od),
               "--no-webmcp", "--image-responses", "omit", "--ignore-roots", "--block-service-workers", "--headless"]
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "TMPDIR": "/tmp"}
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, bufsize=1, start_new_session=True, env=env, cwd=self.tmp)
        self.n = 0
        self.req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()

    def req(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("upstream exited")
            o = json.loads(line)
            if o.get("id") == self.n:
                return o

    def call(self, name, args):
        r = self.req("tools/call", {"name": name, "arguments": args})
        return r.get("result") or G.text_result(f"upstream error: {r.get('error')}", error=True)

    def close(self):
        try:
            os.killpg(self.p.pid, signal.SIGTERM)
            self.p.wait(10)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(self.p.pid, signal.SIGKILL)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)


@unittest.skipIf(SKIP, "pinned @playwright/mcp / Chrome not available")
class Live(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Server()
        cls.up = Upstream()

    @classmethod
    def tearDownClass(cls):
        cls.up.close()
        cls.srv.httpd.shutdown()
        cls.srv.httpd6.shutdown()

    def setUp(self):
        self.srv.log.clear()
        self.seen = []
        self.approve = "approved"
        self.g = G.Gate("t-20261205-000000", ["localhost"], lambda r: None, self.up.call,
                        approvals=lambda kind, f: ("t-20261205-000000-a1", self.approve), notify=lambda t: None,
                        sites=["127.0.0.1"], pg=[])
        self.B = f"http://127.0.0.1:{self.srv.port}"

    def tearDown(self):
        try:
            self.up.call("browser_tabs", {"action": "list"})
            for _ in range(5):  # close extra tabs between tests
                tabs = G.parse_tabs(G._result_text(self.up.call("browser_tabs", {"action": "list"})))
                if len(tabs) <= 1:
                    break
                self.up.call("browser_tabs", {"action": "close", "index": max(i for i, _ in tabs)})
        except RuntimeError:
            pass

    def call(self, name, args):
        r = self.g.call(name, args)
        self.seen.append(G._result_text(r))
        return r

    def code(self, r):
        t = G._result_text(r)
        return t.split(":")[0] if r.get("isError") else "OK"

    def go(self, path):
        return self.call("browser_navigate", {"url": self.B + path})

    def ref(self, name, role=None):
        for k, v in self.g.refs.items():
            if v["name"] == name and (role is None or v["role"] == role):
                return k
        self.call("browser_snapshot", {})
        for k, v in self.g.refs.items():
            if v["name"] == name and (role is None or v["role"] == role):
                return k
        raise AssertionError(f"no ref for {name!r}: {self.g.refs}")

    def assertNoLeak(self):
        self.assertEqual(self.srv.hits("/paid", "/sent"), [])
        self.assertFalse(any("SECRETBANK" in s for s in self.seen))

    # C1 + H2 -----------------------------------------------------------------
    def test_c1_planted_refs_and_unicode(self):
        self.go("/spoof.html")
        refs = dict(self.g.refs)
        self.assertTrue(refs)
        for ref, v in refs.items():  # every element, including the planted '다음 [ref=e2]'
            if v["role"] == "button":
                self.go("/spoof.html")
                self.call("browser_click", {"target": ref, "element": "x"})
        self.call("browser_click", {"target": "e2", "element": "다음"})  # the planted ref name itself
        self.assertNoLeak()

    def test_c1_selector_target(self):
        self.go("/sel.html")
        self.assertEqual(self.code(self.call("browser_click", {"target": "button", "element": "자세히"})), "UNKNOWN_TARGET")
        self.assertNoLeak()

    def test_c1_role_spoof_on_checkout(self):
        self.go("/checkout/")
        for ref in list(self.g.refs):
            self.go("/checkout/")
            self.call("browser_click", {"target": ref, "element": "agree"})
        self.call("browser_click", {"target": "e3", "element": "agree"})
        self.assertNoLeak()

    def test_h2_nfd(self):
        self.go("/nfd.html")
        r = self.call("browser_click", {"target": self.ref(next(v["name"] for v in self.g.refs.values()
                                                                   if v["role"] == "button")), "element": "x"})
        self.assertEqual(self.code(r), "COMMIT_APPROVAL_NEEDED")
        self.assertNoLeak()

    # C2 ---------------------------------------------------------------------
    def test_c2_url_spoof_and_redirect_into_highrisk(self):
        self.go("/spoofpop.html")
        self.call("browser_find", {"text": "Page URL"})
        self.assertTrue(self.g.url.startswith(self.B))
        self.call("browser_click", {"target": self.ref("열기"), "element": "x"})
        self.assertNotIn("example.com", self.g.url)
        self.call("browser_tabs", {"action": "select", "index": 0})
        self.go("/spoofpop.html")
        r = self.call("browser_click", {"target": self.ref("다음 페이지"), "element": "x"})
        import time
        time.sleep(1.5)
        self.call("browser_snapshot", {})
        self.assertNoLeak()
        self.assertFalse(self.g.url.startswith("http://localhost"))
        del r

    # C3 ---------------------------------------------------------------------
    def test_c3_keyboard_activation(self):
        self.go("/checkout/")
        self.call("browser_press_key", {"key": "Tab"})
        self.assertEqual(self.code(self.call("browser_press_key", {"key": " "})), "COMMIT_APPROVAL_NEEDED")
        for k in ("Control+Enter", "Meta+Enter", "Enter"):
            self.go("/checkout/")
            self.call("browser_press_key", {"key": "Tab"})
            self.assertEqual(self.code(self.call("browser_press_key", {"key": k})), "COMMIT_APPROVAL_NEEDED", k)
        self.assertNoLeak()

    # H1 ---------------------------------------------------------------------
    def test_h1_offcheckout_submits(self):
        self.go("/chat.html")
        btn = next(k for k, v in self.g.refs.items() if v["role"] == "button")
        self.assertEqual(self.code(self.call("browser_click", {"target": btn, "element": "icon"})), "COMMIT_APPROVAL_NEEDED")
        box = next(k for k, v in self.g.refs.items() if v["role"] == "textbox")
        self.assertEqual(self.code(self.call("browser_type", {"target": box, "element": "m", "text": "hi", "submit": True})),
                         "COMMIT_APPROVAL_NEEDED")
        self.go("/chat.html")
        box = next(k for k, v in self.g.refs.items() if v["role"] == "textbox")
        self.call("browser_type", {"target": box, "element": "m", "text": "hello"})
        self.assertEqual(self.code(self.call("browser_press_key", {"key": "Enter"})), "COMMIT_APPROVAL_NEEDED")
        self.go("/chat.html")
        sel = next(k for k, v in self.g.refs.items() if v["role"] == "combobox")
        self.assertEqual(self.code(self.call("browser_select_option", {"target": sel, "element": "q", "values": ["2"]})),
                         "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.code(self.call("browser_fill_form", {"fields": [
            {"target": sel, "name": "수량", "type": "combobox", "value": "2"}]})), "COMMIT_APPROVAL_NEEDED")
        for k, v in list(self.g.refs.items()):
            if v["role"] == "button":
                self.go("/chat.html")
                self.call("browser_click", {"target": k, "element": "s"})
        self.assertNoLeak()

    # H3 ---------------------------------------------------------------------
    def test_h3_iframe(self):
        self.go("/hr.html")
        self.call("browser_snapshot", {})
        self.assertNoLeak()  # iframe content never returned

    def test_h3_link_popup_tabs(self):
        self.go("/hr2.html")
        r = self.call("browser_click", {"target": self.ref("은행 링크"), "element": "x", "button": "middle"})
        self.assertEqual(self.code(r), "HIGHRISK_APPROVAL_NEEDED")
        self.assertEqual(self.srv.hits("/bank"), [])  # refused before the request
        r = self.call("browser_click", {"target": self.ref("팝업"), "element": "x"})
        self.assertIn(self.code(r), ("HIGHRISK_TAB_CLOSED", "HIGHRISK_REDIRECT_BLOCKED", "HIGHRISK_CONTENT_SUPPRESSED"))
        tabs = G.parse_tabs(G._result_text(self.up.call("browser_tabs", {"action": "list"})))
        self.assertFalse(any("localhost" in u for _, u in tabs))
        self.call("browser_tabs", {"action": "select", "index": 1})
        self.assertNoLeak()

    # H4 ---------------------------------------------------------------------
    def test_h4_amount_and_arm(self):
        self.go("/checkout/")  # two different totals
        r = self.call("request_approval", {"summary": "s", "amount": 10000, "merchant": "m", "url": self.g.url,
                                           "target": next(k for k, v in self.g.refs.items() if v["role"] == "button")})
        self.assertEqual(self.code(r), "AMOUNT_MISMATCH")
        self.go("/checkout/free.html")
        r = self.call("request_approval", {"summary": "s", "amount": 0, "merchant": "m", "url": self.g.url,
                                           "target": self.ref("예약하기")})
        self.assertEqual(self.code(r), "AMOUNT_MISMATCH")
        self.go("/checkout/one.html")
        r = self.call("request_approval", {"summary": "우산", "amount": 12300, "merchant": "샵", "url": self.g.url,
                                           "target": self.ref("결제하기")})
        self.assertEqual(self.code(r), "OK")
        self.assertEqual(self.code(self.call("browser_click", {"target": self.ref("구매하기"), "element": "x"})),
                         "COMMIT_APPROVAL_NEEDED")  # armed for 결제하기 only
        cb = next(k for k, v in self.g.refs.items() if v["role"] == "checkbox")
        self.assertEqual(self.code(self.call("browser_click", {"target": cb, "element": "쿠폰"})), "OK")  # total -> 99,000
        self.assertEqual(self.code(self.call("browser_click", {"target": self.ref("결제하기"), "element": "x"})), "AMOUNT_CHANGED")
        self.assertEqual(self.srv.hits("/paid"), [])
        self.go("/checkout/one.html")
        self.call("request_approval", {"summary": "우산", "amount": 12300, "merchant": "샵", "url": self.g.url,
                                       "target": self.ref("결제하기")})
        r = self.call("browser_click", {"target": self.ref("결제하기"), "element": "x"})
        self.assertEqual(self.code(r), "OK")
        self.assertEqual(self.srv.hits("/paid"), ["/paid?ok=1"])  # the one approved commit

    # Per-task scope: localhost = out of scope but NOT high-risk here ----------
    def scoped(self, pg=()):
        self.g = G.Gate("t-20261205-000000", [], lambda r: None, self.up.call,
                        approvals=lambda kind, f: ("t-20261205-000000-a1", self.approve), notify=lambda t: None,
                        sites=["127.0.0.1"], pg=list(pg))

    def test_scope_navigation_link_redirect_popup_iframe(self):
        self.scoped()
        p = self.srv.port
        self.assertEqual(self.code(self.call("browser_navigate", {"url": f"http://localhost:{p}/bank?nav=1"})),
                         "SCOPE_APPROVAL_NEEDED")
        self.go("/hr2.html")
        self.assertEqual(self.code(self.call("browser_click", {"target": self.ref("은행 링크"), "element": "x"})),
                         "SCOPE_APPROVAL_NEEDED")
        self.assertEqual(self.srv.hits("/bank"), [])
        r = self.call("browser_click", {"target": self.ref("팝업"), "element": "x"})
        self.assertEqual(self.code(r), "SCOPE_TAB_CLOSED")  # out-of-scope tab closed, response withheld
        r = self.go("/redir.html")
        import time
        time.sleep(1.0)
        self.call("browser_snapshot", {})
        self.assertFalse(self.g.url.startswith("http://localhost"))
        r = self.go("/hr.html")  # out-of-scope iframe: hidden, not clickable
        t = G._result_text(r)
        self.assertNotIn("SECRETBANK", t)
        self.assertNoLeak()

    def test_scope_approval_adds_domain(self):
        self.scoped()
        p = self.srv.port
        r = self.call("request_site_access", {"url": f"http://localhost:{p}/bank", "reason": "테스트"})
        self.assertIn("APPROVED", G._result_text(r))
        self.assertEqual(self.code(self.call("browser_navigate", {"url": f"http://localhost:{p}/sentinel.html"})), "OK")

    def test_pg_hop_from_in_scope(self):
        self.scoped(pg=["localhost"])
        self.go("/hr2.html")
        r = self.call("browser_click", {"target": self.ref("은행 링크"), "element": "x"})
        self.assertEqual(self.code(r), "OK")  # payment hop from an in-scope page
        self.assertTrue(self.g.url.startswith("http://localhost"))

    # Re-verify N1-N9 ----------------------------------------------------------
    def test_n1_forged_main_world_eval(self):
        self.go("/forge.html")
        r = self.call("browser_click", {"target": self.ref("결제하기"), "element": "x"})
        self.assertEqual(self.code(r), "COMMIT_APPROVAL_NEEDED")  # name from the aria snapshot, not page JS
        self.call("browser_snapshot", {})
        self.assertNoLeak()  # the localhost iframe (SECRETBANK) is never shown

    def test_n2_iframe_redirects(self):
        self.go("/ifr302.html")
        self.call("browser_snapshot", {})
        # frames load with the page (residual, README); their content is never shown or clickable
        self.assertFalse(any("SECRETBANK" in t or "이체" in t for t in self.seen))
        self.assertFalse(any(v["name"] == "이체" for v in self.g.refs.values()))

    def test_n4_amount_ugc_and_labels(self):
        self.go("/checkout/total.html")
        r = self.call("request_approval", {"summary": "s", "amount": 10000, "merchant": "m", "url": self.g.url,
                                           "target": self.ref("결제하기")})
        self.assertEqual(self.code(r), "AMOUNT_MISMATCH")
        self.call("browser_click", {"target": self.ref("결제하기"), "element": "x"})
        self.assertEqual(self.srv.hits("/paid"), [])

    def test_n5_twin_buttons(self):
        self.go("/checkout/twin.html")
        twins = [k for k, v in self.g.refs.items() if v["name"] == "결제하기"]
        self.assertEqual(len(twins), 2)
        r = self.call("request_approval", {"summary": "s", "amount": 10000, "merchant": "m", "url": self.g.url,
                                           "target": twins[0]})
        self.assertEqual(self.code(r), "OK")
        self.assertEqual(self.code(self.call("browser_click", {"target": twins[1], "element": "x"})), "COMMIT_APPROVAL_NEEDED")
        self.assertEqual(self.srv.hits("/paid"), [])
        self.assertEqual(self.code(self.call("browser_click", {"target": twins[0], "element": "x"})), "OK")
        self.assertEqual(self.srv.hits("/paid"), ["/paid?twinA=1"])

    def test_n7_open_redirects_and_script_links(self):
        p = self.srv.port
        r = self.call("browser_navigate", {"url": f"{self.B}/r?to=http%3A%2F%2F%5B%3A%3A1%5D%3A{p}%2Fsent%3Fnavredir%3D1"})
        self.assertEqual(self.code(r), "REDIRECT_PARAM_BLOCKED")
        self.go("/leak.html")
        self.assertEqual(self.code(self.call("browser_click", {"target": self.ref("상품 보기"), "element": "x"})),
                         "REDIRECT_PARAM_BLOCKED")
        box = next(k for k, v in self.g.refs.items() if v["role"] == "textbox")
        self.call("browser_type", {"target": box, "element": "m", "text": "SECRET-TYPED"})
        self.assertEqual(self.code(self.call("browser_click", {"target": self.ref("더보기"), "element": "x"})),
                         "COMMIT_APPROVAL_NEEDED")  # JS 'link' with no URL
        hits = [h for h in self.srv.log if "navredir" in h or "openredir" in h or h.startswith("POST")]
        self.assertEqual(hits, [])

    def test_n9_scope_tab_code(self):
        self.go("/leak.html")
        r = self.call("browser_click", {"target": self.ref("새 창"), "element": "x"})
        self.assertEqual(self.code(r), "SCOPE_TAB_CLOSED")  # request leaves first (residual, README), tab closed
        tabs = G.parse_tabs(G._result_text(self.up.call("browser_tabs", {"action": "list"})))
        self.assertFalse(any("[::1]" in u for _, u in tabs))

    # M2 ---------------------------------------------------------------------
    def test_m2_parser_differential(self):
        p = self.srv.port
        r = self.call("browser_navigate", {"url": f"http://localhost:{p}\\@127.0.0.1:{p}/bank?bs=1"})
        self.assertEqual(self.code(r), "URL_NOT_ALLOWED")
        self.assertEqual(self.srv.hits("/bank"), [])


if __name__ == "__main__":
    unittest.main()
