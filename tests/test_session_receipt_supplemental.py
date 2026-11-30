"""Focused #515 receipt-engine seams; the acceptance file remains frozen."""
from __future__ import annotations

import _store_guard  # noqa: F401

import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "memory", "scripts"))

from storelib import session_receipt


class SessionReceiptSupplementalTest(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.data.cleanup()

    def _transcript(self, lines: list[dict]) -> str:
        path = os.path.join(self.data.name, "transcript.jsonl")
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                handle.write(json.dumps(line) + "\n")
        return path

    def test_real_claude_and_codex_shapes_require_same_raw_session_and_later_ack(self):
        sid, key, namespace = "raw-515", "key-515", "project:test"
        session_receipt.record_acknowledgements_locked(self.data.name, key, {"m-a", "m-b"}, 100.0)
        # A later refresh must not rewrite an earlier acknowledgement.
        session_receipt.record_acknowledgements_locked(self.data.name, key, {"m-a"}, 200.0)
        transcript = self._transcript([
            {"type": "assistant", "session_id": sid, "timestamp": 150.0,
             "role": "assistant", "content": "[m-a]"},
            {"type": "response_item", "session_meta": {"id": sid}, "timestamp": 250.0,
             "response_item": {"role": "assistant", "content": [{"text": "m-a m-b"}]}},
            {"type": "assistant", "session_id": "other", "timestamp": 260.0,
             "role": "assistant", "content": "m-a"},
            {"type": "assistant", "session_id": sid, "timestamp": 270.0,
             "role": "user", "content": "m-a"},
        ])
        receipt = session_receipt.capture_terminal_receipt(
            self.data.name, namespace, key, sid, transcript_path=transcript,
            receipt_budget_ms=2500)
        self.assertEqual(receipt["acknowledged_ids"], ["m-a", "m-b"])
        self.assertEqual(receipt["cited_ids"], ["m-a", "m-b"])
        with open(session_receipt.receipt_path(self.data.name, namespace), encoding="utf-8") as handle:
            self.assertNotIn("other", handle.read())

    def test_terminal_repeat_is_stable_and_missing_or_oversize_transcript_never_credits(self):
        sid, key, namespace = "raw-repeat", "key-repeat", "project:repeat"
        session_receipt.record_acknowledgements_locked(self.data.name, key, {"m-a"}, 1.0)
        first = session_receipt.capture_terminal_receipt(
            self.data.name, namespace, key, sid,
            transcript_path=os.path.join(self.data.name, "missing.jsonl"), receipt_budget_ms=2500)
        self.assertEqual(first["cited_ids"], [])
        transcript = self._transcript([{"session_id": sid, "timestamp": 2.0,
                                         "role": "assistant", "content": "m-a"}])
        self.assertEqual(session_receipt.capture_terminal_receipt(
            self.data.name, namespace, key, sid, transcript_path=transcript,
            receipt_budget_ms=2500), first)
        with open(transcript, "wb") as handle:
            handle.truncate(4 * 1024 * 1024 + 1)
        session_receipt.record_acknowledgements_locked(
            self.data.name, "key-oversize", {"m-a"}, 1.0)
        later = session_receipt.capture_terminal_receipt(
            self.data.name, namespace, "key-oversize", sid, transcript_path=transcript,
            receipt_budget_ms=2500)
        self.assertEqual(later["cited_ids"], [])


if __name__ == "__main__":
    unittest.main()
