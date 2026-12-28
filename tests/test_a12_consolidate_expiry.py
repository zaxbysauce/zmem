"""Public acceptance checks for issue #716 expiry-aware consolidation.

Run in the repository's per-file harness:
    python tests/test_a12_consolidate_expiry.py
"""

from __future__ import annotations

import contextlib
import atexit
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
sys.path.insert(0, str(SCRIPTS))

# Pin the store before importing the isolation guard or any storelib module.
_PIN_TEMP = tempfile.TemporaryDirectory(prefix="zmem-a12-consolidate-expiry-pin-")
atexit.register(_PIN_TEMP.cleanup)
_PIN_DIR = _PIN_TEMP.name
os.environ["ZMEM_STORE"] = str(Path(_PIN_DIR) / "store.sqlite")
os.environ["ZMEM_DATA"] = _PIN_DIR
os.environ["ZMEM_MODELS_DIR"] = str(Path(_PIN_DIR) / "no-models")
os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)


NOW = "2026-09-10T00:00:00Z"
PAST = "2026-09-09T00:00:00Z"
FUTURE_A = "2026-09-11T00:00:00Z"
FUTURE_B = "2026-09-12T00:00:00Z"
NS = "project:a12-consolidate-expiry"


class _PreparedVector:
    """Deterministic prepared vector for the semantic candidate seam test."""

    profile = "minilm"

    def __init__(self):
        self.value = struct.pack("<384f", *([0.25] * 384))

    def vector_for(self, content, conn=None):
        del content, conn
        return self.value


class ConsolidateExpiryAcceptance(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-a12-consolidate-expiry-")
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
        # Every consolidation fixture uses the lexical path; no model/cache is
        # consulted, so the behavior under test is independent of host setup.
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

    def add_state(self, content, *, namespace=NS, inject_until=FUTURE_A,
                  confidence=0.8):
        result = self.write.add_memory(
            self.conn, namespace=namespace, type_="state", content=content,
            signal="test", confidence=confidence, expiry_class="endpoint",
            inject_until=inject_until, now=NOW, skip_dedup=True,
        )
        return str(result)

    def add_fact(self, content, *, namespace=NS, confidence=0.8,
                 skip_dedup=True, **kwargs):
        result = self.write.add_memory(
            self.conn, namespace=namespace, type_="fact", content=content,
            signal="test", confidence=confidence, now=NOW,
            skip_dedup=skip_dedup, **kwargs,
        )
        return result

    def side_row(self, memory_id):
        return self.conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
            (memory_id,),
        ).fetchone()

    def run_consolidate(self, *, dry_run=False):
        # Use one fixed time for both the cadence stamp and each cluster.
        with mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            return self.consolidate_mod.consolidate(
                self.conn, force=True, dry_run=dry_run,
            )

    def assert_live(self, memory_id):
        row = self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (memory_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["superseded_at"])

    def test_expired_row_is_not_merged(self):
        expired = self.add_state("the endpoint reports a stable status token",
                                 inject_until=PAST, confidence=0.9)
        live = self.add_state("the endpoint reports a stable status token",
                              inject_until=FUTURE_A, confidence=0.8)
        before = {expired: dict(self.side_row(expired)), live: dict(self.side_row(live))}

        preview = self.run_consolidate(dry_run=True)
        report = self.run_consolidate()
        self.assertEqual(
            preview["merged"], 0,
            "dry-run must keep an expired row apart from a live state row",
        )
        self.assertEqual(
            report["merged"], 0,
            "consolidation must keep an expired row apart from a live state row",
        )
        self.assert_live(expired)
        self.assert_live(live)
        self.assertEqual(dict(self.side_row(expired)), before[expired])
        self.assertEqual(dict(self.side_row(live)), before[live])

    def test_mixed_expiry(self):
        # Distinct future cutoffs are both live at NOW, so this also proves the
        # rule compares the exact inject_until value rather than only status.
        later_a = self.add_state(
            "service keeps the configured endpoint status", namespace=NS + ":future",
            inject_until=FUTURE_A, confidence=0.9,
        )
        later_b = self.add_state(
            "service keeps the configured endpoint status", namespace=NS + ":future",
            inject_until=FUTURE_B, confidence=0.8,
        )

        # A durable fact must not inherit the state keeper's expiry semantics.
        durable = str(self.add_fact(
            "the durable connection uses a shared status marker",
            namespace=NS + ":durable", confidence=0.9,
        ))
        expiring = self.add_state(
            "the durable connection uses a shared status marker",
            namespace=NS + ":durable", inject_until=FUTURE_A, confidence=0.8,
        )

        # Same future cutoff remains a valid consolidation pair.
        same_a = self.add_state(
            "the endpoint state exposes one current address", namespace=NS + ":same",
            inject_until=FUTURE_A, confidence=0.9,
        )
        same_b = self.add_state(
            "the endpoint state exposes one current address", namespace=NS + ":same",
            inject_until=FUTURE_A, confidence=0.8,
        )

        report = self.run_consolidate()
        self.assertEqual(
            report["merged"], 1,
            "only the same-cutoff state pair may merge",
        )
        for memory_id in (later_a, later_b, durable, expiring):
            self.assert_live(memory_id)
        self.assertIsNone(self.side_row(durable))
        self.assertEqual(self.side_row(expiring)["inject_until"], FUTURE_A)

        self.assert_live(same_a)
        absorbed = self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (same_b,),
        ).fetchone()
        self.assertIsNotNone(absorbed["superseded_at"])
        self.assertIsNotNone(self.side_row(same_a))
        self.assertIsNone(self.side_row(same_b))

    def test_keeper_vector_is_refreshed(self):
        base = "endpoint caches the stable device token for request routing"
        keeper = self.add_state(base, confidence=0.9)
        absorbed = self.add_state(
            base + " during failover", confidence=0.8,
        )
        vector = struct.pack("<384f", *([0.25] * 384))
        self.conn.execute(
            "UPDATE memory SET embedding=?, embedding_model='test-stub', embedded_at=? "
            "WHERE id=?",
            (vector, NOW, keeper),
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
        self.assertIn("during failover", row["content"])
        self.assertIsNone(
            row["embedding"],
            "a keeper whose content grew must not retain its old embedding",
        )
        self.assertEqual(row["embedding_model"], "")
        self.assertIsNone(row["embedded_at"])
        if has_vec:
            self.assertEqual(
                self.conn.execute(
                    "SELECT COUNT(*) FROM memory_vec WHERE memory_id=?", (keeper,),
                ).fetchone()[0],
                0,
                "the old vec0 entry must be removed with the stale keeper vector",
            )
        tombstone = self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (absorbed,),
        ).fetchone()
        self.assertIsNotNone(tombstone["superseded_at"])

    def test_add_does_not_fold_into_an_expiring_row(self):
        content = "the client keeps a durable route status marker"

        # Exact matching through both the legacy and SQLite scoped add paths.
        for suffix, scoped in (("legacy", False), ("scoped", True)):
            namespace = NS + ":add-" + suffix
            with self.subTest(path=suffix + "-exact"):
                state = self.add_state(content, namespace=namespace)
                with contextlib.redirect_stdout(io.StringIO()):
                    result = self.write.add_memory(
                        self.conn, namespace=namespace, type_="fact", content=content,
                        signal="test", now=NOW, _scoped_add=scoped,
                    )
                self.assertFalse(
                    result.deduped,
                    f"durable add must not fold into expiring state via {suffix} exact lane",
                )
                self.assertNotEqual(str(result), state)
                self.assertEqual(self.conn.execute(
                    "SELECT type, content FROM memory WHERE id=?", (str(result),),
                ).fetchone()["type"], "fact")
                self.assert_live(state)
                self.assertIsNotNone(self.side_row(state))
                self.assertIsNone(self.side_row(str(result)))

        # Exercise the semantic route at the existing candidate-ranking seam;
        # the real add resolver and expiry decision still run unmocked.
        namespace = NS + ":add-semantic"
        state = self.add_state(
            "the cache rotates stable trace keys every evening", namespace=namespace,
        )
        candidate = self.conn.execute(
            "SELECT id, content, tags, type FROM memory WHERE id=?", (state,),
        ).fetchone()
        with self.subTest(path="semantic"):
            with mock.patch.object(
                self.write, "_find_semantic_duplicate", return_value=[(candidate, 0.99)],
            ), contextlib.redirect_stdout(io.StringIO()):
                semantic = self.write.add_memory(
                    self.conn, namespace=namespace, type_="fact",
                    content="nightly cache rotation preserves stable trace keys",
                    signal="test", now=NOW, _prepared_embedding=_PreparedVector(),
                )
            self.assertFalse(
                semantic.deduped,
                "durable add must not fold into an expiring state via semantic matching",
            )
            self.assertNotEqual(str(semantic), state)
            self.assert_live(state)
            self.assertIsNotNone(self.side_row(state))

        # Durable candidates keep their existing exact-dedup behavior.
        with self.subTest(path="durable-exact-control"):
            durable = str(self.add_fact(
                "durable rows with equal content still corroborate",
                namespace=NS + ":durable-dedup",
            ))
            with contextlib.redirect_stdout(io.StringIO()):
                same_durable = self.write.add_memory(
                    self.conn, namespace=NS + ":durable-dedup", type_="fact",
                    content="durable rows with equal content still corroborate",
                    signal="test", now=NOW,
                )
            self.assertTrue(same_durable.deduped)
            self.assertEqual(str(same_durable), durable)

        # Existing #173 semantics are directional: a state corroboration can
        # still fold into a same-state keeper and keep the keeper's expiry.
        with self.subTest(path="state-expiry-control"):
            keeper = self.add_state(
                "state corroboration keeps its current expiry", namespace=NS + ":state-control",
                inject_until=FUTURE_A,
            )
            keeper_expiry = dict(self.side_row(keeper))
            with contextlib.redirect_stdout(io.StringIO()):
                state_readd = self.write.add_memory(
                    self.conn, namespace=NS + ":state-control", type_="state",
                    content="state corroboration keeps its current expiry", signal="test",
                    expiry_class="metric", inject_until=FUTURE_B, now=NOW,
                )
            self.assertTrue(state_readd.deduped)
            self.assertEqual(str(state_readd), keeper)
            self.assertEqual(dict(self.side_row(keeper)), keeper_expiry)


if __name__ == "__main__":
    unittest.main(verbosity=2)
