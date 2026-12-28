"""Regression checks for issue #661's comparison and census surfaces."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)
from test_rerank_comparison_arm import (  # noqa: E402
    TOKEN_ENV, _Base, _Stub, _corpus_and_queries, _write_config,
)

import eval_locomo_store as els  # noqa: E402
import storelib.cli as cli  # noqa: E402


class Issue661RerankTest(_Base):
    def _run(self, history, queries, top_k, *, dead=False):
        stub = _Stub(dead=dead)
        self.addCleanup(stub.stop)
        _, path = _write_config(self.scratch, stub.url)
        os.environ["ZMEM_PROVIDER_CONFIG"] = str(path)
        os.environ[TOKEN_ENV] = "rr-stub-secret"
        result = els.retrieve_comparison_arm(
            history, queries, top_k=top_k, token_budget=400,
            arm="hybrid", embedding_profile="fake", rerank=True,
        )
        self.assertEqual(result.get("status"), "available", result)
        self.assertIs(result.get("rerank_enabled"), True, result)
        return result

    def test_all_trivial_coverage(self):
        history, queries, _ = _corpus_and_queries()
        result = self._run(history, queries, top_k=1)
        observations = result["observations"]
        self.assertEqual(len(observations), len(queries))
        self.assertTrue(all(len(o["rendered_ids"]) < 2 for o in observations))
        self.assertTrue(any(o["rendered_ids"] for o in observations))
        self.assertEqual(result.get("rerank_status"), "executed", "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_covered_queries"), len(queries), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_total_queries"), len(queries), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(set(result["rerank_query_reasons"].values()), {"trivial"}, "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_reason"), "trivial", "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_scored"), 0, "ISSUE661_AC1_TRIVIAL")
        self.assertIsNone(result.get("reranker"), "ISSUE661_AC1_TRIVIAL")
        for obs in observations:
            self.assertEqual(obs.get("reranked_ids"), obs["rendered_ids"], "ISSUE661_AC1_TRIVIAL")

    def test_mixed_trivial_coverage(self):
        history, queries, _ = _corpus_and_queries()
        history.append({"id": "55555555-5555-4555-8555-555555555555",
                        "namespace": "project:single", "speaker": "Alice",
                        "text": "unique single planning note"})
        queries.append({"id": "aaaa3333-3333-4333-8333-333333333333",
                        "namespace": "project:single", "question": "unique single planning"})
        result = self._run(history, queries, top_k=3)
        observations = result["observations"]
        trivial = [o for o in observations if len(o["rendered_ids"]) < 2]
        scored = [o for o in observations if len(o["rendered_ids"]) >= 2]
        self.assertTrue(trivial and scored, observations)
        self.assertEqual(result.get("rerank_status"), "executed", "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_covered_queries"), len(queries), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_total_queries"), len(queries), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_reason"), "applied", "ISSUE661_AC1_TRIVIAL")
        self.assertIsNotNone(result.get("reranker"), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(result.get("rerank_scored"),
                         sum(len(o["rendered_ids"]) for o in scored), "ISSUE661_AC1_TRIVIAL")
        for obs in trivial:
            self.assertEqual(result["rerank_query_reasons"][obs["id"]], "trivial", "ISSUE661_AC1_TRIVIAL")
            self.assertEqual(obs.get("reranked_ids"), obs["rendered_ids"], "ISSUE661_AC1_TRIVIAL")
        for obs in scored:
            self.assertEqual(result["rerank_query_reasons"][obs["id"]], "applied", "ISSUE661_AC1_TRIVIAL")
        failed = self._run(history, queries, top_k=3, dead=True)
        failed_obs = failed["observations"]
        self.assertTrue(any(len(o["rendered_ids"]) < 2 for o in failed_obs))
        self.assertTrue(any(len(o["rendered_ids"]) >= 2 for o in failed_obs))
        self.assertEqual(failed.get("rerank_status"), "partial", "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(failed.get("rerank_reason"), "partial-coverage", "ISSUE661_AC1_TRIVIAL")
        self.assertIsNone(failed.get("reranker"), "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(failed.get("rerank_scored"), 0, "ISSUE661_AC1_TRIVIAL")
        self.assertEqual(failed.get("rerank_covered_queries"),
                         sum(len(o["rendered_ids"]) < 2 for o in failed_obs), "ISSUE661_AC1_TRIVIAL")
        for obs in failed_obs:
            reason = failed["rerank_query_reasons"][obs["id"]]
            if len(obs["rendered_ids"]) < 2:
                self.assertEqual(reason, "trivial", "ISSUE661_AC1_TRIVIAL")
            else:
                self.assertNotEqual(reason, "applied", "ISSUE661_AC1_TRIVIAL")

    def test_early_unavailable_state(self):
        def worker(requested, model_dir=None):
            history, queries, _ = _corpus_and_queries() if model_dir else ([], [], {})
            payload = {"history": history, "queries": queries, "top_k": 3,
                       "arm": "hybrid", "token_budget": 400,
                       "model_dir": model_dir, "embedding_profile": "minilm", "rerank": requested}
            input_path = self.scratch / "worker-input.json"
            output_path = self.scratch / "worker-output.json"
            input_path.write_text(json.dumps(payload), encoding="utf-8")
            with output_path.open("wb") as output:
                completed = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", str(els.__file__),
                     "--comparison-worker", str(input_path)],
                    stdout=output, stderr=subprocess.DEVNULL, timeout=15, check=False,
                )
            self.assertEqual(completed.returncode, 0)
            self.assertLessEqual(output_path.stat().st_size, 8 * 1024 * 1024)
            result = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertIsInstance(result, dict)
            return result

        for requested in (True, False):
            calls = (
                ("wrapper", lambda: els.retrieve_comparison_arm(
                    [], [], 3, 400, arm="hybrid", embedding_profile="minilm", rerank=requested)),
                ("worker", lambda: worker(requested)),
                ("worker-missing-model", lambda: worker(requested, str(self.scratch / "missing-model"))),
            )
            for name, call in calls:
                with self.subTest(surface=name, requested=requested):
                    result = call()
                    self.assertEqual(result.get("status"), "unavailable", result)
                    if name == "worker-missing-model":
                        self.assertIn("configured embedding model unavailable", result.get("unavailable_reason", ""), result)
                    self.assertEqual((result.get("rerank_requested"), result.get("rerank_enabled"),
                                      result.get("rerank_status")),
                                     (requested, False, "not-run" if requested else None),
                                     "ISSUE661_AC4_UNAVAILABLE")


class _ProbeFailureConnection(sqlite3.Connection):
    def execute(self, sql, *args, **kwargs):
        if "sqlite_master" in sql.lower() and "memory_vec" in sql.lower():
            raise sqlite3.OperationalError("injected sqlite failure")
        return super().execute(sql, *args, **kwargs)


class Issue661ReembedTest(unittest.TestCase):
    def test_declaration_probe_error(self):
        # Inject the declaration-query failure on a real SQLite connection
        # before the census can run.
        for as_json in (False, True):
            with self.subTest(as_json=as_json):
                conn = sqlite3.connect(":memory:", factory=_ProbeFailureConnection)
                self.addCleanup(conn.close)
                conn.row_factory = sqlite3.Row
                conn.execute("CREATE TABLE memory (id TEXT, embedding_model TEXT, embedding BLOB, superseded_at TEXT)")
                conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
                class Handle:
                    def __init__(self, connection):
                        self.conn = connection
                    def close(self):
                        pass
                stdout, stderr = io.StringIO(), io.StringIO()
                argv = ["store.py", "reembed", "--check"] + (["--json"] if as_json else [])
                with patch.object(sys, "argv", argv), \
                     patch.object(cli, "open_readonly_store", return_value=conn), \
                     patch.object(cli, "open_readonly_snapshot", return_value=Handle(conn)), \
                     patch.object(cli, "assert_store_schema_compatible"), \
                     patch.object(cli, "load_vec_extension"), \
                     redirect_stdout(stdout), redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as exit_result:
                        cli.main()
                self.assertEqual(exit_result.exception.code, 2, "ISSUE661_AC2_PROBE")
                output = stdout.getvalue() if as_json else stderr.getvalue()
                if as_json:
                    response = json.loads(output)
                    self.assertEqual(response.get("status"), "unavailable", "ISSUE661_AC2_PROBE")
                    output = response.get("reason", "")
                self.assertIn("declar", output.lower(), "ISSUE661_AC2_PROBE")
                self.assertIn("injected sqlite failure", output, "ISSUE661_AC2_PROBE")
                self.assertNotIn("native_index_absent", stdout.getvalue(), "ISSUE661_AC2_PROBE")


if __name__ == "__main__":
    unittest.main()
