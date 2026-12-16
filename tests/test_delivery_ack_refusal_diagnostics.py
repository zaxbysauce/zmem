"""CLI contract checks for bounded prefetch acknowledgement diagnostics."""
from __future__ import annotations

import contextlib
import importlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import _store_guard  # noqa: F401  (issue #244 isolation guard)


class PrefetchAckDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {
            "ZMEM_STORE": str(scratch / "store.sqlite"),
            "ZMEM_DATA": str(scratch),
            "ZMEM_MODELS_DIR": str(scratch / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }))
        self.enterContext(patch.object(sys, "path", [
            str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"),
            *sys.path,
        ]))
        self.cli = importlib.import_module("storelib.cli")
        self.ledger = importlib.import_module("storelib.delivery_ledger")
        remote = importlib.import_module("storelib.remote_gate")
        self.enterContext(patch.object(remote, "is_remote_mode", return_value=False))
        self.connection = Mock()
        self.open_receipts = self.enterContext(patch.object(
            self.cli, "_connect_delivery_receipts", return_value=self.connection,
        ))
        self.commit = self.enterContext(patch.object(
            self.ledger, "commit_reservation", return_value={"committed": ["fixture-row"]},
        ))
        self.enterContext(patch.object(
            self.cli, "_injection_data_dir", return_value=str(scratch),
        ))

    def invoke(self):
        out, err = io.StringIO(), io.StringIO()
        argv = ["store.py", "prefetch-ack", "--no-auto-rekey",
                "--reservation", "fixture-reservation"]
        with (patch.object(sys, "argv", argv), contextlib.redirect_stdout(out),
              contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as failure):
            self.cli.main()
        return failure.exception.code, out.getvalue(), err.getvalue()

    def test_receipt_open_reports_sqlite_code_without_exception_text(self):
        error = sqlite3.OperationalError("private path /fixture-secret\nforged diagnostic")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        self.open_receipts.side_effect = error
        self.assertEqual(self.invoke(), (
            1, "", "[zmem] prefetch-ack failed: stage=open-receipts kind=sqlite sqlite_code=5\n",
        ))
        self.connection.close.assert_not_called()

    def test_commit_reports_delivery_lock_without_exception_text(self):
        self.commit.side_effect = self.ledger.DeliveryStateLockError("private lock path")
        self.assertEqual(self.invoke(), (
            1, "", "[zmem] prefetch-ack failed: stage=commit-reservation kind=delivery-lock\n",
        ))
        self.connection.close.assert_called_once_with()

    def test_close_reports_filesystem_error_without_exception_text(self):
        self.connection.close.side_effect = PermissionError(13, "/private/file")
        self.assertEqual(self.invoke(), (
            1, "", "[zmem] prefetch-ack failed: stage=close-receipts kind=filesystem errno=13\n",
        ))
        self.connection.close.assert_called_once_with()

    def test_success_and_validation_contract(self):
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out), {
            "reservation": "fixture-reservation",
            "committed": ["fixture-row"],
            "duplicate": False,
            "expired": False,
        })
        self.commit.side_effect = ValueError("synthetic invalid reservation")
        self.assertEqual(self.invoke(), (2, "", "[zmem] synthetic invalid reservation\n"))
        self.assertEqual(self.connection.close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
