#!/usr/bin/env python3
"""자비스 ops: log rotation, monthly task archive, local vault backup, doctor, watchdog. Stdlib only.

    ops.py logrotate [--dry-run]       rotate big logs (5 MB, keep 5 .gz, 0600; rotated live logs become 0600)
    ops.py archive [--apply]           move finished task folders of past months to tasks/_archive/YYYY-MM/
    ops.py backup                      local git commit of brain/workspace (git dir ~/.openjarvis/brain/vault-backup.git, no remote, never pushed)
    ops.py doctor [--json] [--fix]     one-screen Korean health summary; exit 1 if anything is red
                                       (--fix first runs the tier-1 self-recovery in heal.py)
    ops.py fix [--from-brain] [--dry-run]   tier-1 self-recovery only (heal.py)
    ops.py watchdog [--reset]          re-bootstrap unloaded periodic jobs (allowlist only), 3-strike backoff

launchd runs these through `run_job.py ops <sub>` (same python3 as the other jobs, no .env).
Nothing here plays audio, sends messages, places calls, or touches FaceTime / the phone agent;
the phone, brain, whisper, msgwatch, briefwake and Holodesk agents are only ever *reported*.

Log rotation, two writer classes:
  - launchd stdout logs and holodesk-whisper.log ("ab" handle in holodesk/server.py) keep their fd,
    so the live file is copied to .1.gz and truncated in place (copytruncate). All of these writers
    use O_APPEND, so after the truncate they write at offset 0 again. Lines written between copy
    and truncate are lost (a few ms window).
  - brain.log, events.jsonl (brain.py) and gfetch.jsonl (google_fetch.py) rotate themselves into
    <name>.1. Their live file is left alone; the job only folds <name>.1 into the .gz chain.
    phone.py also renames phone.log -> phone.log.1 at start while launchd keeps writing to that
    inode, so phone.log.1 is copy-truncated, never unlinked.
"""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import gzip
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
STATE_DIR = HOME / ".openjarvis" / "brain"
WORKSPACE = ROOT / "brain" / "workspace"
TASKS_DIR = WORKSPACE / "tasks"
ARCHIVE_DIR = TASKS_DIR / "_archive"
STORE = STATE_DIR / "tasks"
TASKS_PY = ROOT / "brain" / "tasks.py"
LOCKS_DIR = STATE_DIR / "locks"
MEMORY_LOCK = LOCKS_DIR / "memory_graph.lock"
OPS_LOG = STATE_DIR / "ops.log"
WATCHDOG_LOG = STATE_DIR / "watchdog.log"
WATCHDOG_STATE = STATE_DIR / "watchdog.json"
USAGE_JSON = ROOT / "holodesk" / "data" / "usage.json"
HOLO_STATE = HOME / ".openjarvis" / "holodesk.json"
CONNECTORS = HOME / ".openjarvis" / "connectors"
AGENTS_DIR = HOME / "Library" / "LaunchAgents"
GIT = "/usr/bin/git"
# The repo's git dir lives OUTSIDE the vault: the brain's claude session (cwd = workspace) and task
# processes would otherwise see a git repo and get its status (memory file names) injected.
BACKUP_GIT_DIR = STATE_DIR / "vault-backup.git"
KST = dt.timezone(dt.timedelta(hours=9))

ROTATE_MAX = 5 * 1024 * 1024
KEEP = 5
# Only log-shaped JSONL files. reminders.jsonl and call_requests.jsonl are durable queues.
LOG_NAME = re.compile(r"[\w.-]+(?:\.log|\.err|(?:[._-](?:audit|actions|turns|harness)|incidents)\.jsonl)")
# writer rotates itself into <name>.1; value = may a writer still hold <name>.1 open?
SELF_ROTATED = {"brain.log": False, "events.jsonl": False, "gfetch.jsonl": False, "phone.log": True}

# tasks.py:FINAL (kept in sync by test_ops.ArchiveTests.test_final_matches_tasks)
FINAL = ("done", "failed", "timeout", "cancelled", "interrupted", "denied", "expired", "login_required", "partial")
TASK_ID = re.compile(r"t-\d{8}-\d{6}(-\d+)?")

BACKUP_AUTHOR = ("자비스 backup", "noreply@localhost")
BACKUP_LOCK_WAIT_S = 20 * 60
BACKUP_MAX_FILE = 20 * 1024 * 1024
GITIGNORE = """\
# 자비스 vault backup (local git, no remote). Written by brain/ops.py into <git dir>/info/exclude.
inbox/
.claude/logs/
.claude/settings*.json
.omc/
.obsidian/workspace*.json
.obsidian/cache/
.trash/
tasks/*/out/
tasks/_archive/*/*/out/
*.log
*.jsonl
*.lock
*.tmp
*.pid
*.sock
*.db
*.sqlite*
*.npy
*.faiss
*.pkl
**/embeddings/
**/.embeddings/
.env
.env.*
*.env
*.pem
*.key
*.p12
*.keystore
id_rsa*
*service-account*
auth*.json
*secret*.yml
*secret*.yaml
*token*.json
*token*.txt
*.token
*secret*.json
*secret*.txt
*credential*.json
*password*.json
*password*.txt
.DS_Store
# nested ignore files are never committed (and cannot re-include anything: see _unstage_ignored)
.gitignore
"""
SECRET_RULES = """\
.env
.env.*
*.env
*.pem
*.key
*.p12
*.keystore
id_rsa*
*service-account*
auth*.json
*secret*.yml
*secret*.yaml
*token*.json
*token*.txt
*.token
*secret*.json
*secret*.txt
*credential*.json
*password*.json
*password*.txt
"""
# local code repo for tier-3 rollback: the haetae tree minus upstream, vault, venvs, runtime data, secrets
CODE_GIT_DIR = STATE_DIR.parent / "haetae-code.git"
CODE_IGNORE = """\
# 자비스 code backup (local git, no remote). Written by brain/ops.py into <git dir>/info/exclude.
/openjarvis/
/brain/workspace/
/holodesk/data/
/holodesk/vendor/*/
/.claude/
**/.omc/state/
**/.omc/logs/
**/.omc/scratch/
**/.omc/evals-work/
/brain/evals/work/
**/__pycache__/
*.pyc
**/.venv/
**/node_modules/
*.log
*.lock
*.pid
*.sock
*.tmp
.DS_Store
.gitignore
""" + SECRET_RULES
SECRET_CONTENT = re.compile(r"\bsk_[A-Za-z0-9]{32,}|\bya29\.[A-Za-z0-9._-]{20,}|\"refresh_token\"\s*:\s*\"1//"
                            r"|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[0-9A-Z]{16}\b|\bxox[abps]-[A-Za-z0-9-]{10,}"
                            r"|\bgh[pousr]_[A-Za-z0-9]{30,}")
PRE_PUSH_HOOK = ("#!/bin/sh\n# 자비스 local backup repo (vault or code): local only, never pushed.\n"
                 "echo '자비스 backup repo: push is disabled (local only)' >&2\nexit 1\n")

# watchdog: the ONLY labels it may (re)bootstrap. Periodic jobs without KeepAlive, no audio, no
# TCC-protected resources beyond what their python3 already reads. Never brain/phone/whisper/
# msgwatch/briefwake/holodesk (KeepAlive or user-controlled; phone/FaceTime are off-limits).
WATCHDOG_RESTARTABLE = ("com.haetae.gfetch", "com.haetae.dream", "com.haetae.logrotate",
                        "com.haetae.archive", "com.haetae.backup")
WATCHDOG_REPORT_ONLY = ("com.haetae.brain", "com.haetae.phone", "com.haetae.whisper",
                        "com.haetae.msgwatch", "com.haetae.briefwake", "com.haetae.holodesk")
WATCHDOG_MAX_FAILS = 3


def now_kst() -> dt.datetime:
    return dt.datetime.now(KST)


def _append_log(path: Path, record: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now_kst().isoformat(timespec="seconds"), **record}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def log(record: dict) -> None:
    _append_log(OPS_LOG, record)


# --------------------------------------------------------------------------
# 1. log rotation
# --------------------------------------------------------------------------

def _gz_path(base: Path, n: int) -> Path:
    return base.with_name(f"{base.name}.{n}.gz")


def _shift_chain(base: Path, keep: int = KEEP) -> None:
    """name.(keep).gz is dropped, name.n.gz -> name.(n+1).gz, freeing name.1.gz."""
    _gz_path(base, keep).unlink(missing_ok=True)
    for n in range(keep - 1, 0, -1):
        src = _gz_path(base, n)
        if os.path.lexists(src):
            os.replace(src, _gz_path(base, n + 1))


def _regular_size(path: Path) -> int | None:
    """Size of a regular file, None for missing/symlink/other (never follows symlinks)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _gzip_to_tmp(src: Path, base: Path) -> Path:
    """gzip a regular file (opened O_NOFOLLOW) into a 0600 temp next to the chain. src is only read."""
    tmp = base.with_name(base.name + ".new.gz.tmp")
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(sfd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(src))
        dfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(sfd, "rb", closefd=False) as fin, os.fdopen(dfd, "wb") as raw, \
                    gzip.GzipFile(fileobj=raw, mode="wb") as gz:
                shutil.copyfileobj(fin, gz, 1024 * 1024)
            os.chmod(tmp, 0o600)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    finally:
        os.close(sfd)
    return tmp


def _commit_gz(tmp: Path, base: Path, keep: int) -> None:
    """Only after the new archive exists: shift the chain and move it into name.1.gz."""
    _shift_chain(base, keep)
    os.replace(tmp, _gz_path(base, 1))


def _truncate_nofollow(path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.ftruncate(fd, 0)
            os.fchmod(fd, 0o600)  # launchd creates logs 0644; same inode, the writer is unaffected
    finally:
        os.close(fd)


def copytruncate(path: Path, keep: int = KEEP) -> int:
    """gzip the live file, then shift the chain, then truncate in place (same inode, mode 0600)."""
    size = _regular_size(path) or 0
    tmp = _gzip_to_tmp(path, path)
    _commit_gz(tmp, path, keep)
    _truncate_nofollow(path)
    return size


def fold_plain_rotation(base: Path, held: bool, keep: int = KEEP) -> int:
    """Writer already rotated base -> base.1 (plain). Gzip it into the chain, only if it has content.
    If a writer may still hold base.1 open (phone.log.1), truncate instead of unlinking it."""
    plain = base.with_name(base.name + ".1")
    size = _regular_size(plain)
    if not size:
        return 0
    tmp = _gzip_to_tmp(plain, base)
    _commit_gz(tmp, base, keep)
    if held:
        _truncate_nofollow(plain)
    else:
        plain.unlink()
    return size


def _try_lock(path: Path):
    """Non-blocking exclusive flock; None if another run holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def rotate_logs(state_dir: Path | None = None, max_bytes: int = ROTATE_MAX, keep: int = KEEP,
                dry_run: bool = False, lock_path: Path | None = None) -> list[dict]:
    d = state_dir or STATE_DIR
    fh = _try_lock(lock_path or (d / "locks" / "logrotate.lock"))
    if fh is None:
        return [{"action": "skipped", "reason": "another logrotate run holds the lock"}]
    try:
        return _rotate_locked(d, max_bytes, keep, dry_run)
    finally:
        fh.close()


def _log_names(d: Path) -> set[str]:
    names = set(SELF_ROTATED)
    if d.is_dir():
        for p in d.iterdir():
            name = re.sub(r"\.\d+(?:\.gz)?$", "", p.name)
            if name in ("incidents.jsonl", "latency.jsonl") or LOG_NAME.fullmatch(name):
                names.add(name)
    return names


def _rotate_locked(d: Path, max_bytes: int, keep: int, dry_run: bool) -> list[dict]:
    actions: list[dict] = []
    for name, held in SELF_ROTATED.items():
        size = _regular_size(d / (name + ".1"))
        if size:
            act = {"file": name + ".1", "action": "fold", "bytes": size}
            if not dry_run:
                try:
                    fold_plain_rotation(d / name, held, keep)
                except OSError as exc:
                    act["error"] = f"{type(exc).__name__}: {exc.strerror or exc}"
            actions.append(act)
    for name in sorted(_log_names(d)):
        if SELF_ROTATED.get(name) is False:
            continue
        p = d / name
        size = _regular_size(p)
        if size is None or size <= max_bytes:
            continue
        act = {"file": name, "action": "copytruncate", "bytes": size}
        if not dry_run:
            try:
                if name == "latency.jsonl":
                    # Serialize copy + truncate with the appenders on this same inode.
                    with os.fdopen(os.open(p, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "rb+") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        copytruncate(p, keep)
                else:
                    copytruncate(p, keep)
            except OSError as exc:
                act["error"] = f"{type(exc).__name__}: {exc.strerror or exc}"
        actions.append(act)
    return actions


def managed_logs(state_dir: Path | None = None) -> dict[str, int]:
    d = state_dir or STATE_DIR
    out = {}
    for name in sorted(_log_names(d)):
        for p in [d / name, d / (name + ".1"), *(_gz_path(d / name, n) for n in range(1, KEEP + 1))]:
            try:
                if stat.S_ISREG(p.lstat().st_mode):
                    out[p.name] = p.stat().st_size
            except FileNotFoundError:
                pass
    return out


# --------------------------------------------------------------------------
# 2. monthly task-folder archive
# --------------------------------------------------------------------------

def tasks_supports_archive(tasks_py: Path | None = None) -> bool:
    """tasks.folder() itself must find archived folders, else `haetae tasks show` breaks on old ids.
    Only the body of `def folder` counts (an `_archive` mention elsewhere, e.g. a deny list, does not)."""
    try:
        src = (tasks_py or TASKS_PY).read_text(encoding="utf-8")
    except OSError:
        return False
    m = re.search(r"^def folder\(.*?(?=^\S)", src + "\n#end\n", re.M | re.S)
    return bool(m and "_archive" in m.group(0))


def _safe_title(s: str) -> str:
    return re.sub(r"[\[\]|#\n\r<>`]", " ", str(s or "")).strip()[:80] or "(제목 없음)"


def archive_candidates(now: dt.datetime | None = None, tasks_dir: Path | None = None,
                       store: Path | None = None) -> list[dict]:
    """Finished task folders whose `ended` is before the first day of the current KST month."""
    now = now or now_kst()
    tdir, sdir = tasks_dir or TASKS_DIR, store or STORE
    cutoff = now.astimezone(KST).replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    out = []
    if not tdir.is_dir():
        return out
    for p in sorted(tdir.iterdir()):
        if not TASK_ID.fullmatch(p.name) or not stat.S_ISDIR(os.lstat(p).st_mode):
            continue  # symlinks are never followed or moved
        try:
            rec = json.loads((sdir / f"{p.name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # no record -> unknown state -> leave it
        if rec.get("status") not in FINAL:
            continue
        ended = rec.get("ended") or rec.get("created")
        if not isinstance(ended, (int, float)) or ended >= cutoff:
            continue
        month = dt.datetime.fromtimestamp(ended, KST).strftime("%Y-%m")
        out.append({"id": p.name, "month": month, "status": rec["status"], "title": _safe_title(rec.get("title")),
                    "ended_kst": dt.datetime.fromtimestamp(ended, KST).strftime("%Y-%m-%d %H:%M")})
    return out


def _write_atomic(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def write_archive_indexes(archive_dir: Path | None = None, store: Path | None = None) -> None:
    """tasks/_archive/index.md + tasks/_archive/YYYY-MM/index.md with full vault-path wikilinks
    (unambiguous: every task has its own result.md)."""
    adir, sdir = archive_dir or ARCHIVE_DIR, store or STORE
    vault_rel = "tasks/_archive"
    months = sorted((m for m in adir.iterdir() if m.is_dir() and re.fullmatch(r"\d{4}-\d{2}", m.name)),
                    reverse=True) if adir.is_dir() else []
    today = now_kst().date().isoformat()
    for m in months:
        lines = ["---", "type: task-archive", "domain: global", f"month: {m.name}", f"updated: {today}",
                 "trust: confirmed", "---", f"# 작업 보관 {m.name}", "",
                 "끝난 작업 폴더를 달마다 옮겨 둔 곳 (ops.py archive). 기록은 데몬 쪽에 그대로 있다.", ""]
        for t in sorted((p for p in m.iterdir() if p.is_dir() and TASK_ID.fullmatch(p.name)), reverse=True):
            try:
                rec = json.loads((sdir / f"{t.name}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rec = {}
            title = _safe_title(rec.get("title"))
            link = f"{vault_rel}/{m.name}/{t.name}/result" if (t / "result.md").exists() else f"{vault_rel}/{m.name}/{t.name}"
            lines.append(f"- [[{link}|{title}]] · {t.name} · {rec.get('status', '?')}")
        _write_atomic(m / "index.md", "\n".join(lines) + "\n")
    top = ["---", "type: task-archive", "domain: global", f"updated: {today}", "trust: confirmed", "---",
           "# 작업 보관함", ""]
    top += [f"- [[{vault_rel}/{m.name}/index|{m.name}]]" for m in months] or ["- (아직 없음)"]
    if adir.is_dir():
        _write_atomic(adir / "index.md", "\n".join(top) + "\n")


def archive_tasks(now: dt.datetime | None = None, apply: bool = False, tasks_dir: Path | None = None,
                  store: Path | None = None, tasks_py: Path | None = None, view_writer=None) -> dict:
    tdir, sdir = tasks_dir or TASKS_DIR, store or STORE
    adir = tdir / "_archive"
    cands = archive_candidates(now, tdir, sdir)
    res = {"candidates": len(cands), "moved": [], "skipped": [], "applied": False}
    if apply and not tasks_supports_archive(tasks_py):
        res["blocked"] = "tasks.py folder() has no _archive fallback yet; dry run only"
        apply = False
    if not apply:
        res["would_move"] = [f"{c['id']} -> _archive/{c['month']}/" for c in cands]
        return res
    res["applied"] = True
    for c in cands:
        src, dst = tdir / c["id"], adir / c["month"] / c["id"]
        # re-check the record right before moving (a retry could have revived it)
        try:
            if json.loads((sdir / f"{c['id']}.json").read_text(encoding="utf-8")).get("status") not in FINAL:
                res["skipped"].append(c["id"])
                continue
        except (OSError, ValueError):
            res["skipped"].append(c["id"])
            continue
        if os.path.lexists(dst) or not stat.S_ISDIR(os.lstat(src).st_mode):
            res["skipped"].append(c["id"])
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
        except OSError as exc:  # one failed move must not stop the others
            res.setdefault("errors", []).append(f"{c['id']}: {type(exc).__name__}: {exc.strerror or exc}")
            continue
        res["moved"].append(c["id"])
    if res["moved"]:
        writer = view_writer
        if writer is None and tdir == TASKS_DIR:  # real run: let tasks.py rebuild its own view
            def writer():
                import tasks
                tasks.write_view()
        if writer is not None:
            try:
                writer()  # memory/tasks.md is generated from records; links come from tasks.folder()
                res["view_rebuilt"] = True
            except Exception as exc:  # noqa: BLE001 - the next daemon tick rebuilds it anyway
                res.setdefault("errors", []).append(f"tasks.md: {type(exc).__name__}")
    if res["moved"] or adir.is_dir():
        write_archive_indexes(adir, sdir)
    return res


# --------------------------------------------------------------------------
# 3. local git backup of the vault
# --------------------------------------------------------------------------

def _git_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_AUTHOR_NAME=BACKUP_AUTHOR[0], GIT_AUTHOR_EMAIL=BACKUP_AUTHOR[1],
               GIT_COMMITTER_NAME=BACKUP_AUTHOR[0], GIT_COMMITTER_EMAIL=BACKUP_AUTHOR[1], LC_ALL="C")
    return env


def git(ws: Path, *args: str, check: bool = True, git_dir: Path | None = None) -> subprocess.CompletedProcess:
    gd = git_dir or BACKUP_GIT_DIR
    cmd = [GIT, f"--git-dir={gd}", f"--work-tree={ws}", "-C", str(ws),
           "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
           "-c", "core.quotepath=false", *args]
    r = subprocess.run(cmd, capture_output=True, text=True, env=_git_env(), timeout=300)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed ({r.returncode}): {r.stderr.strip()[:300]}")
    return r


def ensure_repo(ws: Path, git_dir: Path | None = None) -> bool:
    """Create the local repo (git dir outside the vault, mode 0700) once. True if created now."""
    gd = git_dir or BACKUP_GIT_DIR
    created = False
    if not (gd / "HEAD").is_file():
        gd.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([GIT, "init", "-q", "--bare", "-b", "main", str(gd)], capture_output=True, text=True,
                       env=_git_env(), timeout=60, check=True)
        created = True
    os.chmod(gd, 0o700)
    for k, v in (("core.bare", "false"), ("core.worktree", str(ws)), ("user.name", BACKUP_AUTHOR[0]),
                 ("user.email", BACKUP_AUTHOR[1]), ("commit.gpgsign", "false")):
        git(ws, "config", k, v, git_dir=gd)
    hook = gd / "hooks" / "pre-push"  # guards a manual `git push` with this git dir
    hook.parent.mkdir(parents=True, exist_ok=True)
    if not hook.is_file() or hook.read_text() != PRE_PUSH_HOOK:
        hook.write_text(PRE_PUSH_HOOK)
    os.chmod(hook, 0o700)
    return created


def _exclude_big_files(ws: Path, limit: int | None = None, git_dir: Path | None = None,
                       rules: str | None = None, prune: tuple[str, ...] = ()) -> list[str]:
    """Rewrite <git dir>/info/exclude = ignore rules + files over the size limit."""
    limit = BACKUP_MAX_FILE if limit is None else limit
    big = []
    for root, dirs, files in os.walk(ws, followlinks=False):
        if prune:
            dirs[:] = [d for d in dirs if (Path(root) / d).relative_to(ws).as_posix() not in prune
                       and d not in (".venv", "node_modules", "__pycache__")]
        for name in files:
            p = Path(root) / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > limit:
                big.append("/" + p.relative_to(ws).as_posix())
    excl = (git_dir or BACKUP_GIT_DIR) / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    excl.write_text((GITIGNORE if rules is None else rules) + "# big files skipped by ops.py backup (rewritten each run)\n"
                    + "".join(b + "\n" for b in big), encoding="utf-8")
    return big


def _unstage_ignored(ws: Path, gd: Path) -> list[str]:
    """A nested .gitignore can re-include (!pattern) files our ruleset excludes. After `add -A`,
    drop from the index everything that matches the ruleset alone, then nested .gitignore files."""
    excl = gd / "info" / "exclude"
    hits = git(ws, "ls-files", "-z", "-c", "-i", f"--exclude-from={excl}", git_dir=gd).stdout.split("\0")
    hits += git(ws, "ls-files", "-z", "-c", "--", ":(glob)**/.gitignore", ".gitignore", git_dir=gd).stdout.split("\0")
    hits = sorted({h for h in hits if h})
    for i in range(0, len(hits), 200):
        git(ws, "rm", "-q", "--cached", "--ignore-unmatch", "--", *hits[i:i + 200], git_dir=gd)
    return hits


class LockTimeout(Exception):
    pass


def _wait_lock(path: Path, timeout_s: float):
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except OSError as exc:
            if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                fh.close()
                raise
            if time.monotonic() >= deadline:
                fh.close()
                raise LockTimeout(str(path))
            time.sleep(2)


def backup(ws: Path | None = None, lock_path: Path | None = None, lock_wait_s: float = BACKUP_LOCK_WAIT_S,
           now: dt.datetime | None = None, git_dir: Path | None = None) -> dict:
    """Commit the vault into its own local repo. Waits for the memory consolidation lock first."""
    ws = ws or WORKSPACE
    gd = git_dir or BACKUP_GIT_DIR
    now = now or now_kst()
    res: dict = {"workspace": str(ws)}
    try:
        fh = _wait_lock(lock_path or MEMORY_LOCK, lock_wait_s)
    except LockTimeout:
        res["error"] = "memory lock busy, skipped"
        return res
    try:
        res["created"] = ensure_repo(ws, gd)
        remotes = git(ws, "remote", git_dir=gd).stdout.split()
        if remotes:
            res["error"] = f"repo has a remote ({', '.join(remotes)}); refusing to run"
            return res
        res["skipped_big"] = _exclude_big_files(ws, git_dir=gd)
        git(ws, "add", "-A", git_dir=gd)
        res["unstaged"] = _unstage_ignored(ws, gd)
        if git(ws, "diff", "--cached", "--quiet", check=False, git_dir=gd).returncode == 0:
            res["committed"] = False
            return res
        shortstat = git(ws, "diff", "--cached", "--shortstat", git_dir=gd).stdout.strip()
        git(ws, "commit", "-q", "--no-verify", "-m", f"backup {now:%Y-%m-%d %H:%M} KST", "-m", shortstat or "-", git_dir=gd)
        res["committed"] = True
        res["stat"] = shortstat
        res["head"] = git(ws, "rev-parse", "--short", "HEAD", git_dir=gd).stdout.strip()
        return res
    finally:
        fh.close()


def _unstage_secret_content(ws: Path, gd: Path) -> list[str]:
    """Belt and braces for the code repo: staged files whose content looks like a credential are dropped."""
    staged = git(ws, "diff", "--cached", "--name-only", "-z", "--diff-filter=AM", git_dir=gd).stdout.split("\0")
    bad = []
    for rel in (x for x in staged if x):
        p = ws / rel
        try:
            if not stat.S_ISREG(os.lstat(p).st_mode):
                continue
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as f:
                text = f.read(4 * 1024 * 1024).decode("utf-8", "ignore")
        except OSError:
            continue
        if SECRET_CONTENT.search(text):
            bad.append(rel)
    if bad:
        git(ws, "rm", "-q", "--cached", "--ignore-unmatch", "--", *bad, git_dir=gd)
    return bad


def code_backup(root: Path | None = None, git_dir: Path | None = None, now: dt.datetime | None = None,
                max_file: int = 5 * 1024 * 1024) -> dict:
    """Local snapshot of the haetae code (git dir outside the tree, no remote, pre-push exits 1)."""
    root, gd = root or ROOT, git_dir or CODE_GIT_DIR
    now = now or now_kst()
    res: dict = {"root": str(root)}
    res["created"] = ensure_repo(root, gd)
    remotes = git(root, "remote", git_dir=gd).stdout.split()
    if remotes:
        res["error"] = f"repo has a remote ({', '.join(remotes)}); refusing to run"
        return res
    res["skipped_big"] = _exclude_big_files(root, max_file, gd, CODE_IGNORE,
                                            prune=("openjarvis", "brain/workspace", ".claude", "holodesk/vendor"))
    git(root, "add", "-A", git_dir=gd)
    res["unstaged"] = _unstage_ignored(root, gd)
    res["secret_like"] = _unstage_secret_content(root, gd)
    if git(root, "diff", "--cached", "--quiet", check=False, git_dir=gd).returncode == 0:
        res["committed"] = False
        return res
    shortstat = git(root, "diff", "--cached", "--shortstat", git_dir=gd).stdout.strip()
    git(root, "commit", "-q", "--no-verify", "-m", f"code snapshot {now:%Y-%m-%d %H:%M} KST", "-m", shortstat or "-",
        git_dir=gd)
    res.update(committed=True, stat=shortstat, head=git(root, "rev-parse", "--short", "HEAD", git_dir=gd).stdout.strip())
    return res


def last_backup(ws: Path | None = None, git_dir: Path | None = None) -> dict:
    ws, gd = ws or WORKSPACE, git_dir or BACKUP_GIT_DIR
    if not (gd / "HEAD").is_file():
        return {"exists": False, "stray_git": (ws / ".git").exists()}
    out = {"exists": True, "remotes": git(ws, "remote", check=False, git_dir=gd).stdout.split(),
           "stray_git": (ws / ".git").exists()}
    r = git(ws, "log", "-1", "--format=%ct %h", check=False, git_dir=gd)
    if r.returncode == 0 and r.stdout.strip():
        ts, h = r.stdout.split()
        out.update(last_ts=int(ts), head=h)
    return out


# --------------------------------------------------------------------------
# launchctl / probes (read-only)
# --------------------------------------------------------------------------

def launchctl_info(label: str) -> dict:
    """{'loaded': bool, 'state': 'running'|..., 'pid': int|None, 'last_exit': str|None}"""
    try:
        r = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return {"loaded": False, "state": None, "pid": None, "last_exit": None}
    if r.returncode != 0:
        return {"loaded": False, "state": None, "pid": None, "last_exit": None}
    info = {"loaded": True, "state": None, "pid": None, "last_exit": None}
    for line in r.stdout.splitlines():
        s = line.strip()
        if s.startswith("state = ") and info["state"] is None:
            info["state"] = s.split("=", 1)[1].strip()
        elif s.startswith("pid = ") and info["pid"] is None:
            try:
                info["pid"] = int(s.split("=", 1)[1])
            except ValueError:
                pass
        elif s.startswith("last exit code = ") and info["last_exit"] is None:
            info["last_exit"] = s.split("=", 1)[1].strip()
    return info


def unix_connect(path: Path, timeout: float = 2.0) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def brain_status(sock: Path | None = None, timeout: float = 3.0) -> dict | None:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock or STATE_DIR / "brain.sock"))
        s.sendall(b'{"op": "status"}\n')
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0])
    except (OSError, ValueError):
        return None
    finally:
        s.close()


def holodesk_status(state: Path | None = None, timeout: float = 3.0) -> dict | None:
    try:
        st = json.loads((state or HOLO_STATE).read_text())
        base = f"http://127.0.0.1:{int(st['port'])}"
        req = urllib.request.Request(base + "/api/status", headers={"X-Holodesk-Token": st["token"], "Origin": base})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001 - any failure = not reachable
        return None


# --------------------------------------------------------------------------
# 4. doctor
# --------------------------------------------------------------------------

GREEN, YELLOW, RED, INFO = "ok", "warn", "red", "info"
MARK = {GREEN: "[정상]", YELLOW: "[주의]", RED: "[문제]", INFO: "[정보]"}


def _age(ts: float, now: float) -> str:
    s = max(0, int(now - ts))
    if s < 120:
        return f"{s}초 전"
    if s < 7200:
        return f"{s // 60}분 전"
    if s < 172800:
        return f"{s // 3600}시간 전"
    return f"{s // 86400}일 전"


def _mb(n: int) -> str:
    return f"{n / 1048576:.1f}MB"


def check_brain(probe=brain_status, lc=launchctl_info) -> tuple[str, str]:
    st = probe()
    if st is None:
        li = lc("com.haetae.brain")
        extra = f" (launchd: {li['state'] or '없음'})"
        return RED, "brain 데몬 응답 없음" + extra
    sess = "Claude 세션 살아 있음" if st.get("alive") else "Claude 세션 꺼짐(다음 질문 때 시작)"
    busy = "생각 중" if st.get("busy") else "대기"
    return GREEN, f"brain 데몬 응답함, {busy}, {sess}, 대화 {st.get('turns', 0)}턴"


def _agent_line(label: str, li: dict) -> tuple[str, str]:
    if not li["loaded"]:
        return RED, "launchd에 없음"
    if li["state"] == "running" and li["pid"]:
        return GREEN, f"실행 중 (pid {li['pid']})"
    return RED, f"멈춤 (state {li['state']}, 마지막 종료 코드 {li['last_exit']})"


def check_phone(lc=launchctl_info) -> tuple[str, str]:
    lvl, msg = _agent_line("com.haetae.phone", lc("com.haetae.phone"))
    return lvl, "전화 에이전트 " + msg + " (상태만 확인, 재시작 안 함)"


def check_whisper(lc=launchctl_info, connect=unix_connect) -> tuple[str, str]:
    lvl, msg = _agent_line("com.haetae.whisper", lc("com.haetae.whisper"))
    if lvl == GREEN and not connect(STATE_DIR / "whisper.sock"):
        return RED, f"공용 whisper {msg}, 그런데 소켓 연결 안 됨"
    return lvl, f"공용 whisper {msg}" + (", 소켓 응답" if lvl == GREEN else "")


def check_holodesk(probe=holodesk_status, connect=unix_connect, lc=launchctl_info) -> tuple[str, str]:
    st = probe()
    if st is None:
        li = lc("com.haetae.holodesk")
        if li["loaded"] and li["state"] == "running":
            return RED, "Holodesk 프로세스는 있는데 /api/status 응답 없음"
        return YELLOW, "Holodesk 꺼짐 (직접 켜는 서비스: haetae holo start)"
    w = connect(STATE_DIR / "whisper-holo.sock")
    mic = "마이크 켜짐" if st.get("mic") else "마이크 꺼짐"
    if not w:
        return RED, f"Holodesk 응답함 ({mic}), 전용 whisper 소켓 연결 안 됨"
    return GREEN, f"Holodesk 응답함 ({mic}, TTS {st.get('tts')}), 전용 whisper 소켓 응답"


def check_briefwake(lc=launchctl_info, now: float | None = None, hb: Path | None = None) -> tuple[str, str]:
    now = now or time.time()
    lvl, msg = _agent_line("com.haetae.briefwake", lc("com.haetae.briefwake"))
    if lvl != GREEN:
        return lvl, "아침 브리핑 감시 " + msg
    try:
        ts = (hb or STATE_DIR / "briefwake.hb").stat().st_mtime
    except OSError:
        return YELLOW, f"아침 브리핑 감시 {msg}, 하트비트 파일 없음"
    if now - ts > 600:
        return RED, f"아침 브리핑 감시 {msg}, 하트비트가 {_age(ts, now)}로 멈춤"
    return GREEN, f"아침 브리핑 감시 {msg}, 하트비트 {_age(ts, now)}"


def check_google(conn_dir: Path | None = None, gfetch_log: Path | None = None,
                 now: dt.datetime | None = None) -> tuple[str, str]:
    """Offline only: Google tokens carry no expiry field, so validity = files sane + last fetch had no auth error."""
    cdir = conn_dir or CONNECTORS
    missing, bad = [], []
    for name in ("gcalendar.json", "gmail.json", "google_tasks.json"):
        p = cdir / name
        try:
            d = json.loads(p.read_text())
        except FileNotFoundError:
            missing.append(name)
            continue
        except (OSError, ValueError):
            bad.append(name)
            continue
        if not all(d.get(k) for k in ("refresh_token", "client_id", "client_secret")):
            bad.append(name)
        elif p.stat().st_mode & 0o077:
            bad.append(name + "(권한 0600 아님)")
    if missing or bad:
        return RED, "구글 토큰 파일 문제: " + ", ".join(missing + bad)
    last = None
    try:
        for line in (gfetch_log or STATE_DIR / "gfetch.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and "skipped" not in rec:
                last = rec
    except OSError:
        pass
    if last is None:
        return YELLOW, "구글 토큰 파일 정상, 아직 가져온 기록 없음"
    errs = last.get("errors") or {}
    when = str(last.get("fetched_at", "?"))[:16].replace("T", " ")
    if any("401" in v or "Refresh" in v or "Auth" in v for v in errs.values()):
        return RED, f"구글 인증 오류 (마지막 {when}): {', '.join(f'{k} {v}' for k, v in errs.items())}"
    if errs:
        return YELLOW, f"구글 가져오기 일부 실패 (마지막 {when}): {', '.join(f'{k} {v}' for k, v in errs.items())}"
    now = (now or dt.datetime.now(KST)).astimezone(KST)
    try:
        age = now - dt.datetime.fromisoformat(last["fetched_at"])
    except (KeyError, TypeError, ValueError):
        return YELLOW, "구글 마지막 성공 시각 확인 불가"
    if age < dt.timedelta() or (now.hour >= 6 and age > dt.timedelta(hours=26)):
        return YELLOW, f"구글 마지막 성공 {when}, 갱신 확인 필요"
    return GREEN, f"구글 토큰 정상, 마지막 가져오기 {when} 오류 없음 (네트워크 확인은 안 함)"


def check_msgwatch(lc=launchctl_info, now: float | None = None, status: Path | None = None) -> tuple[str, str]:
    now = now or time.time()
    lvl, msg = _agent_line("com.haetae.msgwatch", lc("com.haetae.msgwatch"))
    try:
        st = json.loads((status or STATE_DIR / "msgwatch.status.json").read_text())
    except (OSError, ValueError):
        return RED if lvl == GREEN else lvl, f"문자 승인 감시 {msg}, 상태 파일 없음"
    if lvl != GREEN:
        return lvl, "문자 승인 감시 " + msg
    age = now - float(st.get("checked_at") or 0)
    if not st.get("ok"):
        return RED, f"문자 승인 감시 {msg}, 오류: {str(st.get('error'))[:60]}"
    if age > 300:
        return RED, f"문자 승인 감시 {msg}, 마지막 확인 {_age(now - age, now)}"
    return GREEN, f"문자 승인 감시 {msg}, 마지막 확인 {_age(now - age, now)}"


def check_calwatch() -> tuple[str, str]:
    if not (STATE_DIR / "calwatch.enabled").is_file():
        return INFO, "일정 감시 꺼짐 (calwatch.enabled 없음)"
    if not (STATE_DIR / "watch.enabled").is_file():
        return INFO, "calwatch.enabled 켜짐, watch.enabled 꺼짐으로 일정 감시 중지"
    return INFO, "일정 감시 켜짐 (calwatch.enabled)"


def check_report_split() -> tuple[str, str]:
    if (STATE_DIR / "report_split.enabled").exists():
        return INFO, "report_split.enabled 켜짐 (데몬 고정 안내)"
    return INFO, "report_split.enabled 꺼짐 (모델 음성 요약)"


def check_projects(flag: Path | None = None, probe=brain_status) -> tuple[str, str]:
    """Project index (brain/projects.py): flag state and records the daemon could not link (3 strikes)."""
    import tasks as _t
    if not os.path.lexists(flag or STATE_DIR / "projects.enabled"):
        return GREEN, "프로젝트 기억 꺼짐 (projects.enabled 없음)"
    st = probe()
    if st is None:
        return YELLOW, "프로젝트 기억 켜짐, 데몬 응답 없음(연결 실패 수 확인 불가)"
    fails = st.get("project_sync_failed") or {}
    stuck = sorted(i for i, n in fails.items() if n >= _t.PROJECT_SYNC_TRIES)
    if not fails:
        return GREEN, "프로젝트 기억 켜짐, 연결 실패 없음"
    line = f"프로젝트 기억 켜짐, 연결 실패 {len(fails)}건, 재시도 중단 {len(stuck)}건"
    if stuck:
        line += " (" + ", ".join(stuck[:5]) + ")"
    return YELLOW, line


def check_browser_flag(flag: Path | None = None) -> tuple[str, str]:
    if os.path.lexists(flag or STATE_DIR / "browser.enabled"):
        return INFO, "브라우저 작업 켜짐 (상태 정보, 사용자가 켠 것)"
    return INFO, "브라우저 작업 꺼짐"


def check_app(flag: Path | None = None, allow: Path | None = None, helper=None,
              shared: bool = False) -> tuple[str, str]:
    """App control (Accessibility, task profile "app"): flag state + allowlist parse errors."""
    try:
        import app_ctl
        entries, errs = app_ctl.load_allow(allow)
    except Exception as exc:  # noqa: BLE001
        return YELLOW, f"앱 조작 허용 목록 확인 실패: {type(exc).__name__}"
    on = os.path.lexists(flag or STATE_DIR / "app.enabled")
    if errs:
        return YELLOW, f"앱 조작 허용 목록 오류 {len(errs)}건 ({errs[0]})"
    st = helper() if helper else app_ctl.helper_status()
    stale = app_ctl.lib_stale() if helper is None else []
    if helper is None and st and st.get("build") != app_ctl.build_id(app_ctl.LIB):
        stale = stale or ["running build"]
    shared_ax = app_ctl.ax_trusted() if helper is None else bool(shared)   # this process = daemon-tree python
    hl = "도우미 꺼짐" if not st else ("도우미 권한 있음" if st.get("ax") else "도우미 손쉬운 사용 권한 없음")
    if stale:
        hl += f", 도우미 코드 복사본 오래됨({len(stale)}개, app_ctl.py sync)"
    if shared_ax:
        hl += ", 공용 Homebrew python3에 손쉬운 사용 권한 남아 있음(A2 전에 회수)"
    lvl = YELLOW if on and (not st or not st.get("ax") or stale) else INFO
    return lvl, f"앱 조작 {'켜짐 (사용자가 켠 것)' if on else '꺼짐'}, 허용 앱 {len(entries)}개 (조작은 live.act 행 참조), {hl}"


def check_live(state: Path | None = None, helper=None) -> tuple[str, str]:
    """Live companion T1 (front app + window title, local only): flag / pause state + helper reachability.
    The helper must run the new code ({"probe": "status"} answers "live": true) and hold Accessibility."""
    import live
    st_dir = state or STATE_DIR
    on, pz = live.enabled(st_dir), live.paused(st_dir)
    if not on:
        return INFO, "화면 인식(실시간 동행 T1) 꺼짐" + (" (일시정지 표식 남아 있음)" if pz else "")
    try:
        import app_ctl
        hs = helper() if helper else app_ctl.helper_status()
    except Exception as exc:  # noqa: BLE001
        hs = {}
        hl = f"도우미 확인 실패({type(exc).__name__})"
    else:
        hl = ("도우미 꺼짐" if not hs else "도우미에 front 기능 없음(app_ctl.py sync)" if not hs.get("live")
              else "도우미 손쉬운 사용 권한 없음" if not hs.get("ax") else "도우미 정상")
    mode = "일시정지" if pz else "동작 중"
    lvl = YELLOW if not pz and hl != "도우미 정상" else INFO
    return lvl, f"화면 인식(실시간 동행 T1) 켜짐 (사용자가 켠 것) · {mode}, {hl}"


def check_live_act(state: Path | None = None, store: Path | None = None) -> tuple[str, str]:
    """Live companion L2a (flag live.act: app_click/type/select/key inside app_ctl). Needs app.enabled too; a
    running app task's act markers (pause/stop) are reported. Creates nothing."""
    st_dir = state or STATE_DIR
    act_on = os.path.lexists(st_dir / "live.act")
    app_on = os.path.lexists(st_dir / "app.enabled")
    if not act_on:
        return INFO, "앱 조작(실시간 동행 L2a) 꺼짐" + (" (app.enabled만 켜짐: 읽기 전용)" if app_on else "")
    if not app_on:
        return YELLOW, "앱 조작(실시간 동행 L2a) live.act 있음 but app.enabled 없음: 조작 안 됨 (app.enabled도 켜야 함)"
    paused = stopped = 0
    try:
        for p in (store or st_dir / "tasks").iterdir():
            if p.name.endswith(".act.pause"):
                paused += 1
            elif p.name.endswith(".act.stop"):
                stopped += 1
    except OSError:
        pass
    tail = (f", 일시정지 표식 {paused}개" if paused else "") + (f", 멈춤 표식 {stopped}개" if stopped else "")
    return INFO, "앱 조작(실시간 동행 L2a) 켜짐 (사용자가 켠 것) · Notes/Calendar 조작, Finder 읽기" + tail


def check_live_t2(state: Path | None = None, eye_bin: Path | None = None) -> tuple[str, str]:
    """Live companion T2 (L1b, flag live.t2: visual deictic frames + talking ring). Needs T1 on and an
    installed HaetaeEye that knows the "peek" op (the binary is read, never asked for a frame)."""
    import live
    st_dir = state or STATE_DIR
    t2 = (st_dir / live.T2_FLAG).is_file()
    if not t2:
        return INFO, "실시간 동행 T2(가리킨 것 보기·대화 중 화면 기억) 꺼짐"
    if not live.enabled(st_dir):
        return YELLOW, "실시간 동행 T2 켜짐이지만 T1(live.enabled) 꺼짐: 동작하지 않음"
    b = eye_bin or (HOME / ".openjarvis" / "eye" / "HaetaeEye.app" / "Contents" / "MacOS" / "HaetaeEye")
    try:
        # Swift keeps short literals like "peek" inline (not in __cstring); the peek-only env key is a reliable marker
        has_peek = b"HAETAE_EYE_PEEK_RATE" in b.read_bytes()
    except OSError:
        has_peek = False
    mode = "일시정지" if live.paused(st_dir) else "동작 중"
    if not has_peek:
        return YELLOW, f"실시간 동행 T2 켜짐 (사용자가 켠 것) · {mode}, 눈 도우미에 peek 없음(haetae-eye-build + com.haetae.eye 재시작 필요)"
    return INFO, f"실시간 동행 T2 켜짐 (사용자가 켠 것) · {mode}, 눈 도우미 peek 지원"


def check_disk(path: Path | None = None, usage=shutil.disk_usage) -> tuple[str, str]:
    free = usage(str(path or HOME)).free
    gb = free / 1e9
    if gb < 5:
        return RED, f"남은 디스크 {gb:.1f}GB (5GB 미만)"
    if gb < 10:
        return YELLOW, f"남은 디스크 {gb:.1f}GB (10GB 미만)"
    return GREEN, f"남은 디스크 {gb:.1f}GB"


def _usage_staleness(u: dict, now: dt.datetime) -> dict:
    """holodesk/collect_usage.staleness 와 같은 기준 (UI 와 일치). 못 불러오면 같은 규칙으로 직접 계산."""
    try:
        sys.path.insert(0, str(ROOT / "holodesk"))
        import collect_usage as cu
        return cu.staleness(u, now)
    except Exception:  # noqa: BLE001
        try:
            age = max(0, int((now - dt.datetime.fromisoformat(u["updated_at"])).total_seconds() // 60))
        except (KeyError, ValueError, TypeError):
            age = None
        return {"age_min": age, "stale": age is None or age >= 30}


def check_usage(path: Path | None = None, now: dt.datetime | None = None) -> tuple[str, str]:
    now = now or now_kst()
    try:
        u = json.loads((path or USAGE_JSON).read_text())
        updated = dt.datetime.fromisoformat(u["updated_at"])
    except (OSError, ValueError, KeyError):
        return YELLOW, "Claude 사용량 파일 없음"
    five, seven = u.get("five_hour") or {}, u.get("seven_day") or {}

    def window(w: dict, label: str) -> tuple[str, bool]:
        pct = w.get("used_pct")
        try:
            reset = dt.datetime.fromisoformat(w["resets_at"])
        except (KeyError, ValueError, TypeError):
            reset = None
        expired = reset is not None and reset <= now
        if pct is None:
            return f"{label} ?", False
        return f"{label} {pct:.0f}%" + (" (창이 이미 초기화됨)" if expired else ""), (not expired and pct >= 80)

    t5, hot5 = window(five, "5시간")
    t7, hot7 = window(seven, "7일")
    st = _usage_staleness(u, now)
    stale = bool(st["stale"])  # 30분 (UI 의 회색 기준과 동일)
    # 5시간 창이 이미 초기화됐으면 오래된 값은 아무것도 숨기지 않는다 (그동안 자비스 사용이 없었을 뿐,
    # 다음 brain 턴/작업이 새로 기록). 그때는 "오래됨" 을 정보로만 붙이고 경고하지 않는다.
    idle = stale and bool((st.get("five_hour") or {}).get("expired"))
    text = f"Claude 사용량 {t5}, {t7}, 갱신 {_age(updated.timestamp(), now.timestamp())}" + (
        " (오래됨: 그동안 자비스 사용 없음)" if idle else " (오래됨)" if stale else "")
    return (YELLOW if (stale and not idle) or hot5 or hot7 else GREEN), text


def check_logs(state_dir: Path | None = None) -> tuple[str, str]:
    sizes = managed_logs(state_dir)
    total = sum(sizes.values())
    live = {k: v for k, v in sizes.items() if not k.endswith(".gz")}
    big = sorted(((k, v) for k, v in live.items() if v > ROTATE_MAX), key=lambda kv: -kv[1])
    top = ", ".join(f"{k} {_mb(v)}" for k, v in sorted(live.items(), key=lambda kv: -kv[1])[:3])
    if any(v > 10 * ROTATE_MAX for _, v in big):
        return RED, f"로그 합계 {_mb(total)}, 너무 큼: {', '.join(f'{k} {_mb(v)}' for k, v in big)}"
    if big:
        return YELLOW, f"로그 합계 {_mb(total)}, 5MB 넘음: {', '.join(f'{k} {_mb(v)}' for k, v in big)}"
    return GREEN, f"로그 합계 {_mb(total)} (큰 순: {top})"


def check_backup(ws: Path | None = None, now: float | None = None, git_dir: Path | None = None) -> tuple[str, str]:
    now = now or time.time()
    try:
        b = last_backup(ws, git_dir)
    except Exception as exc:  # noqa: BLE001
        return YELLOW, f"기억 백업 확인 실패: {type(exc).__name__}"
    if b.get("stray_git"):
        return RED, "vault 안에 .git 이 있음 (brain·작업 세션에 git 상태가 보임; 백업 저장소는 vault 밖이어야 함)"
    if not b["exists"]:
        return YELLOW, "기억 백업 저장소 아직 없음 (첫 백업은 04:00)"
    if b["remotes"]:
        return RED, f"기억 백업 저장소에 원격이 있음: {', '.join(b['remotes'])} (로컬 전용이어야 함)"
    if "last_ts" not in b:
        return YELLOW, "기억 백업 저장소는 있는데 커밋 없음"
    lvl = YELLOW if now - b["last_ts"] > 2 * 86400 else GREEN
    return lvl, f"기억 백업 마지막 커밋 {_age(b['last_ts'], now)} ({b['head']}), 원격 없음"


def check_heal(state: Path | None = None) -> tuple[str, str]:
    try:
        st = json.loads((state or STATE_DIR / "heal.json").read_text())
    except (OSError, ValueError):
        return YELLOW, "자가복구 기록 없음 (아직 안 돌았음)"
    comps = st.get("components") or {}
    tripped = [k for k, v in comps.items() if v.get("tripped")]
    failing = [k for k, v in comps.items() if v.get("fails") and k not in tripped]
    when = str(st.get("last_run", "?"))[:16].replace("T", " ")
    if tripped:
        return RED, f"자가복구 중단된 구성요소: {', '.join(tripped)} (마지막 실행 {when}, 기록: incidents/)"
    if failing:
        return YELLOW, f"자가복구가 아직 못 고친 것: {', '.join(failing)} (마지막 실행 {when})"
    return GREEN, f"자가복구 마지막 실행 {when}"


def check_harness(store: Path | None = None, now: float | None = None) -> tuple[str, str]:
    """Harness P3: 7-day tool calls / denials / defers / gaps / incidents from the task traces."""
    import harness
    allm = harness.metrics(store, days=7, now=now)
    m, b = allm["total"], allm.get("brain") or {}
    msg = (f"7일: 도구 {m['calls']}회, 거부 {m['denied']}, 승인대기 {m['deferred']}, 표식 {m['labelled']}, "
           f"공백 {m['gaps']}, 사고 {m['incidents']} (작업 {m['tasks']}개); 본체 도구 {b.get('calls', 0)}회, "
           f"거부 {b.get('denied', 0)}, 표식 {b.get('labelled', 0)}, 사고 {b.get('incidents', 0)}")
    if m["incidents"] or m["gaps"] or m["identity_mismatch"] or b.get("incidents"):
        return RED, msg
    return GREEN, msg


def check_watchdog(state: Path | None = None) -> tuple[str, str]:
    try:
        st = json.loads((state or WATCHDOG_STATE).read_text())
    except (OSError, ValueError):
        return YELLOW, "감시견 기록 없음 (아직 안 돌았음)"
    given = [k for k, v in (st.get("labels") or {}).items() if v.get("given_up")]
    when = st.get("last_run", "?")[:16].replace("T", " ")
    if given:
        return RED, f"감시견이 포기한 작업: {', '.join(given)} (마지막 실행 {when})"
    return GREEN, f"감시견 마지막 실행 {when}"


def check_memory(summary=None) -> tuple[str, str]:
    """Per-turn memory injection over 7 days (memory_graph.metrics_summary; memory_turns.jsonl)."""
    if summary is None:
        import memory_graph as mg
        summary = mg.metrics_summary
    m = summary(7)
    if not m["turns"]:
        return GREEN, "기억 주입 기록 없음(최근 7일)"
    modes = ", ".join(f"{k} {v}" for k, v in sorted(m["modes"].items()))
    lvl = YELLOW if m["avg_tokens"] > 1200 else GREEN
    return lvl, (f"턴당 기억 {m['avg_tokens']:.0f}토큰(7일 평균), 건너뜀 {m['skip_rate'] * 100:.0f}%, "
                 f"모드 {modes}")


def check_watch(flag: Path | None = None, state: Path | None = None, now: dt.datetime | None = None,
                watchlist=None) -> tuple[str, str]:
    """Watchlist W1 (brain/watch.py): kill switch, last run age, watchlist parse errors."""
    import watch
    flag = flag or watch.FLAG
    if not flag.exists():
        return GREEN, "꺼짐 (watch.enabled 없음)"
    st = watch.load_state(state or watch.WATCH_DIR)
    items, errors = (watchlist or watch.load_watchlist)()
    errors = errors or list(st.get("errors") or [])      # includes watch_rules.txt errors from the last run
    now = now or dt.datetime.now(watch.KST)
    try:
        age = (now - dt.datetime.fromisoformat(st["last_run"])).total_seconds() / 60
    except (KeyError, ValueError, TypeError):
        return YELLOW, f"켜짐, 아직 실행 기록 없음 (항목 {len(items)}개)"
    ok_prefix = ("not due", "baseline", "new ")
    bad = {k: v for k, v in (st.get("results") or {}).items() if not str(v).startswith(ok_prefix)}
    lvl = YELLOW if errors or bad or age > 45 or st.get("last_status") not in ("ok", "quiet hours") else GREEN
    msg = f"항목 {len(items)}개, 마지막 실행 {age:.0f}분 전 ({st.get('last_status', '-')})"
    if bad:
        msg += ", " + ", ".join(f"{k}: {v}" for k, v in sorted(bad.items()))
    if errors:
        msg += f", 목록 오류 {len(errors)}건"
    msg += ", " + watch_autotask_line(now.timestamp())
    return lvl, msg


def watch_autotask_line(now: float, flag: Path | None = None, ledger: Path | None = None) -> str:
    """W2 status: switch, today's count/limit, last reason a hit was not escalated."""
    import tasks as _t
    if not (flag or _t.WATCH_AUTOTASK_FLAG).exists():
        return "자동 조사 꺼짐"
    led = _t.load_watch_ledger(now, ledger)
    line = f"자동 조사 켜짐 (오늘 {led['count']}/{_t.WATCH_DAILY_MAX}건)"
    return line + (f", 대기 이유: {led['last_skip']}" if led["last_skip"] else "")


def check_approvals(store: Path | None = None) -> tuple[str, str]:
    import approval_store as inbox
    import memory_graph
    d = store or STORE
    try:
        if d == memory_graph.STATE_DIR / "tasks":
            memory_graph.sync_inbox()
        rows = inbox.snapshot(d)
    except inbox.InboxError as exc:
        return RED, f"승인함 inbox.json 오류 ({exc}). haetae approvals repair로 복구하세요."
    inbox.expire(rows, time.time())
    pending = sum(a["status"] == "pending" for a in rows.values())
    expired = sum(a["status"] == "expired" for a in rows.values())
    return INFO, f"승인 대기 {pending}건, 만료 {expired}건"


def check_outbox(store: Path | None = None) -> tuple[str, str]:
    import approval_store as inbox
    d = store or STORE
    failed, waiting = [], 0
    try:
        records = inbox.snapshot(d)
    except inbox.InboxError:
        return RED, "승인함 오류로 알림 대기 상태를 확인할 수 없어요."
    for p in d.glob("t-*.json"):
        if TASK_ID.fullmatch(p.stem):
            rec = json.loads(p.read_text(encoding="utf-8"))
            if rec["status"] not in ("needs_confirm", "approval_ref"):
                records[p.stem] = rec
    for rid, rec in records.items():
        for item in rec.get("outbox", {}).values():
            if item["state"] == "failed" or (item["tries"] >= 3 and item["next_at"] <= time.time()):
                failed.append(rid)
            else:
                waiting += 1
    line = f"알림 대기 {waiting}건, 실패 {len(failed)}건"
    if failed:
        return RED, line + " (" + ", ".join(failed[:5]) + ")"
    return GREEN, line


def doctor_checks() -> list[tuple[str, str, str]]:
    checks = [
        ("brain", check_brain), ("phone", check_phone), ("whisper", check_whisper),
        ("holodesk", check_holodesk), ("briefwake", check_briefwake), ("google", check_google),
        ("approvals", check_approvals), ("outbox", check_outbox), ("report_split", check_report_split), ("msgwatch", check_msgwatch),
        ("browser", check_browser_flag), ("app", check_app), ("live", check_live), ("live_t2", check_live_t2),
        ("live_act", check_live_act), ("disk", check_disk),
        ("usage", check_usage), ("logs", check_logs), ("backup", check_backup), ("watchdog", check_watchdog),
        ("heal", check_heal), ("harness", check_harness), ("memory", check_memory), ("watch", check_watch),
        ("calwatch", check_calwatch), ("projects", check_projects),
    ]
    out = []
    for name, fn in checks:
        try:
            lvl, msg = fn()
        except Exception as exc:  # noqa: BLE001 - one broken probe must not hide the rest
            lvl, msg = RED, f"검사 자체가 실패함: {type(exc).__name__}"
        out.append((name, lvl, msg))
    return out


def doctor(as_json: bool = False, checks: list | None = None) -> int:
    rows = checks if checks is not None else doctor_checks()
    reds = [r for r in rows if r[1] == RED]
    warns = [r for r in rows if r[1] == YELLOW]
    if as_json:
        print(json.dumps([{"check": n, "level": l, "message": m} for n, l, m in rows], ensure_ascii=False, indent=1))
    else:
        print(f"자비스 점검 {now_kst():%Y-%m-%d %H:%M} KST")
        for _, lvl, msg in rows:
            print(f"{MARK[lvl]} {msg}")
        if reds:
            print(f"결과: 문제 {len(reds)}개, 주의 {len(warns)}개.")
        elif warns:
            print(f"결과: 문제 없음, 주의 {len(warns)}개.")
        else:
            print("결과: 모두 정상.")
    return 1 if reds else 0


# --------------------------------------------------------------------------
# 5. watchdog
# --------------------------------------------------------------------------

def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"labels": {}}


def _save_state(path: Path, st: dict) -> None:
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)  # unique, 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def expected_args(label: str) -> list[str] | None:
    """ProgramArguments our own installers would write for this label (None = unknown label)."""
    import ops_schedule
    import schedule
    if label in ops_schedule.AGENTS:
        return ops_schedule.plist_dict(label)["ProgramArguments"]
    if label in schedule.AGENTS:
        return list(schedule.AGENTS[label]["args"])
    return None


def plist_matches(label: str, agents_dir: Path | None = None) -> bool:
    import plistlib
    path = (agents_dir or AGENTS_DIR) / f"{label}.plist"
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return False
        with open(path, "rb") as f:
            got = plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    want = expected_args(label)
    return want is not None and got.get("Label") == label and got.get("ProgramArguments") == want


def _bootstrap(label: str) -> tuple[bool, str]:
    if not plist_matches(label):
        return False, "plist ProgramArguments differ from the installer's; not bootstrapped"
    r = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(AGENTS_DIR / f"{label}.plist")],
                       capture_output=True, text=True, timeout=20)
    return r.returncode == 0, r.stderr.strip()[:200]


def watchdog(lc=launchctl_info, bootstrap=_bootstrap, brain_probe=brain_status, state_path: Path | None = None,
             log_path: Path | None = None, agents_dir: Path | None = None, now: dt.datetime | None = None,
             heal_fn=None) -> dict:
    """One pass. Restarts ONLY labels in WATCHDOG_RESTARTABLE whose plist exists but are not loaded.
    Everything else is observed and logged. After WATCHDOG_MAX_FAILS consecutive failed restarts a
    label is given up (no more attempts) until it is seen healthy again or `watchdog --reset`."""
    now = now or now_kst()
    sp, lp, adir = state_path or WATCHDOG_STATE, log_path or WATCHDOG_LOG, agents_dir or AGENTS_DIR
    st = _load_state(sp)
    labels = st.setdefault("labels", {})
    report = {"restarted": [], "failed": [], "given_up": [], "observed": {}}
    for label in WATCHDOG_RESTARTABLE:
        ent = labels.setdefault(label, {"fails": 0, "given_up": False})
        if not (adir / f"{label}.plist").exists():
            continue  # not installed: nothing to restore
        if lc(label)["loaded"]:
            if ent["fails"] or ent["given_up"]:
                _append_log(lp, {"label": label, "action": "healthy again", "after_fails": ent["fails"]})
            ent.update(fails=0, given_up=False)
            continue
        if ent["given_up"]:
            report["given_up"].append(label)
            continue
        ok, err = bootstrap(label)
        if ok:
            _append_log(lp, {"label": label, "action": "bootstrap", "ok": True})
            ent.update(fails=0, last_restart=now.isoformat(timespec="seconds"))
            report["restarted"].append(label)
        else:
            ent["fails"] += 1
            ent["last_error"] = err
            _append_log(lp, {"label": label, "action": "bootstrap", "ok": False, "error": err, "fails": ent["fails"]})
            report["failed"].append(label)
            if ent["fails"] >= WATCHDOG_MAX_FAILS:
                ent["given_up"] = True
                _append_log(lp, {"label": label, "action": "given up", "fails": ent["fails"]})
                report["given_up"].append(label)
    for label in WATCHDOG_REPORT_ONLY:
        li = lc(label)
        state = li["state"] if li["loaded"] else "not loaded"
        report["observed"][label] = state
    bst = brain_probe()
    report["observed"]["brain_socket"] = ("busy" if bst.get("busy") else "idle") if bst else "no answer"
    unhealthy = {k: v for k, v in report["observed"].items()
                 if v not in ("running", "idle", "busy") and k != "com.haetae.holodesk"}
    if unhealthy:
        _append_log(lp, {"action": "observed only (not restarted)", "services": unhealthy})
    if heal_fn is not None:
        try:
            report["heal"] = heal_fn()
        except Exception as exc:  # noqa: BLE001
            _append_log(lp, {"action": "heal failed", "error": type(exc).__name__})
    st["last_run"] = now.isoformat(timespec="seconds")
    st["last_report"] = report
    _save_state(sp, st)
    return report


def clean_act_scratch(store: Path, now: float | None = None) -> list[str]:
    """Daily scratch cleanup. Serialize with the scheduler, never follow marker symlinks."""
    import approval_store as inbox
    now = time.time() if now is None else now
    removed = []
    if store.is_symlink() or not store.is_dir():
        return removed
    suffixes = (".act.pause", ".act.stop", ".act.lock", ".act.resumed", ".act.json",
                ".app.act0", ".app.steps", ".app.calls")
    tids = {p.name.split(".", 1)[0] for p in store.glob("t-*.*") if p.name.endswith(suffixes)}
    for tid in sorted(tids):
        if not inbox.TASK.fullmatch(tid):
            continue
        try:
            fd = os.open(store / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                record = store / f"{tid}.json"
                try:
                    record.lstat()
                except FileNotFoundError:
                    orphan = True
                else:
                    orphan = False
                    rec = inbox.read_json(record)
                    if (not isinstance(rec, dict) or rec.get("id") != tid or rec.get("profile") != "app"
                            or rec.get("status") not in FINAL or not inbox.valid_time(rec.get("ended"))
                            or now - rec["ended"] <= 86400 or rec.get("resume_pending") or rec.get("resume_approval")):
                        continue
                for suffix in suffixes:
                    path = store / (tid + suffix)
                    try:
                        info = path.lstat()
                        if orphan and now - info.st_mtime <= 7 * 86400:
                            continue
                        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid():
                            path.unlink()
                            removed.append(path.name)
                    except OSError:
                        continue
        except (OSError, ValueError, OverflowError, RecursionError):
            continue
    return removed


def _default_heal():
    if os.path.lexists(STATE_DIR / "heal.disabled"):  # kill switch: watchdog skips self-recovery
        return [{"component": "heal", "status": "disabled"}]
    import heal
    return heal.fix()


def watchdog_reset(state_path: Path | None = None) -> None:
    sp = state_path or WATCHDOG_STATE
    st = _load_state(sp)
    for ent in st.get("labels", {}).values():
        ent.update(fails=0, given_up=False)
    _save_state(sp, st)
    _append_log(WATCHDOG_LOG, {"action": "reset"})


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else ""
    rest = argv[1:]
    if cmd == "logrotate":
        acts = rotate_logs(dry_run="--dry-run" in rest)
        removed = []
        if "--dry-run" not in rest:
            import heal
            removed = heal.clean_task_scratch(STORE)
            removed.extend(clean_act_scratch(STORE))
        log({"job": "logrotate", "dry_run": "--dry-run" in rest, "actions": acts, "scratch_removed": len(removed)})
        print(json.dumps(acts, ensure_ascii=False))
        return 1 if any("error" in a for a in acts) else 0
    if cmd == "archive":
        res = archive_tasks(apply="--apply" in rest)
        log({"job": "archive", **res})
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if cmd in ("backup", "code-backup"):
        out = {}
        jobs = [("code", code_backup)]
        if cmd == "backup":
            import projects
            jobs.insert(0, ("vault", backup))
            if projects.enabled():
                jobs.append(("projects", projects.backup))
        for name, fn in jobs:
            try:
                out[name] = fn()
            except Exception as exc:  # noqa: BLE001
                out[name] = {"error": f"{type(exc).__name__}: {str(exc)[:300]}"}
            log({"job": f"backup-{name}", **out[name]})
        print(json.dumps(out, ensure_ascii=False))
        return 1 if any("error" in r for r in out.values()) else 0
    if cmd == "doctor":
        if "--fix" in rest:
            import heal
            rep = heal.fix()
            done = [f"{r['component']}: {r['status']}" for r in rep if r["status"] not in ("ok", "off")]
            print("자가복구: " + (", ".join(done) if done else "고칠 것 없음"))
        return doctor(as_json="--json" in rest)
    if cmd == "fix":
        import heal
        if "--reset" in rest:
            heal.reset()
            print("자가복구 차단기를 모두 풀었어요")
            return 0
        rep = heal.fix(from_brain="--from-brain" in rest, dry_run="--dry-run" in rest)
        print(json.dumps(rep, ensure_ascii=False))
        return 1 if any(r["status"] in ("fix_failed", "breaker_open") for r in rep) else 0
    if cmd == "watchdog":
        if "--reset" in rest:
            watchdog_reset()
            print("감시견 실패 기록을 지웠어요")
            return 0
        print(json.dumps(watchdog(heal_fn=_default_heal), ensure_ascii=False))
        try:   # harness P4: one full golden eval after a claude CLI version change (never at night)
            from evals import runner as eval_runner
            print(json.dumps({"eval": eval_runner.maybe_trigger()}, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001 - the eval hook must never break the watchdog
            print(json.dumps({"eval": {"action": "error", "why": type(exc).__name__}}))
        return 0
    if cmd == "eval":   # monthly launchd job (com.haetae.eval): full golden run unless quiet hours
        from evals import runner as eval_runner
        return eval_runner.main(rest or ["scheduled"])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
