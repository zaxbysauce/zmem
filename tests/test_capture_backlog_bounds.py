"""AC5: private, bounded admission and content-free diagnostics."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
import os
import uuid
from unittest.mock import patch
from _capture_backlog_support import BacklogCase, write, VectorPreparationUnavailable


class BoundsContract(BacklogCase):
    def test_capacity_refusal_preserves_existing_pending_operation(self):
        from storelib import capture_backlog
        with patch.object(capture_backlog, "MAX_PENDING", 1):
            first = self.enqueue()
            with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
                code, out, _ = self.add(str(uuid.uuid4()), "A second distinct queued operation.")
            self.assertNotEqual(code, 0)
            self.assertFalse(out.strip())
            status = self.status()
            self.assertEqual(status["counts"]["pending"], 1)
            self.assertEqual([x["op_id"] for x in status["items"]], [first])
            self.assertEqual(self.rows(), [])

    def test_payload_size_refusal_and_content_free_status(self):
        from storelib import capture_backlog
        secret = "synthetic-private-sentinel-477"
        self.enqueue(content=secret)
        code, out, err = self.run_cli("capture-backlog", "status", "--json")
        self.assertEqual(code, 0, (out, err))
        self.assertNotIn(secret, out + err)
        with patch.object(capture_backlog, "MAX_PAYLOAD_BYTES", 32), \
             patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")):
            code, out, err = self.add(str(uuid.uuid4()), "x" * 1000)
        self.assertNotEqual(code, 0)
        self.assertFalse(out.strip())
        self.assertEqual(self.status()["counts"]["pending"], 1)

    def _sidecar(self):
        paths = list(self.root.glob(".capture-backlog-*"))
        self.assertEqual(len(paths), 1)
        self.assertTrue((paths[0] / "queue.sqlite3").is_file())
        return paths[0]

    def test_sidecar_files_are_private_on_posix(self):
        if os.name == "nt":
            self.skipTest("Windows ACL validation requires a platform-specific harness")
        self.enqueue()
        sidecar = self._sidecar()
        self.assertEqual(sidecar.stat().st_mode & 0o077, 0)
        for path in sidecar.iterdir():
            self.assertEqual(path.stat().st_mode & 0o077, 0, str(path))

    def test_automatic_policy_redacts_before_durable_admission(self):
        token = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        self.enqueue(content="Example token: " + token)
        for path in self._sidecar().iterdir():
            if path.is_file() and path.stat().st_size < 10_000_000:
                self.assertNotIn(token.encode(), path.read_bytes(), str(path))
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(len(self.rows()), 1)
        self.assertNotIn(token, self.rows()[0][1])


if __name__ == "__main__":
    import unittest
    unittest.main()
