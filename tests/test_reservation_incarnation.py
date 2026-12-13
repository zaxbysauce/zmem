"""A restored store must not inherit delivery state from its source store."""

import _store_guard  # noqa: F401

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
from storelib import delivery_ledger, reservation_receipt  # noqa: E402
from storelib.generation import rotate_incarnation_on_staging  # noqa: E402


def test_rotated_store_rejects_old_reservation_and_ignores_copied_receipt(tmp_path):
    database = tmp_path / "staged.sqlite"
    data_dir = str(tmp_path)
    row = {"id": "memory-a", "content": "a delivered memory"}
    with closing(sqlite3.connect(database)) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memory (id TEXT PRIMARY KEY, surfaced_count INTEGER, last_surfaced TEXT);
            INSERT INTO memory VALUES ('memory-a', 0, NULL);
        """)
        delivered = delivery_ledger.reserve(data_dir, "delivered", [row], "user_prompt", now=10, conn=conn)
        stale = delivery_ledger.reserve(data_dir, "pending", [row], "user_prompt", now=10, conn=conn)
        assert delivered and stale
        result = delivery_ledger.commit_reservation(data_dir, delivered, now=11, conn=conn)
        assert result["committed"] == [row["id"]]
        visible_key, visible_entries, _cleared = reservation_receipt.find(conn, delivered)
        assert reservation_receipt.active_entries(conn, visible_key, 11, 10) == [visible_entries]
        reservation_receipt.clear_scope(conn, "closed", 1.0, terminal=True)
        assert reservation_receipt.scope_fence(conn, "closed") == (1.0, 1.0)

    rotate_incarnation_on_staging(database)

    with closing(sqlite3.connect(database)) as conn:
        assert reservation_receipt.find(conn, delivered) is None
        assert reservation_receipt.active_entries(conn, visible_key, 11, 10) == []
        assert reservation_receipt.scope_fence(conn, "closed") == (None, None)
        with pytest.raises(ValueError, match="replaced store"):
            delivery_ledger.commit_reservation(data_dir, stale, now=12, conn=conn)
        assert conn.execute("SELECT surfaced_count FROM memory").fetchone() == (1,)

        fresh = delivery_ledger.reserve(data_dir, "pending", [row], "user_prompt", now=12, conn=conn)
        assert fresh
        result = delivery_ledger.commit_reservation(data_dir, fresh, now=13, conn=conn)
        assert result["committed"] == [row["id"]]
        assert conn.execute("SELECT surfaced_count FROM memory").fetchone() == (2,)


def test_clear_fences_pending_ack_and_allows_new_reservation(tmp_path):
    data_dir = str(tmp_path)
    with closing(sqlite3.connect(tmp_path / "store.sqlite")) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memory (id TEXT PRIMARY KEY, surfaced_count INTEGER, last_surfaced TEXT);
            INSERT INTO memory VALUES ('memory-a', 0, NULL);
        """)
        row = {"id": "memory-a", "content": "reservation fixture"}
        stale = delivery_ledger.reserve(data_dir, "session", [row], "user_prompt", now=10, conn=conn)
        reservation_receipt.clear_scope(conn, "session", 11)
        assert delivery_ledger.commit_reservation(data_dir, stale, now=12, conn=conn)["committed"] == []
        assert conn.execute("SELECT surfaced_count FROM memory").fetchone() == (0,)
        fresh = delivery_ledger.reserve(data_dir, "session", [row], "user_prompt", now=13, conn=conn)
        assert delivery_ledger.commit_reservation(data_dir, fresh, now=14, conn=conn)["committed"] == ["memory-a"]
        assert conn.execute("SELECT surfaced_count FROM memory").fetchone() == (1,)


def test_old_receipt_text_is_scrubbed_without_losing_duplicate_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMEM_DELIVER_WINDOW_S", "5")
    data_dir = str(tmp_path)
    with closing(sqlite3.connect(tmp_path / "store.sqlite")) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memory (id TEXT PRIMARY KEY, surfaced_count INTEGER, last_surfaced TEXT);
            INSERT INTO memory VALUES ('old', 0, NULL), ('new', 0, NULL);
        """)
        old = delivery_ledger.reserve(data_dir, "old-session", [{"id": "old", "content": "old sensitive text"}],
                                      "user_prompt", now=10, conn=conn)
        assert delivery_ledger.commit_reservation(data_dir, old, now=11, conn=conn)["committed"] == ["old"]
        current = delivery_ledger.reserve(data_dir, "new-session", [{"id": "new", "content": "fresh text"}],
                                          "user_prompt", now=20, conn=conn)
        assert delivery_ledger.commit_reservation(data_dir, current, now=21, conn=conn)["committed"] == ["new"]
        old_receipt = reservation_receipt.find(conn, old)
        assert old_receipt[1:] == ([], True)
        assert reservation_receipt.find(conn, current)[1]
        assert delivery_ledger.commit_reservation(data_dir, old, now=22, conn=conn)["duplicate"]
        assert conn.execute("SELECT surfaced_count FROM memory WHERE id='old'").fetchone() == (1,)


def test_terminal_clear_scrubs_existing_receipts_and_fences_pending_ack(tmp_path):
    import time

    data_dir = str(tmp_path)
    store = tmp_path / "store.sqlite"
    with closing(sqlite3.connect(store)) as conn:
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE memory (id TEXT PRIMARY KEY, surfaced_count INTEGER, last_surfaced TEXT);
            INSERT INTO memory VALUES ('delivered', 0, NULL), ('pending', 0, NULL);
        """)
        now = time.time()
        old = delivery_ledger.reserve(
            data_dir, "session", [{"id": "delivered", "content": "delivered context"}],
            "user_prompt", now=now, conn=conn,
        )
        assert delivery_ledger.commit_reservation(data_dir, old, now=now + 0.01, conn=conn)["committed"] == ["delivered"]
        pending = delivery_ledger.reserve(
            data_dir, "session", [{"id": "pending", "content": "pending context"}],
            "user_prompt", now=now, conn=conn,
        )

    env = os.environ.copy()
    env.update({"ZMEM_DATA": data_dir, "ZMEM_STORE": str(store), "ZMEM_MODEL_AUTODOWNLOAD": "0"})
    env.pop("ZMEM_REMOTE_URL", None)
    store_py = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts" / "store.py"
    result = subprocess.run(
        [sys.executable, str(store_py), "delivery-clear", "--session-id", "session"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    with closing(sqlite3.connect(store)) as conn:
        assert reservation_receipt.find(conn, old)[1:] == ([], True)
        assert delivery_ledger.commit_reservation(data_dir, old, now=now + 1, conn=conn)["duplicate"]
        assert delivery_ledger.commit_reservation(data_dir, pending, now=now + 1, conn=conn)["committed"] == []
        assert conn.execute("SELECT surfaced_count FROM memory WHERE id='pending'").fetchone() == (0,)


@pytest.mark.parametrize("command", ["ledger-clear", "delivery-clear"])
def test_failed_store_fence_clears_sidecar_and_reports_failure(tmp_path, command):
    session_id = "corrupt-store-session"
    data_dir = str(tmp_path)
    ledger = Path(delivery_ledger.ledger_path(data_dir, session_id))
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"entries": []}', encoding="utf8")
    store = tmp_path / "corrupt.sqlite"
    store.write_bytes(b"not a sqlite database")
    env = os.environ.copy()
    env.update({"ZMEM_DATA": data_dir, "ZMEM_STORE": str(store),
                "ZMEM_MODEL_AUTODOWNLOAD": "0"})
    env.pop("ZMEM_REMOTE_URL", None)
    store_py = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts" / "store.py"
    result = subprocess.run(
        [sys.executable, str(store_py), command, "--session-id", session_id],
        env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 1
    assert "receipt fence may be incomplete" in result.stderr
    assert not ledger.exists()
    if command == "delivery-clear":
        assert Path(delivery_ledger.delivery_ended_path(data_dir, session_id)).is_file()


def test_concurrent_reservations_share_the_cap(tmp_path, monkeypatch):
    data_dir = str(tmp_path)
    first_writing = threading.Event()
    second_lock_attempt = threading.Event()
    original_lock = delivery_ledger._delivery_state_lock
    original_write = delivery_ledger._atomic_write_json

    @contextmanager
    def observed_lock(directory):
        if threading.current_thread().name == "second-reservation":
            second_lock_attempt.set()
        with original_lock(directory):
            yield

    def pause_first_write(path, payload, **kwargs):
        if threading.current_thread().name == "first-reservation":
            first_writing.set()
            assert second_lock_attempt.wait(5), "second reservation did not reach the lock"
        return original_write(path, payload, **kwargs)

    def reserve(name):
        threading.current_thread().name = name
        return delivery_ledger.reserve(
            data_dir, "same-session", [{"id": "memory", "content": "text"}],
            "user_prompt", now=100,
        )

    monkeypatch.setattr(delivery_ledger, "_RESERVATION_CAP", 1)
    monkeypatch.setattr(delivery_ledger, "_delivery_state_lock", observed_lock)
    monkeypatch.setattr(delivery_ledger, "_atomic_write_json", pause_first_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve, "first-reservation")
        assert first_writing.wait(5), "first reservation did not reach its write"
        second = pool.submit(reserve, "second-reservation")
        first_id = first.result(timeout=10)
        second_id = second.result(timeout=10)

    assert first_id and second_id and first_id != second_id
    paths = delivery_ledger._reservation_files(data_dir)
    assert len(paths) == 1
    assert delivery_ledger._load_reservation(paths[0])["id"] == second_id


def test_reservation_cap_rejects_new_sidecar_when_eviction_fails(tmp_path, monkeypatch):
    data_dir = str(tmp_path)
    row = {"id": "memory", "content": "text"}
    monkeypatch.setattr(delivery_ledger, "_RESERVATION_CAP", 1)
    original_id = delivery_ledger.reserve(data_dir, "session", [row], "user_prompt", now=100)
    assert original_id

    monkeypatch.setattr(delivery_ledger, "_unlink_delivery_path", lambda path: None)
    assert delivery_ledger.reserve(data_dir, "session", [row], "user_prompt", now=101) is None
    paths = delivery_ledger._reservation_files(data_dir)
    assert len(paths) == 1
    assert delivery_ledger._load_reservation(paths[0])["id"] == original_id
