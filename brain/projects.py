"""Daemon-owned project index. No vault traversal, worker tools or model-side DB access."""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import unicodedata
from contextlib import closing, contextmanager
from pathlib import Path

import callreq
import reminders

VERSION = 3
BUSY_MS = 1500
PROMISE = re.compile(r'^\s*(?:[-*] +)?#약속\s+(.+)$')
# Cheap pre-check in the brain. A project name in the utterance is enough; without one, lookup() also
# demands a project noun and a resume verb, so "최근 뉴스 보여줘" never opens the index.
RESUME = re.compile(r"이어|계속|재개|하던|어디|찾아|열어|보여|결과물|약속|프로젝트|진행\s*상황|지난번|지난\s*작업")
NOUN = re.compile(r"프로젝트|작업|보고서|결과물|대본|(?:하던|지난번)\s*(?:거|일|것)|(?:미완료|남은)\s*약속")
VERB = re.compile(r"이어|계속|재개|다시\s*(?:열|해|보|시작)|마저|어디|찾아|진행\s*상황")


def resume_intent(text):
    """Deictic resume request: a project noun and a resume verb, both required."""
    text = unicodedata.normalize("NFC", text or "")
    return bool(NOUN.search(text) and VERB.search(text))


def state_dir():
    return Path.home() / ".openjarvis" / "brain"


def enabled():
    flag = state_dir() / "projects.enabled"
    return flag.is_file() and not flag.is_symlink()


def project_name(raw):
    name = unicodedata.normalize("NFC", raw.strip()) if isinstance(raw, str) else ""
    return name if 0 < len(name) <= 80 and name.isprintable() and not re.search('[<>"\\\\/]', name) else ""


# Version 1 stores the links. Version 2 adds task snapshots. Unknown origins default to private.
# Version 3 caches each deliverable's stat stamp (size, mtime, inode, ctime; utime cannot forge ctime) and the
# verdict of the last hash, so lookup() re-hashes a file only when its stamp changed.
_SCHEMA = (
    "CREATE TABLE schema_version(version INTEGER NOT NULL)",
    "INSERT INTO schema_version VALUES (1)",
    """CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, domain TEXT NOT NULL,
                             created REAL NOT NULL, updated REAL NOT NULL, status TEXT NOT NULL)""",
    """CREATE TABLE project_tasks(project_id INTEGER NOT NULL REFERENCES projects, task_id TEXT NOT NULL UNIQUE,
                                  PRIMARY KEY(project_id, task_id))""",
    """CREATE TABLE deliverables(project_id INTEGER NOT NULL, task_id TEXT NOT NULL, path TEXT NOT NULL,
                                 sha256 TEXT NOT NULL, kind TEXT NOT NULL, PRIMARY KEY(project_id, task_id, path),
                                 FOREIGN KEY(project_id,task_id) REFERENCES project_tasks)""",
    """CREATE TABLE promises(id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, text TEXT NOT NULL,
                            due TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                            source_task_id TEXT NOT NULL, reminder_id TEXT,
                            UNIQUE(project_id,source_task_id,text,due),
                            FOREIGN KEY(project_id,source_task_id) REFERENCES project_tasks)""",
)


class DbUnavailable(ValueError):
    """The whole index is unusable (unknown schema, corrupt file). The poller stops the pass without a strike;
    per-record faults (IntegrityError, a malformed record) stay ordinary exceptions and take strikes."""


def _version(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
        return 0
    versions = db.execute("SELECT version FROM schema_version LIMIT 2").fetchall()
    if len(versions) != 1 or versions[0][0] not in (1, 2, VERSION):
        raise DbUnavailable("unknown projects schema")
    return versions[0][0]


def _schema(db):
    if _version(db) == VERSION:
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        version = _version(db)  # a concurrent initializer may have finished
        if version == VERSION:
            return
        if not version:
            for sql in _SCHEMA:
                db.execute(sql)
            version = 1
        if version < 2:
            for column in ("updated REAL NOT NULL DEFAULT 0", "status TEXT NOT NULL DEFAULT 'unknown'",
                           "summary TEXT NOT NULL DEFAULT ''", "private INTEGER NOT NULL DEFAULT 1"):
                db.execute("ALTER TABLE project_tasks ADD COLUMN " + column)
        if version < 3:
            for column in ("size INTEGER NOT NULL DEFAULT -1", "mtime_ns INTEGER NOT NULL DEFAULT 0",
                           "ino INTEGER NOT NULL DEFAULT 0", "ctime_ns INTEGER NOT NULL DEFAULT 0",
                           "verified INTEGER NOT NULL DEFAULT 1"):
                db.execute("ALTER TABLE deliverables ADD COLUMN " + column)
        db.execute("UPDATE schema_version SET version=?", (VERSION,))


def _unsafe(s):
    return (not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_nlink != 1
            or stat.S_IMODE(s.st_mode) != 0o600)


def _check_file(path):
    if _unsafe(path.lstat()):
        raise PermissionError("unsafe projects database")


def _check_sidecars(path):
    # SQLite creates -wal/-shm beside the database and follows symlinks there. Refuse anything but our own
    # 0600 regular files; the db itself is compared against the fd we hold.
    for suffix in ("-wal", "-shm"):
        side = path.with_name(path.name + suffix)
        if os.path.lexists(side):
            _check_file(side)


@contextmanager
def _connect(path, mode):
    """Open the database only after the file we lstat'ed is also the file SQLite opened (same inode)."""
    try:
        fd = os.open(path, (os.O_RDWR if mode == "rw" else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):  # O_NOFOLLOW on a symlink
            raise PermissionError("unsafe projects database") from None
        raise
    try:
        held = os.fstat(fd)
        if _unsafe(held):
            raise PermissionError("unsafe projects database")
        _check_sidecars(path)
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=BUSY_MS / 1000)) as db:
            now = path.lstat()  # connect() follows symlinks; a swap in between shows up as another inode
            if _unsafe(now) or (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino):
                raise PermissionError("unsafe projects database")
            yield db
    finally:
        os.close(fd)


@contextmanager
def _database(*, create=False):
    if not enabled():
        raise PermissionError("projects disabled")
    path = state_dir() / "projects.db"
    if create and not path.exists():
        # Create with owner-only permissions before SQLite can create a journal or WAL.
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        except FileExistsError:
            pass
    with _connect(path, "rw") as db:
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise sqlite3.OperationalError("WAL unavailable")
            _check_sidecars(path)  # created by the pragma above when the database was new
            _schema(db)
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, (sqlite3.OperationalError, sqlite3.IntegrityError)):
                raise  # busy/locked stays OperationalError; a constraint fault stays per-record
            raise DbUnavailable(f"corrupt projects database: {exc}") from exc  # "file is not a database" etc.
        yield db


def backup():
    """Ops reads a consistent snapshot including committed WAL pages. Never initialize or migrate here."""
    path = state_dir() / "projects.db"
    if not enabled() or not path.exists():
        return {"skipped": True}
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        dest = Path(tmp) / "snapshot.db"
        dest.touch(mode=0o600)
        with _connect(path, "ro") as src:
            if not _version(src):
                raise ValueError("empty projects database")
            with closing(sqlite3.connect(dest)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode=DELETE")
                if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise ValueError("invalid projects backup")
        dest.replace(path.with_suffix(".backup.db"))
    return {"saved": True}


@contextmanager
def _plain(path):
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(fd, "rb") as f:
            s = os.fstat(fd)
            if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > 50 * 1024 * 1024:
                raise ValueError("not a plain file")
            f.stamp = (s.st_size, s.st_mtime_ns, s.st_ino, s.st_ctime_ns)
            yield f
    finally:
        os.close(directory)


def _export(path):
    # Exports are flat. No path from a task result or a model tag is accepted as an export.
    import haetae_env
    root = haetae_env.results_dir()
    if path.parent != root or root.is_symlink() or root.parent.is_symlink() or not path.name.isprintable():
        raise ValueError("outside export directory")
    return _plain(path)


def _digest(path, stamp=None):
    """SHA-256 plus (size, mtime_ns, ino, ctime_ns). With a matching cached stamp the file is not read at all."""
    with _export(path) as f:
        if stamp is not None and f.stamp == stamp:
            return None, f.stamp
        return hashlib.file_digest(f, "sha256").hexdigest(), f.stamp


def _lines(path):
    try:
        with _plain(path) as f:
            text = f.read(65536).decode("utf-8", "replace")
    except (OSError, ValueError):
        return []
    return re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S).splitlines()


def _proposals(lines):
    found = set()
    for line in lines:
        match = PROMISE.fullmatch(line)
        if not match:
            continue
        text, due = match[1].strip(), ""
        if text.startswith("due="):
            m = re.fullmatch(r'due="(\d{4}-\d\d-\d\dT\d\d:\d\d)" +(.+)', text)
            if not m or not reminders.parse_at(m[1]):
                continue
            due, text = m.groups()
        if (not text or not text.isprintable() or text != callreq.sanitize(text, 90)
                or (text, due) in found):
            continue
        found.add((text, due))
        yield text, due
        if len(found) == 3:
            break


def tainted(rec):
    """External-origin work never names a user project: mail/work/watch sources, screen or calendar origin,
    strict-body specs. Submit-time fields only: rec["tainted"] is rewritten by _finish from the tools the run
    used (web search, subagents), which says nothing about origin. Submit already drops `project` for a
    tainted brain turn, so that case never reaches link()."""
    return bool(rec.get("source", "user") != "user" or rec.get("origin") in ("calendar", "screen")
                or rec.get("strict_body"))


def _unlink(tid):
    """One-time cleanup of rows an older daemon linked from an external-origin record. Never creates the DB."""
    if not (state_dir() / "projects.db").exists():
        return
    with _database() as db, db:
        db.execute("BEGIN IMMEDIATE")
        for table, column in (("promises", "source_task_id"), ("deliverables", "task_id"),
                              ("project_tasks", "task_id")):
            db.execute(f"DELETE FROM {table} WHERE {column}=?", (tid,))


def link(rec, folder):
    """Called only by the daemon tick. Reconciles durable task records after a crash or late grading."""
    name = project_name(rec.get("project"))
    if not name or not enabled():
        return
    if tainted(rec):
        _unlink(rec["id"])
        return
    if rec["status"] in ("needs_confirm", "denied", "expired"):
        return
    tid, status = rec["id"], rec["status"]
    updated = rec.get("ended") or rec.get("started") or rec["created"]
    private = rec.get("profile") in (None, "private") or rec.get("inbox")
    with _database(create=True) as db:
        old = db.execute("SELECT * FROM project_tasks WHERE task_id=?", (tid,)).fetchone()
        if old and old["updated"] == updated and old["status"] == status:
            return
        summary = callreq.sanitize(rec.get("summary") or rec["title"])
        files, promises = [], []
        if status in ("done", "partial") and not folder.is_symlink():
            lines = _lines(folder / "result.md")
            # Promises come only from memory_candidates.md: result.md may quote page text verbatim.
            promises = list(_proposals(_lines(folder / "memory_candidates.md")))
            plain = [s for s in lines if s.strip() and not PROMISE.fullmatch(s)]
            summary = callreq.sanitize(" ".join(plain[:3]), 500) or summary
            for raw in rec.get("exported") or []:
                try:
                    p = Path(raw)
                    sha, stamp = _digest(p)
                    files.append((str(p), sha, p.suffix.lower().lstrip("."), *stamp))
                except (TypeError, ValueError, OSError):
                    continue
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO projects(name,domain,created,updated,status) VALUES(?,?,?,?,'active')
                          ON CONFLICT(name) DO UPDATE SET updated=max(updated,excluded.updated),
                          created=min(created,excluded.created)""", (name, rec.get("domain", ""), rec["created"], updated))
            pid = db.execute("SELECT id FROM projects WHERE name=?", (name,)).fetchone()[0]
            db.execute("""INSERT INTO project_tasks(project_id,task_id,updated,status,summary,private)
                          VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,task_id) DO UPDATE SET
                          updated=excluded.updated,status=excluded.status,summary=excluded.summary,
                          private=max(private,excluded.private)""", (pid, tid, updated, status, summary, int(bool(private))))
            db.executemany("""INSERT OR IGNORE INTO deliverables(project_id,task_id,path,sha256,kind,size,mtime_ns,
                              ino,ctime_ns) VALUES(?,?,?,?,?,?,?,?,?)""", [(pid, tid, *f) for f in files])
            db.executemany("""INSERT OR IGNORE INTO promises(project_id,source_task_id,text,due)
                              VALUES(?,?,?,?)""", [(pid, tid, *p) for p in promises])


def lookup(query="", *, private=False, now=None):
    """Exact/name-in-utterance first. A deictic question can instead select the latest use."""
    if not enabled() or not (state_dir() / "projects.db").exists():
        return None
    query = unicodedata.normalize("NFC", query.strip())
    with _database() as db, db:
        db.execute("BEGIN")  # keep the selected task, paths and promises on one WAL snapshot
        rows = db.execute("SELECT * FROM projects ORDER BY updated DESC,id DESC").fetchall()
        matches = [r for r in rows if r["name"] in query]
        if matches:
            p = max(matches, key=lambda r: len(r["name"]))
        else:
            if query and not resume_intent(query):
                return None
            if "어제" in query:
                yesterday = (now or reminders.now_kst()).date() - dt.timedelta(days=1)
                rows = [r for r in rows if dt.datetime.fromtimestamp(r["updated"], reminders.KST).date() == yesterday]
            if re.search(r"보고서|파일|결과물", query):
                exported = {r[0] for r in db.execute("SELECT DISTINCT project_id FROM deliverables")}
                rows = [r for r in rows if r["id"] in exported]
            if not rows:
                return None
            p = rows[0]
        pid = p["id"]
        last = db.execute("""SELECT * FROM project_tasks WHERE project_id=?
                             ORDER BY updated DESC,rowid DESC LIMIT 1""", (pid,)).fetchone()
        if not last:
            return None
        if last["private"] and not private:
            return {"kind": "private"}
        data = {"project": p["name"], "domain": p["domain"], "task_id": last["task_id"],
                "status": last["status"], "summary": last["summary"], "deliverables": [], "promises": []}
        restamp = []
        for f in db.execute("""SELECT d.* FROM deliverables d JOIN project_tasks t USING(project_id,task_id)
                               WHERE project_id=? AND (t.private=0 OR ?) ORDER BY t.updated DESC,d.rowid DESC LIMIT 20""",
                            (pid, private)):
            try:
                cached = (f["size"], f["mtime_ns"], f["ino"], f["ctime_ns"]) if f["size"] >= 0 else None
                sha, stamp = _digest(Path(f["path"]), cached)
            except (OSError, ValueError):
                continue
            if sha is None:  # unchanged stat stamp: the last verdict (match or mismatch) still stands
                if f["verified"]:
                    data["deliverables"].append(f["path"])
                continue
            ok = sha == f["sha256"]  # new stamp (touched, restored, rewritten): hash once, remember the verdict
            if ok:
                data["deliverables"].append(f["path"])
            restamp.append((*stamp, int(ok), f["project_id"], f["task_id"], f["path"]))
        data["promises"] = [dict(r) for r in db.execute("""
            SELECT p.id,p.text,p.due FROM promises p JOIN project_tasks t
            ON p.project_id=t.project_id AND p.source_task_id=t.task_id
            WHERE p.project_id=? AND p.status='confirmed' AND (t.private=0 OR ?)
            ORDER BY p.due='',p.due,p.id LIMIT 20""", (pid, private))]
    if restamp:
        _restamp(restamp)
    return data


def _restamp(rows):
    """Best effort, after the read snapshot closed: a busy writer only costs the next lookup a re-hash."""
    try:
        with _database() as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("""UPDATE deliverables SET size=?,mtime_ns=?,ino=?,ctime_ns=?,verified=?
                              WHERE project_id=? AND task_id=? AND path=?""", rows)
    except (sqlite3.Error, OSError):  # busy, or the file check failed on this second open: answer anyway
        pass


def _reviews(db):
    for row in db.execute("""
            SELECT p.id,p.status,j.name AS project,p.source_task_id,p.text,p.due,p.reminder_id,t.private
            FROM promises p JOIN projects j ON j.id=p.project_id JOIN project_tasks t
            ON p.project_id=t.project_id AND p.source_task_id=t.task_id
            WHERE p.status IN ('pending','confirmed') ORDER BY p.id"""):
        item = dict(row)
        if item.pop("private"):
            reason = f"비공개 프로젝트 약속 #{row['id']}"
        else:
            reason = f"약속 #{row['id']} {row['text']}"
        item["reason"] = reason if row["due"] else ""
        item["digest"] = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        yield item


def review(req):
    """Local CLI over brain.sock only. A model reply or a task tag cannot take this path."""
    if not enabled():
        return {"error": "프로젝트 기능이 꺼져 있어요."}
    action = req.get("action")
    if not (state_dir() / "projects.db").exists():
        return {"items": []} if action == "list" else {"error": "약속이 없어요."}
    with _database() as db:
        if action == "list":
            return {"items": list(_reviews(db))}
        with db:
            db.execute("BEGIN IMMEDIATE")
            item = next((i for i in _reviews(db) if i["id"] == req.get("id") and i["digest"] == req.get("digest")), None)
            if not item:
                return {"error": "약속이 변경되었거나 이미 처리됐어요. 다시 확인해 주세요."}
            pid, current = item["id"], item["status"]
            target = {("pending", "confirm"): "confirmed", ("pending", "reject"): "rejected",
                      ("confirmed", "done"): "done"}.get((current, action))
            if current == "confirmed" and action == "confirm" and item["due"] and not item["reminder_id"]:
                target = "confirmed"  # explicit retry after a failed reminder registration
            if not target:
                return {"error": "현재 상태에서 처리할 수 없어요."}
            db.execute("UPDATE promises SET status=? WHERE id=?", (target, pid))
        # Only a committed confirmation may feed the existing reminder store.
        if target == "confirmed" and item["due"]:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute("SELECT 1 FROM promises WHERE id=? AND status=? AND reminder_id IS NULL",
                                  (pid, target)).fetchone():
                    return {"error": "이미 처리됐어요."}
                reminder, why = reminders.add(item["due"], item["reason"], source="work")
                if not reminder:
                    return {"error": "약속은 확정했지만 알림을 등록하지 못했어요. " + why}
                db.execute("UPDATE promises SET reminder_id=? WHERE id=?", (reminder["id"], pid))
        elif target == "done" and item["reminder_id"]:
            reminders.cancel(item["reminder_id"])
        return {"status": target}


def cli(argv, request):
    if not enabled():
        print("프로젝트 기능이 꺼져 있어요.")
        return 1
    if argv != ["list"] and not (len(argv) == 2 and argv[0] in ("confirm", "reject", "done")
                                 and re.fullmatch("[0-9]{1,18}", argv[1])):
        print("haetae brain promises list | confirm ID | reject ID | done ID")
        return 2
    try:
        res = next(request({"op": "promises", "action": "list"}, timeout=10))
        if "error" in res:
            print(res["error"])
            return 1
        for item in res["items"]:
            if argv[0] != "list" and item["id"] != int(argv[1]):
                continue
            print(json.dumps({k: v for k, v in item.items() if k != "digest"}, ensure_ascii=False))
            if argv[0] == "list":
                continue
            word = {"confirm": "확정", "reject": "거절", "done": "완료"}[argv[0]]
            if not sys.stdin.isatty() or not sys.stdout.isatty() or input(f"위 약속을 처리하려면 '{word}' 입력 > ") != word:
                return 1
            result = next(request({"op": "promises", "action": argv[0], "id": item["id"],
                                   "digest": item["digest"]}, timeout=10))
            print(result.get("error") or result["status"])
            return int("error" in result)
        if argv[0] == "list":
            if not res["items"]:
                print("대기 중이거나 남아 있는 약속이 없어요.")
            return 0
        print("해당 약속이 없어요.")
    except (OSError, EOFError, StopIteration):
        print("약속을 처리하지 못했어요. 데몬과 목록을 확인해 주세요.")
    return 1
