"""Restore inventory checks preserve purge results and make timing explicit."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


import _store_guard  # noqa: F401  (issue #244 isolation guard)


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import schema  # noqa: E402


ROW_ID = "d19f4773-373b-4bfd-8d3a-fcc1dc9126e2"
INJECT_RESTORE_INVENTORY = """
from pathlib import Path
import runpy
import sys

mode, script, backups, *args = sys.argv[1:]
backup_path = Path(backups)
real_glob = Path.glob
checks = 0

def inventory(path, pattern):
    global checks
    if path == backup_path and pattern == "restore-forensic-*":
        checks += 1
        if mode == "late-found" and checks == 2:
            (path / "restore-forensic-late").mkdir()
        if mode == "advisory-error" or (mode == "late-error" and checks == 2):
            raise PermissionError("fixture inventory inspection denied")
    return real_glob(path, pattern)

Path.glob = inventory
sys.path.insert(0, str(Path(script).parent))
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
"""


class PurgeRestoreInventoryFeedbackTest(unittest.TestCase):
    def _purge(self, mode, *, strict=True):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            store, backups = root / "store.sqlite", root / "backups"
            backups.mkdir()
            with closing(schema.connect_path(store)) as conn:
                schema.init_db(conn)
                schema.migrate(conn)
                conn.execute(
                    "INSERT INTO memory(id, namespace, type, content, ingestion_ts) "
                    "VALUES (?, 'user:global', 'fact', 'throwaway inventory fixture', "
                    "'2026-11-20T00:00:00Z')", (ROW_ID,)
                )
                conn.commit()
            if mode == "early-found":
                (backups / "restore-forensic-early").mkdir()

            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("ZMEM_") and key != "CLAUDE_PLUGIN_DATA"}
            env.update(ZMEM_STORE=str(store), ZMEM_DATA=str(root),
                       ZMEM_MODELS_DIR=str(root / "models"),
                       ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_CROSS_ENCODER="")
            args = ["purge", "--id", ROW_ID, "--scrub-backups",
                    "--out-dir", str(backups), "--json"]
            if strict:
                args.append("--strict-scrub")
            result = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", "-c", INJECT_RESTORE_INVENTORY,
                 mode, str(SCRIPTS / "store.py"), str(backups), *args],
                env=env, capture_output=True, encoding="utf-8", timeout=45,
            )
            with closing(sqlite3.connect(store)) as conn:
                row = conn.execute("SELECT id FROM memory WHERE id=?", (ROW_ID,)).fetchone()
            return result, row is not None

    def test_late_strict_result_preserves_json_and_reports_applied_purge(self):
        for mode, status in (("late-found", 7), ("late-error", 6)):
            with self.subTest(mode=mode):
                result, row_exists = self._purge(mode)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertFalse(row_exists)
                self.assertIn("live purge was applied", result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["purged"], [ROW_ID])
                self.assertTrue(payload["live_purge_applied"])
                self.assertEqual(payload["backup_scrub_exit_code"], status)

    def test_early_strict_refusal_reports_no_live_purge(self):
        result, row_exists = self._purge("early-found")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertTrue(row_exists)
        self.assertIn("live purge was not applied", result.stderr)

    def test_non_strict_inspection_failure_preserves_success(self):
        result, row_exists = self._purge("advisory-error", strict=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(row_exists)
        self.assertIn("WARNING: could not inspect", result.stderr)
        self.assertEqual(json.loads(result.stdout)["purged"], [ROW_ID])


if __name__ == "__main__":
    unittest.main()
