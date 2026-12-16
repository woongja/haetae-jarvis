#!/usr/bin/env python3
"""자비스 browser gate: the security boundary between a browser task and the real browser.

A browser-profile task (tasks.py, profile="browser") gets exactly one MCP server: this stdio proxy.
It spawns a PINNED @playwright/mcp (installed in ~/.openjarvis/brain/browser-mcp, version PINNED,
file manifest verified at start) driving Chrome with its own profile, and decides every tool call
deterministically. The model sees only the tools in ALLOWED plus two gate tools; never codes.

Trust model (v2, after the 2026-12-05 verifier FAIL): page-controlled TEXT is never used for a
security decision. The gate asks the browser itself, through its own browser_evaluate calls whose
JSON result carries a fresh random nonce:
- the active page URL (location.href), its iframes, its visible text (for totals), the focused
  element, and for an action target the REAL element the locator resolves to (tag, type, role,
  label/text, form/submit semantics, link href, owning document URL, inline onchange);
- open tabs come from browser_tabs list, URL parsed from the end of each line only.
Snapshot text is only shown to the model.

Site scope: only the task's `sites` (registrable domains + subdomains),
or the read-only search scope when none; payment hops (brain/config/browser_pg.txt) only after an
in-scope page; anything else needs request_site_access (SMS approval, adds to this task only).
Out-of-scope navigation is refused up front, blanked/closed afterwards, out-of-scope frames hidden.

Policy within scope:
- No code execution, evaluation, file upload/drop, network inspection, file-writing arguments;
  click is left-button, no modifiers. Targets must look like snapshot refs ((f\\d+)?e\\d+).
- Password / card / CVC / 주민번호 fields are refused (password -> LOGIN_REQUIRED + "[로그인 필요]").
  CAPTCHA / 2FA / passkey text -> HUMAN_NEEDED + "[사람 확인 필요]".
- Commit gate (needs request_approval approved on the user's channel): elements whose normalized
  name (NFKC, format chars removed, Greek/Cyrillic look-alikes folded) matches the commit words,
  form submit buttons (unless a search form), buttons with no name, buttons/links on checkout URLs,
  submit-typing / Enter / Space / modifier+Enter unless the focus is a search box, selects and
  checkboxes with inline auto-submit or on checkout pages, dialog accepts that look like commits.
  An approval arms ONE commit: same origin + path + the element named at request time, 5 minutes,
  and the page's final total must equal the approved amount (several different totals -> refused,
  amount 0 -> no non-zero total allowed).
- High-risk domains (brain/config/browser_highrisk.txt) need request_site_access. After every call
  the gate checks the real URL, iframes and all open tabs: high-risk pages are blanked, high-risk
  tabs closed, high-risk iframes blank the page. Links to high-risk hosts are refused before click.
- URLs: http/https only, ASCII, no userinfo/@, backslash, whitespace or control chars, query <= 512.
- Every decision is appended to ~/.openjarvis/brain/tasks/<id>.browser.jsonl (0600).

Residual risks (README): a page can still move what the model read to another in-scope or
approved site; requests to a high-risk host (redirect, iframe, popup) leave
before the gate can blank/close them; element text can change between check and click.

CLI:  browser_gate.py serve --task <id> | login | doctor | pin
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tasks  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATE_DIR = Path.home() / ".openjarvis" / "brain"
MCP_DIR = STATE_DIR / "browser-mcp"
PINNED = "0.0.86"
MCP_CLI = MCP_DIR / "node_modules" / "@playwright" / "mcp" / "cli.js"
MANIFEST = STATE_DIR / "browser-mcp.manifest.json"
NODE_BIN = "/opt/homebrew/bin/node"
PROFILE_DIR = STATE_DIR / "browser-profile"
HIGHRISK_FILE = ROOT / "brain" / "config" / "browser_highrisk.txt"
PG_FILE = ROOT / "brain" / "config" / "browser_pg.txt"
SEARCH_PATHS = {"www.google.com": ("/search",)}   # default read-only scope: results pages only
CHROME_APP = Path("/Applications/Google Chrome.app")
CHROME_BIN = CHROME_APP / "Contents" / "MacOS" / "Google Chrome"

ALLOWED = {
    "browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_click", "browser_type",
    "browser_fill_form", "browser_select_option", "browser_hover", "browser_press_key",
    "browser_wait_for", "browser_tabs", "browser_take_screenshot", "browser_find",
    "browser_handle_dialog", "browser_close", "browser_resize",
}
STRIP_ARGS = ("filename", "isolatedContext", "button", "modifiers")
TARGETED = {"browser_click", "browser_type", "browser_select_option", "browser_hover"}
REF_FMT = re.compile(r"^(f\d+)?e\d+$")

COMMIT_WORDS = (r"결제|구매|주문|예약|예매|보내기|전송|송금|이체|신청|등록|제출|발행|게시|공유|삭제|탈퇴|해지|"
                r"\bpay\b|\bbuy\b|\border\b|\bsubmit\b|\bsend\b|\bpost\b|\bconfirm\b|\bproceed\b|"
                r"\bpurchase\b|\bbook\b|\breserve\b|\bdelete\b|\btransfer\b|checkout|place order")
COMMIT_RE = re.compile(f"({COMMIT_WORDS})", re.I)
CHECKOUT_URL_RE = re.compile(r"(checkout|/order|orders?/|/payment|/pay\b|/pay/|/cart/pay|billing|"
                             r"purchase|결제|주문|reservation/confirm|/booking/confirm)", re.I)
SENSITIVE_RE = re.compile(r"(비밀번호|패스워드|password|passwd|\bpw\b|암호|카드\s*번호|card\s*number|"
                          r"cvc|cvv|보안\s*코드|security code|유효\s*기간|expir|주민\s*등록|주민번호|계좌\s*비밀)", re.I)
PASSWORD_RE = re.compile(r"(비밀번호|패스워드|password|passwd|\bpw\b|암호)", re.I)
SEARCH_RE = re.compile(r"(검색|search|찾기)", re.I)
LOGIN_URL_RE = re.compile(r"(/login|/signin|/sign-in|nidlogin|/auth/|accounts\.google\.com|/member/login)", re.I)
HUMAN_RE = re.compile(r"(captcha|recaptcha|자동\s*입력\s*방지|보안\s*문자|인증\s*번호|\botp\b|2단계\s*인증|"
                      r"two-step|2-step|2fa|패스키|passkey|본인\s*인증|휴대폰\s*인증)", re.I)
SNAP_LINK_RE = re.compile(r"- \[Snapshot\]\(([^)]+\.yml)\)")
TAB_LINE_RE = re.compile(r"^- (\d+): .*\]\(([^()\s]*)\)\s*$")
ARM_TTL = 300
MAX_QUERY = 512
FORM_ROLES = {"checkbox", "radio", "combobox", "textbox", "searchbox", "option", "slider", "spinbutton", "listbox"}
SAFE_KEYS = {"ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Escape", "Backspace", "Delete", "Tab",
             "Shift+Tab", "PageUp", "PageDown", "Home", "End"}
ACTIVATE_KEYS = {"Enter", "NumpadEnter", " ", "Space", "Spacebar"}

# Greek / Cyrillic letters that look like Latin ones (NFKC does not fold these)
_CONFUSABLES = str.maketrans({
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N", "Ο": "O",
    "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X", "α": "a", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o",
    "ρ": "p", "τ": "t", "υ": "u", "χ": "x", "у": "y",
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C", "Т": "T",
    "Х": "X", "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "ѕ": "s", "і": "i", "ј": "j",
    "Ѕ": "S", "І": "I", "Ј": "J", "ԁ": "d", "ɡ": "g", "ⅼ": "l",
})


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------

def norm(text: str) -> str:
    """NFKC (recomposes NFD Hangul), drop format chars (zero-width etc.), fold look-alikes, collapse."""
    t = unicodedata.normalize("NFKC", text or "")
    t = "".join(ch for ch in t if unicodedata.category(ch) != "Cf")
    t = t.translate(_CONFUSABLES)
    return " ".join(t.split())


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def origin_of(url: str) -> str:
    try:
        u = urlparse(url)
        return f"{u.scheme}://{(u.hostname or '').lower()}" + (f":{u.port}" if u.port else "")
    except ValueError:
        return ""


def check_url(url: str) -> str | None:
    """Reason string if the URL must be refused before the browser sees it, else None."""
    if not isinstance(url, str) or not url:
        return "empty"
    if any(ord(c) < 0x21 or ord(c) == 0x7f or ord(c) > 0x7e for c in url):
        return "non-ASCII, space or control character"
    if "\\" in url or "@" in url:
        return "backslash or @ (userinfo)"
    try:
        u = urlparse(url)
    except ValueError:
        return "unparseable"
    if u.scheme not in ("http", "https") or not u.hostname:
        return "only http/https"
    if len(u.query) > MAX_QUERY:
        return f"query longer than {MAX_QUERY}"
    return None


def load_highrisk(path: Path | None = None) -> list[str]:
    try:
        lines = (path or HIGHRISK_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [l.strip().lower().lstrip(".") for l in lines if l.strip() and not l.strip().startswith("#")]


def is_highrisk(host: str, highrisk: list[str]) -> str | None:
    h = (host or "").lower().rstrip(".")
    for d in highrisk:
        if h == d or h.endswith("." + d):
            return d
    return None


def load_pg(path: Path | None = None) -> list[str]:
    return load_highrisk(path or PG_FILE)


def host_match(host: str, entries) -> bool:
    h = (host or "").lower().rstrip(".")
    return any(h == e or h.endswith("." + e) for e in entries)


def parse_tabs(text: str) -> list[tuple[int, str]]:
    """(index, url) from browser_tabs output; URL is the trailing '(...)' of each line only."""
    out = []
    for line in (text or "").splitlines():
        m = TAB_LINE_RE.match(line)
        if m:
            out.append((int(m.group(1)), m.group(2)))
    return out


_NUM = r"(\d{1,3}(?:[,.]\d{3})+|\d+)"
_AMT = re.compile(r"(?:(\d+)\s*만\s*" + _NUM + r"?|" + _NUM + r")\s*원|(?:₩|krw)\s*" + _NUM, re.I)
_FOREIGN = re.compile(r"[$€£¥]\s*\d|\d\s*(usd|eur|jpy|달러|엔)\b", re.I)
FINAL_LABEL_RE = re.compile(r"(최종\s*결제\s*금액|최종\s*금액|총\s*결제\s*금액|결제\s*예정(\s*금액)?|결제\s*금액|결제\s*할\s*금액|"
                            r"결제\s*하실\s*금액|주문\s*금액|총\s*주문\s*금액|총\s*금액|합계\s*금액|amount due|order total|"
                            r"grand total|total due)", re.I)
TOTAL_LABEL_RE = re.compile(r"(총\s*(상품)?\s*금액|합계|총액|\btotal\b)", re.I)
ZERO_FLOOR = 100  # amount 0 is accepted only if no won amount >= this is on the page


def amounts(text: str) -> list[int]:
    """Won amounts: '12,300원', '59.800원', '5만 9,800원', '3만원', '₩59,800', 'KRW 59,800'."""
    out = []
    for m in _AMT.finditer(text or ""):
        man, rest, plain, sym = m.groups()
        digits = rest or plain or sym
        val = int(re.sub(r"[,.]", "", digits)) if digits else 0
        if man:
            val += int(man) * 10000
        out.append(val)
    return out


def page_totals(text: str) -> set[int]:
    """Labelled totals. A label alone on its line takes the LARGEST amount of the next 2 lines."""
    lines = (text or "").splitlines()
    for label in (FINAL_LABEL_RE, TOTAL_LABEL_RE):
        found = set()
        for i, line in enumerate(lines):
            lm = label.search(line)
            if not lm:
                continue
            same = amounts(line[lm.end():])
            if same:
                found.add(same[0])
            else:
                nxt = amounts(" ".join(lines[i + 1:i + 3]))
                if nxt:
                    found.add(max(nxt))
        if found:
            return found
    return set()


def amount_check(approved: int, text: str) -> str | None:
    """None if OK, else the refusal reason. text = visible snapshot text (struck-out prices and
    iframe content already removed). The approved amount must be the page's largest won amount and
    equal every labelled total; foreign currencies are refused; 0 needs a page with no real price."""
    if _FOREIGN.search(text or ""):
        return "foreign currency on the page"
    allv = amounts(text)
    totals = page_totals(text)
    if approved == 0:
        return None if not [v for v in allv if v >= ZERO_FLOOR] else "page shows a price"
    if not allv:
        return "no readable amount on the page"
    if approved < max(allv):
        return "a larger amount is on the page"
    if not totals:
        return "no labelled total on the page"
    if len(totals) > 1:
        return "several different totals on the page"
    return None if approved in totals else "total differs from the approved amount"


def text_result(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _result_text(res) -> str:
    if not isinstance(res, dict):
        return ""
    return "\n".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")


def parse_eval(res, nonce: str) -> dict | None:
    """Our own browser_evaluate result (main world: page JS can forge it, so it is only ever used
    as an extra DENY signal, never to allow anything)."""
    text = _result_text(res)
    m = re.search(r"^### Result\n(.+)$", text, re.M)
    if not m:
        return None
    try:
        inner = json.loads(m.group(1))
        obj = json.loads(inner) if isinstance(inner, str) else None
    except ValueError:
        return None
    if not isinstance(obj, dict) or obj.get("n") != nonce:
        return None
    return obj


EL_JS = r"""(el) => { const N = "%s";
  const f = el.form || (el.closest && el.closest('form'));
  const tag = el.tagName; const type = (el.getAttribute('type') || '').toLowerCase();
  return JSON.stringify({n: N, type, autocomplete: el.getAttribute('autocomplete') || '',
    inform: !!f, action: f ? (f.action || '') : '', onchange: el.getAttribute('onchange') || '',
    submit: (tag === 'BUTTON' && !!f && (type === '' || type === 'submit')) || (tag === 'INPUT' && (type === 'submit' || type === 'image'))});
}"""


# --------------------------------------------------------------------------
# Aria snapshot model (computed by Playwright outside the page's JS world)
# --------------------------------------------------------------------------

_NODE_RE = re.compile(r'^(\s*)-\s+([a-zA-Z][\w-]*)(?:\s+"((?:[^"\\]|\\.)*)")?((?:\s+\[[^\]"]*\])*)\s*(?::\s*(.*))?$')
_URL_RE = re.compile(r'^(\s*)-\s+/url:\s*(\S+)\s*$')


def snapshot_block(text: str) -> str | None:
    m = re.search(r"^### Snapshot\n```yaml\n(.*?)\n```", text or "", re.S | re.M)
    if m:
        return m.group(1)
    if text and not text.lstrip().startswith("###") and re.match(r"^\s*- ", text):
        return text  # a raw .yml snapshot file written by Playwright
    return None


def parse_aria(yaml: str) -> dict:
    """{nodes: [...], refs: {ref: node}, active: ref|None, text: visible text}. Nodes inside an iframe
    or a deletion (struck-out) subtree are flagged; iframe content never enters refs or text."""
    nodes, stack = [], []
    for line in (yaml or "").splitlines():
        um = _URL_RE.match(line)
        if um:
            ind = len(um.group(1))
            for nd in reversed(nodes):
                if nd["indent"] < ind:
                    if nd["role"] == "link" and not nd["url"]:
                        nd["url"] = um.group(2)
                    break
            continue
        m = _NODE_RE.match(line)
        if not m:
            continue
        ind = len(m.group(1))
        while stack and stack[-1]["indent"] >= ind:
            stack.pop()
        parent = stack[-1] if stack else None
        attrs = m.group(4) or ""
        rm = re.search(r"\[ref=((?:f\d+)?e\d+)\]", attrs)
        text = (m.group(5) or "").strip()
        if text.startswith('"') and text.endswith('"'):
            try:
                text = json.loads(text)
            except ValueError:
                text = text.strip('"')
        nd = {"indent": ind, "role": m.group(2), "name": (m.group(3) or "").replace('\\"', '"'), "ref": rm.group(1) if rm else "",
              "active": "[active]" in attrs, "url": "", "text": text, "parent": parent,
              "framed": bool(parent and (parent["framed"] or parent["role"] == "iframe")),
              "struck": bool(parent and parent["struck"]) or m.group(2) == "deletion"}
        nodes.append(nd)
        stack.append(nd)
    refs, dup, active = {}, set(), None
    for nd in nodes:
        r = nd["ref"]
        if not r or nd["framed"]:
            continue
        if r in refs:
            dup.add(r)
        refs[r] = nd
        if nd["active"]:
            active = r
    for r in dup:
        refs.pop(r, None)
    lines = [" ".join(x for x in (nd["name"], nd["text"]) if x) for nd in nodes
             if not nd["framed"] and not nd["struck"] and nd["role"] != "iframe"]
    return {"nodes": nodes, "refs": refs, "active": active, "text": "\n".join(l for l in lines if l)}


def fingerprint(nd: dict) -> str:
    """Structural identity of a node: its ancestor chain and its neighbours' role/name."""
    chain, p = [], nd.get("parent")
    while p is not None:
        chain.append(f"{p['role']}:{norm(p['name'])[:40]}")
        p = p.get("parent")
    return "/".join(reversed(chain)) + f"|{nd['role']}:{norm(nd['name'])[:60]}|{norm(nd['text'])[:60]}"


def strip_frames(text: str) -> str:
    """Remove every iframe subtree from snapshot yaml (keep a placeholder line)."""
    out, skip = [], None
    for line in (text or "").splitlines():
        ind = len(line) - len(line.lstrip(" "))
        if skip is not None:
            if line.strip() and ind > skip:
                continue
            skip = None
        if re.match(r"^\s*- iframe\b", line):
            out.append(line.rstrip(":") + " (프레임 내용은 보이지 않습니다)")
            skip = ind
            continue
        out.append(line)
    return "\n".join(out)


def parse_snapshot(text: str) -> dict[str, dict]:
    """ref -> {role, name} (outside iframes), for display/tests."""
    y = snapshot_block(text)
    if y is None:
        return {}
    return {r: {"role": n["role"], "name": n["name"]} for r, n in parse_aria(y)["refs"].items()}


def redirect_param(url: str, here: str = "") -> str | None:
    """Host of a URL carried in the query (to=, url=, next=, returnUrl=, q=http…) if it differs
    from the target's registrable domain: an open redirect / exfil hop."""
    try:
        u = urlparse(url)
    except ValueError:
        return "?"
    from urllib.parse import parse_qsl, unquote
    target = tasks.etld1(u.hostname or "") or (u.hostname or "")
    for _, v in parse_qsl(u.query, keep_blank_values=True):
        v = unquote(v)
        m = re.search(r"(?:https?:)?//([^/?#\s]+)", v, re.I)
        if m:
            try:
                h = (urlparse("http://" + m.group(1)).hostname or "").lower()
            except ValueError:
                return "?"
            if not h or (tasks.etld1(h) or h) != target:
                return h or "?"
    return None


def is_search_node(nd: dict | None) -> bool:
    if not nd:
        return False
    return nd["role"] == "searchbox" or (nd["role"] in ("textbox", "combobox") and bool(SEARCH_RE.search(norm(nd["name"]))))


def commit_reason(nd: dict, page_url: str, ev: dict | None = None) -> str | None:
    """Why clicking this node counts as a commit. nd = aria node (trusted); ev = main-world eval
    (untrusted: may only ADD reasons)."""
    name = norm(nd.get("name", "") + " " + (nd.get("text", "") if nd.get("role") == "button" else ""))
    role = nd.get("role", "")
    on_checkout = bool(CHECKOUT_URL_RE.search(page_url or ""))
    if COMMIT_RE.search(name):
        return "commit word"
    if role == "button" and not name.strip():
        return "button without a name"
    if on_checkout and ("확인" in name or role not in FORM_ROLES):
        return "checkout page"
    if role == "link" and not nd.get("url"):
        return "script link"  # a 'link' with no URL runs page code (could submit anything)
    if ev and ev.get("submit"):
        return "form submit"
    return None


GATE_TOOLS = [
    {"name": "request_approval",
     "description": ("결제·구매·주문·예약·전송처럼 되돌릴 수 없는 버튼을 누르기 전에 반드시 호출한다. target은 누를 버튼의 ref. "
                     "사용자가 휴대폰에서 승인하면(최대 10분) 그 페이지에서 그 버튼을 한 번만 누를 수 있다. 금액은 화면의 최종 금액(원, 숫자)."),
     "inputSchema": {"type": "object", "required": ["summary", "amount", "merchant", "url", "target"], "properties": {
         "summary": {"type": "string", "description": "무엇을 하는지 한 줄 (예: 'KTX 서울→부산 12/24 09:00 1매')"},
         "amount": {"type": "number", "description": "최종 결제 금액(원). 무료면 0"},
         "merchant": {"type": "string", "description": "사이트/가게 이름"},
         "url": {"type": "string", "description": "지금 페이지 URL"},
         "target": {"type": "string", "description": "누를 버튼의 snapshot ref (예: e12)"}}}},
    {"name": "request_site_access",
     "description": "이 작업의 사이트 범위 밖이거나 고위험(은행, 증권, 정부, 계정 보안) 사이트에 가기 전에 호출한다. 사용자 승인을 기다린다.",
     "inputSchema": {"type": "object", "required": ["url", "reason"], "properties": {
         "url": {"type": "string"}, "reason": {"type": "string"}}}},
]


# --------------------------------------------------------------------------
# Gate
# --------------------------------------------------------------------------

class Gate:
    def __init__(self, task_id: str, highrisk: list[str], audit, upstream_call, approvals=None,
                 notify=None, read_file=None, now=time.time, sites=None, pg=None):
        """sites: registrable domains for this task (tasks.parse_sites). None/empty -> the read-only
        search scope (search.naver.com, www.google.com/search)."""
        self.task_id = task_id
        self.sites = set(sites or [])
        self.search_only = not self.sites
        self.pg = list(pg) if pg is not None else load_pg()
        self.pg_flow = False
        self.highrisk = highrisk
        self.audit = audit
        self.upstream_call = upstream_call
        self.approvals = approvals
        self.notify = notify or (lambda text: None)
        self.read_file = read_file or (lambda p: Path(p).read_text(encoding="utf-8"))
        self.now = now
        self.refs: dict[str, dict] = {}
        self.url = ""            # current tab URL from browser_tabs list (Playwright page.url())
        self.modal = ""
        self.armed: dict | None = None
        self.hr_ok: set[str] = set()
        self.noticed: set[str] = set()

    # -- helpers ----------------------------------------------------------
    def _log(self, tool, decision, **kw):
        self.audit({"ts": round(self.now(), 3), "tool": tool, "url": self.url, "decision": decision, **kw})

    def _blocked(self, tool, code, msg, **kw):
        self._log(tool, code, **kw)
        return text_result(f"{code}: {msg}", error=True)

    def _notice_once(self, key: str, text: str):
        if key not in self.noticed:
            self.noticed.add(key)
            self.notify(text)

    def _hr(self, url_or_host: str) -> str | None:
        host = host_of(url_or_host) if "://" in (url_or_host or "") else url_or_host
        hit = is_highrisk(host, self.highrisk)
        return hit if hit and hit not in self.hr_ok else None

    def in_scope(self, url: str) -> bool:
        if not url or url.startswith("about:"):
            return True
        host = host_of(url)
        if not host:
            return False
        if self.search_only and host in tasks.SEARCH_HOSTS:
            prefixes = SEARCH_PATHS.get(host)
            return not prefixes or urlparse(url).path.startswith(prefixes)
        return (tasks.etld1(host) or host) in self.sites

    def pg_hop(self, url: str, from_url: str) -> bool:
        if not host_match(host_of(url), self.pg):
            return False
        if self.pg_flow:
            return True
        if not from_url or from_url.startswith("about:"):
            return False  # a payment page needs a real in-scope referrer
        return self.in_scope(from_url) and not host_match(host_of(from_url), self.pg)

    def readonly(self) -> bool:
        return self.search_only and host_of(self.url) in tasks.SEARCH_HOSTS

    def _abs(self, href: str) -> str:
        from urllib.parse import urljoin
        return urljoin(self.url or "", href or "")

    # -- ground truth from Playwright (not from page JS) --------------------
    def current_url(self) -> str | None:
        tabs_text = _result_text(self.upstream_call("browser_tabs", {"action": "list"}))
        for line in tabs_text.splitlines():
            m = re.match(r"^- \d+: \(current\) .*\]\(([^()\s]*)\)\s*$", line)
            if m:
                return m.group(1)
        return None

    def observe(self, snapshot_text: str | None = None) -> dict | None:
        """URL from the tab list, nodes from Playwright's aria snapshot (computed outside page JS)."""
        url = self.current_url()
        if url is None:
            return None
        self.url = url
        if snapshot_text is None:
            snapshot_text = _result_text(self.upstream_call("browser_snapshot", {}))
        y = snapshot_block(snapshot_text)
        if y is None:
            return None
        model = parse_aria(y)
        self.refs = {r: {"role": n["role"], "name": n["name"]} for r, n in model["refs"].items()}
        return {"url": url, **model}

    def _ev(self, ref: str) -> dict | None:
        """Main-world eval of the target: a DENY-only signal (page JS can forge it)."""
        if not REF_FMT.match(ref or ""):
            return None
        nonce = secrets.token_hex(12)
        res = self.upstream_call("browser_evaluate", {"function": EL_JS % nonce, "element": "gate check", "target": ref})
        return parse_eval(res, nonce)

    # -- tools/list ---------------------------------------------------------
    def filter_tools(self, tools: list[dict]) -> list[dict]:
        out = []
        for t in tools:
            if t.get("name") not in ALLOWED:
                continue
            t = json.loads(json.dumps(t))
            props = (t.get("inputSchema") or {}).get("properties") or {}
            for k in STRIP_ARGS:
                props.pop(k, None)
            out.append(t)
        return out + GATE_TOOLS

    # -- tools/call -----------------------------------------------------------
    def call(self, name: str, args: dict) -> dict:
        args = {k: v for k, v in (args or {}).items() if k not in STRIP_ARGS}
        if name == "request_approval":
            return self._request_approval(args)
        if name == "request_site_access":
            return self._request_site(args)
        if name not in ALLOWED:
            return self._blocked(name, "TOOL_NOT_ALLOWED", "이 도구는 쓸 수 없습니다.")
        if name == "browser_click":
            args.pop("doubleClick", None)
        decision = self._decide(name, args)
        if decision is not None and "content" in decision:
            return decision
        if decision and self.readonly():
            return self._blocked(name, "READ_ONLY_SCOPE", "검색 전용 작업이라 제출·결제 같은 동작은 할 수 없습니다.")
        if decision:
            ok = self._use_arm(name, decision)
            if ok is not True:
                return ok
        res = self.upstream_call(name, args)
        return self._post(name, res, committed=bool(decision))

    def _nav_check(self, name, url):
        why = check_url(url)
        if why:
            return self._blocked(name, "URL_NOT_ALLOWED", f"이 주소는 열 수 없습니다 ({why}).", target_url=str(url)[:200])
        hop = redirect_param(url)
        if hop:
            return self._blocked(name, "REDIRECT_PARAM_BLOCKED",
                                 f"주소 안에 다른 사이트({hop})로 보내는 값이 있어 열지 않습니다.", target_url=url[:200])
        pg_ok = self.pg_hop(url, self.url)
        hit = None if pg_ok else self._hr(url)
        if hit:
            return self._blocked(name, "HIGHRISK_APPROVAL_NEEDED",
                                 f"{hit} 는 고위험 사이트입니다. request_site_access(url, reason)로 사용자 승인을 먼저 받으세요.",
                                 target_url=url[:200])
        if not (self.in_scope(url) or pg_ok):
            return self._blocked(name, "SCOPE_APPROVAL_NEEDED",
                                 f"{host_of(url)} 는 이 작업의 사이트 범위 밖입니다. 꼭 필요하면 request_site_access(url, reason)로 "
                                 "사용자 승인을 받으세요.", target_url=url[:200])
        return None

    def _decide(self, name, args):
        """Refusal result, commit dict {element, ref, fp, reason}, or None (plain action)."""
        if name == "browser_navigate" or (name == "browser_tabs" and args.get("action") == "new" and args.get("url")):
            self.url = self.current_url() or self.url
            r = self._nav_check(name, args.get("url", ""))
            if r:
                return r
            self._log(name, "allow", target_url=str(args.get("url", ""))[:200])
            return None
        if name in TARGETED or name == "browser_fill_form":
            obs = self.observe()
            if not obs:
                return self._blocked(name, "PAGE_UNKNOWN", "페이지 상태를 확인할 수 없습니다. 다시 시도하세요.")
            fields = args.get("fields") if name == "browser_fill_form" else [args]
            commit = None
            for f in fields or []:
                ref = str(f.get("target", ""))
                nd = obs["refs"].get(ref) if REF_FMT.match(ref) else None
                if not nd and any(n["ref"] == ref and n["framed"] for n in obs["nodes"]):
                    return self._blocked(name, "FRAME_NOT_ALLOWED", "프레임 안 요소는 다룰 수 없습니다.")
                if not nd:
                    return self._blocked(name, "UNKNOWN_TARGET",
                                         "target은 가장 최근 browser_snapshot의 ref(예: e12)여야 합니다. snapshot을 다시 찍으세요.",
                                         target=ref[:60])
                ev = self._ev(ref)  # deny-only
                if nd["url"] and name == "browser_click":
                    r = self._nav_check(name, self._abs(nd["url"]))
                    if r:
                        return r
                if name in ("browser_type", "browser_fill_form"):
                    probe = norm(" ".join(str(x) for x in (nd["name"], f.get("name", ""), f.get("element", ""),
                                                           (ev or {}).get("autocomplete", ""))))
                    if (ev or {}).get("type") == "password" or PASSWORD_RE.search(probe):
                        return self._sensitive(name, nd, password=True)
                    if SENSITIVE_RE.search(probe) or (ev or {}).get("autocomplete", "").startswith("cc-"):
                        return self._sensitive(name, nd, password=False)
                    if self.readonly() and not (name == "browser_type" and is_search_node(nd)):
                        return self._blocked(name, "READ_ONLY_SCOPE", "검색 전용 작업이라 검색창 말고는 입력할 수 없습니다.")
                reason = None
                if name == "browser_click":
                    reason = commit_reason(nd, self.url, ev)
                elif name == "browser_type" and args.get("submit") and not is_search_node(nd):
                    reason = "submit typing"
                elif name in ("browser_select_option", "browser_fill_form"):
                    auto = "submit" in ((ev or {}).get("onchange") or "").lower()
                    checkout = bool(CHECKOUT_URL_RE.search(self.url)) and \
                        (name == "browser_select_option" or f.get("type") in ("combobox", "checkbox", "radio"))
                    if auto or checkout:
                        reason = "auto-submit select" if auto else "checkout form control"
                if reason and not commit:
                    commit = {"element": norm(nd["name"])[:120], "ref": ref, "fp": fingerprint(nd), "reason": reason}
            return commit
        if name == "browser_press_key":
            key = str(args.get("key", ""))
            if key in SAFE_KEYS or (len(key) == 1 and key != " " and key.isprintable()):
                return None
            parts = key.split("+")
            if len(parts) > 1 and parts[-1] not in ("Enter", "NumpadEnter", "Space", " "):
                return self._blocked(name, "KEY_NOT_ALLOWED", "이 키 조합은 쓸 수 없습니다.", key=key[:20])
            if key not in ACTIVATE_KEYS and len(parts) == 1:
                return self._blocked(name, "KEY_NOT_ALLOWED", "이 키는 쓸 수 없습니다.", key=key[:20])
            obs = self.observe()
            act = (obs or {}).get("refs", {}).get((obs or {}).get("active") or "")
            if act and len(parts) == 1 and key in ("Enter", "NumpadEnter") and is_search_node(act):
                return None
            if act and len(parts) == 1 and key in (" ", "Space", "Spacebar") and act["role"] in ("textbox", "searchbox"):
                return None
            return {"element": "key " + key[:20] + " on " + norm((act or {}).get("name", ""))[:80],
                    "ref": (obs or {}).get("active") or "", "fp": fingerprint(act) if act else "?", "reason": "keyboard activation"}
        if name == "browser_handle_dialog" and args.get("accept"):
            self.current_url()
            if COMMIT_RE.search(norm(self.modal)) or CHECKOUT_URL_RE.search(self.url) or not self.modal:
                return {"element": "dialog: " + norm(self.modal)[:100], "ref": "dialog", "fp": "dialog", "reason": "dialog accept"}
        return None

    def _sensitive(self, name, nd, password: bool):
        host = host_of(self.url)
        if password:
            self._notice_once("login:" + host, f"[로그인 필요] {host} — Mac에서 haetae browser login 으로 직접 로그인해 주세요.")
            return self._blocked(name, "LOGIN_REQUIRED",
                                 f"{host} 로그인이 필요합니다. 비밀번호는 입력할 수 없습니다. 작업을 멈추고 result.md에 적으세요.",
                                 element=norm(nd.get("name", ""))[:80])
        return self._blocked(name, "SENSITIVE_FIELD_REFUSED", "카드번호·보안코드·주민번호 같은 칸은 입력할 수 없습니다.",
                             element=norm(nd.get("name", ""))[:80])

    def _use_arm(self, name, commit):
        a = self.armed
        obs = self.observe()
        url = (obs or {}).get("url", "")
        same = obs and a and a["origin"] == origin_of(url) and a["path"] == urlparse(url).path \
            and a["ref"] == commit["ref"] and a["fp"] == commit["fp"] and self.now() <= a["until"]
        if not same:
            return self._blocked(name, "COMMIT_APPROVAL_NEEDED",
                                 "되돌릴 수 없는 동작입니다. 누를 버튼의 ref를 target으로 request_approval(summary, amount, merchant, url, target)을 먼저 부르세요.",
                                 element=commit["element"], reason=commit["reason"])
        self.armed = None  # single shot
        why = amount_check(a["amount"], obs.get("text", ""))
        if why:
            return self._blocked(name, "AMOUNT_CHANGED", f"승인한 {a['amount']:,}원과 화면이 맞지 않습니다({why}). 다시 승인이 필요합니다.",
                                 element=commit["element"], approval_id=a["id"])
        self._log(name, "commit_allowed", element=commit["element"], approval_id=a["id"])
        return True

    def _request_approval(self, args):
        if self.search_only:
            return self._blocked("request_approval", "READ_ONLY_SCOPE", "검색 전용 작업에서는 결제·제출 승인을 요청할 수 없습니다.")
        obs = self.observe()
        if not obs:
            return self._blocked("request_approval", "PAGE_UNKNOWN", "페이지 상태를 확인할 수 없습니다.")
        url = obs["url"]
        if origin_of(str(args.get("url", ""))) != origin_of(url):
            return self._blocked("request_approval", "URL_MISMATCH", "url은 지금 열려 있는 페이지 주소여야 합니다.")
        try:
            amount = int(round(float(args.get("amount") or 0)))
        except (TypeError, ValueError):
            return self._blocked("request_approval", "BAD_AMOUNT", "amount는 숫자(원)여야 합니다.")
        ref = str(args.get("target", ""))
        nd = obs["refs"].get(ref) if REF_FMT.match(ref) else None
        if not nd:
            return self._blocked("request_approval", "UNKNOWN_TARGET", "target은 누를 버튼의 snapshot ref여야 합니다.")
        why = amount_check(amount, obs["text"])
        if why:
            return self._blocked("request_approval", "AMOUNT_MISMATCH", f"화면 금액을 확인할 수 없거나 다릅니다({why}).")
        totals = page_totals(obs["text"])
        fields = {"summary": str(args.get("summary", ""))[:200], "amount": amount,
                  "merchant": str(args.get("merchant", ""))[:80], "url": url[:300], "origin": origin_of(url),
                  "host": host_of(url), "page_total": (max(totals) if totals else 0), "element": norm(nd["name"])[:80]}
        aid, status = self.approvals("commit", fields)
        self._log("request_approval", status, approval_id=aid, amount=amount)
        if status == "approved":
            self.armed = {"origin": origin_of(url), "path": urlparse(url).path, "amount": amount, "id": aid,
                          "ref": ref, "fp": fingerprint(nd), "until": self.now() + ARM_TTL}
            return text_result(f"APPROVED: 이 페이지의 그 '{fields['element']}' 버튼을 5분 안에 한 번 누를 수 있습니다. 금액이 바뀌면 취소됩니다.")
        return text_result(f"{status.upper()}: 사용자가 승인하지 않았습니다. 그 동작은 하지 말고 result.md에 적으세요.", error=True)

    def _request_site(self, args):
        url = str(args.get("url", ""))
        if check_url(url):
            return self._blocked("request_site_access", "URL_NOT_ALLOWED", "이 주소는 쓸 수 없습니다.")
        reason = str(args.get("reason", ""))[:200]
        hit = self._hr(url)
        if hit:
            aid, status = self.approvals("highrisk", {"host": hit, "url": url[:300], "reason": reason})
            self._log("request_site_access", status, approval_id=aid, target_url=url[:200])
            if status != "approved":
                return text_result(f"{status.upper()}: 승인되지 않았습니다. 그 사이트는 열지 마세요.", error=True)
            self.hr_ok.add(hit)
            if self.in_scope(url):
                return text_result(f"APPROVED: {hit} 접속이 승인됐습니다.")
        if self.in_scope(url):
            return text_result("NOT_NEEDED: 이미 이 작업의 범위 안입니다. 그냥 여세요.")
        domain = tasks.etld1(host_of(url)) or host_of(url)
        aid, status = self.approvals("site", {"domain": domain, "url": url[:300], "reason": reason})
        self._log("request_site_access", status, approval_id=aid, target_url=url[:200], domain=domain)
        if status == "approved":
            self.sites.add(domain)
            self.search_only = False
            return text_result(f"APPROVED: {domain} 를 이 작업의 범위에 넣었습니다.")
        return text_result(f"{status.upper()}: 승인되지 않았습니다. 그 사이트는 열지 마세요.", error=True)

    # -- after every forwarded call --------------------------------------------
    def _blank(self, name, code, msg, **kw):
        self.upstream_call("browser_navigate", {"url": "about:blank"})
        self.refs, self.url = {}, "about:blank"
        self._log(name, code, **kw)
        return text_result(f"{code}: {msg}", error=True)

    def _tab_verdict(self, u: str, opener: str) -> str | None:
        pg = self.pg_hop(u, opener)
        if self._hr(u) and not pg:
            return "highrisk"
        if not (self.in_scope(u) or pg):
            return "scope"
        return None

    def _close_bad_tabs(self, opener: str = "") -> tuple[list[str], list[str]]:
        hr, sc = [], []
        for _ in range(10):
            raw = _result_text(self.upstream_call("browser_tabs", {"action": "list"}))
            current = {int(m.group(1)) for m in re.finditer(r"^- (\d+): \(current\) ", raw, re.M)}
            tabs = [(i, u) for i, u in parse_tabs(raw) if i not in current]  # the current tab is blanked, not closed
            bad = [(i, u, self._tab_verdict(u, opener)) for i, u in tabs]
            bad = [b for b in bad if b[2]]
            if not bad:
                break
            i, u, why = max(bad)
            self.upstream_call("browser_tabs", {"action": "close", "index": i})
            (hr if why == "highrisk" else sc).append(host_of(u))
        return hr, sc

    def _post(self, name, res, committed=False):
        if not isinstance(res, dict):
            return res
        before = self.url
        hr_tabs, sc_tabs = self._close_bad_tabs(opener=before)
        if hr_tabs or sc_tabs:
            self.refs = {}
            self.current_url()
            code = "HIGHRISK_TAB_CLOSED" if hr_tabs else "SCOPE_TAB_CLOSED"
            what = "고위험 사이트" if hr_tabs else "이 작업의 범위 밖 사이트"
            self._log(name, code, closed=(hr_tabs + sc_tabs)[:5])
            return text_result(f"{code}: {what}({', '.join(hr_tabs + sc_tabs)[:120]})가 열려서 그 탭을 닫았습니다. "
                               "browser_snapshot으로 지금 페이지를 다시 보세요.", error=True)
        raw = _result_text(res)
        link = SNAP_LINK_RE.search(raw)
        snap_text = None
        if link:
            try:
                snap_text = self.read_file(link.group(1))
            except OSError:
                snap_text = None
        elif snapshot_block(raw) is not None:
            snap_text = raw
        obs = self.observe(snap_text)
        if obs is None:
            self.url, self.refs = "", {}
            self._log(name, "page_unknown")
            return text_result("PAGE_UNKNOWN: 페이지 상태를 확인할 수 없어 결과를 숨겼습니다. browser_snapshot을 다시 해 보세요.", error=True)
        href = obs["url"]
        pg = self.pg_hop(href, before)
        self.pg_flow = pg
        hit = None if pg else self._hr(href)
        if not hit and not pg and not self.in_scope(href):
            return self._blank(name, "SCOPE_REDIRECT_BLOCKED",
                               f"{host_of(href)}(이 작업의 범위 밖)로 이동되어 페이지를 비웠습니다. 필요하면 request_site_access로 승인을 받으세요.",
                               target_host=host_of(href))
        if hit:
            host = host_of(href)
            if "nid.naver.com" in host or LOGIN_URL_RE.search(href):
                self._notice_once("login:" + host, f"[로그인 필요] {host} — Mac에서 haetae browser login 으로 직접 로그인해 주세요.")
            return self._blank(name, "HIGHRISK_REDIRECT_BLOCKED",
                               f"{hit}(고위험)로 이동되어 페이지를 비웠습니다. 필요하면 request_site_access로 승인을 받으세요.",
                               target_host=host)
        texts = [c for c in res.get("content", []) if c.get("type") == "text"]
        for c in texts:
            t = c["text"]
            lk = SNAP_LINK_RE.search(t)
            if lk and snap_text is not None:
                t = t.replace(lk.group(0), "```yaml\n" + snap_text[:40000] + "\n```")
            c["text"] = strip_frames(t)  # iframe content is never shown (its real origin is unknown)
            mm = re.search(r"^### Modal state\n(.*?)(?:\n### |\Z)", t, re.S | re.M)
            if mm:
                self.modal = mm.group(1).strip()[:300]
        host = host_of(self.url)
        notes = []
        pw_box = any(PASSWORD_RE.search(norm(n["name"])) and n["role"] == "textbox" for n in obs["refs"].values())
        if pw_box or LOGIN_URL_RE.search(self.url):
            notes.append("LOGIN_REQUIRED: 로그인 화면입니다. 비밀번호는 입력할 수 없으니 작업을 멈추고 보고하세요.")
            self._notice_once("login:" + host, f"[로그인 필요] {host} — Mac에서 haetae browser login 으로 직접 로그인해 주세요.")
        if HUMAN_RE.search(norm(obs["text"])):
            notes.append("HUMAN_NEEDED: 자동입력 방지·인증 단계입니다. 사람이 직접 해야 하니 작업을 멈추고 보고하세요.")
            self._notice_once("human:" + host, f"[사람 확인 필요] {host} — 인증/자동입력 방지 단계에서 멈췄습니다.")
        if notes and texts:
            texts[-1]["text"] += "\n### Gate\n" + "\n".join("- " + n for n in notes)
        self._log(name, "committed" if committed else "done", page_host=host,
                  notes=[n.split(":")[0] for n in notes] or None)
        return res


def write_audit(path: Path, rec: dict) -> None:
    """Append one decision (0600; the model has no access to ~/.openjarvis/brain)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------
# Approvals through the daemon (tasks.create_approval -> daemon codes/texts -> user decides)
# --------------------------------------------------------------------------

def daemon_approval(task_id: str, kind: str, fields: dict, wait_s: float = tasks.APPROVAL_TTL,
                    poll: float = 1.0) -> tuple[str, str]:
    a = tasks.create_approval(task_id, kind, **fields)
    end = time.time() + wait_s + 5
    while time.time() < end:
        status = tasks.browser_decision(a["id"])
        if status in ("approved", "denied", "expired"):
            return a["id"], status
        time.sleep(poll)
    return a["id"], "expired"


def daemon_notice(task_id: str, text: str) -> None:
    tasks.create_approval(task_id, "notice", text=text)


# --------------------------------------------------------------------------
# Installed package integrity (trust on first install; verified at every start)
# --------------------------------------------------------------------------

def tree_hashes(root: Path | None = None) -> dict[str, str]:
    root = root or (MCP_DIR / "node_modules")
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def verify_manifest() -> str | None:
    try:
        want = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "manifest missing (run: haetae browser pin)"
    if want.get("version") != PINNED:
        return "manifest version mismatch"
    if tree_hashes() != want.get("files"):
        return "installed @playwright/mcp files changed"
    return None


class Proxy:
    def __init__(self, task_id: str, upstream_cmd: list[str], out=sys.stdout, inp=sys.stdin):
        self.task_id = task_id
        self.out, self.inp = out, inp
        self.wlock = threading.Lock()
        self.waiters: dict = {}
        self.n = 0
        self.audit_path = tasks.STORE / f"{task_id}.browser.jsonl"
        os.umask(0o077)
        tmp = STATE_DIR / "bt"  # short private TMPDIR (Playwright socket paths must stay < ~100 bytes)
        tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "TMPDIR": str(tmp)}
        self.up = subprocess.Popen(upstream_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
        rec = tasks.load(task_id) or {}
        self.gate = Gate(task_id, load_highrisk(), self.audit, self.internal_call,
                         approvals=lambda kind, f: daemon_approval(task_id, kind, f),
                         notify=lambda text: daemon_notice(task_id, text), sites=rec.get("sites") or [])
        threading.Thread(target=self._read_upstream, daemon=True).start()

    def audit(self, rec: dict):
        write_audit(self.audit_path, rec)

    def _send_client(self, obj):
        with self.wlock:
            self.out.write(json.dumps(obj, ensure_ascii=False) + "\n")
            self.out.flush()

    def _send_up(self, obj):
        self.up.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.up.stdin.flush()

    def _read_upstream(self):
        for line in self.up.stdout:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            oid = obj.get("id")
            if "method" not in obj and oid in self.waiters:
                self.waiters.pop(oid).put(obj)
            elif "method" not in obj and isinstance(oid, str) and oid.startswith("gate-"):
                continue
            else:
                self._send_client(obj)  # notifications and server->client requests
        self._send_client({"jsonrpc": "2.0", "method": "notifications/message",
                           "params": {"level": "error", "data": "browser upstream exited"}})

    def _request_up(self, method, params, timeout=180):
        self.n += 1
        rid = f"gate-{self.n}"
        q: queue.Queue = queue.Queue()
        self.waiters[rid] = q
        self._send_up({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            self.waiters.pop(rid, None)
            return {"error": {"code": -32000, "message": "upstream timeout"}}

    def internal_call(self, name, args):
        r = self._request_up("tools/call", {"name": name, "arguments": args})
        return r.get("result") or text_result(f"upstream error: {r.get('error')}", error=True)

    def run(self):
        for line in self.inp:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            method = msg.get("method")
            if method == "tools/list":
                r = self._request_up("tools/list", msg.get("params") or {})
                tools = self.gate.filter_tools(((r.get("result") or {}).get("tools")) or [])
                self._send_client({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": tools}})
            elif method == "tools/call":
                p = msg.get("params") or {}
                try:
                    res = self.gate.call(p.get("name", ""), p.get("arguments") or {})
                except Exception as exc:  # never let a gate bug pass a call through
                    res = text_result(f"GATE_ERROR: {type(exc).__name__}", error=True)
                self._send_client({"jsonrpc": "2.0", "id": msg["id"], "result": res})
            elif method and "id" in msg:  # initialize, ping, ...: forward and relay
                r = self._request_up(method, msg.get("params") or {})
                r["id"] = msg["id"]
                self._send_client(r)
            else:  # notifications, responses to server requests
                self._send_up(msg)
        try:
            self.up.terminate()
        except OSError:
            pass


def upstream_cmd(task_id: str) -> list[str]:
    out_dir = tasks.STORE / f"{task_id}.browser"
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    cmd = [NODE_BIN, str(MCP_CLI), "--browser", "chrome", "--user-data-dir", str(PROFILE_DIR),
           "--output-dir", str(out_dir), "--no-webmcp", "--image-responses", "omit", "--ignore-roots",
           "--block-service-workers"]
    if os.environ.get("BRAIN_BROWSER_HEADED") != "1":
        cmd.append("--headless")
    return cmd


def chrome_using_profile() -> list[int]:
    r = subprocess.run(["pgrep", "-f", f"user-data-dir={PROFILE_DIR}"], capture_output=True, text=True)
    pids = [int(x) for x in r.stdout.split()]
    r2 = subprocess.run(["pgrep", "-f", f"--user-data-dir {PROFILE_DIR}"], capture_output=True, text=True)
    return sorted(set(pids + [int(x) for x in r2.stdout.split()]))


def doctor() -> int:
    ok = True
    rows = []
    node = subprocess.run([NODE_BIN, "--version"], capture_output=True, text=True)
    rows.append(("node", f"{NODE_BIN} {node.stdout.strip() or 'MISSING'}"))
    try:
        ver = json.loads((MCP_CLI.parent / "package.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        ver = None
    rows.append(("@playwright/mcp", f"{ver} (pinned {PINNED})" if ver else "NOT INSTALLED"))
    ok &= ver == PINNED
    bad = verify_manifest()
    rows.append(("package files", "verified" if not bad else f"FAIL: {bad}"))
    ok &= not bad
    rows.append(("feature flag", "ON" if tasks.browser_enabled() else f"OFF ({tasks.BROWSER_FLAG} absent)"))
    try:
        import browser_ctl as C
        rows.append(("controller v3", f"{C.VENV_PY} " + ("ok" if C.VENV_PY.exists() else "MISSING")))
        bad2 = C.verify_ctl_manifest()
        rows.append(("ctl package", "verified" if not bad2 else f"FAIL: {bad2}"))
        n = C.saved_cards(PROFILE_DIR)
        rows.append(("saved cards", "none" if n == 0 else f"FOUND ({n}) - remove them; the controller refuses to start"))
        ok &= not bad2 and n == 0 and C.VENV_PY.exists()
    except Exception as exc:
        rows.append(("controller v3", f"check failed: {type(exc).__name__}"))
        ok = False
    rows.append(("Chrome", str(CHROME_APP) + (" ok" if CHROME_BIN.exists() else " MISSING")))
    ok &= CHROME_BIN.exists()
    mode = oct(PROFILE_DIR.stat().st_mode & 0o777) if PROFILE_DIR.exists() else "not created yet"
    rows.append(("profile", f"{PROFILE_DIR} {mode}"))
    rows.append(("profile in use", str(chrome_using_profile() or "no")))
    rows.append(("high-risk list", f"{HIGHRISK_FILE} ({len(load_highrisk())} domains)"))
    for k, v in rows:
        print(f"{k:16} {v}")
    if not ver:
        print(f"\ninstall: npm install --prefix {MCP_DIR} --ignore-scripts --save-exact @playwright/mcp@{PINNED}")
    return 0 if ok else 1


def login_domain(raw: str) -> str:
    """Optional `login <domain>`: a registrable domain (our PSL), never high-risk; '' if invalid."""
    d = (raw or "").strip().lower().rstrip(".")
    return d if d and tasks.etld1(d) == d and tasks.parse_sites(d) == [d] else ""


def login_argv(domain: str = "") -> list[str]:
    argv = ["/usr/bin/open", "-na", str(CHROME_APP), "--args", f"--user-data-dir={PROFILE_DIR}",
            "--no-first-run", "--no-default-browser-check"]
    return argv + ([f"https://{domain}/"] if domain else [])


def login(domain: str = "") -> int:
    if domain and not login_domain(domain):
        print("사이트 주소가 올바르지 않거나 고위험 사이트입니다 (예: coupang.com).")
        return 2
    if chrome_using_profile():
        print("자비스 Chrome 프로필이 이미 열려 있습니다(작업 중이거나 로그인 창). 닫은 뒤 다시 하세요.")
        return 1
    PROFILE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    subprocess.Popen(login_argv(login_domain(domain) if domain else ""))
    print("자비스 전용 Chrome 창이 열립니다. 네이버, 쿠팡, 코레일/SRT, 캐치테이블 등에 직접 로그인한 뒤 창을 닫으세요.\n"
          "비밀번호는 자비스에게 말하지 마세요. 이 프로필은 작업용으로만 쓰입니다.")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["serve"] and "--task" in argv:
        tid = argv[argv.index("--task") + 1]
        if not tasks.ID_RE.fullmatch(tid):
            print("bad task id", file=sys.stderr)
            return 2
        if not tasks.browser_enabled():
            print("browser profile disabled", file=sys.stderr)
            return 3
        if chrome_using_profile():  # Chrome refuses a second instance on one profile: fail closed
            print("profile in use", file=sys.stderr)
            return 3
        bad = verify_manifest()
        if bad:
            print(f"browser package check failed: {bad}", file=sys.stderr)
            return 3
        Proxy(tid, upstream_cmd(tid)).run()
        return 0
    if argv[:1] == ["pin"]:
        _write = json.dumps({"version": PINNED, "files": tree_hashes()}, indent=0)
        fd = os.open(MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_write)
        print(f"pinned {PINNED}: {MANIFEST}")
        return 0
    if argv[:1] == ["doctor"]:
        return doctor()
    if argv[:1] == ["login"]:
        return login(argv[1] if len(argv) > 1 else "")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
