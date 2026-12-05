"""Transaction and authority checks for prepared batch embeddings."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

# Pin the guard before importing storelib. Standalone runs must never resolve
# the operator's live store, including before the per-test directory exists.
if __name__ == "__main__":
    _direct_store = tempfile.TemporaryDirectory(prefix="zmem-ops-direct-")
    os.environ["ZMEM_STORE"] = str(Path(_direct_store.name) / "store.sqlite")
import _store_guard  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from fleet import opqueue  # noqa: E402
import embed_profiles  # noqa: E402
from schema_meta import normalize_content  # noqa: E402


class OpsPreparedStagingTests(unittest.TestCase):
    def setUp(self):
        # Some neighboring suites reload storelib between tests.
        from storelib import ops, schema
        from storelib.prepared_embedding import PreparedEmbedding, VectorPreparationUnavailable

        self.ops = ops
        self.write = ops.writelib
        self.preparation_unavailable = VectorPreparationUnavailable
        self.temp = tempfile.mkdtemp(prefix="zmem-ops-prepared-")
        self.addCleanup(shutil.rmtree, self.temp, True)
        self.env = patch.dict(os.environ, {
            "ZMEM_EMBED_PROFILE": "fake",
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_DATA": self.temp,
            "ZMEM_STORE": str(Path(self.temp) / "store.sqlite"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.conn = schema.connect_path(Path(self.temp) / "store.sqlite")
        self.addCleanup(self.conn.close)
        schema.init_db(self.conn)
        schema.migrate(self.conn)
        self.preparations = []

        def prepare(conn, content, **kwargs):
            self.assertFalse(conn.in_transaction)
            self.preparations.append((content, kwargs.get("allow_worker", True)))
            return PreparedEmbedding(
                content, normalize_content(content), "fake",
                embed_profiles.fake_embed(content),
            )

        self.patcher = patch.object(self.write, "prepare_embedding", side_effect=prepare)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.principal = ops.LegacyPrincipal()

    def apply(self, batch):
        return self.ops.apply_ops(self.conn, batch, default_principal=self.principal)["receipts"]

    def test_same_batch_update_stages_locally_before_the_outer_transaction(self):
        batch = [
            {"op_id": "add-a", "op": "add", "args": {
                "namespace": "project:ops-staged", "content": "Initial alpha note."}},
            {"op_id": "update-b", "op": "update", "depends_on": "add-a", "args": {
                "id_or_dep": "add-a", "content": "Replacement beta note."}},
        ]
        receipts = self.apply(batch)
        self.assertEqual([row["status"] for row in receipts], ["committed", "committed"])
        self.assertEqual(self.preparations[-1], ("Replacement beta note.", False))
        original = self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (receipts[0]["canonical_id"],)
        ).fetchone()
        self.assertIsNotNone(original[0])
        self.assertNotEqual(receipts[0]["canonical_id"], receipts[1]["canonical_id"])

    def test_concrete_update_never_sends_content_to_the_worker(self):
        first = self.apply([{"op_id": "seed", "op": "add", "args": {
            "namespace": "project:ops-staged", "content": "Original gamma note."}}])
        self.preparations.clear()
        result = self.apply([{"op_id": "change", "op": "update", "args": {
            "id": first[0]["canonical_id"], "content": "Changed delta note."}}])
        self.assertEqual(result[0]["status"], "committed")
        self.assertEqual(self.preparations, [("Changed delta note.", False)])

    def test_dependent_knowledge_link_is_prepared_locally(self):
        digest = "a" * 64
        args = {
            "namespace": "project:ops-staged", "target": "notes",
            "key": "guides/example", "version": 1,
            "locator": "guides/example/" + "-".join([digest[i:i + 16]
                                                       for i in range(0, 64, 16)]) + ".md",
            "fullhash": [digest[i:i + 8] for i in range(0, 64, 8)],
            "summary": "A durable pointer summary.", "date": "2026-11-13T00:00:00Z",
        }
        result = self.apply([
            {"op_id": "first", "op": "add", "args": {
                "namespace": "project:ops-staged", "content": "Independent seed."}},
            {"op_id": "pointer", "op": "knowledge_link",
             "depends_on": "first", "args": args},
        ])
        self.assertEqual([row["status"] for row in result], ["committed", "committed"])
        self.assertFalse(self.preparations[-1][1])

    def test_ordinary_preparation_error_is_isolated_to_its_operation(self):
        original = self.write.prepare_embedding.side_effect

        def prepare(conn, content, **kwargs):
            if content == "Bad input":
                raise TypeError("invalid preparation input")
            return original(conn, content, **kwargs)

        with patch.object(self.write, "prepare_embedding", side_effect=prepare):
            result = self.apply([
                {"op_id": "bad", "op": "add", "args": {
                    "namespace": "project:ops-staged", "content": "Bad input"}},
                {"op_id": "good", "op": "add", "args": {
                    "namespace": "project:ops-staged", "content": "Good input"}},
            ])
        self.assertEqual(result[0]["error"], "store_refused")
        self.assertEqual(result[1]["status"], "committed")

    def test_applied_ops_preflight_database_failure_aborts_batch(self):
        class FailingReplayConnection:
            def __init__(self, conn):
                self.conn = conn
                self.reads = 0

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def execute(self, sql, parameters=()):
                if sql.startswith("SELECT status FROM applied_ops"):
                    self.reads += 1
                    if self.reads == 2:
                        raise sqlite3.OperationalError("replay ledger unavailable")
                return self.conn.execute(sql, parameters)

        conn = FailingReplayConnection(self.conn)
        batch = [
            {"op_id": "first", "op": "add", "args": {
                "namespace": "project:ops-staged", "content": "First note."}},
            {"op_id": "second", "op": "add", "args": {
                "namespace": "project:ops-staged", "content": "Second note."}},
        ]
        with self.assertRaisesRegex(sqlite3.OperationalError, "ledger unavailable"):
            self.ops.apply_ops(conn, batch, default_principal=self.principal)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM applied_ops").fetchone()[0], 0)

    def test_caller_owned_batch_never_runs_real_embedding_or_worker(self):
        from unittest.mock import Mock
        from storelib import prepared_embedding
        import embedding_client

        seeded = self.apply([{"op_id": "seed-caller-tx", "op": "add", "args": {
            "namespace": "project:ops-staged", "content": "Seed the update target."}}])
        target_id = seeded[0]["canonical_id"]
        cases = [
            ("add", {"namespace": "project:ops-staged", "content": "New batch add."}),
            ("capture", {"namespace": "project:ops-staged", "content": "New batch capture."}),
            ("update", {"id": target_id, "content": "Changed batch update."}),
        ]
        backend = Mock()
        worker_request = Mock(side_effect=AssertionError("worker IPC must not run"))
        for index, (kind, args) in enumerate(cases):
            with self.subTest(kind=kind):
                self.conn.execute("BEGIN IMMEDIATE")
                with patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "minilm",
                                             "ZMEM_WRITE_EMBEDDING_WORKER": "0",
                                             "ZMEM_MODEL_AUTODOWNLOAD": "0"}), \
                     patch.object(embed_profiles, "resolve_active_profile", return_value="minilm"), \
                     patch.object(prepared_embedding, "_local_absence", return_value=None), \
                     patch.object(self.write, "_embeddings", backend), \
                     patch.object(self.write, "prepare_embedding") as prepare, \
                     patch.object(embedding_client, "request", worker_request):
                    receipt = self.apply([{"op_id": f"caller-{kind}-{index}",
                                           "op": kind, "args": args}])[0]
                    self.assertEqual(receipt["status"], "rejected", receipt)
                    self.assertEqual(receipt.get("error"), "vector_preparation_retry", receipt)
                    prepare.assert_not_called()
                    backend.embed_text.assert_not_called()
                    worker_request.assert_not_called()
                self.assertTrue(self.conn.in_transaction)
                self.assertEqual(self.conn.execute(
                    "SELECT COUNT(*) FROM memory WHERE content IN (?, ?)",
                    ("New batch add.", "New batch capture."),
                ).fetchone()[0], 0)
                self.assertIsNone(self.conn.execute(
                    "SELECT superseded_at FROM memory WHERE id=?", (target_id,),
                ).fetchone()[0])
                self.conn.rollback()

    def test_pointer_preparation_error_is_retryable_only_for_owned_batch(self):
        from storelib import knowledge
        from types import SimpleNamespace
        digest = "a" * 64
        args = {"namespace": "project:ops-staged", "target": "notes",
                "key": "guide", "version": 1,
                "locator": knowledge._derived_locator("guide", digest),
                "fullhash": [digest[i:i + 8] for i in range(0, 64, 8)],
                "summary": "A guide.", "date": "2026-11-13T00:00:00Z"}
        batch = [{"op_id": "pointer", "op": "knowledge_link", "args": args}]
        hint = SimpleNamespace(version=1, full_sha256=digest)
        with patch.object(knowledge, "get_pointer", side_effect=[hint, None]), \
             patch.object(self.write, "prepare_nested_embedding",
                          side_effect=self.preparation_unavailable("needs staging")):
            self.assertEqual(self.apply(batch)[0]["error"], "vector_preparation_retry")
        self.assertFalse(self.conn.in_transaction)
        self.conn.execute("BEGIN IMMEDIATE")
        with patch.object(self.write, "prepare_nested_embedding",
                          side_effect=self.preparation_unavailable("needs staging")):
            self.assertEqual(self.apply(batch)[0]["error"], "pointer_preparation_required")
        self.assertTrue(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)
        self.conn.rollback()

    def test_replayed_batch_does_not_prepare_vectors(self):
        batch = [{"op_id": "replay", "op": "add", "args": {
            "namespace": "project:ops-staged", "content": "Replay this note."}}]
        self.assertEqual(self.apply(batch)[0]["status"], "committed")
        self.preparations.clear()
        self.assertEqual(self.apply(batch)[0]["status"], "duplicate")
        self.assertEqual(self.preparations, [])

    def test_unauthorized_update_never_prepares_its_content(self):
        first = self.apply([{"op_id": "outside", "op": "add", "args": {
            "namespace": "project:outside", "content": "An outside note."}}])
        self.preparations.clear()
        self.principal.scoped = True
        self.principal.namespaces = frozenset({"project:inside"})
        result = self.apply([{"op_id": "denied", "op": "update", "args": {
            "id": first[0]["canonical_id"], "content": "Unauthorized input."}}])
        self.assertEqual(result[0]["error"], "namespace_not_allowed")
        self.assertEqual(self.preparations, [])

    def test_queue_retries_only_vector_failures_and_their_blocked_descendants(self):
        root = opqueue.enqueue("fleet", "add", {"content": "root"})
        child = opqueue.enqueue("fleet", "update", {"content": "child"},
                                depends_on=root["op_id"])
        grandchild = opqueue.enqueue("fleet", "update", {"content": "grandchild"},
                                     depends_on=child["op_id"])
        failed = opqueue.enqueue("fleet", "add", {"content": "denied"})
        blocked = opqueue.enqueue("fleet", "update", {"content": "blocked"},
                                  depends_on=failed["op_id"])
        # Separate calls model flush chunks. Saved retry receipts must still
        # explain blocked descendants when the ancestor is in a prior chunk.
        opqueue.mark_receipts("fleet", [{"op_id": root["op_id"],
                                         "status": "rejected",
                                         "error": "vector_preparation_retry"},
                                        {"op_id": failed["op_id"],
                                         "status": "rejected", "error": "capability_denied"}])
        opqueue.mark_receipts("fleet", [
            {"op_id": child["op_id"], "status": "blocked", "error": "dependency_not_committed"},
            {"op_id": grandchild["op_id"], "status": "blocked", "error": "dependency_not_committed"},
            {"op_id": blocked["op_id"], "status": "blocked", "error": "dependency_not_committed"},
        ])
        self.assertEqual({row["op_id"] for row in opqueue.pending("fleet")},
                         {root["op_id"], child["op_id"], grandchild["op_id"]})
        opqueue.mark_receipts("fleet", [
            {"op_id": root["op_id"], "status": "committed"},
            {"op_id": child["op_id"], "status": "committed"},
            {"op_id": grandchild["op_id"], "status": "committed"},
        ])
        self.assertEqual(opqueue.pending("fleet"), [])

    def test_flush_replays_committed_parent_for_retryable_child(self):
        from types import SimpleNamespace
        with patch.object(opqueue.uuid, "uuid4", return_value=SimpleNamespace(hex="parent-op")):
            parent = opqueue.enqueue("fleet", "add", {
                "namespace": "project:ops-staged", "content": "Parent note."})
        child = opqueue.enqueue("fleet", "update", {
            "id_or_dep": parent["op_id"], "content": "Child note."},
            depends_on=parent["op_id"])
        calls = []
        conn, principal = self.conn, self.principal
        apply_ops = self.ops.apply_ops

        class LocalHub:
            def apply_ops(self, batch, **kwargs):
                calls.append([row["op_id"] for row in batch])
                return apply_ops(conn, batch, default_principal=principal)

        original = self.write.prepare_embedding.side_effect

        def fail_child(conn, content, **kwargs):
            if content == "Child note.":
                raise self.preparation_unavailable("temporary")
            return original(conn, content, **kwargs)

        with patch.object(self.write, "prepare_embedding", side_effect=fail_child):
            first = opqueue.flush("fleet", LocalHub())
        self.assertEqual([r["status"] for r in first["receipts"]],
                         ["committed", "rejected"])
        self.assertEqual(first["receipts"][1].get("error"), "vector_preparation_retry", first)
        self.assertEqual([r["op_id"] for r in opqueue.pending("fleet")],
                         [child["op_id"]])
        second = opqueue.flush("fleet", LocalHub())
        self.assertEqual(calls[-1], [parent["op_id"], child["op_id"]])
        self.assertEqual([r["status"] for r in second["receipts"]],
                         ["duplicate", "committed"])
        self.assertEqual(opqueue.pending("fleet"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
