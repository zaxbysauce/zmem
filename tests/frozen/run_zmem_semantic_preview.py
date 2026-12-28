"""Frozen CLI regression for semantic preview under concurrent commits."""
import contextlib
import importlib
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch


def configure(directory):
    os.environ.update(
        ZMEM_STORE=str(directory / "preview.sqlite"),
        ZMEM_MODELS_DIR=str(directory / "no-models"),
        ZMEM_MODEL_AUTODOWNLOAD="0",
        ZMEM_EMBED_PROFILE="",
        ZMEM_EMBEDDING_WORKER="0",
        ZMEM_WRITE_EMBEDDING_WORKER="0",
    )
    os.environ.pop("ZMEM_PROVIDER_CONFIG", None)
    scripts = Path.cwd() / "skills" / "memory" / "scripts"
    sys.path[:0] = [str(scripts), str(Path.cwd() / "tests")]
    return scripts


class BoundedOutput(io.StringIO):
    def write(self, value):
        if self.tell() + len(value) > 128 * 1024:
            raise RuntimeError("CLI report exceeded the fixture output limit")
        return super().write(value)


def axis(index):
    values = [0.0] * 384
    values[index] = 1.0
    return struct.pack("<384f", *values)


def sustained_preview(directory):
    scripts = configure(directory)
    from storelib import cli, schema
    scan = importlib.import_module("storelib.consolidate")
    namespace = "project:semantic-preview-check"
    when = "2026-01-01T00:00:00Z"

    def add(db, key, scope, content, vector, confidence=0.9):
        db.execute(
            "INSERT INTO memory(id, namespace, type, content, embedding, embedding_model, "
            "confidence, signal, ingestion_ts) VALUES (?, ?, 'fact', ?, ?, 'test', ?, 'test', ?)",
            (key, scope, content, vector, confidence, when),
        )
        db.execute("INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)", (vector, key))

    with contextlib.closing(schema.connect()) as db:
        schema.init_db(db)
        schema.migrate(db)
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        for i in range(300):
            add(db, f"single-{i:03d}", namespace, f"Isolated record {i}", axis(i))
        for i in range(256):
            add(db, f"other-{i:03d}", "project:other", "Unrelated vector", axis(380))
        shared = axis(350)
        add(db, "keeper", namespace, "Always run migrations before deploy", shared, 0.99)
        add(db, "peer", namespace, "Always run migrations before deploy every time", shared, 0.89)
        add(db, "retired", namespace, "Always run migrations before deploy in staging", shared, 0.87)
        db.commit()

    stop = threading.Event()
    ready = threading.Event()
    change_requested = threading.Event()
    changed = threading.Event()
    writer_errors = []
    observed = {"commits": 0, "global_lookups": 0, "vector_snapshots": 0}
    ranking_start = None
    mutation_error = False

    def run_writer():
        try:
            with contextlib.closing(sqlite3.connect(directory / "preview.sqlite", timeout=1)) as db:
                schema._load_vec(db)
                while not stop.is_set():
                    if change_requested.is_set() and not changed.is_set():
                        db.execute("UPDATE memory SET superseded_at = ? WHERE id = 'retired'", (when,))
                        db.commit()
                        observed["commits"] += 1
                        changed.set()
                    vector = axis(380 + observed["commits"] % 2)
                    db.execute("UPDATE memory SET embedding = ? WHERE id = 'other-000'", (vector,))
                    db.execute("UPDATE memory_vec SET embedding = ? WHERE memory_id = 'other-000'", (vector,))
                    db.commit()
                    observed["commits"] += 1
                    ready.set()
                    stop.wait(0.002)
        except Exception as exc:
            writer_errors.append(exc)
            ready.set()
            changed.set()

    consolidate = cli.consolidate

    def observe(conn, **options):
        def trace(statement):
            nonlocal ranking_start, mutation_error
            if statement.startswith("SELECT memory_id, distance FROM memory_vec WHERE embedding MATCH"):
                observed["global_lookups"] += 1
            if statement.startswith("SELECT rowid, memory_id, embedding FROM memory_vec LIMIT"):
                observed["vector_snapshots"] += 1
            if (ranking_start is None and statement.startswith("SELECT id, namespace, content")
                    and "WHERE id=" in statement):
                ranking_start = observed["commits"]
                change_requested.set()
                if not changed.wait(3) or writer_errors:
                    mutation_error = True
        conn.set_trace_callback(trace)
        try:
            return consolidate(conn, **options)
        finally:
            conn.set_trace_callback(None)

    writer = threading.Thread(target=run_writer, name="owned-preview-writer", daemon=False)
    output = BoundedOutput()
    embedding = Mock()
    embedding.is_available.return_value = True
    args = [str(scripts / "store.py"), "consolidate", "--dry-run", "--namespace", namespace,
            "--force", "--no-auto-rekey", "--json"]
    writer.start()
    try:
        if not ready.wait(3) or writer_errors:
            raise AssertionError("writer failed to start")
        with (patch.object(cli, "consolidate", observe),
              patch.object(scan, "_embeddings", embedding),
              patch.object(sys, "argv", args),
              contextlib.redirect_stdout(output),
              open(os.devnull, "w") as sink,
              contextlib.redirect_stderr(sink)):
            cli.main()
    finally:
        stop.set()
        writer.join(timeout=5)

    assert not writer.is_alive() and not writer_errors, writer_errors
    assert ranking_start is not None and not mutation_error and changed.is_set()
    assert observed["commits"] - ranking_start >= 3, observed
    report = json.loads(output.getvalue())
    assert report["mode"] == "cosine" and report["dry_run"], report
    with contextlib.closing(sqlite3.connect(directory / "preview.sqlite")) as db:
        recorded = dict(db.execute(
            "SELECT id, superseded_at FROM memory WHERE id IN ('keeper', 'peer', 'retired')"
        ))
    assert recorded == {"keeper": None, "peer": None, "retired": when}, recorded
    if observed["global_lookups"] > 1:
        print("DISK_SCAN_BUDGET_EXCEEDED", json.dumps(observed))
        return 1
    assert observed["vector_snapshots"] == 1, observed
    assert report["merged"] == 1 and not report["contested_clusters"], report
    print("SUSTAINED_PREVIEW_OK", json.dumps(observed))
    return 0


def preserving_checks(directory):
    configure(directory)
    import unittest
    names = (
        "test_consolidate_namespace.CosineNamespaceContainmentTest.test_vec_knn_neighbours_are_scoped_to_the_seed_namespace",
        "test_consolidate_contested.CosineContestedTest.test_cosine_path_contested_not_merged",
    )
    result = unittest.TextTestRunner().run(unittest.defaultTestLoader.loadTestsFromNames(names))
    if result.wasSuccessful() and result.testsRun == 2 and not result.skipped:
        print("PRESERVING_NATIVE_OK")
        return 0
    return 1


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="zmem-preview-check-") as location:
        directory = Path(location)
        check = {"sustained": sustained_preview, "preserving": preserving_checks}[sys.argv[1]]
        result = check(directory)
    if Path(location).exists():
        raise RuntimeError("synthetic fixture was not cleaned up")
    raise SystemExit(result)
