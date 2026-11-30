"""Receipt argv coverage for the shared Python SessionEnd body."""
from __future__ import annotations

import _store_guard  # noqa: F401

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
BODY = ROOT / "hooks" / "lib" / "zmem-recall-body.py"
_SPEC = importlib.util.spec_from_file_location("zmem_recall_body_receipt_test", BODY)
assert _SPEC and _SPEC.loader
body = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(body)


class RecallBodyReceiptArgsTest(unittest.TestCase):
    def test_codex_session_end_forwards_opt_in_local_receipt_args(self):
        with tempfile.NamedTemporaryFile(suffix=".py") as store_py:
            calls = []

            def fake_run(args, **kwargs):
                calls.append((args, kwargs))

            env = {"ZMEM_SESSION_RECEIPTS": "1", "ZMEM_HOST": "codex"}
            event = {"transcript_path": "C:/tmp/codex.jsonl", "cwd": "C:/work/zmem"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(body.subprocess, "run", side_effect=fake_run):
                body._clear_delivery_state(store_py.name, "sid-515", event=event)

        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(argv[2:], [
            "delivery-clear", "--session-id=sid-515", "--receipt-project=C:/work/zmem",
            "--transcript=C:/tmp/codex.jsonl", "--receipt-budget-ms=2000",
        ])
        self.assertEqual(kwargs["timeout"], 5)


if __name__ == "__main__":
    unittest.main()
