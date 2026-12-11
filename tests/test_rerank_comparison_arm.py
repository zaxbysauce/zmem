"""Issue #558 AC3 rerank comparison arm (owner in-scope ruling 2026-12-10).

Exercises the restored rerank lane end to end against a REAL enrolled
loopback reranker backend whose scores REVERSE the rendered order (so the
reranked outcome is measurably different from the production rendered
ordering), plus truthful execution-state labels (R8): requested vs enabled
vs executed vs unavailable vs not-run. Generic-CI safe: the embedding lane
is the artifact-free fake profile, the reranker backend is a stdlib HTTP
stub, no numpy/tokenizers.
"""
import _store_guard  # noqa: F401  (import runs the guard)
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "skills" / "memory" / "scripts"))

TOKEN_ENV = "ZMEM558_RR_TOKEN"


def _space(family, revision):
    return {
        "revision": revision,
        "model_sha256": "a" * 64,
        "tokenizer_sha256": "b" * 64,
        "dimensions": 1 if family == "reranking" else 4,
        "max_tokens": 128,
        "pooling": "logit" if family == "reranking" else "mean",
        "normalization": "none" if family == "reranking" else "l2",
        "query_instruction": "",
        "document_instruction": "",
    }


class _Stub:
    """Kind-aware enrolled loopback backend: fixed vectors for embedding
    kinds; rerank scores derived from the document text so the beta note
    outranks the alpha notes (the reversal the assertions need)."""

    def __init__(self, dead=False):
        self.hits = {"rerank": 0}
        stub = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = {}
                kind = payload.get("kind", "query")
                inputs = payload.get("inputs") or []
                if kind == "rerank":
                    stub.hits["rerank"] = stub.hits.get("rerank", 0) + 1
                    # Query-independent discriminator: note two/four score
                    # high regardless of the query, so the reranked order
                    # provably differs from the rendered order whenever the
                    # rendered set holds two differently-scored rows.
                    outputs = [1.0 if ("two" in pair[1] or "four" in pair[1])
                               else 0.0 for pair in inputs]
                else:
                    outputs = [[0.5] * 4 for _ in range(max(1, len(inputs)))]
                body = json.dumps({
                    "space": payload.get("space"),
                    "request_id": payload.get("request_id"),
                    "outputs": outputs,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except Exception:
                    pass

            def log_message(self, *args):
                pass

        if dead:
            # A bound-then-closed port: config parses, every request refuses.
            probe = socket.socket()
            probe.bind(("127.0.0.1", 0))
            self.url = f"http://127.0.0.1:{probe.getsockname()[1]}/backend"
            probe.close()
            self.httpd = None
            return
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        host, port = self.httpd.server_address
        self.url = f"http://{host}:{port}/backend"

    def stop(self):
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


def _write_config(scratch, stub_url):
    import managed_provider as mp

    mp._load_config.cache_clear()
    rr = _space("reranking", "rr-stub-logit-v1")
    emb = _space("embedding", "rr-stub-emb-v1")
    rr_obj = mp.ModelSpace(
        "reranking", rr["revision"], rr["model_sha256"], rr["tokenizer_sha256"],
        rr["dimensions"], rr["max_tokens"], rr["pooling"], rr["normalization"],
        rr["query_instruction"], rr["document_instruction"])
    emb_obj = mp.ModelSpace(
        "embedding", emb["revision"], emb["model_sha256"], emb["tokenizer_sha256"],
        emb["dimensions"], emb["max_tokens"], emb["pooling"], emb["normalization"],
        emb["query_instruction"], emb["document_instruction"])
    rr_fixture = {
        "space": rr_obj.identity,
        "reference": "issue-558 rerank-arm known-answer fixture",
        # Matches the stub's live scoring rule (two/four -> 1.0, else 0.0).
        "rerank": {"inputs": [["q", "note two"], ["q", "note one"]],
                   "outputs": [1.0, 0.0]},
    }
    emb_fixture = {
        "space": emb_obj.identity,
        "reference": "issue-558 rerank-arm embedding stanza",
        "query": {"inputs": ["q one", "q two"], "outputs": [[0.5] * 4] * 2},
        "document": {"inputs": ["d one", "d two"], "outputs": [[0.5] * 4] * 2},
    }
    rr_path = scratch / "rr-enrollment.json"
    rr_bytes = json.dumps(rr_fixture).encode("utf-8")
    rr_path.write_bytes(rr_bytes)
    emb_path = scratch / "emb-enrollment.json"
    emb_bytes = json.dumps(emb_fixture).encode("utf-8")
    emb_path.write_bytes(emb_bytes)
    config = {
        "version": 1,
        "embedding": {
            "space": emb,
            "backend": {
                "device": "remote", "url": stub_url,
                "token_env": TOKEN_ENV, "ca_file": None,
                "allow_private_http": True, "timeout_ms": 10000,
            },
            "fallback": None,
            "fixture_path": str(emb_path),
            "fixture_sha256": hashlib.sha256(emb_bytes).hexdigest(),
        },
        "reranking": {
            "space": rr,
            "backend": {
                "device": "remote", "url": stub_url,
                "token_env": TOKEN_ENV, "ca_file": None,
                "allow_private_http": True, "timeout_ms": 10000,
            },
            "fallback": None,
            "fixture_path": str(rr_path),
            "fixture_sha256": hashlib.sha256(rr_bytes).hexdigest(),
        },
    }
    config_path = scratch / "provider.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return rr_obj, config_path


def _corpus_and_queries():
    history = [
        {"id": "11111111-1111-4111-8111-111111111111", "namespace": "project:rr",
         "speaker": "Alice", "text": "alpha planning note one"},
        {"id": "22222222-2222-4222-8222-222222222222", "namespace": "project:rr",
         "speaker": "Alice", "text": "alpha planning note two"},
        {"id": "33333333-3333-4333-8333-333333333333", "namespace": "project:rr",
         "speaker": "Bob", "text": "beta review note three"},
        {"id": "44444444-4444-4444-8444-444444444444", "namespace": "project:rr",
         "speaker": "Bob", "text": "beta review note four"},
    ]
    queries = [
        {"id": "aaaa1111-1111-4111-8111-111111111111", "question": "alpha planning",
         "namespace": "project:rr"},
        {"id": "aaaa2222-2222-4222-8222-222222222222", "question": "beta review",
         "namespace": "project:rr"},
    ]
    content_by_id = {t["id"]: t["text"] for t in history}
    return history, queries, content_by_id


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="zmem-558-rr-")
        self.scratch = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in
                       ("ZMEM_PROVIDER_CONFIG", TOKEN_ENV,
                        "ZMEM_STORE", "ZMEM_DATA", "ZMEM_EMBED_PROFILE")}

    def tearDown(self):
        import managed_provider as mp

        mp._load_config.cache_clear()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()


class RerankerDescriptorTest(_Base):
    def test_descriptor_configured_and_none(self):
        stub = _Stub()
        try:
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(
                _write_config(self.scratch, stub.url)[1])
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import managed_provider as mp

            desc = mp.reranker_descriptor()
            self.assertIsNotNone(desc)
            self.assertEqual(desc["revision"], "rr-stub-logit-v1")
            self.assertEqual(set(desc), {"marker", "revision", "max_tokens"})
            config_path = Path(os.environ["ZMEM_PROVIDER_CONFIG"])
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config["reranking"] = None
            config_path.write_text(json.dumps(config), encoding="utf-8")
            mp._load_config.cache_clear()
            self.assertIsNone(mp.reranker_descriptor())
        finally:
            stub.stop()


class RerankComparisonArmTest(_Base):
    def test_rerank_arm_scores_and_compares(self):
        stub = _Stub()
        try:
            marker, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import eval_locomo_store as els

            history, queries, content_by_id = _corpus_and_queries()
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="hybrid", model_dir=None, embedding_profile="fake",
                rerank=True)
            self.assertEqual(result.get("status"), "available",
                             result.get("unavailable_reason"))
            self.assertIs(result.get("rerank_requested"), True)
            self.assertIs(result.get("rerank_enabled"), True)
            self.assertEqual(result.get("rerank_status"), "executed")
            self.assertEqual(result.get("rerank_reason"), "applied")
            self.assertEqual(result.get("rerank_covered_queries"),
                             result.get("rerank_total_queries"))
            self.assertEqual(set(result.get("rerank_query_reasons").values()),
                             {"applied"})
            executed = result.get("reranker")
            self.assertIsNotNone(executed)
            self.assertEqual(executed["marker"], marker.marker)
            self.assertEqual(result.get("reranker_configured"), executed)
            self.assertGreater(result.get("rerank_scored") or 0, 0)
            samples = result.get("rerank_latency_samples_ms") or []
            self.assertTrue(samples and all(s > 0 for s in samples))
            # R7: the reranked ordering differs from the rendered ordering
            # and leads with the stub's high-scored note (two/four).
            reranked_by_query = {o["id"]: o.get("reranked_ids")
                                 for o in result.get("observations", [])}
            flipped = 0
            for obs in result.get("observations", []):
                reranked = obs.get("reranked_ids") or []
                rendered = obs.get("rendered_ids") or []
                if not reranked:
                    continue
                if reranked != rendered:
                    flipped += 1
                self.assertIn(("two" in content_by_id[reranked[0]])
                              or ("four" in content_by_id[reranked[0]]), (True,))
            self.assertGreater(flipped, 0)
            self.assertGreater(stub.hits.get("rerank", 0), 0)
        finally:
            stub.stop()

    def test_control_arm_without_rerank(self):
        stub = _Stub()
        try:
            _, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import eval_locomo_store as els

            history, queries, _ = _corpus_and_queries()
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="hybrid", model_dir=None, embedding_profile="fake")
            self.assertEqual(result.get("status"), "available")
            self.assertIs(result.get("rerank_requested"), False)
            self.assertIs(result.get("rerank_enabled"), False)
            self.assertIsNone(result.get("rerank_status"))
            self.assertIsNone(result.get("reranker"))
            self.assertIsNone(result.get("reranker_configured"))
            self.assertEqual(result.get("rerank_scored"), 0)
        finally:
            stub.stop()

    def test_dead_reranker_reports_unavailable(self):
        stub = _Stub(dead=True)
        try:
            _, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import eval_locomo_store as els

            history, queries, _ = _corpus_and_queries()
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="hybrid", model_dir=None, embedding_profile="fake",
                rerank=True)
            self.assertEqual(result.get("status"), "available",
                             result.get("unavailable_reason"))
            self.assertEqual(result.get("rerank_status"), "unavailable")
            self.assertEqual(result.get("rerank_reason"), "load-error")
            self.assertEqual(result.get("rerank_covered_queries"), 0)
            self.assertIsNone(result.get("reranker"))
            self.assertIsNotNone(result.get("reranker_configured"))
            self.assertEqual(result.get("rerank_scored"), 0)
            self.assertTrue(result.get("rerank_latency_samples_ms"))
        finally:
            stub.stop()

    def test_partial_rerank_reports_partial(self):
        # R8 (round 8): the reranker succeeds for the alpha query and fails
        # for the beta query (content-keyed failure); the arm must report
        # "partial" with the per-query reasons, reranked_ids only on the
        # applied query, and never a last-query verdict.
        stub = _Stub()
        try:
            _, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            # Make the stub fail deterministically for beta queries.
            import eval_locomo_store as els

            history, queries, _ = _corpus_and_queries()
            original_handler = stub.httpd.RequestHandlerClass

            class _BetaFailing(original_handler):  # type: ignore[misc]
                def do_POST(self):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length else b"{}"
                    try:
                        payload = json.loads(raw)
                    except ValueError:
                        payload = {}
                    if payload.get("kind") == "rerank" and any(
                            "beta" in pair[0]
                            for pair in (payload.get("inputs") or [])):
                        self.send_response(500)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    inputs = payload.get("inputs") or []
                    if payload.get("kind") == "rerank":
                        outputs = [1.0 if ("two" in pair[1] or "four" in pair[1])
                                   else 0.0 for pair in inputs]
                    else:
                        outputs = [[0.5] * 4 for _ in range(max(1, len(inputs)))]
                    body = json.dumps({
                        "space": payload.get("space"),
                        "request_id": payload.get("request_id"),
                        "outputs": outputs,
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except Exception:
                        pass

            stub.httpd.RequestHandlerClass = _BetaFailing
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="hybrid", model_dir=None, embedding_profile="fake",
                rerank=True)
            self.assertEqual(result.get("status"), "available")
            self.assertEqual(result.get("rerank_status"), "partial")
            self.assertEqual(result.get("rerank_reason"), "partial-coverage")
            reasons = result.get("rerank_query_reasons") or {}
            self.assertEqual(len(reasons), 2)
            applied = [qid for qid, reason in reasons.items() if reason == "applied"]
            self.assertEqual(len(applied), 1)
            self.assertEqual(result.get("rerank_covered_queries"), 1)
            self.assertEqual(result.get("rerank_total_queries"), 2)
            obs_by_id = {o["id"]: o for o in result.get("observations", [])}
            self.assertTrue(obs_by_id[applied[0]].get("reranked_ids"))
            for qid, reason in reasons.items():
                if reason != "applied":
                    self.assertNotIn("reranked_ids", obs_by_id[qid])
            self.assertIsNone(result.get("reranker"))
        finally:
            stub.stop()

    def test_rerank_refused_without_managed_reranker(self):
        # FC-13 (final critic round 2): with reranking:null the local-scorer
        # fallback must NOT execute under the comparison lane — the arm
        # reports not-run with the blocking reason instead of an executed
        # rerank with no identity.
        stub = _Stub()
        try:
            _, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import managed_provider as mp

            config_path.write_text(json.dumps(
                {**json.loads(config_path.read_text(encoding="utf-8")),
                 "reranking": None}), encoding="utf-8")
            mp._load_config.cache_clear()
            import eval_locomo_store as els

            history, queries, _ = _corpus_and_queries()
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="hybrid", model_dir=None, embedding_profile="fake",
                rerank=True)
            self.assertEqual(result.get("status"), "available")
            self.assertIs(result.get("rerank_requested"), True)
            self.assertIs(result.get("rerank_enabled"), False)
            self.assertEqual(result.get("rerank_status"), "not-run")
            self.assertEqual(result.get("rerank_reason"), "no-managed-reranker")
            self.assertIsNone(result.get("reranker"))
            self.assertIsNone(result.get("reranker_configured"))
            self.assertEqual(stub.hits.get("rerank", 0), 0)
        finally:
            stub.stop()

    def test_non_hybrid_arm_reports_not_run(self):
        stub = _Stub()
        try:
            _, config_path = _write_config(self.scratch, stub.url)
            os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
            os.environ[TOKEN_ENV] = "rr-stub-secret"
            import eval_locomo_store as els

            history, queries, _ = _corpus_and_queries()
            result = els.retrieve_comparison_arm(
                history, queries, top_k=3, token_budget=400,
                arm="lexical", model_dir=None, embedding_profile="fake",
                rerank=True)
            self.assertEqual(result.get("status"), "available")
            self.assertIs(result.get("rerank_requested"), True)
            self.assertIs(result.get("rerank_enabled"), False)
            self.assertEqual(result.get("rerank_status"), "not-run")
            self.assertIsNone(result.get("reranker"))
        finally:
            stub.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
