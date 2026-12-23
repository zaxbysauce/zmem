"""Edge acceptance checks for issue #716 expiry-aware folds.

Run in the repository's per-file harness:
    python tests/test_a12_consolidate_expiry_edges.py
"""

from __future__ import annotations

import atexit
import contextlib
import importlib
import io
import os
from pathlib import Path
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"

# Pin an isolated store before importing the guard or any storelib module.
_PIN_TEMP = tempfile.TemporaryDirectory(prefix="zmem-a12-expiry-edges-pin-")
atexit.register(_PIN_TEMP.cleanup)
_PIN_DIR = _PIN_TEMP.name
os.environ["ZMEM_STORE"] = str(Path(_PIN_DIR) / "store.sqlite")
os.environ["ZMEM_DATA"] = _PIN_DIR
os.environ["ZMEM_MODELS_DIR"] = str(Path(_PIN_DIR) / "no-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)

sys.path.insert(0, str(SCRIPTS))


NOW = "2026-09-10T00:00:00Z"
FUTURE = "2026-09-11T00:00:00Z"
NS = "project:a12-consolidate-expiry-edges"


class _PreparedVector:
    """One deterministic vector for a stubbed semantic candidate window."""

    profile = "minilm"

    def __init__(self):
        self.value = struct.pack("<384f", *([0.25] * 384))

    def vector_for(self, content, conn=None):
        del content, conn
        return self.value


class ExpiryEdgeAcceptance(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-a12-expiry-edges-")
        self.root = Path(self.tmp.name)
        os.environ.update({
            "ZMEM_STORE": str(self.root / "store.sqlite"),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODELS_DIR": str(self.root / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        for key in ("ZMEM_EMBED_PROFILE", "ZMEM_EMBEDDING_WORKER"):
            os.environ.pop(key, None)

        from storelib import schema, write

        self.schema = schema
        self.write = write
        self.consolidate_mod = importlib.import_module("storelib.consolidate")
        importlib.reload(self.schema)
        self.conn = sqlite3.connect(self.root / "store.sqlite")
        self.conn.row_factory = sqlite3.Row
        self.schema.init_db(self.conn)
        self.schema.migrate(self.conn)

        self.old_write_embeddings = self.write._embeddings
        self.old_consolidate_embeddings = self.consolidate_mod._embeddings
        self.write._embeddings = None
        self.consolidate_mod._embeddings = None

    def tearDown(self):
        self.write._embeddings = self.old_write_embeddings
        self.consolidate_mod._embeddings = self.old_consolidate_embeddings
        self.conn.close()
        os.environ.clear()
        os.environ.update(self.old_env)
        importlib.reload(self.schema)
        self.tmp.cleanup()

    def add_state(self, content, *, namespace=NS, cutoff=FUTURE, confidence=0.8):
        result = self.write.add_memory(
            self.conn, namespace=namespace, type_="state", content=content,
            signal="test", confidence=confidence, expiry_class="endpoint",
            inject_until=cutoff, now=NOW, skip_dedup=True,
        )
        return str(result)

    def add_fact(self, content, *, namespace=NS, confidence=0.8):
        result = self.write.add_memory(
            self.conn, namespace=namespace, type_="fact", content=content,
            signal="test", confidence=confidence, now=NOW, skip_dedup=True,
        )
        return str(result)

    def side_row(self, memory_id):
        return self.conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
            (memory_id,),
        ).fetchone()

    def run_consolidate(self):
        with mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            return self.consolidate_mod.consolidate(self.conn, force=True)

    def assert_live(self, memory_id):
        row = self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (memory_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["superseded_at"])

    def test_lock_cutoff_refuses_restatement_without_success_report(self):
        # This is the established #71 G restatement shape with benign content.
        left = self.add_state(
            "refresh the local calendar index every seven days on the primary tower",
            cutoff="2026-09-10T00:00:02Z", confidence=0.9,
        )
        right = self.add_state(
            "Operator preference: do not skip a refresh of the local calendar index "
            "every seven days on the primary tower",
            cutoff="2026-09-10T00:00:02Z", confidence=0.8,
        )

        calls = 0

        def clock():
            nonlocal calls
            calls += 1
            # Consolidation records run start and eligibility before the cutoff;
            # each transaction sees the cutoff after it has crossed.
            return "2026-09-10T00:00:00Z" if calls <= 2 else "2026-09-10T00:00:03Z"

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.consolidate_mod, "now_iso", side_effect=clock):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                report = self.consolidate_mod.consolidate(self.conn, force=True)

        self.assertGreaterEqual(calls, 3, "the fixture must reach lock-time revalidation")
        self.assertEqual(report["merged"], 0)
        self.assertEqual(
            report["uncontested_restatements"], 0,
            "a cutoff-refused restatement must not be reported as successful",
        )
        self.assertEqual(report["contested_clusters"], [])
        self.assertNotIn("merged restatement", out.getvalue().lower())
        self.assert_live(left)
        self.assert_live(right)
        self.assertEqual(self.side_row(left)["inject_until"], "2026-09-10T00:00:02Z")
        self.assertEqual(self.side_row(right)["inject_until"], "2026-09-10T00:00:02Z")

    def test_no_growth_absorb_preserves_keeper_vector(self):
        content = "the archive keeps a stable weekly summary index"
        keeper = self.add_state(content, confidence=0.9)
        absorbed = self.add_state(content, confidence=0.8)
        vector = struct.pack("<384f", *([0.5] * 384))
        embedded_at = "2026-09-08T00:00:00Z"
        self.conn.execute(
            "UPDATE memory SET embedding=?, embedding_model='test-stub', embedded_at=? "
            "WHERE id=?",
            (vector, embedded_at, keeper),
        )
        has_vec = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_vec'",
        ).fetchone() is not None
        if has_vec:
            self.conn.execute(
                "INSERT INTO memory_vec(embedding, memory_id) VALUES (?,?)",
                (vector, keeper),
            )
        self.conn.commit()

        report = self.run_consolidate()
        self.assertEqual(report["merged"], 1)
        row = self.conn.execute(
            "SELECT content, embedding, embedding_model, embedded_at "
            "FROM memory WHERE id=?", (keeper,),
        ).fetchone()
        self.assertEqual(row["content"], content)
        self.assertEqual(bytes(row["embedding"]), vector)
        self.assertEqual(row["embedding_model"], "test-stub")
        self.assertEqual(row["embedded_at"], embedded_at)
        if has_vec:
            self.assertEqual(
                self.conn.execute(
                    "SELECT COUNT(*) FROM memory_vec WHERE memory_id=?", (keeper,),
                ).fetchone()[0],
                1,
                "a metadata-only absorb must preserve the keeper's vec0 entry",
            )
        self.assertIsNone(self.side_row(absorbed))

    def test_vec0_delete_failure_rolls_back_keeper_absorb(self):
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_vec'",
        ).fetchone() is None:
            self.skipTest("sqlite-vec memory_vec is unavailable")

        base = "endpoint caches the stable device token for request routing"
        keeper = self.add_state(base, confidence=0.9)
        absorbed = self.add_state(base + " during failover", confidence=0.8)
        vector = struct.pack("<384f", *([0.25] * 384))
        self.conn.execute(
            "UPDATE memory SET embedding=?, embedding_model='test-stub', embedded_at=? "
            "WHERE id=?",
            (vector, NOW, keeper),
        )
        self.conn.execute(
            "INSERT INTO memory_vec(embedding, memory_id) VALUES (?,?)",
            (vector, keeper),
        )
        self.conn.commit()
        content_before = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (keeper,),
        ).fetchone()["content"]
        keeper_expiry = dict(self.side_row(keeper))
        absorbed_expiry = dict(self.side_row(absorbed))

        def deny_vec_delete(action, arg1, arg2, db_name, trigger_name):
            del arg2, db_name, trigger_name
            if action == sqlite3.SQLITE_DELETE and arg1 == "memory_vec":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        out, err = io.StringIO(), io.StringIO()
        self.conn.set_authorizer(deny_vec_delete)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                report = self.run_consolidate()
        finally:
            self.conn.set_authorizer(None)

        self.assertEqual(report["merged"], 0)
        self.assertIn("rolled back, will retry next run", err.getvalue())
        keeper_row = self.conn.execute(
            "SELECT content, embedding, embedding_model, embedded_at "
            "FROM memory WHERE id=?", (keeper,),
        ).fetchone()
        self.assertEqual(keeper_row["content"], content_before)
        self.assertEqual(bytes(keeper_row["embedding"]), vector)
        self.assertEqual(keeper_row["embedding_model"], "test-stub")
        self.assertEqual(keeper_row["embedded_at"], NOW)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM memory_vec WHERE memory_id=?", (keeper,),
            ).fetchone()[0],
            1,
        )
        self.assert_live(keeper)
        self.assert_live(absorbed)
        self.assertEqual(dict(self.side_row(keeper)), keeper_expiry)
        self.assertEqual(dict(self.side_row(absorbed)), absorbed_expiry)

    def test_durable_runner_up_survives_expiring_semantic_candidate(self):
        namespace = NS + ":runner-up"
        expiring = self.add_state(
            "the archive records a temporary summary index every monday",
            namespace=namespace, confidence=0.9,
        )
        durable = self.add_fact(
            "the archive keeps a durable summary record every monday",
            namespace=namespace, confidence=0.8,
        )
        ranked = [
            (self.conn.execute(
                "SELECT id, content, tags, type FROM memory WHERE id=?", (expiring,),
            ).fetchone(), 0.99),
            (self.conn.execute(
                "SELECT id, content, tags, type FROM memory WHERE id=?", (durable,),
            ).fetchone(), 0.95),
        ]
        before = self.conn.execute(
            "SELECT COUNT(*) FROM memory WHERE namespace=?", (namespace,),
        ).fetchone()[0]

        with mock.patch.object(
            self.write, "_find_semantic_duplicate", return_value=ranked,
        ), contextlib.redirect_stdout(io.StringIO()):
            result = self.write.add_memory(
                self.conn, namespace=namespace, type_="fact",
                content="the archive keeps a summary record on each monday",
                signal="test", now=NOW, _prepared_embedding=_PreparedVector(),
            )

        self.assertTrue(result.deduped)
        self.assertEqual(str(result), durable)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM memory WHERE namespace=?", (namespace,),
        ).fetchone()[0], before)
        self.assert_live(expiring)
        self.assert_live(durable)
        self.assertIsNotNone(self.side_row(expiring))
        self.assertIsNone(self.side_row(durable))


if __name__ == "__main__":
    unittest.main(verbosity=2)
