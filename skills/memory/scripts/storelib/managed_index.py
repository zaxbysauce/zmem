"""Atomic, bounded transitions between embedding spaces."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import math
import os
import re
import shutil
import sqlite3
import stat
import struct
import tempfile

from schema_meta import MANAGED_EMBEDDING_MARKER_PREFIX


class ManagedIndexError(RuntimeError):
    """The requested managed index operation cannot safely proceed."""


class ManagedEnrollmentError(ManagedIndexError):
    """An explicit empty-store enrollment refused before publication."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


SPACE_KEY = "managed_embedding_space"
BYTES_KEY = "managed_embedding_bytes"
MAX_ROWS = 50_000
MAX_STAGE_BYTES = 64 * 1024 * 1024
MAX_DIM = 16_384
_RETIRED_DIRTY = ("superseded_at IS NOT NULL AND "
                  "(embedding IS NOT NULL OR embedding_model IS NOT NULL OR embedded_at IS NOT NULL)")


def space_marker(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (SPACE_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: meta":
            return None
        raise
    return None if row is None else row[0]


def persisted_space_dim(conn: sqlite3.Connection) -> int | None:
    """Return a valid managed binding's width, or None for an unbound store."""
    try:
        rows = conn.execute("SELECT key, value FROM meta WHERE key IN (?, ?)",
                            (SPACE_KEY, BYTES_KEY)).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc) == "no such table: meta":
            return None
        raise
    values = dict(rows)
    if not values:
        return None
    marker, width = values.get(SPACE_KEY), values.get(BYTES_KEY)
    if (not isinstance(marker, str)
            or re.fullmatch(re.escape(MANAGED_EMBEDDING_MARKER_PREFIX) + r"[0-9a-f]{64}", marker) is None
            or not isinstance(width, str)
            or re.fullmatch(r"[1-9][0-9]{0,4}", width) is None):
        raise ManagedIndexError("invalid managed embedding metadata")
    vector_bytes = int(width)
    if vector_bytes % 4 or not 0 < vector_bytes <= MAX_DIM * 4:
        raise ManagedIndexError("invalid managed embedding metadata")
    return vector_bytes // 4


def require_space(conn: sqlite3.Connection, expected: str | None) -> None:
    actual = space_marker(conn)
    if expected != actual:
        raise ManagedIndexError(
            "embedding space does not match the managed index; use an explicit "
            "full rebuild before semantic access"
        )


def _source_stats(conn: sqlite3.Connection, vector_bytes: int):
    """Check sizes before transferring source text and estimate publication space."""
    utf16 = conn.execute("PRAGMA encoding").fetchone()[0].upper().startswith("UTF-16")
    # UTF-16 storage can occupy twice the UTF-8 bytes; a 2x bound prevents
    # unbounded transfer while allowing every row that can fit in UTF-8.
    transfer_limit = MAX_STAGE_BYTES * (2 if utf16 else 1)
    count, ids, content, invalid = conn.execute(
        "SELECT count(*), coalesce(sum(length(CAST(id AS BLOB))), 0), "
        "coalesce(sum(length(CAST(content AS BLOB))), 0), "
        "coalesce(sum(CASE WHEN typeof(id) != 'text' OR typeof(content) != 'text' "
        "OR length(CAST(id AS BLOB)) + length(CAST(content AS BLOB)) + ? > ? "
        "THEN 1 ELSE 0 END), 0) FROM memory WHERE superseded_at IS NULL",
        (vector_bytes, transfer_limit),
    ).fetchone()
    if invalid or (count and vector_bytes > MAX_STAGE_BYTES):
        raise ManagedIndexError("managed rebuild found invalid or oversized source data")
    old_bytes = conn.execute("SELECT coalesce(sum(length(embedding)), 0) FROM memory").fetchone()[0]
    retired_count, retired_bytes = conn.execute(
        "SELECT count(*), coalesce(sum(coalesce(length(CAST(id AS BLOB)), 0) + "
        "coalesce(length(CAST(content AS BLOB)), 0)), 0) FROM memory WHERE " + _RETIRED_DIRTY
    ).fetchone()
    publication = (4 * (ids + content + count * vector_bytes + old_bytes + retired_bytes)
                   + (count + retired_count) * 1024 + 1024 * 1024)
    # Include database pages, indexes and rollback journal for the private stage.
    # UTF-16 database bytes may expand when converted to UTF-8 in the spool.
    spool_ids = ids * (2 if utf16 else 1)
    staging = 4 * (spool_ids + count * (32 + vector_bytes + 128)) + 1024 * 1024
    return count, publication, staging


def _require_disk(path: str, working_bytes: int) -> None:
    headroom = max(64 * 1024 * 1024, (working_bytes + 9) // 10)
    try:
        free = shutil.disk_usage(path).free
    except OSError as exc:
        raise ManagedIndexError("could not check disk space for managed rebuild") from exc
    if free < working_bytes + headroom:
        raise ManagedIndexError("insufficient disk space for managed rebuild")


def _ordinary(path, *, directory=False):
    info = os.lstat(path)
    reparse = getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return not reparse and (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))


_STAGE_FILES = frozenset(("owner", "stage.sqlite", "stage.sqlite-journal", "stage.sqlite-wal", "stage.sqlite-shm"))


def _remove_stage(directory):
    if not _ordinary(directory, directory=True):
        raise ManagedIndexError("unsafe managed rebuild stage")
    names = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.name not in _STAGE_FILES:
                raise ManagedIndexError("unowned managed rebuild stage")
            names.add(entry.name)
    if names and "owner" not in names:
        raise ManagedIndexError("unowned managed rebuild stage")
    for name in names:
        if not _ordinary(os.path.join(directory, name)):
            raise ManagedIndexError("unsafe managed rebuild stage entry")
    for name in names - {"owner"}:
        os.unlink(os.path.join(directory, name))
    if "owner" in names:
        os.unlink(os.path.join(directory, "owner"))
    os.rmdir(directory)


@contextlib.contextmanager
def _store_lock(stage_parent, db_path):
    """Own and recover one persistent store's stage before disk admission."""
    from storelib import _sidecar_lock

    if _sidecar_lock is None:
        raise ManagedIndexError("managed rebuild lock support is unavailable")

    key = hashlib.sha256(os.fsencode(os.path.normcase(db_path))).hexdigest()
    prefix = os.path.join(stage_parent, "zmem-rebuild-" + key)
    lock_path, directory = prefix + ".lock", prefix + ".stage"
    fd = None
    locked = False
    try:
        if os.path.lexists(lock_path) and not _ordinary(lock_path):
            raise ManagedIndexError("unsafe managed rebuild lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode) or not _ordinary(lock_path):
            raise ManagedIndexError("unsafe managed rebuild lock")
        if not _sidecar_lock.try_lock_nb(fd):
            raise ManagedIndexError("managed rebuild already in progress")
        locked = True
        if os.path.lexists(directory):
            _remove_stage(directory)
        yield directory
    except (OSError, _sidecar_lock.LockError) as exc:
        raise ManagedIndexError("managed rebuild stage filesystem operation failed") from exc
    finally:
        if fd is not None:
            if locked:
                _sidecar_lock.unlock(fd)
            # The rebuild may already have committed; closing a lock descriptor
            # must not turn success into a false preservation report.
            with contextlib.suppress(OSError):
                os.close(fd)


@contextlib.contextmanager
def _create_store_stage(directory):
    try:
        os.mkdir(directory, 0o700)
        with open(os.path.join(directory, "owner"), "xb"):
            pass
        try:
            yield directory
        finally:
            _remove_stage(directory)
    except OSError as exc:
        raise ManagedIndexError("managed rebuild stage filesystem operation failed") from exc


def _digest(content: str) -> bytes:
    return hashlib.sha256(content.encode("utf-8")).digest()


def _index_document(conn, ident, content):
    """Bind the staged digest to both the raw row and its pointer identity."""
    raw = _digest(content)
    if (len(content) > 16384 or not content.startswith('{"date":')
            or '"logical_id":"knowledge:' not in content):
        return raw, content
    from storelib.knowledge import pointer_document
    ref = conn.execute(
        "SELECT substr(source_ref,1,512) FROM memory WHERE id=?", (ident,)
    ).fetchone()[0]
    document = pointer_document(content, ref)
    if document == content:
        return raw, content
    return hashlib.sha256(raw + _digest(document)).digest(), document


def _source_row(conn: sqlite3.Connection, ident: str, vector_bytes: int, transfer_limit: int):
    # These checks and the read share one SQLite read transaction. In UTF-16,
    # the transfer is bounded to at most twice the limit in database bytes;
    # canonical UTF-8 accounting below decides whether the row actually fits.
    size = conn.execute(
        "SELECT typeof(id), typeof(content), length(CAST(id AS BLOB)), "
        "length(CAST(content AS BLOB)) FROM memory "
        "WHERE id=? AND superseded_at IS NULL", (ident,),
    ).fetchone()
    if size is None or size[0] != "text" or size[1] != "text":
        raise ManagedIndexError("managed rebuild source changed; retry")
    if size[2] + size[3] + vector_bytes > transfer_limit:
        raise ManagedIndexError("managed rebuild exceeds the staging quota")
    content = conn.execute("SELECT content FROM memory WHERE id=?", (ident,)).fetchone()[0]
    used = len(ident.encode("utf-8")) + len(content.encode("utf-8")) + vector_bytes
    if used > MAX_STAGE_BYTES:
        raise ManagedIndexError("managed rebuild exceeds the staging quota")
    return content, used


def _install_guards(conn: sqlite3.Connection) -> None:
    condition = """(SELECT value FROM meta WHERE key='managed_embedding_space') IS NOT NULL
        AND NEW.embedding IS NOT NULL AND (
          NEW.embedding_model IS NOT (SELECT value FROM meta WHERE key='managed_embedding_space')
          OR typeof(NEW.embedding) != 'blob'
          OR length(NEW.embedding) IS NOT CAST((SELECT value FROM meta
               WHERE key='managed_embedding_bytes') AS INTEGER))"""
    for name, event in (("zmem_managed_embedding_insert", "INSERT"),
                        ("zmem_managed_embedding_update", "UPDATE OF embedding, embedding_model")):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.execute(f"CREATE TRIGGER {name} BEFORE {event} ON memory WHEN {condition} "
                     "BEGIN SELECT RAISE(ABORT, 'managed embedding space mismatch'); END")


def _baseline(conn, vector_bytes, batch_limit, stage_parent, db_path, dry_run, cleanup_stack,
              stage_directory):
    """Capture all source digests in one read snapshot, before inference."""
    stage = None
    conn.execute("BEGIN")
    try:
        original_marker = space_marker(conn)
        count, publication_bytes, staging_bytes = _source_stats(conn, vector_bytes)
        _require_disk(stage_parent, staging_bytes + (publication_bytes if db_path else 0))
        if not dry_run:
            if db_path:
                directory = cleanup_stack.enter_context(_create_store_stage(stage_directory))
            else:
                directory = cleanup_stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="zmem-rebuild-", dir=stage_parent))
            stage = cleanup_stack.enter_context(
                contextlib.closing(sqlite3.connect(os.path.join(directory, "stage.sqlite"))))
            stage.execute("PRAGMA cache_size=-1024")
            stage.execute("CREATE TABLE staged (id TEXT PRIMARY KEY COLLATE BINARY, "
                          "digest BLOB NOT NULL, vector BLOB)")
        # The SQL precheck bounds each row before decoding, including dry runs.
        staged_rows = staged_bytes = 0
        for ident, content in conn.execute(
            "SELECT id, content FROM memory WHERE superseded_at IS NULL ORDER BY id COLLATE BINARY"
        ):
            used = len(ident.encode("utf-8")) + len(content.encode("utf-8")) + vector_bytes
            if used > MAX_STAGE_BYTES:
                raise ManagedIndexError("managed rebuild exceeds the staging quota")
            if stage is not None:
                if staged_rows and (staged_rows >= batch_limit or staged_bytes + used > MAX_STAGE_BYTES):
                    stage.commit()
                    staged_rows = staged_bytes = 0
                digest, _ = _index_document(conn, ident, content)
                stage.execute("INSERT INTO staged(id, digest) VALUES (?, ?)", (ident, digest))
                staged_rows += 1
                staged_bytes += used
        if stage is not None:
            stage.commit()
        conn.commit()
        return original_marker, count, stage
    except (UnicodeError, sqlite3.OperationalError) as exc:
        conn.rollback()
        if isinstance(exc, UnicodeError) or "decode" in str(exc).lower():
            raise ManagedIndexError("managed rebuild found invalid source text") from exc
        raise
    except BaseException:
        conn.rollback()
        raise


def _next_stage(stage, after):
    # Finalize each keyset lookup before updating or committing the stage.
    if after is None:
        cursor = stage.execute("SELECT id, digest FROM staged ORDER BY id COLLATE BINARY LIMIT 1")
    else:
        cursor = stage.execute("SELECT id, digest FROM staged WHERE id > ? COLLATE BINARY "
                               "ORDER BY id COLLATE BINARY LIMIT 1", (after,))
    try:
        return cursor.fetchone()
    finally:
        cursor.close()


def _stage_vectors(conn, stage, vector_bytes, batch_limit, embed_batch, *, managed):
    """Commit each bounded inference batch privately, never in the live store."""
    utf16 = conn.execute("PRAGMA encoding").fetchone()[0].upper().startswith("UTF-16")
    transfer_limit = MAX_STAGE_BYTES * (2 if utf16 else 1)
    after = None
    while True:
        batch = []
        used_bytes = 0
        conn.execute("BEGIN")
        try:
            while len(batch) < batch_limit:
                saved = _next_stage(stage, after)
                if saved is None:
                    break
                ident, digest = saved
                content, used = _source_row(conn, ident, vector_bytes, transfer_limit)
                if batch and used_bytes + used > MAX_STAGE_BYTES:
                    del content
                    break
                current, document = _index_document(conn, ident, content)
                if current != digest:
                    raise ManagedIndexError("managed rebuild source changed; retry")
                batch.append((ident, document if managed else content))
                used_bytes += used
                after = ident
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        if not batch:
            break
        vectors = embed_batch([content for _, content in batch])
        if not isinstance(vectors, (list, tuple)) or len(vectors) != len(batch):
            raise ManagedIndexError("managed embedder returned an incomplete batch")
        for vector in vectors:
            if not isinstance(vector, bytes) or len(vector) != vector_bytes:
                raise ManagedIndexError("managed embedder returned an invalid vector")
            if not all(math.isfinite(x[0]) for x in struct.iter_unpack("<f", vector)):
                raise ManagedIndexError("managed embedder returned a non-finite vector")
        stage.executemany("UPDATE staged SET vector=? WHERE id=?",
                          ((vector, row[0]) for row, vector in zip(batch, vectors)))
        stage.commit()


def _has_native_index(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
    ).fetchone() is not None


def _enrollment_snapshot(conn, space):
    marker, width, profile, occupied = conn.execute(
        "SELECT (SELECT value FROM meta WHERE key=?), "
        "(SELECT value FROM meta WHERE key=?), "
        "(SELECT value FROM meta WHERE key='embedding_profile'), "
        "EXISTS(SELECT 1 FROM memory)",
        (SPACE_KEY, BYTES_KEY),
    ).fetchone()
    if (marker, width, profile) == (space.marker, str(space.dimensions * 4), "managed"):
        return "bound", profile
    if marker is not None or width is not None or occupied:
        return "rebuild_required", profile
    if _has_native_index(conn) and conn.execute("SELECT 1 FROM memory_vec LIMIT 1").fetchone():
        return "rebuild_required", profile
    return "required", profile


def enrollment_state(conn, space) -> str:
    """Describe store binding without activating the provider or writing metadata."""
    if conn.in_transaction:
        return _enrollment_snapshot(conn, space)[0]
    conn.execute("BEGIN")
    try:
        return _enrollment_snapshot(conn, space)[0]
    finally:
        conn.rollback()


def _replace_space_layout(conn, *, target_dim, marker, managed, profile, vec_create_sql):
    """Install the shared schema and metadata inside the caller's transaction."""
    native = _has_native_index(conn)
    if native:
        conn.execute("DROP TABLE memory_vec")
        conn.execute(vec_create_sql(target_dim))
    _install_guards(conn)
    if managed:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (SPACE_KEY, marker))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     (BYTES_KEY, str(target_dim * 4)))
    else:
        conn.execute("DELETE FROM meta WHERE key IN (?, ?)", (SPACE_KEY, BYTES_KEY))
    if profile is not None:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                     ("embedding_profile", profile))
    return native


def _require_current_provider(provider) -> None:
    from embed_profiles import get_env_raw
    from managed_provider import ProviderError, selected_embedding

    try:
        current = selected_embedding() if (get_env_raw() or "").strip().lower() == "managed" else None
    except ProviderError:
        current = None
    if current != provider:
        raise ManagedEnrollmentError("profile_changed", "managed provider changed; retry")


def enroll_empty(conn, provider) -> bool:
    """Bind a verified empty store once, with no row staging or inference."""
    from storelib.generation import bump_mutation_generation
    from storelib.schema import _vec0_create_sql

    if conn.in_transaction:
        raise ManagedEnrollmentError("transaction_active", "enrollment requires a clean connection")
    old_profile = conn.execute(
        "SELECT value FROM meta WHERE key='embedding_profile'"
    ).fetchone()
    try:
        conn.execute("BEGIN IMMEDIATE")
        state, profile = _enrollment_snapshot(conn, provider.space)
        if state == "rebuild_required":
            raise ManagedEnrollmentError(
                state, "this store needs a model-space migration; preview with reembed --all --dry-run"
            )
        _require_current_provider(provider)
        if state == "bound":
            conn.rollback()
            return False
        if profile != (old_profile[0] if old_profile else None):
            raise ManagedEnrollmentError("profile_changed", "store embedding profile changed; retry")
        _replace_space_layout(
            conn, target_dim=provider.space.dimensions, marker=provider.space.marker,
            managed=True, profile="managed", vec_create_sql=_vec0_create_sql,
        )
        bump_mutation_generation(conn)
        _require_current_provider(provider)
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    return True


def _publish(conn, stage, original_marker, count, vector_bytes, stage_parent, db_path,
             target_dim, marker, managed, profile, vec_create_sql, bump_generation, finish_stage):
    """Check the baseline and publish every active representation in one transaction."""
    if conn.in_transaction:
        raise ManagedIndexError("managed rebuild lost its clean connection")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if space_marker(conn) != original_marker:
            raise ManagedIndexError("managed rebuild source changed; retry")
        current_count, current_publication, _ = _source_stats(conn, vector_bytes)
        if current_count != count:
            raise ManagedIndexError("managed rebuild source changed; retry")
        if db_path:
            _require_disk(stage_parent, current_publication)
        # Keyed comparisons avoid relying on equal BINARY sort order between
        # source and spool databases with different text encodings.
        for ident, content in conn.execute(
            "SELECT id, content FROM memory WHERE superseded_at IS NULL"
        ):
            if len(ident.encode("utf-8")) + len(content.encode("utf-8")) + vector_bytes > MAX_STAGE_BYTES:
                raise ManagedIndexError("managed rebuild source changed; retry")
            saved = stage.execute("SELECT digest FROM staged WHERE id=?", (ident,)).fetchone()
            if saved is None or _index_document(conn, ident, content)[0] != saved[0]:
                raise ManagedIndexError("managed rebuild source changed; retry")
        native = _replace_space_layout(
            conn, target_dim=target_dim, marker=marker, managed=managed,
            profile=profile, vec_create_sql=vec_create_sql,
        )
        conn.execute("UPDATE memory SET embedding=NULL, embedding_model=NULL, embedded_at=NULL WHERE "
                     + _RETIRED_DIRTY)
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for ident, vector in stage.execute("SELECT id, vector FROM staged ORDER BY id COLLATE BINARY"):
            if vector is None:
                raise ManagedIndexError("managed rebuild has an incomplete stage")
            conn.execute("UPDATE memory SET embedding=?, embedding_model=?, embedded_at=? WHERE id=?",
                         (vector, marker, timestamp, ident))
            if native:
                conn.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)", (vector, ident))
        if native:
            stage.execute("CREATE TABLE verified (id TEXT PRIMARY KEY) WITHOUT ROWID")
            verified_count = 0
            for vector, ident in conn.execute("SELECT embedding, memory_id FROM memory_vec"):
                expected = stage.execute("SELECT vector FROM staged WHERE id=?", (ident,)).fetchone()
                if expected is None or expected[0] != vector:
                    raise ManagedIndexError("managed native vector index membership mismatch")
                added = stage.execute("INSERT OR IGNORE INTO verified VALUES (?)", (ident,)).rowcount
                if not added:
                    raise ManagedIndexError("managed native vector index membership mismatch")
                verified_count += 1
            if verified_count != count:
                raise ManagedIndexError("managed native vector index membership mismatch")
        bump_generation(conn)
        finish_stage()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def rebuild(conn: sqlite3.Connection, *, target_dim: int, marker: str, managed: bool,
            embed_batch, bump_generation, vec_create_sql, batch_size: int,
            dry_run: bool = False, profile: str | None = None) -> int:
    """Stage bounded batches privately, then publish the complete space atomically."""
    if conn.in_transaction:
        raise ManagedIndexError("managed rebuild requires a clean connection")
    if (type(target_dim) is not int or not 0 < target_dim <= MAX_DIM
            or type(batch_size) is not int or batch_size <= 0
            or not isinstance(marker, str) or not marker or len(marker) > 256
            or (managed and re.fullmatch(re.escape(MANAGED_EMBEDDING_MARKER_PREFIX) + r"[0-9a-f]{64}", marker) is None)):
        raise ManagedIndexError("invalid managed rebuild parameters")
    vector_bytes = target_dim * 4
    batch_limit = min(batch_size, MAX_ROWS, MAX_STAGE_BYTES // vector_bytes)
    if batch_limit < 1:
        raise ManagedIndexError("managed rebuild exceeds the staging quota")
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    if db_path:
        db_path = os.path.realpath(db_path)
    stage_parent = os.path.dirname(os.path.abspath(db_path)) if db_path else tempfile.gettempdir()
    cleanup_stack = contextlib.ExitStack()
    def cleanup_stage():
        try:
            cleanup_stack.close()
        except Exception as exc:
            raise ManagedIndexError("could not clean up managed rebuild stage") from exc

    lock = _store_lock(stage_parent, db_path) if db_path and not dry_run else contextlib.nullcontext(None)
    with lock as stage_directory:
        try:
            original_marker, count, stage = _baseline(
                conn, vector_bytes, batch_limit, stage_parent, db_path, dry_run, cleanup_stack,
                stage_directory)
            if dry_run:
                return count
            _stage_vectors(conn, stage, vector_bytes, batch_limit, embed_batch, managed=managed)
            _publish(conn, stage, original_marker, count, vector_bytes, stage_parent, db_path,
                     target_dim, marker, managed, profile, vec_create_sql, bump_generation, cleanup_stage)
            return count
        except BaseException as operation_error:
            try:
                cleanup_stage()
            except ManagedIndexError as cleanup_error:
                if isinstance(operation_error, Exception):
                    raise ManagedIndexError("managed rebuild operation and stage cleanup both failed") from (
                        ExceptionGroup("Managed rebuild failures", [operation_error, cleanup_error])
                    )
                operation_error.add_note("managed rebuild stage cleanup also failed")
            if isinstance(operation_error, OSError):
                raise ManagedIndexError("managed rebuild filesystem operation failed") from operation_error
            raise
