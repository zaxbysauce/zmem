"""Supplemental #612 acceptance: interleavings, rollback and remote refusal.

The interleaving pauses after vector
preparation and executes the competing write on a second connection.
"""

from __future__ import annotations

from contextlib import closing
import importlib
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path

import pytest

from _correction_cli import run_store

ROOT = Path(__file__).resolve().parent.parent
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


@pytest.mark.parametrize("shape", ["object", "short_list", "non_string", "invalid_digest", "deep_json"])
def test_malformed_receipt_refuses_replay_without_writing(database, shape):
    conn, _, write, correction = database
    parent = add(conn, write)
    request = {
        "mid": parent,
        "content": "The release port is 8674.",
        "expected_revision": correction.read_revision(conn, parent),
        "operation_id": str(uuid.uuid4()),
    }
    result, replayed = correction.correct(conn, **request)
    assert replayed is False
    _, [(key, encoded)] = snapshot(conn)
    fingerprint, successor = json.loads(encoded)
    assert successor == str(result)
    invalid = {
        "object": json.dumps({fingerprint: None, successor: None}),
        "short_list": json.dumps([fingerprint]),
        "non_string": json.dumps([fingerprint, 1]),
        "invalid_digest": json.dumps(["invalid", successor]),
        "deep_json": "[" * (sys.getrecursionlimit() + 50) + "]" * (sys.getrecursionlimit() + 50),
    }[shape]
    conn.execute("UPDATE meta SET value=? WHERE key=?", (invalid, key))
    conn.commit()
    before = snapshot(conn)
    with pytest.raises(correction.CorrectionConflict) as exc:
        correction.correct(conn, **request)
    assert exc.value.code == "receipt_unavailable"
    assert not conn.in_transaction
    assert snapshot(conn) == before

def test_native_whole_second_correction_preserves_predecessor_by_id(database, tmp_path, monkeypatch):
    conn, _, write, correction = database
    parent = add(conn, write)
    valid_from = conn.execute(
        "SELECT valid_from FROM memory WHERE id=?", (parent,)
    ).fetchone()["valid_from"]
    born_at = correction._parse_iso_to_epoch(valid_from)
    assert born_at is not None and born_at.is_integer()

    observed_at = born_at + 0.5
    monkeypatch.setattr(correction, "time", lambda: observed_at)
    revision = correction.read_revision(conn, parent)
    assert revision is not None
    successor, replayed = correction.correct(
        conn, mid=parent, content="The release port is 8674.",
        expected_revision=revision, operation_id="native-whole-second",
    )
    assert replayed is False

    predecessor = conn.execute(
        "SELECT content, valid_until FROM memory WHERE id=?", (parent,)
    ).fetchone()
    current = conn.execute(
        "SELECT content, update_of, valid_from FROM memory WHERE id=?",
        (str(successor),),
    ).fetchone()
    assert tuple(predecessor) == ("The release port is 8531.", current["valid_from"])
    assert current["content"] == "The release port is 8674."
    assert current["update_of"] == parent

    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("ZMEM_") and key not in (
            "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA",
        )
    }
    env.update({
        "ZMEM_STORE": str(tmp_path / "store.sqlite"),
        "ZMEM_DATA": str(tmp_path),
        "ZMEM_MODELS_DIR": str(tmp_path / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_EMBED_PROFILE": "fake",
        "PYTHONIOENCODING": "utf-8",
    })
    code, stdout, stderr = run_store(env, "get", "--id", parent)
    assert code == 0, (stdout, stderr)
    historical = json.loads(stdout)
    assert historical["id"] == parent
    assert historical["content"] == "The release port is 8531."


def test_receipt_capacity_preserves_replay_and_rejects_new_correction(database, monkeypatch):
    conn, _, write, correction = database
    monkeypatch.setattr(correction, "MAX_RECEIPTS", 2)
    requests = []

    for index, port in enumerate((8531, 8541), start=1):
        parent = str(write.add_memory(
            conn, namespace=NS, type_="fact",
            content=f"The release port is {port}.", tags="correction-capacity",
            source_ref="test:612", signal="test", skip_dedup=True,
        ))
        born_at = correction._parse_iso_to_epoch(
            conn.execute("SELECT valid_from FROM memory WHERE id=?", (parent,)).fetchone()[0]
        )
        assert born_at is not None and born_at.is_integer()
        observed_at = int(born_at) + index
        monkeypatch.setattr(correction, "time", lambda value=observed_at: value)
        request = {
            "mid": parent,
            "content": f"The corrected release port is {port + 100}.",
            "expected_revision": correction.read_revision(conn, parent),
            "operation_id": f"capacity-{index}",
        }
        assert request["expected_revision"] is not None
        result, replayed = correction.correct(conn, **request)
        assert replayed is False
        requests.append((request, str(result)))

    assert len(snapshot(conn)[1]) == correction.MAX_RECEIPTS
    first_request, first_successor = requests[0]
    before_replay = snapshot(conn)
    result, replayed = correction.correct(conn, **first_request)
    assert replayed is True
    assert str(result) == first_successor
    assert snapshot(conn) == before_replay

    parent = str(write.add_memory(
        conn, namespace=NS, type_="fact", content="The release port is 8551.",
        tags="correction-capacity", source_ref="test:612", signal="test",
        skip_dedup=True,
    ))
    born_at = correction._parse_iso_to_epoch(
        conn.execute("SELECT valid_from FROM memory WHERE id=?", (parent,)).fetchone()[0]
    )
    assert born_at is not None and born_at.is_integer()
    monkeypatch.setattr(correction, "time", lambda: int(born_at) + 1)
    request = {
        "mid": parent,
        "content": "The corrected release port is 8651.",
        "expected_revision": correction.read_revision(conn, parent),
        "operation_id": "capacity-full",
    }
    assert request["expected_revision"] is not None
    before_rejection = snapshot(conn)
    with pytest.raises(correction.CorrectionConflict) as error:
        correction.correct(conn, **request)
    assert error.value.code == "receipt_capacity"
    assert not conn.in_transaction
    assert snapshot(conn) == before_rejection


def test_zero_timeout_sqlite_writer_lock_refuses_without_mutation(database, monkeypatch):
    conn_a, conn_b, write, correction = database
    parent = add(conn_a, write)
    born_at = correction._parse_iso_to_epoch(
        conn_a.execute("SELECT valid_from FROM memory WHERE id=?", (parent,)).fetchone()[0]
    )
    assert born_at is not None and born_at.is_integer()
    monkeypatch.setattr(correction, "time", lambda: int(born_at) + 1)
    revision = correction.read_revision(conn_b, parent)
    assert revision is not None
    request = {
        "mid": parent,
        "content": "The release port is 8674.",
        "expected_revision": revision,
        "operation_id": "busy-writer",
    }
    before = snapshot(conn_a)
    conn_a.execute("PRAGMA busy_timeout=0")
    conn_b.execute("PRAGMA busy_timeout=0")
    conn_a.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError) as error:
            correction.correct(conn_b, **request)
        assert (error.value.sqlite_errorcode & 0xFF) in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
        )
        assert not conn_b.in_transaction
    finally:
        conn_a.rollback()
    assert snapshot(conn_a) == before
    assert snapshot(conn_b) == before


def test_ambient_mode_change_does_not_recheck_a_committed_manual_receipt(database, monkeypatch):
    conn, _, write, correction = database
    parent = add(conn, write)
    born_at = correction._parse_iso_to_epoch(
        conn.execute("SELECT valid_from FROM memory WHERE id=?", (parent,)).fetchone()[0]
    )
    assert born_at is not None and born_at.is_integer()
    monkeypatch.setattr(correction, "time", lambda: int(born_at) + 1)
    revision = correction.read_revision(conn, parent)
    assert revision is not None

    redaction_calls = []

    def would_redact(content):
        redaction_calls.append(content)
        return "The synthetic credential is [REDACTED].", 1

    monkeypatch.setattr(write, "redact_text", would_redact)
    request = {
        "mid": parent,
        "content": "The synthetic credential is synthetic-secret-marker.",
        "expected_revision": revision,
        "operation_id": "ambient-mode-replay",
        "capture_mode": None,
    }
    first, replayed = correction.correct(
        conn, **request, default_capture_mode="manual",
    )
    assert replayed is False
    assert redaction_calls == []
    before_replay = snapshot(conn)
    replay, replayed = correction.correct(
        conn, **request, default_capture_mode="auto",
    )
    assert replayed is True
    assert str(replay) == str(first)
    assert redaction_calls == []
    assert snapshot(conn) == before_replay


def test_auto_correction_refuses_redacted_content_without_writing(database, monkeypatch):
    conn, _, write, correction = database
    parent = add(conn, write)
    born_at = correction._parse_iso_to_epoch(
        conn.execute("SELECT valid_from FROM memory WHERE id=?", (parent,)).fetchone()[0]
    )
    assert born_at is not None and born_at.is_integer()
    monkeypatch.setattr(correction, "time", lambda: int(born_at) + 1)
    revision = correction.read_revision(conn, parent)
    assert revision is not None

    raw = "The synthetic credential is synthetic-secret-marker."
    sanitized = "The synthetic credential is [REDACTED]."

    def redact(content):
        if content == raw:
            return sanitized, 1
        return content, 0

    monkeypatch.setattr(write, "redact_text", redact)
    request = {
        "mid": parent,
        "expected_revision": revision,
        "operation_id": "auto-redaction",
        "capture_mode": "auto",
    }
    before = snapshot(conn)
    with pytest.raises(correction.CorrectionConflict) as error:
        correction.correct(conn, **request, content=raw)
    assert error.value.code == "correction_requires_sanitized_content"
    assert not conn.in_transaction
    assert snapshot(conn) == before

    result, replayed = correction.correct(conn, **request, content=sanitized)
    assert replayed is False
    rows, receipts = snapshot(conn)
    assert len(receipts) == 1
    successor = next(row for row in rows if row[0] == str(result))
    assert successor[1] == sanitized
    assert successor[2] == parent


def test_identical_rows_in_separate_stores_have_distinct_revisions(database, tmp_path):
    conn, _, write, correction = database
    parent = add(conn, write)
    observed = correction.read_revision(conn, parent)
    clone = sqlite3.connect(tmp_path / "clone.sqlite")
    clone.row_factory = sqlite3.Row
    try:
        conn.backup(clone)
        assert correction.read_revision(clone, parent) != observed
        before = snapshot(clone)
        with pytest.raises(correction.CorrectionConflict) as error:
            correction.correct(clone, mid=parent, content="The release port is 8674.",
                               expected_revision=observed, operation_id=str(uuid.uuid4()))
        assert error.value.code == "revision_conflict"
        assert snapshot(clone) == before
    finally:
        clone.close()


def test_namespace_round_trip_stales_the_observed_revision(database):
    conn, _, write, correction = database
    parent = add(conn, write)
    revision = correction.read_revision(conn, parent)
    intermediate = "project:correction-move"
    assert write.rekey_namespace(conn, from_namespace=NS, to_namespace=intermediate) == 1
    assert write.rekey_namespace(conn, from_namespace=intermediate, to_namespace=NS) == 1
    before = snapshot(conn)
    with pytest.raises(correction.CorrectionConflict) as error:
        correction.correct(conn, mid=parent, content="The release port is 8674.",
                           expected_revision=revision, operation_id="after-rekey")
    assert error.value.code == "revision_conflict"
    assert snapshot(conn) == before


def test_fractional_expiry_is_exclusive(database, monkeypatch):
    from datetime import datetime, timezone

    conn, _, write, correction = database
    parent = add(conn, write)
    conn.execute(
        "UPDATE memory SET valid_from=?, valid_until=? WHERE id=?",
        ("2026-01-01T00:00:00Z", "2026-07-01T12:30:05.500Z", parent),
    )
    conn.commit()
    expiry = datetime(2026, 7, 1, 12, 30, 5, 500000, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(correction, "time", lambda: expiry - 0.001)
    observed = correction.read_revision(conn, parent)
    assert observed
    monkeypatch.setattr(correction, "time", lambda: expiry)
    assert correction.read_revision(conn, parent) is None
    with pytest.raises(correction.CorrectionConflict) as error:
        correction.correct(conn, mid=parent, content="The release port is 8674.",
                           expected_revision=observed, operation_id="fractional-expiry")
    assert error.value.code == "revision_conflict"


def test_fractional_birth_waits_for_representable_history(database, monkeypatch):
    from datetime import datetime, timezone

    conn, _, write, correction = database
    parent = add(conn, write)
    before = "2026-07-01T12:30:05.250Z"
    conn.execute("UPDATE memory SET valid_from=? WHERE id=?", (before, parent))
    conn.commit()
    observed_time = datetime(2026, 7, 1, 12, 30, 5, 400000, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(correction, "time", lambda: observed_time)
    assert correction.read_revision(conn, parent) is None
    monkeypatch.setattr(correction, "time", lambda: observed_time + 1)
    revision = correction.read_revision(conn, parent)
    assert revision is not None
    result, replayed = correction.correct(
        conn, mid=parent, content="The release port is 8674.",
        expected_revision=revision, operation_id="whole-second-history",
    )
    assert replayed is False
    actual = conn.execute("SELECT valid_from, valid_until FROM memory WHERE id=?", (parent,)).fetchone()
    assert tuple(actual) == (before, "2026-07-01T12:30:06Z")
    successor = conn.execute("SELECT valid_from FROM memory WHERE id=?", (str(result),)).fetchone()
    assert successor[0] == actual[1]


def run_cli(env, *args):
    code, stdout, stderr = run_store(env, *args)
    return code, stdout + stderr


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


def test_local_correction_cli_does_not_spawn_and_replays_creation(tmp_path):
    import json

    env = {key: value for key, value in os.environ.items()
           if not key.startswith("ZMEM_") and key not in (
               "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
    env.update({
        "ZMEM_STORE": str(tmp_path / "store.sqlite"),
        "ZMEM_DATA": str(tmp_path),
        "ZMEM_MODELS_DIR": str(tmp_path / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_EMBED_PROFILE": "fake",
        "PYTHONIOENCODING": "utf-8",
    })

    def command(*arguments):
        code, stdout, stderr = run_store(env, *arguments)
        assert code == 0, (stdout, stderr)
        return json.loads(stdout), stderr

    parent = command("add", "--namespace", NS, "--type", "fact",
                     "--content", "The local service listens on 8531.", "--json")[0]["id"]
    revision = command("get", "--id", parent, "--with-revision")[0]["revision"]
    request = ("update", "--id", parent, "--content", "The local service listens on 8674.",
               "--expected-revision", revision, "--operation-id", "retry-612", "--json")
    result, _ = command(*request)
    env["ZMEM_CAPTURE_MODE"] = "reviewed"
    replay, replay_stderr = command(*request)
    assert result["replayed"] is False
    assert replay["replayed"] is True
    assert replay["id"] == result["id"]
    assert replay["created_new"] is True
    assert replay["warnings"] == []
    assert replay["warning_status"] == "not_retained_on_replay"
    assert "updated memory" not in replay_stderr

    conflict_code, conflict_stdout, conflict_stderr = run_store(
        env, *request, "--capture-mode", "auto",
    )
    assert conflict_code == 2, (conflict_stdout, conflict_stderr)
    assert json.loads(conflict_stdout)["error"] == "operation_conflict"

    next_parent = result["id"]
    next_revision = command("get", "--id", next_parent, "--with-revision")[0]["revision"]
    request = ("update", "--id", next_parent, "--content", "The service now listens on 9000.",
               "--expected-revision", next_revision, "--operation-id", "interrupt-612", "--json")
    marker = tmp_path / "reconcile.txt"
    env["CORRECTION_TEST_RECONCILIATION_LOG"] = str(marker)
    env["CORRECTION_TEST_INTERRUPT_RECONCILIATION"] = "1"
    code, output = run_cli(env, *request)
    assert code != 0
    assert "interrupted before procedure reconciliation" in output
    assert not marker.exists()
    del env["CORRECTION_TEST_INTERRUPT_RECONCILIATION"]
    recovered, _ = command(*request)
    assert recovered["replayed"] is True
    assert marker.read_text(encoding="utf-8").splitlines() == [next_parent, recovered["id"]]
    with closing(sqlite3.connect(tmp_path / "store.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory WHERE update_of=?", (next_parent,)).fetchone() == (1,)


def test_replayed_correction_retires_real_installed_procedure():
    import json
    from test_apply_ops_procedure_retire import FoldProcedureRetirementTests

    fixture = FoldProcedureRetirementTests()
    try:
        fixture.setUp()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("ZMEM_") and key not in (
                   "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
        env.update({
            "ZMEM_STORE": str(fixture.db_path),
            "ZMEM_DATA": str(fixture.root),
            "ZMEM_MODELS_DIR": str(fixture.root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        code, out, err = run_store(env, "get", "--id", "success-one", "--with-revision")
        assert code == 0, (out, err)
        revision = json.loads(out)["revision"]
        request = ("update", "--id", "success-one", "--content",
                   "Verification now requires the updated deployment evidence.",
                   "--expected-revision", revision, "--operation-id", "installed-retry", "--json")
        env["CORRECTION_TEST_RECONCILIATION_LOG"] = str(fixture.root / "reconcile.txt")
        env["CORRECTION_TEST_INTERRUPT_RECONCILIATION"] = "1"
        code, out, err = run_store(env, *request)
        assert code != 0 and "interrupted before procedure reconciliation" in err, (out, err)
        assert fixture.installed.exists()
        del env["CORRECTION_TEST_INTERRUPT_RECONCILIATION"]
        code, out, err = run_store(env, *request)
        assert code == 0, (out, err)
        assert json.loads(out)["replayed"] is True
        assert not fixture.installed.exists()
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
