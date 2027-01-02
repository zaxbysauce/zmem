"""Transaction and authority checks for prepared batch embeddings."""
from __future__ import annotations

import json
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


class _PreparedOpsCase(unittest.TestCase):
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


class EarlierBatchTests(_PreparedOpsCase):
    """Issue #772 items 62 and 70: an op names an op of an earlier batch."""

    def _as(self, name, batch, **scope):
        principal = self.ops.LegacyPrincipal()
        for key, value in scope.items():
            setattr(principal, key, value)
        return self.ops.apply_ops(
            self.conn, batch, principal=name,
            principal_lookup=lambda _name: principal)["receipts"]

    def _add(self, op_id, content, namespace="project:ops-staged"):
        return {"op_id": op_id, "op": "add",
                "args": {"namespace": namespace, "content": content}}

    def _live(self, memory_id):
        return self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (memory_id,)
        ).fetchone()[0] is None

    def test_update_and_supersede_find_their_op_of_an_earlier_batch(self):
        [one, two] = self._as("p-a", [self._add("one", "Alpha parent note."),
                                      self._add("two", "Omega second thing.")])
        changed = self._as("p-a", [
            {"op_id": "up", "op": "update", "depends_on": "one", "args": {
                "id_or_dep": "one", "content": "Alpha parent, corrected."}},
            {"op_id": "down", "op": "supersede", "args": {
                "id_or_dep": "two", "reason": "it is obsolete"}}])
        self.assertEqual([(r["status"], r.get("error")) for r in changed],
                         [("committed", None)] * 2)
        self.assertEqual(self.preparations[-1], ("Alpha parent, corrected.", False))
        self.assertEqual([self._live(r["canonical_id"]) for r in (one, two)],
                         [False, False])
        self.assertEqual(changed[1]["canonical_id"], two["canonical_id"])
        # The result of an update is a parent too, in a third batch.
        [last] = self._as("p-a", [{"op_id": "end", "op": "invalidate", "args": {
            "id_or_dep": "up", "reason": "wrong"}}])
        self.assertEqual((last["status"], last["canonical_id"]),
                         ("committed", changed[0]["canonical_id"]))

    def test_the_op_of_another_principal_stays_unknown(self):
        [parent] = self._as("p-a", [self._add("theirs", "A private parent.")])
        for name in ("p-b", ""):
            batch = [
                {"op_id": "up", "op": "update", "args": {
                    "id_or_dep": "theirs", "content": "Taken over."}},
                {"op_id": "down", "op": "supersede", "args": {
                    "id_or_dep": "theirs", "reason": "taken over"}},
                {**self._add("dep", "Depends on theirs."), "depends_on": "theirs"}]
            got = self._as(name, batch) if name else self.apply(batch)
            self.assertEqual(
                [(r["status"], r["error"], r["canonical_id"]) for r in got],
                [("rejected", "target_missing", None)] * 2
                + [("blocked", "dependency_not_committed", None)], name)
        self.assertTrue(self._live(parent["canonical_id"]))

    def test_the_namespace_and_capability_checks_see_the_found_memory(self):
        [parent] = self._as("p-a", [
            self._add("moved", "An outside parent.", "project:outside")])
        self.preparations.clear()

        def change(op_id, kind, text):
            return {"op_id": op_id, "op": kind, "args": {
                "id_or_dep": "moved", text: "Not allowed."}}

        got = self._as("p-a", [change("up", "update", "content"),
                               change("down", "supersede", "reason")],
                       scoped=True, namespaces=frozenset({"project:inside"}))
        self.assertEqual([r.get("error") for r in got],
                         ["namespace_not_allowed"] * 2)
        got = self._as("p-a", [change("up", "update", "content")],
                       capabilities=frozenset({"write"}))
        self.assertEqual(got[0].get("error"), "capability_denied")
        self.assertEqual(self.preparations, [])
        self.assertTrue(self._live(parent["canonical_id"]))

    def test_a_memory_id_keeps_its_meaning(self):
        [memory] = self._as("p-a", [self._add("seed", "The memory itself.")])
        # A client can choose the ID of a memory as the ID of its op.
        [other] = self._as("p-a", [
            self._add(memory["canonical_id"], "Unrelated second subject.")])
        [done] = self._as("p-a", [{"op_id": "end", "op": "supersede", "args": {
            "id_or_dep": memory["canonical_id"], "reason": "obsolete"}}])
        self.assertEqual(done["canonical_id"], memory["canonical_id"])
        self.assertTrue(self._live(other["canonical_id"]))

    def test_a_refused_op_is_not_a_parent(self):
        [keeper] = self._as("p-a", [self._add("keep", "A plain fact.")])
        refused = self._add("no", "A plain fact.")
        refused["args"]["expiry_class"] = "setting"
        [refusal] = self._as("p-a", [refused])
        # The ledger has this refusal, with the ID of the memory.
        self.assertEqual((refusal["status"], refusal["canonical_id"]),
                         ("rejected", keeper["canonical_id"]), refusal)
        got = self._as("p-a", [
            {"op_id": "down", "op": "supersede", "args": {
                "id_or_dep": "no", "reason": "obsolete"}},
            {**self._add("dep", "Needs the refused one."), "depends_on": "no"}])
        self.assertEqual([r.get("error") for r in got],
                         ["target_missing", "dependency_not_committed"])
        self.assertTrue(self._live(keeper["canonical_id"]))

    def test_an_id_that_sqlite_cannot_store_does_not_stop_the_batch(self):
        got = self._as("p-a", [
            {**self._add("dep", "Needs a bad ID."), "depends_on": "x\ud800"},
            {"op_id": "down", "op": "supersede", "args": {
                "id_or_dep": "x\ud800", "reason": "obsolete"}},
            self._add("good", "A good note.")])
        self.assertEqual([(r["status"], r.get("error")) for r in got], [
            ("blocked", "dependency_not_committed"), ("rejected", "bad_op"),
            ("committed", None)])

    def test_a_replay_retries_the_retirement_for_the_found_memory(self):
        from storelib import procedures
        [parent] = self._as("p-a", [self._add("one", "Alpha parent note.")])
        change = [{"op_id": "up", "op": "update", "args": {
            "id_or_dep": "one", "content": "Alpha parent, corrected."}}]
        [first] = self._as("p-a", change)
        self.assertEqual(first["status"], "committed", first)
        with patch.object(procedures, "reconcile_for_memory",
                          return_value={"failed": []}) as reconcile:
            [again] = self._as("p-a", change)
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual({call.args[1] for call in reconcile.call_args_list},
                         {parent["canonical_id"], first["canonical_id"]})


class OpsPreparedStagingTests(_PreparedOpsCase):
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


class QueueAgainstTheEngineTests(_PreparedOpsCase):
    """Issue #772 items 87, 88 and 89, with the real engine as the hub."""

    def setUp(self):
        super().setUp()
        self.waits = set()  # texts whose vector cannot be prepared now
        self.calls = []
        prepare = self.write.prepare_embedding.side_effect

        def prepare_or_wait(conn, content, **kwargs):
            if content in self.waits:
                raise self.preparation_unavailable("temporary")
            return prepare(conn, content, **kwargs)

        self.write.prepare_embedding.side_effect = prepare_or_wait

    def _queue(self, content, depends_on=None):
        return opqueue.enqueue("local", "add", {
            "namespace": "project:ops-staged", "content": content},
            depends_on=depends_on)["op_id"]

    def _flush(self, after_answer=lambda: None, requests=99, principal=""):
        """Flush to the engine, which stops to answer after some requests."""
        test, sent = self, []

        class Hub:
            def apply_ops(self, batch, **_kwargs):
                if len(sent) == requests:
                    return {"ok": False, "reason": "hub-unreachable"}
                sent.append([op["op_id"] for op in batch])
                answer = {"ok": True, "receipts": test.ops.apply_ops(
                    test.conn, batch, principal=principal,
                    principal_lookup=lambda _name: test.principal,
                    default_principal=test.principal)["receipts"]}
                after_answer()
                return answer

        return sent, opqueue.flush("local", Hub())

    def _outcomes(self):
        return {e["op_id"]: (e["status"], e.get("receipt", {}).get("error"))
                for e in opqueue._read_entries(opqueue.queue_path("local"))}

    def _stored(self):
        return sorted(row[0] for row in self.conn.execute(
            "SELECT content FROM memory"))

    def _age_out(self, op_id):
        """Make one entry old, and let the next enqueue remove it."""
        path = opqueue.queue_path("local")
        rows = opqueue._read_entries(path)
        for row in rows:
            if row["op_id"] == op_id:
                row["enqueued_at"] -= 8 * 86400
        opqueue._write_entries(path, rows)

    def test_a_child_goes_out_when_its_parent_left_the_queue_file(self):
        """Item 87."""
        parent = self._queue("Parent note about amber.")
        child = self._queue("Child note about cobalt.", parent)
        self.waits = {"Child note about cobalt."}
        self._flush()
        self.assertEqual(self._outcomes(), {
            parent: ("committed", None),
            child: ("pending", "vector_preparation_retry")})
        self.waits.clear()
        self._age_out(parent)
        other = self._queue("Another note about walnut.")
        self.assertEqual(list(self._outcomes()), [child, other])
        sent, result = self._flush()
        self.assertEqual((sent, result["ok"]), ([[child, other]], True))
        self.assertEqual(self._outcomes(), dict.fromkeys(
            (child, other), ("committed", None)))
        self.assertEqual(len(self._stored()), 3)

    def test_a_child_of_a_lost_parent_does_not_stop_the_queue(self):
        """Item 87: the hub does not know the parent, so the child is final."""
        parent = self._queue("Parent note about amber.")
        child = self._queue("Child note about cobalt.", parent)
        self.waits = {"Parent note about amber."}
        self._flush()
        self._age_out(parent)
        other = self._queue("Another note about walnut.")
        sent, result = self._flush()
        self.assertEqual((sent, result["ok"]), ([[child, other]], True))
        self.assertEqual(self._outcomes(), {
            child: ("blocked", "dependency_not_committed"),
            other: ("committed", None)})
        self.assertEqual(self._stored(), ["Another note about walnut."])

    def test_an_older_answer_does_not_end_a_child(self):
        """Item 88: two flushes at once. The first one gets its answer while the
        parent waits for a vector. The second one commits the parent and then
        loses the hub. Only after that the first one writes its answer down."""
        texts = ["Parent note about amber.", "Child note about cobalt.",
                 "Last note about walnut."]
        parent = self._queue(texts[0])
        child = self._queue(texts[1], parent)
        last = self._queue(texts[2], child)
        self.waits = {texts[0]}

        def second_flush():
            self.waits.clear()
            with patch.object(opqueue, "FLUSH_CHUNK", 1):
                sent, _ = self._flush(requests=1)
            self.assertEqual(sent, [[parent]])
            self.assertEqual(self._outcomes()[parent], ("committed", None))

        sent, _ = self._flush(after_answer=second_flush)
        self.assertEqual(sent, [[parent, child, last]])
        waiting = ("pending", "dependency_not_committed")
        self.assertEqual(self._outcomes(), {
            parent: ("committed", None), child: waiting, last: waiting})
        sent, result = self._flush()
        self.assertEqual(sent, [[parent, child, last]])
        self.assertEqual([r["status"] for r in result["receipts"]],
                         ["duplicate", "committed", "committed"])
        self.assertEqual(self._outcomes(), dict.fromkeys(
            (parent, child, last), ("committed", None)))
        # No write was applied twice.
        self.assertEqual(self._stored(), sorted(texts))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT op_id) FROM applied_ops"
        ).fetchone()[:], (3, 3))
        self.assertEqual(self._flush(), ([], None))

    def test_which_delivered_parent_keeps_a_blocked_child(self):
        """Item 88: one that was pending when the flush read the queue. The
        other flush can also get ``duplicate``."""
        for status, was_pending, kept in (
                ("committed", True, True), ("duplicate", True, True),
                ("rejected", True, False),
                ("committed", False, False), ("duplicate", False, False)):
            case = f"{status} {was_pending}"
            parent = self._queue(f"Parent note, {case}.")
            child = self._queue(f"Child note, {case}.", parent)
            opqueue.mark_receipts("local", [{"op_id": parent, "status": status}])
            opqueue.mark_receipts("local", [{
                "op_id": child, "status": "blocked",
                "error": "dependency_not_committed"}],
                pending_before={parent, child} if was_pending else {child})
            self.assertEqual(self._outcomes()[parent][0], status)
            self.assertEqual(self._outcomes()[child][0],
                             "pending" if kept else "blocked", case)

    def _three_flushes(self):
        """The first flush gets its answer and is slow to write it down. The
        second one commits the parent and loses the hub. The third one sends
        the child, which waits for a vector, and then the last op. The first
        answer is written down before the third flush marks the last op."""
        texts = ["Parent note about amber.", "Child note about cobalt.",
                 "Last note about walnut."]
        parent = self._queue(texts[0])
        child = self._queue(texts[1], parent)
        last = self._queue(texts[2], child)
        ids = [parent, child, last]
        self.waits = {texts[0]}
        older = self.apply(opqueue._sent_ops(opqueue.pending("local"), None))
        self.assertEqual([r["status"] for r in older],
                         ["rejected", "blocked", "blocked"])
        self.waits = {texts[1]}
        answers = []

        def late():
            answers.append(self._outcomes()[child])
            if len(answers) == 2:
                opqueue.mark_receipts("local", older, pending_before=set(ids))

        with patch.object(opqueue, "FLUSH_CHUNK", 1):
            self.assertEqual(self._flush(requests=1)[0], [[parent]])
            self.assertEqual(self._flush(after_answer=late)[0],
                             [[child], [last]])
        self.assertEqual(answers, [
            ("pending", None), ("pending", "vector_preparation_retry")])
        waiting = ("pending", "dependency_not_committed")
        self.assertEqual(self._outcomes(), {
            parent: ("committed", None), child: waiting, last: waiting})
        self.waits = set()
        return texts, ids

    def test_a_child_waits_while_its_parent_stays_in_the_queue(self):
        """Item 88, with three flushes."""
        texts, ids = self._three_flushes()
        self.assertEqual(self._flush()[0], [ids])
        self.assertEqual(self._outcomes(),
                         dict.fromkeys(ids, ("committed", None)))
        self.assertEqual(self._stored(), sorted(texts))
        self.assertEqual(self._flush(), ([], None))

    def test_a_child_ends_with_the_parent_it_waited_for(self):
        """Item 88: no endless loop when the store forgot the first op."""
        _texts, [parent, child, last] = self._three_flushes()
        self._age_out(parent)
        self._queue("Another note about velvet.")
        self.conn.execute("DELETE FROM applied_ops")
        self.conn.commit()
        self._flush()
        blocked = ("blocked", "dependency_not_committed")
        self.assertEqual([self._outcomes()[op_id] for op_id in (child, last)],
                         [blocked, blocked])
        self.assertEqual(self._flush(), ([], None))

    def test_ops_that_wait_for_each_other_end(self):
        """Item 88: a damaged queue file must not stop the queue."""
        first = self._queue("First note about amber.")
        second = self._queue("Second note about cobalt.", first)
        path = opqueue.queue_path("local")
        rows = opqueue._read_entries(path)
        rows[0]["depends_on"] = second
        opqueue._write_entries(path, rows)
        with patch.object(opqueue, "FLUSH_CHUNK", 1):
            self.assertEqual(self._flush()[0], [[first], [second]])
        self.assertEqual(self._outcomes(), dict.fromkeys(
            (first, second), ("blocked", "dependency_not_committed")))
        self.assertEqual(self._flush(), ([], None))

    def test_a_chain_ends_in_separate_requests(self):
        """Item 88: the parent went to another principal."""
        parent = self._queue("Parent note about amber.")
        self._flush(principal="p-a")
        child = self._queue("Child note about cobalt.", parent)
        last = self._queue("Last note about walnut.", child)
        with patch.object(opqueue, "FLUSH_CHUNK", 1):
            self.assertEqual(self._flush(principal="p-b")[0], [[child], [last]])
        self.assertEqual([self._outcomes()[op_id][0] for op_id in (child, last)],
                         ["blocked", "blocked"])
        self.assertEqual(self._flush(principal="p-b"), ([], None))

    def test_a_parent_is_not_sent_again_as_another_principal(self):
        """Item 88: the ledger of the second principal has no parent."""
        parent = self._queue("Parent note about amber.")
        self._flush(principal="p-a")
        child = self._queue("Child note about cobalt.", parent)
        last = self._queue("Last note about walnut.", child)
        sent, result = self._flush(principal="p-b")
        self.assertEqual((sent, result["ok"]), ([[child, last]], True))
        blocked = ("blocked", "dependency_not_committed")
        self.assertEqual(self._outcomes(), {
            parent: ("committed", None), child: blocked, last: blocked})
        self.assertEqual(self._flush(principal="p-b"), ([], None))
        self.assertEqual(self._stored(), ["Parent note about amber."])
        self.assertEqual([tuple(row) for row in self.conn.execute(
            "SELECT op_id, principal FROM applied_ops")], [(parent, "p-a")])

    def test_two_flushes_of_the_same_rows_apply_them_once(self):
        """Item 88: the second flush runs before the first one marks its rows."""
        texts = ["Parent note about amber.", "Child note about cobalt."]
        parent = self._queue(texts[0])
        child = self._queue(texts[1], parent)
        seen = []
        self._flush(after_answer=lambda: seen.append(self._flush()))
        [(sent, result)] = seen
        self.assertEqual(sent, [[parent, child]])
        self.assertEqual([r["status"] for r in result["receipts"]],
                         ["duplicate", "duplicate"])
        self.assertEqual({status for status, _ in self._outcomes().values()},
                         {"duplicate"})
        self.assertEqual(self._stored(), sorted(texts))

    def test_an_empty_dependency_is_refused(self):
        """Item 89: another client can send one."""
        def op(op_id, text, **fields):
            return self.ops.parse_ops_line(json.dumps({
                "op_id": op_id, "op": "add", "args": {
                    "namespace": "project:ops-staged", "content": text}, **fields}))

        old = op("old", "An earlier note about granite.")
        self.assertEqual(self.apply([old])[0]["status"], "committed")
        self.preparations.clear()
        got = self.apply([
            op("empty", "A note about amber.", depends_on=""),
            op("child", "A note about cobalt.", depends_on="empty"),
            # An op that was applied before stays applied.
            {**old, "depends_on": ""},
            op("null", "A note about velvet.", depends_on=None),
            op("good", "A note about walnut.")])
        self.assertEqual([(r["status"], r.get("error")) for r in got], [
            ("rejected", "invalid_operation"),
            ("blocked", "dependency_not_committed"),
            ("duplicate", None), ("committed", None), ("committed", None)])
        # No vector is prepared for the refused op.
        self.assertEqual([text for text, _worker in self.preparations], [
            "A note about cobalt.", "A note about velvet.",
            "A note about walnut."])
        self.assertEqual(self._stored(), [
            "A note about velvet.", "A note about walnut.",
            "An earlier note about granite."])


if __name__ == "__main__":
    unittest.main(verbosity=2)
