"""Exercise strict and default backup scrubbing through the public CLI."""

from contextlib import closing
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


import _store_guard  # noqa: F401  (issue #244 isolation guard)


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import schema  # noqa: E402


ROW_ID = "615470db22e249eaacd76183178f807b"


class PurgeScrubStrictExitTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.store = self.root / "store.sqlite"
        self.backups = self.root / "backups"
        self.backups.mkdir()
        with closing(schema.connect_path(self.store)) as conn:
            schema.init_db(conn)
            schema.migrate(conn)
            conn.execute(
                "INSERT INTO memory(id, namespace, type, content, ingestion_ts) "
                "VALUES (?, 'user:global', 'fact', 'a garden row', '2026-11-20T00:00:00Z')",
                (ROW_ID,),
            )
            conn.commit()

    def _artifacts(self):
        keys = ("restore-forensic-fixture", "restore-work-fixture")
        for key in keys:
            path = self.backups / key
            path.mkdir()
            (path / "store.copy").write_bytes(b"ordinary recovery fixture")
        return keys

    def _purge(self, *options):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("ZMEM_") and key != "CLAUDE_PLUGIN_DATA"}
        env.update(ZMEM_STORE=str(self.store), ZMEM_DATA=str(self.root),
                   ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="0",
                   ZMEM_CROSS_ENCODER="")
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "store.py"), "purge",
             "--id", ROW_ID, "--scrub-backups", "--out-dir", str(self.backups), *options],
            env=env, capture_output=True, encoding="utf-8", timeout=45,
        )

    def test_strict_refuses_before_mutation_and_preserves_artifacts(self):
        keys = self._artifacts()
        before = self.store.read_bytes()
        result = self._purge("--strict-scrub")
        self.assertEqual(
            result.returncode, 7,
            f"strict scrub must report unsanitized recovery artifacts: {result.stderr}",
        )
        for key in keys:
            self.assertIn(key, result.stderr)
            self.assertTrue((self.backups / key / "store.copy").is_file())
        self.assertEqual(self.store.read_bytes(), before)

    def test_default_warns_and_preserves_artifacts(self):
        keys = self._artifacts()
        result = self._purge()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING", result.stderr)
        for key in keys:
            self.assertIn(key, result.stderr)
            self.assertTrue((self.backups / key / "store.copy").is_file())

    def test_purge_scrubs_receipt_payloads_in_live_store_and_backup(self):
        import json
        import sqlite3
        from storelib import reservation_receipt

        with closing(sqlite3.connect(self.store)) as conn:
            reservation_receipt.ensure_table(conn)
            payload = [
                {"id": ROW_ID, "text": "a garden row"},
                {"id": "retained", "text": "harmless other context"},
                {"id": "copy", "text": "a garden row appeared in another entry"},
            ]
            conn.execute(
                "INSERT INTO reservation_receipt_v1 VALUES (?, ?, ?, ?, ?, 0)",
                ("reservation", "incarnation", "session", json.dumps(payload), 1.0),
            )
            conn.commit()
            with closing(sqlite3.connect(self.backups / "store-receipt.sqlite")) as snapshot:
                conn.backup(snapshot)

        result = self._purge("--strict-scrub")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in (self.store, self.backups / "store-receipt.sqlite"):
            with closing(sqlite3.connect(path)) as conn:
                row = conn.execute(
                    "SELECT entries_json FROM reservation_receipt_v1 WHERE reservation_id='reservation'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row[0]), [{"id": "retained", "text": "harmless other context"}])
            self.assertNotIn(b"a garden row", path.read_bytes())


    def test_strict_without_recovery_artifacts_succeeds(self):
        result = self._purge("--strict-scrub")
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
