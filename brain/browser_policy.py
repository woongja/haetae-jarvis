"""Shared browser policy (pure functions): commit words, sensitive fields, URL checks, high-risk and
payment lists, aria-snapshot model, amounts. Used by brain/browser_ctl.py (v3 controller)."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlparse

import tasks

ROOT = Path(__file__).resolve().parents[1]
HIGHRISK_FILE = ROOT / "brain" / "config" / "browser_highrisk.txt"
PG_FILE = ROOT / "brain" / "config" / "browser_pg.txt"
ASSETS_FILE = ROOT / "brain" / "config" / "browser_assets.txt"
SEARCH_PATHS = {"www.google.com": ("/search",)}
SEARCH_ASSETS = {"pstatic.net", "gstatic.com"}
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




# --------------------------------------------------------------------------
# Daemon-side helpers used by the controller process
# --------------------------------------------------------------------------

def write_audit(path: Path, rec: dict) -> None:
    """Append one decision / blocked request (0600; tasks cannot read ~/.openjarvis/brain)."""
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def daemon_approval(task_id: str, kind: str, fields: dict, wait_s: float | None = None, poll: float = 1.0) -> tuple[str, str]:
    import time
    wait_s = tasks.APPROVAL_TTL if wait_s is None else wait_s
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
