"""Operator remediation for a permanently stranded local capture."""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
from unittest.mock import patch

from _capture_backlog_support import BacklogCase, VectorPreparationUnavailable, write
from storelib import capture_backlog
from storelib.generation import rotate_incarnation_on_staging


class StrandedBacklogContract(BacklogCase):
    def test_discard_only_confirmed_stranded_quarantine_releases_quota(self):
        with patch.object(capture_backlog, "MAX_PENDING", 1):
            op_id = self.enqueue()
            rotate_incarnation_on_staging(self.store)
            command = ("capture-backlog", "discard-stranded", "--op-id", op_id, "--json")
            code, out, err = self.run_cli(*command)
            self.assertEqual(code, 2, (out, err))
            self.assertEqual(self.status()["counts"]["pending"], 1)
            code, out, err = self.run_cli(*command, "--confirm")
            self.assertEqual(code, 2, (out, err))
            self.assertEqual(self.status()["counts"]["pending"], 1)
            code, out, err = self.replay()
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out)["quarantined"], 1)
            with patch.object(capture_backlog, "MAX_DISCARDED", 0):
                code, out, err = self.run_cli(*command, "--confirm")
            self.assertEqual(code, 75, (out, err))
            self.assertEqual(self.status()["counts"]["quarantined"], 1)
            code, out, err = self.run_cli(*command, "--confirm")
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out), {"ok": True, "op_id": op_id})
            status = self.status()
            self.assertEqual(status["counts"]["discarded"], 1)
            self.assertEqual(status["items"][0]["op_id"], op_id)
            code, out, err = self.add(op_id)
            self.assertEqual(code, 2, (out, err))
            self.assertEqual(self.rows(), [])
            replacement = self.enqueue()
            self.assertEqual(self.status()["items"][0]["op_id"], replacement)

    def test_cannot_discard_current_target_quarantine(self):
        op_id = self.enqueue()
        with patch.object(capture_backlog, "MAX_ATTEMPTS", 1), patch.object(
            write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy"),
        ):
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["quarantined"], 1)
        code, out, err = self.run_cli(
            "capture-backlog", "discard-stranded", "--op-id", op_id, "--confirm",
        )
        self.assertEqual(code, 2, (out, err))
        self.assertEqual(self.status()["counts"]["quarantined"], 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
