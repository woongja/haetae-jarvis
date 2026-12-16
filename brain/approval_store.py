"""One private inbox. Lock order: caller's task / graph / defer lock, then inbox.
Never call those subsystems from inside a transaction. Retire legacy files before publication.
"""
import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

TASK = re.compile(r"t-\d{8}-\d{6}(?:-\d{1,3})?", re.ASCII)
CHILD = re.compile(TASK.pattern + r"-[an]\d{1,3}", re.ASCII)
KINDS = {"commit", "site", "highrisk", "tool", "resume", "dev_merge", "steer", "app_commit"}
FINAL = {"approved", "denied", "expired", "used"}
ALREADY = "이미 처리됨"


class InboxError(ValueError):
    """Storage failure. Never substitute legacy decisions for an unreadable inbox."""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def short(aid):
    return digest(aid)[:6]


def issue_code(rows):
    reserved = {a.get("code") for a in rows.values()} | {a["short_id"] for a in rows.values()}
    spent = {a.get("spent") for a in rows.values()}
    for _ in range(100):
        code = f"{secrets.randbelow(10 ** 6):06d}"
        if code not in reserved and digest(code) not in spent:
            return code
    raise ValueError("cannot allocate approval code")


def insert(rows, item):
    aid = item["id"]
    if aid in rows:
        raise ValueError(ALREADY)
    taken = {a["short_id"] for a in rows.values()} | {a.get("code") for a in rows.values()} | {item.get("code")}
    handle = short(aid)
    while handle in taken:
        handle = secrets.token_hex(3)
    rows[aid] = {**item, "short_id": handle}
    return rows[aid]


def transition(item, status, now, via=None):
    """CAS under transaction(). Only an approved grant can be consumed."""
    old = item["status"]
    if not (old == "pending" and status in FINAL or old == "approved" and status == "used"):
        return False
    if item.get("code"):
        item["spent"] = digest(item["code"])
    item.update(status=status, code=None)
    item.pop("dispatch", None)
    item.get("outbox", {}).pop("code", None)
    if old == "pending":
        item["decided_at"] = now
        if via:
            item["approved_via"] = via
    if status == "used":
        item["used_at"] = now
    return True


def ttl(a):
    if a["kind"] == "watch":
        return 3600
    if a["kind"] == "app_commit":
        return 300          # L2a: the armed action itself lives 5 min (app_ctl.ARM_TTL_S)
    return 86400 if a["kind"] in ("task", "tool", "resume", "dev_merge") else 600


def prune_app_reviews(rows, now):
    for aid, item in list(rows.items()):
        if item["kind"] != "app_commit":
            continue
        if now - item.get("created", 0) > 7 * 86400:
            del rows[aid]
        elif "proposal" in item:
            # Pre-upgrade reviews disclosed the full window. Never reuse their approval.
            item.pop("proposal")
            item.pop("full_readback", None)
            if item["status"] == "pending":
                transition(item, "expired", now)
            elif item["status"] == "approved":
                item["status"] = "expired"


def expire(rows, now):
    prune_app_reviews(rows, now)
    for a in rows.values():
        if (a["status"] == "pending" and a["kind"] != "memory"
                and now - a["created"] > ttl(a)):
            transition(a, "expired", now)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _invalid_number(value):
    raise ValueError("invalid number")


def read_json(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("bad record")
    with path.open(encoding="utf-8") as f:
        return parse_json(f.read())


def parse_json(text):
    return json.loads(text, object_pairs_hook=_object, parse_constant=_invalid_number)


def valid_time(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _valid_outbox(box):
    return isinstance(box, dict) and all(
        isinstance(entry, dict) and entry.get("state") in ("pending", "sending", "failed")
        and type(entry.get("tries")) is int and type(entry.get("next_at")) in (int, float)
        for entry in box.values())


def _legacy(path, child):
    """Read-only compatibility reader for the previous release. Never import a grant."""
    aid = path.stem
    try:
        r = read_json(path)
        if not isinstance(r, dict) or r.get("id") != aid:
            raise ValueError
        st = r["status"]
        # Completed execution records need no migration. Older outbox and
        # retention entries can legitimately lack the approval timestamp.
        if not child and st in ("done", "failed", "timeout", "cancelled", "interrupted", "denied",
                               "expired", "login_required", "partial", "running", "awaiting_approval", "approval_ref"):
            return None
        if not child and st == "queued" and r.get("source") != "watch":
            return None
        if any(k in r for k in ("grant", "outbound", "spent", "dispatch")):
            raise ValueError
        if not isinstance(st, str) or not valid_time(r.get("created")):
            raise ValueError
        if (not _valid_outbox(r.get("outbox", {}))
                or any(type(r[k]) is not bool for k in ("code_unsent", "tainted", "strict_body", "sms_only")
                       if k in r)
                or r.get("sent_at") is not None and not valid_time(r["sent_at"])):
            raise ValueError
        if not child:
            if st == "queued" and r.get("source") == "watch":
                if (r.get("profile") != "private" or not isinstance(r.get("watch"), dict)
                        or not r["watch"].get("item") or not r["watch"].get("key")):
                    raise ValueError
                r = dict(r, kind="watch", status="pending")
            elif st == "needs_confirm":
                if (r.get("source") not in ("mail", "work", "user", "watch")
                        or not isinstance(r.get("body"), str) or "task_id" in r
                        or r.get("profile") not in ("web", "private", "browser", "app", "dev")):
                    raise ValueError
                r = dict(r, kind="task", status="pending")
            else:
                raise ValueError
        else:
            if r.get("task_id") != aid.rsplit("-", 1)[0]:
                raise ValueError
            if r["kind"] == "notice" and st in ("new", "sent"):
                return r
            if r["kind"] not in KINDS or st not in ("requested", "pending", *FINAL):
                raise ValueError
            if st == "requested":
                r.update(status="pending", dispatch=True)
            elif st == "approved":
                # Do not replay pre-upgrade grants on restart.
                r.update(status="expired", code=None)
            if st in ("requested", "pending"):
                required = {"site": "domain", "highrisk": "host", "steer": "text", "dev_merge": "repo"}
                field = required.get(r["kind"])
                if field and (not isinstance(r.get(field), str) or not r[field]):
                    raise ValueError
                if r["kind"] == "commit" and (type(r.get("amount")) is not int or r["amount"] < 0):
                    raise ValueError
            if r["kind"] == "tool" and st in ("requested", "pending"):
                if not all(isinstance(r.get(k), str) and r[k] for k in
                           ("tool", "tool_use_id", "input_sha256", "readback_sha256", "full_readback")):
                    raise ValueError
                import harness
                deferred = read_json(harness.defer_path(r["task_id"], path.parent.parent))
                if (not isinstance(deferred, dict) or deferred.get("status") != "pending" or deferred.get("approval_id") != aid
                        or not re.fullmatch("[a-f0-9]{64}", r["input_sha256"])
                        or r["readback_sha256"] != harness.readback_hash(r)
                        or r["readback_sha256"] != harness.readback_hash(deferred)
                        or deferred.get("readback_sha256") != r["readback_sha256"]):
                    raise ValueError
        if not isinstance(r["title"], str):
            raise ValueError
        if r.get("code") is not None and not re.fullmatch("[0-9]{6}", r["code"]):
            raise ValueError
        if type(r.get("code_tries", 0)) is not int or not 0 <= r.get("code_tries", 0) < 5:
            raise ValueError
        if r["status"] in FINAL:
            r["code"] = None
        json.dumps(r, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return r
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return {"id": aid, "kind": "invalid", "status": "expired", "created": 0, "code": None}


def legacy_rows(root):
    rows = {}
    for directory, pattern in ((root, TASK), (root / "approvals", CHILD)):
        if directory.is_symlink():
            raise InboxError("invalid legacy directory")   # scheduler catches InboxError
        for path in sorted(directory.glob("t-*.json")):
            if pattern.fullmatch(path.stem):
                item = _legacy(path, pattern is CHILD)
                if item:
                    insert(rows, item)
    return rows


def _write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def _retire_legacy(root, legacy):
    archive = root / "approvals.migrated"
    for aid, item in legacy.items():
        child = CHILD.fullmatch(aid)
        path = (root / "approvals" if child else root) / (aid + ".json")
        if child or item["kind"] == "invalid":
            # Preserve even malformed originals outside the old reader's glob.
            archive.mkdir(mode=0o700, exist_ok=True)
            if archive.is_symlink():
                raise ValueError("invalid migration directory")
            os.chmod(archive, 0o700)
            os.replace(path, archive / path.name)
            if child:
                continue
        # Keep the scheduler's ID reserved, with no live code or delivery queue.
        stub = {k: item[k] for k in ("id", "title", "model", "effort", "created") if k in item}
        stub.update(status="expired", code=None, migrated=True)
        _write(path, json.dumps(stub).encode())


def _validate_items(rows):
    seen = set()
    for aid, item in rows.items():
        if not isinstance(item, dict):
            raise ValueError("invalid approval item")
        kind, status = item.get("kind"), item.get("status")
        if (item.get("id") != aid or not isinstance(kind, str) or not isinstance(status, str)
                or kind not in KINDS | {"notice", "task", "memory", "watch", "invalid"}
                or status not in ({"new", "sent"} if kind == "notice" else FINAL | {"pending"})
                or kind == "invalid" and status != "expired"
                or kind in ("task", "watch") and not TASK.fullmatch(aid)
                or kind == "memory" and not re.fullmatch("q-[a-f0-9]{8}", aid)
                or kind in KINDS | {"notice"} and (not CHILD.fullmatch(aid) or item.get("task_id") != aid.rsplit("-", 1)[0])
                or status == "pending" and not valid_time(item.get("created"))
                or type(item.get("created", 0)) not in (int, float)
                or not _valid_outbox(item.get("outbox", {}))
                or item.get("code") is not None and not isinstance(item["code"], str)
                or item.get("spent") is not None and not isinstance(item["spent"], str)
                or item.get("outbound") is not None and not isinstance(item["outbound"], dict)
                or kind == "tool" and status == "pending" and not isinstance(item.get("tool"), str)
                or kind == "task" and not isinstance(item.get("title"), str)
                or kind == "task" and status == "approved" and not valid_time(item.get("decided_at"))
                or not isinstance(item.get("short_id"), str) or not re.fullmatch("[0-9a-f]{6}", item["short_id"])
                or item["short_id"] in seen):
            raise ValueError("invalid approval item")
        seen.add(item["short_id"])


def _read(path):
    data = read_json(path)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("items"), dict):
        raise ValueError("invalid approval inbox")
    _validate_items(data["items"])
    # A read must also be safe to serialize in a transaction (e.g. no lone surrogates).
    json.dumps(data["items"], ensure_ascii=False, allow_nan=False).encode()
    return data["items"]


def snapshot(root):
    """Atomic read for diagnostics. Only fall back before the first migration."""
    path = root / "inbox.json"
    if not path.exists() and not path.is_symlink() and not (root / ".inbox-migrated").exists():
        return legacy_rows(root)
    try:
        return _read(path)
    except json.JSONDecodeError as exc:
        raise InboxError(f"JSON 구문 오류 (행 {exc.lineno}, 열 {exc.colno})") from None
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        raise InboxError(reason) from None


@contextmanager
def _locked(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(root / ".inbox.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


@contextmanager
def transaction(root: Path):
    path = root / "inbox.json"
    marker = root / ".inbox-migrated"
    with _locked(root):
        rows = snapshot(root)
        before = json.dumps(rows, ensure_ascii=False, allow_nan=False) if path.exists() else None
        # Stage 6 left an empty marker and live originals. Retire those copies
        # once too, without ever merging their decisions back into the inbox.
        retire = not marker.exists() or marker.stat().st_size == 0
        legacy = rows.copy() if before is None else legacy_rows(root) if retire else {}
        yield rows
        after = json.dumps(rows, ensure_ascii=False, allow_nan=False)
        if before != after:
            _validate_items(rows)
        # inbox first, then retire the old files: a crash in between leaves both copies (the inbox wins),
        # never neither (final review 2026-12-15)
        if before != after:
            _write(path, ('{"version":1,"items":' + after + '}').encode())
        _retire_legacy(root, legacy)
        if retire:
            _write(marker, b"retired\n")


def _record_ids(root):
    """Keep references from reusing stale IDs even if no inbox bytes survive."""
    for path in root.glob("t-*.json"):
        tid = path.name.removesuffix(".defer.json") if path.name.endswith(".defer.json") else path.stem
        if not TASK.fullmatch(tid):
            continue
        try:
            rec = read_json(path)
        except (OSError, ValueError, RecursionError, OverflowError):
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("status") == "approval_ref" or rec.get("short_id") or rec.get("migrated"):
            yield tid
        for key in ("approval_id", "resume_approval"):
            aid = rec.get(key)
            if isinstance(aid, str) and (aid == tid or CHILD.fullmatch(aid) and aid.rsplit("-", 1)[0] == tid):
                yield aid


def repair(root, memory_ids=()):
    """Caller holds task and graph locks. Recover identifiers, never grants or outboxes."""
    path = root / "inbox.json"
    marker = root / ".inbox-migrated"
    with _locked(root):
        try:
            snapshot(root)
        except InboxError:
            pass
        else:
            raise ValueError("승인함이 정상이라 변경하지 않았어요.")

        raw = b""
        backup = None
        if path.exists() or path.is_symlink():
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                info = os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("안전하지 않은 승인함 파일이에요.")
                raw = f.read()
            # Preserve the exact bytes privately before atomically replacing the bad file.
            backup = root / ("inbox.json.bad-" + secrets.token_hex(8))
            _write(backup, raw)

        legacy = legacy_rows(root)
        ids = set(legacy) | set(memory_ids) | set(_record_ids(root))
        for p in (root / "approvals.migrated").glob("t-*.json"):
            if CHILD.fullmatch(p.stem):
                ids.add(p.stem)
        # Even a truncated document may still contain complete item keys and code digests.
        text = raw.decode("utf-8", errors="replace")
        keys = re.compile(r'"(' + CHILD.pattern + "|" + TASK.pattern + r'|q-[a-f0-9]{8})"\s*:\s*', re.ASCII)
        recovered = {}
        for match in keys.finditer(text):
            aid = match[1]
            ids.add(aid)
            try:
                item, _ = json.JSONDecoder().raw_decode(text, match.end())
            except (ValueError, RecursionError, OverflowError):
                continue
            if isinstance(item, dict):
                recovered[aid] = item
        rows = {}
        for aid in sorted(ids):
            old = recovered.get(aid, legacy.get(aid, {}))
            item = dict(id=aid, kind="invalid", status="expired", created=0, code=None)
            if TASK.fullmatch(aid):
                item.update(kind="task", title="만료된 승인 요청", model="-", effort="-")
            elif aid.startswith("q-"):
                item.update(kind="memory", title="기억 변경")
            if re.fullmatch("[0-9]{6}", str(old.get("code"))):
                item["spent"] = digest(str(old["code"]))
            elif re.fullmatch("[a-f0-9]{64}", str(old.get("spent"))):
                item["spent"] = old["spent"]
            insert(rows, item)
        _retire_legacy(root, legacy)
        _write(marker, b"retired\n")
        _write(path, json.dumps({"version": 1, "items": rows}).encode())
        return backup, len(rows)
