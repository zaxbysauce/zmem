"""Aged writer leases distinguish the original owner from a recycled PID."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock


import _store_guard  # noqa: F401  (issue #244 isolation guard)


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))
from storelib import schema  # noqa: E402


class WriterLeaseBirthIdentityTest(unittest.TestCase):
    def setUp(self):
        self.lease_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(schema, "_writer_dir", return_value=self.lease_dir))
        self.alive = self.enterContext(mock.patch.object(
            schema._host, "process_alive", return_value=True))
        self.birth = self.enterContext(mock.patch.object(
            schema._host, "process_birth_identity", return_value="original-owner"))
        self.old = time.time() - schema.WRITER_LEASE_STALE_SECONDS - 30

    def _aged_lease(self):
        lease = schema._acquire_writer_lease("update-page", open_lease=self.lease_dir)
        os.utime(lease, (self.old, self.old))
        return lease

    def test_reaps_aged_lease_owned_by_a_previous_process_at_the_same_pid(self):
        lease = self._aged_lease()
        self.birth.return_value = "replacement-owner"

        self.assertEqual(schema._cleanup_stale_writer_leases(), [])
        self.assertFalse(lease.exists())

    def test_retains_aged_lease_when_pid_and_birth_match(self):
        lease = self._aged_lease()

        self.assertEqual(schema._cleanup_stale_writer_leases(), [lease])
        self.assertTrue(lease.is_file())

    def test_cannot_reap_when_liveness_or_birth_cannot_be_verified(self):
        lease = self._aged_lease()
        self.alive.return_value = None
        self.birth.return_value = "replacement-owner"
        self.assertEqual(schema._cleanup_stale_writer_leases(), [lease])

        self.alive.return_value = True
        self.birth.return_value = None
        self.assertEqual(schema._cleanup_stale_writer_leases(), [lease])
        self.assertTrue(lease.is_file())

    def test_legacy_lease_is_compatible_and_does_not_infer_a_birth_identity(self):
        self.birth.return_value = None
        lease = self._aged_lease()
        self.birth.reset_mock()
        self.birth.return_value = "replacement-owner"

        self.assertEqual(schema._cleanup_stale_writer_leases(), [lease])
        self.birth.assert_not_called()
        self.alive.return_value = False
        self.assertEqual(schema._cleanup_stale_writer_leases(), [])
        self.assertFalse(lease.exists())


if __name__ == "__main__":
    unittest.main()
