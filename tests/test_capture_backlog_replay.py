"""AC3: retries reach the current store once, including the commit/ack gap."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
import json
import os
import uuid
from unittest.mock import patch
from _capture_backlog_support import BacklogCase, CONTENT, write, VectorPreparationUnavailable


class ReplayContract(BacklogCase):
    def test_replay_effect_once_and_repeat_is_safe(self):
        op = self.enqueue(extra=("--no-dedup",))
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertTrue(json.loads(out)["ok"])
        first = self.rows()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0][1], CONTENT)
        self.assertTrue(first[0][2], "normal current-model embedding must be recorded")
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(self.rows(), first)
        self.assertEqual(self.status()["counts"]["pending"], 0)
        # A delayed repeat of the original source operation remains idempotent.
        from _capture_backlog_support import write, VectorPreparationUnavailable
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
            code, out, err = self.add(op, extra=("--no-dedup",))
        self.assertEqual(code, 0, (out, err))
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 0)
        self.assertEqual(self.rows(), first)

    def test_effect_commit_then_queue_ack_failure_is_recovered_without_duplicate(self):
        from storelib import capture_backlog
        self.enqueue(extra=("--no-dedup",))
        clock = [2000000000.0]
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]), \
             patch.object(capture_backlog, "acknowledge", side_effect=OSError("lost queue ack")) as ack:
            try:
                self.replay()
            except OSError:
                pass
        self.assertTrue(ack.called, "fault must occur after target commit")
        first = self.rows()
        self.assertEqual(len(first), 1)
        clock[0] += capture_backlog.LEASE_SECONDS + 1
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]):
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(self.rows(), first)
        self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_idle_receipt_recovery_releases_inference_before_reconcile(self):
        from storelib import capture_backlog, procedure_cli
        from storelib.prepared_embedding import _LocalInferenceLease

        code, out, err = self.add(mode="manual")
        self.assertEqual(code, 0, (out, err))
        original_id = self.rows()[0][0]
        self.enqueue()
        clock = [2000000000.0]
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]):
            with patch.object(capture_backlog, "acknowledge", side_effect=OSError("lost ack")):
                code, _, _ = self.replay()
            self.assertEqual(code, 75)
            clock[0] += capture_backlog.LEASE_SECONDS + 1

            reconciled = []

            def observe_reconcile(conn, memory_id):
                with _LocalInferenceLease(timeout=0):
                    reconciled.append(memory_id)

            with patch.object(procedure_cli, "reconcile_after_source_change",
                              side_effect=observe_reconcile):
                code, out, err = self.run_cli("capture-backlog", "replay", "--if-idle", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 1)
        self.assertEqual(reconciled, [original_id])
        self.assertEqual(len(self.rows()), 1)

    def test_replay_prepares_under_current_profile_outside_transaction(self):
        import embed_profiles
        observed = []

        def unavailable_at_original_profile(conn, content, **kwargs):
            self.assertFalse(conn.in_transaction)
            # Model selection changes after CLI preflight but before this
            # attempted preparation, while the provider is unavailable.
            os.environ["ZMEM_EMBED_PROFILE"] = "minilm"
            observed.append(embed_profiles.resolve_active_profile())
            raise VectorPreparationUnavailable("original provider unavailable")

        op = str(uuid.uuid4())
        with patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "fake"}):
            with patch.object(write, "prepare_embedding", side_effect=unavailable_at_original_profile):
                code, out, err = self.add(op)
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out)["result"], "queued")
            self.assertEqual(self.rows(), [])
            os.environ["ZMEM_EMBED_PROFILE"] = "fake"
            original = write.prepare_embedding
            prepared = []

            def observe_current(conn, content, **kwargs):
                self.assertFalse(conn.in_transaction)
                observed.append(embed_profiles.resolve_active_profile())
                result = original(conn, content, **kwargs)
                prepared.append(result)
                return result

            with patch.object(write, "prepare_embedding", side_effect=observe_current):
                code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(observed, ["minilm", "fake"])
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0].profile, "fake")
        self.assertIsNotNone(prepared[0].vector)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], embed_profiles.embedding_model_name("fake"))

    def test_replay_uses_normal_current_store_dedup(self):
        code, out, err = self.add(mode="manual")
        self.assertEqual(code, 0, (out, err))
        original_id = self.rows()[0][0]
        self.enqueue()
        self.assertEqual(self.status()["counts"]["pending"], 1)
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 1)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], original_id)
        self.assertEqual(self.status()["counts"]["pending"], 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
