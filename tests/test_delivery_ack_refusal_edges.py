"""Edge checks for safe prefetch-ack refusal diagnostics."""
from __future__ import annotations

import sqlite3
import unittest

import _store_guard  # noqa: F401  (issue #244 isolation guard)
import test_delivery_ack_refusal_diagnostics as fixture


class PrefetchAckRefusalEdgeTests(unittest.TestCase):
    def setUp(self):
        self.ack = fixture.PrefetchAckDiagnosticsTests("runTest")
        self.addCleanup(self.ack.doCleanups)
        self.ack.setUp()

    def test_commit_and_close_failures_report_both_safe_categories(self):
        for error, kind in (
            (self.ack.ledger.DeliveryStateLockError("private lock path"), "delivery-lock"),
            (ValueError("private validation text"), "validation"),
        ):
            with self.subTest(kind=kind):
                self.ack.connection.close.reset_mock()
                self.ack.commit.side_effect = error
                self.ack.connection.close.side_effect = PermissionError(13, "/private/file")
                self.assertEqual(self.ack.invoke(), (
                    1, "", "[zmem] prefetch-ack failed: stage=commit-reservation "
                    f"kind={kind} close=filesystem errno=13\n",
                ))
                self.ack.connection.close.assert_called_once_with()

    def test_data_dir_failure_withholds_type_name_and_exception_text(self):
        error_type = type("PrivateExceptionName", (Exception,), {})
        self.ack.cli._injection_data_dir.side_effect = error_type("private detail\nforged line")
        self.assertEqual(self.ack.invoke(), (
            1, "", "[zmem] prefetch-ack failed: stage=resolve-data-dir kind=other\n",
        ))
        self.ack.open_receipts.assert_not_called()
        self.ack.connection.close.assert_not_called()

    def test_sqlite_code_is_optional_and_preserves_extended_values(self):
        error = sqlite3.OperationalError("private database detail")
        self.ack.open_receipts.side_effect = error
        prefix = "[zmem] prefetch-ack failed: stage=open-receipts kind=sqlite"
        self.assertEqual(self.ack.invoke(), (1, "", prefix + "\n"))
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY_SNAPSHOT
        self.assertEqual(self.ack.invoke(), (1, "", prefix + " sqlite_code=517\n"))
        self.ack.connection.close.assert_not_called()

    def test_filesystem_codes_are_bounded_integers(self):
        prefix = "[zmem] prefetch-ack failed: stage=close-receipts kind=filesystem"
        for code in (None, "private text", True, -1, 2_147_483_648):
            with self.subTest(code=code):
                error = OSError("private filesystem detail")
                error.errno = code
                error.winerror = code
                self.ack.connection.close.side_effect = error
                self.assertEqual(self.ack.invoke(), (1, "", prefix + "\n"))
        error = OSError(13, "private filesystem detail")
        error.winerror = 32
        self.ack.connection.close.side_effect = error
        self.assertEqual(self.ack.invoke(), (1, "", prefix + " errno=13 winerror=32\n"))


if __name__ == "__main__":
    unittest.main()
