import _store_guard  # noqa: F401

import sqlite3
import struct
from pathlib import Path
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


def _rebuild(conn, *, bump_generation, embed_batch=None, batch_size=16):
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
    )


def _snapshot(conn):
    return (
        conn.execute("SELECT * FROM memory ORDER BY id").fetchall(),
        conn.execute("SELECT * FROM meta ORDER BY key").fetchall(),
    )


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
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


def test_disk_space_is_rechecked_before_publication(db, monkeypatch, tmp_path):
    before = _snapshot(db)
    free_bytes = [1 << 60]
    monkeypatch.setattr(
        managed_index.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=free_bytes[0]),
    )

    def exhaust_space(items):
        assert list(tmp_path.glob("zmem-rebuild-*"))
        free_bytes[0] = 0
        return [NEW_VECTOR for _ in items]

    with pytest.raises(managed_index.ManagedIndexError, match="space"):
        _rebuild(db, bump_generation=lambda _conn: None, embed_batch=exhaust_space)

    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


def test_sqlite_failure_after_live_mutation_rolls_back_and_removes_stage(db, tmp_path):
    before = _snapshot(db)
    saw_stage_during_inference = False

    def infer(items):
        nonlocal saw_stage_during_inference
        saw_stage_during_inference = bool(list(tmp_path.glob("zmem-rebuild-*")))
        return [NEW_VECTOR for _ in items]

    def fail_after_generation_update(conn):
        conn.execute("UPDATE meta SET value='new-generation' WHERE key='test_generation'")
        raise sqlite3.OperationalError("injected generation write failure")

    with pytest.raises(sqlite3.OperationalError, match="injected generation write failure"):
        _rebuild(db, bump_generation=fail_after_generation_update, embed_batch=infer)

    assert saw_stage_during_inference
    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


def test_stage_cleanup_failure_rolls_back_before_reporting_failure(db, monkeypatch, tmp_path):
    before = _snapshot(db)
    original_temporary_directory = managed_index.tempfile.TemporaryDirectory
    cleanup_failed = False

    def temporary_directory_with_cleanup_failure(*args, **kwargs):
        nonlocal cleanup_failed
        directory = original_temporary_directory(*args, **kwargs)
        original_cleanup = directory.cleanup

        def cleanup_then_fail_once():
            nonlocal cleanup_failed
            original_cleanup()
            if not cleanup_failed:
                cleanup_failed = True
                raise OSError("injected private stage cleanup failure")

        directory.cleanup = cleanup_then_fail_once
        return directory

    monkeypatch.setattr(
        managed_index.tempfile,
        "TemporaryDirectory",
        temporary_directory_with_cleanup_failure,
    )

    with pytest.raises((OSError, managed_index.ManagedIndexError)):
        _rebuild(db, bump_generation=lambda conn: conn.execute(
            "UPDATE meta SET value='new-generation' WHERE key='test_generation'"
        ))

    assert cleanup_failed
    assert _snapshot(db) == before
    assert list(tmp_path.glob("zmem-rebuild-*")) == []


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
