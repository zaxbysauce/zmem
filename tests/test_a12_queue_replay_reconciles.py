"""#726: a queued change to a procedure's source retires the installed skill."""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))

from storelib import ops, procedure_cli, procedures, schema
from storelib.delivery_ledger import record_feedback_event

MUTATIONS = ("update", "supersede", "invalidate")
CONTENT = "migration verified against the new schema"


class _Legacy:
    revoked = False
    capabilities = None
    principal_id = "legacy"
    scoped = False
    namespaces = None


def _memory(conn, root, mid, content, success):
    count = 3 if success else 1
    conn.execute(
        "INSERT INTO memory(id,namespace,type,content,content_norm,signal,confidence,"
        "valid_from,ingestion_ts,applied_count,violated_count) "
        "VALUES (?, 'project:alpha', 'lesson', ?, ?, 'test', 0.9, "
        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', ?, ?)",
        (mid, content, content, count if success else 0, 0 if success else count))
    for index in range(count):
        eid = f"evidence-{mid}-{index}"
        session = f"session-{mid}-{index}"
        kind = "test_result" if success else "tool_failure"
        timestamp = f"2026-01-01T00:00:{index:02d}Z"
        excerpt = f"{content}; observation {index}"
        digest = hashlib.sha256(f"{kind}|{timestamp}|{excerpt}".encode()).hexdigest()
        conn.execute(
            "INSERT INTO evidence(id,session_id,lane,moment,kind,ts,hash,excerpt,ref_path,ref_offset) "
            "VALUES (?,?,'main',?,?,?,?,?,'',0)",
            (eid, session, index, kind, timestamp, digest, excerpt))
        conn.execute("INSERT INTO memory_evidence(memory_id,evidence_id) VALUES (?,?)",
                     (mid, eid))
        record_feedback_event(str(root), session, f"event-{mid}-{index}", mid,
                              "applied" if success else "violated", 1, eid)


def _install(conn, root, title):
    item = procedures.create_procedure(
        conn, namespace="project:alpha", title=title,
        trigger="When a deployment changes the persisted schema",
        steps=["Inspect the schema delta.", "Run the targeted migration test."],
        verification="Confirm rollback and read paths in staging.",
        source_memory_ids=["success-one", "success-two"],
        counterexample_memory_ids=["counterexample"])
    conn.commit()
    digest = hashlib.sha256(
        procedures.render_procedure_skill(item).encode()).hexdigest()
    procedures.approve_procedure(conn, item.id, digest)
    conn.commit()
    [installed] = procedures.install_procedure(
        conn, item.id, skills_dirs=[root / "skills"])
    assert installed.exists()
    return item, installed


@contextlib.contextmanager
def _store():
    """A store with one installed procedure built on success-one/success-two."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        with patch.dict(os.environ, {"ZMEM_DATA": str(root),
                                     "ZMEM_MODELS_DIR": str(root / "missing"),
                                     "ZMEM_MODEL_AUTODOWNLOAD": "0"}):
            conn = sqlite3.connect(root / "store.sqlite3")
            conn.row_factory = sqlite3.Row
            try:
                schema.init_db(conn)
                schema.migrate(conn)
                _memory(conn, root, "success-one", CONTENT, True)
                _memory(conn, root, "success-two", "rollback path verified in staging", True)
                _memory(conn, root, "counterexample", "the nearby deployment path is sharded", False)
                conn.commit()
                item, installed = _install(conn, root, "Verify migration before rollout")
                yield SimpleNamespace(conn=conn, root=root, item=item, installed=installed)
            finally:
                conn.close()


def _op(kind, target="success-one", **extra):
    args = {"id_or_dep": target}
    if kind == "update":
        args["content"] = "replacement guidance for the deployment"
    elif kind == "invalidate":
        args["reason"] = "the guidance was wrong"
    args.update(extra)
    return {"op_id": uuid.uuid4().hex, "op": kind, "args": args}


def _fold_op():
    return {"op_id": uuid.uuid4().hex, "op": "add",
            "args": {"namespace": "project:alpha", "type": "lesson",
                     "content": CONTENT.replace(" ", "  ", 1)}}


def _apply(store, *batch):
    return ops.apply_ops(store.conn, list(batch), default_principal=_Legacy())["receipts"]


def _is_superseded(store, mid="success-one"):
    return store.conn.execute(
        "SELECT superseded_at FROM memory WHERE id=?", (mid,)).fetchone()[0] is not None


def test_mutations_reconcile():
    for kind in MUTATIONS:
        with _store() as store:
            [receipt] = _apply(store, _op(kind))
            assert receipt["status"] == "committed", receipt
            assert not store.installed.exists(), kind
            assert "procedure_retirement_error" not in receipt, receipt


def test_update_that_folds_reconciles_both_rows():
    # success-one is the keeper here; the op's own target is unrelated.
    with _store() as store:
        _memory(store.conn, store.root, "other", "an unrelated note", False)
        store.conn.commit()
        [receipt] = _apply(store, _op("update", "other", content=CONTENT))
        assert receipt["canonical_id"] == "success-one", receipt
        assert not store.installed.exists()


def test_failure_does_not_undo_commit():
    for kind in ("fold",) + MUTATIONS:
        with _store() as store:
            # A missing skills root makes the real retirement fail.
            os.rename(store.root / "skills", store.root / "skills-away")
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                [receipt] = _apply(store, _fold_op() if kind == "fold" else _op(kind))
            assert receipt["status"] == "committed", receipt
            assert not store.conn.in_transaction
            if kind == "fold":
                assert "retirement incomplete" in errors.getvalue()
            else:
                assert _is_superseded(store), kind


def test_failure_is_reported_in_receipt():
    for kind in ("fold",) + MUTATIONS:
        with _store() as store:
            os.rename(store.root / "skills", store.root / "skills-away")
            [receipt] = _apply(store, _fold_op() if kind == "fold" else _op(kind))
            assert receipt["procedure_retirement_error"] == "procedure_retirement_incomplete", receipt


def test_one_failing_id_does_not_stop_the_others():
    real = procedures.reconcile_for_memory

    def flaky(conn, memory_id):
        if memory_id == "aaa-row":
            conn.execute("BEGIN IMMEDIATE")
            raise ValueError("corrupt manifest")
        return real(conn, memory_id)

    with _store() as store:
        _memory(store.conn, store.root, "aaa-row", "an unrelated note", False)
        store.conn.commit()
        with patch.object(procedures, "reconcile_for_memory", flaky):
            first, second = _apply(store, _op("supersede", "aaa-row"), _op("supersede"))
        assert first["procedure_retirement_error"] == "procedure_retirement_incomplete", first
        assert "procedure_retirement_error" not in second, second
        assert not store.installed.exists()
        assert _is_superseded(store, "aaa-row")


def test_one_failing_procedure_does_not_stop_the_others():
    real = procedures.procedure_status

    with _store() as store:
        other, other_installed = _install(store.conn, store.root, "Second rollout check")
        broken, healthy = sorted(
            [(store.item.id, store.installed), (other.id, other_installed)])

        def flaky(conn, procedure_id):
            if procedure_id == broken[0]:
                raise ValueError("corrupt procedure row")
            return real(conn, procedure_id)

        with patch.object(procedures, "procedure_status", flaky):
            [receipt] = _apply(store, _op("supersede"))
        assert receipt["procedure_retirement_error"] == "procedure_retirement_incomplete", receipt
        assert broken[1].exists()
        assert not healthy[1].exists()


def test_refused_op_is_not_a_change():
    with _store() as store:
        with patch.object(procedures, "reconcile_for_memory") as reconcile:
            [receipt] = _apply(store, _op("invalidate", reason=" "))
        assert receipt["status"] == "rejected", receipt
        reconcile.assert_not_called()
        assert store.installed.exists()


def test_replay_finishes_an_interrupted_reconcile():
    nothing = {"retired": [], "preserved": [], "failed": []}
    for kind in MUTATIONS + ("update-fold",):
        with _store() as store:
            if kind == "update-fold":
                # The source is the predecessor; the ledger records the keeper.
                _memory(store.conn, store.root, "other", "an unrelated note", False)
                store.conn.commit()
                op = _op("update", content="an unrelated note")
            else:
                op = _op(kind)
            with patch.object(procedures, "reconcile_for_memory", return_value=nothing):
                _apply(store, op)
            assert store.installed.exists()
            superseded = _is_superseded(store)
            [receipt] = _apply(store, op)
            assert receipt["status"] == "duplicate", receipt
            assert not store.installed.exists(), kind
            assert superseded == _is_superseded(store)


def test_caller_transaction_is_left_to_the_caller():
    for kind in MUTATIONS:
        with _store() as store:
            store.conn.execute("BEGIN")
            _apply(store, _op(kind))
            assert store.conn.in_transaction
            assert store.installed.exists()
            store.conn.rollback()
            assert not _is_superseded(store)


def test_cli_apply_ops_retires_in_the_same_command():
    import json
    import subprocess

    with _store() as store:
        env = dict(os.environ, ZMEM_STORE=str(store.root / "store.sqlite3"))
        env.pop("ZMEM_REMOTE_URL", None)
        store.conn.close()
        result = subprocess.run(
            [sys.executable, str(ROOT / "skills" / "memory" / "scripts" / "store.py"),
             "apply-ops", "--in", "-", "--json"],
            input=json.dumps(_op("invalidate")) + "\n", env=env, text=True,
            encoding="utf-8", capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr
        [receipt] = json.loads(result.stdout)["receipts"]
        assert receipt["status"] == "committed", receipt
        assert not store.installed.exists(), result.stderr


def _principal(capabilities=None, namespaces=None):
    return SimpleNamespace(revoked=False, capabilities=capabilities, principal_id="p",
                           scoped=namespaces is not None,
                           namespaces=frozenset(namespaces or ()))


def _replay_as(store, principal, op):
    [receipt] = ops.apply_ops(store.conn, [op], default_principal=principal)["receipts"]
    assert receipt["status"] == "duplicate", receipt


def _stale_with_recorded_op(store, canonical_id):
    """success-one is tombstoned without a reconcile; one op id is committed."""
    op = _op("supersede")
    store.conn.execute(
        "UPDATE memory SET superseded_at='2026-02-01T00:00:00Z' WHERE id='success-one'")
    store.conn.execute(
        "INSERT INTO applied_ops(op_id,principal,status,canonical_id,applied_at) "
        "VALUES (?,'','committed',?,'2026-02-01T00:00:00Z')", (op["op_id"], canonical_id))
    store.conn.commit()
    return op


def test_an_edited_skill_is_kept_and_reported():
    with _store() as store:
        _, second = _install(store.conn, store.root, "Second rollout check")
        for skill in (store.installed, second):
            (skill / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        names = (store.installed.name, second.name)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            [receipt] = _apply(store, _op("invalidate"))
        assert receipt["status"] == "committed", receipt
        reported = receipt["procedure_retirement_error"]
        assert reported.startswith("edited skill kept active: "), receipt
        for name in names:
            assert name in reported, receipt
            assert f"edited skill kept active: {name}" in errors.getvalue()
        assert store.installed.exists() and second.exists()
        # The CLI route: the line is printed and "nothing failed" stays True.
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            done = procedure_cli.reconcile_after_source_change(store.conn, "success-one")
        assert done is True
        for name in names:
            assert f"edited skill kept active: {name}" in errors.getvalue()


def test_ops_flush_reports_a_non_ascii_skill_name():
    import json
    import subprocess

    from fleet import opqueue

    with _store() as store:
        # UTF-8 of this title holds bytes that cp1252 cannot decode.
        _, skill = _install(store.conn, store.root, "\u3059\u3079\u3066\u306e\u624b\u9806")
        assert not skill.name.isascii(), skill.name
        (skill / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        # A locale codec that is not UTF-8, on every platform.
        env = dict(os.environ, ZMEM_STORE=str(store.root / "store.sqlite3"),
                   PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C")
        for name in ("PYTHONIOENCODING", "ZMEM_REMOTE_URL"):
            env.pop(name, None)
        opqueue.enqueue("local", "invalidate",
                        {"id_or_dep": "success-one", "reason": "wrong"}, env=env)
        store.conn.close()
        result = subprocess.run(
            [sys.executable, str(ROOT / "skills" / "memory" / "scripts" / "store.py"),
             "ops-flush", "--local"],
            env=env, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr
        [receipt] = json.loads(result.stdout.decode("ascii"))["receipts"]
        assert skill.name in receipt["procedure_retirement_error"], receipt
        assert opqueue.pending("local", env) == []


def test_replay_target_needs_capability_and_scope():
    for principal in (_principal(capabilities=["write"]),
                      _principal(namespaces=["project:beta"])):
        with _store() as store:
            op = _stale_with_recorded_op(store, None)
            _replay_as(store, principal, op)
            assert store.installed.exists()
            _replay_as(store, _principal(), op)
            assert not store.installed.exists()


def test_replay_scopes_the_recorded_row():
    with _store() as store:
        op = _stale_with_recorded_op(store, "success-one")
        _replay_as(store, _principal(namespaces=["project:beta"]), op)
        assert store.installed.exists()
        _replay_as(store, _principal(namespaces=["project:alpha"]), op)
        assert not store.installed.exists()


def test_every_receipt_of_a_changed_id_is_flagged():
    with _store() as store:
        os.rename(store.root / "skills", store.root / "skills-away")
        receipts = _apply(store, _fold_op(), _fold_op())
        assert [r["canonical_id"] for r in receipts] == ["success-one"] * 2, receipts
        assert all("procedure_retirement_error" in r for r in receipts), receipts


def test_a_handled_reconcile_error_is_reported():
    with _store() as store:
        with patch.object(procedures, "reconcile_for_memory", side_effect=OSError("disk")):
            [receipt] = _apply(store, _op("supersede"))
        assert receipt["procedure_retirement_error"] == "procedure_retirement_incomplete"


def test_reconcile_after_source_change_returns_completion():
    with _store() as store:
        call = procedure_cli.reconcile_after_source_change
        assert call(store.conn, "success-one") is True
        with patch.object(procedures, "reconcile_for_memory", side_effect=OSError("disk")):
            assert call(store.conn, "x") is False
        failed = {"retired": [], "preserved": [], "failed": ["one"]}
        with patch.object(procedures, "reconcile_for_memory", return_value=failed):
            assert call(store.conn, "x") is False


def test_reconcile_all_continues_past_a_bad_row():
    with _store() as store:
        other, other_installed = _install(store.conn, store.root, "Second rollout check")
        broken, healthy = sorted(
            [(store.item.id, store.installed), (other.id, other_installed)])
        store.conn.execute("UPDATE procedure SET steps_json='{' WHERE id=?", (broken[0],))
        store.conn.execute(
            "UPDATE memory SET superseded_at='2026-02-01T00:00:00Z' WHERE id='success-one'")
        store.conn.commit()
        result = procedures.reconcile_all_installed_procedures(store.conn)
        assert len(result["failed"]) == 1 and broken[0] in result["failed"][0], result
        assert not healthy[1].exists()
        assert not store.conn.in_transaction


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print(f"ok {_name}")
