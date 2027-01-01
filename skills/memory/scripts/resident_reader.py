"""Resident reader: one warm Python runtime for the hub's get_memory (issue #634).

The MCP hub starts this program with pipes and sends one JSON line for each
read: ``{"n": 1, "id": "<memory id>"}``. The replies, one line each:

- ``{"ready": 1}`` once, after the import. The number is the protocol version.
- ``{"n": 1, "declined": why, "last": bool}``: the read did not start. The hub
  gives it to ``store.py get``.
- ``{"n": 1, "started": true}``, and then ``{"n": 1, "record": {...} or null,
  "last": bool}`` or ``{"n": 1, "failed": class, "last": true}``.

Only the imported program stays warm. Each read resolves the store path, takes
the usual open lease, opens the store, reads in one transaction and closes the
store. So no answer holds state of an earlier read, and an idle worker blocks
no restore, purge or checkpoint. SQLite locks the store against a mixed read,
so the worker does not check the whole store as ``pure_read`` must.

The worker writes no row. It declines a read when ``store.py get`` would first
migrate the store or repair the row. It does not check access: it gets no
caller, and the hub checks the ``namespace`` of the record.

Limits, which the hub sends at the start: 60 s without a read, 15 minutes,
1000 reads, 256 MiB. The worker applies them between reads; the hub ends a read
that takes too long. The worker also ends when its program files change, when it
could not delete its open lease, and when the hub closes the pipe or dies.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import sqlite3
import sys
import threading
import time
from pathlib import Path

PROTOCOL = 1
SCRIPTS = Path(__file__).resolve().parent


def _program_files() -> list:
    """The identity of each source file, to notice an upgrade.

    ``os.stat``, because the stat of a directory entry has no inode on Windows.
    ``st_ctime_ns`` is the creation time there, so Windows does not show a
    rewrite in place that keeps the size and the mtime.
    """
    found = []
    for folder in (SCRIPTS, SCRIPTS / "storelib"):
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.endswith(".py"):
                    info = os.stat(entry.path)
                    found.append((entry.path, info.st_ino, info.st_size,
                                  info.st_mtime_ns, info.st_ctime_ns))
    return sorted(found)


def _memory_meter():
    """A function for the MiB in use. A system without one gets no worker."""
    if sys.platform.startswith("linux"):
        page = os.sysconf("SC_PAGE_SIZE")

        def linux():
            # Not ru_maxrss: a child starts with the peak of its parent there.
            with open("/proc/self/statm", "rb") as source:
                return int(source.read().split()[1]) * page / 2**20
        return linux
    if os.name != "nt":
        import resource

        unit = 2**20 if sys.platform == "darwin" else 2**10
        return lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit

    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

    ask = ctypes.WinDLL("kernel32.dll", use_last_error=True).K32GetProcessMemoryInfo
    ask.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
    ask.restype = wintypes.BOOL
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)

    def windows():
        if not ask(wintypes.HANDLE(-1), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.WorkingSetSize / 2**20
    return windows


def _receive(requests: queue.Queue) -> None:
    """Queue each request; None means that the hub closed the pipe or died."""
    rest = b""
    try:
        while chunk := os.read(0, 65536):
            *lines, rest = (rest + chunk).split(b"\n")
            for line in lines:
                requests.put(json.loads(line))
            chunk = line = lines = None  # no id stays during the wait
    finally:
        requests.put(None)


@contextlib.contextmanager
def _snapshot(schema):
    """One read transaction on the store file that is there now."""
    path = schema.STORE_PATH
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("the store is missing or a symbolic link")
    if schema._lock_path("maintenance").exists():
        raise RuntimeError("maintenance is active")  # the cold path waits for it
    lease = schema._acquire_open_lease("resident-read")
    try:
        # Not mode=ro: on a quiet store that leaves -wal and -shm files.
        with contextlib.closing(sqlite3.connect(
                path.resolve().as_uri() + "?mode=rw", uri=True, timeout=1.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=1")
            conn.execute("BEGIN")
            yield conn
    finally:
        schema._release_writer_lease(lease)


def _holds_lease(schema) -> bool:
    """A lease that was not deleted blocks purge and restore while we live."""
    return any(schema._open_lease_dir().glob(f"{os.getpid()}-*.lease"))


def _require_settled(conn, memory_id: str, schema, write) -> None:
    """Raise when ``store.py get`` would first change the store or this row."""
    stamp = conn.execute("SELECT value FROM meta WHERE key=?",
                         (schema.SCHEMA_VERSION_KEY,)).fetchone()
    if stamp is None or not schema._schema_shape_is_current(conn, int(stamp[0])):
        raise RuntimeError("the store needs an ordinary open")
    if (schema._content_norm_meta(conn, schema._CONTENT_NORM_STATE) != "done"
            or conn.execute("SELECT 1 FROM memory_content_norm_dirty "
                            "WHERE memory_id=?", (memory_id,)).fetchone()):
        raise RuntimeError("the content_norm needs an ordinary open")
    row = conn.execute(
        "SELECT namespace FROM memory WHERE id=?", (memory_id,)).fetchone()
    if row and row[0] != schema.GLOBAL_NAMESPACE and (
            row[0] in schema._load_ns_migration_checkouts()
            or write._global_near_miss_key(row[0]) in write._GLOBAL_NEAR_MISS_STEMS):
        raise RuntimeError("the namespace needs an ordinary open")


def main() -> int:
    limits = json.loads(sys.argv[1])
    # Nothing else may print between the replies.
    sys.stdout = sys.stderr
    program = _program_files()
    memory_mib = _memory_meter()
    sys.path.insert(0, str(SCRIPTS))
    from storelib import recall, schema, write

    def reply(**fields) -> None:
        # A buffer for this line only: a shared one would keep the record.
        with open(1, "wb", closefd=False) as pipe:
            pipe.write(json.dumps(fields).encode("ascii") + b"\n")

    requests: queue.Queue = queue.Queue()
    threading.Thread(target=_receive, args=(requests,), daemon=True).start()
    memory_mib()
    end = time.monotonic() + limits["lifetime_s"]
    reply(ready=PROTOCOL)
    for served in range(1, limits["requests"] + 1):
        left = max(0.0, end - time.monotonic())
        try:
            request = requests.get(timeout=min(limits["idle_s"], left))
        except queue.Empty:
            return 0
        if request is None:
            return 0
        n, memory_id = request["n"], request["id"]
        if (time.monotonic() >= end or _program_files() != program
                or schema._resolve_store_path() != schema.STORE_PATH):
            reply(n=n, declined="the worker is out of date", last=True)
            return 0
        started = False
        try:
            with _snapshot(schema) as conn:
                _require_settled(conn, memory_id, schema, write)
                started = True
                reply(n=n, started=True)
                answer = {"record": recall.memory_record(conn, memory_id)}
        except Exception as exc:  # the text can hold a row, so only the class
            if started:
                reply(n=n, failed=type(exc).__name__, last=True)
                return 1
            answer = {"declined": type(exc).__name__}
        last = (served == limits["requests"] or _holds_lease(schema)
                or memory_mib() > limits["memory_mib"])
        reply(n=n, last=last, **answer)
        if last:
            return 0
        del request, memory_id, answer  # a purged text must not wait here
    return 0


if __name__ == "__main__":
    # The reader thread is still in os.read; do not wait for it.
    os._exit(main())
