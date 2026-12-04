"""Synthetic regressions for explicitly anchored multi-part recall."""
import _store_guard  # noqa: F401

import os
import unittest
from contextlib import redirect_stdout
from io import StringIO

import test_multihop_evidence as fixture


class MultiHopAnchor(unittest.TestCase):
    def test_word_internal_apostrophes_preserve_multihop(self):
        from storelib.recall import _multi_hop_clauses

        for apostrophe in ("'", "’"):
            with self.subTest(apostrophe=apostrophe):
                query = f"Where{apostrophe}s ROUTE-417 stored, and who approves BATCH-502?"
                self.assertEqual(len(_multi_hop_clauses(query, 2, None)), 2)
                ids = {row["id"] for row in self.recall(query, "1")}
                self.assertEqual(ids, {"mh-route-answer", "mh-approver-answer"})

        for quoted in ("'ROUTE-417'", "‘ROUTE-417’", '"ROUTE-417"', "`ROUTE-417`"):
            with self.subTest(quoted=quoted):
                query = f"Where is {quoted} stored, and who approves BATCH-502?"
                self.assertEqual(_multi_hop_clauses(query, 2, None), [])

    def test_trailing_possessive_apostrophes_preserve_multihop(self):
        from storelib.recall import _multi_hop_clauses

        for possessive in ("operators'", "James’", "OPS’"):
            with self.subTest(possessive=possessive):
                query = f"Where is {possessive} ROUTE-417 stored, and who approves BATCH-502?"
                self.assertEqual(len(_multi_hop_clauses(query, 2, None)), 2)
                ids = {row["id"] for row in self.recall(query, "1")}
                self.assertEqual(ids, {"mh-route-answer", "mh-approver-answer"})

        for quoted in ("'where are the operators'", "‘where are the operators’"):
            with self.subTest(quoted=quoted):
                query = f"Where is {quoted} for ROUTE-417, and who approves BATCH-502?"
                self.assertEqual(_multi_hop_clauses(query, 2, None), [])

    def setUp(self):
        self.case = fixture.MultiHopEvidenceAcceptance()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        conn = self.case.conn
        for index in range(16):
            conn.execute(
                "INSERT INTO memory (id, namespace, type, content, tags, source_ref, "
                "content_norm, confidence, ingestion_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"anchor-offscope-{index}", "project:elsewhere", "fact",
                 "NS-41 BATCH-502 is approved.", "", "test:556",
                 "ns-41 batch-502 is approved.", .95, "2026-12-01T00:00:00Z"),
            )
        conn.execute(
            "UPDATE memory SET content='NS-41 ' || content, "
            "content_norm='ns-41 ' || content_norm, confidence=.99 WHERE id LIKE 'mh-route-%'"
        )
        conn.execute(
            "UPDATE memory SET content=?, content_norm=?, confidence=.45 WHERE id='mh-approver-answer'",
            ("NS-41 BATCH-502 is approved by Mira Chen." + " filler" * 40,
             "ns-41 batch-502 is approved by mira chen." + " filler" * 40),
        )
        conn.execute(
            "UPDATE memory SET content=?, content_norm=?, confidence=.40, valid_until='' "
            "WHERE id='mh-expired'",
            ("NS-42 BATCH-502 is approved by Wrong Person.",
             "ns-42 batch-502 is approved by wrong person."),
        )
        conn.commit()

    def recall(self, query, mode):
        os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = mode
        from storelib import recall_memory
        with redirect_stdout(StringIO()):
            return recall_memory(
                self.case.conn, query=query, namespace="project:multihop", limit=2,
                as_json=True, no_bump=True, hybrid=False, no_mmr=True, link_hops=0,
            )

    def test_prefixed_question_retrieves_complementary_same_anchor_evidence(self):
        query = "For instrument NS-41, where is ROUTE-417 stored, and who approves BATCH-502?"
        baseline = [row["id"] for row in self.recall(query, "matched")]
        active = [row["id"] for row in self.recall(query, "1")]
        self.assertEqual(len(baseline), 2)
        self.assertNotIn("mh-approver-answer", baseline)
        self.assertNotIn("mh-expired", baseline)
        self.assertIn("mh-route-answer", active)
        self.assertIn("mh-approver-answer", active)
        self.assertNotIn("mh-expired", active)

    def test_ambiguous_or_non_interrogative_prefix_falls_back(self):
        for query in (
            "For NS-41 and NS-42, where is ROUTE-417 stored, and who approves BATCH-502?",
            "For instrument NS-41, ROUTE-417 is stored. Who approves BATCH-502?",
        ):
            with self.subTest(query=query):
                baseline = self.recall(query, "off")
                self.assertEqual(self.recall(query, "1"), baseline)


    def test_single_generic_clause_falls_back_before_fanout(self):
        from unittest.mock import patch
        from storelib.recall import _multi_hop_clauses, _now_epoch, _recall_one_tier

        queries = (
            "Where is ROUTE? Who approves BATCH-502?",
            "For instrument NS-41, where is ROUTE? Who approves BATCH-502?",
        )
        with patch.dict(os.environ, {"ZMEM_TEST_NOW": "2026-12-03T00:00:00Z"}):
            for query in queries:
                with self.subTest(query=query):
                    self.assertEqual(_multi_hop_clauses(query, 2, None), [])
                    baseline = self.recall(query, "off")
                    for mode in ("matched", "1"):
                        self.assertEqual(self.recall(query, mode), baseline)
                        arms = {}
                        _recall_one_tier(
                            self.case.conn, query=query, ns_list=["project:multihop"],
                            limit=2, min_confidence=None, hybrid=False,
                            now_epoch=_now_epoch(), mmr=False, arm_stats=arms,
                        )
                        self.assertEqual(arms["fts"]["executions"], 1)
            # A distinctive literal ID remains eligible as a one-term clause.
            self.assertEqual(len(_multi_hop_clauses(
                "Where is ROUTE-417? Who approves BATCH-502?", 2, None)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
