"""Public contracts for consent and training acknowledgement replay."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

import test_training_capture_cli as cli_fixtures
import test_training_exporter as export_fixtures
from storelib import training as exporter
from storelib.training_capture import revoke_training_capture


@contextmanager
def _fixture(test_case):
    case = test_case()
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()


def _load_ack(case, delivery_id, caller="local-cli"):
    case.env["ZMEM_TRAINING_CALLER_ID"] = caller
    path = case.root / "consent-ack.json"
    path.write_text(json.dumps({
        "delivery_snapshot_id": delivery_id,
        "attestation": {"attested_by": caller},
    }), encoding="utf-8")
    return case._run("capture-training-acknowledge", "--input", str(path))


def _receipt(result):
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _time_state(case, capture_id):
    with closing(sqlite3.connect(case.store)) as conn, conn:
        return conn.execute(
            "SELECT acknowledged_at, revoked_at, finalized_at, updated_at, acknowledgement_attestation "
            "FROM training_capture WHERE capture_id=?",
            (capture_id,),
        ).fetchone()


def test_replay():
    with _fixture(cli_fixtures.TrainingCaptureCliTests) as case:
        delivery = str(uuid4())
        payload = case._payload(delivery)
        capture = _receipt(case._delivery(payload))["capture_id"]
        original = _receipt(_load_ack(case, delivery))
        assert original["replayed"] is False
        assert original["current_consent"]["eligible"] is True
        _receipt(case._run("capture-training-revoke", "--delivery-snapshot-id", delivery,
                           "--reason", "operator requested removal"))
        persisted = _time_state(case, capture)
        replay = _receipt(_load_ack(case, delivery))
        assert replay["historical_acknowledgement"] == original["historical_acknowledgement"]
        assert replay["historical_acknowledgement"]["acknowledged_at"] == persisted[0]
        assert replay["replayed"] is True
        assert replay["current_consent"] == {
            "eligible": False, "reason": "revoked", "revoked_at": persisted[1],
        }
        assert "operator requested removal" not in json.dumps(replay)
        assert _time_state(case, capture) == persisted
        denied = case._delivery(payload)
        assert denied.returncode != 0 and "revoked" in denied.stderr.lower()
        assert _time_state(case, capture) == persisted
        with closing(sqlite3.connect(case.store)) as conn, conn:
            assert conn.execute("SELECT count(*) FROM training_delivery_snapshot").fetchone() == (1,)


def test_compat():
    with _fixture(cli_fixtures.TrainingCaptureCliTests) as case:
        delivery = str(uuid4())
        capture = _receipt(case._delivery(case._payload(delivery)))["capture_id"]
        first = _receipt(_load_ack(case, delivery))
        replay = _receipt(_load_ack(case, delivery))
        old = {"capture_id": capture, "delivery_snapshot_id": delivery, "state": "acknowledged"}
        assert {key: first[key] for key in old} == old
        assert {key: replay[key] for key in old} == old
        assert replay["historical_acknowledgement"] == first["historical_acknowledgement"]
        assert first["replayed"] is False and replay["replayed"] is True
        assert replay["current_consent"]["eligible"] is True
        persisted = _time_state(case, capture)
        # Build a legacy completed record using the same admitted capture history.
        with closing(sqlite3.connect(case.store)) as conn, conn:
            conn.execute("UPDATE training_capture SET state='completed', finalized_at=? WHERE capture_id=?",
                         (persisted[0], capture))
        completed = _receipt(_load_ack(case, delivery))
        assert completed["state"] == "completed" and completed["replayed"] is True
        assert completed["historical_acknowledgement"] == first["historical_acknowledgement"]
        before_conflict = _time_state(case, capture)
        refused = _load_ack(case, delivery, caller="different-local-service")
        assert refused.returncode != 0 and "conflicting delivery acknowledgement replay" in refused.stderr
        assert _time_state(case, capture) == before_conflict


def test_pending():
    import pyarrow.parquet as pq

    with _fixture(export_fixtures.TrainingExporterTests) as case:
        revoked = str(UUID(int=1))
        retained = str(UUID(int=2))
        case._seed_capture(capture_id=revoked, task_id="withdrawn", fixture_suffix="-first")
        case._seed_capture(capture_id=retained, task_id="retained", memory_id="mem-2",
                           evidence_id="ev-2", event_id="event-2", fixture_suffix="-second")
        # File-backed WAL permits a separate governor to attempt revocation
        # during the final publication callback without sleeps or threads.
        database = case._path_root / "consent-export.sqlite"
        with closing(sqlite3.connect(database)) as disk, disk:
            case.conn.backup(disk)
            disk.execute("PRAGMA journal_mode=WAL")
        destination = case._path_root / "published"
        replaced = exporter.os.replace
        committed_before_manifest = []

        def publish(source, target):
            if Path(target) == destination / "manifest.json":
                with closing(sqlite3.connect(database, timeout=0)) as worker, worker:
                    try:
                        worker.execute("BEGIN IMMEDIATE")
                        worker.row_factory = sqlite3.Row
                        revoke_training_capture(worker, revoked, reason="operator withdrawal")
                    except sqlite3.OperationalError as exc:
                        assert "locked" in str(exc).lower()
                        committed_before_manifest.append(False)
                    else:
                        committed_before_manifest.append(True)
            replaced(source, target)

        with closing(sqlite3.connect(database, timeout=0.1)) as store:
            store.row_factory = sqlite3.Row
            with patch.object(exporter.os, "replace", publish):
                exporter.write_training_views(
                    store, out_dir=str(destination), namespace="project:demo",
                    snapshot_id="before-revocation", reviewer_confirmed=True,
                )
            assert committed_before_manifest == [False], "revocation raced past the publication check"
            revoke_training_capture(store, revoked, reason="operator withdrawal")
            destination = case._path_root / "after-withdrawal"
            exporter.write_training_views(
                store, out_dir=str(destination), namespace="project:demo",
                snapshot_id="after-revocation", reviewer_confirmed=True,
            )
            rows = pq.read_table(destination / "sft-000.parquet").to_pylist()
            assert [row["task_id"] for row in rows] == [retained]
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            assert manifest["excluded_counts"]["revoked"] == 1
            assert all(revoked not in json.dumps(row) for row in rows)


if __name__ == "__main__":
    suite = unittest.TestSuite(unittest.FunctionTestCase(check) for check in (
        test_replay, test_pending, test_compat,
    ))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
