"""Supplemental #612 acceptance: interleavings, rollback and remote refusal.

The interleaving pauses after vector
preparation and executes the competing write on a second connection.
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
NS = "project:correction612atomic"


@pytest.fixture
def database(tmp_path, monkeypatch):
    # Pin all configuration before importing or refreshing storelib.
    with monkeypatch.context() as patch:
        for name in list(os.environ):
            if name.startswith("ZMEM_") or name in (
                "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"
            ):
                patch.delenv(name, raising=False)
        patch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
        patch.setenv("ZMEM_DATA", str(tmp_path))
        patch.setenv("ZMEM_MODELS_DIR", str(tmp_path / "no-models"))
        patch.setenv("ZMEM_MODEL_AUTODOWNLOAD", "0")
        patch.setenv("ZMEM_EMBED_PROFILE", "fake")
        patch.syspath_prepend(str(SCRIPTS))
        storelib = importlib.import_module("storelib")
        storelib._refresh_env_state()
        write = importlib.import_module("storelib.write")
        correction = importlib.import_module("storelib.correction")
        first = storelib.connect()
        storelib.init_db(first)
        storelib.migrate(first)
        second = storelib.connect()
        try:
            yield first, second, write, correction
        finally:
            second.close()
            first.close()
    # Imports cache their path, so restore their derived globals after env reset.
    storelib._refresh_env_state()


def add(conn, write):
    return str(write.add_memory(
        conn, namespace=NS, type_="fact", content="The release port is 8531.",
        tags="correction-atomicity", source_ref="test:612", signal="test",
    ))


def snapshot(conn):
    rows = conn.execute(
        "SELECT id, content, update_of, superseded_at, valid_until, "
        "state_rev, applied_count, violated_count FROM memory "
        "WHERE namespace=? ORDER BY id", (NS,),
    ).fetchall()
    receipts = conn.execute(
        "SELECT key, value FROM meta WHERE key >= ? AND key < ? ORDER BY key",
        ("correction_receipt:", "correction_receipt;"),
    ).fetchall()
    return [tuple(row) for row in rows], [tuple(row) for row in receipts]


@pytest.mark.parametrize("case", ["different_operations", "same_replay", "same_changed"])
@pytest.mark.parametrize("winner", ["first", "second"])
def test_overlapping_corrections_are_atomic(database, monkeypatch, case, winner):
    first, second, write, correction = database
    conn_a, conn_b = (first, second) if winner == "first" else (second, first)
    parent = add(conn_b, write)
    revision = correction.read_revision(conn_b, parent)
    op_a = str(uuid.uuid4())
    op_b = str(uuid.uuid4()) if case == "different_operations" else op_a
    text_a = "The release port is 8674."
    text_b = text_a if case == "same_replay" else "The release port is 9000."
    original_prepare = correction.write.prepare_update_embedding
    observed = {}

    def interleave(conn, **kwargs):
        prepared = original_prepare(conn, **kwargs)
        if conn is conn_b and not observed:
            # This callback fires after B prepared but before B acquires the
            # write lock. A's whole correction commits before B resumes.
            observed["entered"] = True
            assert not conn_b.in_transaction
            winner, replayed = correction.correct(
                conn_a, mid=parent, content=text_a, expected_revision=revision,
                operation_id=op_a,
            )
            assert replayed is False
            observed["winner"] = str(winner)
            observed["state_after_a"] = snapshot(conn_a)
        return prepared

    monkeypatch.setattr(correction.write, "prepare_update_embedding", interleave)
    if case == "same_replay":
        result, replayed = correction.correct(
            conn_b, mid=parent, content=text_b, expected_revision=revision,
            operation_id=op_b,
        )
        assert replayed is True
        assert str(result) == observed["winner"]
    else:
        with pytest.raises(correction.CorrectionConflict) as error:
            correction.correct(
                conn_b, mid=parent, content=text_b, expected_revision=revision,
                operation_id=op_b,
            )
        expected = "revision_conflict" if case == "different_operations" else "operation_conflict"
        assert error.value.code == expected
    assert observed.get("entered") is True
    rows, receipts = snapshot(conn_b)
    assert (rows, receipts) == observed["state_after_a"]
    assert len(receipts) == 1
    assert [row[0] for row in rows if row[2] == parent and row[3] is None] == [observed["winner"]]


def test_receipt_failure_rolls_back_correction(database):
    conn, _, write, correction = database
    parent = add(conn, write)
    revision = correction.read_revision(conn, parent)
    operation = str(uuid.uuid4())
    before = snapshot(conn)
    conn.execute(
        "CREATE TRIGGER reject_correction_receipt BEFORE INSERT ON meta "
        "WHEN NEW.key LIKE 'correction_receipt:%' "
        "BEGIN SELECT RAISE(ABORT, 'injected receipt failure'); END"
    )
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="injected receipt failure"):
        correction.correct(conn, mid=parent, content="The release port is 8674.",
                           expected_revision=revision, operation_id=operation)
    assert not conn.in_transaction
    assert snapshot(conn) == before
    conn.execute("DROP TRIGGER reject_correction_receipt")
    conn.commit()
    result, replayed = correction.correct(
        conn, mid=parent, content="The release port is 8674.",
        expected_revision=revision, operation_id=operation,
    )
    assert replayed is False
    rows, receipts = snapshot(conn)
    assert len(receipts) == 1
    assert [row[0] for row in rows if row[2] == parent and row[3] is None] == [str(result)]


def run_cli(env, *args):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(STORE), *args], cwd=ROOT,
            env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
        )
        deadline = time.monotonic() + 180
        try:
            while process.poll() is None:
                if (time.monotonic() >= deadline or
                        os.fstat(out.fileno()).st_size > 1048576 or
                        os.fstat(err.fileno()).st_size > 1048576):
                    process.kill()
                    process.wait(timeout=10)
                    pytest.fail("store CLI exceeded deadline or output limit")
                time.sleep(0.05)
            out.seek(0)
            err.seek(0)
            output = out.read(1048577) + err.read(1048577)
            assert len(output) <= 2097152
            return process.returncode, output.decode("utf-8", errors="replace")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)


@pytest.mark.parametrize("command", ["get", "update"])
def test_remote_correction_flags_refuse_without_queue(tmp_path, command):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("ZMEM_") and key not in (
               "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
    env.update({
        "ZMEM_REMOTE_URL": "http://127.0.0.1:9/mcp",
        "ZCODE_PLUGIN_DATA": str(tmp_path),
        "ZMEM_MODELS_DIR": str(tmp_path / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
    })
    mid = str(uuid.uuid4())
    if command == "get":
        args = ("get", "--id", mid, "--with-revision")
    else:
        args = ("update", "--id", mid, "--content", "replacement",
                "--expected-revision", "opaque-revision",
                "--operation-id", str(uuid.uuid4()), "--json")
    code, output = run_cli(env, *args)
    assert code == 2, output
    assert "unsupported" in output.lower() or "not supported" in output.lower()
    assert not (tmp_path / "store.sqlite").exists()
    assert not (tmp_path / "queue" / "ops-local.jsonl").exists()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
