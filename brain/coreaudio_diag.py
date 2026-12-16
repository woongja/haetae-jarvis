"""Read-only CoreAudio facts for phone diagnostics (ctypes, stdlib only).

running_devices() -> {device name: running-somewhere bool}: which audio devices any process is
using right now. During a routed FaceTime call BlackHole 2ch/16ch should be running and the
Mac's own mic/speaker need not be. Also default input/output names. Never changes anything.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, byref, c_uint32, c_void_p

_CA = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
_CF = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")


class _Addr(Structure):
    _fields_ = [("sel", c_uint32), ("scope", c_uint32), ("elem", c_uint32)]


def _cc(s: str) -> int:
    return int.from_bytes(s.encode(), "big")


_CA.AudioObjectGetPropertyDataSize.argtypes = [c_uint32, POINTER(_Addr), c_uint32, c_void_p, POINTER(c_uint32)]
_CA.AudioObjectGetPropertyData.argtypes = [c_uint32, POINTER(_Addr), c_uint32, c_void_p, POINTER(c_uint32), c_void_p]
_CF.CFStringGetCString.argtypes = [c_void_p, ctypes.c_char_p, ctypes.c_long, c_uint32]
_CF.CFRelease.argtypes = [c_void_p]
SYSTEM = 1
GLOBAL = _cc("glob")


def _get(obj: int, sel: str, ctype):
    addr = _Addr(_cc(sel), GLOBAL, 0)
    val = ctype()
    size = c_uint32(ctypes.sizeof(val))
    if _CA.AudioObjectGetPropertyData(obj, byref(addr), 0, None, byref(size), byref(val)) != 0:
        return None
    return val.value


def _name(dev: int) -> str:
    ref = _get(dev, "lnam", c_void_p)
    if not ref:
        return ""
    buf = ctypes.create_string_buffer(512)
    ok = _CF.CFStringGetCString(ref, buf, 512, 0x08000100)
    _CF.CFRelease(ref)
    return buf.value.decode("utf-8", "replace") if ok else ""


def devices() -> list[int]:
    addr = _Addr(_cc("dev#"), GLOBAL, 0)
    size = c_uint32(0)
    if _CA.AudioObjectGetPropertyDataSize(SYSTEM, byref(addr), 0, None, byref(size)) != 0:
        return []
    n = size.value // 4
    arr = (c_uint32 * n)()
    if _CA.AudioObjectGetPropertyData(SYSTEM, byref(addr), 0, None, byref(size), arr) != 0:
        return []
    return list(arr)


def running_devices() -> dict[str, bool]:
    return {_name(d): bool(_get(d, "gone", c_uint32)) for d in devices()}


def defaults() -> dict[str, str]:
    out = {}
    for key, sel in (("input", "dIn "), ("output", "dOut")):
        d = _get(SYSTEM, sel, c_uint32)
        out[key] = _name(d) if d else ""
    return out


def summary() -> str:
    try:
        run = [n for n, r in running_devices().items() if r]
        d = defaults()
        return f"running={run} default_in={d['input']!r} default_out={d['output']!r}"
    except Exception as exc:  # diagnostics must never break a call
        return f"coreaudio n/a ({type(exc).__name__})"
