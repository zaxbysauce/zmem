"""Acceptance contract for multi-hop evidence evaluation on public-shape data."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALUATOR = ROOT / "scripts" / "eval_locomo.py"

_SCORES = (
    "evidence_any",
    "evidence_all_known",
    "evidence_all",
    "answer_correct",
    "abstained",
    "abstention_correct",
)
_ARMS = ("lexical", "hybrid", "matched", "multihop")
_NONLEXICAL_ARMS = ("hybrid", "matched", "multihop")
_MAX_CANDIDATE_QUOTA = 512
_MAX_LEXICAL_EXECUTIONS = 8


def official_shape_fixture() -> list[dict]:
    """Small deterministic LoCoMo-shaped conversations with multi-turn evidence."""
    return [
        {
            "sample_id": "frozen-conversation-alpha",
            "conversation": {
                "speaker_a": "Casey",
                "speaker_b": "Jordan",
                "session_1_date_time": "1:00 pm on 2 May, 2023",
                "session_1": [
                    {"dia_id": "D1:1", "speaker": "Casey", "text": "I left the blue notebook in the cedar cabinet."},
                    {"dia_id": "D1:2", "speaker": "Jordan", "text": "The cedar cabinet is in the upstairs study."},
                    {"dia_id": "D1:3", "speaker": "Casey", "text": "I also packed the brass compass."},
                ],
            },
            "qa": [
                {
                    "question": "Where did Casey leave the blue notebook?",
                    "answer": "the upstairs study",
                    "evidence": ["D1:1", "D1:2"],
                    "category": 2,
                },
                {
                    "question": "What did Casey pack?",
                    "answer": "the brass compass",
                    "evidence": ["D1:3"],
                    "category": 1,
                },
                {
                    "question": "Which room held the missing photograph?",
                    "answer": "the archive room",
                    "evidence": ["D99:1"],
                    "category": 2,
                },
            ],
        },
        {
            "sample_id": "frozen-conversation-beta",
            "conversation": {
                "speaker_a": "Morgan",
                "speaker_b": "Riley",
                "session_1": [
                    {"dia_id": "D1:1", "speaker": "Morgan", "text": "I mailed the postcard on Friday."},
                ],
            },
            "qa": [
                {
                    "question": "What did Morgan mail?",
                    "answer": "a postcard",
                    "evidence": ["D1:1"],
                    "category": 1,
                },
            ],
        },
    ]


def assert_count_triplet(test: unittest.TestCase, value: object, expected_total: int) -> None:
    test.assertIsInstance(value, dict)
    assert isinstance(value, dict)
    test.assertEqual(set(value), {"true", "scored", "excluded"})
    for key in ("true", "scored", "excluded"):
        test.assertIsInstance(value[key], int)
        test.assertGreaterEqual(value[key], 0)
    test.assertLessEqual(value["true"], value["scored"])
    test.assertEqual(value["scored"] + value["excluded"], expected_total)


def run_cli(args: list[str]) -> tuple[int, str]:
    """Run the small-output evaluator with output spooled outside memory."""
    with tempfile.TemporaryFile(mode="w+b") as stdout_log, tempfile.TemporaryFile(mode="w+b") as stderr_log:
        completed = subprocess.run(
            args,
            cwd=ROOT,
            stdout=stdout_log,
            stderr=stderr_log,
            timeout=30,
            check=False,
        )
        stderr_log.seek(0)
        stderr = stderr_log.read(4096).decode("utf-8", errors="replace")
    return completed.returncode, stderr


class MultiHopEvidenceEvaluationAcceptanceTests(unittest.TestCase):
    def test_cli_emits_paired_resource_matched_evidence_contract(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zmem-multihop-eval-") as scratch:
            scratch_path = Path(scratch)
            input_path = scratch_path / "official-shape.json"
            report_path = scratch_path / "multihop-report.json"
            legacy_path = scratch_path / "legacy-report.json"
            input_path.write_text(json.dumps(official_shape_fixture()), encoding="utf-8")

            common_args = [sys.executable, str(EVALUATOR), "--input", str(input_path)]
            returncode, stderr = run_cli(
                [*common_args, "--out", str(report_path), "--compare-multihop", "--top-k", "5", "--token-budget", "512"],
            )
            self.assertEqual(
                returncode,
                0,
                msg=f"multi-hop evaluator failed: {stderr[-2000:]}",
            )
            self.assertTrue(report_path.is_file(), "CLI must write its report to --out")
            report = json.loads(report_path.read_text(encoding="utf-8"))

            # The opt-in comparison mode must leave the established CLI report
            # available when the new flag is absent.
            legacy_returncode, legacy_stderr = run_cli(
                [*common_args, "--out", str(legacy_path)],
            )
            self.assertEqual(legacy_returncode, 0, msg=f"legacy evaluator failed: {legacy_stderr[-2000:]}")
            self.assertTrue(legacy_path.is_file())
            legacy_report = json.loads(legacy_path.read_text(encoding="utf-8"))
            self.assertTrue({"items", "counts", "categories", "corpus", "scoring", "retrieval"} <= set(legacy_report))
            self.assertNotIn("arms", legacy_report)
            self.assertEqual(legacy_report["retrieval"]["mode"], "lexical+entity")

        arms = report["arms"]
        self.assertEqual(set(arms), set(_ARMS))
        self.assertEqual(report["top_k"], 5)
        self.assertEqual(report["token_budget"], 512)

        for name in _ARMS:
            arm = arms[name]
            self.assertEqual(arm["top_k"], 5, f"{name} must use the same top-k")
            self.assertEqual(arm["token_budget"], 512, f"{name} must use the same token budget")
            self.assertEqual(set(arm["counts"]), set(_SCORES))
            for metric in _SCORES:
                assert_count_triplet(self, arm["counts"][metric], expected_total=4)

            # Answers are intentionally present in the source fixture but no
            # response file is supplied, so retrieval scoring cannot imply an
            # answer-generation result.
            self.assertEqual(arm["counts"]["answer_correct"]["scored"], 0)
            self.assertEqual(arm["counts"]["abstained"]["scored"], 0)
            self.assertEqual(arm["counts"]["abstention_correct"]["scored"], 0)

            for stage in ("candidate_complete", "rendered_complete"):
                assert_count_triplet(self, arm[stage], expected_total=4)

            latency = arm["latency_ms"]
            self.assertEqual(set(latency), {"p50", "p95"})
            for percentile in ("p50", "p95"):
                value = latency[percentile]
                if value is not None:
                    self.assertIsInstance(value, (int, float))
                    self.assertTrue(math.isfinite(value))
                    self.assertGreaterEqual(value, 0)

            if arm.get("status", "available") == "unavailable":
                reason = arm.get("unavailable_reason")
                self.assertIsInstance(reason, str)
                self.assertTrue(reason.strip())
                continue

            resources = arm["resources"]
            self.assertEqual(
                set(resources),
                {"candidate_quota", "lexical_executions", "candidate_peak", "rendered_peak_tokens"},
            )
            for field in resources:
                self.assertIsInstance(resources[field], int)
                self.assertGreaterEqual(resources[field], 0)
            self.assertLessEqual(resources["candidate_quota"], _MAX_CANDIDATE_QUOTA)
            self.assertLessEqual(resources["lexical_executions"], _MAX_LEXICAL_EXECUTIONS)
            self.assertLessEqual(resources["candidate_peak"], resources["candidate_quota"])
            self.assertLessEqual(resources["rendered_peak_tokens"], 512)

            if name in _NONLEXICAL_ARMS:
                paired = arm["paired_vs_lexical"]
                self.assertIsInstance(paired, dict)
                self.assertTrue(paired, "available nonlexical arms need paired gains/losses vs lexical")
                for metric, flips in paired.items():
                    self.assertIsInstance(metric, str)
                    self.assertEqual(
                        set(flips),
                        {"beneficial", "harmful", "beneficial_ids", "harmful_ids", "compared"},
                    )
                    for field in ("beneficial", "harmful", "compared"):
                        self.assertIsInstance(flips[field], int)
                        self.assertGreaterEqual(flips[field], 0)
                    self.assertLessEqual(flips["beneficial"] + flips["harmful"], flips["compared"])
                    self.assertEqual(len(flips["beneficial_ids"]), flips["beneficial"])
                    self.assertEqual(len(flips["harmful_ids"]), flips["harmful"])

        paired_by_category = report["paired_by_category"]
        self.assertIsInstance(paired_by_category, dict)
        self.assertTrue(paired_by_category)
        for category, comparisons in paired_by_category.items():
            self.assertIsInstance(category, str)
            self.assertEqual(set(comparisons), set(_NONLEXICAL_ARMS))
            for arm_name, metrics in comparisons.items():
                if arms[arm_name].get("status", "available") == "unavailable":
                    continue
                self.assertIsInstance(metrics, dict)
                self.assertTrue(metrics)
                for flips in metrics.values():
                    self.assertEqual(
                        set(flips),
                        {"beneficial", "harmful", "beneficial_ids", "harmful_ids", "compared"},
                    )
                    self.assertGreaterEqual(flips["beneficial"], 0)
                    self.assertGreaterEqual(flips["harmful"], 0)
                    self.assertLessEqual(flips["beneficial"] + flips["harmful"], flips["compared"])

        if all(arms[name].get("status", "available") == "available" for name in ("matched", "multihop")):
            self.assertEqual(
                arms["matched"]["resources"]["candidate_quota"],
                arms["multihop"]["resources"]["candidate_quota"],
            )
            self.assertEqual(
                arms["matched"]["resources"]["lexical_executions"],
                arms["multihop"]["resources"]["lexical_executions"],
            )

        # At least one multi-hop query must survive the evidence-complete
        # denominator; the unresolved reference is excluded from strict-all.
        multihop = arms["multihop"]["counts"]
        self.assertGreater(multihop["evidence_all_known"]["scored"], 0)
        self.assertEqual(multihop["evidence_all"]["excluded"], 1)

        # Missing optional native assets must be reported honestly without
        # removing the hybrid arm from the comparison contract.
        self.assertIn(arms["hybrid"].get("status", "available"), {"available", "unavailable"})


if __name__ == "__main__":
    unittest.main()
