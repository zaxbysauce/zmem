"""Bounded, resumable FTS5 maintenance and read-only status reporting."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

_FTS_SHADOW_TABLES = (
    "memory_fts_config", "memory_fts_data", "memory_fts_docsize", "memory_fts_idx"
)


def _shadow_sizes(conn: sqlite3.Connection) -> tuple[int, int, int, int]:
    """Return shadow rows, stored bytes, non-empty segments, active index bytes."""
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if not set(_FTS_SHADOW_TABLES).issubset(names):
        raise sqlite3.OperationalError("FTS5 shadow tables are unavailable")
    row = conn.execute(
        "SELECT (SELECT count(*) FROM memory_fts_data) + "
        "(SELECT count(*) FROM memory_fts_idx) + "
        "(SELECT count(*) FROM memory_fts_docsize), "
        "(SELECT COALESCE(sum(length(block)),0) FROM memory_fts_data) + "
        "(SELECT COALESCE(sum(length(CAST(term AS BLOB))),0) FROM memory_fts_idx) + "
        "(SELECT COALESCE(sum(length(sz)),0) FROM memory_fts_docsize), "
        "(SELECT count(DISTINCT segid) FROM memory_fts_idx), "
        "(SELECT COALESCE(sum(length(block)),0) FROM memory_fts_data WHERE id>10)"
    ).fetchone()
    return tuple(int(v or 0) for v in row)


def _segment_state(conn: sqlite3.Connection) -> tuple[int, bool]:
    """Read segment count and persisted-merge indicator from FTS structure."""
    index_info = conn.execute("PRAGMA table_info(memory_fts_idx)").fetchall()
    names = {row[1] for row in index_info}
    if "segid" not in names:
        raise sqlite3.OperationalError("FTS5 segment index is unreadable")
    segment_ids = {int(row[0]) for row in conn.execute(
        "SELECT DISTINCT segid FROM memory_fts_idx WHERE segid IS NOT NULL")}
    row = conn.execute(
        "SELECT block FROM memory_fts_data WHERE id=10").fetchone()
    if row is None or not isinstance(row[0], (bytes, bytearray)):
        raise sqlite3.OperationalError("FTS5 structure record is unreadable")
    data = bytes(row[0])
    # The empty-index structure record contains the four-byte version header
    # and one byte each for the (zero) level, segment, and level-0 counts.
    if len(data) < 7:
        raise sqlite3.OperationalError("FTS5 structure record is truncated")

    def read_varint(offset: int) -> tuple[int, int]:
        value = 0
        for _ in range(9):
            if offset >= len(data):
                raise ValueError("truncated FTS5 structure varint")
            byte = data[offset]
            offset += 1
            if byte < 0x80:
                return (value << 7) | byte, offset
            value = (value << 7) | (byte & 0x7f)
        if offset >= len(data):
            raise ValueError("truncated FTS5 structure varint")
        return (value << 8) | data[offset], offset + 1

    try:
        offset = 4
        _levels, offset = read_varint(offset)
        total, offset = read_varint(offset)
        _level0, offset = read_varint(offset)
        if total > 1_000_000 or len(segment_ids) > 1_000_000:
            raise ValueError("FTS5 segment count exceeds safe bound")
        segments = 0
        merge_started = False
        for _ in range(_levels):
            n_merge, offset = read_varint(offset)
            n_segment, offset = read_varint(offset)
            if n_merge:
                merge_started = True
            segments += n_segment
            for _ in range(n_segment):
                _segid, offset = read_varint(offset)
                _first, offset = read_varint(offset)
                _last, offset = read_varint(offset)
        if segments < total:
            raise ValueError("FTS5 structure segment count is inconsistent")
        return len(segment_ids), merge_started
    except (IndexError, ValueError) as exc:
        raise sqlite3.OperationalError(
            "FTS5 structure record is uninterpretable") from exc


def _file_size(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA database_list").fetchone()
    if not row or len(row) < 3 or not row[2]:
        return 0
    try:
        return Path(row[2]).stat().st_size
    except OSError:
        return 0


def _index_bytes(conn: sqlite3.Connection) -> int:
    return _shadow_sizes(conn)[3]


def preview(conn: sqlite3.Connection) -> dict:
    """Return a read-only summary; opaque merge estimates stay explicitly unknown."""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    rows, shadow_bytes, segments, active_bytes = _shadow_sizes(conn)
    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    unknown = ["estimated_merge_pages", "active_reader_count", "merge_started"]
    return {
        "ok": True,
        "mode": "preview",
        "actions": ["merge", "status"],
        "index": {"page_size": page_size, "page_count": page_count,
                  "shadow_rows": rows, "shadow_bytes": shadow_bytes,
                  "segments": segments, "active_index_bytes": active_bytes},
        "estimated_work": {"status": "unknown", "pages": None},
        "free_space": {"free_pages": free_pages,
                       "bytes": free_pages * page_size},
        "readers": {"journal_mode": journal_mode,
                    "busy_timeout_ms": busy_timeout,
                    "lock_probe": "not_run"},
        "unknown": unknown,
    }


def merge_slice(conn: sqlite3.Connection, budget_pages: int) -> dict:
    """Run one FTS5 merge slice and report total_changes-based work."""
    if type(budget_pages) is not int or budget_pages <= 0:
        raise ValueError("budget_pages must be a positive integer")
    budget = budget_pages
    if budget > 1_000_000:
        raise ValueError("budget_pages exceeds the maximum of 1000000")
    started = time.perf_counter()
    before_bytes = _index_bytes(conn)
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    changes_before = conn.total_changes
    try:
        segments_before, merge_started = _segment_state(conn)
        if segments_before <= 1 and not merge_started:
            # A converged index, including a truly empty one, needs no FTS5
            # command. In particular, do not turn status confirmation into a
            # write just to receive a no-op counter.
            merge_changes = 0
            did_merge = False
            segments_after = segments_before
            merge_started_after = False
        else:
            command_budget = budget if merge_started else -budget
            conn.execute(
                "INSERT INTO memory_fts(memory_fts, rank) VALUES('merge', ?)",
                (command_budget,),
            )
            merge_changes = conn.total_changes - changes_before
            if merge_changes < 0:
                raise sqlite3.DatabaseError(
                    "FTS5 merge change counter regressed")
            did_merge = merge_changes >= 2
            segments_after, merge_started_after = _segment_state(conn)
            # A positive FTS5 merge is eligible only when usermerge criteria
            # are met or a prior merge is in progress. If it reports no work
            # while multiple segments remain, re-kick once with -N: per FTS5
            # semantics, a total_changes delta below two means the positive
            # command did not merge any b-trees, so the retry does not spend
            # the page budget twice. Both operations stay in this transaction.
            if (command_budget > 0 and merge_changes < 2
                    and segments_after > 1):
                retry_changes_before = conn.total_changes
                conn.execute(
                    "INSERT INTO memory_fts(memory_fts, rank) VALUES('merge', ?)",
                    (-budget,),
                )
                retry_changes = conn.total_changes - retry_changes_before
                if retry_changes < 0:
                    raise sqlite3.DatabaseError(
                        "FTS5 merge change counter regressed")
                # Keep the receipt tied to a single merge statement. Two
                # separate no-op counters must never add up to reported work.
                merge_changes = retry_changes
                did_merge = did_merge or retry_changes >= 2
                segments_after, merge_started_after = _segment_state(conn)
        if did_merge:
            from storelib import generation
            generation.bump_mutation_generation(conn)
        if own_transaction:
            conn.commit()
    except BaseException:
        if own_transaction:
            conn.rollback()
        raise
    after_bytes = _index_bytes(conn)
    work_remaining = ("converged" if segments_after <= 1
                      and not merge_started_after else "pending")
    return {
        "ok": True,
        "mode": "merge",
        "budget_pages": budget_pages,
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
        "active_index_bytes_before": before_bytes,
        "active_index_bytes_after": after_bytes,
        "merge_changes": int(merge_changes),
        "work_remaining": work_remaining,
        "next_action": ("No merge work remains; run --status to confirm."
                        if work_remaining == "converged" else
                        "Run another --confirm slice with a positive page budget."),
        "busy": False,
    }


def status(conn: sqlite3.Connection) -> dict:
    """Report structural convergence, never infer it from byte shrinkage."""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    active_bytes = _index_bytes(conn)
    file_size = _file_size(conn)
    segments, _merge_started = _segment_state(conn)
    work_remaining = ("converged" if segments <= 1 and not _merge_started
                      else "pending")
    return {
        "ok": True,
        "mode": "status",
        "converged": segments <= 1 and not _merge_started,
        "active_index_bytes": active_bytes,
        "free_pages": free_pages,
        "file_size": file_size,
        "work_remaining": work_remaining,
    }
