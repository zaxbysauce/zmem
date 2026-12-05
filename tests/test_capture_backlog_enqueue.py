"""AC1-2: acknowledgement follows durable admission, or is refused."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
import errno
import json
import uuid
from unittest.mock import patch

from _capture_backlog_support import BacklogCase, CONTENT, cli, write, VectorPreparationUnavailable


class EnqueueContract(BacklogCase):
    def test_ack_survives_reopen_and_same_identity_is_immutable(self):
        op = self.enqueue()
        self.assertEqual(self.rows(), [])
        # A second invocation represents a retry after losing the acknowledgement.
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
            code, out, err = self.add(op)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out).get("op_id"), op)
        self.assertEqual(self.status()["counts"]["pending"], 1)
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
            code, out, _ = self.add(op, CONTENT + " changed")
        self.assertNotEqual(code, 0)
        self.assertFalse(out.strip(), "a conflicting identity cannot be acknowledged")
        self.assertEqual(self.status()["counts"]["pending"], 1)
        self.assertEqual(self.rows(), [])

    def test_invalid_or_missing_identity_is_refused_without_transfer(self):
        for op in (None, "not-a-uuid"):
            with self.subTest(op=op), patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
                code, out, _ = self.add(op)
                self.assertNotEqual(code, 0)
                self.assertFalse(out.strip())
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_enqueue_failure_refuses_without_effect_ack_or_session_marker(self):
        from storelib import capture_backlog
        for error in (errno.ENOSPC, errno.EACCES):
            with self.subTest(errno=error), \
                 patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")), \
                 patch.object(capture_backlog, "enqueue", side_effect=OSError(error, "synthetic admission failure")) as admission, \
                 patch.object(cli, "_session_write_marker") as marker:
                code, out, _ = self.add(str(uuid.uuid4()), extra=("--source-ref", "session:synthetic-477"))
            self.assertTrue(admission.called, "exercise admission failure, not embedding failure alone")
            marker.assert_not_called()
            self.assertNotEqual(code, 0)
            self.assertFalse(out.strip())
            self.assertEqual(self.rows(), [])
            self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_explicit_manual_failure_is_not_queued(self):
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")) as prep:
            code, out, _ = self.add(mode="manual")
        self.assertEqual(prep.call_count, 1)
        self.assertEqual(code, 75)
        self.assertFalse(out.strip())
        self.assertEqual(self.status()["counts"]["pending"], 0)


if __name__ == "__main__":
    import unittest
    unittest.main()
