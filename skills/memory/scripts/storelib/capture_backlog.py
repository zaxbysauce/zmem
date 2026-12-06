"""Durable local custody for automatic captures.

The sidecar is private to the current user, independent of the target writer
lock, and uses WAL/FULL with a finite busy budget. Process-crash durability
still depends on the filesystem and device honoring SQLite's sync requests.
Applied payloads are cleared after the authoritative receipt commits. New
successful replays roll the oldest applied history, never outstanding custody.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid

from embedding_runtime_dir import RuntimeDirectory
from storelib.generation import INCARNATION_KEY

MAX_PENDING = 1000
MAX_APPLIED = 128
MAX_DISCARDED = 4096
MAX_PAYLOAD_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_DB_BYTES = 48 * 1024 * 1024
WAL_CHECKPOINT_BYTES = 4 * 1024 * 1024
MAX_ATTEMPTS = 5
LEASE_SECONDS = 120.0
MAX_REPLAY = 32
BUSY_SECONDS = 0.5


class BacklogError(ValueError):
    """Admission or identity refused without durable acknowledgement."""


class BacklogPressure(BacklogError):
    """Recoverable queue capacity or storage pressure."""


class TerminalError(BacklogError):
    """An operation cannot proceed without operator intervention."""


class QuarantinedCapture(TerminalError):
    def __init__(self, op_id):
        self.op_id = op_id
        super().__init__("automatic capture requires operator retry")


def now():
    return time.time()


def _operation_id(value):
    if not isinstance(value, str):
        raise BacklogError("invalid capture operation ID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError):
        raise BacklogError("invalid capture operation ID") from None
    if str(parsed) != value:
        raise BacklogError("invalid capture operation ID")
    return value


def target_identity(conn):
    """Return the canonical target path and observed store incarnation.

    Call again inside the target write transaction before applying effects.
    In-memory, detached, or missing stores cannot hold durable custody.
    """
    rows = conn.execute("PRAGMA database_list").fetchall()
    matches = [row[2] for row in rows if row[1] == "main"]
    if len(matches) != 1 or not matches[0]:
        raise BacklogError("capture target is not a persistent SQLite store")
    path = os.path.normcase(os.path.realpath(os.path.abspath(matches[0])))
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode) or not info.st_ino:
        raise BacklogError("capture target identity is unavailable")
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (INCARNATION_KEY,)).fetchone()
    incarnation = row[0] if row else ""
    if not isinstance(incarnation, str) or len(incarnation) > 256:
        raise BacklogError("capture target incarnation is invalid")
    return {"path": path, "device": info.st_dev, "inode": info.st_ino,
            "incarnation": incarnation}


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise BacklogError("invalid capture payload") from None


def fingerprint(value):
    """SHA-256 of the canonical payload shared with target receipts."""
    raw, _ = _payload(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _payload(value):
    if not isinstance(value, dict):
        raise BacklogError("invalid capture payload")
    raw = _canonical(value)
    try:
        size = len(raw.encode("utf-8"))
    except UnicodeError:
        raise BacklogError("invalid capture payload") from None
    if size > MAX_PAYLOAD_BYTES:
        raise BacklogError("capture payload exceeds capacity")
    return raw, size


def _queue_directory(identity):
    path = identity["path"]
    key = hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]
    return Path(path).parent / (".capture-backlog-" + key)


def _check_regular(path):
    info = os.lstat(path)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise PermissionError("unsafe capture backlog file")
    if os.name != "nt" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise PermissionError("insecure capture backlog file")


def _check_windows_child(runtime, path):
    """Check a child's owner and DACL through the pinned runtime's Win32 API.

    The private directory has a protected inheritable user-only DACL. Child
    ACEs may therefore legitimately be inherited, unlike the directory's own
    explicit ACEs checked by RuntimeDirectory._check_security.
    """
    if os.name != "nt":
        return
    impl = runtime._impl
    c, w = impl.c, impl.w
    handle = impl._open(path, 0x00020000, share=7)  # READ_CONTROL
    try:
        owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
        result = impl.a.GetSecurityInfo(handle, 1, 5, c.byref(owner), None,
                                        c.byref(acl), None, c.byref(descriptor))
        if result:
            raise OSError(result, "GetSecurityInfo failed")
        try:
            if not owner.value or not impl.a.EqualSid(owner, impl.sid) or not acl.value:
                raise PermissionError("insecure capture backlog file ACL")
            info = (w.DWORD * 3)()
            if not impl.a.GetAclInformation(acl, c.byref(info), c.sizeof(info), 2):
                impl._error()
            if not info[0]:
                raise PermissionError("insecure capture backlog file ACL")
            for index in range(info[0]):
                ace = c.c_void_p()
                if not impl.a.GetAce(acl, index, c.byref(ace)):
                    impl._error()
                header = (c.c_ubyte * 4).from_address(ace.value)
                if header[0] != 0 or not impl.a.EqualSid(ace.value + 8, impl.sid):
                    raise PermissionError("insecure capture backlog file ACL")
        finally:
            impl.k.LocalFree(descriptor)
    finally:
        impl.k.CloseHandle(handle)


def _create_file(path):
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        _check_regular(path)
    else:
        try:
            if os.name != "nt":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        _check_regular(path)


def _bound_storage(db, path):
    """Bound each cooperating transaction and drain an over-threshold WAL.

    With spilling disabled, a transaction writes at most one WAL frame per
    database page. A writer can thus exceed the WAL threshold by at most one
    bounded database worth of frames, plus frame headers; the next writer must
    truncate successfully or refuse. Read-only status does not require this.
    """
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    if (not isinstance(page_size, int) or page_size < 512 or page_size > 65536
            or page_size & (page_size - 1)):
        raise BacklogError("invalid capture backlog page size")
    max_pages = MAX_DB_BYTES // page_size
    if max_pages < 1:
        raise BacklogPressure("capture backlog capacity exceeded")
    actual_limit = db.execute("PRAGMA max_page_count = %d" % max_pages).fetchone()[0]
    if actual_limit > max_pages:
        raise BacklogPressure("capture backlog database exceeds capacity")
    db.execute("PRAGMA cache_spill = OFF")
    db.execute("PRAGMA journal_size_limit = %d" % WAL_CHECKPOINT_BYTES)
    db.execute("PRAGMA wal_autocheckpoint = 1000")
    wal = Path(str(path) + "-wal")
    try:
        size = wal.stat().st_size
    except FileNotFoundError:
        size = 0
    if size >= WAL_CHECKPOINT_BYTES:
        busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if busy:
            raise BacklogPressure("capture backlog checkpoint busy")
        try:
            size = wal.stat().st_size
        except FileNotFoundError:
            size = 0
        if size >= WAL_CHECKPOINT_BYTES:
            raise BacklogPressure("capture backlog WAL exceeds capacity")


@contextlib.contextmanager
def _sidecar(identity, *, readonly=False, guard=False):
    directory = _queue_directory(identity)
    path = directory / "queue.sqlite3"
    ready = directory / "queue.ready"
    deadline = time.monotonic() + BUSY_SECONDS
    # RuntimeDirectory pins each component and validates the private owner ACL.
    # Its owner lock is nonblocking; contention gets a finite retry budget.
    while True:
        runtime = RuntimeDirectory(directory, create=not readonly, inherit_children=True,
                                   lock_existing=readonly)
        try:
            runtime.__enter__()
            try:
                initialized = os.path.lexists(ready)
                if initialized:
                    _check_regular(ready)
                    _check_windows_child(runtime, ready)
                if readonly or initialized:
                    _check_regular(path)
            except BaseException:
                runtime.__exit__(None, None, None)
                raise
            break
        except OSError as exc:
            contention = isinstance(exc, BlockingIOError) or getattr(exc, "winerror", None) in (32, 33, 158)
            # The directory or lock file may become visible before its creator
            # owns the lock and creates the database. Release before retrying.
            initializing = isinstance(exc, FileNotFoundError) and os.path.lexists(directory)
            remaining = deadline - time.monotonic()
            if not (contention or initializing) or remaining <= 0:
                if initializing:
                    if readonly and not os.path.lexists(ready):
                        yield None
                        return
                    raise BacklogPressure("capture backlog database or owner lock is missing") from None
                raise
            time.sleep(min(0.01, remaining))
    try:
        if guard and initialized:
            readonly = True
        if not readonly and not initialized:
            # This is the first shipped sidecar format. A queue without the
            # marker may have been interrupted before it could accept work.
            _create_file(path)
        _check_windows_child(runtime, path)
        for suffix in ("-wal", "-shm", "-journal"):
            candidate = Path(str(path) + suffix)
            if os.path.lexists(candidate):
                _check_regular(candidate)
                _check_windows_child(runtime, candidate)
        remaining = max(0.0, deadline - time.monotonic())
        database = path.as_uri() + "?mode=ro" if readonly else str(path)
        db = sqlite3.connect(database, uri=readonly, timeout=remaining, isolation_level=None)
        try:
            db.execute("PRAGMA busy_timeout = %d" % int(remaining * 1000))
            if initialized and not readonly:
                table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='captures'"
                ).fetchone()
                if table is None:
                    raise BacklogPressure("capture backlog schema is missing")
            if not readonly:
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise BacklogError("capture backlog WAL unavailable")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA secure_delete=ON")
                _bound_storage(db, path)
            if not initialized and not readonly:
                db.execute("""CREATE TABLE IF NOT EXISTS captures (
                    op_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    payload_hash TEXT NOT NULL, payload_bytes INTEGER NOT NULL, target TEXT NOT NULL,
                    version INTEGER NOT NULL, state TEXT NOT NULL,
                    attempts INTEGER NOT NULL, eligible REAL NOT NULL,
                    generation INTEGER NOT NULL, lease_until REAL,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    error_code TEXT
                )""")
                _create_file(ready)
            if not readonly:
                # Repeat the sync before every writable open. A process may
                # have died after the marker became visible but before fsync.
                with ready.open("r+b") as witness:
                    os.fsync(witness.fileno())
                runtime.sync_directory()
            if readonly and not initialized:
                # Only a partial first open can lack the schema and the marker.
                table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='captures'"
                ).fetchone()
                if table is None:
                    yield None
                    return
            yield db
        finally:
            db.close()
    finally:
        runtime.__exit__(None, None, None)


@contextlib.contextmanager
def _transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def _existing(db, op_id, payload, target):
    row = db.execute("SELECT payload_hash,target,state FROM captures WHERE op_id=?", (op_id,)).fetchone()
    if row is None:
        return False
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    if row[0] != digest or row[1] != target:
        raise BacklogError("capture operation identity conflict")
    state = row[2]
    if state == "quarantined":
        raise QuarantinedCapture(op_id)
    if state == "discarded":
        raise TerminalError("capture operation was explicitly discarded")
    if state not in {"pending", "leased", "applied"}:
        raise BacklogError("invalid capture backlog state")
    return state


def lookup(conn, op_id, payload, *, expected_identity=None):
    op_id = _operation_id(op_id)
    raw, _ = _payload(payload)
    identity = target_identity(conn)
    if expected_identity is not None and identity != expected_identity:
        raise BacklogError("capture target identity changed")
    if not os.path.lexists(_queue_directory(identity)):
        return False
    with _sidecar(identity, readonly=True) as db:
        return False if db is None else _existing(db, op_id, raw, _canonical(identity))


@contextlib.contextmanager
def direct_custody(conn, op_id, payload, target, *, include_active=False):
    """Serialize direct effects with admission of the same operation ID.

    The caller already has its target writer lock and prepared embedding.
    Admission only reads the target under this lock, so it never waits for
    a target writer while holding sidecar ownership.
    """
    raw, _ = _payload(payload)
    with _sidecar(target, guard=True) as db:
        if target_identity(conn) != target:
            raise TerminalError("capture target changed")
        state = _existing(db, op_id, raw, _canonical(target))
        if state == "applied":
            raise TerminalError("capture was already applied and its receipt is unavailable")
        yield (bool(state), lambda: _active_ids(db)) if include_active else bool(state)


def _active_ids(db):
    rows = db.execute("SELECT op_id FROM captures WHERE state NOT IN ('applied','discarded') LIMIT ?",
                      (MAX_PENDING + 1,)).fetchall()
    if len(rows) > MAX_PENDING:
        raise BacklogPressure("capture backlog active capacity exceeded")
    return {row[0] for row in rows}


@contextlib.contextmanager
def receipt_guard(conn, target):
    """Pin active operations while a target writer handles receipt retention."""
    with _sidecar(target, guard=True) as db:
        if target_identity(conn) != target:
            raise TerminalError("capture target changed")
        yield _active_ids(db)


def enqueue(conn, op_id, payload, *, expected_identity=None, applied=None, reserve=None):
    op_id = _operation_id(op_id)
    raw, size = _payload(payload)
    identity = target_identity(conn)
    if expected_identity is not None and identity != expected_identity:
        raise BacklogError("capture target identity changed")
    target = _canonical(identity)
    timestamp = now()
    with _sidecar(identity) as db:
        if target_identity(conn) != identity:
            raise TerminalError("capture target changed")
        if applied is not None:
            receipt = applied()
            if receipt is not None:
                return receipt
        with _transaction(db):
            state = _existing(db, op_id, raw, target)
            if state == "applied":
                raise TerminalError("capture was already applied and its receipt is unavailable")
            if state:
                return
            if reserve is not None:
                reserve(_active_ids(db))
            count, used = db.execute("SELECT count(*),coalesce(sum(payload_bytes),0) FROM captures WHERE state NOT IN ('applied','discarded')").fetchone()
            if count >= MAX_PENDING or used + size > MAX_TOTAL_BYTES:
                raise BacklogPressure("capture backlog capacity exceeded")
            db.execute("""INSERT INTO captures
                (op_id,payload,payload_hash,payload_bytes,target,version,state,attempts,eligible,
                 generation,lease_until,created,updated,error_code)
                VALUES (?,?,?,?,?,1,'pending',0,?,0,NULL,?,?,NULL)""",
                (op_id, raw, hashlib.sha256(raw.encode("utf-8")).hexdigest(), size,
                 target, timestamp, timestamp, timestamp))


def status(conn):
    identity = target_identity(conn)
    counts = dict.fromkeys(("pending", "leased", "quarantined", "applied", "discarded"), 0)
    empty = {"ok": True, "counts": counts, "items": []}
    if not os.path.lexists(_queue_directory(identity)):
        return empty
    with _sidecar(identity, readonly=True) as db:
        if db is None:
            return empty
        for state, count in db.execute("SELECT state,count(*) FROM captures GROUP BY state"):
            if state not in counts:
                raise BacklogError("invalid capture backlog state")
            counts[state] = count
        rows = db.execute("""SELECT op_id,state,attempts,eligible,lease_until,
                           created,updated,error_code,target = ? FROM captures
                           ORDER BY CASE state WHEN 'discarded' THEN 2 WHEN 'applied' THEN 1 ELSE 0 END,created,op_id
                           LIMIT ?""", (_canonical(identity), MAX_PENDING + MAX_APPLIED)).fetchall()
    keys = ("op_id", "state", "attempts", "eligible", "lease_until", "created", "updated", "error_code")
    return {"ok": True, "counts": counts, "items": [
        dict(zip(keys, row[:-1]), target_matches=bool(row[-1])) for row in rows
    ]}


def retry(conn, op_id):
    op_id = _operation_id(op_id)
    identity = target_identity(conn)
    with _sidecar(identity) as db:
        with _transaction(db):
            result = db.execute("""UPDATE captures SET state='pending',attempts=0,
                eligible=?,lease_until=NULL,updated=?,error_code=NULL
                WHERE op_id=? AND state='quarantined' AND target=?""",
                (now(), now(), op_id, _canonical(identity)))
            return result.rowcount == 1


def discard_stranded(conn, op_id):
    """Release quota only for a quarantined operation bound to another target."""
    op_id = _operation_id(op_id)
    identity = target_identity(conn)
    with _sidecar(identity) as db, _transaction(db):
        if target_identity(conn) != identity:
            raise TerminalError("capture target changed")
        result = db.execute(
            """UPDATE captures SET state='discarded', payload='', payload_bytes=0,
                lease_until=NULL, updated=?, error_code='discarded'
               WHERE op_id=? AND state='quarantined' AND target<>?""",
            (now(), op_id, _canonical(identity)),
        )
        if result.rowcount != 1:
            return False
        discarded = db.execute("SELECT count(*) FROM captures WHERE state='discarded'").fetchone()[0]
        if discarded > MAX_DISCARDED:
            raise BacklogPressure("discarded capture receipt capacity exceeded")
        return True


def _claim(identity):
    stamp = now()
    with _sidecar(identity) as db:
        with _transaction(db):
            # A crash can consume the final attempt after the effect commits.
            # Preserve the payload; operator retry rechecks the atomic receipt.
            db.execute("""UPDATE captures SET state='quarantined', lease_until=NULL,
                updated=?, error_code='attempt_limit' WHERE attempts>=? AND
                ((state='leased' AND lease_until<=?) OR state='pending')""",
                (stamp, MAX_ATTEMPTS, stamp))
            row = db.execute("""SELECT op_id,payload,payload_hash,target,version,generation,attempts
                FROM captures WHERE (state='pending' AND eligible<=?) OR
                (state='leased' AND lease_until<=?) ORDER BY created,op_id LIMIT 1""",
                (stamp, stamp)).fetchone()
            if row is None:
                return None
            op_id, payload, digest, target, version, generation, attempts = row
            generation += 1
            db.execute("""UPDATE captures SET state='leased',generation=?,attempts=?,
                lease_until=?,updated=? WHERE op_id=?""",
                (generation, attempts + 1, stamp + LEASE_SECONDS, stamp, op_id))
            return op_id, payload, digest, target, version, generation, attempts + 1


def acknowledge(identity, op_id, generation):
    with _sidecar(identity) as db:
        with _transaction(db):
            target = _canonical(identity)
            result = db.execute("""UPDATE captures SET state='applied',lease_until=NULL,
                payload='',payload_bytes=0,updated=?,error_code=NULL WHERE op_id=? AND state='leased' AND generation=?
                AND lease_until>? AND target=?""",
                (now(), op_id, generation, now(), target))
            if result.rowcount != 1:
                return False
            # Successful replay rolls the oldest applied digest history.
            # Every applied row had a committed receipt before acknowledgement;
            # outstanding and quarantined custody is never selected here.
            count = db.execute("SELECT count(*) FROM captures WHERE state='applied'").fetchone()[0]
            excess = count - MAX_APPLIED
            if excess > 0:
                db.execute("""DELETE FROM captures WHERE op_id IN
                    (SELECT op_id FROM captures WHERE state='applied'
                     ORDER BY updated,op_id LIMIT ?)""", (excess,))
            return True


def _failure(identity, op_id, generation, attempts, terminal):
    stamp = now()
    quarantine = terminal or attempts >= MAX_ATTEMPTS
    delay = 0 if quarantine or attempts <= 1 else 2 ** (attempts - 2)
    error_code = "terminal" if terminal else ("attempt_limit" if quarantine else "transient")
    with _sidecar(identity) as db:
        with _transaction(db):
            result = db.execute("""UPDATE captures SET state=?,lease_until=NULL,
                eligible=?,updated=?,error_code=? WHERE op_id=? AND state='leased' AND generation=?
                AND lease_until>?""",
                ("quarantined" if quarantine else "pending", stamp + delay, stamp,
                 error_code, op_id, generation, stamp))
            return result.rowcount == 1, quarantine


def replay_ready(conn):
    """Check for due work without creating a queue on an empty store."""
    identity = target_identity(conn)
    if not os.path.lexists(_queue_directory(identity)):
        return False
    stamp = now()
    with _sidecar(identity, readonly=True) as db:
        return db is not None and db.execute(
            """SELECT 1 FROM captures
               WHERE (state='pending' AND (eligible<=? OR attempts>=?))
                  OR (state='leased' AND lease_until<=?) LIMIT 1""",
            (stamp, MAX_ATTEMPTS, stamp),
        ).fetchone() is not None


def replay(conn, apply, limit=1):
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_REPLAY:
        raise BacklogError("invalid replay limit")
    identity = target_identity(conn)
    result = {"ok": True, "applied": 0, "deferred": 0, "quarantined": 0, "lost_lease": 0}
    for _ in range(limit):
        claimed = _claim(identity)
        if claimed is None:
            break
        op_id, raw, digest, bound, version, generation, attempts = claimed
        try:
            if version != 1 or bound != _canonical(identity):
                raise TerminalError("capture target identity mismatch")
            try:
                value = json.loads(raw)
                valid_payload = isinstance(value, dict) and fingerprint(value) == digest
            except (ValueError, TypeError, RecursionError):
                raise TerminalError("invalid capture record") from None
            if not valid_payload:
                raise TerminalError("invalid capture record")
            apply(conn, op_id, value, identity)
        except Exception as exc:
            moved, quarantined = _failure(identity, op_id, generation, attempts,
                                           isinstance(exc, TerminalError))
            if not moved:
                result["lost_lease"] += 1
            elif quarantined:
                result["quarantined"] += 1
            else:
                result["deferred"] += 1
            continue
        if acknowledge(identity, op_id, generation):
            result["applied"] += 1
        else:
            result["lost_lease"] += 1
    return result
