"""Durable SQLite receipts for reserved delivery acknowledgements.

The delivery-state lock must be held by the caller while choosing entries or
clearing a scope. The receipt and counters share a single SQLite transaction.
Active receipts are an authoritative delivery overlay, not a cache waiting for
publication to a filesystem segment.
"""

import json

from storelib.schema import now_iso


def ensure_table(conn):
    """Install the additive, versioned receipt table in the caller's transaction."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reservation_receipt_v1 (
            reservation_id TEXT PRIMARY KEY,
            session_key TEXT NOT NULL,
            entries_json TEXT NOT NULL,
            ingested_at REAL NOT NULL,
            cleared INTEGER NOT NULL DEFAULT 0 CHECK (cleared IN (0, 1))
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS reservation_receipt_v1_active
        ON reservation_receipt_v1(session_key, cleared, ingested_at)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reservation_scope_fence_v1 (
            session_key TEXT PRIMARY KEY,
            cleared_at REAL NOT NULL,
            ended_at REAL
        )
    """)


def find(conn, reservation_id):
    """Find a committed receipt, including one whose sidecar was reaped."""
    if not _table_exists(conn):
        return None
    row = conn.execute(
        "SELECT session_key, entries_json, cleared FROM reservation_receipt_v1 "
        "WHERE reservation_id=?", (reservation_id,)
    ).fetchone()
    if row is None:
        return None
    return row[0], json.loads(row[1]), bool(row[2])


def commit(conn, reservation_id, session_key, entries, ingested_at):
    """Atomically save the admitted entries and credit each eligible ID once.

    A duplicate returns the original entries and does not credit again. The
    caller must supply a dedicated connection without an open transaction.
    """
    if conn.in_transaction:
        raise RuntimeError("reservation receipt requires a clean connection")
    try:
        # The normal store connection uses NORMAL, which permits a committed
        # WAL transaction to disappear after power loss.  A receipt is the
        # recovery source for a delivered event, so use FULL for this writer.
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        ensure_table(conn)
        existing = conn.execute(
            "SELECT session_key, entries_json, cleared FROM reservation_receipt_v1 "
            "WHERE reservation_id=?", (reservation_id,)
        ).fetchone()
        if existing is not None:
            if existing[0] != session_key:
                raise ValueError("reservation receipt scope mismatch")
            result = (json.loads(existing[1]), bool(existing[2]), True)
        else:
            payload = json.dumps(entries, separators=(",", ":"))
            conn.execute(
                "INSERT INTO reservation_receipt_v1 "
                "(reservation_id, session_key, entries_json, ingested_at) VALUES (?, ?, ?, ?)",
                (reservation_id, session_key, payload, ingested_at),
            )
            ids = sorted({entry["id"] for entry in entries
                          if entry.get("bump_eligible", True)})
            if ids:
                timestamp = now_iso()
                conn.executemany(
                    "UPDATE memory SET surfaced_count=surfaced_count+1, "
                    "last_surfaced=? WHERE id=?",
                    [(timestamp, memory_id) for memory_id in ids],
                )
            result = (entries, False, False)
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise


def _table_exists(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("reservation_receipt_v1",),
    ).fetchone() is not None


def active_entries(conn, session_key, now, window_s):
    """Read active receipt entry lists without creating or changing a table."""
    if not _table_exists(conn):
        return []
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT entries_json FROM reservation_receipt_v1 "
        "WHERE session_key=? AND cleared=0 AND ingested_at>=? ORDER BY rowid",
        (session_key, now - window_s),
    )]


def scope_fence(conn, session_key):
    """Return the last clear and terminal times for this scope."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        ("reservation_scope_fence_v1",),
    ).fetchone()
    if not exists:
        return None, None
    row = conn.execute("SELECT cleared_at, ended_at FROM reservation_scope_fence_v1 "
                       "WHERE session_key=?", (session_key,)).fetchone()
    return tuple(row) if row is not None else (None, None)


def clear_scope(conn, session_key, cleared_at, *, terminal=False):
    """Deactivate this scope's overlay, retaining receipts for duplicate ACKs."""
    if conn.in_transaction:
        raise RuntimeError("reservation receipt requires a clean connection")
    try:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        ensure_table(conn)
        conn.execute("UPDATE reservation_receipt_v1 SET cleared=1, entries_json='[]' "
                     "WHERE session_key=? AND cleared=0", (session_key,))
        conn.execute(
            "INSERT INTO reservation_scope_fence_v1(session_key, cleared_at, ended_at) VALUES (?, ?, ?) "
            "ON CONFLICT(session_key) DO UPDATE SET cleared_at=max(cleared_at, excluded.cleared_at), "
            "ended_at=CASE WHEN excluded.ended_at IS NULL THEN ended_at "
            "ELSE max(coalesce(ended_at, excluded.ended_at), excluded.ended_at) END",
            (session_key, cleared_at, cleared_at if terminal else None),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
