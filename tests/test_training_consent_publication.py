"""Additional consent checks for publication after durable snapshot binding."""
from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from uuid import UUID, uuid4

import test_training_capture_cli as cli_fixtures
import test_training_exporter as export_fixtures
from test_product_consent import _fixture, _load_ack, _receipt
from storelib import training as exporter
from storelib.training_capture import revoke_training_capture


def test_metadata_only_acknowledgement_does_not_confer_consent():
    with _fixture(cli_fixtures.TrainingCaptureCliTests) as case:
        payload = case._payload(str(uuid4()))
        for key in ("consent_scope", "content_license", "redaction_policy_version"):
            del payload[key]
        _receipt(case._delivery(payload))
        result = _receipt(_load_ack(case, payload["delivery_snapshot_id"]))
        assert result["state"] == "acknowledged"
        assert result["current_consent"] == {
            "eligible": False, "reason": "governance_missing", "revoked_at": None,
        }


def test_revocation_after_snapshot_binding_preserves_previous_generation():
    import pyarrow.parquet as pq

    with _fixture(export_fixtures.TrainingExporterTests) as case:
        revoked, retained = str(UUID(int=1)), str(UUID(int=2))
        case._seed_capture(capture_id=revoked, fixture_suffix="-first")
        case._seed_capture(capture_id=retained, task_id="retained", memory_id="mem-2",
                           evidence_id="ev-2", event_id="event-2", fixture_suffix="-second")
        database = case._path_root / "post-bind.sqlite"
        with closing(sqlite3.connect(database)) as disk, disk:
            case.conn.backup(disk)
            disk.execute("PRAGMA journal_mode=WAL")
        destination = case._path_root / "dataset"
        after_binding = []

        class RevokingConnection(sqlite3.Connection):
            def commit(self):
                super().commit()
                if after_binding:
                    return
                binding = self.execute(
                    "SELECT 1 FROM training_export_snapshot_binding WHERE snapshot_id=?",
                    ("stale",),
                ).fetchone()
                if binding is not None:
                    with closing(sqlite3.connect(database, timeout=0)) as governor:
                        governor.row_factory = sqlite3.Row
                        revoke_training_capture(governor, revoked, reason="operator withdrawal")
                    after_binding.append(True)

        def write(store, snapshot_id):
            return exporter.write_training_views(
                store, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
            )

        with closing(sqlite3.connect(database, factory=RevokingConnection, timeout=0.1)) as store:
            store.row_factory = sqlite3.Row
            write(store, "existing")
            previous = {p.name: p.read_bytes() for p in destination.iterdir()}
            with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "retry with a new snapshot_id",
            ):
                write(store, "stale")
            assert after_binding == [True]
            assert {p.name: p.read_bytes() for p in destination.iterdir()} == previous
            assert list(Path(destination.parent).glob(".training-staging-*")) == []
            assert not store.in_transaction
            store.execute("BEGIN IMMEDIATE")
            store.rollback()
            with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "already bound to different export inputs",
            ):
                write(store, "stale")
            assert {p.name: p.read_bytes() for p in destination.iterdir()} == previous
            write(store, "fresh")
            assert [r["task_id"] for r in pq.read_table(destination / "sft-000.parquet").to_pylist()] == [retained]


if __name__ == "__main__":
    suite = unittest.TestSuite(unittest.FunctionTestCase(check) for check in (
        test_metadata_only_acknowledgement_does_not_confer_consent,
        test_revocation_after_snapshot_binding_preserves_previous_generation,
    ))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
