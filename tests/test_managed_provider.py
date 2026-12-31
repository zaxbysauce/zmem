"""Contract tests for managed-provider configuration, enrollment, and transport."""

import _store_guard  # noqa: F401  (import runs the guard)

import hashlib
import json
import math
import ntpath
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import pathlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT_DIR = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import managed_provider as provider  # noqa: E402
import managed_provider_http as provider_http  # noqa: E402


def test_directml_missing_isolated_runtime_does_not_import_ambient_ort(tmp_path, monkeypatch):
    import managed_provider_directml as directml

    ambient = tmp_path / "ambient"
    selected = tmp_path / "selected"
    ambient.mkdir()
    selected.mkdir()
    (ambient / "onnxruntime.py").write_text("device = 'cpu'\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(ambient))
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    try:
        directory_times = selected.stat()
        with pytest.raises(directml.LocalProviderError):
            directml.load_onnxruntime(str(selected))
        assert "onnxruntime" not in sys.modules

        package = selected / "onnxruntime"
        package.mkdir()
        (package / "__init__.py").write_text("device = 'directml'\n", encoding="utf-8")
        os.utime(selected, ns=(directory_times.st_atime_ns, directory_times.st_mtime_ns))
        assert directml.load_onnxruntime(str(selected)).device == "directml"
    finally:
        sys.modules.pop("onnxruntime", None)


def test_directml_rejects_onnxruntime_cached_outside_selected_root(tmp_path, monkeypatch):
    from managed_provider_directml import LocalProviderError, load_onnxruntime

    selected = tmp_path / "selected"
    package = selected / "onnxruntime"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    ambient = SimpleNamespace(__file__=str(tmp_path / "ambient" / "onnxruntime.py"))
    monkeypatch.setitem(sys.modules, "onnxruntime", ambient)

    with pytest.raises(LocalProviderError, match="configured DirectML runtime was not loaded"):
        load_onnxruntime(str(selected))
    assert sys.modules["onnxruntime"] is ambient


def test_managed_cpu_load_uses_shared_onnxruntime(tmp_path, monkeypatch):
    import managed_provider_directml as directml
    from managed_provider_local import _load

    model = tmp_path / "model.onnx"
    tokenizer = tmp_path / "tokenizer.json"
    model.write_bytes(b"model")
    tokenizer.write_bytes(b"tokenizer")
    local_tokenizer = object()
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(
        Tokenizer=SimpleNamespace(from_buffer=lambda data: local_tokenizer),
    ))
    selected = str(tmp_path / "isolated")
    session = SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])
    observed = []

    def create(model_bytes, *, sess_options, providers):
        assert model_bytes == b"model"
        assert sess_options.execution_mode == "sequential"
        assert providers == ["CPUExecutionProvider"]
        return session

    def load(directory):
        observed.append(directory)
        return SimpleNamespace(
            SessionOptions=SimpleNamespace,
            ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL="sequential"),
            InferenceSession=create,
        )

    monkeypatch.setattr(directml, "load_onnxruntime", load)
    assert _load(
        str(model), str(tokenizer), hashlib.sha256(b"model").hexdigest(),
        hashlib.sha256(b"tokenizer").hexdigest(), "cpu", runtime_dir=selected,
    ) == (session, local_tokenizer)
    assert observed == [selected]


def test_directml_backend_options_are_local_to_directml(tmp_path):
    values = {
        "device": "directml",
        "model_file": str(tmp_path / "model.onnx"),
        "tokenizer_file": str(tmp_path / "tokenizer.json"),
        "runtime_dir": str(tmp_path / "runtime"),
        "adapter_index": 2,
    }
    backend = provider._backend(values)
    assert backend.adapter_index == 2
    assert backend.runtime_dir == str(tmp_path / "runtime")
    for change in ({"device": "cpu"}, {"adapter_index": True}, {"adapter_index": -1},
                   {"precision": "f32"}):
        with pytest.raises(provider.ProviderError):
            provider._backend({**values, **change})


@pytest.mark.parametrize("active", ["DmlExecutionProvider", "CPUExecutionProvider"])
def test_directml_requires_active_gpu_provider(monkeypatch, active):
    import managed_provider_directml as directml
    from managed_provider_local import LocalProviderError

    calls = []
    session = SimpleNamespace(
        get_providers=lambda: [active],
        get_outputs=lambda: [SimpleNamespace(name="last_hidden_state")],
        disable_fallback=lambda: calls.append("disabled"),
        run=lambda names, feed: [feed["input_ids"]],
    )

    def create(model, *, sess_options, providers):
        assert model == b"model"
        assert sess_options.enable_mem_pattern is False
        assert sess_options.execution_mode == "sequential"
        assert providers == [("DmlExecutionProvider", {"device_id": 2})]
        return session

    runtime = SimpleNamespace(
        get_available_providers=lambda: ["DmlExecutionProvider", "CPUExecutionProvider"],
        SessionOptions=SimpleNamespace,
        ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL="sequential"),
        InferenceSession=create,
    )
    monkeypatch.setattr(directml, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(directml, "load_onnxruntime", lambda _path: runtime)
    if active == "CPUExecutionProvider":
        with pytest.raises(LocalProviderError, match="fell back to CPU"):
            directml.create_session(b"model", adapter_index=2, runtime_dir=None)
        assert not calls
    else:
        compiled = directml.create_session(b"model", adapter_index=2, runtime_dir=None)
        assert calls == ["disabled"]
        assert [output.name for output in compiled.get_outputs()] == ["last_hidden_state"]
        assert compiled.run(None, {"input_ids": [1, 2]}) == [[1, 2]]


def test_directml_decoder_embedding_requests_hidden_state(monkeypatch):
    np = pytest.importorskip("numpy")
    import managed_provider_local as local
    from managed_provider_directml import _SequentialSession

    def run(names, feed):
        assert names == ["last_hidden_state"]
        assert "past_key_values.0.key" in feed
        return [np.array([[[3.0, 4.0]]], dtype=np.float32)]

    session = _SequentialSession(SimpleNamespace(
        get_outputs=lambda: [SimpleNamespace(name="last_hidden_state")],
        run=run,
    ))
    monkeypatch.setattr(local, "_load", lambda *args, **kwargs: (session, None))
    monkeypatch.setattr(local, "_build_feed", lambda *args, **kwargs: (
        {"past_key_values.0.key": np.empty((1, 1, 0, 1))}, np.ones((1, 1)),
    ))
    vectors = local.run_local(
        model_file="model.onnx", tokenizer_file="tokenizer.json",
        model_sha256="a" * 64, tokenizer_sha256="b" * 64,
        device="directml", max_tokens=16, pooling="last", dimensions=2,
        kind="query", inputs=["find memory"],
    )
    assert vectors[0] == pytest.approx([0.6, 0.8])


def test_embed_refuses_provider_replaced_after_space_check(monkeypatch):
    import embeddings

    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "managed")
    monkeypatch.setattr(provider, "selected_embedding", lambda: SimpleNamespace(
        space=SimpleNamespace(marker="zmem-space-v1:" + "b" * 64),
    ))
    monkeypatch.setattr(provider, "run", lambda *_: pytest.fail("foreign space reached inference"))
    assert embeddings.embed_text("query", purpose="recall", expected_marker="zmem-space-v1:" + "a" * 64) is None


def test_decoder_binds_empty_paired_cache():
    pytest.importorskip("numpy")
    from managed_provider_local import LocalProviderError, _decoder_inputs

    shape = ["batch", 8, "past", 128]
    tensor = SimpleNamespace(shape=shape, type="tensor(float)")
    names = {"past_key_values.0.key": tensor, "past_key_values.0.value": tensor}
    feed = {"position_ids": object()}
    _decoder_inputs(names, feed, 3)
    assert feed["past_key_values.0.key"].shape == (3, 8, 0, 128)
    assert feed["past_key_values.0.value"].dtype.name == "float32"
    with pytest.raises(LocalProviderError, match="cache layout"):
        _decoder_inputs({"past_key_values.0.key": tensor}, {"position_ids": object()}, 3)


def test_truncation_preserves_special_tokens_and_pair_segments():
    np = pytest.importorskip("numpy")
    tokenizers = pytest.importorskip("tokenizers")
    from managed_provider_local import _build_feed

    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel(
        {"[PAD]": 0, "[UNK]": 1, "[CLS]": 2, "[SEP]": 3,
         "a": 4, "b": 5, "c": 6, "d": 7},
        unk_token="[UNK]",
    ))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.WhitespaceSplit()
    tokenizer.post_processor = tokenizers.processors.TemplateProcessing(
        single="[CLS] $A [SEP]",
        pair="[CLS] $A [SEP] $B:1 [SEP]:1",
        special_tokens=[("[CLS]", 2), ("[SEP]", 3)],
    )

    inputs = [
        SimpleNamespace(name="input_ids", type="tensor(int64)"),
        SimpleNamespace(name="attention_mask", type="tensor(int64)"),
        SimpleNamespace(name="token_type_ids", type="tensor(int64)"),
    ]
    feed, _mask = _build_feed(
        SimpleNamespace(get_inputs=lambda: inputs), tokenizer, ["", ""], 5,
        pairs=[("a b c", "c d"), ("a d c", "d b")],
    )
    for ids, types in zip(np.asarray(feed["input_ids"]).tolist(),
                          np.asarray(feed["token_type_ids"]).tolist()):
        assert len(ids) == 5
        assert ids[0] == 2 and ids[-1] == 3 and 3 in ids[1:-1]
        assert any(token_type == 0 and token_id not in (2, 3)
                   for token_id, token_type in zip(ids, types))
        assert any(token_type == 1 and token_id not in (2, 3)
                   for token_id, token_type in zip(ids, types))
    assert tokenizer.truncation is None
    single, _mask = _build_feed(SimpleNamespace(get_inputs=lambda: inputs), tokenizer,
                                ["a b c d"], 4)
    assert np.asarray(single["input_ids"]).tolist() == [[2, 4, 5, 3]]
    assert tokenizer.truncation is None


def test_feed_preparation_errors_are_normalized_for_fallback(monkeypatch):
    pytest.importorskip("numpy")
    import managed_provider_local as local

    monkeypatch.setattr(local, "_load", lambda *_args, **_kwargs: (object(), object()))

    def broken_feed(*_args, **_kwargs):
        raise ValueError("raw tokenizer error")

    monkeypatch.setattr(local, "_build_feed", broken_feed)
    with pytest.raises(local.LocalProviderError, match="input preparation"):
        local.run_local(
            model_file="model.bin", tokenizer_file="tokenizer.bin",
            model_sha256="a" * 64, tokenizer_sha256="b" * 64,
            device="cpu", max_tokens=8, pooling="mean", dimensions=2,
            kind="query", inputs=["query"],
        )


def _space_config(**changes):
    value = {
        "revision": "rev-2026-01",
        "model_sha256": "1" * 64,
        "tokenizer_sha256": "2" * 64,
        "dimensions": 2,
        "max_tokens": 64,
        "pooling": "mean",
        "normalization": "l2",
        "query_instruction": "query: ",
        "document_instruction": "document: ",
    }
    value.update(changes)
    return value


def _cpu_backend(model="model.bin", tokenizer="tokenizer.bin"):
    return {
        "device": "cpu",
        "model_file": str(pathlib.Path(model).resolve()),
        "tokenizer_file": str(pathlib.Path(tokenizer).resolve()),
    }


def _remote_backend(url="https://provider.invalid/v1", token_env="PROVIDER_TOKEN"):
    return {
        "device": "remote",
        "url": url,
        "token_env": token_env,
        "ca_file": None,
        "allow_private_http": False,
        "timeout_ms": 700,
    }


def _provider_config(tmp_path, *, backend=None, fallback=None, space=None, fixture=None):
    fixture_path = tmp_path / "enrollment.json"
    fixture_bytes = json.dumps(fixture or {}).encode("utf-8")
    fixture_path.write_bytes(fixture_bytes)
    entry = {
        "space": space or _space_config(),
        "backend": backend or _cpu_backend(),
        "fallback": fallback,
        "fixture_path": str(fixture_path),
        "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
    }
    return {"version": 1, "embedding": entry, "reranking": None}, fixture_path


def _load_provider(tmp_path, monkeypatch, **kwargs):
    config, fixture_path = _provider_config(tmp_path, **kwargs)
    config_path = tmp_path / "provider.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    provider._load_config.cache_clear()
    monkeypatch.setenv(provider.CONFIG_ENV, str(config_path))
    loaded = provider.configured("embedding")
    return loaded, config_path, fixture_path


@pytest.mark.parametrize("gpu_role", ["embedding", "reranking", "both"])
def test_config_shares_isolated_runtime_across_onnx_roles(tmp_path, gpu_role):
    config, _ = _provider_config(tmp_path, fallback=_cpu_backend())
    config["reranking"] = {
        **config["embedding"],
        "space": _space_config(dimensions=1, pooling="logit", normalization="none"),
    }
    runtime_dir = str(tmp_path / "isolated-onnx")
    for role in ("embedding", "reranking"):
        if gpu_role in (role, "both"):
            config[role]["backend"] = {
                **_cpu_backend(), "device": "directml", "runtime_dir": runtime_dir,
            }
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    embedding, reranking = provider._load_config_uncached(str(path))
    for loaded in (embedding, reranking):
        assert loaded.backend.runtime_dir == runtime_dir
        assert loaded.fallback.device == "cpu"
        assert loaded.fallback.runtime_dir == runtime_dir
    if gpu_role == "both":
        config["reranking"]["backend"]["runtime_dir"] = str(tmp_path / "other-runtime")
        path.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(provider.ProviderError, match="single ONNX Runtime directory"):
            provider._load_config_uncached(str(path))


def test_config_shares_case_equivalent_windows_runtime_paths(tmp_path, monkeypatch):
    config, _ = _provider_config(tmp_path)
    directory = str(tmp_path / "Isolated-ONNX")
    config["embedding"]["backend"] = {
        **_cpu_backend(), "device": "directml", "runtime_dir": directory,
    }
    config["reranking"] = {
        **config["embedding"],
        "space": _space_config(dimensions=1, pooling="logit", normalization="none"),
        "backend": {**config["embedding"]["backend"], "runtime_dir": directory.swapcase()},
    }
    path = tmp_path / "providers.json"
    # Exercise Windows comparison semantics without replacing pathlib on POSIX.
    monkeypatch.setattr(provider, "os", SimpleNamespace(path=ntpath))
    path.write_text(json.dumps(config), encoding="utf-8")
    embedding, reranking = provider._load_config_uncached(str(path))
    assert embedding.backend.runtime_dir == reranking.backend.runtime_dir
    assert ntpath.normcase(embedding.backend.runtime_dir) == ntpath.normcase(directory)

    config["reranking"]["backend"]["runtime_dir"] = str(tmp_path / "Other-ORT")
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(provider.ProviderError, match="single ONNX Runtime directory"):
        provider._load_config_uncached(str(path))


def test_config_cache_reloads_after_same_size_same_mtime_replacement(tmp_path, monkeypatch):
    """An atomic replacement that preserves size and mtime still reloads
    (the cache key carries inode and ctime, not only mtime and size)."""
    loads = []
    monkeypatch.setattr(provider, "_load_config_uncached",
                        lambda path: loads.append(path) or len(loads))
    provider._load_config.cache_clear()
    try:
        target = tmp_path / "provider.json"
        replacement = tmp_path / "replacement.json"
        target.write_text("AAAA", encoding="utf-8")
        replacement.write_text("BBBB", encoding="utf-8")
        before = target.stat()
        first = provider._load_config(str(target))
        assert provider._load_config(str(target)) == first  # cached
        import os
        os.replace(replacement, target)
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert target.stat().st_size == before.st_size
        assert target.stat().st_mtime_ns == before.st_mtime_ns
        assert provider._load_config(str(target)) != first
        assert len(loads) == 2
    finally:
        provider._load_config.cache_clear()


def test_config_is_bounded_strict_and_keeps_fixture_under_temp_root(tmp_path, monkeypatch):
    loaded, config_path, fixture_path = _load_provider(tmp_path, monkeypatch)
    assert loaded.fixture_path == fixture_path
    assert loaded.fixture_path.parent == tmp_path
    assert loaded.space.dimensions == 2

    config_path.write_text("{" + " " * 32768 + "}", encoding="utf-8")
    provider._load_config.cache_clear()
    with pytest.raises(provider.ProviderError):
        provider._load_config(str(config_path))

    config_path.write_text('{"version":1,"version":1,"embedding":null,"reranking":null}', encoding="utf-8")
    provider._load_config.cache_clear()
    with pytest.raises(provider.ProviderError):
        provider._load_config(str(config_path))


def test_fingerprint_tracks_model_semantics_but_not_backend(tmp_path, monkeypatch):
    first, _, _ = _load_provider(tmp_path, monkeypatch, backend=_cpu_backend("one.bin"))
    cpu_identity = first.space.identity
    remote, _, _ = _load_provider(tmp_path, monkeypatch, backend=_remote_backend())
    assert remote.space.identity == cpu_identity
    other_endpoint, _, _ = _load_provider(
        tmp_path, monkeypatch, backend=_remote_backend("https://another.invalid/v2"),
    )
    assert other_endpoint.space.identity == cpu_identity

    changed, _, _ = _load_provider(
        tmp_path, monkeypatch, backend=_cpu_backend("one.bin"),
        space=_space_config(document_instruction="passage: "),
    )
    assert changed.space.identity != cpu_identity
    assert changed.space.marker != first.space.marker


@pytest.mark.parametrize(
    "changes",
    [
        {"dimensions": True},
        {"dimensions": 4097},
        {"max_tokens": 0},
        {"model_sha256": "not-a-digest"},
        {"pooling": "max"},
        {"normalization": "none"},
        {"query_instruction": "q" * 1025},
    ],
)
def test_config_rejects_invalid_or_unbounded_space_fields(tmp_path, monkeypatch, changes):
    config, _ = _provider_config(tmp_path, space=_space_config(**changes))
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    provider._load_config.cache_clear()
    with pytest.raises(provider.ProviderError):
        provider._load_config(str(path))


def test_remote_inputs_keep_query_document_and_pair_instructions_distinct(monkeypatch):
    space = provider._space("embedding", _space_config())
    backend = provider._backend(_remote_backend())
    seen = []

    def fake_request_json(**kwargs):
        seen.append(kwargs["payload"])
        payload = kwargs["payload"]
        if payload["kind"] == "rerank":
            outputs = [0.25]
        else:
            outputs = [[1.0, 0.0] for _ in payload["inputs"]]
        return {"space": payload["space"], "request_id": payload["request_id"], "outputs": outputs}

    monkeypatch.setitem(sys.modules, "managed_provider_http", SimpleNamespace(
        RemoteProviderError=RuntimeError, request_json=fake_request_json,
    ))
    assert provider._execute(space, backend, "query", ["find me"]) == [[1.0, 0.0]]
    assert provider._execute(space, backend, "document", ["read me"]) == [[1.0, 0.0]]
    assert seen[0]["inputs"] == ["query: find me"]
    assert seen[1]["inputs"] == ["document: read me"]
    assert seen[0]["request_id"] != seen[1]["request_id"]


@pytest.mark.parametrize("outputs", [[[0.0, 0.0]], [[1.0]], [[float("nan"), 0.0]], [[1.0, float("inf")]]])
def test_remote_outputs_reject_nonfinite_wrong_shape_and_unnormalized_vectors(monkeypatch, outputs):
    space = provider._space("embedding", _space_config())
    backend = provider._backend(_remote_backend())
    monkeypatch.setitem(sys.modules, "managed_provider_http", SimpleNamespace(
        RemoteProviderError=RuntimeError,
        request_json=lambda **kwargs: {
            "space": kwargs["payload"]["space"],
            "request_id": kwargs["payload"]["request_id"],
            "outputs": outputs,
        },
    ))
    with pytest.raises(provider.ProviderError):
        provider._execute(space, backend, "query", ["x"])


@pytest.mark.parametrize("mismatch", ["space", "request_id"])
def test_remote_response_must_match_space_and_request_id(monkeypatch, mismatch):
    space = provider._space("embedding", _space_config())
    backend = provider._backend(_remote_backend())

    def wrong_identity(**kwargs):
        payload = kwargs["payload"]
        return {
            "space": "0" * 64 if mismatch == "space" else payload["space"],
            "request_id": "stale-id" if mismatch == "request_id" else payload["request_id"],
            "outputs": [[1.0, 0.0]],
        }

    monkeypatch.setitem(sys.modules, "managed_provider_http", SimpleNamespace(
        RemoteProviderError=RuntimeError, request_json=wrong_identity,
    ))
    with pytest.raises(provider.ProviderError, match="identity mismatch"):
        provider._execute(space, backend, "query", ["x"])


def test_enrollment_uses_pinned_reference_and_preserves_neighbor_order(tmp_path, monkeypatch):
    space = provider._space("embedding", _space_config())
    backend = provider._backend(_cpu_backend())
    reference = {
        "space": space.identity,
        "reference": "independent pinned golden set v1",
        "query": {"inputs": ["q1", "q2"], "outputs": [[1.0, 0.0], [0.0, 1.0]]},
        "document": {
            "inputs": ["d1", "d2"],
            "outputs": [[1.0, 0.0], [math.cos(0.001), math.sin(0.001)]],
        },
    }
    fixture_path = tmp_path / "pinned.json"
    fixture_bytes = json.dumps(reference, sort_keys=True).encode("utf-8")
    fixture_path.write_bytes(fixture_bytes)
    enrolled = provider.Provider(
        space, backend, None, fixture_path, hashlib.sha256(fixture_bytes).hexdigest(),
    )
    vectors = {
        "query": [[1.0, 0.0], [0.0, 1.0]],
        "document": reference["document"]["outputs"],
    }
    def correct_execution(_space, _backend, kind, _items):
        return vectors[kind]

    monkeypatch.setattr(provider, "_execute", correct_execution)
    provider._enroll(enrolled, backend)
    provider._enroll.cache_clear()
    vectors["document"] = list(reversed(vectors["document"]))
    with pytest.raises(provider.ProviderError, match="neighbor order"):
        provider._enroll(enrolled, backend)

    fixture_path.write_bytes(fixture_bytes + b" ")
    with pytest.raises(provider.ProviderError, match="checksum mismatch"):
        provider._enroll(enrolled, backend)


def test_reranker_enrollment_preserves_pinned_rank_order(tmp_path, monkeypatch):
    rerank_space = provider._space("reranking", {
        **_space_config(), "dimensions": 1, "pooling": "logit", "normalization": "none",
    })
    backend = provider._backend(_cpu_backend())
    reference = {
        "space": rerank_space.identity,
        "reference": "independent reranker golden set v1",
        "rerank": {
            "inputs": [["q1", "d1"], ["q1", "d2"]],
            "outputs": [0.50002, 0.50001],
        },
    }
    fixture_path = tmp_path / "reranker-pinned.json"
    fixture_bytes = json.dumps(reference, sort_keys=True).encode("utf-8")
    fixture_path.write_bytes(fixture_bytes)
    enrolled = provider.Provider(
        rerank_space, backend, None, fixture_path, hashlib.sha256(fixture_bytes).hexdigest(),
    )
    monkeypatch.setattr(
        provider, "_execute", lambda _space, _backend, _kind, _items: [0.50001, 0.50002],
    )
    with pytest.raises(provider.ProviderError, match="rank order"):
        provider._enroll(enrolled, backend)


def test_run_uses_cpu_fallback_after_remote_failure(tmp_path, monkeypatch):
    remote = provider._backend(_remote_backend())
    fallback = provider._backend(_cpu_backend("fallback.bin", "fallback-tokenizer.bin"))
    space = provider._space("embedding", _space_config())
    fixture_path = tmp_path / "fixture.json"
    fixture_path.write_text("{}", encoding="utf-8")
    managed = provider.Provider(space, remote, fallback, fixture_path, hashlib.sha256(b"{}").hexdigest())
    calls = []
    monkeypatch.setattr(provider, "_enroll", lambda _provider, backend: calls.append(("enroll", backend.device)))

    def execute(_space, backend, _kind, _items):
        calls.append(("execute", backend.device))
        if backend.device == "remote":
            raise provider.ProviderError("remote unavailable")
        return [[1.0, 0.0]]

    monkeypatch.setattr(provider, "_execute", execute)
    assert provider.run(managed, "query", ["x"]) == [[1.0, 0.0]]
    assert calls == [("enroll", "remote"), ("execute", "remote"), ("enroll", "cpu"), ("execute", "cpu")]


class _LoopbackHandler(BaseHTTPRequestHandler):
    response_body = b'{"ok":true}'
    trickle = False
    captured_headers = None

    def do_POST(self):
        type(self).captured_headers = dict(self.headers.items())
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        body = self.response_body
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.trickle:
            for byte in body:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.12)
        else:
            self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


@pytest.fixture
def loopback_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_transport_loopback_sends_bearer_without_echoing_secret(loopback_server, monkeypatch, capsys):
    _LoopbackHandler.trickle = False
    _LoopbackHandler.captured_headers = None
    secret = "test-secret-that-must-not-leak"
    monkeypatch.setenv("TEST_PROVIDER_TOKEN", secret)
    host, port = loopback_server.server_address
    result = provider_http.request_json(
        url=f"http://{host}:{port}/embedding", token_env="TEST_PROVIDER_TOKEN",
        ca_file=None, allow_private_http=True, timeout_ms=1500,
        payload={"space": "a" * 64, "request_id": "test-id", "kind": "query", "inputs": ["q"]},
    )
    assert result == {"ok": True}
    assert _LoopbackHandler.captured_headers["Authorization"] == f"Bearer {secret}"
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err


def test_transport_does_not_follow_loopback_redirect(loopback_server, monkeypatch):
    _LoopbackHandler.response_body = b'{"ok":true}'
    _LoopbackHandler.trickle = False
    host, port = loopback_server.server_address

    class RedirectHandler(_LoopbackHandler):
        seen_paths = []

        def do_POST(self):
            type(self).seen_paths.append((self.path, self.headers.get("Authorization")))
            type(self).captured_headers = dict(self.headers.items())
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(302)
            self.send_header("Location", f"http://{host}:{port}/redirect-target")
            self.end_headers()

        def do_GET(self):
            type(self).seen_paths.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()

    # Swap the handler only for this server; no request may reach a redirect target.
    loopback_server.RequestHandlerClass = RedirectHandler
    monkeypatch.setenv("TEST_PROVIDER_TOKEN", "redirect-secret")
    with pytest.raises(provider_http.RemoteProviderError):
        provider_http.request_json(
            url=f"http://{host}:{port}/redirect", token_env="TEST_PROVIDER_TOKEN",
            ca_file=None, allow_private_http=True, timeout_ms=1000,
            payload={"space": "a" * 64, "request_id": "test-id", "kind": "query", "inputs": ["q"]},
        )
    assert RedirectHandler.seen_paths == [("/redirect", "Bearer redirect-secret")]
    assert all(path != "/redirect-target" for path, _auth in RedirectHandler.seen_paths)


def test_transport_trickling_response_obeys_total_deadline(loopback_server, monkeypatch):
    monkeypatch.setattr(_LoopbackHandler, "trickle", True)
    monkeypatch.setattr(_LoopbackHandler, "response_body", b'{"ok":true}')
    host, port = loopback_server.server_address
    monkeypatch.setenv("TEST_PROVIDER_TOKEN", "deadline-secret")
    started = time.monotonic()
    with pytest.raises(provider_http.RemoteProviderError, match="timeout"):
        provider_http.request_json(
            url=f"http://{host}:{port}/slow", token_env="TEST_PROVIDER_TOKEN",
            ca_file=None, allow_private_http=True, timeout_ms=250,
            payload={"space": "a" * 64, "request_id": "test-id", "kind": "query", "inputs": ["q"]},
        )
    assert time.monotonic() - started < 2.0


def _reranker_config(tmp_path, monkeypatch, backend, *, fallback=None, embedding=None):
    reranking = {
        "space": {
            **_space_config(), "dimensions": 1, "pooling": "logit", "normalization": "none",
        },
        "backend": backend,
        "fallback": fallback,
        "fixture_path": str((tmp_path / "reranker-fixture.json").resolve()),
        "fixture_sha256": hashlib.sha256(b"{}").hexdigest(),
    }
    config_path = tmp_path / "reranker-provider.json"
    config_path.write_text(json.dumps({
        "version": 1, "embedding": embedding, "reranking": reranking,
    }), encoding="utf-8")
    provider._load_config.cache_clear()
    monkeypatch.setenv(provider.CONFIG_ENV, str(config_path))
    return provider.configured("reranking")


def _gpu_backend(model_file, tokenizer_file, **extra):
    return {
        "device": "gpu", "model_file": str(model_file.resolve()),
        "tokenizer_file": str(tokenizer_file.resolve()), **extra,
    }


def test_precision_is_only_allowed_for_primary_gpu_reranker(tmp_path, monkeypatch):
    model, tokenizer = tmp_path / "model.bin", tmp_path / "tokenizer.bin"
    backend = _gpu_backend(model, tokenizer, precision="f32")
    embedding_config, _ = _provider_config(tmp_path)
    configured = _reranker_config(
        tmp_path, monkeypatch, backend, embedding=embedding_config["embedding"],
    )
    assert configured.backend.precision == "f32"
    embedding_provider = provider.configured("embedding")
    assert embedding_provider.backend.device == "cpu"
    assert embedding_provider.backend.precision is None
    assert embedding_provider.space.identity == provider._space("embedding", _space_config()).identity

    invalid_backends = [
        {**backend, "precision": "f16"},
        {**_cpu_backend(str(model), str(tokenizer)), "precision": "f32"},
        {**_remote_backend(), "precision": "f32"},
    ]
    for invalid in invalid_backends:
        with pytest.raises(provider.ProviderError):
            _reranker_config(tmp_path, monkeypatch, invalid)

    fallback = _cpu_backend(str(model), str(tokenizer)) | {"precision": "f32"}
    with pytest.raises(provider.ProviderError):
        _reranker_config(tmp_path, monkeypatch, backend, fallback=fallback)

    embedding = {
        "version": 1,
        "embedding": {
            "space": _space_config(), "backend": backend, "fallback": None,
            "fixture_path": str((tmp_path / "embedding-fixture.json").resolve()),
            "fixture_sha256": hashlib.sha256(b"{}").hexdigest(),
        },
        "reranking": None,
    }
    config_path = tmp_path / "embedding-provider.json"
    config_path.write_text(json.dumps(embedding), encoding="utf-8")
    provider._load_config.cache_clear()
    with pytest.raises(provider.ProviderError):
        provider._load_config(str(config_path))


def test_f32_precision_routes_only_through_local_reranker(tmp_path, monkeypatch):
    configured = _reranker_config(
        tmp_path, monkeypatch,
        _gpu_backend(tmp_path / "model.bin", tmp_path / "tokenizer.bin", precision="f32"),
    )
    seen = []

    def run_local(**kwargs):
        seen.append(kwargs)
        return [0.5]

    monkeypatch.setitem(sys.modules, "managed_provider_local", SimpleNamespace(
        LocalProviderError=RuntimeError, run_local=run_local,
    ))
    assert provider._execute(configured.space, configured.backend, "rerank", [["q", "d"]]) == [0.5]
    assert seen[0]["precision"] == "f32"


def _install_fake_openvino(monkeypatch, *, full_device_name="Intel(R) Arc(TM) Pro B50 Graphics",
                           compiled_precision_hint=None):
    import managed_provider_local as local

    compiled_calls = []

    class PrecisionType:
        def __repr__(self):
            return "<Type: 'float32'>"

    precision_f32 = PrecisionType()

    class Compiled:
        def __init__(self, properties):
            self.properties = properties or {}
            self.inputs = []
            self.outputs = []

        def get_property(self, name):
            if name == "EXECUTION_DEVICES":
                return ["GPU.0"]
            if name == "INFERENCE_PRECISION_HINT":
                if compiled_precision_hint is not None:
                    return compiled_precision_hint
                return self.properties.get("INFERENCE_PRECISION_HINT", "f16")
            raise AssertionError(f"unexpected compiled property {name}")

    class Core:
        def read_model(self, *, model):
            return model

        def compile_model(self, model, device, properties=None):
            compiled_calls.append((model, device, properties))
            return Compiled(properties)

        def get_property(self, device, name):
            assert device in ("GPU", "GPU.0") and name == "FULL_DEVICE_NAME"
            return full_device_name

    ov = SimpleNamespace(Core=Core, Type=SimpleNamespace(f32=precision_f32))
    monkeypatch.setitem(sys.modules, "openvino", ov)
    monkeypatch.setitem(sys.modules, "tokenizers", SimpleNamespace(
        Tokenizer=SimpleNamespace(from_buffer=lambda _data: object()),
    ))
    local._CACHE.clear()
    return local, ov, compiled_calls


def _write_pinned_artifacts(tmp_path):
    model_path, tokenizer_path = tmp_path / "model.onnx", tmp_path / "tokenizer.json"
    model_path.write_bytes(b"pinned model")
    tokenizer_path.write_bytes(b"pinned tokenizer")
    return (str(model_path), str(tokenizer_path),
            hashlib.sha256(model_path.read_bytes()).hexdigest(),
            hashlib.sha256(tokenizer_path.read_bytes()).hexdigest())


def test_pinned_artifact_reads_at_most_its_actual_size_plus_one(tmp_path, monkeypatch):
    import io
    import managed_provider_local as local

    data = b"pinned model"
    model = tmp_path / "model.onnx"
    model.write_bytes(data)
    open_path = pathlib.Path.open

    class BoundedStream(io.BytesIO):
        def read(self, size=-1):
            assert size == len(data) + 1
            return super().read(size)

    def open_artifact(path, *args, **kwargs):
        if path == model:
            return BoundedStream(data)
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", open_artifact)
    pin = hashlib.sha256(data).hexdigest()
    assert local._read_pinned(model, pin, local._MODEL_MAX_BYTES)[0] == data


def test_oversized_pinned_artifact_fails_without_opening_it(tmp_path, monkeypatch):
    import managed_provider_local as local

    data = b"pinned model"
    model = tmp_path / "model.onnx"
    model.write_bytes(data)
    original_open = pathlib.Path.open

    def reject_model_open(path, *args, **kwargs):
        if path == model:
            pytest.fail("oversized artifact was opened")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", reject_model_open)
    with pytest.raises(local.LocalProviderError, match="artifact bounds"):
        local._read_pinned(model, hashlib.sha256(data).hexdigest(), len(data) - 1)


@pytest.mark.parametrize(
    ("run_name", "existing", "expected"),
    [("__main__", None, "1"), ("__main__", "4", "4"), ("store_probe", None, None)],
)
def test_managed_blas_default_is_standalone_only(monkeypatch, run_name, existing, expected):
    import runpy

    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "managed")
    if existing is None:
        # Register restoration even when the real CLI sets an initially absent key.
        monkeypatch.setenv("OPENBLAS_NUM_THREADS", "fixture-sentinel")
        monkeypatch.delenv("OPENBLAS_NUM_THREADS")
    else:
        monkeypatch.setenv("OPENBLAS_NUM_THREADS", existing)
    monkeypatch.setattr(sys, "path", list(sys.path))
    host = SimpleNamespace(resolve_store_path=lambda: None, _SUPPRESS_LEGACY_WARNING=False)
    launched = []
    storelib = SimpleNamespace(
        main=lambda **_: launched.append(os.environ.get("OPENBLAS_NUM_THREADS")),
        _refresh_env_state=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "host", host)
    monkeypatch.setitem(sys.modules, "storelib", storelib)

    runpy.run_path(str(SCRIPT_DIR / "store.py"), run_name=run_name)

    assert os.environ.get("OPENBLAS_NUM_THREADS") == expected
    assert launched == ([expected] if run_name == "__main__" else [])


def test_local_cache_separates_gpu_f32_and_default_and_checks_actual_identity(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
    local, ov, compiled_calls = _install_fake_openvino(monkeypatch)
    model_file, tokenizer_file, model_sha256, tokenizer_sha256 = _write_pinned_artifacts(tmp_path)
    default_session, _ = local._load(
        model_file, tokenizer_file, model_sha256, tokenizer_sha256, "gpu",
    )
    precise_session, _ = local._load(
        model_file, tokenizer_file, model_sha256, tokenizer_sha256, "gpu", precision="f32",
    )
    assert default_session is not precise_session
    assert "OPENBLAS_NUM_THREADS" not in os.environ
    assert len(local._CACHE) == 2
    assert compiled_calls[0][2] is None
    assert compiled_calls[1][2] == {"INFERENCE_PRECISION_HINT": ov.Type.f32}
    assert precise_session._compiled.get_property("INFERENCE_PRECISION_HINT") == ov.Type.f32
    assert repr(precise_session._compiled.get_property("INFERENCE_PRECISION_HINT")) == "<Type: 'float32'>"


def test_run_local_forwards_precision_to_loader(monkeypatch):
    import managed_provider_local as local

    seen = []

    class _StubArray:
        size = 0

    class _FakeNumpy:
        @staticmethod
        def asarray(output):
            return _StubArray()

    class _StubSession:
        def run(self, _output_names, _feed):
            return [object()]

    monkeypatch.setitem(sys.modules, "numpy", _FakeNumpy)
    monkeypatch.setattr(local, "_load", lambda *args, **kwargs: (
        seen.append((args, kwargs)) or (_StubSession(), object())
    ))
    monkeypatch.setattr(local, "_build_feed", lambda *_args, **_kwargs: ({}, object()))
    with pytest.raises(local.LocalProviderError, match="score output"):
        local.run_local(
            model_file="model.bin", tokenizer_file="tokenizer.bin",
            model_sha256="a" * 64, tokenizer_sha256="b" * 64,
            device="gpu", max_tokens=8, pooling="logit", dimensions=1,
            kind="rerank", inputs=[["q", "d"]], precision="f32",
        )
    assert seen[0][1]["precision"] == "f32"


def test_f32_precision_refuses_non_b50_gpu(tmp_path, monkeypatch):
    local, _ov, _compiled_calls = _install_fake_openvino(
        monkeypatch, full_device_name="Intel(R) Arc(TM) Pro A50 Graphics",
    )
    model_file, tokenizer_file, model_sha256, tokenizer_sha256 = _write_pinned_artifacts(tmp_path)
    with pytest.raises(local.LocalProviderError, match="Arc B50"):
        local._load(
            model_file, tokenizer_file, model_sha256, tokenizer_sha256, "gpu", precision="f32",
        )


def test_f32_load_refuses_mismatched_compiled_precision(tmp_path, monkeypatch):
    local, _ov, _compiled_calls = _install_fake_openvino(
        monkeypatch, compiled_precision_hint="f16",
    )
    model_file, tokenizer_file, model_sha256, tokenizer_sha256 = _write_pinned_artifacts(tmp_path)
    with pytest.raises(local.LocalProviderError, match="not confirmed"):
        local._load(
            model_file, tokenizer_file, model_sha256, tokenizer_sha256, "gpu", precision="f32",
        )


_LEGACY_RUNTIME_PROBE = """
import sys
scripts = sys.argv[1]
sys.path.insert(0, scripts)
try:
    import embeddings
finally:
    sys.path.remove(scripts)
import managed_provider_directml
try:
    managed_provider_directml.load_configured_onnxruntime()
except ModuleNotFoundError as exc:
    print("MISSING", exc.name)
except Exception as exc:
    print("OTHER", type(exc).__name__)
else:
    print("LOADED")
print("available", embeddings._check_available())
"""


def test_legacy_runtime_selection_survives_scripts_dir_leaving_sys_path(tmp_path):
    """host_canary and the eval scripts import embeddings, then drop the scripts
    directory from sys.path. Selecting the runtime must not need a call-time
    sibling import, or the vector lane silently reads as imports_missing."""
    import subprocess

    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ZMEM_") and k != "PYTHONPATH"}
    env["ZMEM_DATA"] = str(tmp_path / "data")
    env["ZMEM_STORE"] = str(tmp_path / "data" / "store.sqlite")
    env["ZMEM_MODELS_DIR"] = str(tmp_path / "models")
    result = subprocess.run(
        [sys.executable, "-c", _LEGACY_RUNTIME_PROBE, str(SCRIPT_DIR)],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    # Only the sibling import is the regression; model-absent CI legs have no
    # onnxruntime, so "MISSING onnxruntime" is the expected outcome there.
    assert "MISSING managed_provider" not in result.stdout, result.stdout
    import importlib.util
    if importlib.util.find_spec("onnxruntime") is not None:
        assert "LOADED" in result.stdout, result.stdout


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q", *sys.argv[1:]]))
