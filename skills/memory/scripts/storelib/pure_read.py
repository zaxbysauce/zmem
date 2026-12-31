"""Pure read of one memory record (issue #623), contract version 1.

This is the entry point for a resident reader (#634). ``store.py get`` may
migrate the store, repair a namespace or route to a hub. This read does none
of that:

- It returns the record that ``store.py get --id`` prints, or None when no row
  has the id. It keeps no copy, so each call reads the current row.
- It opens an existing store read-only. It writes no row, counter or ledger
  entry, and makes no reservation or acknowledgement. It holds the usual open
  lease while it reads, so a restore waits for it.
- It never uses the fleet path. ``ZMEM_REMOTE_URL`` has no effect on it.
- It does not check access. The caller must check the ``namespace`` of the
  returned record before it releases that record.
- It raises ValueError for another contract version, before it opens the store.
  It raises OSError, RuntimeError or sqlite3.Error when the store is missing,
  busy, incompatible or not yet migrated. None of these means "not found".
"""
from __future__ import annotations

import sqlite3

from storelib import schema
from storelib.recall import memory_record
from storelib.rekey import assert_store_schema_compatible

PURE_READ_VERSION = 1


def pure_read_memory(memory_id: str, *, version: int) -> dict | None:
    """Return the record for ``memory_id`` without an effect on the store."""
    if version != PURE_READ_VERSION:
        raise ValueError(
            f"unsupported pure-read version {version!r}; this store has "
            f"version {PURE_READ_VERSION}")
    path = schema.STORE_PATH
    if not path.is_file():
        raise FileNotFoundError(path)
    lease = schema._acquire_open_lease("pure-read")
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                               uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            assert_store_schema_compatible(conn, path)
            return memory_record(conn, memory_id)
        finally:
            conn.close()
    finally:
        schema._release_writer_lease(lease)
