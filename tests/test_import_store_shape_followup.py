"""Check both import lanes before they publish a staged store."""

from contextlib import closing, redirect_stderr, redirect_stdout
import importlib.util
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


import _store_guard  # noqa: F401  (issue #244 isolation guard)


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import schema  # noqa: E402


def _wrong_update_trigger(conn):
    conn.execute("DROP TRIGGER memory_au")
    conn.execute(
        "CREATE TRIGGER memory_au AFTER UPDATE ON memory "
        "BEGIN SELECT 1; END"
    )


def _build_store(path, *, mismatched=False):
    with closing(schema.connect_path(path)) as conn:
        schema.init_db(conn)
        schema.migrate(conn)
        if mismatched:
            _wrong_update_trigger(conn)
        conn.commit()


class ImportStoreShapeFollowupTest(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.dest = self.root / "dest" / "store.sqlite"
        _build_store(self.dest)
        self.before = self.dest.read_bytes()
        script = SCRIPTS / "import-store.py"
        spec = importlib.util.spec_from_file_location("import_store_542", script)
        self.importer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.importer)

    def _assert_refusal(self, args):
        stderr = io.StringIO()
        argv = [str(SCRIPTS / "import-store.py"), *args,
                "--dest-dir", str(self.dest.parent), "--force"]
        with patch.object(sys, "argv", argv), redirect_stderr(stderr):
            with redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit, msg="required shape was accepted") as raised:
                    self.importer.main()
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("memory_au", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertEqual(self.dest.read_bytes(), self.before)

    def test_sqlite_refuses_wrong_trigger_before_replace(self):
        source = self.root / "source.sqlite"
        _build_store(source, mismatched=True)
        self._assert_refusal(["--source", str(source)])

    def test_hindsight_refuses_wrong_trigger_before_replace(self):
        feed = ROOT / "tests" / "fixtures" / "hindsight" / "import.jsonl"
        canonical_output = self.dest.parent / "hindsight-import.jsonl"
        canonical_output.write_bytes(b"preceding output\n")
        migrate = self.importer.migrate

        def migrate_stage(conn):
            migrate(conn)
            _wrong_update_trigger(conn)

        with patch.object(self.importer, "migrate", side_effect=migrate_stage):
            self._assert_refusal(["--source", "hindsight", "--input", str(feed)])
        self.assertEqual(canonical_output.read_bytes(), b"preceding output\n")


if __name__ == "__main__":
    unittest.main()
