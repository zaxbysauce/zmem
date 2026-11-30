"""Verify the staged proof refreshes the full FTS index."""

from contextlib import closing
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest


import _store_guard  # noqa: F401  (issue #244 isolation guard)


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import backup, schema  # noqa: E402


def _hits(conn, term):
    return [row[0] for row in conn.execute(
        "SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?", (term,)
    )]


class RestoreAlwaysRebuildIndexTest(unittest.TestCase):
    def test_staged_proof_refreshes_a_middle_row_with_stale_terms(self):
        with TemporaryDirectory() as tmp:
            fresh = Path(tmp) / "fresh.sqlite"
            staged = Path(tmp) / "staged.sqlite"
            with closing(schema.connect_path(fresh)) as conn:
                schema.init_db(conn)
                schema.migrate(conn)
            shutil.copyfile(fresh, staged)
            middle = 151
            with closing(schema.connect_path(staged)) as conn:
                conn.executemany(
                    "INSERT INTO memory(rowid, id, namespace, type, content, ingestion_ts) "
                    "VALUES (?, ?, 'project:restore-test', 'fact', ?, "
                    "'2026-11-20T00:00:00Z')",
                    [(i, f"row-{i}", "ordinary gardenbefore" if i == middle else "ordinary garden")
                     for i in range(1, 301)],
                )
                trigger = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE name='memory_au'"
                ).fetchone()[0]
                conn.execute("DROP TRIGGER memory_au")
                conn.execute("UPDATE memory SET content=? WHERE rowid=?",
                             ("ordinary gardenafter", middle))
                conn.execute(trigger)
                conn.commit()
                self.assertEqual(_hits(conn, "gardenbefore"), [middle])
                self.assertEqual(_hits(conn, "gardenafter"), [])
                self.assertEqual(
                    conn.execute("SELECT count(*) FROM memory_fts_docsize").fetchone()[0], 300)

            backup.prove_required_shape(staged, fresh)

            with closing(schema.connect_path(staged)) as conn:
                self.assertEqual(_hits(conn, "gardenbefore"), [],
                                 "old term remained in the search index")
                self.assertEqual(_hits(conn, "gardenafter"), [middle])


if __name__ == "__main__":
    unittest.main()
