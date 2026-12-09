"""Supplemental regressions for the LoCoMo comparison feedback. """

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import eval_locomo, eval_locomo_store  # noqa: E402


def _explicit_two_part_fixture() -> list[dict]:
    return [
        {
            "sample_id": "comparison-explicit-two-part",
            "conversation": {
                "speaker_a": "Casey",
                "speaker_b": "Jordan",
                "session_1_date_time": "1:00 pm on 2 May, 2023",
                "session_1": [
                    {
                        "dia_id": "D1:1",
                        "speaker": "Casey",
                        "text": "ROUTE-417 is stored in the cedar cabinet.",
                    },
                    {
                        "dia_id": "D1:2",
                        "speaker": "Jordan",
                        "text": "Jordan approves BATCH-502.",
                    },
                ],
            },
            "qa": [
                {
                    "question": "Where is ROUTE-417 stored, and who approves BATCH-502?",
                    "answer": "the cedar cabinet; Jordan",
                    "evidence": ["D1:1", "D1:2"],
                    "category": 2,
                },
            ],
        },
    ]


class LocomoComparisonFeedbackTests(unittest.TestCase):
    def test_explicit_two_part_question_gets_both_sources_in_four_arm_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zmem-comparison-feedback-") as scratch:
            scratch_path = Path(scratch)
            input_path = scratch_path / "explicit-two-part.json"
            report_path = scratch_path / "comparison.json"
            input_path.write_text(json.dumps(_explicit_two_part_fixture()), encoding="utf-8")

            stderr = io.StringIO()
            stdout = io.StringIO()
            argv = [
                str(ROOT / "scripts" / "eval_locomo.py"),
                "--input", str(input_path),
                "--out", str(report_path),
                "--compare-multihop",
                "--top-k", "2",
                "--token-budget", "512",
            ]
            with patch.object(sys, "argv", argv), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                returncode = eval_locomo.main()

            self.assertEqual(returncode, 0, msg=stderr.getvalue())
            report = json.loads(report_path.read_text(encoding="utf-8"))
            arms = report["arms"]
            self.assertEqual(set(arms), {"lexical", "hybrid", "matched", "multihop"})
            # Issue #558: without --model-dir the hybrid arm defaults to the
            # registered artifact-free fake profile, so the hermetic run now
            # executes all four arms instead of degrading hybrid to
            # unavailable (executed identity reported per arm).
            self.assertEqual(arms["hybrid"]["status"], "available")
            self.assertEqual(arms["hybrid"]["embedding_profile"], "fake")
            self.assertIsNone(arms["hybrid"].get("unavailable_reason"))
            self.assertEqual(arms["multihop"]["status"], "available")
            # The one gold row requires both distinct dialogue turns, so a true
            # strict evidence score demonstrates that both parts were retrieved.
            self.assertEqual(arms["multihop"]["top_k_counts"]["evidence_all_known"]["true"], 1)
            self.assertEqual(arms["multihop"]["rendered_counts"]["evidence_all_known"]["true"], 1)

    def test_worker_timeout_is_a_controlled_cli_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zmem-comparison-timeout-") as scratch:
            scratch_path = Path(scratch)
            input_path = scratch_path / "explicit-two-part.json"
            report_path = scratch_path / "comparison.json"
            input_path.write_text(json.dumps(_explicit_two_part_fixture()), encoding="utf-8")
            stderr = io.StringIO()
            argv = [
                str(ROOT / "scripts" / "eval_locomo.py"),
                "--input", str(input_path),
                "--out", str(report_path),
                "--compare-multihop",
                "--token-budget", "512",
            ]
            timeout = eval_locomo_store.subprocess.TimeoutExpired(cmd="comparison-worker", timeout=300)
            with (
                patch.object(sys, "argv", argv),
                patch("scripts.eval_locomo_store.subprocess.run", side_effect=timeout) as run_mock,
                contextlib.redirect_stderr(stderr),
            ):
                returncode = eval_locomo.main()

            self.assertEqual(returncode, 2)
            self.assertEqual(run_mock.call_count, 1)
            self.assertIn("LoCoMo lexical comparison worker timed out after 300 seconds", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())
            self.assertFalse(report_path.exists())


if __name__ == "__main__":
    unittest.main()
