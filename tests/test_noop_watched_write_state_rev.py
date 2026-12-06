"""Regression checks for no-op watched writes and state_rev."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import _store_guard  # noqa: E402,F401 (issue #244 test wiring guard)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_audit_state_rev_compound as compound  # noqa: E402


class NoopWatchedWriteStateRevisionTest(unittest.TestCase):
    def test_second_episode_close_repins_marker_without_extra_revision(self):
        # Reuse the audited CLI fixture so this covers the actual episode-close
        # dedup and marker-write path, with deterministic fake embeddings.
        # Pin the write threshold alongside the fake embedding profile so
        # an inherited operator threshold cannot create a separate summary.
        threshold = patch.dict(os.environ, {"ZMEM_DEDUP_THRESHOLD": "0.85"})
        threshold.start()
        self.addCleanup(threshold.stop)
        fixture = compound._CompoundWriteCase("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        tmp = fixture._init("marker-repin", fake_embeddings=True)
        member_id = compound.MEMBER_ID
        seed = tmp / "member.jsonl"
        wire = {
            "kind": "memory",
            "id": member_id,
            "namespace": compound.NS,
            "type": "lesson",
            "content": compound.MEMBER_CONTENT,
            "tags": "alpha",
            "source_ref": "",
            "confidence": 0.8,
            "signal": "test",
            "valid_from": "",
            "valid_until": "",
            "update_of": "",
            "taint": "trusted_internal",
            "ingestion_ts": "2026-11-01T00:00:00Z",
            "superseded_at": "",
            "supersede_reason": "",
            "merged_from": "",
            "trust_score": 0.5,
            "applied_count": 0,
            "violated_count": 0,
            "links": [],
        }
        seed.write_text(json.dumps(wire) + "\n", encoding="utf-8")
        imported = fixture._run(tmp, "ingest-jsonl", "--in", str(seed),
                                fake_embeddings=True)
        self.assertEqual(imported.returncode, 0, imported.stdout + imported.stderr)

        initial = fixture._state(tmp, member_id)
        self.assertEqual(initial["trust_score"], 0.5)
        revision_initial = fixture._rev(tmp, member_id)
        first = fixture._episode_close(tmp, [member_id])
        self.assertEqual(first.get("summary_memory_id"), member_id)

        before = fixture._state(tmp, member_id)
        self.assertIn("episode-summary", fixture._tag_set(before["tags"]))
        revision_before = fixture._rev(tmp, member_id)
        self.assertEqual(revision_before, revision_initial + 1)
        self.assertAlmostEqual(before["trust_score"] - initial["trust_score"], 0.05)

        second = fixture._episode_close(tmp, [member_id])
        self.assertEqual(second.get("summary_memory_id"), member_id)

        after = fixture._state(tmp, member_id)
        self.assertIn("episode-summary", fixture._tag_set(after["tags"]))
        self.assertEqual(after["tags"], before["tags"])
        self.assertAlmostEqual(after["trust_score"] - before["trust_score"], 0.05)
        # The real second corroboration changes trust once. Re-pinning the
        # already-present marker must not add a second revision increment.
        self.assertEqual(fixture._rev(tmp, member_id), revision_before + 1)


if __name__ == "__main__":
    unittest.main()
