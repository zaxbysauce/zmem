"""Exercise safe receipt retirement, live replay custody and late delivery."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import closing
import json
import sqlite3
from unittest.mock import patch
from uuid import UUID, uuid4

from _capture_backlog_support import BacklogCase, VectorPreparationUnavailable, write
from storelib import capture_backlog, capture_write


def timed_id(stamp):
    return str(UUID(int=(stamp << 80) | (7 << 76) | (2 << 62) | (uuid4().int & ((1 << 62) - 1))))


class CaptureReceiptRetirement(BacklogCase):
    def _store(self, op_id, text):
        code, out, err = self.add(op_id, text, extra=("--no-dedup",))
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["result"], "stored")
        return json.loads(out)["id"]

    def _receipt_ids(self):
        with closing(sqlite3.connect(self.store)) as target:
            rows = target.execute(
                "SELECT key FROM meta WHERE key >= ? AND key < ?",
                capture_write._RECEIPT_BOUNDS,
            ).fetchall()
        return {key[len(capture_write._RECEIPT_PREFIX):] for (key,) in rows}

    def test_managed_uuid_and_explicit_source_timestamp_must_agree(self):
        stamp = 1796461000000
        op_id = timed_id(stamp)
        with patch.object(capture_write, "_wall_ms", return_value=stamp):
            code, out, err = self.add(
                op_id, "A capture's stable source time is part of its identity.",
                extra=("--capture-source-ts", "2026-12-05T09:00:01.000Z"),
            )
            self.assertEqual((code, out), (2, ""))
            self.assertIn("source timestamp does not match", err)
            self.assertEqual(self.rows(), [])
            self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_reclaimed_capacity_never_reopens_expired_delivery_after_clock_rollback(self):
        initial = 1796461000000
        clock = [initial]
        old = timed_id(initial)
        second = timed_id(initial + 1)
        with patch.object(capture_write, "_wall_ms", side_effect=lambda: clock[0]), \
             patch.object(capture_write, "MAX_RECEIPTS", 2):
            self.enqueue(old, "The first source operation has a bounded retry window.",
                         extra=("--no-dedup",))
            self.assertEqual(self.replay()[0], 0)
            self.assertEqual(self.status()["counts"]["applied"], 1)
            clock[0] += 1
            self._store(second, "Another source operation occupies the second receipt.")
            self.assertEqual(self.status()["receipts"]["count"], 2)

            clock[0] += capture_write.REPLAY_WINDOW_MS + 1
            new = timed_id(clock[0])
            self._store(new, "A new capture reclaims retired receipt capacity.")
            self.assertEqual(self._receipt_ids(), {new})
            clock[0] = initial
            code, out, err = self.add(old, "The first source operation has a bounded retry window.",
                                      extra=("--no-dedup",))
            self.assertEqual(code, 2, (out, err))
            self.assertIn("replay window has closed", err)
            self.assertEqual(out, "")
            self.assertEqual(len(self.rows()), 3)

    def test_retirement_preserves_expired_receipt_for_unacknowledged_replay(self):
        initial = 1796461000000
        wall = [initial]
        lease_clock = [capture_backlog.now() + 1]
        queued = timed_id(initial)
        retireable = timed_id(initial)
        with patch.object(capture_write, "_wall_ms", side_effect=lambda: wall[0]), \
             patch.object(capture_write, "MAX_RECEIPTS", 2):
            self.enqueue(queued, "This capture's target committed before sidecar acknowledgement.",
                         extra=("--no-dedup",))
            with patch.object(capture_backlog, "now", side_effect=lambda: lease_clock[0]), \
                 patch.object(capture_backlog, "acknowledge", side_effect=OSError("lost queue ack")):
                code, _, _ = self.replay()
            self.assertEqual(code, 75)
            self._store(retireable, "This direct receipt can retire when its source ages.")
            wall[0] += capture_write.REPLAY_WINDOW_MS + 1
            new = timed_id(wall[0])
            self._store(new, "This capture needs space in the bounded target receipt index.")
            self.assertEqual(self._receipt_ids(), {queued, new})
            lease_clock[0] += capture_backlog.LEASE_SECONDS + 1
            with patch.object(capture_backlog, "now", side_effect=lambda: lease_clock[0]):
                code, out, err = self.replay()
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out)["applied"], 1)
            self.assertEqual(len(self.rows()), 3)

    def test_applied_body_is_cleared_and_history_does_not_consume_pending_quota(self):
        with patch.object(capture_backlog, "MAX_PENDING", 1), \
             patch.object(capture_backlog, "MAX_APPLIED", 1):
            first = self.enqueue(content="The first capture releases its pending quota.")
            code, out, err = self.replay()
            self.assertEqual(code, 0, (out, err))
            queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
            with closing(sqlite3.connect(queue)) as sidecar:
                payload, size, digest = sidecar.execute(
                    "SELECT payload,payload_bytes,payload_hash FROM captures WHERE op_id=?", (first,),
                ).fetchone()
            self.assertEqual((payload, size, len(digest)), ("", 0, 64))
            second = self.enqueue(content="This second capture can use the pending slot.")
            self.assertEqual(self.status()["counts"]["pending"], 1)
            self.assertEqual(self.replay()[0], 0)
            self.assertEqual([item["op_id"] for item in self.status()["items"]], [second])
            self.assertEqual(self._receipt_ids(), {first, second})

    def test_legacy_pending_operation_reserves_its_target_receipt_slot(self):
        with patch.object(capture_write, "MAX_LEGACY_RECEIPTS", 1):
            first = self.enqueue(content="An accepted legacy capture owns the only receipt slot.")
            code, out, _ = self.add(str(uuid4()), "A healthy capture cannot take a reserved slot.")
            self.assertEqual((code, out), (75, ""))
            with patch.object(write, "prepare_embedding",
                              side_effect=VectorPreparationUnavailable("brief worker outage")):
                code, out, _ = self.add(str(uuid4()), "Another capture cannot claim that slot.")
            self.assertEqual((code, out), (75, ""))
            self.assertEqual(self.status()["counts"]["pending"], 1)
            self.assertEqual(self.replay()[0], 0)
            self.assertEqual(self._receipt_ids(), {first})

    def test_legacy_saturation_does_not_displace_timed_operations(self):
        stamp = 1796461000000
        with patch.object(capture_write, "_wall_ms", return_value=stamp), \
             patch.object(capture_write, "MAX_LEGACY_RECEIPTS", 1):
            self._store(str(uuid4()), "The legacy producer uses its persistent receipt slot.")
            code, out, _ = self.add(str(uuid4()), "Legacy capacity must remain bounded.")
            self.assertEqual((code, out), (75, ""))
            self._store(timed_id(stamp), "The timebound operation has independent receipt capacity.")
            self.assertEqual(self.status()["receipts"]["legacy_count"], 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
