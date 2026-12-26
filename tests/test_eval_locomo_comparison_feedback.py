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
    def test_latency_definition_distinguishes_trivial_and_attempted_scoring(self) -> None:
        ids = ("q1", "q2")
        questions = [
            {"id": key, "category": 1, "evidence_ids": ["turn"], "missing_evidence_ids": []}
            for key in ids
        ]
        queries = [
            {"id": key, "namespace": "project:test", "question": "What happened?"}
            for key in ids
        ]
        answers = [{"id": key, "answer": "answer"} for key in ids]
        base_result = {
            "status": "available",
            "observations": [
                {"id": key, "rendered_ids": ["turn"], "reranked_ids": ["turn"]}
                for key in ids
            ],
            "resources": {},
            "latency_samples_ms": [12.0, 12.0],
        }
        for status, reason, samples, claims_scoring in (
            ("executed", "trivial", [0.0, 0.0], False),
            ("executed", "applied", [0.0, 2.0], True),
            ("partial", "partial-coverage", [0.0, 2.0], True),
            ("not-run", None, [], False),
        ):
            with self.subTest(status=status, reason=reason):
                hybrid_result = {
                    **base_result,
                    "rerank_status": status,
                    "rerank_reason": reason,
                    "rerank_latency_samples_ms": samples,
                }

                def worker(*args, arm, **kwargs):
                    return hybrid_result if arm == "hybrid" else base_result

                with patch.object(eval_locomo, "retrieve_comparison_arm", side_effect=worker):
                    _, arms, _ = eval_locomo._comparison_report(
                        [], questions, answers, queries,
                        top_k=1, token_budget=512, responses={}, model_dir=None, rerank=True,
                    )
                self.assertEqual(
                    "includes the reranker scoring call" in arms["hybrid"]["latency_definition"],
                    claims_scoring,
                )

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
            # The fake profile is placeholder vectors, not a semantic ranking.
            self.assertIs(arms["hybrid"]["semantic"], False)
            self.assertIs(arms["lexical"]["semantic"], False)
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

    def _run_main_expecting_error(self, extra: list[str]) -> str:
        with tempfile.TemporaryDirectory(prefix="zmem-comparison-flags-") as scratch:
            scratch_path = Path(scratch)
            input_path = scratch_path / "explicit-two-part.json"
            input_path.write_text(json.dumps(_explicit_two_part_fixture()), encoding="utf-8")
            argv = [
                str(ROOT / "scripts" / "eval_locomo.py"),
                "--input", str(input_path),
                "--out", str(scratch_path / "report.json"),
                *extra,
            ]
            stderr = io.StringIO()
            with (
                patch.object(sys, "argv", argv),
                patch("scripts.eval_locomo_store.subprocess.run") as run_mock,
                contextlib.redirect_stderr(stderr),
            ):
                returncode = eval_locomo.main()
            self.assertEqual(returncode, 2, msg=stderr.getvalue())
            run_mock.assert_not_called()
            self.assertFalse((scratch_path / "report.json").exists())
            return stderr.getvalue()

    def test_rerank_and_profile_require_compare_multihop(self) -> None:
        for extra in (["--rerank"], ["--embedding-profile", "fake"]):
            message = self._run_main_expecting_error(extra)
            self.assertIn("require --compare-multihop", message)

    def test_unknown_embedding_profile_is_rejected_in_the_parent(self) -> None:
        message = self._run_main_expecting_error(
            ["--compare-multihop", "--embedding-profile", "no-such-profile"])
        self.assertIn("unknown embedding profile", message)

    def test_provider_token_env_names_parse_like_the_provider_loader(self) -> None:
        """A UTF-8 BOM config (accepted by managed_provider) still yields its
        token_env names; an oversize config yields none."""
        with tempfile.TemporaryDirectory(prefix="zmem-comparison-bom-") as scratch:
            config = Path(scratch) / "provider.json"
            config.write_bytes(b"\xef\xbb\xbf" + json.dumps({
                "version": 1,
                "embedding": {"backend": {"token_env": "ZMEM_BOM_EMBED"}},
                "reranking": {"backend": {"token_env": "ZMEM_BOM_RERANK"}},
            }).encode("utf-8"))
            self.assertEqual(
                sorted(eval_locomo_store._provider_token_env_names(str(config))),
                ["ZMEM_BOM_EMBED", "ZMEM_BOM_RERANK"])
            # Valid JSON that names a token but exceeds the 32768-byte bound,
            # so only the size guard (not a parse failure) can empty it.
            config.write_bytes(json.dumps({
                "version": 1,
                "pad": "x" * 32768,
                "embedding": {"backend": {"token_env": "ZMEM_BOM_EMBED"}},
            }).encode("utf-8"))
            self.assertEqual(
                eval_locomo_store._provider_token_env_names(str(config)), [])

    def test_provider_token_env_survives_the_zmem_env_strip(self) -> None:
        """A ZMEM_-prefixed token_env named by the provider config is carried
        into the child environment; unrelated ZMEM_ variables are not."""
        with tempfile.TemporaryDirectory(prefix="zmem-comparison-token-") as scratch:
            config = Path(scratch) / "provider.json"
            config.write_text(json.dumps({
                "version": 1,
                "embedding": {"backend": {"device": "remote",
                                          "token_env": "ZMEM_TEST_EMBED_TOKEN"},
                              "fallback": None},
                "reranking": {"backend": {"device": "remote",
                                          "token_env": "ZMEM_TEST_RERANK_TOKEN"},
                              "fallback": None},
            }), encoding="utf-8")
            names = eval_locomo_store._provider_token_env_names(str(config))
            self.assertEqual(
                sorted(names), ["ZMEM_TEST_EMBED_TOKEN", "ZMEM_TEST_RERANK_TOKEN"])
            self.assertEqual(
                eval_locomo_store._provider_token_env_names(str(config) + ".missing"), [])
            probe = (
                "import os, sys, json\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from importlib.abc import MetaPathFinder\n"
                "class Seen(Exception): pass\n"
                "class Finder(MetaPathFinder):\n"
                "    def find_spec(self, name, path, target=None):\n"
                "        if name == 'embed_profiles':\n"
                "            raise Seen(json.dumps([os.environ.get('ZMEM_TEST_EMBED_TOKEN'),\n"
                "                os.environ.get('ZMEM_TEST_RERANK_TOKEN'),\n"
                "                os.environ.get('ZMEM_UNRELATED')]))\n"
                "sys.meta_path.insert(0, Finder())\n"
                "from scripts import eval_locomo_store as store\n"
                "try:\n"
                "    store.retrieve([], [], 5, comparison_arm='hybrid', token_budget=512,\n"
                "                   embedding_profile='managed', rerank=True)\n"
                "except Seen as exc:\n"
                "    print('SEEN' + str(exc))\n"
                "print('AFTER' + json.dumps([os.environ.get('ZMEM_TEST_EMBED_TOKEN'),\n"
                "    os.environ.get('ZMEM_UNRELATED')]))\n"
            )
            import os
            import subprocess

            env = dict(os.environ, ZMEM_PROVIDER_CONFIG=str(config),
                       ZMEM_TEST_EMBED_TOKEN="embed-secret",
                       ZMEM_TEST_RERANK_TOKEN="rerank-secret",
                       ZMEM_UNRELATED="x", PYTHONUTF8="1")
            done = subprocess.run(
                [sys.executable, "-c", probe, str(ROOT)], capture_output=True,
                text=True, timeout=120, env=env, cwd=str(ROOT))
            self.assertIn('SEEN["embed-secret", "rerank-secret", null]',
                          done.stdout, msg=done.stderr[-400:])
            # The caller's environment is restored afterwards: ZMEM_UNRELATED
            # was stripped for the child and only the finally block's restore
            # brings it back.
            self.assertIn('AFTER["embed-secret", "x"]', done.stdout,
                          msg=done.stderr[-400:])


if __name__ == "__main__":
    unittest.main()
