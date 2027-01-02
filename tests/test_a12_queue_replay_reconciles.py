"""#726: a queued change to a procedure's source retires the installed skill."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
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


def _install(conn, root, title, sources=("success-one", "success-two"),
             counterexample="counterexample"):
    item = procedures.create_procedure(
        conn, namespace="project:alpha", title=title,
        trigger="When a deployment changes the persisted schema",
        steps=["Inspect the schema delta.", "Run the targeted migration test."],
        verification="Confirm rollback and read paths in staging.",
        source_memory_ids=list(sources),
        counterexample_memory_ids=[counterexample])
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
    for kind in MUTATIONS + ("update-fold", "fold"):
        with _store() as store:
            if kind == "update-fold":
                # The source is the predecessor; the ledger records the keeper.
                _memory(store.conn, store.root, "other", "an unrelated note", False)
                store.conn.commit()
                op = _op("update", content="an unrelated note")
            else:
                op = _fold_op() if kind == "fold" else _op(kind)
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


def _stale_with_recorded_op(store, canonical_id, *, principal="",
                            applied_at="2026-02-01T00:00:00Z"):
    """success-one is tombstoned without a reconcile; one op id is committed."""
    op = _op("supersede")
    store.conn.execute(
        "UPDATE memory SET superseded_at='2026-02-01T00:00:00Z' WHERE id='success-one'")
    store.conn.execute(
        "INSERT INTO applied_ops(op_id,principal,status,canonical_id,applied_at) "
        "VALUES (?,?,'committed',?,?)", (op["op_id"], principal, canonical_id, applied_at))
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
        # The CLI route prints the same line.
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            procedure_cli.reconcile_after_source_change(store.conn, "success-one")
        for name in names:
            assert f"edited skill kept active: {name}" in errors.getvalue()


def test_ops_flush_reports_a_non_ascii_skill_name():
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


def test_a_fold_reports_the_kept_skills_of_both_rows():
    with _store() as store:
        _memory(store.conn, store.root, "success-three", "canary deploy checked", True)
        _memory(store.conn, store.root, "success-four", "backup restore drilled", True)
        store.conn.commit()
        skills = [store.installed]
        for title, sources in (
                ("Canary check", ("success-one", "success-three")),
                ("Restore drill", ("success-two", "success-four"))):
            skills.append(_install(store.conn, store.root, title, sources)[1])
        for skill in skills:
            (skill / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        # The update folds success-one into success-two.
        [receipt] = _apply(store, _op("update", content="rollback path verified in staging"))
        assert receipt["canonical_id"] == "success-two", receipt
        prefix, _, names = receipt["procedure_retirement_error"].partition(": ")
        assert prefix == "edited skill kept active", receipt
        assert sorted(names.split(", ")) == sorted(s.name for s in skills), receipt


def test_a_failure_outranks_a_kept_skill_of_the_other_row():
    real = procedures.reconcile_for_memory

    def flaky(conn, memory_id):
        if memory_id == "success-one":
            raise ValueError("corrupt manifest")
        return real(conn, memory_id)

    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        with patch.object(procedures, "reconcile_for_memory", flaky):
            [receipt] = _apply(
                store, _op("update", content="rollback path verified in staging"))
        assert receipt["canonical_id"] == "success-two", receipt
        assert receipt["procedure_retirement_error"] == "procedure_retirement_incomplete", receipt


def test_kept_skills_are_read_once_and_not_printed_by_reconcile():
    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        with patch.object(procedures, "kept_active_skills",
                          wraps=procedures.kept_active_skills) as reads:
            _apply(store, _op("invalidate"))
        assert reads.call_count == 1, reads.call_count
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            procedure_cli.run(store.conn, SimpleNamespace(procedure_action="reconcile"))
        assert set(json.loads(output.getvalue())) == {"retired", "preserved", "failed"}


def test_a_replayed_add_or_capture_of_identical_content_does_not_report():
    for kind in ("add", "capture"):
        with _store() as store:
            (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
            op = dict(_stale_with_recorded_op(store, "success-one"), op=kind,
                      args={"namespace": "project:alpha", "content": CONTENT})
            [receipt] = _apply(store, op)
            assert receipt["status"] == "duplicate", receipt
            assert "procedure_retirement_error" not in receipt, receipt


def test_a_replayed_fold_reports_like_its_first_application():
    # Identical text folds in the writer when the padded namespace is trimmed there.
    padded = {"namespace": " project:alpha ", "type": "lesson", "content": CONTENT}
    for obstacle in ("edited", "no-root"):
        for op in (_fold_op(), dict(_fold_op(), op="capture"), dict(_fold_op(), args=padded)):
            with _store() as store:
                if obstacle == "edited":
                    (store.installed / "SKILL.md").write_text(
                        "edited by the user", encoding="utf-8")
                else:
                    os.rename(store.root / "skills", store.root / "skills-away")
                [first] = _apply(store, op)
                assert first["deduped"] and first["canonical_id"] == "success-one", first
                [replay] = _apply(store, op)
                assert replay["status"] == "duplicate", replay
                assert (replay.get("procedure_retirement_error")
                        == first["procedure_retirement_error"]), (first, replay)


def _changed_text_add(op, content="text that the row does not hold"):
    return dict(op, op="add", args={"namespace": "project:alpha", "content": content})


def test_a_replayed_add_ignores_a_procedure_newer_than_the_op():
    # The op created the row, the row text was rewritten later, and a procedure
    # was built on it after that. Only the age of the procedure shows this.
    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        op = _changed_text_add(_stale_with_recorded_op(store, "success-one"))
        [receipt] = _apply(store, op)
        assert receipt["status"] == "duplicate", receipt
        assert "procedure_retirement_error" not in receipt, receipt


def test_a_procedure_from_the_same_second_counts_as_older():
    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        # The two tables write the UTC suffix differently.
        assert store.item.created_at.endswith("Z")
        op = _changed_text_add(_stale_with_recorded_op(
            store, "success-one", applied_at=store.item.created_at[:-1] + "+00:00"))
        [receipt] = _apply(store, op)
        assert store.installed.name in receipt["procedure_retirement_error"], receipt


def test_a_replayed_identical_add_does_not_report():
    # The identical-content lane answers with the row id but changes nothing.
    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        [fold] = _apply(store, _fold_op())
        assert "procedure_retirement_error" in fold, fold
        op = _changed_text_add(_fold_op(), CONTENT)
        for status in ("committed", "duplicate"):
            [receipt] = _apply(store, op)
            assert (receipt["status"], receipt["canonical_id"]) == (status, "success-one")
            assert "procedure_retirement_error" not in receipt, receipt


def test_a_replayed_renewal_reports_like_its_first_application():
    # The add renews the expired fact, so it changes a row that holds its own text.
    fact = "the relay runs on the old host"
    with _store() as store:
        _memory(store.conn, store.root, "expired-fact", fact, False)
        store.conn.execute("UPDATE memory SET type='state', tags=? WHERE id='expired-fact'",
                           (",".join(f"relay-{n:04d}" for n in range(370)),))
        store.conn.execute(
            "INSERT INTO memory_expiry(memory_id,inject_until,expiry_class) "
            "VALUES ('expired-fact','2020-01-01T00:00:00Z','endpoint')")
        store.conn.commit()
        _, installed = _install(store.conn, store.root, "Relay check",
                                counterexample="expired-fact")
        skill = installed / "SKILL.md"
        original = skill.read_bytes()
        skill.write_text("edited by the user", encoding="utf-8")

        def renewal():
            return {"op_id": uuid.uuid4().hex, "op": "add", "args": {
                "namespace": "project:alpha", "type": "state", "content": fact,
                "expiry_class": "endpoint", "inject_until": "2099-01-01T00:00:00Z",
                "tags": ",".join(f"new-{n:04d}" for n in range(60))}}

        op, later = renewal(), renewal()
        [first] = _apply(store, op)
        assert (first["status"], first["deduped"], first["canonical_id"]) == (
            "committed", True, "expired-fact"), first
        # One receipt can carry both fields.
        assert first["warning_codes"] == ["tags_truncated"], first
        assert first["procedure_retirement_error"] == (
            f"edited skill kept active: {installed.name}"), first
        assert store.conn.execute(
            "SELECT inject_until FROM memory_expiry WHERE memory_id='expired-fact'"
        ).fetchone()[0] == "2099-01-01T00:00:00Z"

        # Issue #768: the ledger tells the renewal from an equal add that came
        # after it and changed nothing. A store before schema 21 has no flag.
        kept = first["procedure_retirement_error"]
        for replayed, status, error in (
                (op, "duplicate", kept), (later, "committed", None),
                (later, "duplicate", None)):
            [receipt] = _apply(store, replayed)
            assert (receipt["status"], receipt["canonical_id"]) == (status, "expired-fact")
            assert receipt.get("procedure_retirement_error") == error, receipt
        store.conn.execute("UPDATE applied_ops SET changed=NULL")
        store.conn.commit()
        [receipt] = _apply(store, op)
        assert "procedure_retirement_error" not in receipt, receipt
        assert installed.exists()

        # A replay finishes the retirement when nothing blocks it.
        skill.write_bytes(original)
        [receipt] = _apply(store, op)
        assert receipt["status"] == "duplicate", receipt
        assert not installed.exists()


def test_a_replayed_add_leaves_an_old_store_without_procedure_tables():
    with _store() as store:
        op = _changed_text_add(_stale_with_recorded_op(store, "success-one"))
        for table in procedures.PROCEDURE_TABLES:
            store.conn.execute(f'DROP TABLE "{table}"')
        store.conn.commit()
        [receipt] = _apply(store, op)
        assert receipt["status"] == "duplicate", receipt
        assert "procedure_retirement_error" not in receipt, receipt
        assert store.conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE name LIKE 'procedure%'").fetchone()[0] == 0


def test_a_replay_that_cannot_be_checked_does_not_stop_the_batch():
    broken = patch.object(procedures, "source_had_procedure",
                          side_effect=sqlite3.DatabaseError("malformed"))
    for case in ("add-text", "mutation-target", "database"):
        for edited in (True, False):
            with _store() as store:
                _memory(store.conn, store.root, "other", "an unrelated note", False)
                if edited:
                    (store.installed / "SKILL.md").write_text(
                        "edited by the user", encoding="utf-8")
                op = _stale_with_recorded_op(store, "success-one")
                if case == "mutation-target":
                    op["args"]["id_or_dep"] = "\ud800"
                else:
                    op = _changed_text_add(op, "\ud800" if case == "add-text" else "new text")
                with broken if case == "database" else contextlib.nullcontext():
                    replay, sibling = _apply(store, op, _op("supersede", "other"))
                assert replay["status"] == "duplicate", (case, replay)
                assert sibling["status"] == "committed", (case, sibling)
                assert _is_superseded(store, "other")
                # The recorded row is still reconciled; an unchecked add is silent.
                assert store.installed.exists() == edited, case
                assert ("procedure_retirement_error" in replay) == (
                    edited and case == "mutation-target"), (case, replay)


def test_a_replay_check_that_loses_the_transaction_stops_the_batch():
    def lose(conn, *_args):
        conn.rollback()
        raise sqlite3.OperationalError("disk I/O error")

    with _store() as store:
        _memory(store.conn, store.root, "other", "an unrelated note", False)
        op = _changed_text_add(_stale_with_recorded_op(store, "success-one"))
        with patch.object(procedures, "source_had_procedure", lose):
            try:
                _apply(store, _op("supersede", "other"), op)
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError("receipts for a batch that was rolled back")
        assert not _is_superseded(store, "other")


def test_a_replay_needs_the_permission_of_a_first_application():
    late = "2099-01-01T00:00:00+00:00"
    for kind in ("supersede", "add"):
        for edited in (True, False):
            with _store() as store:
                if edited:
                    (store.installed / "SKILL.md").write_text(
                        "edited by the user", encoding="utf-8")
                op = _stale_with_recorded_op(
                    store, "success-one", principal="p", applied_at=late)
                if kind == "add":
                    op = _changed_text_add(op)
                # An add needs a known principal; a mutation also needs mutate.
                denied = [None] + ([_principal(capabilities=["write"])]
                                   if kind == "supersede" else [])
                for resolved in denied:
                    [receipt] = ops.apply_ops(
                        store.conn, [op], principal="p",
                        principal_lookup=lambda _id: resolved)["receipts"]
                    assert receipt["status"] == "duplicate", receipt
                    assert receipt["canonical_id"] == "success-one", receipt
                    assert "procedure_retirement_error" not in receipt, receipt
                    assert store.installed.exists(), (kind, resolved)
                allowed = _principal(
                    capabilities=["write"] if kind == "add" else ["mutate"])
                [receipt] = ops.apply_ops(
                    store.conn, [op], principal="p",
                    principal_lookup=lambda _id: allowed)["receipts"]
                assert ("procedure_retirement_error" in receipt) == edited, receipt
                assert store.installed.exists() == edited


def test_a_replayed_mutation_still_reports():
    with _store() as store:
        (store.installed / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        op = _stale_with_recorded_op(store, "success-one")
        [receipt] = _apply(store, op)
        assert receipt["status"] == "duplicate", receipt
        assert store.installed.name in receipt["procedure_retirement_error"], receipt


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


def test_a_target_id_that_cannot_be_stored_rejects_only_its_own_op():
    for kind in MUTATIONS:
        for key in ("id_or_dep", "id"):
            with _store() as store:
                _memory(store.conn, store.root, "other", "an unrelated note", False)
                store.conn.commit()
                bad = _op(kind)
                del bad["args"]["id_or_dep"]
                bad["args"][key] = "\ud800"
                refused, sibling = _apply(store, bad, _op("supersede", "other"))
                assert (refused["op_id"], refused["status"], refused["error"]) == (
                    bad["op_id"], "rejected", "bad_op"), (kind, key, refused)
                assert sibling["status"] == "committed", (kind, key, sibling)
                assert _is_superseded(store, "other")


def test_an_op_id_that_cannot_be_stored_rejects_only_its_own_op():
    for bad in (_fold_op(), *(_op(kind) for kind in MUTATIONS)):
        with _store() as store:
            _memory(store.conn, store.root, "other", "an unrelated note", False)
            store.conn.commit()
            bad["op_id"] = "\ud800"
            refused, sibling = _apply(store, bad, _op("supersede", "other"))
            assert (refused["op_id"], refused["status"], refused["error"]) == (
                "\ud800", "rejected", "bad_op"), refused
            assert sibling["status"] == "committed", sibling
            assert not _is_superseded(store)


def test_no_other_text_of_an_op_stops_the_batch():
    fields = ("namespace", "type", "content", "tags", "signal", "source_ref",
              "capture_mode", "expiry_class", "inject_until", "reason")
    for kind in ("add", "capture", *MUTATIONS):
        for field in (*fields, "depends_on"):
            with _store() as store:
                _memory(store.conn, store.root, "other", "an unrelated note", False)
                store.conn.commit()
                op = {**_fold_op(), "op": kind} if kind in ("add", "capture") else _op(kind)
                (op if field == "depends_on" else op["args"])[field] = "\ud800"
                receipt, sibling = _apply(store, op, _op("supersede", "other"))
                assert receipt["op_id"] == op["op_id"], (kind, field, receipt)
                assert sibling["status"] == "committed", (kind, field, sibling)


# #768 criterion 4. The same words as success-one in another order: no fold, but
# a link, and the link adds the tags of the new row to success-one.
SIMILAR = "the new schema verified against migration"


def _similar_args(**extra):
    return {"namespace": "project:alpha", "type": "lesson", "content": SIMILAR,
            "tags": "rollout", **extra}


def _add_similar(kind="add"):
    return {"op_id": uuid.uuid4().hex, "op": kind, "args": _similar_args()}


def _assert_only_tags_changed(store):
    """The write reached success-one through its tags and in no other way."""
    row = store.conn.execute(
        "SELECT tags, content, superseded_at FROM memory WHERE id='success-one'").fetchone()
    assert tuple(row) == ("rollout", CONTENT, None), tuple(row)


def _unrelated(store):
    _memory(store.conn, store.root, "other", "an unrelated note", False)
    store.conn.commit()


def _store_py(store, *argv):
    import subprocess

    env = dict(os.environ, ZMEM_STORE=str(store.root / "store.sqlite3"))
    env.pop("ZMEM_REMOTE_URL", None)
    result = subprocess.run(
        [sys.executable, "-X", "utf8",
         str(ROOT / "skills" / "memory" / "scripts" / "store.py"), *argv],
        env=env, text=True, encoding="utf-8", capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr


def test_a_write_that_tags_a_neighbour_retires_its_procedure():
    for kind in ("add", "capture", "update"):
        with _store() as store:
            _unrelated(store)
            [receipt] = _apply(store, _add_similar(kind) if kind != "update" else
                               _op("update", "other", content=SIMILAR, tags="rollout"))
            assert receipt["status"] == "committed", receipt
            assert receipt["canonical_id"] != "success-one", receipt
            _assert_only_tags_changed(store)
            assert not store.installed.exists(), kind
            assert "procedure_retirement_error" not in receipt, receipt


def test_a_neighbour_retirement_that_fails_or_is_kept_is_on_the_receipt():
    for kind in ("add", "update"):
        for outcome in ("failed", "kept"):
            with _store() as store:
                _unrelated(store)
                if outcome == "failed":
                    os.rename(store.root / "skills", store.root / "skills-away")
                    expected = "procedure_retirement_incomplete"
                else:
                    (store.installed / "SKILL.md").write_text(
                        "edited by the user", encoding="utf-8")
                    expected = f"edited skill kept active: {store.installed.name}"
                [receipt] = _apply(store, _add_similar() if kind == "add" else
                                   _op("update", "other", content=SIMILAR, tags="rollout"))
                _assert_only_tags_changed(store)
                assert receipt.get("procedure_retirement_error") == expected, (kind, receipt)


def test_a_receipt_names_the_kept_skills_of_its_row_and_of_a_neighbour():
    with _store() as store:
        _memory(store.conn, store.root, "success-three", "canary deploy checked", True)
        _memory(store.conn, store.root, "success-four", "backup restore drilled", True)
        store.conn.commit()
        _, other = _install(store.conn, store.root, "Canary check",
                            ("success-three", "success-four"))
        for skill in (store.installed, other):
            (skill / "SKILL.md").write_text("edited by the user", encoding="utf-8")
        [receipt] = _apply(store, _op("update", "success-three",
                                      content=SIMILAR, tags="rollout"))
        _assert_only_tags_changed(store)
        prefix, _, names = receipt["procedure_retirement_error"].partition(": ")
        assert prefix == "edited skill kept active", receipt
        assert sorted(names.split(", ")) == sorted(
            (store.installed.name, other.name)), receipt


def test_a_write_that_changes_no_neighbour_reconciles_none():
    for extra in ({"tags": ""}, {"content": "a plain remark on something else"}):
        with _store() as store:
            asked = []
            with patch.object(procedures, "reconcile_for_memory",
                              lambda _conn, memory_id: asked.append(memory_id)):
                [receipt] = _apply(store, {**_add_similar(), "args": _similar_args(**extra)})
            assert receipt["status"] == "committed", receipt
            assert asked == [], (extra, asked)


def test_the_add_command_retires_the_procedure_of_a_neighbour():
    with _store() as store:
        _store_py(store, "add", "--namespace", "project:alpha", "--type", "lesson",
                  "--content", SIMILAR, "--tags", "rollout", "--json")
        _assert_only_tags_changed(store)
        assert not store.installed.exists()


def test_the_update_command_retires_the_procedure_of_a_neighbour():
    with _store() as store:
        _unrelated(store)
        _store_py(store, "update", "--id", "other", "--content", SIMILAR,
                  "--tags", "rollout", "--json")
        _assert_only_tags_changed(store)
        assert not store.installed.exists()


def test_a_renewal_retires_the_procedure_of_a_neighbour():
    with _store() as store:
        _memory(store.conn, store.root, "deadline", SIMILAR, False)
        store.conn.execute(
            "UPDATE memory SET type='state', tags='rollout' WHERE id='deadline'")
        store.conn.execute(
            "INSERT INTO memory_expiry(memory_id,inject_until,expiry_class) "
            "VALUES ('deadline','2026-02-01T00:00:00Z','setting')")
        store.conn.commit()
        _store_py(store, "renew", "--id", "deadline",
                  "--inject-until", "2099-01-01T00:00:00Z", "--json")
        _assert_only_tags_changed(store)
        assert not store.installed.exists()


def test_a_replayed_capture_backlog_retires_the_procedure_of_a_neighbour():
    from storelib import capture_backlog, capture_write, cli, write
    from storelib.prepared_embedding import VectorPreparationUnavailable

    with _store() as store:
        # A busy model sends an automatic capture to the real backlog.
        with patch.object(write, "prepare_embedding",
                          side_effect=VectorPreparationUnavailable("busy")):
            try:
                write.add_memory(
                    store.conn, namespace="project:alpha", type_="lesson",
                    content=SIMILAR, tags="rollout", capture_mode="auto",
                    _capture_op_id=str(uuid.uuid4()))
            except capture_write.QueuedCapture:
                pass
            else:
                raise AssertionError("the capture did not enter the backlog")
        assert store.installed.exists()
        result = cli._run_capture_replay(store.conn)
        assert (result["ok"], result["applied"]) == (True, 1), result
        counts = capture_backlog.status(store.conn)["counts"]
        assert (counts["pending"], counts["applied"]) == (0, 1), counts
        _assert_only_tags_changed(store)
        assert not store.installed.exists()


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print(f"ok {_name}")
