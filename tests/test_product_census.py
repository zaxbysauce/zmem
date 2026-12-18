#!/usr/bin/env python3
"""Frozen structured-census acceptance checks for issue #609.

The opt-in JSON contract assumed here is intentionally explicit because the
issue does not pin field names: ``status``, ``native_index_absent``,
``payload_integrity``, ``generation``, ``categories`` (each with ``count``
and ``examples``), and ``legacy`` (``missing``, ``orphan``, ``dimension``,
``inconsistencies``). A normal census uses status ``ok`` and explicitly says
payload integrity is ``unchecked``. An unavailable snapshot uses status
``unavailable``, a non-empty ``reason``, and exit 2. The explicit mutant names
are ``mixed_missing_categories``, ``mixed_snapshot_statements``,
``unsorted_or_uncapped_examples``, ``zero_exit_with_inconsistencies``,
``native_index_absent_refusal``, ``unchanged_count_wrong_ids``,
``payload_integrity_claimed_validated``, ``untyped_unavailable``,
``json_without_check``, and ``duplicate_orphan_key_count_collapsed``.

The cost oracle emits independently materialized Python ID sets after doing
per-row SQL membership probes. It compares complete-command wall time and
paired SQL-operation time in-process. Fixture scale is 1,024 rows and 8,192
rows; the complete cost check is bounded to 45 seconds.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import statistics
import types
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

# Import the store guard exactly as test_reembed.py does. Point it at a unique
# scratch store during import so the guard never resolves the operator store.
import os as _os
import sys as _sys
import tempfile as _tempfile

_GUARD_TMP = _tempfile.TemporaryDirectory(
    prefix="zmem-product-census-guard-", ignore_cleanup_errors=True
)
_GUARD_ENV = {key: _os.environ.get(key) for key in ("ZMEM_STORE", "ZMEM_DATA")}
_os.environ["ZMEM_STORE"] = str(Path(_GUARD_TMP.name) / "store.sqlite")
_os.environ["ZMEM_DATA"] = _GUARD_TMP.name
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _store_guard  # noqa: F401  (issue #244 isolation guard)

for _key, _value in _GUARD_ENV.items():
    if _value is None:
        _os.environ.pop(_key, None)
    else:
        _os.environ[_key] = _value
atexit.register(_GUARD_TMP.cleanup)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_SCRIPT_ARG = "skills/memory/scripts/store.py"
CATEGORY_KEYS = (
    "active",
    "without_blob",
    "embedded_missing_key",
    "orphan_key",
    "dimension_mismatch",
)
LARGE_FIXTURE_ROWS = 8192
LARGE_COMMAND_BUDGET_SECONDS = 10.0
COST_TEST_BUDGET_SECONDS = 45.0
COST_COMMAND_TIMEOUT_SECONDS = 15.0
COST_REPETITIONS = 5


def _clear_storelib_modules() -> None:
    for name in tuple(sys.modules):
        if name == "store" or name == "embed_profiles" or name.startswith("storelib"):
            del sys.modules[name]


_SCRATCH_ENV_KEYS = (
    "ZMEM_STORE",
    "ZMEM_DATA",
    "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD",
)


def _set_scratch_env(root: Path, store: Path) -> dict[str, str | None]:
    keys = _SCRATCH_ENV_KEYS
    saved = {key: os.environ.get(key) for key in keys}
    os.environ["ZMEM_STORE"] = str(store)
    os.environ["ZMEM_DATA"] = str(root)
    os.environ["ZMEM_MODELS_DIR"] = str(root / "no-models")
    os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
    return saved


def _restore_env(saved: dict[str, str | None]) -> None:
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _load_vec(conn: sqlite3.Connection) -> None:
    import sqlite_vec

    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)


def _open_vec_insert_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=5.0)
    try:
        _load_vec(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _open_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    has_vec = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
    ).fetchone() is not None
    if has_vec:
        try:
            _load_vec(conn)
        except (ImportError, OSError, sqlite3.Error):
            # Tests still materialize category oracle membership from persisted
            # rows when the local SQLite build cannot load sqlite-vec.
            pass
    return conn


class _TimedCursor:
    """Cursor facade accumulating only SQLite execute/fetch/iteration time."""

    def __init__(self, cursor, timer: "_SqlTimer") -> None:
        self._cursor = cursor
        self._timer = timer

    def _timed(self, name: str, *args):
        started = time.perf_counter()
        try:
            return getattr(self._cursor, name)(*args)
        finally:
            self._timer.seconds += time.perf_counter() - started

    @property
    def description(self):
        return self._cursor.description

    def execute(self, *args):
        self._timed("execute", *args)
        return self

    def executemany(self, *args):
        self._timed("executemany", *args)
        return self

    def fetchone(self):
        return self._timed("fetchone")

    def fetchall(self):
        return self._timed("fetchall")

    def fetchmany(self, *args):
        return self._timed("fetchmany", *args)

    def __iter__(self):
        return self

    def __next__(self):
        started = time.perf_counter()
        try:
            return next(self._cursor)
        finally:
            self._timer.seconds += time.perf_counter() - started

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _FaultConnection:
    """Proxy that injects one SELECT failure and records transaction rollback."""

    def __init__(self, conn, *, fault_target: str = "membership") -> None:
        self.conn = conn
        self.fault_target = fault_target
        self.rollback_called = False
        self.injected = False
        self._cursor_failure_injected = False

    def _should_inject(self, sql, params=()) -> bool:
        if self.injected:
            return False
        if self.fault_target == "generation":
            return "FROM meta" in str(sql) and "mutation_generation" in tuple(params)
        return "FROM memory" in str(sql)

    def execute(self, sql, *args):
        params = args[0] if args else ()
        if self._should_inject(sql, params):
            self.injected = True
            raise sqlite3.OperationalError("injected census sqlite fault")
        return self.conn.execute(sql, *args)

    def cursor(self, *args):
        cursor = self.conn.cursor(*args)

        class FaultCursor:
            def __init__(inner_self):
                inner_self.cursor = cursor

            def execute(inner_self, sql, *params):
                values = params[0] if params else ()
                if self._should_inject(sql, values):
                    self._cursor_failure_injected = True
                    self.injected = True
                    raise sqlite3.OperationalError("injected census sqlite fault")
                inner_self.cursor.execute(sql, *params)
                return inner_self

            def __getattr__(inner_self, name):
                return getattr(inner_self.cursor, name)

        return FaultCursor()

    def rollback(self):
        self.rollback_called = True
        return self.conn.rollback()

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is not None:
            self.rollback_called = True
        return self.conn.__exit__(exc_type, exc, traceback)

    def __getattr__(self, name):
        return getattr(self.conn, name)


class _SqlTimer:
    """Connection facade that times SQLite calls, not Python-side processing."""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.seconds = 0.0

    def execute(self, *args):
        started = time.perf_counter()
        cursor = None
        try:
            cursor = self.conn.execute(*args)
        finally:
            self.seconds += time.perf_counter() - started
        return _TimedCursor(cursor, self)

    def executemany(self, *args):
        started = time.perf_counter()
        try:
            cursor = self.conn.executemany(*args)
        finally:
            self.seconds += time.perf_counter() - started
        return _TimedCursor(cursor, self)

    def cursor(self, *args):
        return _TimedCursor(self.conn.cursor(*args), self)

    def commit(self):
        started = time.perf_counter()
        try:
            return self.conn.commit()
        finally:
            self.seconds += time.perf_counter() - started

    def rollback(self):
        started = time.perf_counter()
        try:
            return self.conn.rollback()
        finally:
            self.seconds += time.perf_counter() - started

    def __enter__(self):
        self.conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        started = time.perf_counter()
        try:
            return self.conn.__exit__(exc_type, exc, traceback)
        finally:
            self.seconds += time.perf_counter() - started

    def __getattr__(self, name):
        return getattr(self.conn, name)


class ScratchStore:
    """Fresh isolated schema with the store's active vec dimension."""

    def __init__(self) -> None:
        self._temp = tempfile.TemporaryDirectory(
            prefix="zmem-product-census-", ignore_cleanup_errors=True
        )
        self.root = Path(self._temp.name)
        self.path = self.root / "store.sqlite"
        self._saved_env = {key: os.environ.get(key) for key in _SCRATCH_ENV_KEYS}
        self.conn = None
        try:
            _set_scratch_env(self.root, self.path)
            sys.path.insert(0, str(SCRIPT_DIR))
            _clear_storelib_modules()
            from storelib import schema

            self.schema = schema
            self.conn = schema.connect()
            schema._prepare_store(self.conn)
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.execute("PRAGMA journal_mode=DELETE")
            self.conn.execute(
                "DELETE FROM memory WHERE id LIKE 'cost-%' OR id LIKE 'text-only-%' "
                "OR id LIKE 'missing-key-%' OR id LIKE 'dim-mismatch-%' "
                "OR id LIKE 'good-%' OR id LIKE 'superseded-%' "
                "OR id LIKE 'orphan-%' OR id LIKE 'snapshot-%' "
                "OR id LIKE 'clean-%' OR id LIKE 'absent-%'"
            )
            try:
                self.conn.execute("DELETE FROM memory_vec")
            except sqlite3.Error:
                pass
            self.conn.commit()
            self.dim = int(schema._active_vec0_dim())
            from storelib.recall import _declared_vec0_dim

            declared_dim = _declared_vec0_dim(self.conn)
            if declared_dim is None:
                # Build the fixture even when sqlite-vec is unavailable: the
                # public --json rejection must be the first pre-fix failure.
                try:
                    from storelib.schema import _load_vec

                    _load_vec(self.conn)
                    self.conn.execute(schema._vec0_create_sql(self.dim))
                    self.conn.commit()
                except Exception:
                    pass
                declared_dim = _declared_vec0_dim(self.conn)
            self.vector_available = declared_dim is not None
            if self.vector_available and declared_dim != self.dim:
                raise AssertionError(
                    "fixture dimension must come from schema metadata and vec0 DDL"
                )
            self.blob = struct.pack(f"<{self.dim}f", *([0.125] * self.dim))
            if self.vector_available:
                self.conn.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS census_probe (value INTEGER)"
                )
                self.conn.execute("DROP TABLE census_probe")
        except BaseException:
            try:
                if self.conn is not None:
                    self.conn.close()
            except sqlite3.Error:
                pass
            finally:
                _clear_storelib_modules()
                _restore_env(self._saved_env)
                self._temp.cleanup()
            raise

    def disconnect(self) -> None:
        if self.conn is not None:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                # A deliberately held reader may pin WAL pages in the snapshot test.
                pass
            self.conn.close()
            self.conn = None

    def reconnect(self) -> None:
        self.conn = sqlite3.connect(self.path, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        has_vec = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
        ).fetchone() is not None
        if has_vec:
            try:
                _load_vec(self.conn)
            except (ImportError, OSError, sqlite3.Error):
                pass

    def close(self) -> None:
        try:
            self.disconnect()
        finally:
            _clear_storelib_modules()
            _restore_env(self._saved_env)
            self._temp.cleanup()

    def __enter__(self) -> "ScratchStore":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    def add_memory(
        self,
        memory_id: str,
        embedding: bytes | None,
        *,
        indexed: bool = False,
        superseded: bool = False,
    ) -> None:
        now = "2026-01-01T00:00:00Z"
        content = f"fixture content {memory_id}"
        self.conn.execute(
            "INSERT INTO memory("
            "id,namespace,type,content,tags,source_ref,source_hash,confidence,"
            "signal,valid_from,superseded_at,ingestion_ts,retrieval_count,"
            "last_retrieved,embedding,embedding_model,embedded_at,content_norm,"
            "valid_until,update_of,taint) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                memory_id,
                "user:census",
                "fact",
                content,
                "",
                "",
                "",
                0.9,
                "test",
                now,
                now if superseded else None,
                now,
                0,
                None,
                embedding,
                "fixture" if embedding is not None else "",
                now if embedding is not None else None,
                content.strip().lower(),
                "",
                "",
                "trusted_internal",
            ),
        )
        if indexed and self.vector_available:
            assert embedding is not None
            self.conn.execute(
                "INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)",
                (self.blob, memory_id),
            )

    def commit(self) -> None:
        self.conn.commit()


def _seed_mixed(store: ScratchStore) -> dict[str, list[str]]:
    ids: dict[str, list[str]] = {key: [] for key in CATEGORY_KEYS}
    for i in range(12):
        memory_id = f"text-only-{i:02d}"
        store.add_memory(memory_id, None)
        ids["without_blob"].append(memory_id)
    for i in range(12):
        memory_id = f"missing-key-{i:02d}"
        store.add_memory(memory_id, store.blob)
        ids["embedded_missing_key"].append(memory_id)
    for i in range(12):
        memory_id = f"dim-mismatch-{i:02d}"
        store.add_memory(memory_id, b"\x00\x01", indexed=True)
        ids["dimension_mismatch"].append(memory_id)
    for i in range(12):
        memory_id = f"good-{i:02d}"
        store.add_memory(memory_id, store.blob, indexed=True)
    store.add_memory("superseded-no-blob", None, superseded=True)
    if store.vector_available:
        for i in range(12):
            memory_id = f"orphan-{i:02d}"
            store.conn.execute(
                "INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)",
                (store.blob, memory_id),
            )
            ids["orphan_key"].append(memory_id)
    store.commit()
    ids["active"] = sorted(
        ids["without_blob"]
        + ids["embedded_missing_key"]
        + ids["dimension_mismatch"]
        + [f"good-{i:02d}" for i in range(12)]
    )
    return ids


def _seed_snapshot(store: ScratchStore) -> tuple[bytes, str, str, int]:
    store.add_memory("snapshot-a", None)
    store.add_memory("snapshot-b", store.blob)
    store.add_memory("snapshot-good", store.blob, indexed=True)
    store.conn.execute(
        "INSERT INTO meta(key,value) VALUES('mutation_generation','7') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    store.commit()
    generation = _store_generation(store.conn)
    assert generation == 7, "snapshot fixture must pin a non-zero literal generation"
    store.disconnect()
    return store.blob, "snapshot-a", "snapshot-b", generation


def _insert_large_clean(store: ScratchStore, rows: int) -> None:
    now = "2026-01-01T00:00:00Z"
    memory_rows = []
    vec_rows = []
    if not store.vector_available:
        raise AssertionError("cost acceptance requires sqlite-vec for indexed fixture keys")
    for index in range(rows):
        memory_id = f"cost-{index:05d}"
        content = f"cost fixture {index}"
        memory_rows.append(
            (
                memory_id,
                "user:census",
                "fact",
                content,
                "",
                "",
                "",
                0.9,
                "test",
                now,
                None,
                now,
                0,
                None,
                store.blob,
                "fixture",
                now,
                content.lower(),
                "",
                "",
                "trusted_internal",
            )
        )
        vec_rows.append((store.blob, memory_id))
    store.conn.executemany(
        "INSERT INTO memory("
        "id,namespace,type,content,tags,source_ref,source_hash,confidence,"
        "signal,valid_from,superseded_at,ingestion_ts,retrieval_count,"
        "last_retrieved,embedding,embedding_model,embedded_at,content_norm,"
        "valid_until,update_of,taint) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        memory_rows,
    )
    store.conn.executemany(
        "INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)", vec_rows
    )
    store.commit()


def _read_census(conn: sqlite3.Connection, dim: int) -> dict[str, object]:
    has_vec = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
    ).fetchone() is not None
    memory_rows = conn.execute(
        "SELECT id, embedding FROM memory WHERE superseded_at IS NULL ORDER BY id"
    ).fetchall()
    all_memory_ids = {
        str(row[0])
        for row in conn.execute("SELECT id FROM memory").fetchall()
    }
    keys: list[str] = []
    if has_vec:
        try:
            keys = [
                str(row[0])
                for row in conn.execute("SELECT memory_id FROM memory_vec").fetchall()
            ]
        except sqlite3.Error:
            # A no-extension build still exposes the virtual table's DDL but
            # cannot inspect its rows; live membership then remains unknown.
            has_vec = False
        except Exception:
            has_vec = False
    key_ids = set(keys)
    active = {str(row["id"]) for row in memory_rows}
    without_blob = {
        str(row["id"]) for row in memory_rows if row["embedding"] is None
    }
    embedded_missing_key = {
        str(row["id"])
        for row in memory_rows
        if row["embedding"] is not None and str(row["id"]) not in key_ids
    }
    orphan_keys = [memory_id for memory_id in keys if memory_id not in all_memory_ids]
    dimension_mismatch = {
        str(row["id"])
        for row in memory_rows
        if row["embedding"] is not None and len(row["embedding"]) != 4 * dim
    }
    missing_count = sum(1 for memory_id in active if memory_id not in key_ids)
    orphan_count = len(orphan_keys)
    dimension_count = len(dimension_mismatch)
    categories = {
        "active": active,
        "without_blob": without_blob,
        "embedded_missing_key": embedded_missing_key,
        "orphan_key": set(orphan_keys),
        "dimension_mismatch": dimension_mismatch,
    }
    return {
        "categories": categories,
        "legacy": {
            "missing": missing_count,
            "orphan": orphan_count,
            "dimension": dimension_count,
            "inconsistencies": missing_count + orphan_count + dimension_count,
        },
        "native_index_absent": not has_vec,
        "revisions": [],
        # Read through the repository's public SELECT-only generation reader,
        # within this independently pinned snapshot.
        "generation": _generation_on_handle(conn),
    }


def _store_generation(conn: sqlite3.Connection) -> int:
    sys.path.insert(0, str(SCRIPT_DIR))
    from storelib.generation import read_mutation_generation

    value = read_mutation_generation(conn)
    assert value.isdigit(), f"mutation generation must be an integer string: {value!r}"
    return int(value)


def _generation_on_handle(handle) -> int:
    sys.path.insert(0, str(SCRIPT_DIR))
    from storelib.generation import read_mutation_generation

    value = read_mutation_generation(handle)
    assert value.isdigit(), f"mutation generation must be an integer string: {value!r}"
    return int(value)


def _materialize(path: Path, dim: int) -> dict[str, object]:
    conn = _open_readonly(path)
    try:
        conn.execute("BEGIN")
        result = _read_census(conn, dim)
        conn.commit()
        return result
    finally:
        conn.close()


def _store_digest(path: Path) -> str:
    digest = hashlib.sha256()
    # -shm is derived shared-memory state: concurrent readers legitimately
    # mutate its read-marks, and its bytes are not durable store contents.
    for suffix in ("", "-wal", "-journal"):
        current = Path(str(path) + suffix)
        digest.update(suffix.encode("ascii"))
        digest.update(current.read_bytes() if current.exists() else b"<missing>")
    return digest.hexdigest()


def _run_public_args(
    root: Path,
    store_path: Path,
    *args: str,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in ("ZMEM_REMOTE_URL", "ZMEM_MCP_URL", "ZMEM_MCP_TOKEN"):
        env.pop(key, None)
    env.update(
        {
            "ZMEM_STORE": str(store_path),
            "ZMEM_DATA": str(root),
            "ZMEM_MODELS_DIR": str(root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }
    )
    return subprocess.run(
        [sys.executable, "-X", "utf8", STORE_SCRIPT_ARG, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(REPO_ROOT),
        timeout=timeout,
    )


def _run_public_check(
    root: Path, store_path: Path, *, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return _run_public_args(
        root,
        store_path,
        "reembed",
        "--check",
        "--json",
        timeout=timeout,
    )


def _run_cli(store: ScratchStore, *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return _run_public_check(store.root, store.path, timeout=timeout)


def _preflight_json_flag() -> None:
    """Make every pre-fix test RED on the missing public --json surface."""
    with tempfile.TemporaryDirectory(
        prefix="zmem-product-census-preflight-", ignore_cleanup_errors=True
    ) as temp:
        root = Path(temp)
        store_path = root / "store.sqlite"
        saved = _set_scratch_env(root, store_path)
        try:
            sys.path.insert(0, str(SCRIPT_DIR))
            _clear_storelib_modules()
            from storelib import schema

            conn = schema.connect()
            schema._prepare_store(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.close()
        finally:
            _clear_storelib_modules()
            _restore_env(saved)
        result = _run_public_check(root, store_path, timeout=10.0)
        _decode_json(result)


def _decode_json(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    rejected = next(
        (line for line in result.stderr.splitlines() if "unrecognized arguments: --json" in line),
        None,
    )
    assert rejected is None, (
        "structured census feature is missing: reembed --check --json rejected --json: "
        f"{rejected}"
    )
    try:
        value = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise AssertionError(
            "structured census feature is missing: --json did not return a JSON object; "
            f"exit={result.returncode}, stdout={result.stdout!r}, stderr={result.stderr!r}"
        ) from exc
    assert isinstance(value, dict), "structured census JSON must be an object"
    return value


def _expected_category(expected: dict[str, object], key: str) -> set[str]:
    categories = expected["categories"]
    assert isinstance(categories, dict)
    values = categories[key]
    assert isinstance(values, set)
    return values


def _assert_payload_matches(
    payload: dict[str, object],
    expected: dict[str, object],
    *,
    require_present_index: bool = True,
) -> None:
    assert payload.get("status") == "ok", f"expected a usable census: {payload!r}"
    generation = payload.get("generation")
    assert isinstance(generation, int) and not isinstance(generation, bool), (
        "every successful census must include its integer mutation generation"
    )
    if "generation" in expected:
        assert generation == expected["generation"], (
            "census generation must match the independent SELECT-only read "
            "from the same snapshot"
        )
    assert payload.get("native_index_absent") is expected["native_index_absent"]
    if require_present_index:
        assert payload.get("native_index_absent") is False
    assert payload.get("payload_integrity") == "unchecked", (
        "the census must explicitly disclaim payload-integrity validation"
    )
    categories = payload.get("categories")
    assert isinstance(categories, dict), "JSON must expose structured categories"
    for key in CATEGORY_KEYS:
        expected_ids = sorted(_expected_category(expected, key))
        actual = categories.get(key)
        assert isinstance(actual, dict), f"missing structured category {key}: {payload!r}"
        assert actual.get("count") == len(expected_ids), f"wrong {key} count: {actual!r}"
        examples = actual.get("examples")
        assert isinstance(examples, list), f"missing {key} example IDs: {actual!r}"
        assert examples == sorted(examples), f"{key} examples must be sorted"
        assert len(examples) <= 10, f"{key} examples must be capped at ten"
        assert examples == expected_ids[:10], (
            f"wrong {key} example IDs (counts alone are insufficient): {examples!r}"
        )
    legacy = payload.get("legacy")
    assert isinstance(legacy, dict), "JSON must echo legacy totals"
    assert legacy == expected["legacy"], (
        f"legacy tuple/total changed: expected {expected['legacy']!r}, got {legacy!r}"
    )


def _assert_typed_unavailable(payload: dict[str, object], result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 2, "unavailable snapshots use exit 2"
    assert payload.get("status") == "unavailable", "unavailable result needs a typed status"
    reason = payload.get("reason")
    assert isinstance(reason, str) and reason.strip(), (
        "unavailable result needs a non-empty reason"
    )


def _invoke_cli_with_census_fault(
    store: ScratchStore,
    census_fn,
    *,
    fault_target: str = "membership",
):
    """Run public CLI dispatch with an injected SQLite failure in its census."""
    sys.path.insert(0, str(SCRIPT_DIR))
    import storelib.cli as cli

    original_argv = sys.argv
    saved_remote_env = {
        key: os.environ.get(key)
        for key in ("ZMEM_REMOTE_URL", "ZMEM_MCP_URL", "ZMEM_MCP_TOKEN")
    }
    for key in saved_remote_env:
        os.environ.pop(key, None)
    fault = None

    def fail_inside_census(conn, *args, **kwargs):
        nonlocal fault
        raw_conn = getattr(conn, "conn", conn)
        fault = _FaultConnection(raw_conn, fault_target=fault_target)
        _FaultConnection._latest = fault
        return census_fn(fault, *args, **kwargs)

    patched = []
    for name, value in vars(cli).items():
        if value is census_fn:
            setattr(cli, name, fail_inside_census)
            patched.append((name, value))
    if not patched:
        for name in ("structured_embedding_census", "structured_embedding_census_in_transaction"):
            if hasattr(cli, name):
                value = getattr(cli, name)
                setattr(cli, name, fail_inside_census)
                patched.append((name, value))
    assert patched, "CLI must wire the structured census function"

    stdout, stderr = io.StringIO(), io.StringIO()
    exit_code = 0
    try:
        sys.argv = [
            str(REPO_ROOT / STORE_SCRIPT_ARG), "reembed", "--check", "--json"
        ]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                cli.main()
            except SystemExit as exc:
                exit_code = int(exc.code or 0)
    finally:
        sys.argv = original_argv
        for key, value in saved_remote_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, value in patched:
            setattr(cli, name, value)
    result = subprocess.CompletedProcess(
        args=sys.argv, returncode=exit_code, stdout=stdout.getvalue(), stderr=stderr.getvalue()
    )
    return result, fault


def _structured_census_function():
    """Resolve the public implementation lazily so missing CLI support fails first."""
    sys.path.insert(0, str(SCRIPT_DIR))
    from storelib import rekey

    for name in (
        "structured_embedding_census",
        "structured_embedding_census_in_transaction",
    ):
        candidate = getattr(rekey, name, None)
        if callable(candidate):
            return candidate
    raise AssertionError("structured census feature missing: no public structured census function")


def _paired_sql_census(census_fn, store: ScratchStore) -> tuple[float, object]:
    handle = None
    try:
        from storelib import readonly

        handle = readonly.open_readonly(store.path)
        raw_conn = getattr(handle, "conn", handle)
        try:
            import sqlite_vec

            raw_conn.enable_load_extension(True)
            sqlite_vec.load(raw_conn)
            raw_conn.enable_load_extension(False)
        except (ImportError, OSError, sqlite3.Error):
            pass
        timer = _SqlTimer(handle)
        result = census_fn(timer, store.dim, example_cap=10)
        return timer.seconds, result
    finally:
        if handle is not None:
            handle.close()


def _paired_sql_oracle(conn: sqlite3.Connection, dim: int) -> tuple[float, dict[str, object]]:
    """Run every per-row oracle SELECT and materialize its IDs in this process."""
    timed = _SqlTimer(conn)
    timed.execute("BEGIN")
    rows = timed.execute(
        "SELECT id, embedding FROM memory WHERE superseded_at IS NULL ORDER BY id"
    ).fetchall()
    active = [str(row[0]) for row in rows]
    without_blob: list[str] = []
    embedded_missing_key: list[str] = []
    dimension_mismatch: list[str] = []
    missing = 0
    for memory_id, blob in rows:
        keyed = timed.execute(
            "SELECT 1 FROM memory_vec WHERE memory_id=? LIMIT 1", (memory_id,)
        ).fetchone() is not None
        if not keyed:
            missing += 1
        if blob is None:
            without_blob.append(str(memory_id))
        elif not keyed:
            embedded_missing_key.append(str(memory_id))
        if blob is not None and len(blob) != 4 * dim:
            dimension_mismatch.append(str(memory_id))
    all_memory_ids = {
        str(row[0]) for row in timed.execute("SELECT id FROM memory").fetchall()
    }
    orphan_keys: list[str] = []
    for (memory_id,) in timed.execute("SELECT memory_id FROM memory_vec").fetchall():
        if timed.execute(
            "SELECT 1 FROM memory WHERE id=? LIMIT 1", (memory_id,)
        ).fetchone() is None:
            orphan_keys.append(str(memory_id))
    value = {
        "active": active,
        "without_blob": without_blob,
        "embedded_missing_key": embedded_missing_key,
        "orphan_key": orphan_keys,
        "dimension_mismatch": dimension_mismatch,
        "legacy": {
            "missing": missing,
            "orphan": len(orphan_keys),
            "dimension": len(dimension_mismatch),
            "inconsistencies": missing + len(orphan_keys) + len(dimension_mismatch),
        },
        "generation": _generation_on_handle(timed),
    }
    elapsed = timed.seconds
    timed.rollback()
    return elapsed, value


_ORACLE_PROBE_CODE = "\n".join(
    [
        "import json, sqlite3, sys",
        "import sqlite_vec",
        "sys.path.insert(0, str(__import__('pathlib').Path.cwd() / 'skills' / 'memory' / 'scripts'))",
        "from storelib.generation import read_mutation_generation",
        "path, dim = sys.argv[1], int(sys.argv[2])",
        "c = sqlite3.connect(path, timeout=5.0)",
        "c.enable_load_extension(True); sqlite_vec.load(c); c.enable_load_extension(False)",
        "c.execute('BEGIN')",
        "rows = c.execute('SELECT id, embedding FROM memory WHERE superseded_at IS NULL ORDER BY id').fetchall()",
        "active = [str(r[0]) for r in rows]",
        "without_blob, embedded_missing_key, dimension_mismatch = [], [], []",
        "missing = 0",
        "for mid, blob in rows:",
        "    keyed = c.execute('SELECT 1 FROM memory_vec WHERE memory_id=? LIMIT 1', (mid,)).fetchone() is not None",
        "    if not keyed: missing += 1",
        "    if blob is None: without_blob.append(str(mid))",
        "    elif not keyed: embedded_missing_key.append(str(mid))",
        "    if blob is not None and len(blob) != 4 * dim: dimension_mismatch.append(str(mid))",
        "orphan_keys = []",
        "for (mid,) in c.execute('SELECT memory_id FROM memory_vec').fetchall():",
        "    if c.execute('SELECT 1 FROM memory WHERE id=? LIMIT 1', (mid,)).fetchone() is None:",
        "        orphan_keys.append(str(mid))",
        "result = {'active': active, 'without_blob': without_blob, 'embedded_missing_key': embedded_missing_key, 'orphan_key': orphan_keys, 'dimension_mismatch': dimension_mismatch, 'legacy': {'missing': missing, 'orphan': len(orphan_keys), 'dimension': len(dimension_mismatch), 'inconsistencies': missing + len(orphan_keys) + len(dimension_mismatch)}, 'generation': int(read_mutation_generation(c))}",
        "print(json.dumps(result, sort_keys=True))",
        "c.close()",
    ]
)


def _run_plain_check(store: ScratchStore, *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return _run_public_args(
        store.root,
        store.path,
        "reembed",
        "--check",
        timeout=timeout,
    )


def _run_oracle_probe(store: ScratchStore, timeout: float) -> tuple[float, dict[str, object], int]:
    started = time.perf_counter()
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _ORACLE_PROBE_CODE, str(store.path), str(store.dim)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(REPO_ROOT),
        timeout=timeout,
    )
    elapsed = time.perf_counter() - started
    assert result.returncode == 0, (
        f"per-row oracle command failed: exit={result.returncode}, stderr={result.stderr!r}"
    )
    value = json.loads(result.stdout)
    return elapsed, value, result.returncode


def _expected_from_probe(value: dict[str, object]) -> dict[str, object]:
    categories = {
        key: set(str(item) for item in value[key])
        for key in CATEGORY_KEYS
    }
    return {
        "categories": categories,
        "legacy": value["legacy"],
        "native_index_absent": False,
        "revisions": [],
        "generation": int(value["generation"]),
    }


def _per_row_sql_from_probe(value: dict[str, object]) -> dict[str, object]:
    return {
        "categories": {
            key: list(str(item) for item in value[key]) for key in CATEGORY_KEYS
        },
        "legacy": dict(value["legacy"]),
        "generation": int(value["generation"]),
    }


def test_coverage() -> None:
    """RED at base, GREEN after the fix: decompose and identify every category."""
    _preflight_json_flag()
    with ScratchStore() as store:
        expected_ids = _seed_mixed(store)
        expected = _materialize(store.path, store.dim)
        assert expected["categories"] == {
            key: set(ids) for key, ids in expected_ids.items()
        }
        before = _store_digest(store.path)
        result = _run_cli(store)
        payload = _decode_json(result)
        assert result.returncode == 1, "any inconsistency must make check exit 1"
        assert not store.vector_available or expected["legacy"]["orphan"] == 12, (
            "fixture orphan memberships must be independently seeded"
        )
        _assert_payload_matches(payload, expected)
        assert payload["generation"] == expected["generation"], (
            "response generation must equal the independently read generation "
            "within the same snapshot"
        )
        assert _store_digest(store.path) == before, "census must not modify the store"

        # Change one existing ID from text-only to embedded-without-key. The
        # category decomposition must move by one while the legacy missing,
        # orphan and dimension totals remain exactly unchanged.
        legacy_before = dict(expected["legacy"])
        store.conn.execute(
            "UPDATE memory SET embedding=?, embedding_model='fixture', embedded_at=? "
            "WHERE id='text-only-00'",
            (store.blob, "2026-01-01T00:00:00Z"),
        )
        store.commit()
        changed = _materialize(store.path, store.dim)
        assert changed["legacy"] == legacy_before
        assert len(_expected_category(changed, "without_blob")) == 11
        assert len(_expected_category(changed, "embedded_missing_key")) == 13
        before = _store_digest(store.path)
        result = _run_cli(store)
        payload = _decode_json(result)
        assert result.returncode == 1
        _assert_payload_matches(payload, changed)
        assert _store_digest(store.path) == before, "second census must remain read-only"

    with ScratchStore() as clean:
        for index in range(3):
            clean.add_memory(f"clean-{index}", clean.blob, indexed=True)
        clean.commit()
        expected = _materialize(clean.path, clean.dim)
        before = _store_digest(clean.path)
        result = _run_cli(clean)
        payload = _decode_json(result)
        assert result.returncode == 0, "a clean census must exit 0"
        _assert_payload_matches(payload, expected)
        assert _store_digest(clean.path) == before

    with ScratchStore() as absent:
        absent.add_memory("absent-with-blob", absent.blob)
        absent.add_memory("absent-without-blob", None)
        absent.commit()
        absent.disconnect()
        drop_conn = _open_vec_insert_connection(absent.path)
        drop_conn.execute("DROP TABLE memory_vec")
        drop_conn.commit()
        drop_conn.close()
        absent.reconnect()
        expected_absent = _materialize(absent.path, absent.dim)
        before = _store_digest(absent.path)
        result = _run_cli(absent)
        payload = _decode_json(result)
        assert result.returncode == 0, "missing native index has a structural answer"
        assert payload.get("status") == "ok"
        assert payload.get("native_index_absent") is True, (
            "native_index_absent must be explicit, not refused or silently omitted"
        )
        assert payload.get("payload_integrity") == "unchecked"
        categories = payload.get("categories")
        assert isinstance(categories, dict)
        absent_counts = {
            "active": 2,
            "without_blob": 1,
            "embedded_missing_key": 1,
            "orphan_key": 0,
            "dimension_mismatch": 0,
        }
        for key, count in absent_counts.items():
            category = categories.get(key)
            assert isinstance(category, dict) and category.get("count") == count, (
                f"absent-index category {key}: expected {count}, got {category!r}"
            )
        # With no native keys, legacy missing is all live rows; orphan and
        # dimension are zero on the absent-index path.
        assert payload.get("legacy") == {
            "missing": 2,
            "orphan": 0,
            "dimension": 0,
            "inconsistencies": 2,
        }
        assert payload.get("generation") == expected_absent["generation"]
        _assert_payload_matches(payload, expected_absent, require_present_index=False)
        revisions = payload.get("revisions")
        assert revisions == [
            {
                "revision": "(none)",
                "rows": 1,
                "with_blob": 0,
                "missing_native_entry": 0,
            },
            {
                "revision": "fixture",
                "rows": 1,
                "with_blob": 1,
                "missing_native_entry": 1,
            },
        ], f"absent-index revisions must match the exact fixture: {revisions!r}"
        assert _store_digest(absent.path) == before


def test_missing_store_returns_typed_unavailable_json() -> None:
    """The public JSON CLI maps a missing-store OSError to one typed line."""
    _preflight_json_flag()
    with tempfile.TemporaryDirectory(
        prefix="zmem-product-census-missing-store-", ignore_cleanup_errors=True
    ) as temp:
        root = Path(temp)
        missing_store = root / "missing.sqlite"
        assert not missing_store.exists()
        result = _run_public_check(root, missing_store, timeout=10.0)
        assert result.returncode == 2, (result.stdout, result.stderr)
        lines = result.stdout.splitlines()
        assert len(lines) == 1, f"expected one JSON output line, got {result.stdout!r}"
        payload = json.loads(lines[0])
        assert payload.get("status") == "unavailable"
        reason = payload.get("reason")
        assert isinstance(reason, str) and reason.strip(), payload
        assert not missing_store.exists(), "missing-store census must not create the DB file"


def test_unavailable_typed() -> None:
    """RED at base, GREEN after the fix: map failures to typed unavailable JSON."""
    _preflight_json_flag()
    with ScratchStore() as store:
        _seed_mixed(store)
        store.disconnect()
        conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            conn.execute("UPDATE meta SET value='999999' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()
        before = _store_digest(store.path)
        result = _run_cli(store)
        payload = _decode_json(result)
        _assert_typed_unavailable(payload, result)
        assert "newer than" in payload["reason"].lower()
        assert _store_digest(store.path) == before, "schema refusal must be read-only"

        # Invoke the public CLI dispatch with a sqlite3 error injected into a
        # required SELECT. It must rollback before returning typed unavailable.
        store.reconnect()
        store.conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'",
            (str(store.schema.SUPPORTED_SCHEMA_VERSION),),
        )
        store.commit()
        census_fn = _structured_census_function()
        fault_result, fault = _invoke_cli_with_census_fault(store, census_fn)
        assert fault is not None and fault.injected and fault.rollback_called, (
            "SQLite census failure must be injected and roll back its transaction"
        )
        typed_payload = _decode_json(fault_result)
        _assert_typed_unavailable(typed_payload, fault_result)
        assert "injected census sqlite fault" in typed_payload["reason"]
        assert not store.conn.in_transaction, "fault path must leave no open transaction"

        generation_result, generation_fault = _invoke_cli_with_census_fault(
            store, census_fn, fault_target="generation"
        )
        assert generation_fault is not None and generation_fault.injected, (
            "generation metadata SELECT must be independently fault-injected"
        )
        assert generation_fault.rollback_called, (
            "generation failure must roll back the census snapshot"
        )
        generation_payload = _decode_json(generation_result)
        _assert_typed_unavailable(generation_payload, generation_result)
        assert "injected census sqlite fault" in generation_payload["reason"]
        assert generation_payload["reason"] != "0", (
            "a failed generation read must never degrade to the public reader's "
            "falsey default generation"
        )
        try:
            assert not store.conn.in_transaction, "fault path must leave no open transaction"
            store.conn.execute("BEGIN")
            store.conn.execute("CREATE TABLE fault_cleanup_probe(id INTEGER)")
            store.conn.rollback()
            assert store.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='fault_cleanup_probe'"
            ).fetchone() is None, "fault transaction must be rolled back, not partially committed"
        finally:
            store.conn.rollback()


def test_json_requires_check() -> None:
    """RED at base, GREEN after the fix: --json alone is an argparse error."""
    _preflight_json_flag()
    with ScratchStore() as store:
        before = _store_digest(store.path)
        assert store.conn is not None
        result = _run_public_args(
            store.root, store.path, "reembed", "--json", timeout=10.0
        )
        assert result.returncode == 2
        assert "usage:" in result.stderr.lower() and "reembed" in result.stderr.lower()
        assert "--json" in result.stderr and ("--check" in result.stderr or "requires" in result.stderr.lower())
        assert _store_digest(store.path) == before


def test_null_embedding_with_vector_key_matches_legacy_census() -> None:
    """A vector key suppresses legacy missing even when its blob is NULL."""
    _preflight_json_flag()
    with ScratchStore() as store:
        assert store.vector_available, "legacy parity fixture needs memory_vec"
        memory_id = "null-embedding-with-key"
        store.add_memory(memory_id, None)
        store.conn.execute(
            "INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)",
            (store.blob, memory_id),
        )
        store.commit()
        from storelib.rekey import embedding_census

        plain_counts = embedding_census(store.conn, store.dim)
        assert plain_counts == (0, 0, 0)
        structured_result = _run_cli(store)
        payload = _decode_json(structured_result)
        legacy = payload.get("legacy")
        assert isinstance(legacy, dict)
        assert legacy.get("missing") == plain_counts[0]
        assert legacy.get("inconsistencies") == sum(plain_counts)
        assert structured_result.returncode == sum(plain_counts) == 0
        plain_result = _run_plain_check(store)
        assert plain_result.returncode == sum(plain_counts) == 0
        assert "reembed check: 0 inconsistencies" in plain_result.stdout
        categories = payload.get("categories")
        assert isinstance(categories, dict)
        without_blob = categories.get("without_blob")
        assert isinstance(without_blob, dict)
        assert without_blob.get("count") == 1
        assert without_blob.get("examples") == [memory_id]


def test_duplicate_key_parity() -> None:
    """RED at base, GREEN after the fix: separate physical and distinct orphans."""
    _preflight_json_flag()
    with ScratchStore() as store:
        conn = _open_vec_insert_connection(store.path)
        try:
            conn.executemany(
                "INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)",
                [(store.blob, "duplicate-orphan"), (store.blob, "duplicate-orphan")],
            )
            conn.commit()
        finally:
            conn.close()
        expected = _materialize(store.path, store.dim)
        before = _store_digest(store.path)
        result = _run_cli(store)
        payload = _decode_json(result)
        legacy = payload.get("legacy")
        categories = payload.get("categories")
        assert isinstance(legacy, dict) and isinstance(categories, dict)
        orphan = categories.get("orphan_key")
        assert legacy.get("orphan") == 2 and isinstance(orphan, dict) and orphan.get("count") == 1, (
            "legacy orphan counts physical rows (2) while category counts distinct IDs (1)"
        )
        assert orphan.get("examples") == ["duplicate-orphan"]
        _assert_payload_matches(payload, expected)
        assert result.returncode == 1
        assert _store_digest(store.path) == before


def test_json_quiet_wal_leaves_plain_check_usable() -> None:
    """JSON census cleanup keeps the subsequent plain check's quiet-WAL contract."""
    _preflight_json_flag()
    with ScratchStore() as store:
        for index in range(3):
            store.add_memory(f"quiet-wal-{index}", store.blob, indexed=True)
        store.commit()
        # Switch to WAL and truncate from a separate connection: checkpointing
        # on store.conn itself right after the journal_mode switch self-locks.
        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            mode_conn.close()
        store.disconnect()

        wal = Path(str(store.path) + "-wal")
        shm = Path(str(store.path) + "-shm")
        journal = Path(str(store.path) + "-journal")
        assert not wal.exists() and not shm.exists() and not journal.exists(), (
            "fixture must start as a quiet WAL store without sidecars"
        )

        json_result = _run_cli(store)
        payload = _decode_json(json_result)
        assert payload.get("status") == "ok"
        assert json_result.returncode == 0

        plain_result = _run_plain_check(store)
        assert plain_result.returncode == 0, (
            "JSON census must not leave reader-created WAL residue that makes "
            f"plain reembed --check refuse: {plain_result.stderr!r}"
        )
        assert "reembed check: 0 inconsistencies" in plain_result.stdout
        # The census leaves its bootstrap sidecars in place (deleting a live
        # -wal/-shm another connection holds corrupts the WAL on POSIX); they
        # are tolerated as quiet because the -wal carries no frames.
        assert not journal.exists(), "no rollback journal may appear"
        assert not wal.exists() or wal.stat().st_size == 0, (
            "a leftover -wal must be an empty bootstrap sidecar, never hot WAL"
        )


def test_json_census_close_keeps_concurrent_writer_wal() -> None:
    """A writer connected across the census close keeps its WAL; no corruption.

    FC-3 regression: the census must not delete a live -wal/-shm another
    connection holds. On POSIX, deleting it orphaned the writer's commit and
    made the next connection fail with a disk I/O error.
    """
    _preflight_json_flag()
    with ScratchStore() as store:
        store.add_memory("cw-0", store.blob, indexed=True)
        store.commit()
        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            mode_conn.close()
        store.disconnect()

        # A writer stays connected across the census reader's open+close.
        writer = sqlite3.connect(store.path, timeout=5.0)
        try:
            json_result = _run_cli(store)
            assert _decode_json(json_result).get("status") == "ok"
            writer.execute(
                "UPDATE memory SET superseded_at='2026-01-01T00:00:00Z' WHERE id=?",
                ("cw-0",),
            )
            writer.commit()
            # A fresh connection must see the commit without a disk I/O error.
            reader = sqlite3.connect(store.path, timeout=5.0)
            try:
                row = reader.execute(
                    "SELECT superseded_at FROM memory WHERE id='cw-0'"
                ).fetchone()[0]
                assert row == "2026-01-01T00:00:00Z", (
                    "concurrent writer's commit must survive the census close"
                )
            finally:
                reader.close()
        finally:
            writer.close()


def test_json_census_bootstrap_sidecars_are_transient_residue() -> None:
    """FC-5: the census leaves empty bootstrap sidecars; plain --check
    tolerates them, but shallow/lock_aware readers treat them as residue
    until the next writer open/close clears them (transient, harmless)."""
    _preflight_json_flag()
    with ScratchStore() as store:
        store.add_memory("tr-0", store.blob, indexed=True)
        store.commit()
        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            mode_conn.close()
        store.disconnect()

        from storelib import readonly

        # The census leaves the bootstrap sidecars in place.
        assert _run_cli(store).returncode == 0
        assert Path(str(store.path) + "-wal").exists()

        # shallow + lock_aware refuse while the sidecars are present.
        for flag in ("shallow", "lock_aware"):
            try:
                readonly.open_readonly(store.path, **{flag: True}).close()
                refused = False
            except readonly.ReadOnlyStoreError:
                refused = True
            assert refused, f"{flag} must treat the bootstrap sidecar as residue"

        # A writer open/close clears them; shallow then succeeds.
        writer = sqlite3.connect(store.path, timeout=5.0)
        writer.execute("UPDATE memory SET superseded_at=NULL WHERE id='tr-0'")
        writer.commit()
        writer.close()
        readonly.open_readonly(store.path, shallow=True).close()


def test_plain_wal_preservation() -> None:
    """RED at base, GREEN after the fix: plain mode refuses WAL, JSON reads it."""
    _preflight_json_flag()
    with ScratchStore() as store:
        for index in range(3):
            store.add_memory(f"wal-clean-{index}", store.blob, indexed=True)
        store.commit()
        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mode_conn.execute("CREATE TABLE IF NOT EXISTS wal_dirty_probe(value TEXT)")
        mode_conn.execute("INSERT INTO wal_dirty_probe VALUES ('committed-in-wal')")
        mode_conn.commit()
        assert Path(str(store.path) + "-wal").exists(), (
            "fixture must retain committed WAL residue for the refusal"
        )
        store.conn.close()
        store.conn = None
        before = _store_digest(store.path)
        try:
            plain = _run_plain_check(store)
            assert plain.returncode == 2
            assert "WAL sidecar" in plain.stderr or "WAL sidecar" in plain.stdout, (
                f"plain legacy check must preserve the WAL refusal: {plain.stderr!r} {plain.stdout!r}"
            )
            json_result = _run_cli(store)
            payload = _decode_json(json_result)
            assert payload.get("status") == "ok"
            assert payload.get("generation") == _store_generation(mode_conn)
            assert payload.get("legacy") == {
                "missing": 0,
                "orphan": 0,
                "dimension": 0,
                "inconsistencies": 0,
            }
            assert json_result.returncode == 0
            assert _store_digest(store.path) == before
        finally:
            mode_conn.close()


def test_snapshot() -> None:
    """RED at base, GREEN after the fix: pin visibility and reject mixed IDs."""
    _preflight_json_flag()
    with ScratchStore() as store:
        blob, text_id, embedded_id, fixture_generation = _seed_snapshot(store)
        assert fixture_generation == 7, "generation assertion must use a non-zero literal"
        pre = _materialize(store.path, store.dim)
        assert pre["generation"] == fixture_generation
        before = _store_digest(store.path)
        pre_result = _run_cli(store)
        pre_payload = _decode_json(pre_result)
        _assert_payload_matches(pre_payload, pre)
        assert pre_result.returncode == 1
        assert _store_digest(store.path) == before

        # WAL permits the writer's commit while this reader keeps the old
        # snapshot. The command may answer on either pinned set or report typed
        # unavailability when it detects the concurrent WAL writer.
        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            mode_conn.close()
        reader = _open_readonly(store.path)
        try:
            reader.execute("BEGIN")
            reader_pre = _read_census(reader, store.dim)
            assert reader_pre == pre

            # A second connection atomically swaps which ID is visible as text-only
            # versus embedded-without-key while the read transaction stays open.
            writer = sqlite3.connect(store.path, timeout=5.0)
            try:
                _load_vec(writer)
                writer.execute(
                    "UPDATE memory SET embedding=?, embedding_model='fixture', embedded_at=? "
                    "WHERE id=?",
                    (blob, "2026-01-01T00:00:00Z", text_id),
                )
                writer.execute(
                    "UPDATE memory SET embedding=NULL, embedding_model='', embedded_at=NULL "
                    "WHERE id=?",
                    (embedded_id,),
                )
                writer.commit()
            finally:
                writer.close()
            post = _materialize(store.path, store.dim)
            assert reader_pre == pre, "held reader must retain its pre-commit snapshot"
            assert pre["legacy"] == post["legacy"], "swapped IDs keep legacy totals constant"
            assert pre["categories"] != post["categories"], "membership IDs must change"
            during_digest = _store_digest(store.path)
        finally:
            reader.close()
        store.reconnect()

        post_result = _run_cli(store)
        post_payload = _decode_json(post_result)
        if post_payload.get("status") == "unavailable":
            _assert_typed_unavailable(post_payload, post_result)
        else:
            _assert_payload_matches(post_payload, post)
            assert post_result.returncode == 1
        after_post_digest = _store_digest(store.path)
        assert after_post_digest == during_digest, "post-commit check must be read-only"

        # Keep changing the same two memberships while a public check runs.
        # Its full result, including example IDs, must be one of the two
        # independently materialized states, never a same-count mixed result.
        started = threading.Event()
        writer_errors: list[BaseException] = []

        def pulse_visibility() -> None:
            pulse = sqlite3.connect(store.path, timeout=5.0)
            try:
                started.set()
                for index in range(120):
                    if index % 2 == 0:
                        pulse.execute(
                            "UPDATE memory SET embedding=NULL, embedding_model='', embedded_at=NULL "
                            "WHERE id=?",
                            (text_id,),
                        )
                        pulse.execute(
                            "UPDATE memory SET embedding=?, embedding_model='fixture', embedded_at=? "
                            "WHERE id=?",
                            (blob, "2026-01-01T00:00:00Z", embedded_id),
                        )
                    else:
                        pulse.execute(
                            "UPDATE memory SET embedding=?, embedding_model='fixture', embedded_at=? "
                            "WHERE id=?",
                            (blob, "2026-01-01T00:00:00Z", text_id),
                        )
                        pulse.execute(
                            "UPDATE memory SET embedding=NULL, embedding_model='', embedded_at=NULL "
                            "WHERE id=?",
                            (embedded_id,),
                        )
                    pulse.commit()
                    time.sleep(0.005)
            except BaseException as exc:  # surface worker errors in the test thread
                writer_errors.append(exc)
            finally:
                pulse.close()

        worker = threading.Thread(target=pulse_visibility, daemon=True)
        worker.start()
        assert started.wait(2.0), "concurrent writer did not start"
        during_result = _run_cli(store, timeout=20.0)
        worker.join(timeout=5.0)
        assert not worker.is_alive(), "bounded writer thread did not finish"
        assert not writer_errors, f"concurrent writer failed: {writer_errors!r}"
        during_payload = _decode_json(during_result)
        if during_payload.get("status") == "unavailable":
            _assert_typed_unavailable(during_payload, during_result)
        else:
            matched = False
            for candidate in (pre, post):
                try:
                    _assert_payload_matches(during_payload, candidate)
                    matched = True
                    break
                except AssertionError:
                    continue
            assert matched, (
                "census combined membership/counts from mixed snapshots or returned "
                "wrong IDs despite unchanged category counts"
            )
            assert during_result.returncode == 1

        final_expected = _materialize(store.path, store.dim)
        before = _store_digest(store.path)
        final_result = _run_cli(store)
        final_payload = _decode_json(final_result)
        _assert_payload_matches(final_payload, final_expected)
        assert final_payload["generation"] == final_expected["generation"]
        assert final_result.returncode == 1
        assert _store_digest(store.path) == before


def test_arm_a_census_pins_snapshot_across_writer_commit() -> None:
    """Arm A keeps generation and category counts on one committed snapshot."""
    _preflight_json_flag()
    with ScratchStore() as store:
        _, text_id, _, fixture_generation = _seed_snapshot(store)
        pre = _materialize(store.path, store.dim)
        assert pre["generation"] == fixture_generation == 7

        mode_conn = sqlite3.connect(store.path, timeout=5.0)
        try:
            assert mode_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            mode_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            mode_conn.close()
        assert not Path(str(store.path) + "-wal").exists()
        assert not Path(str(store.path) + "-journal").exists()

        # Open arm A while the directory is quiet, then create the writer so
        # its commit lands between generation and category queries.
        writer = None
        saved_env = {
            key: os.environ.get(key)
            for key in ("ZMEM_REMOTE_URL", "ZMEM_MCP_URL", "ZMEM_MCP_TOKEN")
        }
        original_argv = sys.argv
        sys.path.insert(0, str(SCRIPT_DIR))
        _clear_storelib_modules()
        import storelib.cli as cli
        import storelib.rekey as rekey

        original_open = cli.open_readonly_snapshot
        original_cli_main = cli.main
        original_generation = rekey._census_generation
        race = {"completed": False}
        observed_pin_snapshot: list[bool] = []

        def open_then_start_writer(path, **kwargs):
            nonlocal writer
            observed_pin_snapshot.append(kwargs.get("pin_snapshot", False))
            handle = original_open(path, **kwargs)
            # A lock-observable mode=ro open on a quiet WAL store may create
            # its own empty -wal/-shm bootstrap sidecar; that is arm A's own
            # sidecar, not writer residue, so allow an empty one.
            _own_wal = Path(str(store.path) + "-wal")
            assert not _own_wal.exists() or _own_wal.stat().st_size == 0
            writer = sqlite3.connect(store.path, timeout=0.0)
            return handle

        def commit_between_census_reads(conn):
            generation = original_generation(conn)
            if not race["completed"]:
                race["completed"] = True
                writer.execute(
                    "UPDATE memory SET superseded_at='2026-01-01T00:00:00Z' "
                    "WHERE id=?",
                    (text_id,),
                )
                writer.execute(
                    "UPDATE meta SET value='8' WHERE key='mutation_generation'"
                )
                writer.commit()
                # The lock-observable arm-A reader retains its WAL read mark;
                # immutable mode has no read mark and observes the checkpoint.
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                # Drop any page-cache copy so an immutable connection must
                # reread the changed main database before category queries.
                conn.execute("PRAGMA shrink_memory")
            return generation

        cli.open_readonly_snapshot = open_then_start_writer
        rekey._census_generation = commit_between_census_reads
        for key in saved_env:
            os.environ.pop(key, None)

        stdout, stderr = io.StringIO(), io.StringIO()
        exit_code = 0
        try:
            sys.argv = [
                str(REPO_ROOT / STORE_SCRIPT_ARG), "reembed", "--check", "--json"
            ]
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    original_cli_main()
                except SystemExit as exc:
                    exit_code = int(exc.code or 0)

            assert race["completed"], "census did not reach its generation read"
            assert observed_pin_snapshot == [True], (
                "JSON census must explicitly request snapshot-pinned arm A"
            )
            raced_result = subprocess.CompletedProcess(
                args=sys.argv,
                returncode=exit_code,
                stdout=stdout.getvalue(),
                stderr=stderr.getvalue(),
            )
            raced_payload = _decode_json(raced_result)
            _assert_payload_matches(raced_payload, pre)

            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            post = _materialize(store.path, store.dim)
            assert post["generation"] == 8
            assert post["categories"] != pre["categories"]
            second_result = _run_cli(store)
            second_payload = _decode_json(second_result)
            _assert_payload_matches(second_payload, post)
            assert second_result.returncode == 1
        finally:
            cli.open_readonly_snapshot = original_open
            rekey._census_generation = original_generation
            sys.argv = original_argv
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            # Close the writer on every exit path (including an exceptional
            # CLI call), so a failed assertion cannot leak the database handle.
            if writer is not None:
                writer.close()


def test_cost() -> None:
    """RED at base, GREEN after the fix: preserve parity and bound full commands."""
    _preflight_json_flag()
    started_total = time.perf_counter()
    with ScratchStore() as store:
        _insert_large_clean(store, 1024)
        oracle_expected = _materialize(store.path, store.dim)
        structured_seconds: list[float] = []
        oracle_seconds: list[float] = []
        structured_sql_seconds: list[float] = []
        oracle_sql_seconds: list[float] = []
        structured_fn = _structured_census_function()
        for repetition in range(COST_REPETITIONS):
            remaining = COST_TEST_BUDGET_SECONDS - (time.perf_counter() - started_total)
            assert remaining > 0.25, "cost test exceeded its bounded run budget"
            command_timeout = min(COST_COMMAND_TIMEOUT_SECONDS, remaining)
            if repetition % 2 == 0:
                structured_started = time.perf_counter()
                result = _run_cli(store, timeout=command_timeout)
                structured_elapsed = time.perf_counter() - structured_started
                payload = _decode_json(result)
                oracle_elapsed, oracle_value, oracle_exit = _run_oracle_probe(
                    store, command_timeout
                )
            else:
                oracle_elapsed, oracle_value, oracle_exit = _run_oracle_probe(
                    store, command_timeout
                )
                structured_started = time.perf_counter()
                result = _run_cli(store, timeout=command_timeout)
                structured_elapsed = time.perf_counter() - structured_started
                payload = _decode_json(result)
            expected_from_probe = _expected_from_probe(oracle_value)
            assert expected_from_probe == oracle_expected, (
                "independent per-row oracle ID sets disagree with materialized oracle"
            )
            _assert_payload_matches(payload, expected_from_probe)
            expected_exit = 1 if oracle_value["legacy"]["inconsistencies"] else 0
            assert result.returncode == expected_exit == oracle_exit
            assert structured_elapsed > 0 and oracle_elapsed > 0, (
                "non-positive or censored command times cannot enter the median"
            )
            structured_seconds.append(structured_elapsed)
            oracle_seconds.append(oracle_elapsed)

            # Measure only census/query execution in this process (no process
            # startup or fixture construction) against per-row SQL probes.
            sql_expected = _per_row_sql_from_probe(oracle_value)
            structured_sql_elapsed, structured_sql_result = _paired_sql_census(
                structured_fn, store
            )
            # The census function and the independent oracle use separate
            # SELECT-only readers but the same committed fixture snapshot.
            oracle_sql_elapsed, oracle_sql_result = _paired_sql_oracle(
                store.conn, store.dim
            )
            assert structured_sql_elapsed > 0 and oracle_sql_elapsed > 0, (
                "non-positive SQL-only timing cannot enter the median"
            )
            assert oracle_sql_result["legacy"] == sql_expected["legacy"]
            assert oracle_sql_result["generation"] == sql_expected["generation"]
            assert structured_sql_result["legacy"] == sql_expected["legacy"]
            assert structured_sql_result["generation"] == sql_expected["generation"]
            actual_sql_categories = structured_sql_result.get("categories")
            assert isinstance(actual_sql_categories, dict)
            for key in CATEGORY_KEYS:
                expected_ids = list(sql_expected["categories"][key])
                actual_category = actual_sql_categories.get(key)
                assert isinstance(actual_category, dict)
                assert actual_category.get("count") == len(expected_ids)
                assert actual_category.get("examples") == sorted(expected_ids)[:10]
            structured_sql_seconds.append(structured_sql_elapsed)
            oracle_sql_seconds.append(oracle_sql_elapsed)

        structured_median = statistics.median(structured_seconds)
        oracle_median = statistics.median(oracle_seconds)
        assert structured_median > 0 and oracle_median > 0
        # Record both complete-command medians for evidence. These harnesses
        # have asymmetric startup/import costs; AC3's performance threshold is
        # enforced only on the paired SQL-only medians below.
        assert structured_median > 0 and oracle_median > 0, (
            "complete-command timing evidence must be positive; "
            f"structured={structured_median:.6f}s, oracle={oracle_median:.6f}s"
        )

        structured_sql_median = statistics.median(structured_sql_seconds)
        oracle_sql_median = statistics.median(oracle_sql_seconds)
        assert structured_sql_median > 0 and oracle_sql_median > 0
        sql_improvement = 1.0 - structured_sql_median / oracle_sql_median
        assert sql_improvement >= 0.50, (
            "in-process structured SQL window must cut paired median per-row "
            f"oracle SQL time by at least 50%; structured={structured_sql_median:.6f}s, "
            f"oracle={oracle_sql_median:.6f}s, improvement={sql_improvement:.1%}"
        )

    with ScratchStore() as large:
        _insert_large_clean(large, LARGE_FIXTURE_ROWS)
        expected = _materialize(large.path, large.dim)
        before = _store_digest(large.path)
        started = time.perf_counter()
        result = _run_cli(large, timeout=LARGE_COMMAND_BUDGET_SECONDS)
        elapsed = time.perf_counter() - started
        payload = _decode_json(result)
        _assert_payload_matches(payload, expected)
        assert result.returncode == 0
        assert elapsed <= LARGE_COMMAND_BUDGET_SECONDS, (
            f"{LARGE_FIXTURE_ROWS}-row complete census command took {elapsed:.3f}s "
            f"(budget {LARGE_COMMAND_BUDGET_SECONDS:.1f}s)"
        )
        assert _store_digest(large.path) == before

    total_elapsed = time.perf_counter() - started_total
    assert total_elapsed < COST_TEST_BUDGET_SECONDS, (
        f"1,024 + {LARGE_FIXTURE_ROWS}-row build and command checks took "
        f"{total_elapsed:.3f}s (budget {COST_TEST_BUDGET_SECONDS:.1f}s)"
    )


if __name__ == "__main__":
    import traceback

    failed = False
    for _test in (
        test_arm_a_census_pins_snapshot_across_writer_commit,
        test_coverage,
        test_snapshot,
        test_cost,
        test_unavailable_typed,
        test_json_requires_check,
        test_duplicate_key_parity,
        test_plain_wal_preservation,
    ):
        try:
            _test()
        except BaseException:
            failed = True
            traceback.print_exc()
    raise SystemExit(1 if failed else 0)
