import _store_guard  # noqa: F401

import sqlite3
import struct
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))

from storelib import managed_index
from storelib.schema import _vec0_create_sql


OLD_MARKER = "zmem-space-v1:" + "a" * 64
NEW_MARKER = "zmem-space-v1:" + "b" * 64
OLD_VECTOR = struct.pack("<2f", 1.0, 0.0)
NEW_VECTOR = struct.pack("<2f", 0.0, 1.0)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "managed.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE memory (
            id TEXT PRIMARY KEY, content TEXT NOT NULL, embedding BLOB,
            embedding_model TEXT, embedded_at TEXT, superseded_at TEXT
        );
        """
    )
    conn.executemany(
        "INSERT INTO meta VALUES (?, ?)",
        [("managed_embedding_space", OLD_MARKER),
         ("managed_embedding_bytes", str(len(OLD_VECTOR))),
         ("embedding_profile", "previous-profile"),
         ("test_generation", "previous-generation")],
    )
    conn.execute(
        "INSERT INTO memory VALUES (?, ?, ?, ?, ?, NULL)",
        ("row-1", "existing content", OLD_VECTOR, OLD_MARKER, "previous-time"),
    )
    conn.commit()
    yield conn
    conn.close()


def _rebuild(conn, *, bump_generation, embed_batch=None, batch_size=16, dry_run=False):
    return managed_index.rebuild(
        conn,
        target_dim=2,
        marker=NEW_MARKER,
        managed=True,
        embed_batch=embed_batch or (lambda items: [NEW_VECTOR for _ in items]),
        bump_generation=bump_generation,
        vec_create_sql=_vec0_create_sql,
        batch_size=batch_size,
        profile="new-profile",
        dry_run=dry_run,
    )


def _snapshot(conn):
    return (
        conn.execute("SELECT * FROM memory ORDER BY id").fetchall(),
        conn.execute("SELECT * FROM meta ORDER BY key").fetchall(),
    )


def test_missing_rebuild_lock_support_fails_before_staging(db, monkeypatch, tmp_path):
    before = _snapshot(db)
    monkeypatch.setattr("storelib._sidecar_lock", None)

    with pytest.raises(managed_index.ManagedIndexError, match="lock support"):
        _rebuild(db, bump_generation=lambda _conn: None)

    assert _snapshot(db) == before
    assert not db.in_transaction
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


def test_restored_scripts_path_can_rebuild_persistent_database(db, tmp_path):
    scripts_dir = str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts")
    db_path = db.execute("PRAGMA database_list").fetchone()[2]
    child_script = r"""
import os
import sqlite3
import struct
import sys

db_path, scripts_dir = sys.argv[1:]
scripts_dir = os.path.normcase(os.path.realpath(scripts_dir))
sys.path[:] = [
    entry for entry in sys.path
    if os.path.normcase(os.path.realpath(entry or os.curdir)) != scripts_dir
]
restored_path = list(sys.path)
sys.path.insert(0, scripts_dir)
from storelib import managed_index
from storelib.schema import _vec0_create_sql
sys.path[:] = restored_path

conn = sqlite3.connect(db_path)
try:
    managed_index.rebuild(
        conn,
        target_dim=2,
        marker="zmem-space-v1:" + "b" * 64,
        managed=True,
        embed_batch=lambda items: [struct.pack("<2f", 0.0, 1.0) for _ in items],
        bump_generation=lambda _conn: None,
        vec_create_sql=_vec0_create_sql,
        batch_size=16,
        profile="new-profile",
    )
    assert sys.path == restored_path
finally:
    conn.close()
"""

    subprocess.run(
        [sys.executable, "-B", "-c", child_script, db_path, scripts_dir],
        timeout=20,
        check=True,
    )

    metadata = dict(db.execute("SELECT key, value FROM meta"))
    row = db.execute("SELECT embedding, embedding_model FROM memory WHERE id='row-1'").fetchone()
    assert metadata["managed_embedding_space"] == NEW_MARKER
    assert row == (NEW_VECTOR, NEW_MARKER)
    assert list(tmp_path.glob("zmem-rebuild-*.stage")) == []


def test_low_disk_space_refuses_before_stage_or_inference(db, monkeypatch, tmp_path):
    from storelib import managed_index as index

    before = _snapshot(db)
    monkeypatch.setattr(index.shutil, "disk_usage", lambda _path: SimpleNamespace(free=0))
    monkeypatch.setattr(
        index.tempfile,
        "TemporaryDirectory",
        lambda **_kwargs: pytest.fail("disk admission must happen before staging"),
    )

    def infer(_items):
        pytest.fail("disk admission must happen before inference")

    with pytest.raises(managed_index.ManagedIndexError, match="space"):
        _rebuild(
            db,
            bump_generation=lambda conn: conn.execute(
                "UPDATE meta SET value='changed' WHERE key='test_generation'"
            ),
            embed_batch=infer,
        )

    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*.stage")) == []


def test_disk_space_is_rechecked_before_publication(db, monkeypatch, tmp_path):
    before = _snapshot(db)
    free_bytes = [1 << 60]
    monkeypatch.setattr(
        managed_index.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=free_bytes[0]),
    )

    def exhaust_space(items):
        assert list(tmp_path.glob("zmem-rebuild-*.stage"))
        free_bytes[0] = 0
        return [NEW_VECTOR for _ in items]

    with pytest.raises(managed_index.ManagedIndexError, match="space"):
        _rebuild(db, bump_generation=lambda _conn: None, embed_batch=exhaust_space)

    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*.stage")) == []


def test_disk_admission_accepts_exact_headroom(monkeypatch, tmp_path):
    working_bytes = 4096
    available = [working_bytes + 64 * 1024 * 1024]
    monkeypatch.setattr(managed_index.shutil, "disk_usage", lambda _path: SimpleNamespace(free=available[0]))
    managed_index._require_disk(str(tmp_path), working_bytes)
    available[0] -= 1
    with pytest.raises(managed_index.ManagedIndexError, match="insufficient disk space"):
        managed_index._require_disk(str(tmp_path), working_bytes)


def test_full_stage_during_second_batch_preserves_previous_store(db, monkeypatch, tmp_path):
    db.execute("INSERT INTO memory VALUES ('row-2', 'more content', ?, ?, 'previous-time', NULL)",
               (OLD_VECTOR, OLD_MARKER))
    db.commit()
    before = _snapshot(db)
    connect = sqlite3.connect
    stage = None

    def track_stage(path):
        nonlocal stage
        stage = connect(path)
        return stage

    vector = bytes(4096 * 4)

    def infer(items):
        if items == ["more content"]:
            assert stage.execute("SELECT vector FROM staged WHERE id='row-1'").fetchone() == (vector,)
            pages = int(stage.execute("PRAGMA page_count").fetchone()[0])
            stage.execute(f"PRAGMA max_page_count={pages}")
        return [vector for _ in items]

    monkeypatch.setattr(managed_index.sqlite3, "connect", track_stage)
    with pytest.raises(sqlite3.OperationalError) as error:
        managed_index.rebuild(db, target_dim=4096, marker=NEW_MARKER, managed=True,
                              embed_batch=infer, bump_generation=lambda _conn: None,
                              vec_create_sql=_vec0_create_sql, batch_size=1)
    assert error.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert _snapshot(db) == before
    assert not list(tmp_path.glob("zmem-rebuild-*.stage"))


def test_sqlite_failure_after_live_mutation_rolls_back_and_removes_stage(db, tmp_path):
    before = _snapshot(db)
    saw_stage_during_inference = False

    def infer(items):
        nonlocal saw_stage_during_inference
        saw_stage_during_inference = bool(list(tmp_path.glob("zmem-rebuild-*.stage")))
        return [NEW_VECTOR for _ in items]

    def fail_after_generation_update(conn):
        conn.execute("UPDATE meta SET value='new-generation' WHERE key='test_generation'")
        raise sqlite3.OperationalError("injected generation write failure")

    with pytest.raises(sqlite3.OperationalError, match="injected generation write failure"):
        _rebuild(db, bump_generation=fail_after_generation_update, embed_batch=infer)

    assert saw_stage_during_inference
    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*.stage")) == []


def test_stage_cleanup_failure_rolls_back_before_reporting_failure(db, monkeypatch, tmp_path):
    before = _snapshot(db)
    original_remove = managed_index._remove_stage
    cleanup_failed = False

    def cleanup_then_fail_once(directory):
        nonlocal cleanup_failed
        original_remove(directory)
        if not cleanup_failed:
            cleanup_failed = True
            raise OSError("injected private stage cleanup failure")

    monkeypatch.setattr(managed_index, "_remove_stage", cleanup_then_fail_once)

    with pytest.raises(managed_index.ManagedIndexError, match="clean up"):
        _rebuild(db, bump_generation=lambda conn: conn.execute(
            "UPDATE meta SET value='new-generation' WHERE key='test_generation'"
        ))

    assert cleanup_failed
    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*.stage")) == []


def test_rebuild_skips_fully_cleared_retired_rows(db):
    db.executemany(
        "INSERT INTO memory VALUES (?, ?, ?, ?, ?, ?)",
        [("retired-clean", "already cleared", None, None, None, "retired-clean"),
         ("retired-dirty", "stale vector", OLD_VECTOR, OLD_MARKER,
          "previous-time", "retired-dirty")],
    )
    db.execute(
        """
        CREATE TRIGGER reject_clean_retired_update
        BEFORE UPDATE ON memory WHEN OLD.id='retired-clean'
        BEGIN SELECT RAISE(ABORT, 'fully cleared retired row must not be updated'); END
        """
    )
    db.commit()

    assert _rebuild(db, bump_generation=lambda _conn: None) == 1

    assert db.execute(
        "SELECT embedding, embedding_model, embedded_at FROM memory WHERE id='retired-clean'"
    ).fetchone() == (None, None, None)
    assert db.execute(
        "SELECT embedding, embedding_model, embedded_at FROM memory WHERE id='retired-dirty'"
    ).fetchone() == (None, None, None)


def _stage_path(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    key = hashlib.sha256(os.path.normcase(os.path.realpath(path)).encode("utf-8")).hexdigest()
    return Path(path).parent / ("zmem-rebuild-" + key + ".stage")


@pytest.mark.parametrize("entries", [(), ("owner",), ("owner", "stage.sqlite", "stage.sqlite-journal")])
def test_abandoned_stage_is_recovered(db, entries):
    stage = _stage_path(db)
    stage.mkdir()
    for entry in entries:
        (stage / entry).write_bytes(b"partial")
    assert _rebuild(db, bump_generation=lambda _conn: None) == 1
    assert not stage.exists()


def test_recovery_precedes_disk_admission(db, monkeypatch):
    stage = _stage_path(db)
    stage.mkdir()
    (stage / "owner").touch()
    (stage / "stage.sqlite").write_bytes(b"abandoned")
    before = _snapshot(db)

    def disk_usage(_path):
        assert not stage.exists()
        return SimpleNamespace(free=0)

    monkeypatch.setattr(managed_index.shutil, "disk_usage", disk_usage)
    with pytest.raises(managed_index.ManagedIndexError, match="space"):
        _rebuild(db, bump_generation=lambda _conn: None)
    assert _snapshot(db) == before


def test_dry_run_leaves_abandoned_stage_untouched(db):
    stage = _stage_path(db)
    stage.mkdir()
    (stage / "owner").touch()
    abandoned = stage / "stage.sqlite"
    abandoned.write_bytes(b"abandoned")
    assert _rebuild(db, bump_generation=lambda _conn: None, dry_run=True) == 1
    assert abandoned.read_bytes() == b"abandoned"


def test_unowned_stage_is_not_removed(db):
    stage = _stage_path(db)
    stage.mkdir()
    foreign = stage / "unrecognized"
    foreign.write_text("keep")
    before = _snapshot(db)
    with pytest.raises(managed_index.ManagedIndexError, match="unowned"):
        _rebuild(db, bump_generation=lambda _conn: None)
    assert foreign.read_text() == "keep"
    assert _snapshot(db) == before


def test_active_stage_excludes_another_rebuild(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]

    def infer(items):
        with sqlite3.connect(path) as other:
            with pytest.raises(managed_index.ManagedIndexError, match="already in progress"):
                _rebuild(other, bump_generation=lambda _conn: None)
        assert (_stage_path(db) / "stage.sqlite").exists()
        return [NEW_VECTOR for _ in items]

    assert _rebuild(db, bump_generation=lambda _conn: None, embed_batch=infer) == 1


def test_dry_run_rejects_invalid_utf8_without_mutation(db, tmp_path):
    db.execute("UPDATE memory SET content=CAST(x'80' AS TEXT)")
    db.commit()
    before = db.execute("SELECT hex(content), hex(embedding), embedding_model FROM memory").fetchall()
    with pytest.raises(managed_index.ManagedIndexError, match="invalid source text"):
        _rebuild(db, bump_generation=lambda _conn: None, dry_run=True)
    assert db.execute("SELECT hex(content), hex(embedding), embedding_model FROM memory").fetchall() == before
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


@pytest.mark.parametrize("failure", ["disk_usage", "mkdir"])
def test_filesystem_admission_errors_are_typed_and_unchanged(db, monkeypatch, failure):
    before = _snapshot(db)
    def fail(*_args, **_kwargs):
        raise OSError(28, "injected disk failure")
    monkeypatch.setattr(managed_index.shutil if failure == "disk_usage" else managed_index.os,
                        failure, fail)
    with pytest.raises(managed_index.ManagedIndexError) as error:
        _rebuild(db, bump_generation=lambda _conn: None)
    assert isinstance(error.value.__cause__, OSError)
    assert _snapshot(db) == before


def test_operation_and_cleanup_failures_preserve_both(db, monkeypatch):
    before = _snapshot(db)
    original_remove = managed_index._remove_stage
    def fail_cleanup(directory):
        original_remove(directory)
        raise OSError("cleanup fault")
    def fail_inference(_items):
        raise ValueError("inference fault")
    monkeypatch.setattr(managed_index, "_remove_stage", fail_cleanup)
    with pytest.raises(managed_index.ManagedIndexError, match="operation and stage cleanup both failed") as error:
        _rebuild(db, bump_generation=lambda _conn: None, embed_batch=fail_inference)
    faults = error.value.__cause__
    assert isinstance(faults, ExceptionGroup)
    operation_error, cleanup_error = faults.exceptions
    assert isinstance(operation_error, ValueError)
    assert str(operation_error) == "inference fault"
    assert isinstance(cleanup_error.__cause__.__cause__, OSError)
    assert str(cleanup_error.__cause__.__cause__) == "cleanup fault"
    assert _snapshot(db) == before


def test_cleanup_failure_does_not_replace_interrupt(db, monkeypatch):
    before = _snapshot(db)
    original_remove = managed_index._remove_stage
    def fail_cleanup(directory):
        original_remove(directory)
        raise OSError("cleanup fault")
    def interrupt(_items):
        raise KeyboardInterrupt()
    monkeypatch.setattr(managed_index, "_remove_stage", fail_cleanup)
    with pytest.raises(KeyboardInterrupt):
        _rebuild(db, bump_generation=lambda _conn: None, embed_batch=interrupt)
    assert _snapshot(db) == before


def test_utf16_publication_estimate_uses_native_bytes(tmp_path):
    conn = sqlite3.connect(tmp_path / "utf16.sqlite")
    try:
        conn.execute("PRAGMA encoding='UTF-16le'")
        conn.execute("CREATE TABLE memory (id TEXT, content TEXT, embedding BLOB, "
                     "embedding_model TEXT, embedded_at TEXT, superseded_at TEXT)")
        conn.execute("INSERT INTO memory VALUES ('abcd', 'efgh', NULL, NULL, NULL, NULL)")
        count, publication, staging = managed_index._source_stats(conn, 8)
        assert count == 1
        assert publication == 4 * (8 + 8 + 8) + 1024 + 1024 * 1024
        assert staging == 4 * (16 + 32 + 8 + 128) + 1024 * 1024
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
