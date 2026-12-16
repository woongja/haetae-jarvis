"""Direct macOS Accessibility (AXUIElement) access via ctypes. Stdlib only, no pyobjc.

Why not System Events (osascript): every attribute read is an Apple event (~5-10 ms), so a
deep tree such as FaceTime's in-call controls inside the NotificationCenter window took >90 s.
Direct AX calls are sub-millisecond and every app call has a messaging timeout, and every walk
has a hard time budget, so nothing here can hang the caller.

Nodes have the same shape phone.py already uses:
  {"p": [win, child, ...], "r": role, "sr": subrole, "n": title, "d": description,
   "t": identifier, "v": value-as-text, "a": ["ActionName|", ...]}
Paths index AXWindows then AXChildren; press() resolves the same path again.
The calling process needs the Accessibility (손쉬운 사용) permission.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import subprocess
import time
from collections import deque
from ctypes import POINTER, byref, c_bool, c_char_p, c_double, c_float, c_int, c_long, c_uint32, c_void_p

_CF = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_AX = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
_UTF8 = 0x08000100

_CF.CFStringCreateWithCString.restype = c_void_p
_CF.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
_CF.CFGetTypeID.restype = c_long
_CF.CFGetTypeID.argtypes = [c_void_p]
for _f in ("CFStringGetTypeID", "CFArrayGetTypeID", "CFNumberGetTypeID", "CFBooleanGetTypeID"):
    getattr(_CF, _f).restype = c_long
_CF.CFStringGetLength.restype = c_long
_CF.CFStringGetLength.argtypes = [c_void_p]
_CF.CFStringGetMaximumSizeForEncoding.restype = c_long
_CF.CFStringGetMaximumSizeForEncoding.argtypes = [c_long, c_uint32]
_CF.CFStringGetCString.restype = c_bool
_CF.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_long, c_uint32]
_CF.CFArrayGetCount.restype = c_long
_CF.CFArrayGetCount.argtypes = [c_void_p]
_CF.CFArrayGetValueAtIndex.restype = c_void_p
_CF.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_long]
_CF.CFNumberGetValue.restype = c_bool
_CF.CFNumberGetValue.argtypes = [c_void_p, c_int, c_void_p]
_CF.CFBooleanGetValue.restype = c_bool
_CF.CFBooleanGetValue.argtypes = [c_void_p]
_CF.CFEqual.argtypes = [c_void_p, c_void_p]
_CF.CFEqual.restype = c_bool
_CF.CFRelease.argtypes = [c_void_p]
_CF.CFRetain.restype = c_void_p
_CF.CFRetain.argtypes = [c_void_p]

_AX.AXIsProcessTrusted.restype = c_bool
_AX.AXUIElementCreateApplication.restype = c_void_p
_AX.AXUIElementCreateApplication.argtypes = [c_int]
_AX.AXUIElementCopyAttributeValue.restype = c_int
_AX.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, POINTER(c_void_p)]
_AX.AXUIElementCopyActionNames.restype = c_int
_AX.AXUIElementCopyActionNames.argtypes = [c_void_p, POINTER(c_void_p)]
_AX.AXUIElementPerformAction.restype = c_int
_AX.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
_AX.AXUIElementSetMessagingTimeout.restype = c_int
_AX.AXUIElementSetMessagingTimeout.argtypes = [c_void_p, c_float]
_AX.AXUIElementSetAttributeValue.restype = c_int
_AX.AXUIElementSetAttributeValue.argtypes = [c_void_p, c_void_p, c_void_p]
_AX.AXUIElementIsAttributeSettable.restype = c_int
_AX.AXUIElementIsAttributeSettable.argtypes = [c_void_p, c_void_p, POINTER(c_bool)]

_T_STR = _CF.CFStringGetTypeID()
_T_ARR = _CF.CFArrayGetTypeID()
_T_NUM = _CF.CFNumberGetTypeID()
_T_BOOL = _CF.CFBooleanGetTypeID()

_strs: dict[str, int] = {}


def _cfstr(s: str) -> int:
    v = _strs.get(s)
    if v is None:
        v = _strs[s] = _CF.CFStringCreateWithCString(None, s.encode(), _UTF8)  # kept for the process
    return v


def _pystr(ref) -> str:
    n = _CF.CFStringGetLength(ref)
    size = _CF.CFStringGetMaximumSizeForEncoding(n, _UTF8) + 1
    buf = ctypes.create_string_buffer(size)
    return buf.value.decode("utf-8", "replace") if _CF.CFStringGetCString(ref, buf, size, _UTF8) else ""


def _text(ref) -> str:
    if not ref:
        return ""
    t = _CF.CFGetTypeID(ref)
    if t == _T_STR:
        return _pystr(ref)
    if t == _T_NUM:
        d = c_double()
        if _CF.CFNumberGetValue(ref, 13, byref(d)):  # kCFNumberDoubleType
            return str(int(d.value)) if d.value.is_integer() else str(d.value)
    if t == _T_BOOL:
        return "1" if _CF.CFBooleanGetValue(ref) else "0"
    return ""


class AXUnavailable(RuntimeError):
    pass


def trusted() -> bool:
    return bool(_AX.AXIsProcessTrusted())


def pid_of(name: str) -> int | None:
    r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
    pids = [int(x) for x in r.stdout.split()]
    return min(pids) if pids else None


class _Owner:
    """Keeps every CF object copied during one walk; releases them together."""

    def __init__(self, strict=False):
        self.strict = strict
        self.refs: list[int] = []

    def attr(self, el, name: str):
        out = c_void_p()
        err = _AX.AXUIElementCopyAttributeValue(el, _cfstr(name), byref(out))
        if err == -25211:  # kAXErrorAPIDisabled: no Accessibility permission
            raise AXUnavailable("Accessibility not granted to this process (-25211)")
        if self.strict and (err not in (0, -25205, -25212) or (err == 0 and not out.value)):
            raise AXUnavailable("AX attribute read failed")
        if err != 0 or not out.value:
            return None
        self.refs.append(out.value)
        return out.value

    def children(self, el, name: str = "AXChildren") -> list[int]:
        arr = self.attr(el, name)
        if self.strict and arr and _CF.CFGetTypeID(arr) != _T_ARR:
            raise AXUnavailable("invalid children")
        if not arr or _CF.CFGetTypeID(arr) != _T_ARR:
            return []
        return [_CF.CFArrayGetValueAtIndex(arr, i) for i in range(_CF.CFArrayGetCount(arr))]

    def actions(self, el) -> list[str]:
        out = c_void_p()
        err = _AX.AXUIElementCopyActionNames(el, byref(out))
        if self.strict and (err or not out.value or _CF.CFGetTypeID(out.value) != _T_ARR):
            raise AXUnavailable("action list unavailable")
        if err or not out.value:
            return []
        self.refs.append(out.value)
        names = []
        for i in range(_CF.CFArrayGetCount(out.value)):
            names.append(_pystr(_CF.CFArrayGetValueAtIndex(out.value, i)))
        return names

    def release(self):
        for r in self.refs:
            _CF.CFRelease(r)
        self.refs.clear()


def _app(pid: int, timeout: float):
    app = _AX.AXUIElementCreateApplication(pid)
    if not app:
        raise AXUnavailable(f"no AX element for pid {pid}")
    _AX.AXUIElementSetMessagingTimeout(app, c_float(timeout))
    return app


DESCEND = None  # None = every role; or a set of roles whose children are walked


def snapshot(name: str, budget_s: float = 3.0, max_nodes: int = 4000, only_dialogs: bool = False,
             descend: set[str] | None = DESCEND, stop=None) -> dict:
    """Breadth-first walk of an app's windows with a hard time budget.

    only_dialogs: skip NotificationCenter's desktop-widget windows (subrole AXUnknown, not
    named Notification…/알림). stop(node) -> True ends the walk early (e.g. a found control).
    Returns {"running", "windows", "nodes", "complete", "elapsed"}."""
    pid = pid_of(name)
    if pid is None:
        return {"running": False, "windows": 0, "nodes": [], "complete": True, "elapsed": 0.0}
    return snapshot_pid(pid, budget_s, max_nodes, only_dialogs, descend, stop)


def snapshot_pid(pid: int, budget_s: float = 3.0, max_nodes: int = 4000, only_dialogs: bool = False,
                 descend: set[str] | None = DESCEND, stop=None) -> dict:
    """snapshot() for a pid the caller already resolved (app_ctl resolves by bundle id, not by name)."""
    t0 = time.monotonic()
    own = _Owner()
    app = _app(pid, min(1.0, budget_s))
    nodes: list[dict] = []
    wins: list = []
    complete = True
    try:
        wins = own.children(app, "AXWindows")
        q: deque = deque()
        for i, w in enumerate(wins):
            q.append((w, [i], "", "", ""))
        while q:
            if time.monotonic() - t0 > budget_s or len(nodes) >= max_nodes:
                complete = False
                break
            el, path, pc, rw, wt = q.popleft()
            role = _text(own.attr(el, "AXRole"))
            sub = _text(own.attr(el, "AXSubrole"))
            title = _text(own.attr(el, "AXTitle"))
            if len(path) == 1 and only_dialogs and sub == "AXUnknown" \
                    and "Notification" not in title and "알림" not in title:
                continue
            if len(path) == 1:
                wt = title
            desc, ident, val = (_text(own.attr(el, "AXDescription")), _text(own.attr(el, "AXIdentifier")),
                                _text(own.attr(el, "AXValue")))
            node = {"p": path, "r": role, "sr": sub, "n": title, "d": desc, "t": ident, "v": val,
                    "a": [a.split("\n")[0] + "|" for a in own.actions(el)
                          if a not in ("AXShowMenu", "AXScrollToVisible")],
                    # A2 fingerprint context: parent identity, nearest row/cell ancestor, window title
                    "pc": pc, "rw": rw, "w": wt}
            nodes.append(node)
            if stop and stop(node):
                complete = False
                break
            if descend is None or role in descend or len(path) == 1:
                my = _ident_of(role, title, desc, ident)
                row = _row_ctx(rw, role, title, desc, ident)
                for j, c in enumerate(own.children(el)):
                    q.append((c, path + [j], my, row, wt))
    finally:
        own.release()
        _CF.CFRelease(app)
    return {"running": True, "windows": len(wins), "nodes": nodes,
            "complete": complete, "elapsed": round(time.monotonic() - t0, 3)}


def press(name: str, path: list[int], action: str = "") -> bool:
    """Resolve `path` again and perform `action` (a custom action label such as '수락', matched
    against 'Name:<label>' action names) or AXPress when action is ''. Never falls back to
    AXPress when a named action is missing."""
    pid = pid_of(name)
    if pid is None:
        raise AXUnavailable(f"{name} not running")
    own = _Owner()
    app = _app(pid, 1.0)
    try:
        kids = own.children(app, "AXWindows")
        el = None
        for depth, idx in enumerate(path):
            if idx >= len(kids):
                return False
            el = kids[idx]
            if depth + 1 < len(path):
                kids = own.children(el)
        if el is None:
            return False
        names = own.actions(el)
        if action:
            want = next((a for a in names if a.split("\n")[0] in (f"Name:{action}", action)), None)
        else:
            want = "AXPress" if "AXPress" in names else None
        if not want:
            return False
        return _AX.AXUIElementPerformAction(el, _cfstr(want)) == 0
    finally:
        own.release()
        _CF.CFRelease(app)


def _ident_of(*parts: str) -> str:
    return json.dumps(parts, ensure_ascii=False)


def _row_ctx(parent, role, title, desc, ident):
    # Cell position and selection flags are not record identities.
    if role not in ("AXRow", "AXListItem", "AXMenuItem"):
        return parent
    if parent == "?" or not any(x.strip() for x in (title, desc, ident)):
        return "?"
    return hashlib.sha256(_ident_of(parent, role, title, desc, ident).encode()).hexdigest()


def _strict_text(ref):
    if not ref:
        return ""
    text = _text(ref)
    if _CF.CFGetTypeID(ref) == _T_STR:
        if len(text.encode("utf-16-le")) != 2 * _CF.CFStringGetLength(ref):
            raise AXUnavailable("incomplete string")
    elif not text:
        raise AXUnavailable("unknown value type")
    return text


class FocusedTree:
    """Retain AX objects across snapshots. CFEqual compares AX identity, unlike title or index."""
    def __init__(self, pid):
        self.own = _Owner(strict=True)
        self.app = _app(pid, 0.5)
        self.own.refs.append(self.app)
        self.window = self.own.attr(self.app, "AXFocusedWindow")
        self.elements = {}

    def __del__(self):
        if hasattr(self, "own"):
            self.own.release()

    def focused(self):
        current = self.own.attr(self.app, "AXFocusedWindow")
        return bool(current and self.window and _CF.CFEqual(current, self.window))

    def same(self, other):
        return (self.elements.keys() == other.elements.keys()
                and all(_CF.CFEqual(el, other.elements[p]) for p, el in self.elements.items()))

    def target(self, path):
        el = self.elements[tuple(path)]
        win = self.own.attr(el, "AXWindow")
        if not win or not _CF.CFEqual(win, self.window) or not self.focused():
            raise AXUnavailable("target outside focused window")
        return el


def focused_snapshot(pid, budget_s=3.0, max_nodes=1500):
    """Strict A2 walk, including unrendered nodes. Keep the ordinary phone walker separate."""
    end = time.monotonic() + budget_s
    tree = FocusedTree(pid)
    own = tree.own
    wins = own.children(tree.app, "AXWindows")
    matches = [i for i, w in enumerate(wins) if tree.window and _CF.CFEqual(tree.window, w)]
    if len(matches) != 1:
        raise AXUnavailable("unknown focused window")
    queue = deque([(tree.window, [matches[0]], "", "")])
    nodes = []
    title = ""
    while queue and time.monotonic() < end and len(nodes) < max_nodes:
        el, path, pc, row = queue.popleft()
        tree.elements[tuple(path)] = el
        def read(key):
            return _strict_text(own.attr(el, "AX" + key))
        role, sub, name, desc, ident = map(read, ("Role", "Subrole", "Title", "Description", "Identifier"))
        if not role:
            raise AXUnavailable("role missing")
        if len(path) == 1:
            title = name
        secure = "SecureTextField" in role + sub
        value = None if secure else own.attr(el, "AXValue")
        node = dict(p=path, r=role, sr=sub, n=name, d=desc, t=ident, pc=pc, rw=row, w=title,
                    v=_strict_text(value), readable=bool(value and _CF.CFGetTypeID(value) == _T_STR),
                    url=bool(own.attr(el, "AXURL")), selected=read("Selected"), focused=read("Focused"),
                    enabled=read("Enabled"), expanded=read("Expanded"), mark=read("MenuItemMarkChar"),
                    selection="" if secure else read("SelectedText"),
                    a=[a + "|" for a in own.actions(el)])
        nodes.append(node)
        for i, child in enumerate(own.children(el)):
            queue.append((child, path + [i], _ident_of(role, name, desc, ident),
                          _row_ctx(row, role, name, desc, ident)))
    return dict(nodes=nodes, windows=len(wins), tree=tree,
                complete=not queue and time.monotonic() <= end and tree.focused())


def value_matches(want: str, got: str) -> bool:
    import unicodedata
    def normal(s):
        return unicodedata.normalize("NFC", s.replace("\r\n", "\n").replace("\r", "\n"))
    return isinstance(got, str) and normal(want) == normal(got)


class _SetValueFailed(Exception):
    """Only a successful setter may exit the write boundary normally."""


def mutate(tree, path, text, boundary):
    """One retained element, one native write. No key posting, menu opening or cleanup presses."""
    el = tree.target(path)
    if text is None:
        if "AXPress" not in tree.own.actions(el):
            return "no_action"
        action = _cfstr("AXPress")
        with boundary():
            return "ok" if _AX.AXUIElementPerformAction(el, action) == 0 else "failed"
    attr = _cfstr("AXValue")
    settable = c_bool(False)
    if _AX.AXUIElementIsAttributeSettable(el, attr, byref(settable)) or not settable.value:
        return "not_settable"
    cf = _CF.CFStringCreateWithCString(None, text.encode(), _UTF8)
    if not cf:
        return "failed"
    try:
        with boundary():
            if _AX.AXUIElementSetAttributeValue(el, attr, cf):
                raise _SetValueFailed
    except _SetValueFailed:
        return "failed"
    finally:
        _CF.CFRelease(cf)
    got = tree.own.attr(el, "AXValue")
    if not got or _CF.CFGetTypeID(got) != _T_STR:
        return "mismatch"
    return "ok" if value_matches(text, _strict_text(got)) else "mismatch"


def _menu(own: "_Owner", app, titles) -> list:
    bar = own.attr(app, "AXMenuBar")
    if not bar:
        return []
    for it in own.children(bar):
        if _text(own.attr(it, "AXTitle")) in titles:
            menus = own.children(it)
            return own.children(menus[0]) if menus else []
    return []


def menu_items(name: str, titles) -> list[dict] | None:
    """Items of a menu-bar menu (e.g. FaceTime 비디오) without opening it:
    [{"i", "name", "enabled", "mark"}]. None if the app is not running or has no such menu."""
    pid = pid_of(name)
    if pid is None:
        return None
    own = _Owner()
    app = _app(pid, 1.0)
    try:
        kids = _menu(own, app, titles)
        if not kids:
            return None
        return [{"i": i, "name": _text(own.attr(k, "AXTitle")),
                 "enabled": _text(own.attr(k, "AXEnabled")) == "1",
                 "mark": _text(own.attr(k, "AXMenuItemMarkChar"))} for i, k in enumerate(kids)]
    finally:
        own.release()
        _CF.CFRelease(app)


def menu_press(name: str, titles, index: int, expect: str) -> bool:
    """AXPress the item at `index` only if its title is still `expect` (menu may have changed)."""
    pid = pid_of(name)
    if pid is None:
        return False
    own = _Owner()
    app = _app(pid, 1.0)
    try:
        kids = _menu(own, app, titles)
        if index >= len(kids) or _text(own.attr(kids[index], "AXTitle")) != expect:
            return False
        return _AX.AXUIElementPerformAction(kids[index], _cfstr("AXPress")) == 0
    finally:
        own.release()
        _CF.CFRelease(app)
