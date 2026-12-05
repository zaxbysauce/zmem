"""Acceptance cases for opt-in multi-hop literal evidence selection (#556).

Run directly with ``python tests/test_multihop_evidence.py``.  The rows are
synthetic, isolated, and deliberately distinguish clause coverage from a
top-k list filled by many literal matches for just the first clause.
"""
from __future__ import annotations

import _store_guard  # noqa: F401

import os
from pathlib import Path
import sqlite3
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "storelib"))


class MultiHopEvidenceAcceptance(unittest.TestCase):
    # Frozen from the unmodified base for these synthetic rows and the
    # standard recall defaults. Keep this independent of the feature-on path.
    BASE_DEFAULT_LEGACY_IDS = ("mh-route-answer", "mh-approver-answer")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-multihop-")
        self.store = Path(self.tmp) / "store.sqlite"
        self._saved_env = {
            key: os.environ.get(key)
            for key in ("ZMEM_STORE", "ZMEM_MULTI_HOP_EVIDENCE", "ZMEM_MODEL_AUTODOWNLOAD")
        }
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(self._restore_env)
        os.environ["ZMEM_STORE"] = str(self.store)
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        from storelib.schema import init_db

        self.conn = sqlite3.connect(str(self.store))
        self.conn.row_factory = sqlite3.Row
        init_db(self.conn)
        # Six high-ranked distractors for the first clause must not consume
        # the caller's two slots when multi-hop evidence is explicitly opted in.
        rows = [
            ("mh-route-answer", "ROUTE-417 is stored in the north archive."),
            ("mh-route-d1", "ROUTE-417 is stored in archive duplicate note one."),
            ("mh-route-d2", "ROUTE-417 is stored in archive duplicate note two."),
            ("mh-route-d3", "ROUTE-417 is stored in archive duplicate note three."),
            ("mh-route-d4", "ROUTE-417 is stored in archive duplicate note four."),
            ("mh-route-d5", "ROUTE-417 is stored in archive duplicate note five."),
            ("mh-approver-answer", "BATCH-502 is approved by Mira Chen."),
            ("mh-other-scope", "BATCH-502 is approved by Wrong Scope."),
            ("mh-expired", "BATCH-502 is approved by Expired Person."),
            ("mh-superseded", "BATCH-502 is approved by Superseded Person."),
        ]
        for memory_id, content in rows:
            namespace = "project:other-scope" if memory_id == "mh-other-scope" else "project:multihop"
            self.conn.execute(
                "INSERT INTO memory (id, namespace, type, content, tags, source_ref, "
                "content_norm, superseded_at, ingestion_ts, confidence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (memory_id, namespace, "fact", content, "", "test:556",
                 content.casefold(), None, "2026-12-01T00:00:00Z",
                 0.95 if memory_id == "mh-route-answer" else 0.7),
            )
        self.conn.execute(
            "UPDATE memory SET valid_until=? WHERE id='mh-expired'",
            ("2026-01-01T00:00:00Z",),
        )
        self.conn.execute(
            "UPDATE memory SET superseded_at=? WHERE id='mh-superseded'",
            ("2026-11-30T00:00:00Z",),
        )
        self.conn.commit()

    def _restore_env(self):
        if hasattr(self, "conn"):
            self.conn.close()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _recall(self, query, *, multi_hop, limit=2, namespace="project:multihop", for_injection=False):
        if multi_hop:
            os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = "1"
        else:
            os.environ.pop("ZMEM_MULTI_HOP_EVIDENCE", None)
        from storelib import recall_memory

        with redirect_stdout(StringIO()):
            return recall_memory(
                self.conn, query=query, namespace=namespace, limit=limit,
                as_json=True, no_bump=True, hybrid=False, no_mmr=True,
                for_injection=for_injection,
            )

    def _recall_with_defaults(self, query, *, limit=2, multi_hop=False):
        if multi_hop:
            os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = "1"
        else:
            os.environ.pop("ZMEM_MULTI_HOP_EVIDENCE", None)
        from storelib import recall_memory

        # Intentionally omit hybrid/no_mmr so the legacy contract is pinned
        # against the actual production defaults under the no-model test env.
        with redirect_stdout(StringIO()):
            return recall_memory(
                self.conn, query=query, namespace="project:multihop", limit=limit,
                as_json=True, no_bump=True,
            )

    @staticmethod
    def _ids(rows):
        return [row["id"] for row in rows]

    def test_opted_in_explicit_two_part_query_covers_both_clauses(self):
        rows = self._recall(
            "Where is ROUTE-417 stored, and who approves BATCH-502?", multi_hop=True
        )
        ids = self._ids(rows)
        self.assertEqual(len(ids), 2, "multi-hop selection must honor the caller's limit")
        self.assertIn("mh-route-answer", ids, "first clause's best literal evidence was lost")
        self.assertIn("mh-approver-answer", ids, "second clause's evidence was crowded out")
        self.assertNotIn("mh-expired", ids, "expired row supplied multi-hop evidence")
        self.assertNotIn("mh-superseded", ids, "superseded row supplied multi-hop evidence")
        self.assertNotIn("mh-other-scope", ids, "other scope supplied multi-hop evidence")

    def test_default_path_preserves_full_legacy_result(self):
        query = "Where is ROUTE-417 stored, and who approves BATCH-502?"
        baseline = self._recall(query, multi_hop=False)
        self.assertEqual(self._ids(baseline)[:2], ["mh-route-answer", "mh-route-d1"])
        self.assertEqual(self._ids(self._recall(query, multi_hop=False)), self._ids(baseline))

    def test_actual_defaults_match_frozen_base_golden_and_keep_legacy_fallbacks(self):
        two_part = "Where is ROUTE-417 stored, and who approves BATCH-502?"
        rows = self._recall_with_defaults(two_part)
        self.assertEqual(self._ids(rows), list(self.BASE_DEFAULT_LEGACY_IDS))

        # These fallbacks must preserve the complete selected row payload.
        many_parts = (
            "Where is ROUTE-417 stored? Who approves BATCH-502? "
            "What owns CAB-303? When does TASK-118 expire?"
        )
        for query, limit in ((many_parts, 2), (two_part, 1)):
            with self.subTest(query=query, limit=limit):
                baseline = self._recall_with_defaults(query, limit=limit)
                opted_in = self._recall_with_defaults(query, limit=limit, multi_hop=True)
                self.assertEqual(opted_in, baseline)

    def test_opt_in_does_not_change_single_question_or_paraphrase(self):
        for query in ("Where is ROUTE-417 stored?", "Tell me the archive location for route 417."):
            with self.subTest(query=query):
                baseline = self._recall(query, multi_hop=False)
                opted_in = self._recall(query, multi_hop=True)
                self.assertEqual(self._ids(opted_in), self._ids(baseline))

    def test_injection_selector_remains_independent_of_explicit_multi_hop(self):
        query = "ROUTE-417 is stored in the north archive. Who approves BATCH-502?"
        baseline = self._recall(query, multi_hop=False, for_injection=True)
        opted_in = self._recall(query, multi_hop=True, for_injection=True)
        self.assertEqual(self._ids(opted_in), self._ids(baseline))


if __name__ == "__main__":
    unittest.main()
