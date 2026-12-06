"""AC4: bounded attempts, explicit recovery and interrupted-lease reclaim."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import closing
import hashlib
import json
import sqlite3
from unittest.mock import patch
from _capture_backlog_support import BacklogCase, write, VectorPreparationUnavailable


class QuarantineContract(BacklogCase):
    def test_decoded_noncanonical_payload_is_quarantined_immediately(self):
        op_id = self.enqueue()
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        from storelib import capture_write

        with closing(sqlite3.connect(queue)) as conn, conn:
            row = conn.execute("SELECT payload FROM captures WHERE op_id=?", (op_id,)).fetchone()
            payload = json.loads(row[0])
            payload["confidence"] = float("nan")
            raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            conn.execute("UPDATE captures SET payload=?, payload_hash=? WHERE op_id=?",
                         (raw, digest, op_id))
        with patch.object(capture_write, "apply") as apply:
            code, out, err = self.replay()
        apply.assert_not_called()
        self.assertEqual(code, 0, (out, err))
        result = json.loads(out)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["deferred"], 0)
        self.assertEqual(self.rows(), [])

    def test_preparation_policy_refusal_is_terminal(self):
        op_id = self.enqueue()
        refusal = write.CapturePolicyRefusal(
            write.REASON_UNREDACTABLE_SECRET, "capture refused by current policy",
        )
        with patch.object(write, "prepare_add_embedding", side_effect=refusal) as prepare:
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        prepare.assert_called_once()
        result = json.loads(out)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["deferred"], 0)
        item = self.status()["items"][0]
        self.assertEqual(item["op_id"], op_id)
        self.assertEqual(item["attempts"], 1)
        self.assertEqual(item["error_code"], "terminal")
        self.assertEqual(self.rows(), [])

    def test_attempt_limit_quarantines_then_explicit_retry_recovers(self):
        from storelib import capture_backlog
        op = self.enqueue()
        with patch.object(capture_backlog, "MAX_ATTEMPTS", 2), \
             patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
            self.replay()
            self.replay()
            self.replay()
        status = self.status()
        self.assertEqual(status["counts"]["quarantined"], 1)
        item = next(item for item in status["items"] if item["op_id"] == op)
        self.assertEqual(item["state"], "quarantined")
        self.assertEqual(item["attempts"], 2)
        self.assertEqual(item["error_code"], "attempt_limit")
        self.assertEqual(self.rows(), [])
        code, out, err = self.add(op)
        self.assertEqual(code, 2, (out, err))
        self.assertEqual(json.loads(out), {
            "ok": False, "result": "quarantined", "op_id": op,
            "reason": "capture_backlog_quarantined",
        })
        self.assertEqual(self.status()["counts"]["pending"], 0)
        code, out, err = self.run_cli("capture-backlog", "retry", "--op-id", op, "--json")
        self.assertEqual(code, 0, (out, err))
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.status()["counts"]["quarantined"], 0)

    def test_expired_lease_after_interrupted_attempt_is_reclaimed(self):
        from storelib import capture_backlog
        op = self.enqueue()
        clock = [2000000000.0]
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]), \
             patch.object(write, "prepare_embedding", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.replay()
        self.assertEqual(self.rows(), [])
        item = next(item for item in self.status()["items"] if item["op_id"] == op)
        self.assertEqual(item["state"], "leased", "interruption must leave a persisted lease to reclaim")
        self.assertGreaterEqual(item["attempts"], 1)
        clock[0] += capture_backlog.LEASE_SECONDS + 1
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]):
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.status()["counts"]["pending"], 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
