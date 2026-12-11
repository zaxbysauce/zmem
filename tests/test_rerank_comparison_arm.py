"""Issue #558 AC3 rerank comparison arm (owner in-scope ruling 2026-12-10).

Exercises the shipped #125 cross-encoder seam through the comparison
harness's --rerank lane against a REAL enrolled loopback reranker backend
(kind-aware stub serving scalar logits), plus the managed reranker
descriptor. Generic-CI safe: the embedding lane is the artifact-free fake
profile, the reranker backend is a stdlib HTTP stub, no numpy/tokenizers.
"""
import _store_guard  # noqa: F401  (import runs the guard)
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "memory" / "scripts"
STORE_SCRIPTS = REPO / "skills" / "memory" / "scripts"
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(STORE_SCRIPTS))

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


def _identity(space):
    import managed_provider as mp

    return mp.ModelSpace(
        space["revision"], space["revision"], space["model_sha256"],
        space["tokenizer_sha256"], space["dimensions"], space["max_tokens"],
        space["pooling"], space["normalization"], space["query_instruction"],
        space["document_instruction"],
    ).family and json.dumps(
        dict(vars(mp.ModelSpace(
            "reranking", space["revision"], space["model_sha256"],
            space["tokenizer_sha256"], space["dimensions"], space["max_tokens"],
            space["pooling"], space["normalization"], space["query_instruction"],
            space["document_instruction"])), contract=1),
        sort_keys=True, ensure_ascii=True, separators=(",", ":"))


class _Stub:
    """Kind-aware enrolled loopback backend: vectors for embedding kinds,
    scalar logits for the rerank kind (sliced to the request count)."""

    def __init__(self, rerank_logits):
        self.rerank_logits = rerank_logits
        self.hits = {"rerank": 0}
        server = self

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
                    server.hits["rerank"] = server.hits.get("rerank", 0) + 1
                    outputs = server.rerank_logits[:max(1, len(inputs))]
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

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/backend"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="zmem-558-rr-")
        self.scratch = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in
                       ("ZMEM_PROVIDER_CONFIG", TOKEN_ENV)}
        # Rerank space: one scalar logit per (query, document) pair.
        self.rerank_space = _space("reranking", "rr-stub-logit-v1")
        self.logits = [0.9, 0.1, 0.5]
        self.stub = _Stub(self.logits)
        import managed_provider as mp

        mp._load_config.cache_clear()
        rr_space_obj = mp.ModelSpace(
            "reranking", self.rerank_space["revision"],
            self.rerank_space["model_sha256"], self.rerank_space["tokenizer_sha256"],
            self.rerank_space["dimensions"], self.rerank_space["max_tokens"],
            self.rerank_space["pooling"], self.rerank_space["normalization"],
            self.rerank_space["query_instruction"],
            self.rerank_space["document_instruction"])
        self.rerank_marker = rr_space_obj.marker
        rr_fixture = {
            "space": rr_space_obj.identity,
            "reference": "issue-558 rerank-arm known-answer fixture",
            "rerank": {"inputs": [["q", "d1"], ["q", "d2"]],
                       "outputs": self.logits[:2]},
        }
        emb_space = _space("embedding", "rr-stub-emb-v1")
        emb_space_obj = mp.ModelSpace(
            "embedding", emb_space["revision"], emb_space["model_sha256"],
            emb_space["tokenizer_sha256"], emb_space["dimensions"],
            emb_space["max_tokens"], emb_space["pooling"],
            emb_space["normalization"], emb_space["query_instruction"],
            emb_space["document_instruction"])
        emb_fixture = {
            "space": emb_space_obj.identity,
            "reference": "issue-558 rerank-arm embedding stanza",
            "query": {"inputs": ["q one", "q two"], "outputs": [[0.5] * 4] * 2},
            "document": {"inputs": ["d one", "d two"], "outputs": [[0.5] * 4] * 2},
        }
        rr_path = self.scratch / "rr-enrollment.json"
        rr_bytes = json.dumps(rr_fixture).encode("utf-8")
        rr_path.write_bytes(rr_bytes)
        emb_path = self.scratch / "emb-enrollment.json"
        emb_bytes = json.dumps(emb_fixture).encode("utf-8")
        emb_path.write_bytes(emb_bytes)
        config = {
            "version": 1,
            "embedding": {
                "space": emb_space,
                "backend": {
                    "device": "remote", "url": self.stub.url,
                    "token_env": TOKEN_ENV, "ca_file": None,
                    "allow_private_http": True, "timeout_ms": 5000,
                },
                "fallback": None,
                "fixture_path": str(emb_path),
                "fixture_sha256": hashlib.sha256(emb_bytes).hexdigest(),
            },
            "reranking": {
                "space": self.rerank_space,
                "backend": {
                    "device": "remote", "url": self.stub.url,
                    "token_env": TOKEN_ENV, "ca_file": None,
                    "allow_private_http": True, "timeout_ms": 10000,
                },
                "fallback": None,
                "fixture_path": str(rr_path),
                "fixture_sha256": hashlib.sha256(rr_bytes).hexdigest(),
            },
        }
        config_path = self.scratch / "provider.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        os.environ["ZMEM_PROVIDER_CONFIG"] = str(config_path)
        os.environ[TOKEN_ENV] = "rr-stub-secret"

    def tearDown(self):
        self.stub.stop()
        import managed_provider as mp

        mp._load_config.cache_clear()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()


class RerankerDescriptorTest(_Base):
    def test_descriptor_returns_identity_fields(self):
        import managed_provider as mp

        desc = mp.reranker_descriptor()
        self.assertIsNotNone(desc)
        self.assertEqual(desc["marker"], self.rerank_marker)
        self.assertEqual(desc["revision"], "rr-stub-logit-v1")
        self.assertEqual(desc["max_tokens"], 128)
        self.assertNotIn("url", desc)
        self.assertNotIn("token_env", desc)

    def test_descriptor_none_when_unconfigured(self):
        import managed_provider as mp

        config_path = Path(os.environ["ZMEM_PROVIDER_CONFIG"])
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["reranking"] = None
        config_path.write_text(json.dumps(config), encoding="utf-8")
        mp._load_config.cache_clear()
        self.assertIsNone(mp.reranker_descriptor())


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
    return history, queries


class RerankComparisonArmTest(_Base):
    def test_rerank_arm_scores_through_managed_stub(self):
        import eval_locomo_store as els

        history, queries = _corpus_and_queries()
        result = els.retrieve_comparison_arm(
            history, queries, top_k=3, token_budget=400,
            arm="hybrid", model_dir=None, embedding_profile="fake",
            rerank=True)
        self.assertEqual(result.get("status"), "available",
                         result.get("unavailable_reason"))
        self.assertIs(result.get("rerank_enabled"), True)
        self.assertEqual(result.get("reranker"), {
            "marker": self.rerank_marker,
            "revision": "rr-stub-logit-v1",
            "max_tokens": 128,
        })
        self.assertGreater(result.get("rerank_scored") or 0, 0)
        self.assertGreater(self.stub.hits.get("rerank", 0), 0)

    def test_control_arm_without_rerank(self):
        import eval_locomo_store as els

        history, queries = _corpus_and_queries()
        result = els.retrieve_comparison_arm(
            history, queries, top_k=3, token_budget=400,
            arm="hybrid", model_dir=None, embedding_profile="fake")
        self.assertEqual(result.get("status"), "available",
                         result.get("unavailable_reason"))
        self.assertIs(result.get("rerank_enabled"), False)
        self.assertIsNone(result.get("reranker"))
        self.assertEqual(result.get("rerank_scored"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
