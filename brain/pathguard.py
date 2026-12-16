"""Shared path guard for 자비스 (stdlib only). Use it for EVERY "is this path inside / outside that folder" check.

Why: the Mac's APFS volume is case-insensitive and normalisation-insensitive, so "~/Desktop/HAETAE/x"
and "~/Desktop/haetae/x" are the same file. A plain string or Path comparison (startswith,
relative_to, `base in p.parents`) treats them as different. A deny-list check ("never touch the code
tree") is then bypassed by changing case or Unicode form.

    canonical(p)     absolute, ~ expanded, normalised, symlinks of the existing prefix resolved (realpath)
    key(p)           comparison key: canonical parts, each NFC + casefold
    within(p, base)  p is base or below it (both canonicalised; case/Unicode-insensitive)
    same(a, b)       same location
    rel_parts(p, base)  parts of p below base (original spelling), or None if not within

Comparisons are always case-insensitive. On a case-sensitive volume that is stricter than needed for
deny checks (good) and may treat two differently-cased folders as one for allow checks; this Mac has no
case-sensitive volume.
Pass follow_symlinks=False to canonical()/within() when the caller lstat-checks components itself
and must compare the path as written (no symlink resolution).
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path


def canonical(p, follow_symlinks: bool = True) -> Path:
    s = os.path.expanduser(os.fspath(p))
    s = os.path.abspath(s)  # also normalises "..", "//", "/."
    if follow_symlinks:
        s = os.path.realpath(s)
    return Path(s)


def _fold(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def key(p, follow_symlinks: bool = True) -> tuple[str, ...]:
    return tuple(_fold(x) for x in canonical(p, follow_symlinks).parts)


def within(p, base, follow_symlinks: bool = True) -> bool:
    kp, kb = key(p, follow_symlinks), key(base, follow_symlinks)
    return kp[:len(kb)] == kb


def same(a, b, follow_symlinks: bool = True) -> bool:
    return key(a, follow_symlinks) == key(b, follow_symlinks)


def rel_parts(p, base, follow_symlinks: bool = True) -> tuple[str, ...] | None:
    cp, cb = canonical(p, follow_symlinks), canonical(base, follow_symlinks)
    if not within(cp, cb, follow_symlinks=False):
        return None
    return cp.parts[len(cb.parts):]
