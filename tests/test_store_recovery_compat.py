"""Compatibility and operator behavior for store recovery."""

from contextlib import closing, nullcontext, redirect_stderr, redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


import _store_guard  # noqa: F401  (issue #244 isolation guard)


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import pages, purge, schema  # noqa: E402


ROW_ID = "615470db-22e2-49ea-acd7-6183178f807b"


class StoreRecoveryCompatibilityTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = self.root / "store.sqlite"
        self.backups = self.root / "backups"
        self.backups.mkdir()

    def _seed(self, path):
        with closing(schema.connect_path(path)) as conn:
            schema.init_db(conn)
            schema.migrate(conn)
            conn.execute(
                "INSERT INTO memory(id, namespace, type, content, ingestion_ts) "
                "VALUES (?, 'user:global', 'fact', 'a legacy garden', "
                "'2026-11-20T00:00:00Z')",
                (ROW_ID,),
            )
            conn.commit()

    def _cli(self, *args):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("ZMEM_") and key != "CLAUDE_PLUGIN_DATA"}
        env.update(ZMEM_STORE=str(self.store), ZMEM_DATA=str(self.root),
                   ZMEM_MODELS_DIR=str(self.root / "models"),
                   ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_CROSS_ENCODER="")
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "store.py"), *args],
            env=env, capture_output=True, encoding="utf-8", timeout=45,
        )

    def test_v18_fts_only_source_imports_with_and_without_available_vectors(self):
        source = self.root / "legacy.sqlite"
        with patch.object(schema, "_load_vec", side_effect=ImportError):
            self._seed(source)
        with closing(sqlite3.connect(source)) as conn:
            conn.execute("DROP TABLE applied_ops")
            conn.execute("UPDATE meta SET value='18' WHERE key='schema_version'")
            conn.commit()
        before = source.read_bytes()
        with closing(sqlite3.connect(":memory:")) as probe:
            try:
                schema._load_vec(probe)
                probe.execute("SELECT vec_version()").fetchone()
            except (ImportError, sqlite3.Error, RuntimeError):
                host_has_vec = False
            else:
                host_has_vec = True

        spec = importlib.util.spec_from_file_location("legacy_import", SCRIPTS / "import-store.py")
        importer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(importer)
        for name in ("host", "no-vec"):
            with self.subTest(name=name):
                dest = self.root / name
                loader = (patch.object(schema, "_load_vec", side_effect=ImportError)
                          if name == "no-vec" else nullcontext())
                with loader, patch.object(importer, "_load_vec", schema._load_vec):
                    with redirect_stdout(io.StringIO()):
                        summary = importer.run_import(source, dest)
                self.assertTrue(summary["source_unchanged"])
                self.assertEqual(source.read_bytes(), before)
                with closing(sqlite3.connect(dest / "store.sqlite")) as conn:
                    stamp = conn.execute(
                        "SELECT value FROM meta WHERE key='schema_version'"
                    ).fetchone()
                    self.assertEqual(stamp, (str(schema.SUPPORTED_SCHEMA_VERSION),))
                    self.assertEqual(conn.execute("SELECT id FROM memory").fetchone(), (ROW_ID,))
                    self.assertEqual(
                        conn.execute("SELECT name FROM sqlite_master "
                                     "WHERE type='table' AND name='memory_vec'").fetchone(),
                        ("memory_vec",) if name == "host" and host_has_vec else None,
                    )

    def test_unknown_owner_liveness_blocks_page_refresh_and_retains_the_lease(self):
        lease_dir = self.root / ".zmem-writers"
        with patch.object(schema, "_writer_dir", return_value=lease_dir):
            lease = schema._acquire_writer_lease("test", open_lease=self.root)
            os.utime(lease, (1, 1))
            with (patch.object(schema._host, "process_alive", return_value=None),
                  patch.object(schema, "MAINTENANCE_WAIT_SECONDS", 0.0)):
                self.assertEqual(schema._cleanup_stale_writer_leases(), [lease])
                with self.assertRaisesRegex(pages.PageError, "writers did not quiesce"):
                    pages._wait_for_writers(self.root)
        self.assertTrue(lease.is_file())

    def test_strict_scrub_refuses_a_stash_beside_the_live_store(self):
        self._seed(self.store)
        before = self.store.read_bytes()
        stash = self.root / "store.sqlite.restore-stash-test"
        stash.mkdir()
        wal = stash / "store.sqlite-wal"
        wal.write_bytes(b"ordinary recoverable fixture bytes")
        result = self._cli("purge", "--id", ROW_ID, "--scrub-backups",
                           "--out-dir", str(self.backups), "--strict-scrub")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn(stash.name, result.stderr)
        self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(wal.read_bytes(), b"ordinary recoverable fixture bytes")

    def test_restore_reports_rebuild_without_claiming_data_was_stale(self):
        snapshot = self.root / "snapshot.sqlite"
        self._seed(snapshot)
        result = self._cli("restore", "--from", str(snapshot), "--force",
                           "--out-dir", str(self.backups))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rebuilt the staged copy's search index", result.stdout)
        self.assertNotIn("derived data was stale", result.stdout)

    def test_late_strict_refusal_explains_that_the_live_purge_was_applied(self):
        (self.backups / "restore-forensic-late").mkdir()
        stderr = io.StringIO()
        with patch.object(purge, "STORE_PATH", self.store), redirect_stderr(stderr):
            rc = purge._check_restore_artifacts(
                self.backups, strict=True, live_purge_applied=True)
        self.assertEqual(rc, 7)
        self.assertIn("live purge was applied", stderr.getvalue())

    def test_strict_scrub_without_backup_scrubbing_is_a_usage_error(self):
        result = self._cli("purge", "--id", ROW_ID, "--strict-scrub")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--strict-scrub requires --scrub-backups", result.stderr)
        self.assertFalse(self.store.exists())


if __name__ == "__main__":
    unittest.main()
