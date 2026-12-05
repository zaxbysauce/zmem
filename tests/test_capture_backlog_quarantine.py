"""AC4: bounded attempts, explicit recovery and interrupted-lease reclaim."""
from contextlib import closing
import json
import sqlite3
from unittest.mock import patch
from _capture_backlog_support import BacklogCase, write, VectorPreparationUnavailable


class QuarantineContract(BacklogCase):
    def test_decoded_noncanonical_payload_is_quarantined_immediately(self):
        op_id = self.enqueue()
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        with closing(sqlite3.connect(queue)) as conn, conn:
            conn.execute("UPDATE captures SET payload=? WHERE op_id=?",
                         ('{"confidence":NaN}', op_id))
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        result = json.loads(out)
        self.assertEqual(result["quarantined"], 1)
        self.assertEqual(result["deferred"], 0)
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
        self.assertEqual(self.rows(), [])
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
