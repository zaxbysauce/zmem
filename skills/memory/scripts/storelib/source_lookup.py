"""Bounded committed-state probes for capture and provider source lookups."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG
import subprocess
import sys
from threading import Thread
from time import monotonic


_BUSY_SECONDS = 0.05
_QUERY_SECONDS = 0.25
_WORKER_SECONDS = 0.75
_PRESENT = 10
_ABSENT = 11
_UNAVAILABLE = 1


def source_exists(conn: sqlite3.Connection, *, namespace: str,
                  source_ref: str) -> bool:
    """Return whether a live memory has this source in ``namespace``.

    Capture adapters can check this through ``store.py`` without opening
    SQLite themselves. Any live memory type counts in the requested namespace.
    """
    row = conn.execute(
        "SELECT 1 FROM memory WHERE namespace = ? AND source_ref = ? "
        "AND superseded_at IS NULL LIMIT 1",
        (namespace, source_ref),
    ).fetchone()
    return row is not None


def source_ref_exists(conn: sqlite3.Connection, *, source_ref: str,
                      namespace: str | None = None) -> bool:
    """Find live lessons, optionally restricted to a reflection namespace.

    Provider pre-verification accepts a lesson from any namespace. Stop
    reflection supplies its own namespace so another project cannot silence
    a local prompt. Non-lesson rows never count in either case.
    """
    query = (
        "SELECT 1 FROM memory WHERE type = 'lesson' AND source_ref = ? "
        "AND superseded_at IS NULL"
    )
    params = (source_ref,)
    if namespace is not None:
        query += " AND namespace = ?"
        params += (namespace,)
    return conn.execute(query + " LIMIT 1", params).fetchone() is not None


def _sidecar(store, suffix):
    return store.with_name(store.name + suffix)


def _sidecar_stat(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _file_identity(store):
    info = store.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read_source(store, source_ref, namespace, *, immutable, lesson_only=False):
    deadline = monotonic() + _QUERY_SECONDS
    uri = store.as_uri() + "?mode=ro"
    if immutable:
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS)) as conn:
        conn.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
        conn.execute("PRAGMA query_only=1")
        if lesson_only or namespace is None:
            exists = source_ref_exists(conn, source_ref=source_ref, namespace=namespace)
        else:
            exists = source_exists(conn, namespace=namespace, source_ref=source_ref)
    if monotonic() >= deadline:
        raise TimeoutError("Source lookup exceeded its query deadline")
    return exists


def _worker_interpreter():
    executable = getattr(sys, "_base_executable", None) if sys.platform == "win32" else sys.executable
    if not executable or not Path(executable).is_absolute():
        raise OSError("Source lookup interpreter is unavailable")
    interpreter = Path(executable).resolve(strict=True)
    if not interpreter.is_file() or not interpreter.stat().st_size:
        raise OSError("Source lookup interpreter is unavailable")
    return interpreter


def _live_wal_lookup(store, source_ref, namespace, *, lesson_only=False):
    deadline = monotonic() + _WORKER_SECONDS
    argv = [str(_worker_interpreter()), "-I", "-S", "-B",
            str(Path(__file__).resolve()), str(store), source_ref,
            "lesson" if lesson_only else "any"]
    if namespace is not None:
        argv.append(namespace)
    # The child never reads operator input or writes output. Closing this
    # private pipe, including on hard parent death, releases its watcher.
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as child:
        try:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Source lookup worker exceeded its deadline")
            code = child.wait(timeout=remaining)
        except BaseException as exc:
            try:
                child.kill()
            finally:
                child.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                raise TimeoutError("Source lookup worker exceeded its deadline") from exc
            raise
    if monotonic() >= deadline:
        raise TimeoutError("Source lookup worker exceeded its deadline")
    if code not in (_PRESENT, _ABSENT):
        raise OSError("Source lookup worker could not read the store")
    return code == _PRESENT


def lookup_source(store, *, source_ref, namespace=None, lesson_only=False):
    """Read a source predicate from the caller's validated, resolved store."""
    from storelib.readonly import _is_wal_store

    wal = _sidecar(store, "-wal")
    journal = _sidecar(store, "-journal")
    if _sidecar_stat(journal) is not None:
        raise OSError("Source lookup encountered a rollback journal")
    wal_info = _sidecar_stat(wal)
    if wal_info is not None:
        if not S_ISREG(wal_info.st_mode):
            raise OSError("Source lookup encountered an invalid WAL")
        return _live_wal_lookup(store, source_ref, namespace, lesson_only=lesson_only)

    identity = _file_identity(store)
    wal_mode = _is_wal_store(store)
    if _sidecar_stat(wal) is not None or _sidecar_stat(journal) is not None:
        raise OSError("SQLite journal state changed before source lookup")

    # Open a quiet WAL store without materializing sidecars. With rollback
    # journaling, a normal read-only open also observes an exclusive lock.
    exists = _read_source(
        store, source_ref, namespace, immutable=wal_mode, lesson_only=lesson_only,
    )
    if _sidecar_stat(wal) is not None or _sidecar_stat(journal) is not None:
        raise OSError("SQLite journal state changed during source lookup")
    if _file_identity(store) != identity:
        raise OSError("SQLite database changed during source lookup")
    return exists


def _exit_when_owner_gone():
    try:
        os.read(0, 1)
    finally:
        os._exit(_UNAVAILABLE)


def _worker_main():
    Thread(target=_exit_when_owner_gone, daemon=True).start()
    try:
        store = Path(sys.argv[1])
        source_ref = sys.argv[2]
        lesson_only = sys.argv[3] == "lesson"
        namespace = sys.argv[4] if len(sys.argv) == 5 else None
        journal = _sidecar(store, "-journal")
        if _sidecar_stat(journal) is not None:
            return _UNAVAILABLE
        # Inspect the main header only in the worker. On POSIX, opening and
        # closing this file in the caller could drop locks it already holds.
        with store.open("rb") as stream:
            database_header = stream.read(20)
        if database_header[18:20] != b"\x02\x02":
            return _UNAVAILABLE
        wal = _sidecar(store, "-wal")
        with wal.open("rb") as stream:
            header = stream.read(32)
        # An empty retained WAL is valid. SQLite owns frame validation and
        # recovery, but a nonempty file needs to identify itself as a WAL.
        if header and (len(header) != 32 or int.from_bytes(header[:4], "big") not in (0x377F0682, 0x377F0683)):
            return _UNAVAILABLE
        exists = _read_source(
            store, source_ref, namespace, immutable=False, lesson_only=lesson_only,
        )
        if _sidecar_stat(journal) is not None:
            return _UNAVAILABLE
    except (OSError, sqlite3.Error, ValueError):
        return _UNAVAILABLE
    return _PRESENT if exists else _ABSENT


if __name__ == "__main__":
    sys.exit(_worker_main())
