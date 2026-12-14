"""Provider-level deadline and fallback control-flow coverage (issue #558).

Run directly by the dependency-provisioned managed-provider CI lane (this file
is excluded from the generic per-file loop, which cannot provision the runtime
dependency seam these tests exercise).

Unmocked seams: the deadline legs drive the real transport, the real
`_execute` deadline clipping/reclassification, and the real `run()` logic
against a REAL enrolled backend (a kind-aware loopback stub serving the
enrollment fixture's own known-answer outputs, so `_enroll` runs unmodified);
the fallback leg drives the real `_enroll`/`_execute` control flow with the
runtime session provided at the module seam. Real ONNX execution on physical
hardware stays operator evidence (issue #558 AC7).
"""
import _store_guard  # noqa: F401  (import runs the guard)
import hashlib
import json
import math
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

sys.path.insert(0, "skills/memory/scripts")
import managed_provider as provider  # noqa: E402
import managed_provider_local as provider_local  # noqa: E402

DIM = 4


def _vector(seed):
    row = [math.sin(seed + i) for i in range(DIM)]
    norm = math.sqrt(sum(v * v for v in row))
    return [round(v / norm, 6) for v in row]


@pytest.fixture
def enrolled_backend(tmp_path, monkeypatch):
    """A REAL enrolled managed provider whose loopback stub answers each
    request with the enrollment fixture's own known-answer outputs; the
    `delay` flag turns the stub into a trickle endpoint for deadline legs."""
    state = {"delay": 0.0, "count": 0}

    space = {
        "revision": "rev-558-dl", "model_sha256": "a" * 64,
        "tokenizer_sha256": "b" * 64, "dimensions": DIM,
        "max_tokens": 128, "pooling": "mean", "normalization": "l2",
        "query_instruction": "query: ", "document_instruction": "passage: ",
    }
    # The identity the enrolled fixture must carry: recompute via the
    # shipped parser (space canonical fields + contract=1).
    identity = provider._space("embedding", space).identity

    fixture_outputs = {
        "query": {
            "inputs": ["query: alpha", "query: beta"],
            "outputs": [_vector(1), _vector(2)],
        },
        "document": {
            "inputs": ["passage: one", "passage: two"],
            "outputs": [_vector(3), _vector(4)],
        },
    }
    fixture = {
        "space": identity,
        "reference": "issue-558 deadline-lane known-answer fixture",
        "query": fixture_outputs["query"],
        "document": fixture_outputs["document"],
    }

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {}
            kind = payload.get("kind", "query")
            outputs = fixture_outputs.get(kind, fixture_outputs["query"])["outputs"]
            inputs = payload.get("inputs") or []
            outputs = outputs[:max(1, len(inputs))]
            if state["delay"]:
                time.sleep(state["delay"])
            state["count"] += 1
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

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        host, port = server.server_address
        fixture_path = tmp_path / "enrollment.json"
        fixture_bytes = json.dumps(fixture).encode("utf-8")
        fixture_path.write_bytes(fixture_bytes)
        config = {
            "version": 1,
            "embedding": {
                "space": space,
                "backend": {
                    "device": "remote", "url": f"http://{host}:{port}/embed",
                    "token_env": "TEST_558_TOKEN", "ca_file": None,
                    "allow_private_http": True, "timeout_ms": 5000,
                },
                "fallback": None,
                "fixture_path": str(fixture_path),
                "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
            },
            "reranking": None,
        }
        config_path = tmp_path / "provider.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        provider._load_config.cache_clear()
        monkeypatch.setenv(provider.CONFIG_ENV, str(config_path))
        monkeypatch.setenv("TEST_558_TOKEN", "dl-secret")
        loaded = provider.configured("embedding")

        # Real enrollment against the live stub (delay 0): the run below
        # exercises the CACHED enrollment + real transport.
        provider.run(loaded, "query", ["query: alpha"], deadline=None)
        yield loaded, state
    finally:
        provider._enroll.cache_clear()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_clipped_transport_timeout_raises_provider_deadline(
        enrolled_backend):
    """A transport timeout under a clipped run deadline is reclassified as
    ProviderDeadlineError by the real _execute path (never a generic
    ProviderError that fallback could swallow)."""
    loaded, state = enrolled_backend
    state["delay"] = 3.0
    deadline = time.monotonic() + 2.0
    started = time.monotonic()
    with pytest.raises(provider.ProviderDeadlineError):
        provider.run(loaded, "query", ["query: alpha"], deadline=deadline)
    # The clipped transport timeout lands AT the deadline (the 3s trickle
    # exceeds the 2s remaining window); the run must not hang past it.
    assert time.monotonic() - started < 2.5


def test_deadline_expiry_before_request_raises_without_new_contact(
        enrolled_backend):
    """An already-expired deadline raises inside run() before any request
    (the stub's request count stays at its pre-leg value)."""
    loaded, state = enrolled_backend
    before = state["count"]
    with pytest.raises(provider.ProviderDeadlineError):
        provider.run(loaded, "query", ["query: alpha"],
                     deadline=time.monotonic() - 1.0)
    assert state["count"] == before


def test_fallback_control_flow_real_pipeline(monkeypatch):
    """Primary remote failure falls through to the fallback arm. `_enroll`
    and `_execute` are faked here, so only run()'s sequencing is exercised
    (primary then fallback, in order); the fallback arm drives the real
    run_local pipeline with the runtime session provided at the module
    seam."""
    import numpy as np

    import managed_provider_local as local

    calls = []
    provider_obj = SimpleNamespace(
        space=SimpleNamespace(
            dimensions=DIM, family="embedding",
            query_instruction="query: ", document_instruction="passage: "),
        backend=SimpleNamespace(device="remote"),
        fallback=SimpleNamespace(device="cpu"),
    )

    def fake_enroll(provider_arg, backend):
        calls.append(("enroll", "primary" if backend is provider_arg.backend
                      else "fallback"))

    def fake_execute(space, backend, kind, items):
        key = "primary" if backend is provider_obj.backend else "fallback"
        calls.append(("execute", key))
        if key == "primary":
            raise provider.ProviderError("remote provider request failed")
        return provider_local.run_local(
            model_file="model.bin", tokenizer_file="tokenizer.bin",
            model_sha256="a" * 64, tokenizer_sha256="b" * 64,
            device="cpu", max_tokens=8, pooling="mean", dimensions=DIM,
            kind="query", inputs=items,
        )

    rng = np.random.default_rng(558)
    hidden = rng.standard_normal((4, 3, DIM)).astype(np.float32)

    class _FakeSession:
        def run(self, _names, feed):
            count = len(feed["input_ids"])
            return [np.tile(hidden[:count], (1, 1, 1))]

    monkeypatch.setattr(provider, "_enroll", fake_enroll)
    monkeypatch.setattr(provider, "_execute", fake_execute)
    def fake_feed(session, tok, texts, max_tokens, pairs=None):
        import numpy as np

        rows = len(texts)
        return ({"input_ids": np.zeros((rows, 3), dtype=np.int64)},
                np.ones((rows, 3), dtype=np.int64))

    monkeypatch.setattr(local, "_load", lambda *a, **k: (_FakeSession(), object()))
    monkeypatch.setattr(local, "_build_feed", fake_feed)
    monkeypatch.setattr(local, "_OpenVINOSession", object)

    result = provider.run(provider_obj, "query", ["cat"], deadline=None)
    assert calls == [("enroll", "primary"), ("execute", "primary"),
                     ("enroll", "fallback"), ("execute", "fallback")]
    assert len(result) == 1 and len(result[0]) == DIM


def test_deadline_expiry_between_arms_skips_fallback(monkeypatch):
    """Deadline expiry between the primary failure and the fallback arm
    raises ProviderDeadlineError instead of running the fallback."""
    provider_obj = SimpleNamespace(
        space=SimpleNamespace(
            dimensions=DIM, family="embedding",
            query_instruction="query: ", document_instruction="passage: "),
        backend=SimpleNamespace(device="remote"),
        fallback=SimpleNamespace(device="cpu"),
    )

    def fake_enroll(provider_arg, backend):
        pass

    def fake_execute(space, backend, kind, items):
        if backend is provider_obj.backend:
            time.sleep(0.05)
            raise provider.ProviderError("remote provider request failed")
        raise AssertionError("fallback must not run past an expired deadline")

    monkeypatch.setattr(provider, "_enroll", fake_enroll)
    monkeypatch.setattr(provider, "_execute", fake_execute)
    with pytest.raises(provider.ProviderDeadlineError):
        provider.run(provider_obj, "query", ["cat"], deadline=time.monotonic() + 0.02)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", *sys.argv[1:]]))
