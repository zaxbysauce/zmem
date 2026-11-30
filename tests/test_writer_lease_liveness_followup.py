"""Acceptance checks for #542 live-writer lease liveness."""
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


class WriterLeaseLivenessFollowupTest(unittest.TestCase):
    def test_aged_live_writer_lease_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            lease_dir = Path(tmp)
            old = time.time() - schema.WRITER_LEASE_STALE_SECONDS - 30
            with mock.patch.object(schema, "_writer_dir", return_value=lease_dir):
                lease = schema._acquire_writer_lease("test", open_lease=lease_dir)
                os.utime(lease, (old, old))
                live = schema._cleanup_stale_writer_leases()
            self.assertIn(lease, live, "an aged live writer must retain its lease")
            self.assertTrue(lease.is_file())

    def test_aged_dead_writer_is_reaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            lease_dir = Path(tmp)
            old = time.time() - schema.WRITER_LEASE_STALE_SECONDS - 30
            with mock.patch.object(schema, "_writer_dir", return_value=lease_dir):
                lease = schema._acquire_writer_lease("test", open_lease=lease_dir)
                os.utime(lease, (old, old))
                with mock.patch.object(schema._host, "process_alive", return_value=False):
                    live = schema._cleanup_stale_writer_leases()
            self.assertNotIn(lease, live)
            self.assertFalse(lease.exists())


if __name__ == "__main__":
    unittest.main()
