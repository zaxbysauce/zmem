"""Public managed-store CLI contract tests for issue #610.
The pinned provider fixture is loopback-only. Supports pytest and direct CI use.
"""
from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 store isolation guard)
import hashlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
STORE_PY = ROOT / "skills" / "memory" / "scripts" / "store.py"
SPACE_META_KEY = "managed_embedding_space"
BYTES_META_KEY = "managed_embedding_bytes"
SPACE_PREFIX = "zmem-space-v1:"
NAMESPACE = "project:product-setup-610"
MAX_OUTPUT_BYTES = 64 * 1024
PIPE_CHUNK_BYTES = 8 * 1024

def _space_config(revision: str = "setup-fixture-v1") -> dict:
    return {
        "revision": revision,
        "model_sha256": "a" * 64,
        "tokenizer_sha256": "b" * 64,
        "dimensions": 2,
        "max_tokens": 32,
        "pooling": "mean",
        "normalization": "l2",
        "query_instruction": "",
        "document_instruction": "",
    }

def _marker(space: dict) -> str:
    identity = {"family": "embedding", **space, "contract": 1}
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return SPACE_PREFIX + hashlib.sha256(canonical.encode("ascii")).hexdigest()

def _vector(item: str) -> list[float]:
    if item in {"q2", "d2"}:
        return [0.0, 1.0]
    return [1.0, 0.0]

class _ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_POST(self):
        with self.server.request_lock:
            self.server.request_count += 1
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > 64 * 1024:
            self.send_error(413)
            return
        request = json.loads(self.rfile.read(length))
        inputs = request.get("inputs")
        kind = request.get("kind")
        if kind not in {"query", "document"} or not isinstance(inputs, list):
            self.send_error(400)
            return
        response = {
            "space": request["space"],
            "request_id": request["request_id"],
            "outputs": [_vector(item) for item in inputs],
        }
        encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
    def log_message(self, _format, *_args):
        return

class _LoopbackProvider:
    def __enter__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
        self.server.daemon_threads = True
        self.server.request_lock = threading.Lock()
        self.server.request_count = 0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/embed"
        return self
    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise AssertionError("loopback provider thread did not stop")
    @property
    def request_count(self):
        with self.server.request_lock:
            return self.server.request_count

def _write_provider_config(root: Path, url: str, revision: str = "setup-fixture-v1") -> tuple[Path, str]:
    space = _space_config(revision)
    reference = {
        "space": _marker(space)[len(SPACE_PREFIX):],
        "reference": "issue 610 deterministic loopback fixture",
        "query": {"inputs": ["q1", "q2"], "outputs": [[1.0, 0.0], [0.0, 1.0]]},
        "document": {"inputs": ["d1", "d2"], "outputs": [[1.0, 0.0], [0.0, 1.0]]},
    }
    fixture_path = root / "provider-reference.json"
    fixture_bytes = json.dumps(reference, sort_keys=True, separators=(",", ":")).encode("utf-8")
    fixture_path.write_bytes(fixture_bytes)
    config = {
        "version": 1,
        "embedding": {
            "space": space,
            "backend": {
                "device": "remote",
                "url": url,
                "token_env": "ZMEM_PRODUCT_SETUP_TOKEN",
                "ca_file": None,
                "allow_private_http": True,
                "timeout_ms": 2000,
            },
            "fallback": None,
            "fixture_path": str(fixture_path),
            "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
        },
        "reranking": None,
    }
    config_path = root / "provider-config.json"
    config_path.write_text(json.dumps(config, sort_keys=True), encoding="utf-8")
    return config_path, _marker(space)

def _environment(root: Path, *, profile: str = "managed", config: Path | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")}
    env.update({
        "ZMEM_HOME": str(ROOT),
        "ZMEM_STORE": str(root / "store.sqlite"),
        "ZMEM_DATA": str(root),
        "ZMEM_EMBED_PROFILE": profile,
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_PRODUCT_SETUP_TOKEN": "loopback-only-test-token",
    })
    if config is not None:
        env["ZMEM_PROVIDER_CONFIG"] = str(config)
    return env

def _read_bounded(stream, output: bytearray, too_large: threading.Event, process) -> None:
    while True:
        chunk = stream.read(PIPE_CHUNK_BYTES)
        if not chunk:
            return
        if len(output) + len(chunk) > MAX_OUTPUT_BYTES:
            too_large.set()
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass
            continue
        output.extend(chunk)

def _start(root: Path, *argv: str, profile: str = "managed", config: Path | None = None,
           extra_env: dict[str, str] | None = None):
    process = subprocess.Popen(
        [sys.executable, "-X", "utf8", str(STORE_PY), *argv],
        cwd=ROOT,
        env={**_environment(root, profile=profile, config=config), **(extra_env or {})},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Pump bytes from both pipes as the child writes, stopping it if either
    # stream exceeds the finite evidence cap instead of buffering to completion.
    state = {
        "stdout": bytearray(),
        "stderr": bytearray(),
        "too_large": threading.Event(),
        "reader_errors": [],
        "threads": [],
    }
    for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
        def pump(stream=stream, output=state[name]):
            try:
                _read_bounded(stream, output, state["too_large"], process)
            except BaseException as exc:
                state["reader_errors"].append(exc)
                if process.poll() is None:
                    process.kill()
        thread = threading.Thread(
            target=pump,
            daemon=True,
        )
        thread.start()
        state["threads"].append(thread)
    return process, state

def _finish(process, state, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        process.wait(timeout=5)
        _join_pumps(state)
        raise AssertionError(f"CLI exceeded its {timeout}s timeout")
    _join_pumps(state)
    if state["reader_errors"]:
        raise AssertionError(f"CLI output reader failed: {state['reader_errors'][0]!r}")
    if state["too_large"].is_set():
        raise AssertionError(f"CLI exceeded its {MAX_OUTPUT_BYTES}-byte output cap")
    return subprocess.CompletedProcess(
        process.args,
        process.returncode,
        bytes(state["stdout"]).decode("utf-8", "replace"),
        bytes(state["stderr"]).decode("utf-8", "replace"),
    )

def _join_pumps(state) -> None:
    for thread in state["threads"]:
        thread.join(timeout=5)
        if thread.is_alive():
            raise AssertionError("CLI output reader did not stop after child exit")

def _stop(process, state) -> None:
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
        process.wait(timeout=5)
    _join_pumps(state)

def _run(root: Path, *argv: str, profile: str = "managed", config: Path | None = None,
         extra_env: dict[str, str] | None = None):
    process, state = _start(
        root, *argv, profile=profile, config=config, extra_env=extra_env
    )
    try:
        return _finish(process, state)
    except BaseException:
        _stop(process, state)
        raise

def _json_object(stdout: str) -> dict:
    try:
        value = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"CLI did not emit one JSON object: {stdout[:1000]}") from exc
    if not isinstance(value, dict):
        raise AssertionError("CLI JSON response was not an object")
    return value

def _json_result(result: subprocess.CompletedProcess[str]) -> dict:
    if result.returncode != 0:
        raise AssertionError(f"CLI exited {result.returncode}: {result.stderr[:1000]}")
    return _json_object(result.stdout)

def _assert_rebuild_refusal(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 1, result.stderr[:1000]
    payload = _json_object(result.stdout)
    assert payload.get("reason") == "rebuild_required"
    assert payload.get("enrollment") == "rebuild_required"
    assert payload.get("next_command") == "reembed --all --dry-run"

def _snapshot(store: Path) -> tuple[list[tuple], list[tuple], list[tuple]]:
    if not store.exists():
        return [], [], []
    uri = store.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        metadata = conn.execute("SELECT key, value FROM meta ORDER BY key").fetchall()
        rows = conn.execute(
            "SELECT id, content, embedding, embedding_model FROM memory ORDER BY id"
        ).fetchall()
        schema = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()
    return metadata, rows, schema

def test_ready():
    with tempfile.TemporaryDirectory(prefix="zmem-setup-ready-") as raw:
        root = Path(raw)
        with _LoopbackProvider() as provider:
            config, marker = _write_provider_config(root, provider.url)
            # The pre-existing human output remains byte-for-byte stable.
            bare = _run(root, "init", config=config)
            assert bare.returncode == 0, bare.stderr
            assert bare.stdout.strip() == f"[zmem] store ready at {root / 'store.sqlite'}"
            ready = _json_result(_run(root, "init", "--json", config=config))
            assert provider.request_count == 0
            assert ready.get("storage") == "initialized"
            assert ready.get("enrollment") == "required"
            assert ready.get("inference") == "configured_unverified"
            assert ready.get("next_command") == "init --enroll"
            metadata, rows, schema = _snapshot(root / "store.sqlite")
            assert dict(metadata).get(SPACE_META_KEY) is None
            assert rows == []
            assert marker.startswith(SPACE_PREFIX)
            assert provider.request_count == 0
        with tempfile.TemporaryDirectory(prefix="zmem-setup-unconfigured-") as raw_unconfigured:
            unconfigured = Path(raw_unconfigured)
            response = _json_result(_run(unconfigured, "init", "--json"))
            assert response.get("storage") == "initialized"
            assert response.get("inference") not in {
                "available", "ready", "configured_unverified",
            }
            assert response.get("reason")
            assert response.get("next_command") != "init --enroll"

def test_enroll():
    with tempfile.TemporaryDirectory(prefix="zmem-setup-enroll-") as raw:
        root = Path(raw)
        with _LoopbackProvider() as provider:
            config, expected_marker = _write_provider_config(root, provider.url)
            ready = _json_result(_run(root, "init", "--json", config=config))
            assert ready.get("enrollment") == "required"
            first = _json_result(_run(root, "init", "--enroll", "--json", config=config))
            assert first.get("enrollment") == "bound"
            assert first.get("changed") is True
            metadata, rows, schema = _snapshot(root / "store.sqlite")
            assert dict(metadata).get(SPACE_META_KEY) == expected_marker
            assert dict(metadata).get(BYTES_META_KEY) == "8"
            assert dict(metadata).get("mutation_generation") == "1"
            assert {name for kind, name, _sql in schema if kind == "trigger"} >= {
                "zmem_managed_embedding_insert", "zmem_managed_embedding_update",
            }
            assert rows == []
            assert provider.request_count == 0
            replay = _json_result(_run(root, "init", "--enroll", "--json", config=config))
            assert replay.get("enrollment") == "bound"
            assert replay.get("changed") is False
            assert _snapshot(root / "store.sqlite") == (metadata, rows, schema)
            assert provider.request_count == 0
            added = _json_result(_run(
                root, "add", "--namespace", NAMESPACE, "--type", "fact",
                "--content", "alpha setup memory is retrievable", "--signal", "user", "--json",
                config=config,
            ))
            memory_id = added.get("id")
            assert isinstance(memory_id, str) and memory_id
            assert provider.request_count > 0
            _metadata, populated_rows, populated_schema = _snapshot(root / "store.sqlite")
            assert populated_rows[0][2] and populated_rows[0][3] == expected_marker
            has_vec = any(name == "memory_vec" for _kind, name, _sql in populated_schema)
            query = "orion" if has_vec else "alpha"
            if has_vec:
                conn = sqlite3.connect((root / "store.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
                import sqlite_vec
                conn.enable_load_extension(True); sqlite_vec.load(conn)
                try:
                    fts = conn.execute("SELECT count(*) FROM memory_fts WHERE memory_fts MATCH 'orion'").fetchone()[0]
                    vec = conn.execute("SELECT count(*) FROM memory_vec WHERE memory_id=?", (memory_id,)).fetchone()[0]
                finally:
                    conn.close()
                assert fts == 0 and vec > 0
            found = _json_result(_run(
                root, "recall", "--query", query, "--namespace", NAMESPACE,
                "--limit", "5", "--hybrid", "--json", config=config,
            ))
            hits = [row for row in found.get("results", []) if row.get("id") == memory_id]
            assert hits, f"recall did not return the inserted memory for {query!r}"
            assert "orion" not in hits[0].get("content", "").casefold()

            populated_snapshot = _snapshot(root / "store.sqlite")
            populated_replay = _json_result(
                _run(root, "init", "--enroll", "--json", config=config)
            )
            assert populated_replay.get("enrollment") == "bound"
            assert populated_replay.get("changed") is False
            assert _snapshot(root / "store.sqlite") == populated_snapshot


def test_store_busy_json():
    """Public init commands return a stable lock error without mutating state."""
    with _LoopbackProvider() as provider:
        for command in (("init", "--json"), ("init", "--enroll", "--json")):
            with tempfile.TemporaryDirectory(prefix="zmem-setup-busy-") as raw:
                root = Path(raw)
                config, _marker = _write_provider_config(root, provider.url)
                ready = _run(root, "init", "--json", config=config)
                assert ready.returncode == 0, ready.stderr
                before = _snapshot(root / "store.sqlite")
                writer = sqlite3.connect(
                    root / "store.sqlite", timeout=0, isolation_level=None
                )
                try:
                    writer.execute("BEGIN IMMEDIATE")
                    result = _run(root, *command, config=config)
                finally:
                    if writer.in_transaction:
                        writer.rollback()
                    writer.close()
                assert result.returncode == 2, result.stderr[:1000]
                payload = _json_object(result.stdout)
                assert payload.get("reason") == "store_busy"
                assert _snapshot(root / "store.sqlite") == before
                assert provider.request_count == 0


def test_refuse():
    with _LoopbackProvider() as provider:
        with tempfile.TemporaryDirectory(prefix="zmem-setup-refuse-empty-") as raw_unbound:
            root = Path(raw_unbound)
            config, _marker = _write_provider_config(root, provider.url)

            # A populated legacy store cannot acquire a managed marker by
            # relabeling its existing vectors.
            initialized = _run(root, "init", profile="fake")
            assert initialized.returncode == 0, initialized.stderr
            seeded = _run(
                root, "add", "--namespace", NAMESPACE, "--type", "fact",
                "--content", "legacy content must remain unchanged", "--signal", "user", "--json",
                profile="fake",
            )
            assert seeded.returncode == 0, seeded.stderr
            before = _snapshot(root / "store.sqlite")
            refused = _run(root, "init", "--enroll", "--json", config=config)
            _assert_rebuild_refusal(refused)
            assert _snapshot(root / "store.sqlite") == before
            assert dict(before[0]).get(SPACE_META_KEY) is None

        with tempfile.TemporaryDirectory(prefix="zmem-setup-refuse-interrupt-") as raw_interrupt:
            root = Path(raw_interrupt)
            config, _marker = _write_provider_config(root, provider.url)
            initialized = _run(root, "init", config=config)
            assert initialized.returncode == 0, initialized.stderr
            conn = sqlite3.connect(root / "store.sqlite")
            try:
                conn.execute(
                    "CREATE TRIGGER fail_managed_enrollment_bytes BEFORE INSERT ON meta "
                    "WHEN NEW.key = 'managed_embedding_bytes' "
                    "BEGIN SELECT RAISE(ABORT, 'injected enrollment interruption'); END"
                )
            finally:
                conn.close()
            before = _snapshot(root / "store.sqlite")
            interrupted = _run(root, "init", "--enroll", "--json", config=config)
            assert interrupted.returncode == 1
            error = _json_object(interrupted.stdout)
            assert error.get("reason") == "storage_error"
            assert "injected enrollment interruption" in interrupted.stderr
            assert _snapshot(root / "store.sqlite") == before
            metadata = dict(before[0])
            assert metadata.get(SPACE_META_KEY) is None
            assert metadata.get(BYTES_META_KEY) is None
            assert metadata.get("embedding_profile") is None
            assert any(row[1] == "fail_managed_enrollment_bytes" for row in before[2])

        with tempfile.TemporaryDirectory(prefix="zmem-setup-refuse-race-") as raw_race:
            root = Path(raw_race)
            config, _marker = _write_provider_config(root, provider.url)
            initialized = _run(root, "init", config=config)
            assert initialized.returncode == 0, initialized.stderr
            writer = sqlite3.connect(root / "store.sqlite", timeout=5, isolation_level=None)
            child = None
            child_output = None
            try:
                writer.execute("BEGIN IMMEDIATE")
                child, child_output = _start(
                    root, "init", "--enroll", "--json", config=config,
                )
                try:
                    child.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                assert child.poll() is None, (
                    "enrollment completed while a competing first writer held the store"
                )
                writer.execute(
                    "INSERT INTO memory(id, namespace, type, content, ingestion_ts) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        "610-race-first-row", NAMESPACE, "fact",
                        "first writer commits before managed enrollment",
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                writer.commit()
                result = _finish(child, child_output)
            finally:
                if child is not None and child_output is not None and child.poll() is None:
                    _stop(child, child_output)
                elif child is not None and child_output is not None:
                    _join_pumps(child_output)
                if writer.in_transaction:
                    writer.rollback()
                writer.close()
            _assert_rebuild_refusal(result)
            metadata, rows, _schema = _snapshot(root / "store.sqlite")
            assert dict(metadata).get(SPACE_META_KEY) is None
            assert dict(metadata).get(BYTES_META_KEY) is None
            assert dict(metadata).get("embedding_profile") is None
            assert len(rows) == 1 and rows[0][0] == "610-race-first-row"

        with tempfile.TemporaryDirectory(prefix="zmem-setup-refuse-space-") as raw_bound:
            root = Path(raw_bound)
            config, expected_marker = _write_provider_config(root, provider.url)
            initialized = _json_result(_run(root, "init", "--json", config=config))
            assert initialized.get("enrollment") == "required"
            enrolled = _json_result(_run(root, "init", "--enroll", "--json", config=config))
            assert enrolled.get("changed") is True
            added = _run(
                root, "add", "--namespace", NAMESPACE, "--type", "fact",
                "--content", "bound content must remain unchanged", "--signal", "user", "--json",
                config=config,
            )
            assert added.returncode == 0, added.stderr
            before = _snapshot(root / "store.sqlite")
            assert dict(before[0]).get(SPACE_META_KEY) == expected_marker
            assert len(before[1]) == 1

            # A different model space cannot relabel already bound rows.
            changed_config, _different_marker = _write_provider_config(
                root, provider.url, revision="setup-fixture-v2"
            )
            refused = _run(root, "init", "--enroll", "--json", config=changed_config)
            _assert_rebuild_refusal(refused)
            assert _snapshot(root / "store.sqlite") == before


def test_enrollment_locks_before_snapshot():
    from types import SimpleNamespace
    from unittest.mock import patch

    with patch.object(sys, "path", [str(STORE_PY.parent), *sys.path]):
        from storelib import managed_index

    with tempfile.TemporaryDirectory(prefix="zmem-setup-lock-order-") as raw:
        root = Path(raw)
        assert _run(root, "init", profile="fake").returncode == 0
        store = root / "store.sqlite"

        class SnapshotReached(RuntimeError):
            pass

        def probe(conn, _space):
            assert conn.in_transaction
            writer = sqlite3.connect(store, timeout=0)
            try:
                with unittest.TestCase().assertRaises(sqlite3.OperationalError) as busy:
                    writer.execute("BEGIN IMMEDIATE")
                assert busy.exception.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
            finally:
                writer.close()
            raise SnapshotReached()

        conn = sqlite3.connect(store, timeout=0)
        try:
            with patch.object(managed_index, "_enrollment_snapshot", probe):
                with unittest.TestCase().assertRaises(SnapshotReached):
                    managed_index.enroll_empty(conn, SimpleNamespace(space=None))
            assert not conn.in_transaction
        finally:
            conn.close()


def test_setup_host_lock_contention():
    from unittest.mock import patch

    with patch.object(sys, "path", [str(STORE_PY.parent), *sys.path]):
        import host

    with tempfile.TemporaryDirectory(prefix="zmem-setup-host-lock-") as raw:
        root = Path(raw)
        assert _run(root, "init", profile="fake").returncode == 0
        before = _snapshot(root / "store.sqlite")
        for name, env in (
            ("schema", {"ZMEM_SCHEMA_LOCK_WAIT_SECONDS": "0"}),
            ("maintenance", {"ZMEM_MAINTENANCE_WAIT_DEADLINE_MONOTONIC": "0"}),
        ):
            lock = root / f".zmem-{name}.lock"
            token = host.acquire_lock(lock, 300.0)
            assert token and token != getattr(host, "_NO_LOCK_TOKEN", "unlocked")
            try:
                blocked = _run(root, "init", "--json", profile="fake", extra_env=env)
                assert blocked.returncode == 2, blocked.stderr[:1000]
                payload = _json_object(blocked.stdout)
                assert payload.get("reason") == "store_busy", payload
                assert payload.get("storage") == "unready"
            finally:
                host.release_lock(lock, token)
            assert not lock.exists()
            assert _snapshot(root / "store.sqlite") == before


def test_setup_native_orphans_are_refused():
    try:
        import sqlite_vec
    except ImportError:
        raise unittest.SkipTest("sqlite_vec required for native orphan fixture")

    with tempfile.TemporaryDirectory(prefix="zmem-setup-orphan-vector-") as raw:
        root = Path(raw)
        with _LoopbackProvider() as provider:
            config, _marker_value = _write_provider_config(root, provider.url)
            initialized = _json_result(_run(root, "init", "--json", config=config))
            assert initialized.get("enrollment") == "required"
            conn = sqlite3.connect(root / "store.sqlite")
            try:
                conn.enable_load_extension(True)
                sqlite_vec.load(conn)
                conn.execute("INSERT INTO memory_vec(memory_id, embedding) VALUES (?, ?)",
                             ("orphan", "[1.0,0.0]"))
                conn.commit()
                before = _snapshot(root / "store.sqlite")
                _assert_rebuild_refusal(_run(root, "init", "--enroll", "--json", config=config))
                assert conn.execute("SELECT memory_id FROM memory_vec").fetchall() == [("orphan",)]
                assert _snapshot(root / "store.sqlite") == before
                assert provider.request_count == 0
            finally:
                conn.close()


def test_setup_profile_status():
    with tempfile.TemporaryDirectory(prefix="zmem-setup-profile-") as raw:
        root = Path(raw)
        legacy = _json_result(_run(root, "init", "--json", profile="fake"))
        assert legacy.get("enrollment") == "not_applicable"
        invalid = _json_result(_run(root, "init", "--json", profile="not-a-zmem-profile"))
        assert invalid.get("enrollment") == "unavailable"
        assert invalid.get("reason") == "profile_invalid"
        with _LoopbackProvider() as provider:
            config, _marker_value = _write_provider_config(root, provider.url)
            enrolled = _json_result(_run(root, "init", "--enroll", "--json", config=config))
            assert enrolled.get("enrollment") == "bound"
            before = _snapshot(root / "store.sqlite")
            for profile in ("", "fake"):
                mismatch = _json_result(_run(root, "init", "--json", profile=profile))
                assert mismatch.get("storage") == "initialized"
                assert mismatch.get("reason") == "rebuild_required"
                assert mismatch.get("enrollment") == "rebuild_required"
                assert mismatch.get("next_command") == "reembed --all --dry-run"
            assert _snapshot(root / "store.sqlite") == before
            assert provider.request_count == 0


def test_setup_writer_lease_failure():
    with tempfile.TemporaryDirectory(prefix="zmem-setup-lease-") as raw:
        root = Path(raw)
        (root / ".zmem-writers").touch()
        with _LoopbackProvider() as provider:
            config, _marker_value = _write_provider_config(root, provider.url)
            result = _run(root, "init", "--enroll", "--json", config=config)
            assert result.returncode == 2, result.stderr[:1000]
            payload = _json_object(result.stdout)
            assert payload.get("storage") == "initialized"
            assert payload.get("enrollment") == "unavailable"
            assert payload.get("reason") == "writer_lease_unavailable"
            metadata, rows, _schema = _snapshot(root / "store.sqlite")
            assert dict(metadata).get(SPACE_META_KEY) is None
            assert rows == []
            assert provider.request_count == 0


def test_late_native_index_uses_managed_width():
    from importlib.util import find_spec

    if find_spec("sqlite_vec") is None:
        raise unittest.SkipTest("sqlite_vec required to test late native index creation")

    with tempfile.TemporaryDirectory(prefix="zmem-setup-late-vector-") as raw:
        root = Path(raw)
        no_vec = root / "without-sqlite-vec"
        no_vec.mkdir()
        (no_vec / "sqlite_vec.py").write_text(
            "raise ImportError('extension absent in this fixture')\n", encoding="utf-8",
        )
        with _LoopbackProvider() as provider:
            config, marker = _write_provider_config(root, provider.url)
            absent = _json_result(_run(
                root, "init", "--enroll", "--json", config=config,
                extra_env={"PYTHONPATH": str(no_vec)},
            ))
            assert absent.get("enrollment") == "bound"
            pre, _rows, schema = _snapshot(root / "store.sqlite")
            assert dict(pre).get(SPACE_META_KEY) == marker
            assert all(name != "memory_vec" for _kind, name, _sql in schema)
            assert provider.request_count == 0

            # Restore extension visibility under a profile of a different width.
            other_profile = _run(root, "init", profile="fake")
            assert other_profile.returncode == 0, other_profile.stderr[:1000]
            _metadata, _rows, schema = _snapshot(root / "store.sqlite")
            ddl = next(sql for _kind, name, sql in schema if name == "memory_vec")
            assert "float[2]" in ddl.lower(), ddl
            assert provider.request_count == 0

            replay = _json_result(_run(root, "init", "--enroll", "--json", config=config))
            assert replay.get("enrollment") == "bound"
            assert replay.get("changed") is False
            added = _json_result(_run(
                root, "add", "--namespace", NAMESPACE, "--type", "fact",
                "--content", "late native index memory", "--signal", "user", "--json",
                config=config,
            ))
            found = _json_result(_run(
                root, "recall", "--query", "orion", "--namespace", NAMESPACE,
                "--limit", "5", "--hybrid", "--json", config=config,
            ))
            assert any(item.get("id") == added["id"] for item in found.get("results", []))


if __name__ == "__main__":
    tests = (
        test_ready,
        test_enroll,
        test_refuse,
        test_store_busy_json,
        test_enrollment_locks_before_snapshot,
        test_setup_host_lock_contention,
        test_setup_profile_status,
        test_setup_writer_lease_failure,
        test_setup_native_orphans_are_refused,
        test_late_native_index_uses_managed_width,
    )
    suite = unittest.TestSuite(unittest.FunctionTestCase(test) for test in tests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
