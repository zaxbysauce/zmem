"""Check restore interruption recovery and disclosure on the next live open."""

from contextlib import closing, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


import _store_guard  # noqa: F401  (issue #244 isolation guard)


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import backup, schema  # noqa: E402


def _build_store(conn):
    schema.init_db(conn)
    schema.migrate(conn)


class RestoreStashCrashReportTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.dest = self.root / "store.sqlite"
        self.wal = self.dest.with_name(self.dest.name + "-wal")

    def _copy_store_with_committed_wal(self, wal_path):
        origin = self.root / "origin" / self.dest.name
        with closing(schema.connect_path(origin)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            _build_store(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            conn.execute(
                "INSERT INTO memory(id, namespace, type, content, ingestion_ts) "
                "VALUES ('ordinary', 'user:global', 'fact', 'a garden row', "
                "'2026-11-20T00:00:00Z')"
            )
            conn.commit()
            shutil.copyfile(origin, self.dest)
            shutil.copyfile(origin.with_name(origin.name + "-wal"), wal_path)
        frame_bytes = wal_path.read_bytes()
        self.assertGreater(len(frame_bytes), 32)
        return frame_bytes

    def test_next_open_names_the_orphan_wal_without_changing_it(self):
        stash = self.root / f"{self.dest.name}.restore-stash-12345678"
        stash.mkdir()
        orphan_wal = stash / self.wal.name
        before = self._copy_store_with_committed_wal(orphan_wal)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith("ZMEM_") and key != "CLAUDE_PLUGIN_DATA"}
        env.update(ZMEM_STORE=str(self.dest), ZMEM_DATA=str(self.root),
                   ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="0",
                   ZMEM_CROSS_ENCODER="")
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(SCRIPTS / "store.py"), "stats"],
            env=env, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(stash.name, result.stderr, "next live open missed the orphan stash")
        self.assertIn(self.wal.name, result.stderr)
        self.assertIn("recover", result.stderr.lower())
        self.assertEqual(orphan_wal.read_bytes(), before)

    def test_interrupt_before_swap_restores_the_previous_sidecar(self):
        before = self._copy_store_with_committed_wal(self.wal)
        snapshot = self.root / "snapshot.sqlite"
        with closing(schema.connect_path(snapshot)) as conn:
            _build_store(conn)
        backup_dir = self.root / "backups"
        replace = os.replace

        def interrupt_swap(source, target, *args, **kwargs):
            if Path(target) == self.dest:
                raise KeyboardInterrupt
            return replace(source, target, *args, **kwargs)

        with patch.object(backup, "STORE_PATH", self.dest):
            with patch.object(backup.os, "replace", side_effect=interrupt_swap):
                with redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
                    backup._restore_locked(
                        from_path=str(snapshot), force=True, out_dir=str(backup_dir))
        self.assertTrue(self.wal.is_file(), "interrupted swap must put back the WAL")
        self.assertEqual(self.wal.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
