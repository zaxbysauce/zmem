"""Focused #515 receipt-engine seams; the acceptance file remains frozen."""
from __future__ import annotations

import _store_guard  # noqa: F401

import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skills", "memory", "scripts"))

from storelib import delivery_ledger, session_receipt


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
        sid, namespace = "raw-515", "project:test"
        session_receipt.record_acknowledgements_locked(self.data.name, sid, {"m-a", "m-b"}, 100.0)
        # A later refresh must not rewrite an earlier acknowledgement.
        session_receipt.record_acknowledgements_locked(self.data.name, sid, {"m-a"}, 200.0)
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
        receipt = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_namespace=namespace, transcript_path=transcript,
            receipt_budget_ms=2500)
        self.assertEqual(receipt["acknowledged_ids"], ["m-a", "m-b"])
        self.assertEqual(receipt["cited_ids"], ["m-a", "m-b"])
        with open(session_receipt.receipt_path(self.data.name, namespace), encoding="utf-8") as handle:
            self.assertNotIn("other", handle.read())

    def test_terminal_repeat_is_stable_and_missing_or_oversize_transcript_never_credits(self):
        sid, namespace = "raw-repeat", "project:repeat"
        session_receipt.record_acknowledgements_locked(self.data.name, sid, {"m-a"}, 1.0)
        first = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_namespace=namespace,
            transcript_path=os.path.join(self.data.name, "missing.jsonl"), receipt_budget_ms=2500)
        self.assertEqual(first["cited_ids"], [])
        self.assertEqual(first["status"], "not-scanned")
        transcript = self._transcript([{"session_id": sid, "timestamp": 2.0,
                                         "role": "assistant", "content": "m-a"}])
        self.assertEqual(delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_namespace=namespace, transcript_path=transcript,
            receipt_budget_ms=2500), first)
        with open(transcript, "wb") as handle:
            handle.truncate(4 * 1024 * 1024 + 1)
        session_receipt.record_acknowledgements_locked(
            self.data.name, "key-oversize", {"m-a"}, 1.0)
        later = delivery_ledger.end_delivery_state(
            self.data.name, "key-oversize", receipt_namespace=namespace, transcript_path=transcript,
            receipt_budget_ms=2500)
        self.assertEqual(later["cited_ids"], [])
        self.assertEqual(later["status"], "not-scanned")

    def test_scan_skips_oversize_record_and_preserves_verified_citations(self):
        sid, namespace = "raw-partial", "project:partial"
        session_receipt.record_acknowledgements_locked(
            self.data.name, sid, {"m-before", "m-oversize", "m-after"}, 1.0)
        transcript = self._transcript([
            {"session_id": sid, "timestamp": stamp, "role": "assistant", "content": content}
            for stamp, content in [
                (2.0, "m-before"),
                (3.0, "m-oversize " + "x" * session_receipt._MAX_RECORD_BYTES),
                (4.0, "m-after"),
            ]
        ])
        receipt = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_namespace=namespace, transcript_path=transcript)
        self.assertEqual(receipt["status"], "partial")
        self.assertEqual(receipt["cited_ids"], ["m-after", "m-before"])
        self.assertEqual(
            session_receipt.citation_counts(self.data.name, namespace),
            {"m-after": 1, "m-before": 1},
        )

    def test_scan_deadline_preserves_prior_verified_citations(self):
        sid = "deadline-session"
        transcript = self._transcript([
            {"session_id": sid, "timestamp": 2.0, "role": "assistant", "content": "m-id"},
        ])
        with patch.object(session_receipt.time, "monotonic", side_effect=[0.0, 2.0]):
            citations, scanned = session_receipt._scan(transcript, sid, {"m-id": 1.0}, 1.0)
        self.assertEqual(citations, {"m-id": 2.0})
        self.assertFalse(scanned)

    def test_explicit_capture_retries_namespace_lookup_failures(self):
        sid, namespace = "lookup-session", "project:lookup-retry"
        session_receipt.record_acknowledgements_locked(self.data.name, sid, {"m-id"}, 1.0)
        transcript = self._transcript([
            {"session_id": sid, "timestamp": 2.0, "role": "assistant", "content": "m-id"},
        ])
        receipt_kwargs = {"receipt_namespace": namespace, "transcript_path": transcript}
        lookup = Mock(side_effect=[OSError("temporarily unavailable"), {"m-id"}])
        first = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_ids=lookup, **receipt_kwargs)
        self.assertEqual(first["status"], "retryable")
        self.assertEqual(first["cited_ids"], [])
        self.assertEqual(delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_ids=lookup, receipt_budget_ms=2500, **receipt_kwargs), first)
        second = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_ids=lookup, **receipt_kwargs)
        self.assertEqual(second["status"], "scanned")
        self.assertEqual(second["cited_ids"], ["m-id"])

    def test_atomic_receipt_replacement_retries_windows_sharing_violation(self):
        path = session_receipt.receipt_path(self.data.name, "project:replace-retry")
        replace = os.replace
        sharing_violation = PermissionError("sharing violation")
        sharing_violation.winerror = 32
        failures = iter([sharing_violation, sharing_violation])

        def replace_after_contention(source, target):
            failure = next(failures, None)
            if failure is not None:
                raise failure
            replace(source, target)

        with patch.object(session_receipt.os, "replace", side_effect=replace_after_contention) as replacement:
            self.assertTrue(session_receipt._write(path, "receipts", [{"cited_ids": ["id"]}]))
        self.assertEqual(replacement.call_count, 3)
        self.assertEqual(session_receipt._read(path, "receipts"), [{"cited_ids": ["id"]}])

    def test_fast_provisional_receipt_only_upgrades_for_explicit_unbounded_transcript(self):
        sid, key, namespace = "raw-fast", "key-fast", "project:fast"
        transcript = self._transcript([{
            "type": "message", "sessionId": sid, "timestamp": 2.0,
            "message": {"role": "assistant", "content": "m-fast"},
        }])
        session_receipt.record_acknowledgements_locked(
            self.data.name, key, {"m-fast"}, 1.0)
        fast, fast_acks = session_receipt.begin_terminal_receipt_locked(
            self.data.name, namespace, key, transcript_path=transcript,
            receipt_budget_ms=100, receipt_ids=None)
        self.assertEqual(fast["status"], "provisional")
        self.assertIsNone(fast_acks)
        # A later deadline remains a stable low-budget replay.
        replay, replay_acks = session_receipt.begin_terminal_receipt_locked(
            self.data.name, namespace, key, transcript_path=transcript,
            receipt_budget_ms=5000, receipt_ids=None)
        self.assertEqual(replay, fast)
        self.assertIsNone(replay_acks)
        # Only an explicit no-deadline transcript capture atomically replaces
        # provisional state with a fresh acknowledged snapshot.
        pending, acks = session_receipt.begin_terminal_receipt_locked(
            self.data.name, namespace, key, transcript_path=transcript,
            receipt_budget_ms=None, receipt_ids=None)
        self.assertEqual(pending["status"], "scanning")
        self.assertEqual(set(acks), {"m-fast"})
        citations, scanned = session_receipt._scan(transcript, sid, acks, float("inf"))
        receipt = session_receipt.finish_terminal_receipt_locked(
            self.data.name, namespace, pending, citations, scanned=scanned)
        self.assertEqual(receipt["cited_ids"], ["m-fast"])
        stable, stable_acks = session_receipt.begin_terminal_receipt_locked(
            self.data.name, namespace, key, transcript_path=transcript,
            receipt_budget_ms=None, receipt_ids=None)
        self.assertEqual(stable, receipt)
        self.assertIsNone(stable_acks)
        foreign, foreign_acks = session_receipt.begin_terminal_receipt_locked(
            self.data.name, "project:foreign", key, transcript_path=transcript,
            receipt_budget_ms=None, receipt_ids=set())
        self.assertEqual(foreign["acknowledged_ids"], [])
        self.assertIsNone(foreign_acks)

    def test_optional_scan_does_not_hold_the_global_delivery_lock(self):
        sid = "scan-session"
        namespace = "project:parallel"
        delivery_ledger.record(self.data.name, sid, [{"id": "scan-memory"}], "pretool")
        transcript = self._transcript([])

        def scan(_path, _session, _acks, deadline):
            self.assertIsNone(deadline)
            with ThreadPoolExecutor(max_workers=1) as worker:
                unrelated = worker.submit(delivery_ledger.record_undelivered,
                                          self.data.name, "other-session",
                                          [{"id": "other-memory"}], "pretool")
                self.assertEqual(unrelated.result(timeout=1.5), ["other-memory"])
            return {"scan-memory": 2.0}, True

        with patch.object(session_receipt, "_scan", side_effect=scan):
            receipt = delivery_ledger.end_delivery_state(
                self.data.name, sid, receipt_namespace=namespace,
                transcript_path=transcript,
            )
        self.assertEqual(receipt["cited_ids"], ["scan-memory"])

    def test_overlapping_terminal_clear_reuses_the_owner_receipt(self):
        sid = "overlapping-clear"
        session_receipt.record_acknowledgements_locked(self.data.name, sid, {"m-id"}, 1.0)
        transcript = self._transcript([])
        entered, replaying, release = Event(), Event(), Event()
        await_original = session_receipt.await_terminal_receipt

        def scan(*_args):
            entered.set()
            self.assertTrue(release.wait(2))
            return {"m-id": 2.0}, True

        def await_replay(*args):
            replaying.set()
            return await_original(*args)

        def clear():
            return delivery_ledger.end_delivery_state(
                self.data.name, sid, receipt_namespace="project:replay", transcript_path=transcript,
            )

        with patch.object(session_receipt, "_scan", side_effect=scan) as scanner, \
                patch.object(session_receipt, "await_terminal_receipt", side_effect=await_replay), \
                ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(clear)
            try:
                self.assertTrue(entered.wait(2))
                second = workers.submit(clear)
                self.assertTrue(replaying.wait(2))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=3), second.result(timeout=3))
            self.assertEqual(first.result()["cited_ids"], ["m-id"])
            scanner.assert_called_once()

    def test_explicit_waiter_can_replay_owner_after_the_fast_hook_window(self):
        pending = {"session": "opaque", "status": "scanning",
                   "owner_pid": os.getpid(), "owner_birth": None}
        completed = {"session": "opaque", "status": "scanned", "cited_ids": ["m-id"]}
        clock = Mock()
        clock.monotonic.side_effect = [0.0, 0.0, 3.0]
        with patch.object(session_receipt, "time", clock), patch.object(
            session_receipt, "_read", side_effect=[[pending], [pending], [completed]],
        ):
            receipt = session_receipt.await_terminal_receipt(
                self.data.name, "project:replay", pending, None,
            )
        self.assertEqual(receipt, (completed, False))

        clock.reset_mock(side_effect=True)
        clock.monotonic.return_value = 3.0
        with patch.object(session_receipt, "time", clock), patch.object(
            session_receipt, "_read", return_value=[pending],
        ):
            self.assertEqual(session_receipt.await_terminal_receipt(
                self.data.name, "project:replay", pending, 2.5,
            ), (None, False))
        clock.sleep.assert_not_called()

    def test_erased_pending_receipt_ends_replay_while_owner_is_live(self):
        pending = {"session": "opaque", "status": "scanning",
                   "owner_pid": os.getpid(), "owner_birth": None}
        completed = {"session": "opaque", "status": "scanned", "cited_ids": ["m-id"]}
        clock = Mock()
        with patch.object(session_receipt, "time", clock), patch.object(
            session_receipt, "_read", side_effect=[[], [completed]],
        ):
            self.assertEqual(session_receipt.await_terminal_receipt(
                self.data.name, "project:replay", pending, None,
            ), (None, False))
        clock.sleep.assert_not_called()

    def test_receipt_rewrites_keep_the_updated_entry_under_the_byte_cap(self):
        data_dir = self.data.name
        sid, namespace = "old-session", "project:byte-cap"
        path = session_receipt.receipt_path(data_dir, namespace)
        memory_id = "m-" + "x" * 100
        newer = {"session": "newer", "status": "scanned", "padding": "x" * 300}
        provisional, _ = session_receipt.begin_terminal_receipt_locked(
            data_dir, namespace, sid, transcript_path=None,
            receipt_budget_ms=1000, receipt_ids=None,
        )
        self.assertTrue(session_receipt._write(path, "receipts", [provisional, newer]))
        session_receipt.record_acknowledgements_locked(data_dir, sid, {memory_id}, 1.0)

        with patch.object(session_receipt, "_MAX_RECEIPT_BYTES", os.path.getsize(path) + 16):
            pending, acknowledgements = session_receipt.begin_terminal_receipt_locked(
                data_dir, namespace, sid, transcript_path="fixture.jsonl",
                receipt_budget_ms=None, receipt_ids=None,
            )
        self.assertEqual(acknowledgements, {memory_id: 1.0})
        self.assertEqual(session_receipt._read(path, "receipts"), [pending])

        # A different session can write while this session scans its transcript.
        self.assertTrue(session_receipt._write(path, "receipts", [pending, newer]))
        with patch.object(session_receipt, "_MAX_RECEIPT_BYTES", os.path.getsize(path)):
            completed = session_receipt.finish_terminal_receipt_locked(
                data_dir, namespace, pending, {memory_id: 2.0}, scanned=True,
            )
        self.assertEqual(completed["cited_ids"], [memory_id])
        self.assertEqual(session_receipt._read(path, "receipts"), [completed])

    def test_oversize_receipt_cannot_replace_persisted_state(self):
        data_dir = self.data.name
        sid, namespace = "oversize-session", "project:oversize"
        path = session_receipt.receipt_path(data_dir, namespace)
        provisional, _ = session_receipt.begin_terminal_receipt_locked(
            data_dir, namespace, sid, transcript_path=None,
            receipt_budget_ms=1000, receipt_ids=None,
        )
        session_receipt.record_acknowledgements_locked(data_dir, sid, {"m-id"}, 1.0)

        with patch.object(session_receipt, "_MAX_RECEIPT_BYTES", os.path.getsize(path)):
            result = session_receipt.begin_terminal_receipt_locked(
                data_dir, namespace, sid, transcript_path="fixture.jsonl",
                receipt_budget_ms=None, receipt_ids=None,
            )
        self.assertEqual(result, (None, None))
        self.assertEqual(session_receipt._read(path, "receipts"), [provisional])

    def test_receipt_counts_assistant_text_blocks_without_tool_or_thinking_blocks(self):
        sid = "assistant-blocks"
        memory_ids = {"m-prose", "m-tool", "m-thinking", "m-result"}
        session_receipt.record_acknowledgements_locked(self.data.name, sid, memory_ids, 1.0)
        transcript = self._transcript([
            {"type": "assistant", "sessionId": sid, "timestamp": 2.0,
             "message": {"role": "assistant", "content": [
                 {"type": "text", "text": "[m-prose]"},
                 {"type": "tool_result", "content": "[m-tool]"},
                 {"type": "thinking", "text": "[m-thinking]"},
             ]}},
            {"type": "tool_result", "sessionId": sid, "timestamp": 2.0,
             "role": "assistant", "text": "[m-result]"},
        ])
        receipt = delivery_ledger.end_delivery_state(
            self.data.name, sid, receipt_namespace="project:blocks", transcript_path=transcript,
        )
        self.assertEqual(receipt["cited_ids"], ["m-prose"])


if __name__ == "__main__":
    unittest.main()
