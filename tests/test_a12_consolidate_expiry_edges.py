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

        class DenyKeeperVectorDelete:
            def __init__(self, conn, keeper_id):
                self.conn = conn
                self.keeper_id = keeper_id
                self.attempts = 0

            def execute(self, sql, *args, **kwargs):
                params = args[0] if args else kwargs.get("parameters", ())
                normalized = " ".join(sql.lower().split())
                if (
                    normalized == "delete from memory_vec where memory_id=?"
                    and tuple(params) == (self.keeper_id,)
                ):
                    self.attempts += 1
                    raise sqlite3.OperationalError("injected keeper vec delete failure")
                return self.conn.execute(sql, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self.conn, name)

        guarded_conn = DenyKeeperVectorDelete(self.conn, keeper)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                report = self.consolidate_mod.consolidate(guarded_conn, force=True)

        self.assertEqual(report["merged"], 0)
        self.assertEqual(guarded_conn.attempts, 1)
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

    def test_vector_keeper_merge_succeeds_without_vec0_connection(self):
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_vec'",
        ).fetchone() is None:
            self.skipTest("sqlite-vec memory_vec is unavailable")

        content = "the service caches a stable endpoint token for request routing"
        keeper = self.add_state(content, confidence=0.9)
        absorbed = self.add_state(content + " during failover", confidence=0.8)
        control = self.add_state("control vector remains available for lookup", confidence=0.99)
        vector = struct.pack("<384f", *([0.25] * 384))
        for memory_id in (keeper, absorbed, control):
            self.conn.execute(
                "UPDATE memory SET embedding=?, embedding_model='test-stub', embedded_at=? "
                "WHERE id=?",
                (vector, NOW, memory_id),
            )
            self.conn.execute(
                "INSERT INTO memory_vec(embedding, memory_id) VALUES (?,?)",
                (vector, memory_id),
            )
        self.conn.commit()

        # A bare interpreter connection can see the existing virtual-table
        # schema but has not loaded sqlite-vec for that connection.
        no_vec_conn = sqlite3.connect(self.root / "store.sqlite")
        no_vec_conn.row_factory = sqlite3.Row
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, "no such module: vec0"):
                no_vec_conn.execute("SELECT memory_id FROM memory_vec LIMIT 1")
            with mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
                report = self.consolidate_mod.consolidate(no_vec_conn, force=True)
        finally:
            no_vec_conn.close()

        self.assertEqual(report["merged"], 1)
        keeper_row = self.conn.execute(
            "SELECT content, embedding, embedding_model, embedded_at "
            "FROM memory WHERE id=?", (keeper,),
        ).fetchone()
        self.assertIn(content, keeper_row["content"])
        self.assertIn("during failover", keeper_row["content"])
        self.assertIsNone(keeper_row["embedding"])
        self.assertEqual(keeper_row["embedding_model"], "")
        self.assertIsNone(keeper_row["embedded_at"])
        self.assert_live(keeper)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT superseded_at FROM memory WHERE id=?", (absorbed,),
            ).fetchone()["superseded_at"],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM memory_vec WHERE memory_id=?", (keeper,),
            ).fetchone()[0],
            1,
            "the module-less connection leaves a stale physical vec row to filter",
        )
        from storelib import recall

        candidates = recall._vec_knn_in_namespace(
            self.conn, vector, namespaces=[NS], k=5, overfetch=None,
        )
        candidate_ids = {memory_id for memory_id, _distance in candidates}
        self.assertNotIn(keeper, candidate_ids)
        self.assertNotIn(absorbed, candidate_ids)
        self.assertIn(control, candidate_ids)

        # The live paired control has the same cutoff and native vector. It
        # can seed a second run but must not absorb the invalidated keeper.
        runtime = mock.Mock()
        runtime.is_available.return_value = True
        with mock.patch.object(self.consolidate_mod, "_embeddings", runtime):
            reconnect_report = self.run_consolidate()
        self.assertEqual(reconnect_report["mode"], "cosine")
        self.assertEqual(reconnect_report["merged"], 0)
        self.assert_live(keeper)
        self.assert_live(control)

    def test_subject_veto_with_no_admitted_neighbors_does_not_park_later_merge(self):
        # The top-ranked contradiction cannot absorb either different-task
        # neighbor. That empty admission must not stop the same-subject pair
        # from being considered when its own row becomes the seed.
        a = self.add_state("always run migrations before deploy", confidence=0.99)
        b = self.add_state("never run migrations before deploy", confidence=0.9)
        c = self.add_state("never run migrations before deploy every time", confidence=0.8)
        self.conn.execute("UPDATE memory SET tags=? WHERE id=?", ("task:issue41", a))
        self.conn.execute("UPDATE memory SET tags=? WHERE id=?", ("task:issue42", b))
        self.conn.execute("UPDATE memory SET tags=? WHERE id=?", ("task:issue42", c))
        self.conn.commit()

        absorb_pairs = []
        original_absorb = self.consolidate_mod._absorb_into_keeper

        def record_absorb(conn, keeper_row, absorbed_row, *, now):
            absorb_pairs.append((keeper_row["id"], absorbed_row["id"]))
            return original_absorb(conn, keeper_row, absorbed_row, now=now)

        with mock.patch.object(
            self.consolidate_mod, "_absorb_into_keeper", side_effect=record_absorb,
        ), mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            report = self.consolidate_mod.consolidate(
                self.conn, force=True, merge_contested=True, threshold=0.5,
            )

        self.assertEqual(absorb_pairs, [(b, c)])
        self.assertEqual(report["merged"], 1)
        self.assert_live(a)
        self.assert_live(b)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT superseded_at FROM memory WHERE id=?", (c,),
            ).fetchone()["superseded_at"],
        )

    def test_failed_commit_does_not_retry_same_cluster_with_lower_ranked_keeper(self):
        content = "the service stores the endpoint token used for request routing"
        higher = self.add_state(content, confidence=0.9)
        lower = self.add_state(content, confidence=0.8)
        content_before = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (higher,),
        ).fetchone()["content"]

        class FailOnceCommit:
            def __init__(self, conn):
                self.conn = conn
                self.commit_attempts = 0
                self.armed = False
                self.failed = False

            def arm_cluster_commit(self):
                self.armed = True

            def _commit(self):
                if self.armed:
                    self.armed = False
                    self.commit_attempts += 1
                if self.commit_attempts == 1 and not self.failed:
                    self.failed = True
                    raise sqlite3.OperationalError("injected one-time COMMIT failure")
                return self.conn.commit()

            def execute(self, sql, *args, **kwargs):
                if sql.strip().upper().startswith("COMMIT"):
                    self._commit()
                    return None
                return self.conn.execute(sql, *args, **kwargs)

            def commit(self):
                return self._commit()

            def __getattr__(self, name):
                return getattr(self.conn, name)

        flaky_conn = FailOnceCommit(self.conn)
        original_absorb = self.consolidate_mod._absorb_into_keeper

        def arm_after_absorb(conn, keeper_row, absorbed_row, *, now):
            result = original_absorb(conn, keeper_row, absorbed_row, now=now)
            flaky_conn.arm_cluster_commit()
            return result

        with mock.patch.object(
            self.consolidate_mod, "_absorb_into_keeper", side_effect=arm_after_absorb,
        ), mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            report = self.consolidate_mod.consolidate(flaky_conn, force=True)

        self.assertEqual(flaky_conn.commit_attempts, 1)
        self.assertEqual(report["merged"], 0)
        self.assertEqual(report["uncontested_restatements"], 0)
        self.assertEqual(report["contested_clusters"], [])
        self.assert_live(higher)
        self.assert_live(lower)
        higher_row = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (higher,),
        ).fetchone()
        self.assertEqual(higher_row["content"], content_before)

        retry = self.run_consolidate()
        self.assertEqual(retry["merged"], 1)
        self.assert_live(higher)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT superseded_at FROM memory WHERE id=?", (lower,),
            ).fetchone()["superseded_at"],
        )

    def test_failed_first_absorb_defers_both_participants(self):
        content = "the archive retains the request key for safe recovery"
        higher = self.add_state(content, confidence=0.9)
        lower = self.add_state(content + " while processing retries", confidence=0.8)
        absorb = self.consolidate_mod._absorb_into_keeper
        attempts = []

        def fail_once(conn, keeper, neighbor, *, now):
            attempts.append((keeper["id"], neighbor["id"]))
            decision = absorb(conn, keeper, neighbor, now=now)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("injected first-absorb failure")
            return decision

        with mock.patch.object(self.consolidate_mod, "_absorb_into_keeper", side_effect=fail_once):
            report = self.run_consolidate()

        self.assertEqual(attempts, [(higher, lower)])
        self.assertEqual(report["merged"], 0)
        self.assertEqual(report["contested_clusters"], [])
        self.assert_live(higher)
        self.assert_live(lower)
        keeper_content = self.conn.execute(
            "SELECT content FROM memory WHERE id=?", (higher,),
        ).fetchone()["content"]
        self.assertEqual(keeper_content, content)

        retry = self.run_consolidate()
        self.assertEqual(retry["merged"], 1)
        self.assert_live(higher)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT superseded_at FROM memory WHERE id=?", (lower,),
            ).fetchone()["superseded_at"],
        )

    def test_sqlite_automatic_rollback_defers_both_participants(self):
        content = "the archive stores the routing token for safe recovery"
        higher = self.add_state(content, confidence=0.9)
        lower = self.add_state(content + " while handling retries", confidence=0.8)
        self.conn.execute("CREATE TEMP TABLE fail_keeper (id TEXT)")
        self.conn.execute("INSERT INTO fail_keeper VALUES (?)", (higher,))
        self.conn.execute(
            "CREATE TEMP TRIGGER abort_keeper_append BEFORE UPDATE OF content ON memory "
            "WHEN OLD.id = (SELECT id FROM fail_keeper) "
            "BEGIN SELECT RAISE(ROLLBACK, 'injected automatic rollback'); END"
        )
        self.conn.commit()

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            report = self.run_consolidate()

        self.assertIn("injected automatic rollback", err.getvalue())
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(report["merged"], 0)
        self.assert_live(higher)
        self.assert_live(lower)

        self.conn.execute("DROP TRIGGER abort_keeper_append")
        self.assertEqual(self.run_consolidate()["merged"], 1)
        self.assert_live(higher)
        self.assertIsNotNone(
            self.conn.execute(
                "SELECT superseded_at FROM memory WHERE id=?", (lower,),
            ).fetchone()["superseded_at"],
        )

    def test_equal_expiry_cutoff_is_not_eligible_at_clock_time(self):
        content = "the archive retains the request key for recovery"
        left = self.add_state(content, cutoff=NOW, confidence=0.9)
        right = self.add_state(content, cutoff=NOW, confidence=0.8)

        report = self.run_consolidate()

        self.assertEqual(report["merged"], 0)
        self.assert_live(left)
        self.assert_live(right)
        self.assertEqual(self.side_row(left)["inject_until"], NOW)
        self.assertEqual(self.side_row(right)["inject_until"], NOW)

    def test_expired_shared_cutoff_preview_and_actual_run_both_refuse_merge(self):
        cutoff = "2026-09-09T23:59:59Z"
        content = "the cache keeps the stable routing key for recovery"
        left = self.add_state(content, cutoff=cutoff, confidence=0.9)
        right = self.add_state(content, cutoff=cutoff, confidence=0.8)

        with mock.patch.object(self.consolidate_mod, "now_iso", return_value=NOW):
            preview = self.consolidate_mod.consolidate(
                self.conn, force=True, dry_run=True,
            )
        actual = self.run_consolidate()

        self.assertEqual(preview["merged"], 0)
        self.assertEqual(actual["merged"], 0)
        self.assert_live(left)
        self.assert_live(right)
        self.assertEqual(self.side_row(left)["inject_until"], cutoff)
        self.assertEqual(self.side_row(right)["inject_until"], cutoff)


if __name__ == "__main__":
    unittest.main(verbosity=2)
