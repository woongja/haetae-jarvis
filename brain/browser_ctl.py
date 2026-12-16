#!/usr/bin/env python3
"""자비스 browser controller v3: our own stdio MCP server on Playwright Python (no @playwright/mcp).

Runs in its own venv (~/.openjarvis/browser-ctl/venv, playwright==1.65.2 hash-pinned, files verified
against a manifest at start) and drives the INSTALLED Chrome (channel="chrome") with the dedicated
persistent profile. One browser task at a time (tasks.BROWSER_MAX).

Security model
- Network layer (the real boundary): a gate-owned CDP session per page with Fetch.enable (request
  stage, every URL) pauses every request of that page and its frames (site isolation is off for this
  page's child targets: cross-site iframes (site isolation stays ON) and workers, auto-attached with
  waitForDebuggerOnStart so nothing runs before the gate's Fetch is enabled) INCLUDING each redirect
  hop, and the gate continues or fails it. Continued requests are Chrome's own (its cookies with SameSite honored,
  Sec-Fetch-* headers, its TLS stack); nothing is re-issued. context.route("**/*") stays as a
  backstop: it aborts anything out of scope it sees and holds requests of pages whose CDP session is
  not attached yet (a popup's first navigation is aborted and replayed by the gate after attaching).
- True backstop: Chrome runs with --proxy-server pointing at a gate-owned scope proxy inside this
  process (--proxy-bypass-list=<-loopback>, so loopback goes through it too). Every CONNECT and plain
  request from ANY Chrome process (renderer, browser-process prerender/preconnect, DoH) is checked
  against the scope by host; if the proxy is down nothing connects (no DIRECT fallback). Out-of-scope, high-risk (unless approved) and non-http(s)
  requests are aborted BEFORE they leave and logged (host only). WebSockets go through
  context.route_web_socket with the same check. Service workers are blocked; DNS prefetch,
  preconnect/prefetch/prerender, background networking and non-proxied WebRTC UDP are off (Chrome
  args + profile prefs; RTCPeerConnection removed by an init script as an extra layer).
- Scope: the task's sites (eTLD+1 by the vendored Public Suffix List), or the read-only search scope;
  payment hops (brain/config/browser_pg.txt) only in a flow that started on an in-scope page;
  companion asset domains (brain/config/browser_assets.txt) only for non-navigation GETs.
  request_site_access -> SMS approval -> adds a domain to this task only.
- Decisions never use page JavaScript: element facts come from Playwright's aria snapshot and its
  utility-world locator APIs (attributes, ancestor form, owner frame URL, bounding box). The model has
  no evaluate tool.
- Commit gate (approval on the user's channel, one press of that exact node, 5 min) for commit-named
  elements, form submits, unnamed buttons, script links, checkout pages, Enter/Space/modifier+Enter
  outside search boxes. Approval SMS shows the gate-read host and the merchant/amount AS CLAIMED BY
  THE PAGE; the money guard is the PG app's own confirmation on the user's phone. The controller
  refuses to start if the Chrome profile has saved cards, and autofill/password saving are off.
- Password/card fields refused (LOGIN_REQUIRED / SENSITIVE_FIELD_REFUSED), CAPTCHA/2FA -> HUMAN_NEEDED.

CLI:  browser_ctl.py serve --task <id>
      (tests only, HAETAE_BROWSER_TEST=1: --profile DIR --sites a,b --highrisk h1,h2 --pg p1 --approve yes|no
       --test-loopback PORT[,PORT]: the fixture server's exact loopback port(s) through the scope proxy)
"""

from __future__ import annotations

import json
import os
import re
import select
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_policy as P  # noqa: E402
import tasks  # noqa: E402

STATE_DIR = Path.home() / ".openjarvis" / "brain"
PROFILE_DIR = STATE_DIR / "browser-profile"
VENV = Path.home() / ".openjarvis" / "browser-ctl" / "venv"
VENV_PY = VENV / "bin" / "python"
CTL_MANIFEST = STATE_DIR / "browser-ctl.manifest.json"
ARM_TTL = 300
CHROME_ARGS = [
    "--dns-prefetch-disable", "--disable-background-networking", "--disable-component-update",
    "--disable-domain-reliability", "--disable-sync", "--no-first-run", "--no-default-browser-check",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
]
# ours; merged with Playwright's own list into ONE --disable-features (Chrome keeps only the last switch)
OUR_DISABLED_FEATURES = ["NetworkPrediction", "Prerender2", "NoStatePrefetch", "SpeculationRulesPrefetchFuture",
                         "PreloadingHeuristics", "PrefetchProxy", "InterestFeedContentSuggestions", "MediaRouter",
                         "OptimizationHints", "DnsOverHttps", "AsyncDns"]


def playwright_disabled_features() -> list[str]:
    """Playwright's chromiumSwitches disabledFeatures list, read from the pinned driver bundle."""
    import re as _re
    try:
        import playwright
        bundle = Path(playwright.__file__).resolve().parent / "driver" / "package" / "lib" / "coreBundle.js"
    except ImportError:  # unit tests outside the controller venv
        hits = sorted(VENV.glob("lib/python*/site-packages/playwright/driver/package/lib/coreBundle.js"))
        if not hits:
            raise RuntimeError("Playwright driver bundle not found")
        bundle = hits[-1]
    src = bundle.read_text(encoding="utf-8")
    m = _re.search(r"disabledFeatures = \[(.*?)\]\.filter\(Boolean\);", src, _re.S)
    if not m:
        raise RuntimeError("cannot read Playwright's disabledFeatures (driver changed)")
    body = _re.sub(r"//[^\n]*", "", m.group(1))
    if _re.search(r"[?&|]", body):
        raise RuntimeError("Playwright's disabledFeatures has conditional entries; refusing to guess")
    feats = _re.findall(r'"([A-Za-z0-9_]+)"', body)
    if not feats:
        raise RuntimeError("Playwright's disabledFeatures is empty")
    return feats


def launch_args(proxy_port: int) -> tuple[list[str], list[str]]:
    """(args, ignore_default_args): one merged --disable-features, the scope proxy for every request."""
    pw = playwright_disabled_features()
    merged = list(dict.fromkeys(pw + OUR_DISABLED_FEATURES))
    args = CHROME_ARGS + ["--disable-features=" + ",".join(merged),
                          f"--proxy-server=http://127.0.0.1:{proxy_port}", "--proxy-bypass-list=<-loopback>"]
    return args, ["--enable-automation", "--disable-features=" + ",".join(pw)]
PREFS = {"net": {"network_prediction_options": 2},
         "autofill": {"credit_card_enabled": False, "profile_enabled": False},
         "credentials_enable_service": False, "profile": {"password_manager_enabled": False},
         "webrtc": {"ip_handling_policy": "disable_non_proxied_udp", "multiple_routes_enabled": False,
                    "nonproxied_udp_enabled": False},
         "download": {"prompt_for_download": False}, "safebrowsing": {"enabled": False}}
INIT_JS = """(() => { for (const k of ['RTCPeerConnection','webkitRTCPeerConnection','RTCDataChannel','RTCSessionDescription','SharedWorker'])
  { try { Object.defineProperty(window, k, {value: undefined, configurable: false, writable: false}); } catch (e) {} } })();"""

TOOLS = [
    {"name": "navigate", "description": "URL을 연다(이 작업의 사이트 범위 안만).",
     "inputSchema": {"type": "object", "required": ["url"], "properties": {"url": {"type": "string"}}}},
    {"name": "snapshot", "description": "지금 페이지의 접근성 트리(ref 포함)를 본다.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "click", "description": "snapshot의 ref를 누른다.",
     "inputSchema": {"type": "object", "required": ["ref"], "properties": {"ref": {"type": "string"}}}},
    {"name": "type", "description": "ref 입력칸에 글을 넣는다. submit=true면 Enter.",
     "inputSchema": {"type": "object", "required": ["ref", "text"], "properties": {
         "ref": {"type": "string"}, "text": {"type": "string"}, "submit": {"type": "boolean"}}}},
    {"name": "select", "description": "ref 선택 상자에서 값을 고른다.",
     "inputSchema": {"type": "object", "required": ["ref", "value"], "properties": {
         "ref": {"type": "string"}, "value": {"type": "string"}}}},
    {"name": "press", "description": "키 하나를 누른다(화살표, Tab, Escape, Backspace, Enter, 글자 등).",
     "inputSchema": {"type": "object", "required": ["key"], "properties": {"key": {"type": "string"}}}},
    {"name": "back", "description": "뒤로 가기.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tabs", "description": "탭 목록(list), 전환(select, index), 닫기(close, index).",
     "inputSchema": {"type": "object", "required": ["action"], "properties": {
         "action": {"type": "string", "enum": ["list", "select", "close"]}, "index": {"type": "number"}}}},
    {"name": "request_approval",
     "description": ("결제·구매·주문·예약·전송처럼 되돌릴 수 없는 버튼을 누르기 전에 반드시 부른다. target은 그 버튼의 ref. "
                     "사용자가 휴대폰에서 승인하면(최대 10분) 그 버튼을 한 번만 누를 수 있다. 실제 결제는 결제 앱 확인이 따로 필요하다."),
     "inputSchema": {"type": "object", "required": ["summary", "amount", "merchant", "target"], "properties": {
         "summary": {"type": "string"}, "amount": {"type": "number"}, "merchant": {"type": "string"},
         "target": {"type": "string"}}}},
    {"name": "request_site_access", "description": "범위 밖이거나 고위험인 사이트가 꼭 필요할 때 부른다(사용자 문자 승인).",
     "inputSchema": {"type": "object", "required": ["url", "reason"], "properties": {
         "url": {"type": "string"}, "reason": {"type": "string"}}}},
    {"name": "done", "description": "브라우저를 닫는다(작업 끝).", "inputSchema": {"type": "object", "properties": {}}},
]
SAFE_KEYS = P.SAFE_KEYS


def _merge(dst: dict, src: dict) -> dict:
    for k, v in src.items():
        if isinstance(v, dict):
            dst[k] = _merge(dst.get(k) if isinstance(dst.get(k), dict) else {}, v)
        else:
            dst[k] = v
    return dst


def write_prefs(profile: Path) -> None:
    d = profile / "Default"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    f = d / "Preferences"
    try:
        cur = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (OSError, ValueError):
        cur = {}
    f.write_text(json.dumps(_merge(cur, PREFS)), encoding="utf-8")


def saved_cards(profile: Path) -> int:
    """Saved payment data / logins in the Chrome profile (cards, masked/server cards, IBANs, saved
    passwords); -1 if a store is unreadable. Any non-zero value refuses the controller start."""
    total = 0
    checks = ((profile / "Default" / "Web Data", ("credit_cards", "masked_credit_cards", "local_ibans",
                                                    "server_card_metadata", "masked_ibans")),
              (profile / "Default" / "Login Data", ("logins",)))
    for db, tables in checks:
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
            have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for t in tables:
                if t in have:
                    total += int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            con.close()
        except sqlite3.Error:
            return -1
    return total


# readable data sinks inside big platforms: blocked unless the sink itself is named in sites
SINKS = (("docs.google.com", "/forms"), ("forms.gle", ""), ("forms.office.com", ""), ("form.office.naver.com", ""),
         ("form.naver.com", ""), ("docs.google.com", "/spreadsheets/d/e/"), ("script.google.com", "/macros/"))


def is_sink(url: str) -> bool:
    try:
        u = urlparse(url)
    except ValueError:
        return True
    host, path = (u.hostname or "").lower(), u.path or "/"
    if path.endswith("/formResponse"):
        return True
    return any(host == h and path.startswith(pre) for h, pre in SINKS)


def load_assets(path: Path | None = None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    try:
        lines = (path or P.ASSETS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for l in lines:
        parts = l.split()
        if parts and not l.startswith("#"):
            out.setdefault(parts[0].lower(), set()).update(x.lower() for x in parts[1:])
    return out


class Scope:
    """Network-level decision for one task. allow(...) is called for every request."""

    def __init__(self, sites, highrisk, pg, assets=None):
        self.sites = set(sites or [])
        self.search_only = not self.sites
        self.highrisk = list(highrisk)
        self.pg = list(pg)
        self.assets = assets if assets is not None else load_assets()
        self.hr_ok: set[str] = set()
        import weakref
        self.pg_flow = weakref.WeakKeyDictionary()  # page object -> inside a payment flow

    def reg(self, host: str) -> str:
        return tasks.etld1(host) or host

    def site_ok(self, url: str, document: bool = True) -> bool:
        host = P.host_of(url)
        if not host:
            return False
        if self.search_only and host in tasks.SEARCH_HOSTS:
            prefixes = P.SEARCH_PATHS.get(host)
            return (not document) or not prefixes or urlparse(url).path.startswith(prefixes)
        return self.reg(host) in self.sites

    def highrisk_hit(self, host: str) -> str | None:
        hit = P.is_highrisk(host, self.highrisk)
        return hit if hit and hit not in self.hr_ok else None

    def allow(self, url: str, rtype: str, is_nav: bool, main_frame: bool, method: str, page_url: str,
              page_key=None, opener_url: str = "", model_nav: bool = False) -> tuple[bool, str]:
        u = (url or "").lower()
        if u.startswith(("data:", "blob:", "about:")):
            return True, "local"
        try:
            pu = urlparse(url)
        except ValueError:
            return False, "bad url"
        if pu.scheme not in ("http", "https", "ws", "wss") or not pu.hostname or "@" in pu.netloc:
            return False, "scheme/userinfo"
        host = pu.hostname.lower()
        hurl = url.replace("ws://", "http://", 1).replace("wss://", "https://", 1)
        if is_sink(hurl) and "forms.gle" not in self.sites:
            return False, "data sink (forms)"
        pg = P.host_match(host, self.pg)
        from_url = page_url if page_url and not page_url.startswith("about:") else opener_url
        if pg:
            if model_nav:
                return False, "payment host is never opened directly"
            if self.highrisk_hit(host):
                return False, "high-risk"
            key_ok = page_key is not None
            flow = key_ok and self.pg_flow.get(page_key, False)
            if flow or (is_nav and main_frame and from_url and self.site_ok(from_url) and not P.host_match(P.host_of(from_url), self.pg)):
                if is_nav and main_frame and key_ok:
                    self.pg_flow[page_key] = True
                return True, "pg"
            return False, "payment host outside a payment flow"
        hit = self.highrisk_hit(host)
        if hit:
            return False, "high-risk"
        if self.site_ok(hurl, document=is_nav):
            if is_nav and main_frame and page_key is not None:
                self.pg_flow[page_key] = False
            return True, "scope"
        if not is_nav and method == "GET":
            main = self.reg(P.host_of(page_url or "")) if page_url else ""
            companions = set(self.assets.get(main, set()))
            if self.search_only and P.host_of(page_url or "") in tasks.SEARCH_HOSTS:
                companions |= P.SEARCH_ASSETS
            if self.reg(host) in companions:
                return True, "asset"
        return False, "out of scope"


    def proxy_ok(self, host: str, url: str = "") -> tuple[bool, str]:
        """Host-level backstop for the scope proxy (every connection of every Chrome process).
        The per-request rules (frames, PG flow, assets per page) stay in allow()."""
        host = (host or "").lower().strip("[]").rstrip(".")
        if not host:
            return False, "no host"
        if url and is_sink(url) and "forms.gle" not in self.sites:
            return False, "data sink (forms)"
        if self.highrisk_hit(host):
            return False, "high-risk"
        if P.host_match(host, self.pg):
            return (True, "pg") if any(self.pg_flow.values()) else (False, "payment host outside a payment flow")
        if self.reg(host) in self.sites:
            return True, "scope"
        if self.search_only and host in tasks.SEARCH_HOSTS:
            return True, "search"
        companions = set().union(*[self.assets.get(s, set()) for s in self.sites]) if self.sites else set()
        if self.search_only:
            companions |= P.SEARCH_ASSETS
        if self.reg(host) in companions:
            return True, "asset"
        return False, "out of scope"


class ScopeProxy:
    """Gate-owned HTTP proxy on 127.0.0.1: CONNECT tunnels and plain requests, host checked per
    connection by Scope.proxy_ok. One request per client connection (Connection: close upstream)."""

    def __init__(self, decide, on_block, loopback_ports=()):
        import socketserver
        import threading
        outer = self
        self.decide, self.on_block = decide, on_block
        # tests only: these exact fixture ports on a literal loopback IP or exactly "localhost"
        self.loopback_ports = frozenset(int(x) for x in loopback_ports)

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                outer._handle(self.request)

        class S(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.srv = S(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass

    @staticmethod
    def _hostport(s: str, default: int) -> tuple[str, int]:
        if s.startswith("["):
            h, _, rest = s[1:].partition("]")
            return h, int(rest[1:]) if rest.startswith(":") else default
        h, _, pt = s.rpartition(":") if s.count(":") == 1 else (s, "", "")
        return (h, int(pt)) if pt else (s, default)

    def vet(self, host: str, port: int) -> tuple[tuple | None, str]:
        """Resolve once and pick a public address; the connection goes to exactly that address, so
        an in-scope name that resolves (or rebinds) to loopback/private/link-local/CGNAT/unspecified/
        multicast/reserved space, incl. IPv4-mapped/6to4/NAT64 forms, never reaches local services."""
        import ipaddress
        import socket as _s
        try:
            infos = _s.getaddrinfo(host, port, type=_s.SOCK_STREAM)
        except (OSError, UnicodeError):
            return None, "dns"
        literal = False
        try:
            ipaddress.ip_address(host.strip("[]"))
            literal = True
        except ValueError:
            pass
        for fam, typ, proto, _, sa in infos:
            try:
                ip = ipaddress.ip_address(sa[0].split("%")[0])
            except ValueError:
                continue
            inner = ip
            if ip.version == 6:
                if ip.ipv4_mapped:
                    inner = ip.ipv4_mapped
                elif ip.sixtofour:
                    inner = ip.sixtofour
                elif ip in ipaddress.ip_network("64:ff9b::/96"):
                    inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
            if inner.is_loopback and port in self.loopback_ports and (literal or host.lower() == "localhost"):
                return (fam, typ, proto, sa), "ok"
            bad = (inner.is_loopback or inner.is_private or inner.is_link_local or inner.is_multicast
                   or inner.is_unspecified or inner.is_reserved or not inner.is_global
                   or (inner.version == 4 and inner in ipaddress.ip_network("100.64.0.0/10")))
            if not bad:
                return (fam, typ, proto, sa), "ok"
        return None, "non-public address"

    def _connect(self, host: str, port: int, url: str):
        import socket as _s
        pick, why = self.vet(host, port)
        if not pick:
            self.on_block(url, "proxy-address", why)
            return None
        fam, typ, proto, sa = pick
        up = _s.socket(fam, typ, proto)
        up.settimeout(15)
        up.connect(sa)
        return up

    @staticmethod
    def _pipe(a, b):
        import selectors
        sel = selectors.DefaultSelector()
        sel.register(a, selectors.EVENT_READ, b)
        sel.register(b, selectors.EVENT_READ, a)
        open_ = 2
        try:
            while open_:
                for key, _ in sel.select(timeout=120) or [(None, None)]:
                    if key is None:
                        return
                    data = key.fileobj.recv(65536)
                    if not data:
                        sel.unregister(key.fileobj)
                        try:
                            key.data.shutdown(1)
                        except OSError:
                            pass
                        open_ -= 1
                        continue
                    key.data.sendall(data)
        except OSError:
            pass
        finally:
            sel.close()

    def _handle(self, c):
        import socket as _s
        up = None
        try:
            c.settimeout(30)
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = c.recv(65536)
                if not d or len(buf) > 65536:
                    return
                buf += d
            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = (lines[0].split(" ") + ["", "", ""])[:3]
            if method == "CONNECT":
                host, port = self._hostport(target, 443)
                ok, why = self.decide(host, "")
                if not ok:
                    self.on_block("https://" + host + "/", "proxy-connect", why)
                    c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return
                up = self._connect(host, port, "https://" + host + "/")
                if up is None:
                    c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return
                c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    up.sendall(rest)
            else:
                u = urlparse(target)
                if u.scheme != "http" or not u.hostname:
                    c.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return
                ok, why = self.decide(u.hostname, target)
                if not ok:
                    self.on_block(target, "proxy-http", why)
                    c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return
                path = (u.path or "/") + (("?" + u.query) if u.query else "")
                hdrs = [l for l in lines[1:] if l.split(":", 1)[0].strip().lower() not in
                        ("proxy-connection", "proxy-authorization", "connection", "keep-alive")]
                out = f"{method} {path} {version}\r\n" + "".join(h + "\r\n" for h in hdrs) + "Connection: close\r\n\r\n"
                up = self._connect(u.hostname, u.port or 80, target)
                if up is None:
                    c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    return
                up.sendall(out.encode("latin-1") + rest)
            c.settimeout(None)
            up.settimeout(None)
            self._pipe(c, up)
        except Exception:
            pass
        finally:
            for x in (up, c):
                try:
                    if x:
                        x.close()
                except OSError:
                    pass


class Controller:
    def __init__(self, task_id: str, sites, highrisk, pg, profile: Path, approvals, notify, audit,
                 headless: bool = True, test_loopback=(), login_marker: Path | None = None):
        self.task_id = task_id
        self.login_marker = login_marker   # daemon-read file: {"kind": login|human, "domain": eTLD+1 of the page}
        self.halted = ""
        # loopback through the scope proxy: tests only (explicit arg; main() sets it only in test mode
        # with --test-loopback and never for the real profile; the daemon's argv/env never carry it)
        import pathguard
        self.test_loopback = frozenset(int(x) for x in test_loopback) \
            if not pathguard.same(profile, PROFILE_DIR) else frozenset()
        self.scope = Scope(sites, highrisk, pg)
        self.profile = profile
        self.approvals, self.notify, self.audit = approvals, notify, audit
        self.headless = headless
        self.pw = self.ctx = None
        self.page = None
        self.model: dict = {}
        self.armed: dict | None = None
        self.noticed: set[str] = set()
        self.blocked_count = 0
        import weakref
        self.cdp = weakref.WeakKeyDictionary()   # page -> CDP session with Fetch enabled
        self.main_frames = weakref.WeakKeyDictionary()
        self.replay: list = []                   # (page, url) popups aborted before attach
        self.proxy = None
        import threading
        self._audit_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------------
    def start(self):
        from playwright.sync_api import sync_playwright
        n = saved_cards(self.profile)
        if n != 0:
            raise RuntimeError("Chrome profile has saved cards (or unreadable Web Data); refusing to start")
        write_prefs(self.profile)
        self.proxy = ScopeProxy(self.scope.proxy_ok, self._block, loopback_ports=self.test_loopback)
        args, ignore = launch_args(self.proxy.port)
        self.pw = sync_playwright().start()
        self.ctx = self.pw.chromium.launch_persistent_context(
            str(self.profile), channel="chrome", headless=self.headless, service_workers="block",
            accept_downloads=False, args=args, ignore_default_args=ignore,
            chromium_sandbox=True)  # Playwright defaults to --no-sandbox; keep the renderer sandbox
        self.ctx.add_init_script(INIT_JS)
        self.ctx.route("**/*", self._route)
        self.ctx.route_web_socket("**/*", self._ws)
        self.ctx.on("page", self._attach)
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        for pg in self.ctx.pages:
            self._attach(pg)

    def stop(self):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self.pw:
                self.pw.stop()
            if self.proxy:
                self.proxy.close()
            self.ctx = self.pw = self.proxy = None

    # -- network -------------------------------------------------------------------
    def _attach(self, page) -> None:
        """Gate-owned CDP Fetch on this page: every request and redirect hop is paused here."""
        if page in self.cdp:
            return
        try:
            cdp = self.ctx.new_cdp_session(page)
            tree = cdp.send("Page.getFrameTree")
            self.main_frames[page] = tree["frameTree"]["frame"]["id"]
            cdp.on("Fetch.requestPaused", lambda e, pg=page, c=cdp: self._paused(pg, c, e))
            cdp.on("Target.attachedToTarget", lambda e, pg=page, c=cdp: self._child(pg, c, e))
            cdp.on("Target.receivedMessageFromTarget", lambda e, pg=page, c=cdp: self._child_msg(pg, c, e))
            cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
            # OOPIFs and workers: paused at start until our Fetch is on in their session
            cdp.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": False})
            self.cdp[page] = cdp
        except Exception as exc:
            self.audit({"ts": round(time.time(), 3), "net": "attach_failed", "why": type(exc).__name__})

    def _block(self, url, rtype, why):
        with self._audit_lock:
            self.blocked_count += 1
            self.audit({"ts": round(time.time(), 3), "net": "blocked", "host": P.host_of(url)[:80], "type": rtype, "why": why})

    _cmd_id = 900000
    MAX_DEPTH = 4

    def _to_child(self, cdp, path, method, params):
        """Send to a (nested) child session: path = [child sid, grandchild sid, ...] (non-flatten)."""
        if isinstance(path, str):
            path = [path]
        Controller._cmd_id += 1
        msg = {"id": Controller._cmd_id, "method": method, "params": params}
        for sid in reversed(path[1:]):
            Controller._cmd_id += 1
            msg = {"id": Controller._cmd_id, "method": "Target.sendMessageToTarget",
                   "params": {"sessionId": sid, "message": json.dumps(msg)}}
        try:
            cdp.send("Target.sendMessageToTarget", {"sessionId": path[0], "message": json.dumps(msg)})
        except Exception:
            pass

    def _gate_child(self, cdp, path):
        """Fetch on, auto-attach below it, then let it run (OOPIF, worker, worker of an OOPIF, ...)."""
        self._to_child(cdp, path, "Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        if len(path) < self.MAX_DEPTH:
            self._to_child(cdp, path, "Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True,
                                                               "flatten": False})
        self._to_child(cdp, path, "Runtime.runIfWaitingForDebugger", {})

    def _child(self, page, cdp, e):
        self._gate_child(cdp, [e.get("sessionId", "")])

    def _child_msg(self, page, cdp, e, path=None):
        path = (path or []) + [e.get("sessionId", "")]
        try:
            m = json.loads(e.get("message") or "{}")
        except ValueError:
            return
        meth = m.get("method")
        prm = m.get("params") or {}
        if meth == "Fetch.requestPaused":
            req = prm.get("request") or {}
            url, rtype = req.get("url", ""), str(prm.get("resourceType", "Other")).lower()
            try:
                opener = page.opener()
                ok, why = self.scope.allow(url, rtype, rtype == "document", False, req.get("method", "GET"),
                                           page.url, page, opener.url if opener else "")
            except Exception:
                ok, why = False, "inspect error"
            if ok:
                self._to_child(cdp, path, "Fetch.continueRequest", {"requestId": prm.get("requestId")})
            else:
                self._block(url, rtype, why + (" (child, redirect hop)" if prm.get("redirectedRequestId") else " (child)"))
                self._to_child(cdp, path, "Fetch.failRequest", {"requestId": prm.get("requestId"),
                                                                "errorReason": "BlockedByClient"})
        elif meth == "Target.attachedToTarget":
            if len(path) < self.MAX_DEPTH:
                self._gate_child(cdp, path + [prm.get("sessionId", "")])
            # deeper than MAX_DEPTH: left waiting (never resumed by the gate); route + proxy still apply
        elif meth == "Target.receivedMessageFromTarget" and len(path) < self.MAX_DEPTH:
            self._child_msg(page, cdp, prm, path)

    def _paused(self, page, cdp, e) -> None:
        req = e.get("request") or {}
        url, method = req.get("url", ""), req.get("method", "GET")
        rtype = str(e.get("resourceType", "Other")).lower()
        main = e.get("frameId") == self.main_frames.get(page) and rtype == "document"
        try:
            opener = page.opener()
            ok, why = self.scope.allow(url, rtype, rtype == "document", main, method, page.url, page,
                                       opener.url if opener else "")
        except Exception:
            ok, why = False, "inspect error"
        try:
            if ok:
                cdp.send("Fetch.continueRequest", {"requestId": e["requestId"]})
            else:
                self._block(url, rtype, why + (" (redirect hop)" if e.get("redirectedRequestId") else ""))
                cdp.send("Fetch.failRequest", {"requestId": e["requestId"], "errorReason": "BlockedByClient"})
        except Exception:
            pass

    def _route(self, route, request):
        """Backstop behind the CDP session: abort anything out of scope; hold pages not attached yet."""
        try:
            frame = request.frame
            page = frame.page
            main = frame == page.main_frame
            opener = page.opener()
            ok, why = self.scope.allow(request.url, request.resource_type, request.is_navigation_request(), main,
                                       request.method, page.url, page, opener.url if opener else "")
        except Exception:
            page, main, ok, why = None, False, False, "inspect error"
        if ok and page is not None and page not in self.cdp:
            # a new page (popup) whose first request beat our CDP attach: replay it under the gate
            if request.is_navigation_request() and main and request.method == "GET":
                self.replay.append((page, request.url))
            ok, why = False, "page not attached yet"
        if not ok:
            self._block(request.url, request.resource_type, why)
            try:
                route.abort("blockedbyclient")
            except Exception:
                pass
            return
        try:
            route.continue_()  # Chrome's own request: its cookies (SameSite), Sec-Fetch-*, TLS
        except Exception:
            pass

    def _ws(self, ws):
        try:
            ok, why = self.scope.allow(ws.url, "websocket", False, False, "GET", "")
        except Exception:
            ok, why = False, "inspect error"
        if ok:
            ws.connect_to_server()
        else:
            self._block(ws.url, "websocket", why)
            ws.close()

    def _replay(self):
        while self.replay:
            page, url = self.replay.pop(0)
            try:
                if not page.is_closed():
                    self._attach(page)
                    if page in self.cdp:
                        page.goto(url, wait_until="domcontentloaded", timeout=15000)
            except Exception:
                pass

    def pump(self):
        if self.page:
            try:
                self.page.wait_for_timeout(20)
                self._replay()
            except Exception:
                pass

    # -- model of the page (Playwright utility world, never page JS) ----------------
    def observe(self) -> dict:
        snap = self.page.aria_snapshot(mode="ai")
        self.model = P.parse_aria(snap)
        self.model["raw"] = snap
        return self.model

    def _log(self, tool, decision, **kw):
        self.audit({"ts": round(time.time(), 3), "tool": tool, "url": self.page.url if self.page else "",
                    "decision": decision, **kw})

    def _err(self, tool, code, msg, **kw):
        self._log(tool, code, **kw)
        return {"text": f"{code}: {msg}", "error": True}

    def _loc(self, ref: str):
        if not P.REF_FMT.match(ref or ""):
            return None
        loc = self.page.locator(f"aria-ref={ref}")
        try:
            return loc if loc.count() == 1 else None
        except Exception:
            return None

    def _facts(self, ref: str, loc) -> dict:
        """Element facts from the snapshot node + utility-world attribute reads."""
        nd = self.model.get("refs", {}).get(ref) or {}
        f = {"role": nd.get("role", ""), "name": nd.get("name", ""), "text": nd.get("text", ""),
             "url": nd.get("url", ""), "node": nd}
        try:
            f["type"] = (loc.get_attribute("type", timeout=2000) or "").lower()
            f["autocomplete"] = (loc.get_attribute("autocomplete", timeout=2000) or "").lower()
            f["inform"] = loc.locator("xpath=ancestor::form").count() > 0
            h = loc.element_handle(timeout=2000)
            f["frame_url"] = h.owner_frame().url if h and h.owner_frame() else ""
            f["handle"] = h
            f["box"] = h.bounding_box() if h else None
        except Exception:
            f.update(type="", autocomplete="", inform=False, frame_url="", handle=None, box=None)
        tag_submit = f["type"] in ("submit", "image") or (f["role"] == "button" and f["inform"] and f["type"] in ("", "submit"))
        f["submit"] = tag_submit
        f["form_fp"] = self._form_fp(loc, f)
        if f["form_fp"] and not f["inform"]:
            f["inform"] = True  # a button bound with form="id" outside its form
            f["submit"] = f["submit"] or (f["role"] == "button" and f["type"] in ("", "submit"))
        return f

    FORM_FIELD_CAP = 300

    def _form_fp(self, loc, f) -> str:
        """Everything a submit of this element would send: the owner form (ancestor or form="id"),
        its action/method/enctype/target, every field of the form including fields outside it bound with
        form="id" (no cap: above FORM_FIELD_CAP it fails closed), and the submitter's own
        formaction/formmethod/formenctype/formtarget/name/value. Unreadable -> a never-matching value."""
        nonce = "!" + os.urandom(6).hex()  # fail closed: arm and commit can never agree
        try:
            h = f.get("handle")
            frame = h.owner_frame() if h else None
            if frame is None:
                return nonce
            fid_attr = loc.get_attribute("form", timeout=2000)
            anc = loc.locator("xpath=ancestor::form")
            if fid_attr is not None:
                if "'" in fid_attr or '"' in fid_attr:
                    return nonce
                form = frame.locator(f"xpath=//form[@id='{fid_attr}']")  # document-level, not relative
            elif anc.count() > 0:
                form = anc.first
            else:
                return ""
            if form.count() != 1:
                return nonce if fid_attr is not None else ""
            fid = form.first.get_attribute("id", timeout=2000) or ""
            parts = ["form:" + "|".join(form.first.get_attribute(k, timeout=2000) or ""
                                        for k in ("action", "method", "enctype", "target"))]
            parts.append("submitter:" + "|".join(loc.get_attribute(k, timeout=2000) or "" for k in
                                                 ("formaction", "formmethod", "formenctype", "formtarget",
                                                  "name", "value", "type")))
            q = "xpath=.//*[(self::input or self::select or self::textarea or self::button) and not(@form)]"
            groups = [form.first.locator(q)]
            if fid:
                if "'" in fid or '"' in fid:
                    return nonce
                groups.append(frame.locator(f"xpath=//*[(self::input or self::select or self::textarea or self::button)"
                                          f" and @form='{fid}']"))
            total = sum(g.count() for g in groups)
            if total > self.FORM_FIELD_CAP:
                return nonce
            for g in groups:
                for i in range(g.count()):
                    fl = g.nth(i)
                    nm = fl.get_attribute("name", timeout=1000) or ""
                    try:
                        val = fl.input_value(timeout=1000)
                    except Exception:
                        val = fl.get_attribute("value", timeout=1000) or ""
                    chk = ""
                    try:
                        if (fl.get_attribute("type", timeout=1000) or "").lower() in ("checkbox", "radio"):
                            chk = "+" if fl.is_checked(timeout=1000) else "-"
                    except Exception:
                        chk = "?"
                    parts.append(f"{nm}={val}{chk}")
            return "\n".join(parts)
        except Exception:
            return nonce

    def _commit_reason(self, f: dict) -> str | None:
        r = P.commit_reason(f["node"] or {"role": f["role"], "name": f["name"], "url": f["url"], "text": f["text"]},
                            self.page.url, {"submit": f["submit"]})
        return r

    def _note_after(self, out: str) -> str:
        notes = []
        host = P.host_of(self.page.url)
        try:
            m = self.observe()
        except Exception:
            return out
        pw, otp, captcha, form_inputs = self._wall_signals()
        aria_pw = any(P.PASSWORD_RE.search(P.norm(n["name"])) and n["role"] == "textbox" for n in m["refs"].values())
        # structural signals only (body text like a review saying "휴대폰 인증" never halts); the login URL
        # pattern counts only together with a form input (identifier-first login steps)
        if pw or aria_pw or (P.LOGIN_URL_RE.search(self.page.url) and form_inputs):
            notes.append("LOGIN_REQUIRED: 로그인 화면입니다. 비밀번호는 입력할 수 없으니 작업을 멈추고 보고하세요.")
            self._halt("login")
            self._notice("login:" + host, f"[로그인 필요] {host} — Mac에서 haetae browser login 으로 직접 로그인해 주세요.")
        if otp or captcha:
            notes.append("HUMAN_NEEDED: 자동입력 방지·인증 단계입니다. 사람이 직접 해야 하니 작업을 멈추고 보고하세요.")
            self._halt("human")
            self._notice("human:" + host, f"[사람 확인 필요] {host} — 인증/자동입력 방지 단계에서 멈췄습니다.")
        return out + ("\n### Gate\n" + "\n".join("- " + n for n in notes) if notes else "")

    CAPTCHA_SEL = ("iframe[src*='captcha' i], iframe[title*='captcha' i], iframe[src*='challenges.cloudflare.com'], "
                   "iframe[src*='turnstile' i], [class*='g-recaptcha'], [class*='h-captcha'], [class*='cf-turnstile']")

    def _wall_signals(self) -> tuple[int, int, bool, int]:
        """(visible password inputs, one-time-code inputs, CAPTCHA widget present, visible form inputs)
        across the page's frames, read with utility-world locators (no page JS)."""
        pw = otp = inputs = 0
        captcha = False
        for fr in list(self.page.frames) if self.page else []:
            try:
                pw += fr.locator("input[type=password]:visible").count()
                otp += fr.locator("input[autocomplete~='one-time-code' i]:visible").count()
                inputs += fr.locator("form input:not([type=hidden]):not([type=submit]):not([type=button])"
                                     ":not([type=search]):visible").count()
                captcha = captcha or fr.locator(self.CAPTCHA_SEL).count() > 0 \
                    or bool(re.search(r"(recaptcha|hcaptcha|turnstile|/captcha)", fr.url or "", re.I))
            except Exception:
                continue
        return pw, otp, captcha, inputs

    def _halt(self, kind: str) -> None:
        """Stop the task at a login/CAPTCHA/2FA wall and leave a structured marker for the daemon.
        The domain is the registrable domain (our PSL) of the CURRENT page, and only when that page is in
        scope; nothing is taken from page text."""
        if self.halted:
            return
        self.halted = kind
        url = self.page.url if self.page else ""
        domain = tasks.etld1(P.host_of(url)) if url and self.scope.site_ok(url) else ""
        self._log("halt", kind, domain=domain)
        if self.login_marker is None:
            return
        try:
            fd = os.open(self.login_marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"kind": kind, "domain": domain, "ts": round(time.time(), 3)}, f)
        except OSError:
            pass

    def _notice(self, key, text):
        if key not in self.noticed:
            self.noticed.add(key)
            self.notify(text)

    def _page_text(self) -> str:
        m = self.observe()
        return f"Page URL: {self.page.url}\nTitle: {self.page.title()}\n```yaml\n{m['raw'][:40000]}\n```"

    def _nav_ok(self, tool, url):
        why = P.check_url(url)
        if why:
            return self._err(tool, "URL_NOT_ALLOWED", f"이 주소는 열 수 없습니다 ({why}).")
        hop = P.redirect_param(url)
        if hop:
            return self._err(tool, "REDIRECT_PARAM_BLOCKED", f"주소 안에 다른 사이트({hop})로 보내는 값이 있어 열지 않습니다.")
        ok, reason = self.scope.allow(url, "document", True, True, "GET", self.page.url, None, model_nav=True)
        if not ok:
            code = "HIGHRISK_APPROVAL_NEEDED" if reason == "high-risk" else "SCOPE_APPROVAL_NEEDED"
            return self._err(tool, code, f"{P.host_of(url)} 는 열 수 없습니다({reason}). 꼭 필요하면 request_site_access(url, reason).")
        return None

    def _after_action(self, tool):
        self._replay()
        # popups: report and close any tab whose page is not allowed (its requests were already blocked)
        for pg in list(self.ctx.pages):
            if pg is self.page:
                continue
            u = pg.url
            if u.startswith("about:"):
                continue
            ok, _ = self.scope.allow(u, "document", True, True, "GET", u, pg)
            if not ok:
                try:
                    pg.close()
                except Exception:
                    pass
        if self.page.is_closed():
            self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        if self.page.url.startswith("chrome-error:"):
            return self._err(tool, "BLOCKED_BY_SCOPE", "그 페이지는 이 작업의 범위 밖이라 열리지 않았습니다.")
        return None

    # -- tools ----------------------------------------------------------------------
    def call(self, name: str, a: dict) -> dict:
        a = a or {}
        try:
            fn = getattr(self, "t_" + name, None)
            if fn is None:
                return self._err(name, "TOOL_NOT_ALLOWED", "이 도구는 없습니다.")
            if self.halted and name not in ("done", "snapshot", "tabs"):
                what = "로그인" if self.halted == "login" else "사람의 직접 확인"
                return self._err(name, "TASK_HALTED", f"{what}이 필요해 작업이 멈췄습니다. 더 진행하지 말고 "
                                 "result.md에 멈춘 이유만 적고 끝내세요. 사용자에게는 데몬이 알립니다.")
            return fn(a)
        except Exception as exc:
            return self._err(name, "ERROR", f"{type(exc).__name__}: {str(exc)[:200]}")

    def t_navigate(self, a):
        url = str(a.get("url", ""))
        bad = self._nav_ok("navigate", url)
        if bad:
            return bad
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            if "ERR_BLOCKED_BY_CLIENT" not in str(exc):
                return self._err("navigate", "NAV_ERROR", str(exc)[:200])
        bad = self._after_action("navigate")
        if bad:
            return bad
        self._log("navigate", "done", target=P.host_of(url))
        return {"text": self._note_after(self._page_text())}

    def t_snapshot(self, a):
        return {"text": self._note_after(self._page_text())}

    def _target(self, tool, ref):
        self.observe()
        loc = self._loc(ref)
        if loc is None:
            return None, None, self._err(tool, "UNKNOWN_TARGET", "ref는 가장 최근 snapshot의 것이어야 합니다. snapshot을 다시 보세요.")
        f = self._facts(ref, loc)
        if f["frame_url"]:
            ok, why = self.scope.allow(f["frame_url"], "document", True, False, "GET", self.page.url, self.page)
            if not ok:
                return None, None, self._err(tool, "OUT_OF_SCOPE_FRAME", "범위 밖 프레임의 요소입니다.")
        return loc, f, None

    def t_click(self, a):
        ref = str(a.get("ref", ""))
        loc, f, bad = self._target("click", ref)
        if bad:
            return bad
        if f["url"]:
            bad = self._nav_ok("click", urljoin(self.page.url, f["url"]))
            if bad:
                return bad
        reason = self._commit_reason(f)
        if reason:
            bad = self._commit_check("click", ref, f, reason)
            if bad:
                return bad
        loc.click(timeout=10000)
        self.page.wait_for_timeout(300)
        bad = self._after_action("click")
        if bad:
            return bad
        self._log("click", "committed" if reason else "done", element=P.norm(f["name"])[:80])
        return {"text": self._note_after(self._page_text())}

    def t_type(self, a):
        ref, text = str(a.get("ref", "")), str(a.get("text", ""))
        loc, f, bad = self._target("type", ref)
        if bad:
            return bad
        probe = P.norm(f["name"] + " " + f["autocomplete"])
        if f["type"] == "password" or P.PASSWORD_RE.search(probe):
            host = P.host_of(self.page.url)
            self._notice("login:" + host, f"[로그인 필요] {host} — Mac에서 haetae browser login 으로 직접 로그인해 주세요.")
            return self._err("type", "LOGIN_REQUIRED", "비밀번호는 입력할 수 없습니다. 작업을 멈추고 보고하세요.")
        if P.SENSITIVE_RE.search(probe) or f["autocomplete"].startswith("cc-"):
            return self._err("type", "SENSITIVE_FIELD_REFUSED", "카드번호·보안코드·주민번호 칸은 입력할 수 없습니다.")
        search = P.is_search_node(f["node"] or {"role": f["role"], "name": f["name"]}) or f["type"] == "search"
        if self.scope.search_only and not search:
            return self._err("type", "READ_ONLY_SCOPE", "검색 전용 작업이라 검색창 말고는 입력할 수 없습니다.")
        if a.get("submit") and not search:
            bad = self._commit_check("type", ref, f, "submit typing")
            if bad:
                return bad
        loc.fill(text, timeout=10000)
        if a.get("submit"):
            loc.press("Enter")
            self.page.wait_for_timeout(300)
        bad = self._after_action("type")
        if bad:
            return bad
        self._log("type", "done", element=P.norm(f["name"])[:80])
        return {"text": self._note_after(self._page_text())}

    def t_select(self, a):
        ref = str(a.get("ref", ""))
        loc, f, bad = self._target("select", ref)
        if bad:
            return bad
        try:
            onchange = loc.get_attribute("onchange", timeout=2000) or ""
        except Exception:
            onchange = ""
        if "submit" in onchange.lower() or P.CHECKOUT_URL_RE.search(self.page.url):
            bad = self._commit_check("select", ref, f, "auto-submit or checkout select")
            if bad:
                return bad
        loc.select_option(str(a.get("value", "")), timeout=10000)
        bad = self._after_action("select")
        if bad:
            return bad
        return {"text": self._note_after(self._page_text())}

    def t_press(self, a):
        key = str(a.get("key", ""))
        if key in SAFE_KEYS or (len(key) == 1 and key != " " and key.isprintable()):
            self.page.keyboard.press(key)
            return {"text": self._note_after(self._page_text())}
        parts = key.split("+")
        if parts[-1] not in ("Enter", "NumpadEnter", "Space", " ") or (len(parts) == 1 and key not in P.ACTIVATE_KEYS):
            return self._err("press", "KEY_NOT_ALLOWED", "이 키는 쓸 수 없습니다.")
        m = self.observe()
        act = m["refs"].get(m.get("active") or "")
        if act and len(parts) == 1 and key in ("Enter", "NumpadEnter") and P.is_search_node(act):
            self.page.keyboard.press(key)
            return {"text": self._note_after(self._page_text())}
        if act and len(parts) == 1 and key in (" ", "Space") and act["role"] in ("textbox", "searchbox"):
            self.page.keyboard.press(key)
            return {"text": self._note_after(self._page_text())}
        ref = m.get("active") or ""
        f = {"node": act or {}, "name": (act or {}).get("name", ""), "handle": None, "box": None}
        if ref:
            loc = self._loc(ref)
            if loc is not None:
                f = self._facts(ref, loc)
        bad = self._commit_check("press", ref, f, "keyboard activation")
        if bad:
            return bad
        self.page.keyboard.press(key)
        bad = self._after_action("press")
        return bad or {"text": self._note_after(self._page_text())}

    def t_back(self, a):
        self.page.go_back(timeout=15000)
        bad = self._after_action("back")
        return bad or {"text": self._note_after(self._page_text())}

    def t_tabs(self, a):
        act = a.get("action")
        pages = list(self.ctx.pages)
        if act == "list":
            return {"text": "\n".join(f"- {i}: {'(current) ' if p is self.page else ''}{p.url}" for i, p in enumerate(pages))}
        i = int(a.get("index", -1))
        if not 0 <= i < len(pages):
            return self._err("tabs", "BAD_INDEX", "그 번호의 탭은 없습니다.")
        if act == "select":
            self.page = pages[i]
            bad = self._after_action("tabs")
            return bad or {"text": self._page_text()}
        if act == "close":
            pages[i].close()
            if self.page.is_closed():
                self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
            return {"text": "closed"}
        return self._err("tabs", "BAD_ACTION", "list, select, close 중 하나.")

    def t_done(self, a):
        self.stop()
        return {"text": "browser closed"}

    # -- approvals -------------------------------------------------------------------
    def _commit_check(self, tool, ref, f, reason):
        if self.scope.search_only:
            return self._err(tool, "READ_ONLY_SCOPE", "검색 전용 작업이라 제출·결제 같은 동작은 할 수 없습니다.")
        a = self.armed
        same = False
        if a and ref and a["ref"] == ref and time.time() <= a["until"] and a["path"] == urlparse(self.page.url).path \
                and a["origin"] == P.origin_of(self.page.url) and f.get("handle") is not None:
            try:
                same = bool(a["handle"].evaluate("(x, y) => x === y", f["handle"]))
            except Exception:
                same = False
            box, abox = f.get("box") or {}, a.get("box") or {}
            same = same and all(abs((box.get(k) or 0) - (abox.get(k) or 0)) < 4 for k in ("x", "y", "width", "height"))
            same = same and P.fingerprint(f["node"]) == a["fp"] and f.get("form_fp", "") == a.get("form_fp", "") \
                and not str(a.get("form_fp", "")).startswith("!")
        if not same:
            return self._err(tool, "COMMIT_APPROVAL_NEEDED",
                             "되돌릴 수 없는 동작입니다. 그 버튼의 ref로 request_approval(summary, amount, merchant, target)을 먼저 부르세요.",
                             element=P.norm(f.get("name", ""))[:80], reason=reason)
        self.armed = None
        why = P.amount_check(int(a.get("amount") or 0), self.observe()["text"])  # always, 0 included
        if why:
            return self._err(tool, "AMOUNT_CHANGED", f"화면 금액이 요청과 맞지 않습니다({why}). 다시 승인이 필요합니다.")
        self._log(tool, "commit_allowed", approval_id=a["id"])
        return None

    def t_request_approval(self, a):
        if self.scope.search_only:
            return self._err("request_approval", "READ_ONLY_SCOPE", "검색 전용 작업입니다.")
        ref = str(a.get("target", ""))
        self.observe()
        loc = self._loc(ref)
        if loc is None:
            return self._err("request_approval", "UNKNOWN_TARGET", "target은 누를 버튼의 ref여야 합니다.")
        f = self._facts(ref, loc)
        try:
            amount = int(round(float(a.get("amount") or 0)))
        except (TypeError, ValueError):
            return self._err("request_approval", "BAD_AMOUNT", "amount는 숫자(원)여야 합니다.")
        if str(f.get("form_fp", "")).startswith("!"):
            return self._err("request_approval", "FORM_UNREADABLE",
                             "이 버튼이 보낼 양식 내용을 확인할 수 없어 승인을 요청하지 않습니다. 결과에 적으세요.")
        why = P.amount_check(amount, self.model["text"])  # deny-only signal
        if why:
            return self._err("request_approval", "AMOUNT_MISMATCH", f"화면의 금액 표시와 맞지 않습니다({why}).")
        fields = {"summary": str(a.get("summary", ""))[:200], "amount": amount, "merchant": str(a.get("merchant", ""))[:80],
                  "url": self.page.url[:300], "origin": P.origin_of(self.page.url), "host": P.host_of(self.page.url),
                  "page_total": amount, "element": P.norm(f["name"])[:80], "claimed": True}
        aid, status = self.approvals("commit", fields)
        self._log("request_approval", status, approval_id=aid, amount=amount)
        if status != "approved":
            return {"text": f"{status.upper()}: 승인되지 않았습니다. 그 동작은 하지 말고 결과에 적으세요.", "error": True}
        self.armed = {"ref": ref, "handle": f["handle"], "box": f["box"], "fp": P.fingerprint(f["node"]), "amount": amount,
                      "form_fp": f.get("form_fp", ""),
                      "id": aid, "origin": P.origin_of(self.page.url), "path": urlparse(self.page.url).path,
                      "until": time.time() + ARM_TTL}
        return {"text": "APPROVED: 그 버튼을 5분 안에 한 번 누를 수 있습니다. 실제 결제는 사용자의 결제 앱 확인이 필요합니다."}

    def t_request_site_access(self, a):
        url = str(a.get("url", ""))
        if P.check_url(url):
            return self._err("request_site_access", "URL_NOT_ALLOWED", "이 주소는 쓸 수 없습니다.")
        reason = str(a.get("reason", ""))[:200]
        host = P.host_of(url)
        hit = self.scope.highrisk_hit(host)
        if hit:
            aid, st = self.approvals("highrisk", {"host": hit, "url": url[:300], "reason": reason})
            self._log("request_site_access", st, approval_id=aid)
            if st != "approved":
                return {"text": f"{st.upper()}: 승인되지 않았습니다.", "error": True}
            self.scope.hr_ok.add(hit)
        if self.scope.site_ok(url):
            return {"text": "APPROVED: 열 수 있습니다."}
        domain = self.scope.reg(host)
        aid, st = self.approvals("site", {"domain": domain, "url": url[:300], "reason": reason})
        self._log("request_site_access", st, approval_id=aid, domain=domain)
        if st != "approved":
            return {"text": f"{st.upper()}: 승인되지 않았습니다.", "error": True}
        self.scope.sites.add(domain)
        self.scope.search_only = False
        return {"text": f"APPROVED: {domain} 를 이 작업의 범위에 넣었습니다."}


# --------------------------------------------------------------------------
# MCP stdio server
# --------------------------------------------------------------------------

def serve(ctl: Controller, inp=sys.stdin, out=sys.stdout) -> None:
    def send(obj):
        out.write(json.dumps(obj, ensure_ascii=False) + "\n")
        out.flush()

    started = False
    buf = ""
    fd = inp.fileno()
    while True:
        r, _, _ = select.select([fd], [], [], 0.25)
        if not r:
            if started:
                ctl.pump()
            continue
        chunk = os.read(fd, 65536).decode("utf-8", "replace")
        if not chunk:
            break
        buf += chunk
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            mid, method = msg.get("id"), msg.get("method")
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}}, "serverInfo": {"name": "haetae-browser", "version": "3"}}})
            elif method == "tools/list":
                send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
            elif method == "tools/call":
                if not started:
                    ctl.start()
                    started = True
                p = msg.get("params") or {}
                res = ctl.call(p.get("name", ""), p.get("arguments") or {})
                send({"jsonrpc": "2.0", "id": mid, "result": {
                    "content": [{"type": "text", "text": res.get("text", "")}], "isError": bool(res.get("error"))}})
                if p.get("name") == "done":
                    started = False
            elif method == "ping":
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            elif mid is not None:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
    if started:
        ctl.stop()


ALLOWED_PTH: set[str] = set()


def _tree(site: Path, interp: Path) -> dict:
    import hashlib
    files = {}
    for p in sorted(site.rglob("*")):
        if p.is_file() and not p.is_symlink() and "__pycache__" not in p.parts:
            files[str(p.relative_to(site))] = hashlib.sha256(p.read_bytes()).hexdigest()
    files["<interpreter>"] = hashlib.sha256(interp.resolve().read_bytes()).hexdigest()
    return files


def verify_ctl_manifest() -> str | None:
    """Whole venv site-packages + the resolved interpreter must match the pin; no stray .pth files."""
    try:
        want = json.loads(CTL_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "manifest missing (run: browser_ctl.py pin)"
    site = Path(want.get("site", ""))
    pth = {p.name for p in site.glob("*.pth")}
    if pth - ALLOWED_PTH:
        return f"unexpected .pth in site-packages: {sorted(pth - ALLOWED_PTH)}"
    return None if _tree(site, VENV_PY) == want.get("files") else "browser-ctl venv files or interpreter changed"


def pin() -> int:
    import playwright
    site = Path(playwright.__file__).resolve().parent.parent
    files = _tree(site, VENV_PY)
    fd = os.open(CTL_MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"site": str(site), "files": files}, f)
    print(f"pinned {len(files)} files (site-packages + interpreter): {CTL_MANIFEST}")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["pin"]:
        return pin()
    if argv[:1] != ["serve"] or "--task" not in argv:
        print(__doc__)
        return 2
    opt = {argv[i]: argv[i + 1] for i in range(1, len(argv) - 1) if argv[i].startswith("--")}
    tid = opt.get("--task", "")
    if not tasks.ID_RE.fullmatch(tid):
        return 2
    test = os.environ.get("HAETAE_BROWSER_TEST") == "1"
    G = P  # approvals/notices/audit helpers (daemon side)
    if test:
        sites = [x for x in opt.get("--sites", "").split(",") if x]
        highrisk = [x for x in opt.get("--highrisk", "").split(",") if x]
        pg = [x for x in opt.get("--pg", "").split(",") if x]
        profile = Path(opt["--profile"])
        import pathguard  # case/Unicode-insensitive (APFS): ~/.OPENJARVIS/brain must not slip through
        if pathguard.same(profile, PROFILE_DIR) or pathguard.within(profile, STATE_DIR):
            print("test mode never uses the real profile or state dir", file=sys.stderr)
            return 2
        decision = opt.get("--approve", "yes")
        approvals = lambda kind, f: (f"{tid}-a1", "approved" if decision == "yes" else "denied")  # noqa: E731
        audit_path = profile.parent / "audit.jsonl"
        login_marker = profile.parent / "login.json"
        notify = lambda text: None  # noqa: E731
    else:
        if not tasks.browser_enabled():
            print("browser profile disabled", file=sys.stderr)
            return 3
        bad = verify_ctl_manifest()
        if bad:
            print(f"browser package check failed: {bad}", file=sys.stderr)
            return 3
        rec = tasks.load(tid) or {}
        sites, highrisk, pg = rec.get("sites") or [], P.load_highrisk(), P.load_pg()
        profile = PROFILE_DIR
        approvals = lambda kind, f: G.daemon_approval(tid, kind, f)  # noqa: E731
        notify = lambda text: G.daemon_notice(tid, text)  # noqa: E731
        audit_path = tasks.STORE / f"{tid}.browser.jsonl"
        login_marker = tasks.login_marker_path(tid)
    os.umask(0o077)
    ctl = Controller(tid, sites, highrisk, pg, profile, approvals, notify, lambda r: G.write_audit(audit_path, r),
                     headless=os.environ.get("BRAIN_BROWSER_HEADED") != "1",
                     test_loopback=[int(x) for x in opt.get("--test-loopback", "").split(",") if x.isdigit()]
                     if test else (), login_marker=login_marker)
    try:
        serve(ctl)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
