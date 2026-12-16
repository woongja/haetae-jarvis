#!/usr/bin/env python3
"""자비스 Mac files & system actions: fixed, daemon-executed, risk-tiered. Stdlib only.

The brain has no shell. It may end an answer with up to 3 tags; the daemon strips them and calls handle():

  files (only inside the enabled roots, see ROOT_KEYS; symlinks never followed or moved):
    <macfile op="list"   path="~/Downloads"/>
    <macfile op="mkdir"  path="~/Downloads/새 폴더"/>
    <macfile op="move"   path="~/Downloads/a.pdf" to="~/Documents/논문"/>      (several: path="a|b|c")
    <macfile op="rename" path="~/Downloads/a.pdf" name="논문 초안.pdf"/>
    <macfile op="zip"    path="~/Downloads/사진"/>        -> 사진.zip next to it
    <macfile op="unzip"  path="~/Downloads/a.zip"/>       -> new folder next to it (zip-slip/size checked)
    <macfile op="tidy"   path="~/Downloads" by="type|date"/>   sort top-level files into folders
    <macfile op="trash"  path="~/Downloads/a.pdf"/>       -> ~/.Trash only, never deleted
  system (no TCC: Standard Additions `set volume`, pmset, ipconfig, networksetup; no System Events/AX):
    <macsys op="status"/>                 battery, disk, Wi-Fi on/connected
    <macsys op="volume" level="30"/>      or step="+10" / "-10"
    <macsys op="mute" on="1"/>
    <macsys op="lock"/>                   display sleep now (locks if a password is required after sleep)
    <macsys op="open_app" name="Notes"/>  same allowlist as <mac action="open_app"> (brain/config/mac_apps.txt)
  Not available, would need a macOS permission or has no public API: quit_app (Apple Events ->
  Automation prompt; unsaved documents cannot be checked without it), brightness, do_not_disturb,
  Wi-Fi network name (Location). Those ops answer a fixed "아직 못 해요" line.
  Never: shutdown/restart/logout, sudo, defaults write, rm.

Risk tiers:
  auto     list, mkdir, status, volume, mute, lock, open_app; zip/unzip when everything is inside
           ~/Downloads and touches <= 10 files
  confirm  move, rename, tidy, trash, bulk (> 10 files), anything outside ~/Downloads that changes files,
           and EVERY op in a tainted turn (the plan is spoken)
  A confirm op is not run: the daemon stores one plan (steps + file fingerprints, sha256 = plan hash)
  and says "~할까요?". On the very next user turn try_confirm() runs it only if the whole reply is a short
  yes ("응/네/그래/좋아 (해줘)") and every file still matches its fingerprint; any other reply drops the
  plan. Plans expire after 10 minutes.

The vault (brain/workspace) is list/zip only: memory files have a single writer (the daemon).
The haetae code tree under ~/Desktop is never a target. Every action is audited to
~/.openjarvis/brain/mac-actions.jsonl (0600).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import turn_control

sys.path.insert(0, str(Path(__file__).resolve().parent))
import callreq  # noqa: E402
import macactions  # noqa: E402
import ops  # noqa: E402
import pathguard  # noqa: E402  case/Unicode-insensitive containment (APFS)

HOME = Path.home()
ROOT = macactions.ROOT
VAULT = macactions.WORKSPACE
EXPORT = macactions.EXPORT_DIR
STATE_DIR = ops.STATE_DIR
PLAN_FILE = STATE_DIR / "macplan.json"
AUDIT = STATE_DIR / "mac-actions.jsonl"
TRASH = HOME / ".Trash"
ROOTS_FILE = ROOT / "brain" / "config" / "mac_file_roots.txt"
ROOT_PATHS = {"downloads": HOME / "Downloads", "desktop": HOME / "Desktop", "documents": HOME / "Documents",
              "export": EXPORT, "vault": VAULT}
DEFAULT_ROOTS = ("desktop", "export", "vault")  # downloads/documents: enable after the TCC grant (see README)
MAX_PER_TURN = 3
AUTO_MAX_FILES = 10
PLAN_TTL_S = 600
LIST_MAX = 30
UNZIP_MAX_ENTRIES = 2000
UNZIP_MAX_BYTES = 500 * 1024**2      # total extracted size
UNZIP_MAX_RATIO = 100                # per entry and in total (zip bomb)
UNZIP_DISK_MARGIN = 5 * 10**9        # free disk must exceed 2x the extracted size + 5 GB
QUARANTINE = "com.apple.quarantine"
ZIP_MAX_FILES = 5000
TIDY_FRESH_S = 600  # files changed in the last 10 min may still be downloading
OSASCRIPT = "/usr/bin/osascript"
PMSET = "/usr/bin/pmset"

FILE_OPS = ("list", "mkdir", "move", "rename", "zip", "unzip", "tidy", "trash")
SYS_OPS = ("status", "volume", "mute", "lock", "open_app")
UNAVAILABLE = ("quit_app", "brightness", "do_not_disturb", "dnd", "wifi_name", "shutdown", "restart", "logout",
               "sleep", "sudo")
TAG = re.compile(r"<(?P<kind>macfile|macsys)\b(?P<attrs>[^>]*?)/?>(?:\s*</(?:macfile|macsys)\s*>)?", re.S)
CLOSE = re.compile(r"</(macfile|macsys)\s*>")
ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')
AFFIRM = re.compile(r"^\s*(응|네|넵|예|그래|좋아|ㅇㅇ|오케이|ok|okay)\s*(해\s*줘|해\s*주세요|부탁해|부탁해요|할게)?"
                    r"\s*[.!~]*\s*$", re.I)
TYPES = {
    "문서": {"pdf", "doc", "docx", "hwp", "hwpx", "txt", "md", "rtf", "pages", "key", "numbers", "ppt", "pptx",
             "xls", "xlsx", "csv", "epub"},
    "이미지": {"png", "jpg", "jpeg", "gif", "heic", "webp", "svg", "bmp", "tiff", "psd"},
    "영상": {"mp4", "mov", "avi", "mkv", "webm", "m4v"},
    "음악": {"mp3", "wav", "m4a", "flac", "aac", "ogg"},
    "압축": {"zip", "tar", "gz", "tgz", "7z", "rar", "bz2", "xz"},
    "설치파일": {"dmg", "pkg", "mpkg", "app"},
}
PARTIAL = {"crdownload", "download", "part", "partial", "tmp"}
NOT_AVAILABLE_LINE = "그건 아직 못 해요. macOS 권한이 필요하거나 안전한 방법이 없어요."


# --------------------------------------------------------------------------
# parsing, audit
# --------------------------------------------------------------------------

def strip_tags(text: str) -> str:
    return CLOSE.sub("", TAG.sub("", text or ""))


def parse(raw: str) -> list[dict]:
    out = []
    for m in TAG.finditer(raw or ""):
        a = {k: v for k, v in ATTR.findall(m.group("attrs")) if k in ("op", "path", "to", "name", "by", "level",
                                                                      "step", "on")}
        a["kind"] = m.group("kind")
        out.append(a)
    return out[:MAX_PER_TURN]


def audit(rec: dict) -> None:
    ops._append_log(AUDIT, rec)


def _say_name(p: Path | str) -> str:
    return callreq.sanitize(Path(str(p)).name)[:40] or "?"


def _home_rel(p: Path) -> str:
    try:
        return "~/" + p.relative_to(HOME).as_posix()
    except ValueError:
        return str(p)


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

def enabled_roots() -> dict[str, Path]:
    keys = list(DEFAULT_ROOTS)
    try:
        lines = [l.split("#", 1)[0].strip() for l in ROOTS_FILE.read_text(encoding="utf-8").splitlines()]
        keys = [l for l in lines if l in ROOT_PATHS]
    except OSError:
        pass
    out = {}
    for k in keys:
        try:
            out[k] = ROOT_PATHS[k].resolve()
        except OSError:
            continue
    return out


def _within(p: Path, base: Path) -> bool:
    """Case- and Unicode-insensitive (APFS); paths compared as written (callers lstat for symlinks)."""
    return pathguard.within(p, base, follow_symlinks=False)


class Refused(Exception):
    pass


def resolve(raw: str, must_exist: bool = True, mutate: bool = True) -> tuple[Path, str]:
    """(absolute path, root key). No symlink anywhere below the root, no code tree, vault read-only."""
    if not raw or "\x00" in raw or len(raw) > 1024:
        raise Refused("경로가 비었거나 이상해요")
    p = Path(os.path.expanduser(raw.strip()))
    if not p.is_absolute():
        raise Refused("전체 경로가 필요해요")
    p = Path(os.path.normpath(p))
    roots = enabled_roots()
    hit = None
    for key, base in sorted(roots.items(), key=lambda kv: -len(str(kv[1]))):  # most specific root wins
        if _within(p, base):
            hit = (key, base)
            break
    if hit is None:
        raise Refused("허용된 폴더(다운로드·데스크탑·문서·Haetae Results·기억 저장소) 밖이에요")
    key, base = hit
    if key != "vault" and _within(p, ROOT.resolve()):
        raise Refused("자비스 코드 폴더는 건드리지 않아요")
    if key == "vault" and mutate:
        raise Refused("기억 저장소는 자비스가 직접 관리해서 옮기거나 지우지 않아요")
    if pathguard.same(p, base, follow_symlinks=False) and mutate:
        raise Refused("최상위 폴더 자체는 바꾸지 않아요")
    if key != "vault" and _within(p, VAULT.resolve()):
        raise Refused("기억 저장소는 자비스가 직접 관리해서 옮기거나 지우지 않아요")
    cur = base
    parts = pathguard.rel_parts(p, base, follow_symlinks=False) or ()
    for idx, part in enumerate(parts):  # lstat every component: a symlink anywhere is an escape
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if must_exist or idx != len(parts) - 1:
                raise Refused(f"없는 경로예요: {_say_name(cur)}")
            break
        if stat.S_ISLNK(st.st_mode):
            raise Refused("바로가기(심볼릭 링크)는 따라가지 않아요")
    return p, key


def _fingerprint(p: Path) -> list:
    st = os.lstat(p)
    return [st.st_size, st.st_mtime_ns, st.st_ino]


def _count_files(p: Path, limit: int = ZIP_MAX_FILES + 1) -> int:
    if not stat.S_ISDIR(os.lstat(p).st_mode):
        return 1
    n = 0
    for _root, dirs, files in os.walk(p, followlinks=False):
        n += len(files)
        if n >= limit:
            break
    return n


def _unique(dst: Path) -> Path:
    if not os.path.lexists(dst):
        return dst
    stem, suf = (dst.stem, dst.suffix) if not dst.is_dir() else (dst.name, "")
    for n in range(2, 1000):
        cand = dst.with_name(f"{stem} ({n}){suf}")
        if not os.path.lexists(cand):
            return cand
    raise Refused("같은 이름이 너무 많아요")


def _safe_name(name: str) -> str:
    name = (name or "").strip()
    if not name or "/" in name or "\x00" in name or name in (".", "..") or name.startswith(".") or len(name) > 200:
        raise Refused("새 이름이 이상해요")
    return name


# --------------------------------------------------------------------------
# planning (no side effects)
# --------------------------------------------------------------------------

def plan_file_op(a: dict) -> dict:
    """{"steps": [...], "files": n, "downloads_only": bool, "auto_ok": bool, "summary": str} or raises Refused."""
    op = a.get("op")
    roots = enabled_roots()
    dl = roots.get("downloads")
    steps: list[dict] = []

    def in_dl(p: Path) -> bool:
        return dl is not None and _within(p, dl)

    if op == "list":
        p, _ = resolve(a.get("path", ""), mutate=False)
        if not stat.S_ISDIR(os.lstat(p).st_mode):
            raise Refused("폴더가 아니에요")
        return {"steps": [{"kind": "list", "src": str(p)}], "files": 0, "downloads_only": True, "read": True,
                "summary": f"{_say_name(p)} 폴더 보기"}
    if op == "mkdir":
        p, _ = resolve(a.get("path", ""), must_exist=False)
        if os.path.lexists(p):
            raise Refused("이미 있어요")
        resolve(str(p.parent), mutate=False)
        steps.append({"kind": "mkdir", "dst": str(p)})
        return {"steps": steps, "files": 0, "downloads_only": True, "reversible": True,
                "summary": f"{_say_name(p)} 폴더 만들기"}
    if op in ("move", "trash", "zip"):
        srcs = [s for s in (a.get("path") or "").split("|") if s.strip()][:50]
        if not srcs:
            raise Refused("대상이 없어요")
        paths = [resolve(s)[0] for s in srcs]
        files = sum(_count_files(p) for p in paths)
        if op == "move":
            to, to_key = resolve(a.get("to", ""), must_exist=False, mutate=False)
            if to_key == "vault":
                raise Refused("기억 저장소로는 옮기지 않아요")
            to_is_dir = os.path.lexists(to) and stat.S_ISDIR(os.lstat(to).st_mode)
            if not to_is_dir and len(paths) > 1:
                raise Refused("여러 개는 폴더로만 옮길 수 있어요")
            if not to_is_dir:
                resolve(str(to.parent))
            for p in paths:
                dst = (to / p.name) if to_is_dir else to
                if _within(dst, p):
                    raise Refused("폴더를 자기 안으로 옮길 수 없어요")
                steps.append({"kind": "move", "src": str(p), "dst": str(dst), "fp": _fingerprint(p)})
            where = _say_name(to)
            names = ", ".join(_say_name(p) for p in paths[:3]) + (f" 외 {len(paths) - 3}개" if len(paths) > 3 else "")
            return {"steps": steps, "files": files, "downloads_only": all(in_dl(p) for p in paths) and in_dl(to),
                    "summary": f"{names}({files}개 파일)를 {where} 폴더로 옮기기"}
        if op == "trash":
            for p in paths:
                steps.append({"kind": "trash", "src": str(p), "fp": _fingerprint(p)})
            names = ", ".join(_say_name(p) for p in paths[:3]) + (f" 외 {len(paths) - 3}개" if len(paths) > 3 else "")
            return {"steps": steps, "files": files, "downloads_only": all(in_dl(p) for p in paths),
                    "summary": f"{names}({files}개 파일)을(를) 휴지통으로 보내기"}
        if len(paths) != 1:
            raise Refused("압축은 한 번에 하나씩 해요")
        p = paths[0]
        if files > ZIP_MAX_FILES:
            raise Refused("파일이 너무 많아요")
        dst = p.with_name(p.name + ".zip") if stat.S_ISDIR(os.lstat(p).st_mode) else p.with_suffix(".zip")
        steps.append({"kind": "zip", "src": str(p), "dst": str(dst), "fp": _fingerprint(p)})
        return {"steps": steps, "files": files, "downloads_only": in_dl(p), "reversible": True,
                "summary": f"{_say_name(p)} 압축하기 ({files}개 파일)"}
    if op == "rename":
        p, _ = resolve(a.get("path", ""))
        dst = p.with_name(_safe_name(a.get("name", "")))
        if os.path.lexists(dst):
            raise Refused("같은 이름이 이미 있어요")
        steps.append({"kind": "move", "src": str(p), "dst": str(dst), "fp": _fingerprint(p)})
        return {"steps": steps, "files": _count_files(p), "downloads_only": in_dl(p),
                "summary": f"{_say_name(p)} 이름을 {_say_name(dst)}(으)로 바꾸기"}
    if op == "unzip":
        p, _ = resolve(a.get("path", ""))
        if not stat.S_ISREG(os.lstat(p).st_mode) or p.suffix.lower() != ".zip":
            raise Refused("zip 파일만 풀 수 있어요")
        entries = check_zip(p)
        steps.append({"kind": "unzip", "src": str(p), "dst": str(p.with_suffix("")), "fp": _fingerprint(p)})
        return {"steps": steps, "files": entries, "downloads_only": in_dl(p), "reversible": True,
                "summary": f"{_say_name(p)} 풀기 ({entries}개 파일)"}
    if op == "tidy":
        base, key = resolve(a.get("path") or str(ROOT_PATHS["downloads"]), mutate=False)
        if key == "vault":
            raise Refused("기억 저장소는 정리하지 않아요")
        by = a.get("by") or "type"
        if by not in ("type", "date"):
            raise Refused("정리 기준은 종류나 날짜만 돼요")
        now = time.time()
        for child in sorted(base.iterdir(), key=lambda c: c.name):
            try:
                st = os.lstat(child)
            except OSError:
                continue
            ext = child.suffix.lower().lstrip(".")
            if (child.name.startswith(".") or not stat.S_ISREG(st.st_mode) or ext in PARTIAL
                    or now - st.st_mtime < TIDY_FRESH_S):
                continue
            if by == "type":
                folder = next((k for k, v in TYPES.items() if ext in v), "기타")
            else:
                folder = time.strftime("%Y-%m", time.localtime(st.st_mtime))
            steps.append({"kind": "move", "src": str(child), "dst": str(base / folder / child.name),
                          "fp": [st.st_size, st.st_mtime_ns, st.st_ino], "mkdir": str(base / folder)})
        if not steps:
            raise Refused("정리할 파일이 없어요")
        folders = sorted({Path(s["mkdir"]).name for s in steps})
        return {"steps": steps, "files": len(steps), "downloads_only": in_dl(base),
                "summary": f"{_say_name(base)}의 파일 {len(steps)}개를 {', '.join(folders[:5])} 폴더로 나누기"}
    raise Refused("모르는 파일 동작이에요")


def check_zip(p: Path) -> int:
    """Entry count; refuses zip-slip, absolute paths, symlinks, too many / too big."""
    try:
        with zipfile.ZipFile(p) as z:
            infos = z.infolist()
    except (zipfile.BadZipFile, OSError):
        raise Refused("zip 파일을 읽을 수 없어요")
    if len(infos) > UNZIP_MAX_ENTRIES:
        raise Refused("파일이 너무 많은 압축이에요")
    total = packed = 0
    for i in infos:
        name = i.filename
        if (name.startswith("/") or "\\" in name or ".." in Path(name).parts
                or any(ord(c) < 32 or ord(c) == 127 for c in name)):
            raise Refused("위험한 경로가 든 압축이에요")
        if stat.S_ISLNK(i.external_attr >> 16):
            raise Refused("링크가 든 압축이에요")
        if i.file_size and (i.compress_size == 0 or i.file_size / i.compress_size > UNZIP_MAX_RATIO):
            raise Refused("압축률이 비정상인 압축이에요")
        total += i.file_size
        packed += i.compress_size
    if total > UNZIP_MAX_BYTES:
        raise Refused("풀면 너무 커요 (500MB 넘음)")
    if total and (packed == 0 or total / packed > UNZIP_MAX_RATIO):
        raise Refused("압축률이 비정상인 압축이에요")
    if shutil.disk_usage(str(p.parent)).free <= 2 * total + UNZIP_DISK_MARGIN:
        raise Refused("디스크 공간이 모자라요")
    return sum(1 for i in infos if not i.is_dir())


# --------------------------------------------------------------------------
# macOS file primitives (ctypes; no TCC)
# --------------------------------------------------------------------------

def _libc():
    import ctypes
    import ctypes.util
    lib = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    return ctypes, lib


def get_xattr(path: Path, name: str) -> bytes | None:
    try:
        ctypes, lib = _libc()
        buf = ctypes.create_string_buffer(4096)
        n = lib.getxattr(os.fsencode(str(path)), name.encode(), buf, 4096, 0, 0x0001)  # XATTR_NOFOLLOW
        return buf.raw[:n] if n >= 0 else None
    except (OSError, AttributeError):
        return None


def set_xattr(path: Path, name: str, value: bytes) -> bool:
    try:
        ctypes, lib = _libc()
        return lib.setxattr(os.fsencode(str(path)), name.encode(), value, len(value), 0, 0x0001) == 0
    except (OSError, AttributeError):
        return False


def rename_excl(src: Path, dst: Path) -> None:
    """Atomic rename that never replaces an existing dst (renamex_np RENAME_EXCL)."""
    try:
        ctypes, lib = _libc()
        fn = lib.renamex_np
    except (OSError, AttributeError):
        fn = None
    if fn is not None:
        if fn(os.fsencode(str(src)), os.fsencode(str(dst)), 0x00000004) != 0:  # RENAME_EXCL
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(dst))
        return
    if os.path.lexists(dst):  # fallback (non-macOS): files via link+unlink, dirs best effort
        raise FileExistsError(str(dst))
    if stat.S_ISDIR(os.lstat(src).st_mode):
        os.rename(src, dst)
    else:
        os.link(src, dst)
        os.unlink(src)


def plan_hash(steps: list[dict]) -> str:
    return hashlib.sha256(json.dumps(steps, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# execution
# --------------------------------------------------------------------------

def _list(p: Path) -> str:
    items = []
    for c in p.iterdir():
        if c.name.startswith("."):
            continue
        try:
            st = os.lstat(c)
        except OSError:
            continue
        items.append((st.st_mtime, c.name, stat.S_ISDIR(st.st_mode)))
    items.sort(reverse=True)
    dirs = sum(1 for i in items if i[2])
    recent = ", ".join(callreq.sanitize(n)[:30] for _, n, _d in items[:5])
    return f"{_say_name(p)}: 파일 {len(items) - dirs}개, 폴더 {dirs}개." + (f" 최근: {recent}." if recent else "")


def _zip(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".part")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        if stat.S_ISDIR(os.lstat(src).st_mode):
            for root, dirs, files in os.walk(src, followlinks=False):
                for f in files:
                    fp = Path(root) / f
                    if stat.S_ISREG(os.lstat(fp).st_mode):  # links and specials skipped
                        z.write(fp, Path(src.name) / fp.relative_to(src))
        else:
            z.write(src, src.name)
    os.replace(tmp, dst)


def _quarantine_value(src: Path) -> bytes | None:
    q = get_xattr(src, QUARANTINE)
    if q:
        return q
    dl = enabled_roots().get("downloads") or ROOT_PATHS["downloads"]
    if _within(src, dl):  # downloaded archive without the flag: mark the contents anyway
        return f"0081;{int(time.time()):08x};haetae;".encode()
    return None


def _unzip(src: Path, dst: Path) -> None:
    check_zip(src)
    os.mkdir(dst, 0o755)
    try:
        _extract(src, dst)
    except BaseException:
        # partial output goes to the Trash (never rm): the folder was created by us a moment ago
        try:
            TRASH.mkdir(exist_ok=True)
            rename_excl(dst, _unique(TRASH / (dst.name + " (풀기 실패)")))
        except OSError:
            pass
        raise


def _extract(src: Path, dst: Path) -> None:
    qval = _quarantine_value(src)
    base = dst.resolve()
    written = 0
    made = [dst]
    with zipfile.ZipFile(src) as z:
        for i in z.infolist():
            target = (dst / i.filename).resolve()
            if not pathguard.within(target, base, follow_symlinks=False):
                raise Refused("위험한 경로가 든 압축이에요")
            if i.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                made.append(target)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            made.append(target.parent)
            n = 0
            with z.open(i) as fin, open(target, "xb") as fout:  # headers can lie: count real bytes
                while True:
                    chunk = fin.read(1024 * 1024)
                    if not chunk:
                        break
                    n += len(chunk)
                    written += len(chunk)
                    if n > i.file_size or written > UNZIP_MAX_BYTES:
                        raise Refused("풀면 너무 커요 (압축 정보와 다름)")
                    fout.write(chunk)
            os.chmod(target, 0o644)  # never keep exec bits from an archive
            made.append(target)
    if qval:
        for m in dict.fromkeys(made):  # every extracted file and folder carries the zip's quarantine flag
            set_xattr(m, QUARANTINE, qval)


def run_steps(steps: list[dict], recheck: bool, notes: list[str] | None = None) -> tuple[int, list[str]]:
    """Execute. With recheck, every source must still match its fingerprint (else that step is skipped)."""
    done, problems = 0, []
    notes = notes if notes is not None else []
    for s in steps:
        turn_control.check()
        try:
            src = Path(s["src"]) if "src" in s else None
            if recheck and src is not None and "fp" in s:
                if not os.path.lexists(src) or _fingerprint(src) != s["fp"]:
                    problems.append(f"{_say_name(src)} 바뀜")
                    continue
            if src is not None and s["kind"] != "list":
                resolve(str(src))  # roots/case/symlink rules again at run time, for every step with a source
            kind = s["kind"]
            if kind == "list":
                notes.append(_list(Path(resolve(s["src"], mutate=False)[0])))
            elif kind == "mkdir":
                os.mkdir(s["dst"], 0o755)
            elif kind == "move":
                if s.get("mkdir"):
                    Path(s["mkdir"]).mkdir(exist_ok=True)
                dst = _unique(Path(s["dst"]))
                resolve(str(dst), must_exist=False)
                rename_excl(src, dst)
            elif kind == "trash":
                TRASH.mkdir(exist_ok=True)
                rename_excl(src, _unique(TRASH / src.name))  # RENAME_EXCL: a race can never overwrite
            elif kind == "zip":
                _zip(src, _unique(Path(s["dst"])))
            elif kind == "unzip":
                _unzip(src, _unique(Path(s["dst"])))
            done += 1
        except (OSError, Refused, zipfile.BadZipFile) as exc:
            problems.append(f"{_say_name(s.get('src', s.get('dst', '?')))}: {exc if isinstance(exc, Refused) else type(exc).__name__}")
    return done, problems


# --------------------------------------------------------------------------
# system ops
# --------------------------------------------------------------------------

def _run(runner, argv) -> tuple[int, str]:
    try:
        r = runner(argv)
        return getattr(r, "returncode", 1), (getattr(r, "stdout", "") or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, type(exc).__name__


def sys_op(a: dict, runner, tainted: bool) -> tuple[bool, str]:
    op = a.get("op", "")
    if op == "status":
        parts = []
        rc, out = _run(runner, [PMSET, "-g", "batt"])
        m = re.search(r"(\d{1,3})%;\s*([a-zA-Z ]+);", out) if rc == 0 else None
        if m:
            state = {"charging": "충전 중", "charged": "충전 완료", "discharging": "배터리 사용 중"}.get(m.group(2).strip(), "")
            parts.append(f"배터리 {m.group(1)}%" + (f" {state}" if state else ""))
        try:
            parts.append(f"남은 디스크 {shutil.disk_usage(str(HOME)).free / 1e9:.0f}GB")
        except OSError:
            pass
        rc_p, out_p = _run(runner, ["/usr/sbin/networksetup", "-getairportpower", "en0"])
        rc_i, out_i = _run(runner, ["/usr/sbin/ipconfig", "getifaddr", "en0"])
        if rc_p == 0:
            on = out_p.rstrip().endswith("On")
            parts.append("와이파이 " + (("연결됨" if rc_i == 0 and out_i else "켜짐, 연결 안 됨") if on else "꺼짐"))
        return True, ", ".join(parts) + "." if parts else "상태를 읽지 못했어요."
    if op == "volume":
        if a.get("level") is not None and a.get("level") != "":
            if not re.fullmatch(r"\d{1,3}", a["level"]) or int(a["level"]) > 100:
                return False, "볼륨은 0에서 100 사이로 말씀해 주세요."
            level = int(a["level"])
        else:
            m = re.fullmatch(r"([+-])(\d{1,2})", a.get("step") or "")
            if not m:
                return False, "볼륨을 얼마나 바꿀지 모르겠어요."
            rc, out = _run(runner, [OSASCRIPT, "-e", "output volume of (get volume settings)"])
            if rc != 0 or not out.isdigit():
                return False, "지금 볼륨을 읽지 못했어요."
            level = max(0, min(100, int(out) + (1 if m.group(1) == "+" else -1) * int(m.group(2))))
        rc, _ = _run(runner, [OSASCRIPT, "-e", f"set volume output volume {level}"])
        return rc == 0, (f"볼륨을 {level}으로 맞췄어요." if rc == 0 else "볼륨을 바꾸지 못했어요.")
    if op == "mute":
        on = a.get("on", "1") not in ("0", "false", "off")
        rc, _ = _run(runner, [OSASCRIPT, "-e", f"set volume output muted {'true' if on else 'false'}"])
        return rc == 0, (("소리를 껐어요." if on else "소리를 켰어요.") if rc == 0 else "음소거를 바꾸지 못했어요.")
    if op == "lock":
        rc, _ = _run(runner, [PMSET, "displaysleepnow"])
        return rc == 0, ("화면을 껐어요. 암호 설정이 켜져 있으면 잠겨요." if rc == 0 else "화면을 끄지 못했어요.")
    if op == "open_app":
        r = macactions.handle(f'<mac action="open_app" name="{a.get("name", "").replace(chr(34), "")}"/>', tainted,
                              log=lambda m: None, runner=runner)
        ok = bool(r and r[0]["ok"])
        return ok, ("앱을 열었어요." if ok else "그 앱은 열 수 없어요 (허용 목록에 없음).")
    return False, NOT_AVAILABLE_LINE


# --------------------------------------------------------------------------
# entry points for the daemon
# --------------------------------------------------------------------------

def _save_plan(plan: dict) -> None:
    ops._save_state(PLAN_FILE, plan)


def _load_plan() -> dict | None:
    try:
        return json.loads(PLAN_FILE.read_text())
    except (OSError, ValueError):
        return None


def _drop_plan() -> None:
    try:
        PLAN_FILE.unlink()
    except OSError:
        pass


def handle(raw: str, tainted: bool, log=print, runner=None, now: float | None = None) -> list[dict]:
    """Run auto ops; turn confirm ops into ONE pending plan and return its question line.
    Returns [{"op", "ok", "say", "tier"}]; the daemon appends every "say" to the spoken answer."""
    runner = runner or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=10))
    now = now or time.time()
    results: list[dict] = []
    pending_steps: list[dict] = []
    pending_summaries: list[str] = []
    for a in parse(raw):
        turn_control.check()
        op = a.get("op", "")
        if a["kind"] == "macsys":
            if op in SYS_OPS:
                if tainted and op != "status":
                    results.append({"op": op, "ok": False, "tier": "refused", "say": "메일·웹 내용을 본 직후라 그 조작은 "
                                    "하지 않았어요. 다시 말씀해 주시면 할게요."})
                    audit({"op": f"sys.{op}", "tier": "refused", "reason": "tainted"})
                    continue
                ok, say = sys_op(a, runner, tainted)
            else:
                ok, say = False, NOT_AVAILABLE_LINE
            audit({"op": f"sys.{op}", "tier": "auto", "ok": ok, "args": {k: a[k] for k in ("level", "step", "on", "name")
                                                                         if k in a}})
            log(f"macsys {op} {'ok' if ok else 'not done'}")
            results.append({"op": op, "ok": ok, "tier": "auto", "say": say})
            continue
        try:
            plan = plan_file_op(a)
        except Refused as exc:
            audit({"op": f"file.{op}", "tier": "refused", "reason": str(exc), "path": a.get("path", "")[:300]})
            results.append({"op": op, "ok": False, "tier": "refused", "say": f"{exc}."})
            continue
        auto = (not tainted) and (plan.get("read") or (plan.get("reversible") and plan["downloads_only"]
                                                       and plan["files"] <= AUTO_MAX_FILES)
                                  or (op == "mkdir"))
        if auto:
            if plan.get("read"):
                say, ok = _list(Path(plan["steps"][0]["src"])), True
            else:
                done, problems = run_steps(plan["steps"], recheck=False)
                ok = done == len(plan["steps"])
                say = f"{plan['summary']} 했어요." if ok else f"{plan['summary']} 중 문제: {'; '.join(problems)[:120]}."
            audit({"op": f"file.{op}", "tier": "auto", "ok": ok, "steps": _steps_for_audit(plan["steps"])})
            results.append({"op": op, "ok": ok, "tier": "auto", "say": say})
            continue
        pending_steps += plan["steps"]
        pending_summaries.append(plan["summary"])
        results.append({"op": op, "ok": True, "tier": "confirm", "say": ""})
    if pending_steps:
        h = plan_hash(pending_steps)
        _save_plan({"hash": h, "created": now, "steps": pending_steps, "summary": pending_summaries,
                    "tainted": tainted})
        question = " 그리고 ".join(pending_summaries)
        say = f"{question}, 할까요? (\"응\"이라고 하시면 할게요)"
        audit({"op": "plan", "tier": "confirm", "hash": h, "tainted": tainted, "steps": _steps_for_audit(pending_steps)})
        log(f"macfile plan {h} waiting for yes ({len(pending_steps)} steps)")
        for r in results:
            if r["tier"] == "confirm":
                r["say"], r["hash"] = say, h
                break
    return results


def _steps_for_audit(steps: list[dict]) -> list[dict]:
    return [{k: (_home_rel(Path(v)) if k in ("src", "dst") else v) for k, v in s.items() if k in ("kind", "src", "dst")}
            for s in steps[:50]]


def try_confirm(user_text: str, now: float | None = None, channel: str = "mac") -> dict | None:
    """Call at the START of every user turn. None = no plan waiting (normal turn).
    A plan exists: a short yes runs exactly that plan (hash-bound, fingerprints re-checked) and returns
    {"say": ..., "hash": ...} for the daemon to speak instead of a brain turn; anything else drops it
    and returns None so the turn proceeds normally."""
    plan = _load_plan()
    if plan is None:
        return None
    _drop_plan()  # one turn only, whatever happens
    now = now or time.time()
    if now - float(plan.get("created", 0)) > PLAN_TTL_S:
        audit({"op": "plan", "tier": "expired", "hash": plan.get("hash")})
        return None
    if not AFFIRM.fullmatch(user_text or ""):
        audit({"op": "plan", "tier": "declined", "hash": plan.get("hash")})
        return None
    steps = plan.get("steps") or []
    if channel == "phone" and any(st.get("kind") == "trash" for st in steps):
        audit({"op": "plan", "tier": "refused", "hash": plan.get("hash"), "reason": "trash plan over phone"})
        return {"say": "휴지통으로 보내는 건 전화로는 확인하지 않아요. Mac에서 다시 말씀해 주세요.",
                "hash": plan.get("hash"), "ok": False}
    if plan_hash(steps) != plan.get("hash"):
        audit({"op": "plan", "tier": "refused", "hash": plan.get("hash"), "reason": "hash mismatch"})
        return {"say": "준비한 계획이 바뀌어서 하지 않았어요.", "hash": plan.get("hash"), "ok": False}
    notes: list[str] = []
    done, problems = run_steps(steps, recheck=True, notes=notes)
    ok = done == len(steps)
    audit({"op": "plan", "tier": "confirmed", "hash": plan["hash"], "done": done, "of": len(steps),
           "problems": problems[:10], "steps": _steps_for_audit(steps)})
    say = f"했어요 ({done}/{len(steps)})." if ok else f"{done}/{len(steps)}개 했어요. 못 한 것: {'; '.join(problems)[:120]}."
    if notes:
        say = " ".join(notes) + ("" if ok else " " + say)
    return {"say": say, "hash": plan["hash"], "ok": ok}


if __name__ == "__main__":
    print(__doc__)
