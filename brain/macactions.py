"""Daemon Mac actions. No per-turn cap; check_url still limits URLs.

Paths must resolve inside an allowed root. Tainted turns restrict paths to exported folders
and reveals, refuse app launches, and allow checked web URLs and Chrome navigation.
Browser actions log only the operation or host. Tab data is external and never logged.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import app_ctl
import haetae_env
import pathguard  # case/Unicode-insensitive containment (APFS)
import turn_control

ROOT = Path(__file__).resolve().parents[1]
EXPORT_DIR = haetae_env.results_dir()  # HAETAE_RESULTS_DIR, default ~/Desktop/Haetae Results
WORKSPACE = ROOT / "brain" / "workspace"
DOWNLOADS = Path.home() / "Downloads"
APPS_FILE = ROOT / "brain" / "config" / "mac_apps.txt"
# files may be opened only with these extensions (folders always); everything else is refused
OPEN_EXT = {".md", ".txt", ".pdf", ".csv", ".json", ".png", ".jpg", ".jpeg", ".docx", ".xlsx", ".pptx"}
# any path component with one of these is a bundle/package: never opened (reveal is fine)
BUNDLE_EXT = {".app", ".prefpane", ".saver", ".bundle", ".framework", ".plugin", ".kext", ".qlgenerator",
              ".mdimporter", ".appex", ".xpc", ".component", ".wdgt", ".service", ".action", ".workflow",
              ".pkg", ".mpkg", ".photoslibrary", ".systemextension", ".driver", ".dext", ".spotlight"}
ALIASES_FILE = ROOT / "brain" / "config" / "site_aliases.txt"
ACTIONS = ("open_path", "reveal", "open_url", "open_app", "chrome")

TAG = re.compile(r"<mac\b(?P<attrs>[^>]*?)/?>(?:\s*</mac\s*>)?", re.S)
CLOSE = re.compile(r"</mac\s*>")
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
REFUSED_NOTE = "확인이 필요한 동작이라 열지 않았어요."


def strip_tags(text: str) -> str:
    return CLOSE.sub("", TAG.sub("", text or ""))


def parse(raw: str) -> list[dict]:
    out = []
    for m in TAG.finditer(raw or ""):
        a = dict(ATTR.findall(m.group("attrs")))
        if a.get("action") in ACTIONS:
            out.append({k: v for k, v in a.items() if k in ("action", "path", "url", "name", "op", "n")})
    return out


def roots() -> list[Path]:
    out = []
    for r in (EXPORT_DIR, WORKSPACE, DOWNLOADS):
        try:
            out.append(r.resolve())
        except OSError:
            pass
    return out


def _within(p: Path, base: Path) -> bool:
    return pathguard.within(p, base, follow_symlinks=False)  # both already resolved by the caller


def check_path(raw: str, only_export: bool = False, kind: str = "open_path") -> tuple[Path | None, str]:
    """Resolved path if allowed, else (None, reason). open_path: folders, or files with OPEN_EXT
    (no bundles anywhere in the path); tainted turns (only_export): folders only, or reveal."""
    if not raw or "\x00" in raw:
        return None, "empty path"
    try:
        p = Path(os.path.expanduser(raw)).resolve(strict=True)  # follows symlinks
    except (OSError, RuntimeError):
        return None, "not found"
    allowed = [EXPORT_DIR.resolve()] if only_export else roots()
    if not any(_within(p, r) for r in allowed):
        return None, "outside allowed folders"
    if kind == "reveal":
        return p, "ok"  # selecting in Finder never opens anything
    for part in [p] + list(p.parents):
        if part.suffix.lower() in BUNDLE_EXT:
            return None, "app or bundle"
        if any(pathguard.same(part, r, follow_symlinks=False) for r in allowed):
            break
    if p.is_dir():
        return p, "ok"
    if only_export:
        return None, "tainted turn: files can only be revealed"
    if p.suffix.lower() not in OPEN_EXT:
        return None, "file type not allowed"
    if os.access(p, os.X_OK):
        return None, "executable file"
    return p, "ok"


def _blocked_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    if h == "localhost" or h.endswith((".local", ".localhost", ".internal", ".home.arpa", ".lan", ".home")):
        return True
    try:
        ip = ipaddress.ip_address(h.strip("[]"))
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):  # CGNAT / Tailscale peers
        return True
    return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified


def check_url(url: str) -> tuple[str | None, str]:
    """Normalised URL (IDN host as punycode) or (None, reason)."""
    if not isinstance(url, str) or not url or url != url.strip() or len(url) > 2048:
        return None, "bad url"
    if any(ord(c) < 0x21 or 0x7f <= ord(c) <= 0x9f or c.isspace() for c in url):
        return None, "whitespace or control character"
    try:
        u = urlparse(url)
        host = u.hostname or ""
        port = u.port
    except ValueError:
        return None, "bad url"
    if u.scheme not in ("http", "https") or not host:
        return None, "only http/https"
    if u.username or u.password or "@" in u.netloc:
        return None, "userinfo not allowed"
    try:
        puny = host.encode("idna").decode("ascii")
    except UnicodeError:
        return None, "bad host"
    # Browsers also interpret escapes, backslashes and legacy IPv4 spellings in authorities.
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", puny):
        return None, "bad host"
    try:
        puny = socket.inet_ntoa(socket.inet_aton(puny.rstrip(".")))  # numeric only, no DNS
    except OSError:
        pass
    if _blocked_host(puny):
        return None, "local or private address"
    netloc = (f"[{puny}]" if ":" in puny else puny) + (f":{port}" if port is not None else "")
    normalized = u._replace(netloc=netloc).geturl()
    return (normalized, "ok") if len(normalized) <= 2048 else (None, "bad url")


def load_aliases(path: Path | None = None) -> dict[str, list[str]]:
    """'네이버 naver.com' lines: spoken site name -> registrable domains."""
    out: dict[str, list[str]] = {}
    try:
        lines = (path or ALIASES_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for l in lines:
        parts = l.split()
        if len(parts) >= 2 and not l.startswith("#"):
            out.setdefault(parts[0], []).extend(x.lower() for x in parts[1:])
    return out


STOP_LABELS = {"mail", "news", "login", "signin", "home", "shop", "store", "book", "books", "search", "maps",
               "docs", "drive", "cloud", "music", "video", "photo", "photos", "game", "games", "play", "chat", "live",
               "help", "info", "open", "check", "show", "site", "page", "link", "blog", "wiki", "bank", "card",
               "money", "auth", "account", "secure", "update", "free", "best", "apps", "test", "file", "files",
               "data", "time", "today", "weather", "image", "images", "talk", "call", "send", "post", "food"}


SHARED_SUBSITES = {"sites.google.com", "docs.google.com", "drive.google.com", "forms.gle", "storage.googleapis.com",
                   "script.google.com", "blog.naver.com", "cafe.naver.com", "form.office.naver.com"}


def user_named_host(host: str, user_text: str, aliases: dict | None = None) -> bool:
    """True only if the user's own words name the URL's registrable domain (eTLD+1):
    (a) a spoken alias from site_aliases.txt mapped to this host, or (b) the exact registrable domain
    ("naver.com"). Bare labels never count ("google" must not open google.top; "mail" not mail.evil.com)."""
    import tasks  # shared eTLD+1 helper (also used by the browser site scope)
    h = (host or "").lower().rstrip(".")
    reg = tasks.etld1(h)
    t = (user_text or "").lower()
    if not reg or not t:
        return False
    for word, doms in (aliases if aliases is not None else load_aliases()).items():
        # a spoken name covers the domain itself, www. and m. only; sub-sites need their own entry
        if word.lower() in t and any(h in (d, "www." + d, "m." + d) for d in doms):
            return True
    if h in SHARED_SUBSITES or any(h.endswith("." + x) for x in SHARED_SUBSITES):
        return h in t  # user-content hosts: only the exact host counts, never "google.com"
    return reg in t


def load_apps(path: Path | None = None) -> list[str]:
    try:
        lines = (path or APPS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [l.strip() for l in lines if l.strip() and not l.strip().startswith("#")]


# Only these literal bodies become AppleScript. The tag never supplies source.
_CHROME_BODIES = {
    "focus": "activate",
    "window_new": "make new window",
    "tab_next": "set active tab index to (active tab index mod (count of tabs)) + 1",
    "tab_prev": "set active tab index to ((active tab index + (count of tabs) - 2) mod (count of tabs)) + 1",
    "tab_index": """set n to (item 1 of argv) as integer
        if n < 1 or n > (count of tabs) then error number -1719
        set active tab index to n""",
    "tab_new": """if argv is {} then
            make new tab at end of tabs
        else
            make new tab at end of tabs with properties {URL:(item 1 of argv)}
        end if""",
    "tab_close": "close active tab",
    "back": "go back active tab",
    "forward": "go forward active tab",
    "reload": "reload active tab",
    "tab_list": """set rows to {}
        set total to count of tabs
        if total > 20 then set total to 20
        repeat with i from 1 to total
            set t to title of tab i
            if length of t > 60 then set t to text 1 thru 60 of t
            set h to (current application's NSURL's URLWithString:(URL of tab i))'s |host|()
            if h is missing value then set h to ""
            set end of rows to {t, h as text}
        end repeat
        set payload to current application's NSJSONSerialization's dataWithJSONObject:rows options:0 |error|:(missing value)
        return (current application's NSString's alloc()'s initWithData:payload encoding:4) as text""",
}


def _chrome_script(op: str, body: str) -> str:
    header = 'use framework "Foundation"\nuse scripting additions\n' if op == "tab_list" else ""
    guard = '' if op == "focus" else 'if application "Google Chrome" is not running then error number -600\n'
    if op not in ("focus", "window_new"):
        body = 'tell front window\n        ' + body + '\n    end tell'
    return (header + 'on run argv\n' + guard + 'tell application "Google Chrome"\n    ' + body
            + '\nend tell\nreturn ""\nend run')


CHROME_SCRIPTS = {op: _chrome_script(op, body) for op, body in _CHROME_BODIES.items()}
CHROME_FAILED = "크롬을 조작하지 못했어요."
SCROLL_FAILED = "스크롤은 아직 못 해요"


def _chrome_plan(a: dict) -> tuple[list[str] | None, str, str]:
    op = a.get("op", "")
    if op not in CHROME_SCRIPTS:
        return None, "chrome", "unsupported op"
    if ("n" in a and op != "tab_index") or ("url" in a and op != "tab_new"):
        return None, op, "unexpected argument"
    argv = ["/usr/bin/osascript", "-e", CHROME_SCRIPTS[op]]
    if op == "tab_index":
        n = a.get("n", "")
        if not isinstance(n, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", n) or int(n) > 2147483647:
            return None, op, "bad index"
        argv.append(n)
    if "url" in a:
        url, why = check_url(a["url"])
        if not url:
            return None, op, why
        return argv + [url], urlparse(url).hostname, "ok"
    return argv, op, "ok"


def _tabs(stdout: str) -> list[dict]:
    rows = json.loads(stdout)
    if not isinstance(rows, list):
        raise ValueError("bad tab list")
    tabs = []
    for row in rows[:20]:
        if not isinstance(row, list) or len(row) != 2 or not all(isinstance(x, str) for x in row):
            raise ValueError("bad tab")
        title, host = row
        tabs.append({"n": len(tabs) + 1, "title": title[:60], "host": host[:253]})
    return tabs


def plan(action: dict, tainted: bool, apps: list[str] | None = None, user_text: str = "",
         aliases: dict | None = None) -> tuple[list[str] | None, str, str]:
    """(argv or None, log target, reason). Pure: no side effects."""
    kind = action.get("action")
    if kind in ("open_path", "reveal"):
        p, why = check_path(action.get("path", ""), only_export=tainted, kind=kind)
        if not p:
            return None, "path", ("tainted: only Haetae Results" if tainted and why == "outside allowed folders" else why)
        return (["/usr/bin/open", "-R", str(p)] if kind == "reveal" else ["/usr/bin/open", str(p)]), str(p), "ok"
    if kind == "open_url":
        url, why = check_url(action.get("url", ""))
        if not url:
            return None, "url", why
        host = urlparse(url).hostname or ""
        return ["/usr/bin/open", url], host, "ok"
    if kind == "chrome":
        return _chrome_plan(action)
    if tainted:
        return None, kind, "tainted turn: needs the user's own request"
    if kind == "open_app":
        name = (action.get("name") or "").strip()
        allowed = {a.lower(): a for a in (apps if apps is not None else load_apps())}
        if name.lower() not in allowed:
            return None, name[:40], "app not in mac_apps.txt"
        return ["/usr/bin/open", "-a", allowed[name.lower()]], allowed[name.lower()], "ok"
    return None, "", "unknown action"


def _turn_actions(raw: str) -> list[dict]:
    """Preserve tag order. No per-turn cap."""
    return list(parse(raw))


def handle(raw: str, tainted: bool, log=print, runner=None, apps: list[str] | None = None,
           user_text: str = "", aliases: dict | None = None, web: bool = False) -> list[dict]:
    results = []
    actions = _turn_actions(raw)
    # Apply the same Mac policy to both sides of a tab read, regardless of tag order.
    tainted = tainted or any(a["action"] == "chrome" and a.get("op") == "tab_list" for a in actions)
    for a in actions:
        turn_control.check()
        kind = a["action"]
        chrome = kind == "chrome"
        result = {"action": kind, "ok": False}
        results.append(result)
        op = a.get("op", "") if chrome else ""
        if op in app_ctl.CHROME_SCROLL_KEYS:
            ok = "url" not in a and "n" not in a and app_ctl.request_chrome_scroll(op)
            result.update(ok=ok, target=op, reason="ok" if ok else "scroll failed")
            if not ok:
                result["say"] = SCROLL_FAILED
            log(f"mac chrome {'ok' if ok else 'failed'}: {op}")
            continue
        argv, target, why = plan(a, tainted, apps)
        if argv is None:
            log(f"mac {kind} refused: {why} ({target})")
            result["reason"] = why
        else:
            turn_control.check()
            try:
                r = runner(argv) if runner else subprocess.run(
                    argv, capture_output=True, text=True, timeout=3 if chrome else 10)
                if r.returncode == 0:
                    if op == "tab_list":
                        result.update(tabs=_tabs(r.stdout), external=True)
                    result["ok"] = True
                else:
                    why = "command failed"
            except turn_control.TurnCancelled:
                raise
            except Exception as exc:
                why = type(exc).__name__
            result.update(target=target, reason=why)
            log(f"mac {kind} {'ok' if result['ok'] else 'failed'}: {target}")
        if chrome and not result["ok"]:
            result["say"] = CHROME_FAILED
        elif result["ok"] and (tainted or web) and (kind == "open_url" or (op == "tab_new" and "url" in a)):
            result["say"] = f"열었어요: {target}"
    return results
