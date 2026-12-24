"""Acceptance checks for durable SQLite writes against expiring duplicates.

Run one selected check with the per-file unittest harness, for example:
    python -X utf8 tests/test_sqlite_durable_expiry_parity.py DurableExpiryParity.test_sqlite_update
"""

from __future__ import annotations

import atexit
import contextlib
import importlib
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

# Pin the store before the isolation guard or storelib modules are imported.
_PIN_TEMP = tempfile.TemporaryDirectory(prefix="zmem-740-sqlite-expiry-pin-")
atexit.register(_PIN_TEMP.cleanup)
_PIN_DIR = _PIN_TEMP.name
os.environ["ZMEM_STORE"] = str(Path(_PIN_DIR) / "store.sqlite")
os.environ["ZMEM_DATA"] = _PIN_DIR
os.environ["ZMEM_MODELS_DIR"] = str(Path(_PIN_DIR) / "no-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)


NOW = "2026-09-10T00:00:00Z"
CUTOFF = "2026-09-11T00:00:00Z"
AFTER_CUTOFF = "2026-09-12T00:00:00Z"
NAMESPACE = "project:durable-expiry-parity"
MATCHING_CONTENT = "the archive keeps a durable index record every monday"


class DurableExpiryParity(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-740-sqlite-expiry-")
        self.root = Path(self.tmp.name)
        os.environ.update({
            "ZMEM_STORE": str(self.root / "store.sqlite"),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODELS_DIR": str(self.root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        for key in ("ZMEM_EMBED_PROFILE", "ZMEM_EMBEDDING_WORKER"):
            os.environ.pop(key, None)

        from storelib import schema, sync, write

        self.schema = schema
        self.sync = sync
        self.write = write
        importlib.reload(self.schema)
        self.conn = sqlite3.connect(self.root / "store.sqlite")
        self.conn.row_factory = sqlite3.Row
        self.schema.init_db(self.conn)
        self.schema.migrate(self.conn)

        self.old_embeddings = self.write._embeddings
        self.write._embeddings = None

    def tearDown(self):
        self.write._embeddings = self.old_embeddings
        self.conn.close()
        importlib.reload(self.schema)
        self.tmp.cleanup()
        os.environ.clear()
        os.environ.update(self.old_env)

    def add_memory(self, content, *, cutoff=None, conn=None):
        result = self.write.add_memory(
            conn or self.conn,
            namespace=NAMESPACE,
            type_="state" if cutoff else "fact",
            content=content,
            signal="test",
            confidence=0.8,
            expiry_class="endpoint" if cutoff else None,
            inject_until=cutoff,
            now=NOW,
            skip_dedup=True,
        )
        return str(result)

    def expiry(self, memory_id):
        row = self.conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
            (memory_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def active_rows(self, content):
        return self.conn.execute(
            "SELECT id, content, superseded_at FROM memory "
            "WHERE namespace=? AND type='fact' AND content=? AND superseded_at IS NULL",
            (NAMESPACE, content),
        ).fetchall()

    def assert_durable_row_is_recall_eligible(self, content):
        eligible = self.conn.execute(
            "SELECT m.id FROM memory AS m "
            "LEFT JOIN memory_expiry AS e ON e.memory_id=m.id "
            "WHERE m.namespace=? AND m.type='fact' AND m.content=? "
            "AND m.superseded_at IS NULL "
            "AND (e.inject_until IS NULL OR e.inject_until > ?)",
            (NAMESPACE, content, AFTER_CUTOFF),
        ).fetchall()
        self.assertTrue(
            any(row[0] != self.expiring_keeper for row in eligible),
            "durable content is not recall-eligible after the expiring keeper cutoff",
        )

    def test_sqlite_update(self):
        self.expiring_keeper = self.add_memory(MATCHING_CONTENT, cutoff=CUTOFF)
        durable_id = self.add_memory("the archive keeps an earlier durable note")
        original_cutoff = self.expiry(self.expiring_keeper)
        self.assertEqual(original_cutoff["inject_until"], CUTOFF)

        with contextlib.redirect_stdout(io.StringIO()):
            self.write.update_memory(
                self.conn,
                mid=durable_id,
                content=MATCHING_CONTENT,
                namespace=NAMESPACE,
                type_="fact",
                signal="test",
                now=NOW,
            )

        durable_rows = self.active_rows(MATCHING_CONTENT)
        self.assertEqual(len(durable_rows), 1, "durable update folded into the expiring keeper")
        self.assertIsNone(self.expiry(durable_rows[0]["id"]), "durable update copied the keeper expiry")
        self.assertEqual(self.expiry(self.expiring_keeper), original_cutoff)
        self.assert_durable_row_is_recall_eligible(MATCHING_CONTENT)

    def test_sqlite_ingest(self):
        self.expiring_keeper = self.add_memory(MATCHING_CONTENT, cutoff=CUTOFF)
        original_cutoff = self.expiry(self.expiring_keeper)

        source = sqlite3.connect(self.root / "source.sqlite")
        source.row_factory = sqlite3.Row
        self.schema.init_db(source)
        self.schema.migrate(source)
        try:
            imported_id = self.add_memory(MATCHING_CONTENT, conn=source)
            imported_row = dict(source.execute(
                "SELECT * FROM memory WHERE id=?", (imported_id,),
            ).fetchone())
        finally:
            source.close()

        with contextlib.redirect_stdout(io.StringIO()):
            self.sync._ingest_row(self.conn, imported_row, allow_tombstones=False)

        durable_rows = [
            row for row in self.active_rows(MATCHING_CONTENT)
            if self.expiry(row["id"]) is None
        ]
        self.assertTrue(
            durable_rows,
            "ingest folded into the expiring keeper without creating a durable row",
        )
        self.assertEqual(self.expiry(self.expiring_keeper), original_cutoff)
        self.assert_durable_row_is_recall_eligible(MATCHING_CONTENT)


if __name__ == "__main__":
    unittest.main()
