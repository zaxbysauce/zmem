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
import struct
import tempfile

from schema_meta import MANAGED_EMBEDDING_MARKER_PREFIX


class ManagedIndexError(RuntimeError):
    """The requested managed index operation cannot safely proceed."""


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
    if utf16:
        ids, content, retired_bytes = ids * 2, content * 2, retired_bytes * 2
    publication = (4 * (ids + content + count * vector_bytes + old_bytes + retired_bytes)
                   + (count + retired_count) * 1024 + 1024 * 1024)
    # Include database pages, indexes and rollback journal for the private stage.
    staging = 4 * (ids + count * (32 + vector_bytes + 128)) + 1024 * 1024
    return count, publication, staging


def _require_disk(path: str, working_bytes: int) -> None:
    headroom = max(64 * 1024 * 1024, (working_bytes + 9) // 10)
    if shutil.disk_usage(path).free < working_bytes + headroom:
        raise ManagedIndexError("insufficient disk space for managed rebuild")


def _digest(content: str) -> bytes:
    return hashlib.sha256(content.encode("utf-8")).digest()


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


def _baseline(conn, vector_bytes, batch_limit, stage_parent, db_path, dry_run, cleanup_stack):
    """Capture all source digests in one read snapshot, before inference."""
    stage = None
    conn.execute("BEGIN")
    try:
        original_marker = space_marker(conn)
        count, publication_bytes, staging_bytes = _source_stats(conn, vector_bytes)
        _require_disk(stage_parent, staging_bytes + (publication_bytes if db_path else 0))
        utf16 = conn.execute("PRAGMA encoding").fetchone()[0].upper().startswith("UTF-16")
        if not dry_run:
            directory = cleanup_stack.enter_context(
                tempfile.TemporaryDirectory(prefix="zmem-rebuild-", dir=stage_parent))
            stage = cleanup_stack.enter_context(
                contextlib.closing(sqlite3.connect(os.path.join(directory, "stage.sqlite"))))
            stage.execute("PRAGMA cache_size=-1024")
            stage.execute("CREATE TABLE staged (id TEXT PRIMARY KEY COLLATE BINARY, "
                          "digest BLOB NOT NULL, vector BLOB)")
        # UTF-16 rows need an exact UTF-8 check even in dry-run mode. The SQL
        # precheck bounded the transfer before this scan starts.
        if stage is not None or utf16:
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
                    stage.execute("INSERT INTO staged(id, digest) VALUES (?, ?)", (ident, _digest(content)))
                    staged_rows += 1
                    staged_bytes += used
        if stage is not None:
            stage.commit()
        conn.commit()
        return original_marker, count, stage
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


def _stage_vectors(conn, stage, vector_bytes, batch_limit, embed_batch):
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
                if _digest(content) != digest:
                    raise ManagedIndexError("managed rebuild source changed; retry")
                batch.append((ident, content))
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


def _publish(conn, stage, original_marker, count, vector_bytes, stage_parent, db_path,
             target_dim, marker, managed, profile, vec_create_sql, bump_generation, cleanup_stage):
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
            if saved is None or _digest(content) != saved[0]:
                raise ManagedIndexError("managed rebuild source changed; retry")
        native = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                              "AND name='memory_vec'").fetchone() is not None
        if native:
            conn.execute("DROP TABLE memory_vec")
            conn.execute(vec_create_sql(target_dim))
        _install_guards(conn)
        if managed:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (SPACE_KEY, marker))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (BYTES_KEY, str(vector_bytes)))
        else:
            conn.execute("DELETE FROM meta WHERE key IN (?, ?)", (SPACE_KEY, BYTES_KEY))
        if profile is not None:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                         ("embedding_profile", profile))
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
        cleanup_stage()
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
    stage_parent = os.path.dirname(os.path.abspath(db_path)) if db_path else tempfile.gettempdir()
    cleanup_stack = contextlib.ExitStack()
    def cleanup_stage():
        try:
            cleanup_stack.close()
        except Exception as exc:
            raise ManagedIndexError("could not clean up managed rebuild stage") from exc

    try:
        original_marker, count, stage = _baseline(
            conn, vector_bytes, batch_limit, stage_parent, db_path, dry_run, cleanup_stack)
        if dry_run:
            return count
        _stage_vectors(conn, stage, vector_bytes, batch_limit, embed_batch)
        _publish(conn, stage, original_marker, count, vector_bytes, stage_parent, db_path,
                 target_dim, marker, managed, profile, vec_create_sql, bump_generation, cleanup_stage)
        return count
    except BaseException as operation_error:
        try:
            cleanup_stage()
        except ManagedIndexError as cleanup_error:
            raise operation_error from cleanup_error
        raise
