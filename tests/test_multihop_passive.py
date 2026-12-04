"""Integration coverage for the opt-in selector's passive delivery path."""
import _store_guard  # noqa: F401

import os
import unittest
from contextlib import redirect_stdout
from io import StringIO

import test_multihop_evidence as fixture


class MultiHopPassive(unittest.TestCase):
    def test_supplied_assertion_falls_back_before_clause_selection(self):
        from storelib.inject import analyze_prompt
        from storelib.recall import _multi_hop_clauses

        supplied = "ROUTE-417 routes to Pine Crossing. What does it cost?"
        self.assertTrue(analyze_prompt(supplied)["assertions"])
        self.assertEqual(_multi_hop_clauses(supplied, limit=2, as_of=None), [])

    def test_common_identifier_and_rare_clause_both_survive_passive_gates(self):
        case = fixture.MultiHopEvidenceAcceptance()
        self.addCleanup(case.doCleanups)
        case.setUp()
        from storelib import recall_memory

        case.conn.execute(
            "UPDATE memory SET confidence=.95, signal=?, content=?, content_norm=? WHERE id=?",
            ("test", "Mira Chen approves BATCH-502.", "mira chen approves batch-502", "mh-approver-answer"),
        )
        case.conn.commit()
        os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = "1"
        query = "Where is ROUTE-417 stored, and who approves BATCH-502?"
        from storelib.recall import _multi_hop_clauses

        self.assertEqual(len(_multi_hop_clauses(query, limit=2, as_of=None)), 2)

        def deliver(token_budget):
            with redirect_stdout(StringIO()):
                return recall_memory(
                    case.conn, query=query, namespace="project:multihop", limit=2,
                    no_mmr=True, no_bump=True, hybrid=False, link_hops=0,
                    for_injection=True, _injection_budget_tokens=token_budget,
                    as_json=True,
                )

        self.assertCountEqual(
            [row["id"] for row in deliver(512)],
            ["mh-route-answer", "mh-approver-answer"],
        )
        self.assertLess(len(deliver(34)), 2)


    def test_ineligible_clause_candidates_do_not_displace_passive_rows(self):
        from unittest.mock import patch
        from storelib import recall_memory
        from storelib.inject import selective_inject_filter
        from storelib.recall import _now_epoch, _recall_one_tier

        query = "Where is ROUTE-417 stored, and who approves BATCH-502?"
        variants = (
            ("low trust", "Mira Chen approves BATCH-502.", 0.95, "test", 0.1),
            ("low confidence", "Mira Chen approves BATCH-502.", 0.3, "none", 1.0),
            ("generic token only", "Mira approves an unrelated task.", 0.95, "test", 1.0),
        )
        for label, content, confidence, signal, trust in variants:
            with self.subTest(label=label):
                case = fixture.MultiHopEvidenceAcceptance()
                case.setUp()
                try:
                    # FTS statistics include other namespaces. Balance the
                    # clause frequencies without adding scoped candidates so
                    # the matched control has two real route candidates.
                    for index in range(16):
                        case.conn.execute(
                            "INSERT INTO memory (id, namespace, type, content, tags, "
                            "source_ref, content_norm, confidence, ingestion_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (f"offscope-{index}", "project:elsewhere", "fact",
                             "Mira approves BATCH-502.", "", "test:556",
                             "mira approves batch-502", .95, "2026-12-01T00:00:00Z"),
                        )
                    content = content + (" filler" * 40)
                    case.conn.execute(
                        "UPDATE memory SET confidence=.95, signal='test' "
                        "WHERE id LIKE 'mh-route-%'"
                    )
                    case.conn.execute(
                        "UPDATE memory SET confidence=?, signal=?, trust_score=?, "
                        "content=?, content_norm=? WHERE id='mh-approver-answer'",
                        (confidence, signal, trust, content, content.casefold()),
                    )
                    case.conn.commit()
                    with patch.dict(os.environ, {"ZMEM_INJECT_MARGIN": "0"}):
                        def deliver(mode):
                            os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = mode
                            with redirect_stdout(StringIO()):
                                return recall_memory(
                                    case.conn, query=query, namespace="project:multihop",
                                    limit=2, no_mmr=True, no_bump=True, hybrid=False,
                                    link_hops=0, for_injection=True,
                                    _injection_budget_tokens=512, as_json=True,
                                )

                        baseline = [row["id"] for row in deliver("matched")]
                        self.assertEqual(len(baseline), 2, baseline)
                        self.assertTrue(all(mid.startswith("mh-route-") for mid in baseline), baseline)
                        # Verify the candidate was retrieved, then rejected by
                        # the real passive gate: equality cannot pass vacuously.
                        pool = _recall_one_tier(
                            case.conn, query=query, ns_list=["project:multihop"],
                            limit=10, min_confidence=None, hybrid=False,
                            now_epoch=_now_epoch(), mmr=False,
                        )
                        candidate = next(row for _, row in pool
                                         if row["id"] == "mh-approver-answer")
                        self.assertEqual(selective_inject_filter([candidate])[0], [])
                        if label == "generic token only":
                            self.assertEqual(candidate["_rel_lex"], 0.0)
                        active = [row["id"] for row in deliver("1")]
                        self.assertEqual(active, baseline)
                finally:
                    case.doCleanups()


    def _assert_expired_candidate_not_promoted(self, *, for_injection, source_validity=False):
        from unittest.mock import patch
        from storelib import recall_memory
        from storelib.recall import _now_epoch, _recall_one_tier

        case = fixture.MultiHopEvidenceAcceptance()
        case.setUp()
        try:
            for index in range(16):
                case.conn.execute(
                    "INSERT INTO memory (id, namespace, type, content, tags, "
                    "source_ref, content_norm, confidence, ingestion_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (f"expiry-offscope-{index}", "project:elsewhere", "fact",
                     "Mira approves BATCH-502.", "", "test:556",
                     "mira approves batch-502", .95, "2026-12-01T00:00:00Z"),
                )
            case.conn.execute(
                "UPDATE memory SET confidence=.95, signal='test' WHERE id LIKE 'mh-route-%'"
            )
            for mid, confidence, padding in (("mh-expired", .70, 40),
                                              ("mh-approver-answer", .45, 70)):
                content = "Mira Chen approves BATCH-502." + " filler" * padding
                case.conn.execute(
                    "UPDATE memory SET confidence=?, signal='test', content=?, "
                    "content_norm=?, valid_until='' WHERE id=?",
                    (confidence, content, content.casefold(), mid),
                )
            from storelib.schema import _MEMORY_EXPIRY_SCHEMA_DDL
            for ddl in _MEMORY_EXPIRY_SCHEMA_DDL:
                case.conn.execute(ddl)
            if source_validity:
                case.conn.execute(
                    "UPDATE memory SET valid_until=? WHERE id='mh-expired'",
                    ("2026-01-01T00:00:00Z",),
                )
            else:
                case.conn.execute(
                    "INSERT INTO memory_expiry (memory_id, inject_until, expiry_class) "
                    "VALUES (?, ?, ?)", ("mh-expired", "2026-01-01T00:00:00Z", "test"),
                )
            case.conn.commit()
            query = "Where is ROUTE-417 stored, and who approves BATCH-502?"
            with patch.dict(os.environ, {"ZMEM_INJECT_MARGIN": "0",
                                         "ZMEM_TEST_NOW": "2026-12-03T00:00:00Z"}):
                def deliver(mode, text=query):
                    os.environ["ZMEM_MULTI_HOP_EVIDENCE"] = mode
                    with redirect_stdout(StringIO()):
                        return recall_memory(
                            case.conn, query=text, namespace="project:multihop", limit=2,
                            no_mmr=True, no_bump=True, hybrid=False, link_hops=0,
                            for_injection=for_injection, _injection_budget_tokens=512,
                            as_json=True,
                        )

                baseline = [row["id"] for row in deliver("matched")]
                self.assertEqual(len(baseline), 2, baseline)
                self.assertTrue(all(mid.startswith("mh-route-") for mid in baseline), baseline)
                pool = _recall_one_tier(
                    case.conn, query=query, ns_list=["project:multihop"], limit=10,
                    min_confidence=None, hybrid=False, now_epoch=_now_epoch(), mmr=False,
                )
                score = {row["id"]: value for value, row in pool}
                self.assertIn("mh-expired", score)
                self.assertIn("mh-approver-answer", score)
                self.assertGreater(score["mh-expired"], score["mh-approver-answer"])
                active = [row["id"] for row in deliver("1")]
                self.assertEqual(len(active), 2, active)
                self.assertNotIn("mh-expired", active)
                self.assertTrue(any(mid.startswith("mh-route-") for mid in active), active)
                if not for_injection and not source_validity:
                    explicit = deliver("1", "Who approves BATCH-502?")
                    expired = next(row for row in explicit if row["id"] == "mh-expired")
                    self.assertTrue(expired.get("expired"))
                    self.assertTrue(expired["content"].startswith("[EXPIRED] "))
        finally:
            case.doCleanups()

    def test_expired_candidate_does_not_displace_explicit_evidence(self):
        self._assert_expired_candidate_not_promoted(for_injection=False)

    def test_expired_candidate_does_not_displace_passive_evidence(self):
        self._assert_expired_candidate_not_promoted(for_injection=True)

    def test_source_expired_candidate_does_not_displace_explicit_evidence(self):
        self._assert_expired_candidate_not_promoted(for_injection=False, source_validity=True)

    def test_source_expired_candidate_does_not_displace_passive_evidence(self):
        self._assert_expired_candidate_not_promoted(for_injection=True, source_validity=True)


    def test_expiry_fixture_ignores_inherited_test_clock(self):
        from unittest.mock import patch
        inherited = "2025-01-01T00:00:00Z"
        with patch.dict(os.environ, {"ZMEM_TEST_NOW": inherited}):
            self._assert_expired_candidate_not_promoted(for_injection=True)
            self.assertEqual(os.environ["ZMEM_TEST_NOW"], inherited)


if __name__ == "__main__":
    unittest.main(verbosity=2)
