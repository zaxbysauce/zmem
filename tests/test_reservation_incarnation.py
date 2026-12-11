"""A restored store must not inherit delivery state from its source store."""

import _store_guard  # noqa: F401

from contextlib import closing
from pathlib import Path
import os
import sqlite3
import subprocess
import sys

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
