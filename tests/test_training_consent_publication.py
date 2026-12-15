"""Additional consent checks for publication after durable snapshot binding."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
import unittest
from unittest.mock import patch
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


def test_old_quarantine_cleanup_does_not_hold_sqlite_writer_admission():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        case._seed_capture(capture_id=str(UUID(int=10)))
        database = case._path_root / "writer-admission.sqlite"
        with closing(sqlite3.connect(database)) as disk, disk:
            case.conn.backup(disk)
            disk.execute("PRAGMA journal_mode=WAL")
        destination = case._path_root / "dataset"
        destination.mkdir()
        marker = b"previous-generation"

        def write(store, snapshot_id):
            return exporter.write_training_views(
                store, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
            )

        with closing(sqlite3.connect(database, timeout=2)) as store:
            store.row_factory = sqlite3.Row
            write(store, "previous")
            (destination / "quarantine").mkdir(exist_ok=True)
            (destination / "quarantine" / "prior-generation.marker").write_bytes(marker)

        original_rmtree = shutil.rmtree
        writer_admitted = []

        def witnessed_rmtree(path, *args, **kwargs):
            target = Path(path)
            # The intake implementation cleans the public path directly.
            # After detaching, the marker is in the owned staging tree instead.
            if ((target / "prior-generation.marker").is_file()
                    or (target / "prior-quarantine" / "prior-generation.marker").is_file()):
                with closing(sqlite3.connect(database, timeout=0)) as other:
                    try:
                        other.execute("BEGIN IMMEDIATE")
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower():
                            raise
                        writer_admitted.append(False)
                    else:
                        other.rollback()
                        writer_admitted.append(True)
            return original_rmtree(path, *args, **kwargs)

        with closing(sqlite3.connect(database, timeout=2)) as store:
            store.row_factory = sqlite3.Row
            with patch.object(exporter.shutil, "rmtree", side_effect=witnessed_rmtree):
                write(store, "next")
            assert not store.in_transaction

        assert writer_admitted == [True], "second SQLite writer was not admitted during prior quarantine cleanup"
        assert not (destination / "quarantine" / "prior-generation.marker").exists()
        assert (destination / "manifest.json").exists()
        assert list(case._path_root.glob(".training-staging-*")) == []


def test_quarantine_detach_failure_preserves_previous_generation():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        case._seed_capture(capture_id=str(UUID(int=20)))
        database = case._path_root / "detach-failure.sqlite"
        with closing(sqlite3.connect(database)) as disk, disk:
            case.conn.backup(disk)
            disk.execute("PRAGMA journal_mode=WAL")
        destination = case._path_root / "dataset"

        def write(store, snapshot_id):
            return exporter.write_training_views(
                store, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
            )

        with closing(sqlite3.connect(database, timeout=2)) as store:
            store.row_factory = sqlite3.Row
            write(store, "previous")
        marker_path = destination / "quarantine" / "prior-generation.marker"
        marker_path.parent.mkdir(exist_ok=True)
        marker_path.write_bytes(b"must-survive-detach-failure")
        previous_files = {
            path.relative_to(destination): path.read_bytes()
            for path in destination.rglob("*")
            if path.is_file()
        }
        original_replace = exporter.os.replace

        def fail_prior_detach(source, target):
            if Path(source) == destination / "quarantine" and Path(target).name == "prior-quarantine":
                raise PermissionError("injected quarantine detach failure")
            return original_replace(source, target)

        with closing(sqlite3.connect(database, timeout=2)) as store:
            store.row_factory = sqlite3.Row
            with patch.object(exporter.os, "replace", side_effect=fail_prior_detach):
                with unittest.TestCase().assertRaisesRegex(PermissionError, "injected quarantine detach failure"):
                    write(store, "next")
            assert not store.in_transaction
            with closing(sqlite3.connect(database, timeout=1)) as other:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            assert {
                path.relative_to(destination): path.read_bytes()
                for path in destination.rglob("*")
                if path.is_file()
            } == previous_files
            assert list(case._path_root.glob(".training-staging-*")) == []


def test_permission_denied_detach_can_replace_empty_quarantine():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        case._seed_capture(capture_id=str(UUID(int=21)))
        destination = case._path_root / "dataset"

        def write(snapshot_id):
            return exporter.write_training_views(
                case.conn, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
            )

        write("previous")
        quarantine = destination / "quarantine"
        quarantine.mkdir()
        original_replace = exporter.os.replace
        detach_attempts = []

        def deny_prior_detach(source, target):
            if Path(source) == quarantine:
                detach_attempts.append(Path(source))
                raise PermissionError("injected quarantine detach failure")
            return original_replace(source, target)

        with patch.object(exporter.os, "replace", side_effect=deny_prior_detach):
            write("next")

        assert detach_attempts == [quarantine]
        assert not quarantine.exists()
        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["snapshot_id"] == "next"


def test_retired_quarantine_cleanup_failure_is_reported_and_retried():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        case._seed_capture(capture_id=str(UUID(int=22)))
        destination = case._path_root / "dataset"

        def write(snapshot_id, output=destination):
            return exporter.write_training_views(
                case.conn, out_dir=str(output), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
            )

        write("previous")
        old_quarantine = destination / "quarantine"
        old_quarantine.mkdir()
        (old_quarantine / "prior-generation.marker").write_bytes(b"prior quarantine")
        original_rmtree = shutil.rmtree

        def deny_retired_cleanup(path, *args, **kwargs):
            if (Path(path) / "prior-quarantine").is_dir():
                assert not case.conn.in_transaction
                if not kwargs.get("ignore_errors"):
                    raise PermissionError("injected detached tree cleanup failure")
                return
            return original_rmtree(path, *args, **kwargs)

        with patch.object(exporter.shutil, "rmtree", side_effect=deny_retired_cleanup):
            with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "published.*cleanup is pending"
            ):
                write("published")

        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["snapshot_id"] == "published"
        assert not old_quarantine.exists()
        (pending,) = case._path_root.glob(".training-cleanup-*.pending")
        (retired,) = case._path_root.glob(".training-staging-*")
        assert (retired / "prior-quarantine" / "prior-generation.marker").is_file()

        write("other", case._path_root / "other")
        assert retired.exists() and pending.exists()

        write("published")
        assert not retired.exists() and not pending.exists()
        assert not case.conn.in_transaction


def test_recovery_does_not_remove_an_unrelated_staging_directory():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        case._seed_capture(capture_id=str(UUID(int=23)))
        destination = case._path_root / "dataset"
        unrelated = case._path_root / ".training-staging-other"
        unrelated.mkdir()
        (unrelated / "keep").write_bytes(b"unrelated")
        key = exporter.hashlib.sha256(
            exporter.os.fsencode(exporter.os.path.normcase(str(destination.resolve())))
        ).hexdigest()[:24]
        pending = case._path_root / f".training-cleanup-{key}.pending"
        pending.write_text(unrelated.name, encoding="ascii")

        with unittest.TestCase().assertRaisesRegex(
            exporter.TrainingExportError, "invalid training cleanup target"
        ):
            exporter.write_training_views(
                case.conn, out_dir=str(destination), namespace="project:demo",
                snapshot_id="never-published", reviewer_confirmed=True,
            )
        assert (unrelated / "keep").read_bytes() == b"unrelated"
        assert pending.exists()
        assert not destination.exists()
        assert not case.conn.in_transaction


def test_persistent_retired_cleanup_does_not_block_new_generation():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        capture_id = str(UUID(int=24))
        case._seed_capture(capture_id=capture_id)
        destination = case._path_root / "dataset"

        def write(snapshot_id, quarantine_raw=False):
            return exporter.write_training_views(
                case.conn, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
                quarantine_raw=quarantine_raw,
            )

        write("previous", quarantine_raw=True)
        (destination / "quarantine" / "old-generation.marker").write_bytes(b"old")
        original_rmtree = shutil.rmtree

        def deny_retired_cleanup(path, *args, **kwargs):
            if (Path(path) / "prior-quarantine").is_dir():
                assert not case.conn.in_transaction
                if not kwargs.get("ignore_errors"):
                    raise PermissionError("persistent retired cleanup failure")
                return
            return original_rmtree(path, *args, **kwargs)

        with patch.object(exporter.shutil, "rmtree", side_effect=deny_retired_cleanup):
            with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "published.*cleanup is pending"
            ):
                write("generation-a", quarantine_raw=True)

            (failed_stage,) = case._path_root.glob(".training-staging-*")
            (destination / "quarantine" / "new-generation.marker").write_bytes(b"new")
            revoke_training_capture(case.conn, capture_id, reason="operator withdrawal")
            original_replace = exporter.os.replace

            def deny_reuse_of_failed_stage(source, target):
                if Path(source) == destination / "quarantine" and Path(target).parent == failed_stage:
                    raise PermissionError("recorded staging directory is not writable")
                return original_replace(source, target)

            with patch.object(exporter.os, "replace", side_effect=deny_reuse_of_failed_stage):
                with unittest.TestCase().assertRaisesRegex(
                    exporter.TrainingExportError, "published.*cleanup is pending"
                ):
                    write("generation-b", quarantine_raw=False)
            with unittest.TestCase().assertRaisesRegex(
                exporter.TrainingExportError, "retry without --quarantine-raw"
            ):
                write("unavailable-quarantine", quarantine_raw=True)

        manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["snapshot_id"] == "generation-b"
        assert manifest["row_counts"]["sft"] == 0
        assert not (destination / "quarantine").exists()
        (pending,) = case._path_root.glob(".training-cleanup-*.pending")
        retired = [case._path_root / name for name in pending.read_text(encoding="ascii").splitlines()]
        assert len(retired) == 2 and failed_stage in retired
        assert (failed_stage / "prior-quarantine" / "old-generation.marker").is_file()
        assert any((path / "prior-quarantine" / "new-generation.marker").is_file() for path in retired)

        write("generation-c")
        assert not pending.exists()
        assert all(not path.exists() for path in retired)
        assert not case.conn.in_transaction


def test_failed_live_quarantine_detach_cannot_restore_stale_completion():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        capture_id = str(UUID(int=25))
        case._seed_capture(capture_id=capture_id)
        destination = case._path_root / "dataset"

        def write(snapshot_id, quarantine_raw=False):
            return exporter.write_training_views(
                case.conn, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
                quarantine_raw=quarantine_raw,
            )

        write("previous", quarantine_raw=True)
        quarantine = destination / "quarantine"
        (quarantine / "prior-generation.marker").write_bytes(b"previous quarantine")
        manifest = destination / "manifest.json"
        assert json.loads(manifest.read_text(encoding="utf-8"))["row_counts"]["sft"] == 1
        previous_data = {
            path.relative_to(destination): path.read_bytes()
            for path in destination.rglob("*")
            if path.is_file() and path != manifest
        }
        revoke_training_capture(case.conn, capture_id, reason="operator withdrawal")
        original_replace = exporter.os.replace

        def deny_detach(source, target):
            if Path(source) == quarantine:
                raise PermissionError("public quarantine cannot be detached")
            return original_replace(source, target)

        with patch.object(exporter.os, "replace", side_effect=deny_detach):
            with unittest.TestCase().assertRaisesRegex(
                PermissionError, "public quarantine cannot be detached"
            ):
                write("withdrawn")

        assert not manifest.exists()
        assert {
            path.relative_to(destination): path.read_bytes()
            for path in destination.rglob("*")
            if path.is_file()
        } == previous_data
        assert not case.conn.in_transaction

        write("withdrawn")
        result = json.loads(manifest.read_text(encoding="utf-8"))
        assert result["snapshot_id"] == "withdrawn"
        assert result["row_counts"]["sft"] == 0
        assert not quarantine.exists()


def test_unremovable_empty_cleanup_marker_allows_consent_refresh():
    with _fixture(export_fixtures.TrainingExporterTests) as case:
        capture_id = str(UUID(int=26))
        case._seed_capture(capture_id=capture_id)
        destination = case._path_root / "dataset"

        def write(snapshot_id, quarantine_raw=False):
            return exporter.write_training_views(
                case.conn, out_dir=str(destination), namespace="project:demo",
                snapshot_id=snapshot_id, reviewer_confirmed=True,
                quarantine_raw=quarantine_raw,
            )

        write("previous", quarantine_raw=True)
        original_unlink = Path.unlink
        saved_markers = {}

        def capture_marker_unlink(path, *args, **kwargs):
            if path.name.startswith(".training-cleanup-") and path.suffix == ".pending":
                saved_markers[path] = path.read_bytes()
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=capture_marker_unlink):
            write("retired")
        (marker, record), = saved_markers.items()
        assert not list(case._path_root.glob(".training-staging-*"))
        # Model interruption after the retired tree was removed.
        marker.write_bytes(record)

        def deny_marker_unlink(path, *args, **kwargs):
            if path == marker:
                raise PermissionError("cleanup marker cannot be removed")
            return original_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=deny_marker_unlink):
            revoke_training_capture(case.conn, capture_id, reason="operator withdrawal")
            write("withdrawn")
            assert marker.is_file()
            manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
            assert manifest["snapshot_id"] == "withdrawn"
            assert manifest["row_counts"]["sft"] == 0
            assert not case.conn.in_transaction

        write("withdrawn")
        assert not marker.exists()


if __name__ == "__main__":
    suite = unittest.TestSuite(unittest.FunctionTestCase(check) for check in (
        test_metadata_only_acknowledgement_does_not_confer_consent,
        test_revocation_after_snapshot_binding_preserves_previous_generation,
        test_old_quarantine_cleanup_does_not_hold_sqlite_writer_admission,
        test_quarantine_detach_failure_preserves_previous_generation,
        test_permission_denied_detach_can_replace_empty_quarantine,
        test_retired_quarantine_cleanup_failure_is_reported_and_retried,
        test_recovery_does_not_remove_an_unrelated_staging_directory,
        test_persistent_retired_cleanup_does_not_block_new_generation,
        test_failed_live_quarantine_detach_cannot_restore_stale_completion,
        test_unremovable_empty_cleanup_marker_allows_consent_refresh,
    ))
    raise SystemExit(not unittest.TextTestRunner().run(suite).wasSuccessful())
