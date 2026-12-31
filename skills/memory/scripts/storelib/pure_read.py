"""Pure read of one memory record (issue #623), contract version 1.

This is the entry point for a resident reader (#634). ``store.py get`` may
migrate the store, repair a namespace or route to a hub. This read does none
of that:

- It returns the record that ``store.py get --id`` prints, or None when no row
  has the id. It keeps no record, so each call reads the current row.
- It changes no store file and leaves no ``-wal`` or ``-shm`` file. While it
  reads, it holds the usual lease file in ``.zmem-open-connections`` beside the
  store, so a restore waits for it.
- Each call has a cost that grows with the store, because it checks the whole
  store (``PRAGMA quick_check``). When a ``-wal`` or ``-journal`` file exists,
  usually because another process has the store open, or when the store changes
  during the read, it also copies the store to a private temporary folder and
  reads the copy. That is several times slower. It removes the copy before it
  returns. A caller that reads often must plan for this.
- It never uses the fleet path. ``ZMEM_REMOTE_URL`` has no effect on it.
- It raises ValueError only for another contract version, before it opens the
  store. It raises OSError, RuntimeError or sqlite3.Error when the store is
  missing, busy, damaged, a symbolic link, not on a local disk, too new or
  not yet migrated.
  None of these means "not found".
"""
from __future__ import annotations

import sqlite3

from storelib import schema
from storelib.readonly import open_readonly
from storelib.recall import memory_record
from storelib.rekey import assert_store_schema_compatible

PURE_READ_VERSION = 1


def pure_read_memory(memory_id: str, *, version: int) -> dict | None:
    """Return the record for ``memory_id`` without a change to the store.

    Like ``get``, it also returns superseded, invalidated and expired rows.
    It does not check access. Before the caller releases the record, it must
    check the ``namespace`` in that same record against its own caller.
    """
    if version != PURE_READ_VERSION:
        raise ValueError(
            f"unsupported pure-read version {version!r}; this store has "
            f"version {PURE_READ_VERSION}")
    path = schema.STORE_PATH
    if not path.is_file():
        raise FileNotFoundError(path)
    if path.is_symlink():  # SQLite keeps the -wal file beside the target
        raise RuntimeError(f"the store file {path} is a symbolic link")
    try:
        lease = schema._acquire_open_lease("pure-read")
    except ValueError as exc:  # the store is not on a local disk
        raise RuntimeError(str(exc)) from exc
    try:
        before = _file_state(path)
        if not before[-1]:
            # The direct read holds no lock. If the store changes during it,
            # its record or its error can come from two mixed states.
            try:
                record = _read(path, memory_id)
                if _file_state(path) == before:
                    return record
            except (OSError, RuntimeError, sqlite3.Error):
                if _file_state(path) == before:
                    raise
        return _read(path, memory_id, pin_snapshot=True, copy_quiet_wal=True)
    finally:
        schema._release_writer_lease(lease)


def _file_state(path) -> tuple:
    """What a commit of another process changes; the last item is "in use"."""
    info = path.stat()
    return info.st_mtime_ns, info.st_size, any(
        path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-journal"))


def _read(path, memory_id: str, **mode) -> dict | None:
    handle = open_readonly(path, **mode)
    try:
        conn = handle.conn
        conn.execute("BEGIN")
        assert_store_schema_compatible(conn, path)
        _require_migrated(conn)
        return memory_record(conn, memory_id)
    finally:
        handle.close()


def _require_migrated(conn) -> None:
    """Refuse an older store; the gate before this refuses a newer one."""
    stamp = conn.execute("SELECT value FROM meta WHERE key=?",
                         (schema.SCHEMA_VERSION_KEY,)).fetchone()
    if stamp is None or int(stamp[0]) < schema.SUPPORTED_SCHEMA_VERSION:
        raise RuntimeError(
            f"store schema version {stamp[0] if stamp else 'missing'} is older "
            f"than the supported {schema.SUPPORTED_SCHEMA_VERSION}; run any "
            "zmem command once to migrate, then retry")
