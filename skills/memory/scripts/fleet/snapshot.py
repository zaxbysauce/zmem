"""Issue #290 (Workstream T PR 11): the declared offline mode.

A revisioned, expiring, revocable read-only snapshot of the hub's
memory rows that the broker serves ONLY while the hub is unreachable:

- ``build_snapshot`` (the PUBLIC seam — the only ``…snapshot…``-named
  public callable in fleet; issue #289's T-10 probe discovered the AC5
  builder by exactly that property) builds the scoped pair
  ``<data>/broker/snapshot.sqlite`` + ``snapshot.meta.json`` from a
  local source store: user:global unconditionally plus authorized
  PROJECT namespaces with read-or-wrote activity in the last 30 days
  (the AC5 dual scope law — the hub-side tool applies the same law).
- ``_load`` opens the snapshot ``mode=ro`` + ``query_only=1``; the
  serve path never writes through it, and the zero-write selector mode
  (``no_telemetry=True``) keeps the selector from trying.
- ``_serve_offline_read`` runs the SAME selector over the snapshot and
  prefixes the rendered fence with the ``[OFFLINE SNAPSHOT r<rev>,
  <age> old]`` header line — broker-emitted, never row content.
- A refresh pulls a fresh snapshot from the hub's ``snapshot`` MCP tool
  when none exists, when the last one is older than the hourly cadence,
  or when the persisted ``hub-unreachable.stamp`` records an
  unreachable-to-reachable TRANSITION (every production broker moment is
  a fresh subprocess — only a persisted marker can observe the
  transition; the stamp clears ONLY when a refresh completes, so a
  skipped refresh re-arms for the next moment).
- ``_start_refresh`` runs that refresh in a detached process (this file
  as a script), so no hook waits for the download (issue #715).

Invariants of the published pair (issue #714):

- Each build works in its own scratch directory. One refresh runs at a
  time per data directory; the lock also covers the download, so an older
  answer cannot replace a newer one and bring back revoked rows.
- ``snapshot.sqlite`` carries its own metadata, and its atomic replace is
  the commit point. ``snapshot.meta.json`` is a copy that a reader ignores
  when it belongs to another build.
- A file whose row count differs from its payload is never published. A
  payload with zero rows is valid: that is how a client loses revoked rows.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

DEFAULT_TTL_S = 72 * 3600
REFRESH_INTERVAL_S = 3600
MAX_SNAPSHOT_BYTES = 64 * 1024 * 1024
GLOBAL_NAMESPACE = "user:global"
ACTIVITY_WINDOW_S = 30 * 24 * 3600
STAMP_NAME = "hub-unreachable.stamp"
# The detached refresh: time for the hub call, and for the whole process.
REFRESH_DEADLINE_S = 120.0
WORKER_LIMIT_S = 300.0
# Windows refuses to replace a file while a reader has it open.
REPLACE_WAIT_S = 10.0
# A refresh removes the scratch directories of dead processes: at once when
# it holds the lock, else when they are older than any refresh can be. After
# a day it also removes those whose pid is in use again.
SCRATCH_DEAD_S = 2 * WORKER_LIMIT_S
SCRATCH_MAX_S = 24 * 3600
# False in the detached refresh: a data directory that is removed while it
# runs stays removed.
_create_dirs = True

_SNAPSHOT_COLUMNS = (
    "id, namespace, type, content, tags, source_ref, confidence, signal, "
    "valid_from, valid_until, update_of, taint, ingestion_ts, superseded_at, "
    "supersede_reason, merged_from, trust_score, applied_count, "
    "violated_count, embedding, embedding_model, retrieval_count, "
    "last_retrieved, surfaced_count, last_surfaced, state_rev"
)


def _data_dir(env: dict[str, str]) -> Path:
    import host  # noqa: PLC0415 - lazy: reads env at call time
    _keys = ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
             "ZCODE_PLUGIN_DATA")
    sync = {k: env.get(k) for k in _keys if env.get(k)}
    # Issue #389 AC9 exposure (one-process isolation canary): save EVERY
    # key this dance may mutate (the opqueue.queue_dir discipline) — the
    # clear step below pops keys the caller's env leaves unset (e.g. an
    # ambient ZMEM_STORE under a broker env that pins only ZMEM_DATA), so
    # a save limited to ``sync``'s keys leaked that pop past the finally
    # and deleted the caller's ZMEM_STORE for the rest of the process.
    saved = {k: os.environ.get(k) for k in _keys}
    try:
        for k, v in sync.items():
            os.environ[k] = v
        for k in set(os.environ) - set(sync):
            if k in _keys and k not in sync:
                os.environ.pop(k, None)
        return Path(host.resolve_store_path()).expanduser().parent
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _broker_dir(env: dict[str, str]) -> Path:
    d = _data_dir(env) / "broker"
    if _create_dirs:
        d.mkdir(parents=True, exist_ok=True)
    return d


def _snapshot_paths(env: dict[str, str]) -> tuple[Path, Path]:
    d = _broker_dir(env)
    return d / "snapshot.sqlite", d / "snapshot.meta.json"


def _stamp_path(env: dict[str, str]) -> Path:
    return _broker_dir(env) / STAMP_NAME


class _Refusal(ValueError):
    """A build that is refused. ``detail`` is stored and shown by doctor, so
    it must not hold memory text; it is the message unless that does."""

    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = message if detail is None else detail


@contextlib.contextmanager
def _scratch_dir(parent: Path) -> Iterator[Path]:
    """A private, owner-only directory on the volume of the snapshot. The
    pid in its name lets ``_sweep_scratch`` find what a crash left."""
    root = parent / "payload-src"
    root.mkdir(exist_ok=True)
    # Not tempfile.mkdtemp: on Windows it tries again without end when the
    # directory is denied, and the hook is one of the callers.
    path = root / f"{os.getpid()}-{uuid.uuid4().hex}"
    os.mkdir(path, 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _sweep_scratch(broker_dir: Path, locked: bool) -> None:
    """Remove scratch files of crashed refreshes; they hold memory text.
    Without the lock a young directory stays: its process can be alive on
    another machine or in another container that shares the volume."""
    from host import process_alive  # noqa: PLC0415 - lazy

    def age(path: Path) -> float:
        try:
            return time.time() - path.stat().st_mtime
        except OSError:
            return 0.0

    root = broker_dir / "payload-src"
    for path in root.glob("*-*"):
        old = age(path)
        if old > SCRATCH_MAX_S or (
                (locked or old > SCRATCH_DEAD_S)
                and process_alive(path.name.split("-")[0]) is False):
            shutil.rmtree(path, ignore_errors=True)
    # Older releases worked under fixed names, and their crashes left memory
    # text there too.
    for path in (*root.glob("src.sqlite*"),
                 *broker_dir.glob("snapshot.sqlite.tmp*"),
                 broker_dir / "snapshot.meta.json.tmp",
                 broker_dir / "snapshot.prev.sqlite"):
        if age(path) > SCRATCH_DEAD_S:
            with contextlib.suppress(OSError):
                path.unlink()


def _replace(src: Path, dst: Path, wait_s: float | None = None) -> None:
    """``os.replace`` that waits for readers which have ``dst`` open."""
    deadline = time.monotonic() + (
        REPLACE_WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _activity_namespaces(conn: sqlite3.Connection,
                         now: float) -> set[str]:
    """Namespaces with read-or-wrote activity in the AC5 30d window."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
        now - ACTIVITY_WINDOW_S))
    rows = conn.execute(
        "SELECT DISTINCT namespace FROM memory "
        "WHERE max(coalesce(ingestion_ts,''), coalesce(last_retrieved,''), "
        "coalesce(last_surfaced,'')) >= ?", (cutoff,)).fetchall()
    return {r[0] for r in rows}


def _scope_clause(authorized: Optional[frozenset], conn: sqlite3.Connection,
                  now: float) -> tuple[str, list]:
    """The AC5 dual scope law: user:global unconditional + authorized
    project namespaces WITH 30d activity (authorization AND recency)."""
    params: list = []
    if authorized is None:
        # No allow-list supplied (a local builder default): user:global
        # plus every namespace with recent activity — the unscoped shape.
        active = _activity_namespaces(conn, now)
        namespaces = {GLOBAL_NAMESPACE} | active
    else:
        active = _activity_namespaces(conn, now)
        namespaces = {GLOBAL_NAMESPACE} | {
            ns for ns in authorized if ns != GLOBAL_NAMESPACE
            and ns in active}
    if not namespaces:
        return "1=0", params
    placeholders = ",".join("?" * len(namespaces))
    params.extend(sorted(namespaces))
    return f"namespace IN ({placeholders})", params


def build_snapshot(*, source_store: str | None = None,
                   store_path: str | None = None,
                   store: str | None = None,
                   source: str | None = None,
                   data_dir: str | None = None,
                   snapshot_path: str | None = None,
                   dest: str | None = None,
                   out_path: str | None = None,
                   path: str | None = None,
                   snapshot_dir: str | None = None,
                   namespace: str | None = None,
                   namespaces: frozenset | set | None = None,
                   authorized_namespaces: frozenset | set | None = None,
                   principal: str = "local",
                   env: dict[str, str] | None = None,
                   revision: int | None = None,
                   payload_rows: int | None = None) -> Path:
    """Build the scoped snapshot pair from a local source store.

    The PUBLIC build seam (issue #290 AC5 — the only ``…snapshot…``
    public callable in fleet).  Aliases collapse to (source store,
    destination, scope, principal, env, revision).  Publishes
    ``snapshot.sqlite`` (atomic, owner-only, <= 64 MB, 72 h expiry), which
    carries its own metadata, THEN the ``snapshot.meta.json`` copy.

    ``payload_rows`` is the row count of the hub payload that the source
    store was filled from.  The hub has applied the scope law to it, with
    activity data that it does not ship, so every row is kept.
    """
    src = Path(source_store or store_path or store or source or "").expanduser()
    if not src.is_file():
        raise ValueError(f"snapshot source store not found: {src}")
    e = dict(env) if env else dict(os.environ)
    if snapshot_path or dest or out_path or path:
        snap = Path(snapshot_path or dest or out_path or path).expanduser()
        snap.parent.mkdir(parents=True, exist_ok=True)
    elif data_dir or snapshot_dir:
        base = Path(snapshot_dir or data_dir).expanduser()  # type: ignore[arg-type]
        if _create_dirs:
            base.mkdir(parents=True, exist_ok=True)
        snap = base / "snapshot.sqlite"
    else:
        snap, _meta = _snapshot_paths(e)
    scope_ns = None
    if authorized_namespaces is not None:
        scope_ns = frozenset(authorized_namespaces)
    elif namespaces is not None:
        scope_ns = frozenset(namespaces)
    elif namespace and namespace != "*":
        scope_ns = frozenset({namespace})

    now = time.time()
    src_conn = sqlite3.connect(f"file:{src.resolve()}?mode=ro", uri=True,
                               timeout=5.0)
    src_conn.execute("PRAGMA query_only=1")
    try:
        where, params = (
            ("1=1", []) if payload_rows is not None
            else _scope_clause(scope_ns, src_conn, now))
        live_count = src_conn.execute(
            f"SELECT COUNT(*) FROM memory "
            f"WHERE {where} AND superseded_at IS NULL", params).fetchone()[0]
        revoked = src_conn.execute(
            f"SELECT id FROM memory WHERE {where} "
            f"AND superseded_at IS NOT NULL", params).fetchall()
    finally:
        src_conn.close()

    rev = int(revision) if revision is not None else (live_count + len(revoked))
    meta = {
        "snapshot_revision": rev,
        "issued_at": now,
        "expires_at": now + DEFAULT_TTL_S,
        "row_count": live_count,
        "revoked_count": len(revoked),
        "principal": principal,
        "revocations": [r[0] if isinstance(r, tuple) else r
                        for r in revoked],
        "build_id": uuid.uuid4().hex,
    }
    meta_text = json.dumps(meta, indent=1)

    with _scratch_dir(snap.parent) as scratch:
        tmp = scratch / "snapshot.sqlite"
        expected_rows = _copy_scope(src, tmp, where, params, meta_text)
        if payload_rows is not None:
            expected_rows = payload_rows
        if tmp.stat().st_size > MAX_SNAPSHOT_BYTES:
            raise _Refusal(
                "snapshot exceeds the 64 MB cap; the previous snapshot is kept")
        # Count in the finished file, not in the connection that wrote it.
        with contextlib.closing(sqlite3.connect(
                f"file:{tmp.resolve()}?mode=ro", uri=True)) as check:
            built_rows = check.execute(
                "SELECT COUNT(*) FROM memory").fetchone()[0]
        if built_rows != expected_rows:
            raise _Refusal(
                f"built snapshot holds {built_rows} of {expected_rows} rows; "
                "the previous snapshot is kept")
        # Write both files before the first replace, so that a full disk
        # cannot stop the publish in the middle.
        meta_tmp = scratch / "snapshot.meta.json"
        meta_tmp.write_text(meta_text, encoding="utf-8")
        os.chmod(meta_tmp, 0o600)
        _replace(tmp, snap)
        # From here on readers get the new snapshot; until the next replace
        # they take the metadata from inside it.
        _replace(meta_tmp, snap.with_name("snapshot.meta.json"))
    return snap


def _copy_scope(src: Path, tmp: Path, where: str, params: list,
                meta_text: str) -> int:
    """Copy the rows of ``src`` that match ``where`` into a new file at
    ``tmp``, together with the metadata; returns how many rows matched."""
    # Copy the FULL source schema (the selector reads memory,
    # memory_fts, memory_expiry, episode tables and more — a hand-built
    # subset starves it into empty envelopes), then delete out-of-scope
    # rows in place.
    out = sqlite3.connect(str(tmp))
    try:
        os.chmod(tmp, 0o600)
        out.execute("PRAGMA foreign_keys=OFF")
        src_copy = sqlite3.connect(f"file:{src.resolve()}?mode=ro", uri=True,
                                   timeout=5.0)
        try:
            src_copy.backup(out)
            out.commit()
        finally:
            src_copy.close()
        # A copy of a WAL store is a WAL store: its readers would create
        # sidecar files that do not belong to the next snapshot.
        out.execute("PRAGMA journal_mode=DELETE")
        # Procedure metadata is local to the installing host and may contain
        # artifact paths or titles from namespaces outside this snapshot's
        # scope. Scrub the drop operations and compact the freelist below.
        from storelib.procedures import PROCEDURE_TABLES  # noqa: PLC0415

        out.execute("PRAGMA secure_delete=ON")
        for table in PROCEDURE_TABLES:
            out.execute(f'DROP TABLE IF EXISTS "{table}"')

        in_scope = out.execute(
            f"SELECT COUNT(*) FROM memory WHERE {where}",
            params).fetchone()[0]
        out.execute(f"DELETE FROM memory WHERE NOT ({where})", params)
        try:
            out.execute(
                "DELETE FROM memory_expiry WHERE memory_id NOT IN "
                f"(SELECT id FROM memory)")
        except sqlite3.OperationalError:
            pass
        try:
            out.execute(
                "DELETE FROM memory_entity WHERE memory_id NOT IN "
                f"(SELECT id FROM memory)")
        except sqlite3.OperationalError:
            pass
        try:
            out.execute(
                "DELETE FROM episode_memory WHERE memory_id NOT IN "
                f"(SELECT id FROM memory)")
        except sqlite3.OperationalError:
            pass
        try:
            out.execute(
                "DELETE FROM memory_link WHERE src_id NOT IN "
                f"(SELECT id FROM memory) AND dst_id NOT IN "
                f"(SELECT id FROM memory)")
        except sqlite3.OperationalError:
            pass
        if out.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='contradiction_authority'").fetchone():
            out.execute(
                "DELETE FROM contradiction_authority "
                "WHERE NOT EXISTS (SELECT 1 FROM memory WHERE id = a) "
                "OR NOT EXISTS (SELECT 1 FROM memory WHERE id = b)")
        try:
            # Scope law (final-critic B4): purged ids are unnamespaced
            # post-purge, so copying them would leak OTHER principals'
            # row identifiers into a scoped snapshot.  Snapshots carry
            # superseded-only revocations; a purged row's absence from
            # the live rows IS its revocation.
            out.execute("DELETE FROM purged_id")
        except sqlite3.OperationalError:
            pass
        out.commit()
        # DELETE + secure_delete removes the rows from the live b-tree, but a
        # full-schema backup can still retain their old bytes in freelist
        # pages. Compact the scrubbed copy before it becomes publishable.
        # sqlite-vec virtual tables require their module to be registered for
        # VACUUM; load it when present so vector-compatible stores keep their
        # existing schema. If a vector store cannot load its module, fail the
        # refresh rather than publishing an uncompacted privacy downgrade.
        vec_schema = out.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='memory_vec'").fetchone()
        if vec_schema:
            from storelib.rekey import load_vec_extension  # noqa: PLC0415
            try:
                load_vec_extension(out)
            except Exception as exc:
                raise _Refusal(
                    "snapshot vector schema could not be loaded for compaction") from exc
            # sqlite-vec can leave deleted embeddings in its live chunk BLOBs,
            # even after VACUUM. Recreate the original virtual table using only
            # vectors belonging to surviving memory rows, then compact away the
            # old shadow tables. Preserve rowids and the original dimension/DDL.
            try:
                out.execute(
                    "CREATE TEMP TABLE snapshot_vectors AS "
                    "SELECT v.rowid AS vector_rowid, v.embedding, v.memory_id "
                    "FROM memory_vec AS v WHERE EXISTS "
                    "(SELECT 1 FROM memory AS m WHERE m.id = v.memory_id)")
                out.execute("DROP TABLE memory_vec")
                out.execute(vec_schema[0])
                out.execute(
                    "INSERT INTO memory_vec(rowid, embedding, memory_id) "
                    "SELECT vector_rowid, embedding, memory_id FROM snapshot_vectors")
                out.execute("DROP TABLE snapshot_vectors")
                out.commit()
            except sqlite3.Error as exc:
                raise _Refusal("snapshot vector scope rebuild failed") from exc
        out.execute("DROP TABLE IF EXISTS snapshot_build")
        out.execute("CREATE TABLE snapshot_build (meta TEXT NOT NULL)")
        out.execute("INSERT INTO snapshot_build VALUES (?)", (meta_text,))
        out.commit()
        try:
            out.execute("VACUUM")
        except sqlite3.Error as exc:
            raise _Refusal("snapshot compaction failed") from exc
        return in_scope
    finally:
        out.close()


def _load(env: dict[str, str]) -> tuple[sqlite3.Connection | None, dict]:
    """Open the snapshot read-only; (None, meta) when absent.

    A snapshot whose sqlite file exists but carries no ``memory`` table
    (corrupt, truncated, or a foreign sqlite dropped at the contract
    path) is treated as ABSENT — returning it to the selector would
    serve a silent empty envelope with no hub-unreachable record, so the
    state stays ``none`` and the caller keeps the error contract.
    """
    paths = _snapshot_paths(env)
    for _attempt in range(5):
        try:
            return _load_pair(*paths)
        except (sqlite3.OperationalError, OSError) as exc:
            if "locked" in str(exc):
                break  # sqlite has already waited for the lock
            # On Windows an open can fail while a publish replaces the file.
            time.sleep(0.02)
    return None, {}


def _load_pair(snap: Path, meta_path: Path
               ) -> tuple[sqlite3.Connection | None, dict]:
    meta: dict = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
    if not snap.is_file():
        return None, meta
    conn = sqlite3.connect(f"file:{snap.resolve()}?mode=ro", uri=True,
                           timeout=2.0)
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('memory', 'snapshot_build')")}
        if "snapshot_build" in tables:
            embedded = json.loads(conn.execute(
                "SELECT meta FROM snapshot_build").fetchone()[0])
            if embedded["build_id"] != meta.get("build_id"):
                # The sidecar is missing or belongs to another build: a
                # publish is between its two replaces, or ended there.
                meta = embedded
        if "memory" not in tables or not meta:
            conn.close()
            return None, meta
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=1")
    except sqlite3.OperationalError:
        conn.close()
        raise
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        conn.close()
        return None, meta
    return conn, meta


def _state(meta: dict, now: float | None = None) -> str:
    """none | expired | valid (the 72 h default window)."""
    if not meta:
        return "none"
    now = time.time() if now is None else now
    try:
        if float(meta.get("expires_at", 0)) <= now:
            return "expired"
    except (TypeError, ValueError):
        return "none"
    return "valid"


def _age_label(meta: dict, now: float) -> str:
    try:
        age_s = max(0.0, now - float(meta.get("issued_at", now)))
    except (TypeError, ValueError):
        age_s = 0.0
    hours = age_s / 3600.0
    if hours >= 48.0:
        return f"{int(hours // 24)}d"
    if hours >= 1.0:
        return f"{int(hours)}h"
    return f"{int(age_s // 60)}m"


def _label(meta: dict, now: float) -> str:
    return (f"[OFFLINE SNAPSHOT r{int(meta.get('snapshot_revision', 0))}, "
            f"{_age_label(meta, now)} old]")


def write_stamp(env: dict[str, str]) -> None:
    """Record a hub-contact failure for the reconnect transition."""
    stamp = _stamp_path(env)
    tmp = stamp.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    os.replace(tmp, stamp)


def clear_stamp(env: dict[str, str]) -> None:
    _stamp_path(env).unlink(missing_ok=True)


def stamp_present(env: dict[str, str]) -> bool:
    return _stamp_path(env).is_file()


def _build_from_payload(payload: dict, env: dict[str, str]) -> Path:
    """Materialize the hub `snapshot` tool payload via build_snapshot.

    The payload source is created through the REAL store schema
    (storelib.schema.init_db — memory + memory_fts + triggers + expiry +
    entity/episode/link + vec when the extension loads): a hand-built
    subset starves the selector into empty envelopes (the same reason
    build_snapshot copies full stores).  The FTS triggers fire on INSERT,
    so payload rows are searchable; memory_vec carries no chunks (the
    payload ships embedding blobs in memory.embedding only), which IS the
    documented broker-side degrade — a profile-mismatched or
    vector-absent snapshot serves through the lexical lanes.
    """
    import base64
    from schema_meta import MANAGED_EMBEDDING_MARKER_PREFIX, STATE_REV_MAX
    from storelib.sync import _INGEST_ID_RE  # noqa: PLC0415 - lazy

    ncols = len(_SNAPSHOT_COLUMNS.split(","))
    legacy_ncols = ncols - 1
    embedding_idx = 19  # position of `embedding` in _SNAPSHOT_COLUMNS
    model_idx = 20

    def _decode(row):
        row = list(row)
        if len(row) == legacy_ncols:
            # Older hubs omit the trailing revision field.
            row.append(0)
        elif type(row[-1]) is not int or not 0 <= row[-1] <= STATE_REV_MAX:
            raise _Refusal("fleet snapshot payload state_rev is not a non-negative SQLite integer")
        marker = row[model_idx]
        if isinstance(marker, str) and marker.startswith(MANAGED_EMBEDDING_MARKER_PREFIX):
            row[embedding_idx] = row[model_idx] = None
        elif isinstance(row[embedding_idx], str):
            row[embedding_idx] = base64.b64decode(row[embedding_idx])
        return tuple(row)

    # Issue #429: the closed-id-set contract (#353) at the LAST
    # un-gated writer. The payload is hub-served (untrusted-peer
    # surface), so EVERY malformed shape refuses with ValueError —
    # _refresh's designed degrade (keep the previous pair) — and never
    # with TypeError/IndexError/OverflowError, which would escape that
    # degrade and crash the broker moment.
    # A missing key is a malformed answer. An empty list is an answer: the
    # client may see nothing (any more), and its old rows must go.
    rows = payload.get("rows")
    if not isinstance(rows, (list, tuple)):
        raise _Refusal(
            "fleet snapshot payload rows is not a list: "
            f"{type(rows).__name__}")
    # Implementation-review round 1: the SCALAR control fields are
    # consumed downstream as int() (payload_bytes in _refresh,
    # snapshot_revision in build_snapshot — the latter AFTER the served
    # sqlite has been os.replace'd), so a non-int-like value would
    # raise TypeError outside the ValueError degrade and leave a
    # half-updated pair. Refuse them here, before any write.
    for _field, _accept_none in (("payload_bytes", False),
                                 ("snapshot_revision", True)):
        _value = payload.get(_field)
        if _value is None and _accept_none:
            continue
        try:
            int(_value)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: JSON 1e400 decodes to float inf, and
            # int(inf) overflows (review round 2) — refuse, never
            # escape the degrade.
            message = f"fleet snapshot payload {_field} is not an integer"
            raise _Refusal(f"{message}: {_value!r}", message) from None
    prepared = []
    for i, row in enumerate(rows):
        if (not isinstance(row, (list, tuple))
                or len(row) not in (legacy_ncols, ncols)):
            message = (f"fleet snapshot payload row {i} is not a "
                       f"{legacy_ncols}- or {ncols}-column sequence")
            raise _Refusal(f"{message}: {row!r}", message)
        mid = row[0]
        if not isinstance(mid, str):
            message = f"fleet snapshot payload row {i} id is not a string"
            raise _Refusal(f"{message}: {mid!r}", message)
        if not _INGEST_ID_RE.fullmatch(mid):
            message = f"fleet snapshot payload row {i} id is not UUID-shaped"
            raise _Refusal(f"{message}: {mid!r}",
                           f"{message}: {mid[:_DETAIL_ID_CHARS]!a}")
        prepared.append(_decode(row))

    # Review D: the scratch holds the decoded payload (raw embedding
    # blobs). It is owner-only from creation and removed after the build.
    with _scratch_dir(_broker_dir(env)) as scratch:
        src = scratch / "src.sqlite"
        _fill_source(src, payload, prepared)
        return build_snapshot(
            source_store=str(src), data_dir=str(_broker_dir(env)),
            principal=str(payload.get("principal", "local")),
            env=env, revision=payload.get("snapshot_revision"),
            payload_rows=len(prepared))


def _fill_source(src: Path, payload: dict, prepared: list[tuple]) -> None:
    """Write the decoded payload rows into a new store at ``src``."""
    ncols = len(_SNAPSHOT_COLUMNS.split(","))
    out = sqlite3.connect(str(src))
    os.chmod(src, 0o600)
    try:
        from storelib.schema import (  # noqa: PLC0415 - lazy
            STATE_EXPIRY_CLASSES, _clear_content_norm_dirty, _normalize_content, init_db, migrate)
        # init_db creates the base tables; migrate() brings the LATER
        # columns the selector reads (supersede_reason, embedding, …) —
        # the same pair connect()/_prepare_store runs on a real store.
        # The schema lock is unnecessary here: the scratch directory
        # belongs to this build alone, it is never a shared store.
        init_db(out)
        migrate(out)
        try:
            out.executemany(
                "INSERT INTO memory (" + _SNAPSHOT_COLUMNS + ") VALUES (" +
                ",".join("?" * ncols) + ")",
                prepared)
        except OverflowError as exc:
            # A right-shaped row with an out-of-range integer (e.g.
            # 1 << 100 in an INTEGER column) overflows at sqlite bind
            # time — outside the ValueError degrade, so translate it.
            raise _Refusal(
                "fleet snapshot payload row value is out of range for "
                f"the store schema: {exc}") from exc
        # Issue #489: _SNAPSHOT_COLUMNS deliberately omits the derived
        # store-local content_norm (the payload wire shape is positional —
        # ncols/embedding index — and duplicated hub-side), so the restored
        # rows land with NULL norms that silently inertize every
        # content_norm-keyed consumer. Backfill from the restored content in
        # the same batched shape as the v8 migration, still inside the
        # ValueError degrade: a failure here keeps the previous pair.
        _bf_batch = 500
        _bf_last = 0
        while True:
            # PR #491 review (RP-001): keyset pagination — resuming from the
            # last repaired rowid keeps each batch a bounded prefix scan
            # instead of re-walking the repaired head of the table every
            # round (measured 2.78s -> 1.50s at 30k rows).
            _bf_rows = out.execute(
                "SELECT rowid, content, id FROM memory "
                "WHERE content_norm IS NULL AND rowid > ? "
                "ORDER BY rowid LIMIT ?", (_bf_last, _bf_batch)).fetchall()
            if not _bf_rows:
                break
            # `out` keeps sqlite3's default tuple rows (no Row factory on
            # this private scratch connection) — index positionally.
            out.executemany(
                "UPDATE memory SET content_norm=? WHERE rowid=?",
                [(_normalize_content(r[1] or ""), r[0]) for r in _bf_rows])
            for _, _, memory_id in _bf_rows:
                _clear_content_norm_dirty(out, memory_id)
            _bf_last = _bf_rows[-1][0]
        # Issue #414: restore the additive ``expiry`` family — the shipped
        # state rows' memory_expiry side records. Older hubs omit the key
        # (tolerated: every row stays live by the missing-side-row law);
        # a newer hub ships [memory_id, inject_until, expiry_class]
        # triplets, and ANY violation (malformed shape, unshipped id,
        # non-live-state parent, value-contract breach) is a ValueError —
        # the refresh's designed degrade that keeps the previous pair —
        # never a silent skip or a landed orphan (review F5).
        shipped = {str(r[0]) for r in payload.get("rows", [])
                   if isinstance(r, (list, tuple)) and r}
        expiry_rows = []
        expiry_raw = payload.get("expiry")
        if expiry_raw is not None and not isinstance(expiry_raw, list):
            raise _Refusal("payload expiry family is not a list")
        for triplet in expiry_raw or []:
            # Issue #414 review F5: strict restore — shape, shipped
            # membership, LIVE-STATE parent (the dataset.py/mine.py
            # restore discipline), and the writer's value contract
            # (validate_inject_until + STATE_EXPIRY_CLASSES). Any
            # violation raises ValueError -> _refresh's designed
            # degrade (keep the previous snapshot pair), never a
            # silent side-row on a non-state row (which the recall
            # gate would withhold forever).
            if not (isinstance(triplet, (list, tuple)) and len(triplet) == 3
                    and all(isinstance(v, str) for v in triplet)):
                raise _Refusal("payload expiry triplet is malformed")
            mid, inject_until, expiry_class = triplet
            if mid not in shipped:
                raise _Refusal(
                    "payload expiry triplet names an unshipped row")
            live_state = out.execute(
                "SELECT 1 FROM memory WHERE id=? AND type='state' "
                "AND superseded_at IS NULL", (mid,)).fetchone()
            if live_state is None:
                raise _Refusal(
                    "payload expiry triplet names a non-live-state parent")
            from storelib.state_expiry import validate_inject_until  # noqa: PLC0415
            try:
                inject_until = validate_inject_until(inject_until)
            except ValueError:
                raise _Refusal(
                    "payload expiry triplet has a malformed inject_until")
            if expiry_class not in STATE_EXPIRY_CLASSES:
                raise _Refusal(
                    "payload expiry triplet has an unknown expiry_class")
            expiry_rows.append((mid, inject_until, expiry_class))
        if expiry_rows:
            out.executemany(
                "INSERT OR IGNORE INTO memory_expiry "
                "(memory_id, inject_until, expiry_class) "
                "VALUES (?, ?, ?)", expiry_rows)
        out.commit()
    finally:
        out.close()

_REFUSAL_LINE_CHARS = 200
# A malformed id is named up to the length of a well-formed one.
_DETAIL_ID_CHARS = 36
# Primary sqlite result codes that blame the disk or the file, not the
# payload: PERM, BUSY, LOCKED, READONLY, IOERR, CORRUPT, FULL, CANTOPEN,
# NOTADB.
_SQLITE_STORAGE_CODES = frozenset({3, 5, 6, 8, 10, 11, 13, 14, 26})

_DECISION_LOG_NAME = "zmem-decisions.log"


def _log_refusal_decision(env, refusal_class: str) -> None:
    """Issue #449: persist one bounded decision line naming the refresh
    refusal class next to the stderr line, so doctor/miss-rate can
    attribute refresh refusals after the fact (the #437 stderr surface is
    not persisted). The line is parseable by the shipped decision-log
    reader (miss_rate.parse_bg_log) via the additive terminal
    ``snapshot_refresh=refused`` group; no enrichment trio (lane=/ver=/t_ms=)
    rides the line, so the reader's enrichment veto stays untriggered.

    Failure-independent by design: rotation problems never suppress the
    append, and the whole body is guarded so a refused/readonly data dir
    loses the line without ever breaking the fail-open refresh ladder.
    """
    try:
        effective_env = dict(os.environ) if env is None else env
        data_dir = _data_dir(effective_env)
        if _create_dirs:
            data_dir.mkdir(parents=True, exist_ok=True)
        log_path = data_dir / _DECISION_LOG_NAME
        try:
            # Lazy import: the hermes provider loads this module by file
            # path and purges non-preexisting modules under the scripts
            # dir (issue #290's structural purge law). Rotation failure
            # is isolated so it can never suppress the append.
            from storelib.log_rotate import rotate_on_append  # noqa: PLC0415 - lazy
            rotate_on_append(log_path)
        except Exception:
            pass
        with open(log_path, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(
                "[%d] zmem-hook status=silent reason=%s ids=[] all=[] "
                "snapshot_refresh=refused\n"
                % (int(time.time()), refusal_class))
    except Exception:
        pass


def _is_storage_error(exc: BaseException | None) -> bool:
    return isinstance(exc, OSError) or (
        isinstance(exc, sqlite3.Error)
        and getattr(exc, "sqlite_errorcode", 0) & 0xff
        in _SQLITE_STORAGE_CODES)


def _stored_detail(exc: BaseException) -> str:
    """What the marker may keep of ``exc``: the text of a ``_Refusal``, else
    its type and error code. Any other message can quote a row or a path."""
    if isinstance(exc, _Refusal):
        text = exc.detail
    else:
        code = (getattr(exc, "sqlite_errorname", None)
                or errno.errorcode.get(getattr(exc, "errno", None) or 0))
        text = " ".join(filter(None, (type(exc).__name__, code)))
    cause = exc.__cause__
    return f"{text} ({_stored_detail(cause)})" if _is_storage_error(cause) \
        else text


def _refuse_refresh(refusal_class: str, detail: object,
                    env: dict[str, str] | None = None) -> None:
    """Issue #437: one bounded stderr line naming the refresh refusal
    class (broker.py's PRR-009 pattern). The detail is normalized to one
    line BEFORE the cap so hub-exception newlines cannot split it; the
    write is guarded so a closed stderr never breaks the fail-open ladder.

    Issue #449: the same refusal is ALSO appended to the guarded decision
    log via ``_log_refusal_decision`` — in a SEPARATE guard, so a closed
    or raising stderr never suppresses the persistent line (and vice
    versa). ``env`` is the caller's environment map (``_refresh`` passes
    its own); None resolves through the ambient os.environ.
    """
    try:
        text = " ".join(str(detail or "").split())
        if len(text) > _REFUSAL_LINE_CHARS:
            text = text[:_REFUSAL_LINE_CHARS]
        print("[zmem] snapshot refresh refused (%s): %s"
              % (refusal_class, text), file=sys.stderr)
    except Exception:
        pass
    try:
        _log_refusal_decision(env, refusal_class)
    except Exception:
        pass


_BACKOFF_KIND_TRANSPORT = "transport"
_BACKOFF_KIND_REFUSED = "refused"
_BACKOFF_KIND_TIME_LIMIT = "time-limit"
# Written before the refresh process starts. It stays when that process
# dies, so a crash is reported and not repeated at every prompt.
_BACKOFF_KIND_UNFINISHED = "unfinished"
# This machine could not run the refresh, or could not store its result.
_BACKOFF_KIND_WORKER = "worker"
# The snapshot could not be built from the payload.
_BACKOFF_KIND_BUILD = "build"


def _write_backoff_marker(env: dict[str, str], kind: str,
                          reason: str = "", detail: str = "") -> bool:
    """Best-effort failure marker for the refresh backoff (issue #437);
    never raises, never blocks the ladder. Returns whether it was written.
    ``reason`` (the refusal class) and ``detail`` are for ``doctor --fleet``;
    ``detail`` must come from ``_stored_detail`` or hold no memory text."""
    try:
        marker = _snapshot_paths(env)[1].parent / "refresh-backoff.json"
        # A write that fails half-way (a full disk) keeps the old marker.
        with _scratch_dir(marker.parent) as scratch:
            tmp = scratch / marker.name
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(fd, "w", encoding="utf-8") as handle:
                json.dump({"failed_at": time.time(), "kind": kind,
                           "reason": reason or kind,
                           "detail": detail[:_REFUSAL_LINE_CHARS]}, handle)
            _replace(tmp, marker, wait_s=1.0)  # the hook can be the caller
        return True
    except OSError:
        return False


@contextlib.contextmanager
def _refresh_lock(env: dict[str, str]) -> Iterator[bool | None]:
    """Yields True with the lock and False when another refresh holds it.
    The kernel frees it when its process ends. A volume without byte locks
    yields None, and the refresh runs: the private scratch and the atomic
    publish still protect the snapshot."""
    import sidecar_lock  # noqa: PLC0415 - lazy
    try:
        fd = os.open(_broker_dir(env) / "refresh.lock",
                     os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield None
        return
    try:
        try:
            locked = sidecar_lock.try_lock_nb(fd)
        except sidecar_lock.LockError:
            locked = None
        yield locked
    finally:
        os.close(fd)


def _refresh(http: Any, env: dict[str, str], deadline_ms: int | None,
             clear: bool = False) -> bool:
    """Pull a fresh snapshot from the hub's `snapshot` tool. False without
    a message when another refresh is running. ``clear``: see
    ``_refresh_and_clear``."""
    with _refresh_lock(env) as locked:
        if locked is False:
            return False
        try:
            _sweep_scratch(_broker_dir(env), locked is True)
        except OSError:
            pass
        if clear:
            # The refresh that had the lock before this one may have removed
            # the marker that _start_refresh wrote for this one.
            _write_backoff_marker(
                env, _BACKOFF_KIND_UNFINISHED, "unfinished")
        # Before the lock is free: the next marker is not ours.
        try:
            done = _refresh_locked(http, env, deadline_ms)
            if done and clear:
                clear_stamp(env)
                with contextlib.suppress(OSError):
                    (_broker_dir(env) / "refresh-backoff.json").unlink()
            return done
        except Exception as exc:  # noqa: BLE001 - reported in the marker
            if not clear:
                raise
            _write_backoff_marker(env, _BACKOFF_KIND_WORKER, "worker-error",
                                  _stored_detail(exc))
            return False


def _refresh_locked(http: Any, env: dict[str, str],
                    deadline_ms: int | None) -> bool:
    try:
        payload = http.snapshot(deadline_ms=deadline_ms)
    except Exception as exc:  # noqa: BLE001 - refresh is best-effort
        _refuse_refresh("hub-unreachable", exc, env)
        _write_backoff_marker(env, _BACKOFF_KIND_TRANSPORT, "hub-unreachable",
                              _stored_detail(exc))
        return False
    # Affirmative-success gate: every hub-ANSWERED refusal ({error: ...}
    # from the 64 MB cap, an unreadable store, a deadline response, or a
    # protocol refusal) carries NO truthy `ok` — treating those as a
    # payload would build an EMPTY snapshot, "complete" the refresh, and
    # clear the reconnect stamp while destroying a good pair.  Only an
    # explicit ok=True proceeds (a legitimately empty scoped store is
    # ok=True with rows == [] and IS a valid refresh).
    #
    # PR #441 review PRR-001/B1: the production transport (McpHttp
    # snapshot) NEVER raises — every connect/timeout/hang failure
    # returns a {ok: False, reason: <transport reason>} DICT, so the
    # except arm above is dead in production and these dicts previously
    # fell into the hub-refused arm: the operator line claimed the hub
    # "answered", and kind=refused suppressed the eager reconnect even
    # with a fresh pair. Route on the payload's OWN reason field: a
    # transport reason (hub-unreachable | empty-pool executor-timeout or
    # hang shape) is a transport failure — eager-retry class, label
    # names the real cause; only a hub-ANSWERED refusal (error key, no
    # transport reason) is kind=refused.
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        failure_reason = payload.get("reason") if isinstance(payload, dict) else None
        if failure_reason == "authorization_denied":
            _refuse_refresh(failure_reason, "hub rejected the client token",
                            env)
            _write_backoff_marker(env, _BACKOFF_KIND_REFUSED, failure_reason)
            return False
        if failure_reason == "time-limit":
            # Not "hub-unreachable", which would send the operator to the
            # wrong place: the hub may be up and only slow. A kind of its
            # own, because that one is retried at every prompt, and each try
            # would download for the whole limit again.
            _refuse_refresh(
                "time-limit", "the hub did not send the snapshot in time",
                env)
            _write_backoff_marker(
                env, _BACKOFF_KIND_TIME_LIMIT, "time-limit")
            return False
        if isinstance(failure_reason, str) and failure_reason:
            _refuse_refresh("hub-unreachable", failure_reason, env)
            # "empty-pool" is the one other transport reason: a call that
            # failed without a connection error, such as a missing mcp
            # package. Any other text here comes from the hub's own answer
            # and is not stored.
            _write_backoff_marker(
                env, _BACKOFF_KIND_TRANSPORT, "hub-unreachable",
                failure_reason if failure_reason == "empty-pool" else "")
            return False
        _refuse_refresh("hub-refused", "hub answered without ok=True", env)
        _write_backoff_marker(env, _BACKOFF_KIND_REFUSED, "hub-refused")
        return False
    # Implementation-review round 1: a non-int-like payload_bytes raised
    # TypeError HERE — outside the _build_from_payload ValueError gate and
    # outside this function's own degrade below. Refuse it as a designed
    # degrade (keep the previous pair) rather than crashing the caller.
    try:
        _payload_bytes = int(payload.get("payload_bytes", 0))
    except (TypeError, ValueError, OverflowError) as exc:
        _refuse_refresh("payload-invalid", exc, env)
        _write_backoff_marker(env, _BACKOFF_KIND_REFUSED, "payload-invalid",
                              "payload_bytes is not an integer")
        return False  # hub-answered nonsense: operator/hub condition
    if _payload_bytes > MAX_SNAPSHOT_BYTES:
        detail = "payload_bytes %d over cap %d" % (_payload_bytes,
                                                  MAX_SNAPSHOT_BYTES)
        _refuse_refresh("payload-invalid", detail, env)
        _write_backoff_marker(env, _BACKOFF_KIND_REFUSED, "payload-invalid",
                              detail)
        return False
    try:
        _build_from_payload(payload, env)
        return True
    except (ValueError, OSError, sqlite3.Error) as exc:
        # The id-gate ValueError text already names the offending row
        # index and id value (issue #437 AC6). A BUILD failure can be a
        # transient LOCAL condition (torn scratch, locked db — PRR-010f):
        # beside a fresh pair it does not suppress refresh for the whole
        # interval. But it waits as long as a failed process does: each
        # attempt downloads the whole snapshot again.
        storage = _is_storage_error(exc) or _is_storage_error(exc.__cause__)
        refusal_class = "storage-error" if storage else "payload-invalid"
        _refuse_refresh(refusal_class, exc, env)
        _write_backoff_marker(
            env,
            _BACKOFF_KIND_WORKER if storage else _BACKOFF_KIND_BUILD,
            refusal_class, _stored_detail(exc))
        return False


def _refresh_due(env: dict[str, str]) -> bool:
    """Refresh ONLY on: none | stale | the persisted transition."""
    # A connected moment never opens snapshot.sqlite (issue #290): the check
    # runs at every prompt, and a locked file would hold up the hook. A
    # sidecar that a dead publish left behind is old at worst, so the
    # refresh comes earlier.
    snap, meta_path = _snapshot_paths(env)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict) or not snap.is_file():
        meta = {}
    try:
        interval = float(env.get("ZMEM_SNAPSHOT_REFRESH_S", "")
                         or REFRESH_INTERVAL_S)
    except ValueError:
        interval = REFRESH_INTERVAL_S
    now = time.time()
    stale = (not meta) or (
        now - float(meta.get("issued_at", 0) or 0) > interval)
    transition = stamp_present(env)
    if not stale and not transition:
        return False
    # Issue #437 AC7: a repeatedly failing refresh backs off to at most
    # one re-fetch per interval window while the stamp stays armed —
    # RECONCILED with the shipped T-11 reconnect contract
    # (test_failed_refresh_leaves_stamp_armed): when a VALID, fresh pair
    # exists and the last failure was a transport outage (hub
    # unreachable), the armed transition keeps retrying eagerly at the
    # next moment so a recovered hub is picked up immediately. The
    # backoff suppresses re-fetches when the broker has NO usable pair
    # (fresh fetches are the expensive scratch-schema rebuilds) or when
    # the hub ANSWERED but the payload was refused (a poisoned row is an
    # operator condition, not an outage that recovers on retry). The same
    # holds after a time limit: the next try would probably need as long.
    # One that is unfinished, or that this machine could not run, blocks
    # the next one only for as long as a refresh can run: after that its
    # process is dead, and the hub has refused nothing. A payload that
    # cannot be built waits as long beside a fresh pair. The marker is
    # best-effort and fail-open: malformed or future-stamped data fails
    # the bounds check below and the refresh attempts normally — a bad
    # marker can never wedge the broker offline.
    marker = _broker_dir(env) / "refresh-backoff.json"
    try:
        backoff = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(backoff, dict):
            # Valid JSON that is not an object (a torn or foreign write)
            # must fail OPEN exactly like unparseable bytes — a non-dict
            # raises AttributeError from .get below and would wedge every
            # subsequent refresh inside the caller's blanket except
            # (final-critic round 1 F2).
            raise ValueError("backoff marker is not a JSON object")
        failed_at = float(backoff.get("failed_at", 0) or 0)
        failure_kind = str(backoff.get("kind") or "")
    except (OSError, ValueError, TypeError, OverflowError):
        # OverflowError: an in-range-JSON but out-of-float-range integer
        # failed_at (torn/foreign write) must fail open like every other
        # malformed shape (PRR-002) — matches the payload_bytes arm at
        # the refresh gate.
        failed_at = 0.0
        failure_kind = ""
    pair_is_fresh = bool(meta) and (
        now - float(meta.get("issued_at", 0) or 0) <= interval)
    if failure_kind in (_BACKOFF_KIND_UNFINISHED, _BACKOFF_KIND_WORKER) or (
            failure_kind == _BACKOFF_KIND_BUILD and pair_is_fresh):
        return not 0.0 <= now - failed_at < WORKER_LIMIT_S
    return not (
        0.0 <= now - failed_at < interval
        and (not pair_is_fresh
             or failure_kind in (_BACKOFF_KIND_REFUSED,
                                 _BACKOFF_KIND_TIME_LIMIT)))


def _refresh_and_clear(http: Any, env: dict[str, str],
                       deadline_ms: int | None) -> bool:
    """Clear the stamp and the marker ONLY on completion: a skipped or
    failed refresh leaves the stamp armed for the next moment — the
    per-moment subprocess model has no other memory."""
    return _refresh(http, env, deadline_ms, clear=True)


def _maybe_refresh(http: Any, env: dict[str, str],
                   budget_ms: int | None = None) -> bool:
    """Refresh in this process when one is due. Only tests call it, to run
    the due check and the refresh together; the hooks use _start_refresh."""
    return _refresh_due(env) and _refresh_and_clear(http, env, budget_ms)


def _start_refresh(env: dict[str, str]) -> subprocess.Popen | None:
    """Start a detached process for the refresh when one is due.

    The hook calls this after its answer is out. It costs the hook one
    process start; the new process alone waits for the hub, for at most
    ``REFRESH_DEADLINE_S``, and ends after ``WORKER_LIMIT_S``. It shares no
    pipe with the hook, because the launcher waits until those are closed.
    """
    if not _refresh_due(env):
        return None
    # Before the start: the next prompt must not start a second process,
    # and a process that dies early must leave a trace for doctor. Where
    # the marker cannot be written, a snapshot cannot be stored either.
    if not _write_backoff_marker(
            env, _BACKOFF_KIND_UNFINISHED, "unfinished"):
        return None
    # The process runs in a root directory: the hook runs in the plugin
    # directory, which Windows cannot replace while a process is in it.
    child_env = dict(env)
    for key in ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
                "ZCODE_PLUGIN_DATA", "ZMEM_MCP_TOKEN_FILE",
                "SSL_CERT_FILE"):
        value = (child_env.get(key) or "").strip()
        if value and not value.startswith("~"):
            child_env[key] = os.path.abspath(value)
    # Lists. An empty entry means the current directory in PYTHONPATH only.
    for key in ("SSL_CERT_DIR", "PYTHONPATH"):
        if child_env.get(key):
            child_env[key] = os.pathsep.join(
                os.path.abspath(entry)
                for entry in child_env[key].split(os.pathsep)
                if entry or key == "PYTHONPATH")
    kwargs: dict[str, Any] = {"cwd": Path(sys.executable).anchor or None}
    if os.name == "nt":
        # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP: a hidden console of
        # its own. With DETACHED_PROCESS it would have none, and the real
        # interpreter that a venv's python.exe starts would open a window.
        kwargs["creationflags"] = 0x08000000 | 0x00000200
    else:
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve())], env=child_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, **kwargs)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _write_backoff_marker(env, _BACKOFF_KIND_WORKER, "start-failed",
                              _stored_detail(exc))
        return None


def _run_refresh_worker() -> int:
    """The body of the detached process."""
    global _create_dirs
    _create_dirs = False
    # The limit covers what no timeout reaches (a stalled disk). The marker
    # that _start_refresh wrote stays. So does the scratch directory, with
    # decoded memory text, until another refresh runs and sweeps it.
    limit = threading.Timer(WORKER_LIMIT_S, os._exit, (1,))
    limit.daemon = True
    limit.start()
    env = dict(os.environ)
    try:
        if not _broker_dir(env).is_dir():
            return 0  # removed since the start
        from fleet import transport  # noqa: PLC0415
        http = transport.McpHttp(
            url=(env.get("ZMEM_REMOTE_URL", "") or "").strip(),
            executor=transport.DeadlineExecutor(),
            deadline_s=REFRESH_DEADLINE_S)
        done = _refresh_and_clear(http, env, int(REFRESH_DEADLINE_S * 1000))
        return 0 if done else 1
    except Exception as exc:  # noqa: BLE001 - nobody reads this stderr
        # This process never had the lock: _refresh reports its own errors.
        # A refresh that has it replaces or removes this marker at its end.
        _write_backoff_marker(env, _BACKOFF_KIND_WORKER, "worker-error",
                              _stored_detail(exc))
        return 1


def offline_label(env: dict[str, str]) -> str | None:
    """The bare ``[OFFLINE SNAPSHOT r<rev>, <age> old]`` label (None when
    no valid snapshot exists) — the CLI lane's provenance value."""
    _conn, meta = _load(env)
    if _conn is not None:
        _conn.close()
    if _state(meta) != "valid":
        return None
    return _label(meta, time.time())


def _serve_offline_list(env: dict[str, str], namespace: str | None,
                        limit: int = 50,
                        include_superseded: bool = False) -> dict | None:
    """CLI `list` lane: the offline 3-key object + rows from the snapshot.

    Zero-write direct read (mode=ro + query_only); returns None for the
    none/expired states so the caller keeps the hub-unreachable contract.
    """
    conn, meta = _load(env)
    if conn is None:
        return None
    if _state(meta) != "valid":
        conn.close()
        return None
    try:
        where = ""
        params: list = []
        if namespace and namespace != "*":
            where = "WHERE namespace = ?"
            params = [namespace]
        if not include_superseded:
            where = (where + " AND superseded_at IS NULL") if where \
                else "WHERE superseded_at IS NULL"
        params.append(int(limit))
        rows = conn.execute(
            f"SELECT id, namespace, type, content, tags, source_ref, "
            f"confidence, signal, ingestion_ts, superseded_at "
            f"FROM memory {where} ORDER BY ingestion_ts DESC LIMIT ?",
            params).fetchall()
        memories = [{k: row[k] for k in row.keys()} for row in rows]
        return {
            "namespace": namespace or "*",
            "count": len(memories),
            "memories": memories,
        }
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _serve_offline_get(env: dict[str, str], memory_id: str) -> dict | None:
    """CLI `get` lane: one row from the snapshot (None when absent or the
    snapshot is none/expired — the caller keeps the error contract)."""
    conn, meta = _load(env)
    if conn is None:
        return None
    if _state(meta) != "valid":
        conn.close()
        return None
    try:
        row = conn.execute(
            "SELECT id, namespace, type, content, tags, source_ref, "
            "confidence, signal, ingestion_ts, superseded_at "
            "FROM memory WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            return None
        return {k: row[k] for k in row.keys()}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _serve_offline_recent(env: dict[str, str], namespace: str | None,
                          limit: int = 10) -> dict | None:
    """CLI `recent` lane: the 6-key read envelope over the snapshot's most
    recently ingested rows (advisory token accounting — the offline serve
    is a last-resort answer, never a selector substitute for recency)."""
    conn, meta = _load(env)
    if conn is None:
        return None
    if _state(meta) != "valid":
        conn.close()
        return None
    try:
        where = ""
        params: list = []
        if namespace and namespace != "*":
            where = "WHERE namespace = ?"
            params = [namespace]
        where = (where + " AND superseded_at IS NULL") if where \
            else "WHERE superseded_at IS NULL"
        params.append(int(limit))
        rows = conn.execute(
            f"SELECT id, namespace, type, content, tags, source_ref, "
            f"confidence, signal, ingestion_ts, superseded_at "
            f"FROM memory {where} ORDER BY ingestion_ts DESC LIMIT ?",
            params).fetchall()
        results = [{k: row[k] for k in row.keys()} for row in rows]
        from storelib.inject import inject_token_budget  # noqa: PLC0415
        budget = inject_token_budget()
        used = sum(len(str(r.get("content", ""))) // 4 for r in results)
        return {
            "results": results,
            "count": len(results),
            "omitted": 0,
            "injection_risk": 0,
            "tokens_used": min(used, budget),
            "tokens_budget": budget,
        }
    except (sqlite3.Error, Exception):  # noqa: BLE001 - fail to None
        return None
    finally:
        conn.close()


def _serve_offline_read(env: dict[str, str], *, query: str,
                        namespace: str, moment: str, session_id: str,
                        lane: str | None = None,
                        prompt_timestamp: str | None = None,
                        limit: int = 5) -> tuple[dict | None, str]:
    """Serve one read moment from the snapshot via the SAME selector.

    Returns (envelope, state): envelope None when the state is none or
    expired.  Zero-write: the selector runs with ``reserve=False`` and
    ``no_telemetry=True``; the label is prepended to the rendered fence
    as a broker-emitted header line.  ``prompt_timestamp`` (issue #389,
    AC8) threads the submitter's prompt clock into the selector — the
    serve resolves relative temporal phrases at serve time, so it must
    not silently fall back to the serving process's wall clock.
    """
    try:
        conn, meta = _load(env)
    except ValueError as exc:
        # Issue #291: a StoreConfigError (a directory variable naming an
        # existing file) reaches _load through _data_dir's env-synced
        # resolver call, which sits BEFORE the local try below — the
        # fail-open contract (envelope None, state none) must hold for the
        # hermes provider's in-process lane too, not just broker_cli's
        # outer catch. Only the config-refusal ValueError degrades; any
        # other ValueError is a real defect and still raises.
        try:
            import host as _host  # noqa: PLC0415
            if not isinstance(exc, _host.StoreConfigError):
                raise
        except ImportError:
            raise exc
        return None, "none"
    if conn is None:
        return None, "none"
    state = _state(meta)
    if state != "valid":
        conn.close()
        return None, state
    try:
        from storelib.inject import (  # noqa: PLC0415 - lazy by design
            estimate_tokens, inject_token_budget, select_and_budget_for_injection)
        envelope = select_and_budget_for_injection(
            conn, query=query, namespace=namespace, moment=moment,
            session_id=session_id, lane=lane, limit=limit,
            budget_tokens=inject_token_budget(),
            authorized_namespaces=None, reserve=False, no_telemetry=True,
            prompt_timestamp=prompt_timestamp)
    except Exception:  # noqa: BLE001 - the offline serve fails open
        return None, state
    finally:
        conn.close()
    now = time.time()
    label = _label(meta, now)
    rendered = envelope.get("rendered")
    if isinstance(rendered, str) and rendered:
        envelope["rendered"] = label + "\n" + rendered
        # The label is delivered too, so it counts (issue #722).
        envelope["tokens_used"] = estimate_tokens(envelope["rendered"])
    context = envelope.get("context")
    if isinstance(context, str) and context:
        envelope["context"] = label + "\n" + context
    return envelope, state


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fleet import snapshot as _module
    sys.exit(_module._run_refresh_worker())
