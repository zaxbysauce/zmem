"""Acceptance checks for automatic capture replay during session cadence."""
import _store_guard  # noqa: F401
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

from _capture_backlog_support import BacklogCase
from storelib.prepared_embedding import _LocalInferenceLease

STORE = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts" / "store.py"


class CadenceReplayContract(BacklogCase):
    def run_cadence(self):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(STORE), "session-cadence"],
            env=os.environ.copy(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=False,
        ).returncode

    def test_cadence_replays_one_and_next_process_replays_remaining(self):
        self.enqueue(content="The first station has its own backup relay.",
                     extra=("--no-dedup",))
        self.enqueue(content="The second platform uses a separate amber beacon.",
                     extra=("--no-dedup",))
        self.assertEqual(self.status()["counts"]["pending"], 2)
        self.assertEqual(self.run_cadence(), 0)
        self.assertEqual(self.status()["counts"]["pending"], 1)
        first = self.rows()
        self.assertEqual(len(first), 1)
        self.assertTrue(first[0][2], "automatic replay must embed the stored effect")
        self.assertEqual(self.run_cadence(), 0)
        self.assertEqual(self.status()["counts"]["pending"], 0)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[1] for row in rows}, {
            "The first station has its own backup relay.",
            "The second platform uses a separate amber beacon.",
        })
        self.assertEqual(self.run_cadence(), 0)
        self.assertEqual(self.rows(), rows, "another process must not duplicate effects")

    def test_empty_cadence_does_not_create_backlog_sidecar(self):
        self.assertEqual(list(self.root.glob(".capture-backlog-*")), [])
        self.assertEqual(self.run_cadence(), 0)
        self.assertEqual(list(self.root.glob(".capture-backlog-*")), [])
        self.assertEqual(self.rows(), [])

    def test_live_inference_lease_defers_without_spending_an_attempt(self):
        op_id = self.enqueue()
        before = next(item for item in self.status()["items"] if item["op_id"] == op_id)
        started = time.monotonic()
        with _LocalInferenceLease(timeout=0):
            self.assertEqual(self.run_cadence(), 0)
        self.assertLess(time.monotonic() - started, 25)
        after = next(item for item in self.status()["items"] if item["op_id"] == op_id)
        self.assertEqual(after["state"], "pending")
        self.assertEqual(after["attempts"], before["attempts"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.run_cadence(), 0)
        self.assertEqual(self.status()["counts"]["pending"], 0)
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
