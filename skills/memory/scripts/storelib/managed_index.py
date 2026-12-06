"""Atomic, bounded transitions between embedding spaces."""

from __future__ import annotations

import datetime
import math
import os
import re
import shutil
import sqlite3
import struct

from schema_meta import MANAGED_EMBEDDING_MARKER_PREFIX


class ManagedIndexError(RuntimeError):
    """The requested managed index operation cannot safely proceed."""


SPACE_KEY = "managed_embedding_space"
BYTES_KEY = "managed_embedding_bytes"
MAX_ROWS = 50_000
MAX_STAGE_BYTES = 64 * 1024 * 1024
MAX_LOG_BYTES = 256 * 1024 * 1024
MAX_DIM = 16_384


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


def _snapshot(conn: sqlite3.Connection, vector_bytes: int):
    rows = []
    used = 0
    # Inspect lengths in SQLite before transferring potentially oversized values.
    sizes = conn.execute(
        "SELECT count(*), coalesce(sum(length(CAST(content AS BLOB))), 0), "
        "coalesce(max(length(CAST(content AS BLOB))), 0) "
        "FROM memory WHERE superseded_at IS NULL"
    ).fetchone()
    if (sizes[0] > MAX_ROWS or sizes[1] + sizes[0] * vector_bytes > MAX_STAGE_BYTES
            or sizes[2] > MAX_STAGE_BYTES):
        raise ManagedIndexError("managed rebuild exceeds the staging quota")
    for row in conn.execute(
        "SELECT id, content FROM memory WHERE superseded_at IS NULL ORDER BY id"
    ):
        ident, content = row[0], row[1]
        if not isinstance(ident, str) or not isinstance(content, str):
            raise ManagedIndexError("managed rebuild found invalid source data")
        used += len(ident.encode("utf-8")) + len(content.encode("utf-8")) + vector_bytes
        if len(rows) >= MAX_ROWS or used > MAX_STAGE_BYTES:
            raise ManagedIndexError("managed rebuild exceeds the staging quota")
        rows.append((ident, content))
    return rows, used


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


def rebuild(conn: sqlite3.Connection, *, target_dim: int, marker: str, managed: bool,
            embed_batch, bump_generation, vec_create_sql, batch_size: int,
            dry_run: bool = False, profile: str | None = None) -> int:
    """Stage packed float32 vectors outside the writer transaction, then swap atomically.

    The caller holds maintenance admission for this operation. Concurrent changes
    to live source rows or the active marker still cause a safe refusal.
    """
    if conn.in_transaction:
        raise ManagedIndexError("managed rebuild requires a clean connection")
    if (type(target_dim) is not int or not 0 < target_dim <= MAX_DIM
            or type(batch_size) is not int or not 0 < batch_size <= MAX_ROWS
            or not isinstance(marker, str) or not marker or len(marker) > 256
            or (managed and re.fullmatch(re.escape(MANAGED_EMBEDDING_MARKER_PREFIX) + r"[0-9a-f]{64}", marker) is None)):
        raise ManagedIndexError("invalid managed rebuild parameters")
    vector_bytes = target_dim * 4
    original_marker = space_marker(conn)
    rows, stage_bytes = _snapshot(conn, vector_bytes)
    # Estimate both old and replacement vectors plus page/index overhead for WAL.
    old_bytes = conn.execute("SELECT coalesce(sum(length(embedding)), 0) FROM memory").fetchone()[0]
    log_budget = 4 * (stage_bytes + old_bytes) + len(rows) * 1024 + 1024 * 1024
    if log_budget > MAX_LOG_BYTES:
        raise ManagedIndexError("managed rebuild exceeds the transaction log quota")
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    if db_path and shutil.disk_usage(os.path.dirname(os.path.abspath(db_path))).free < log_budget:
        raise ManagedIndexError("insufficient disk space for managed rebuild")
    if dry_run:
        return len(rows)
    staged = []
    for start in range(0, len(rows), batch_size):
        batch = rows[start:start + batch_size]
        vectors = embed_batch([content for _, content in batch])
        if not isinstance(vectors, (list, tuple)) or len(vectors) != len(batch):
            raise ManagedIndexError("managed embedder returned an incomplete batch")
        for vector in vectors:
            if not isinstance(vector, bytes) or len(vector) != vector_bytes:
                raise ManagedIndexError("managed embedder returned an invalid vector")
            if not all(math.isfinite(x[0]) for x in struct.iter_unpack("<f", vector)):
                raise ManagedIndexError("managed embedder returned a non-finite vector")
            staged.append(vector)

    if conn.in_transaction:
        raise ManagedIndexError("managed rebuild lost its clean connection")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if space_marker(conn) != original_marker:
            raise ManagedIndexError("managed rebuild source changed; retry")
        current, _ = _snapshot(conn, vector_bytes)
        if current != rows:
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
        conn.execute("UPDATE memory SET embedding=NULL, embedding_model=NULL, embedded_at=NULL "
                     "WHERE superseded_at IS NOT NULL")
        timestamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for (ident, _), vector in zip(rows, staged):
            conn.execute("UPDATE memory SET embedding=?, embedding_model=?, embedded_at=? WHERE id=?",
                         (vector, marker, timestamp, ident))
            if native:
                conn.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)", (vector, ident))
        if native:
            expected = {row[0]: vector for row, vector in zip(rows, staged)}
            seen = set()
            for vector, ident in conn.execute("SELECT embedding, memory_id FROM memory_vec"):
                if ident in seen or expected.get(ident) != vector:
                    raise ManagedIndexError("managed native vector index membership mismatch")
                seen.add(ident)
            if len(seen) != len(expected):
                raise ManagedIndexError("managed native vector index membership mismatch")
        bump_generation(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(rows)
