"""AC4: bounded attempts, explicit recovery and interrupted-lease reclaim."""
from unittest.mock import patch
from _capture_backlog_support import BacklogCase, write, VectorPreparationUnavailable


class QuarantineContract(BacklogCase):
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
