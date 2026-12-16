"""Operator-owned provider configuration and model-space enrollment."""

from __future__ import annotations

from dataclasses import dataclass, replace
from contextvars import ContextVar
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import time
from uuid import uuid4

from schema_meta import MANAGED_EMBEDDING_MARKER_PREFIX as MARKER_PREFIX

CONFIG_ENV = "ZMEM_PROVIDER_CONFIG"
PROFILE = "managed"
MAX_BATCH = 16
MAX_INPUT = 16000
MAX_DIMENSIONS = 4096
_HEX = re.compile(r"[a-f0-9]{64}\Z")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_deadline = ContextVar("managed_provider_deadline", default=None)


class ProviderError(RuntimeError):
    """An operator-controlled provider cannot safely serve this request."""


class ProviderDeadlineError(ProviderError):
    """The recall-wide deadline was exhausted."""


class ProviderTransportError(ProviderError):
    """The remote provider could not be reached (timeout or transport failure)."""


class ProviderInputError(ProviderError):
    """The caller supplied malformed or empty inference inputs."""


def _shape(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ProviderError("invalid provider configuration fields")


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ProviderError("invalid provider numeric limit")
    return value


def _string(value, limit, *, empty=False):
    if not isinstance(value, str) or not (0 if empty else 1) <= len(value) <= limit:
        raise ProviderError("invalid provider text field")
    return value


def _digest(value):
    if not isinstance(value, str) or not _HEX.fullmatch(value):
        raise ProviderError("invalid provider SHA-256 pin")
    return value


def _path(value):
    path = Path(_string(value, 1024))
    if not path.is_absolute():
        raise ProviderError("provider artifact paths must be absolute")
    return path


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ProviderError("duplicate provider JSON field")
        obj[key] = value
    return obj


def _invalid_constant(_value):
    raise ProviderError("nonfinite provider JSON number")


def _json_file(path, limit, sha256=None):
    try:
        with path.open("rb") as file:
            data = file.read(limit + 1)
        if not data or len(data) > limit:
            raise ProviderError("provider JSON artifact exceeds its size limit")
        if sha256 is not None and hashlib.sha256(data).hexdigest() != sha256:
            raise ProviderError("provider enrollment fixture checksum mismatch")
        return json.loads(data, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (OSError, ValueError, RecursionError):
        raise ProviderError("provider JSON artifact is unavailable or invalid") from None


@dataclass(frozen=True)
class ModelSpace:
    family: str
    revision: str
    model_sha256: str
    tokenizer_sha256: str
    dimensions: int
    max_tokens: int
    pooling: str
    normalization: str
    query_instruction: str
    document_instruction: str

    @property
    def identity(self) -> str:
        fields = dict(vars(self), contract=1)
        canonical = json.dumps(fields, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()

    @property
    def marker(self) -> str:
        return MARKER_PREFIX + self.identity


@dataclass(frozen=True)
class Backend:
    device: str
    model_file: str | None = None
    tokenizer_file: str | None = None
    url: str | None = None
    token_env: str | None = None
    ca_file: str | None = None
    allow_private_http: bool = False
    timeout_ms: int = 2000
    precision: str | None = None
    adapter_index: int = 0
    runtime_dir: str | None = None


@dataclass(frozen=True)
class Provider:
    space: ModelSpace
    backend: Backend
    fallback: Backend | None
    fixture_path: Path
    fixture_sha256: str


def _space(family, value):
    _shape(value, (
        "revision", "model_sha256", "tokenizer_sha256", "dimensions", "max_tokens",
        "pooling", "normalization", "query_instruction", "document_instruction",
    ))
    pooling, normalization = value["pooling"], value["normalization"]
    dimensions = _integer(value["dimensions"], 1, MAX_DIMENSIONS)
    if family == "embedding":
        if pooling not in ("mean", "last") or normalization != "l2":
            raise ProviderError("embedding space requires mean/last pooling and L2 normalization")
    elif pooling != "logit" or normalization != "none" or dimensions != 1:
        raise ProviderError("reranking space requires one scalar logit")
    return ModelSpace(
        family, _string(value["revision"], 128), _digest(value["model_sha256"]),
        _digest(value["tokenizer_sha256"]), dimensions, _integer(value["max_tokens"], 1, 4096),
        pooling, normalization, _string(value["query_instruction"], 1024, empty=True),
        _string(value["document_instruction"], 1024, empty=True),
    )


def _backend(value):
    if not isinstance(value, dict):
        raise ProviderError("invalid provider backend")
    device = value.get("device")
    if device in ("cpu", "gpu", "directml"):
        precision = value.get("precision")
        expected_fields = ("device", "model_file", "tokenizer_file")
        adapter_index = 0
        runtime_dir = None
        if device == "directml":
            if "adapter_index" in value:
                expected_fields += ("adapter_index",)
                adapter_index = _integer(value["adapter_index"], 0, 63)
            if "runtime_dir" in value:
                expected_fields += ("runtime_dir",)
                runtime_dir = str(_path(value["runtime_dir"]))
        if precision is not None:
            if device != "gpu" or precision != "f32":
                raise ProviderError("precision override requires GPU f32")
            expected_fields += ("precision",)
        _shape(value, expected_fields)
        return Backend(
            device, str(_path(value["model_file"])), str(_path(value["tokenizer_file"])),
            precision=precision, adapter_index=adapter_index, runtime_dir=runtime_dir,
        )
    if device != "remote":
        raise ProviderError("unknown provider device")
    _shape(value, ("device", "url", "token_env", "ca_file", "allow_private_http", "timeout_ms"))
    token_env = _string(value["token_env"], 128)
    if not _ENV_NAME.fullmatch(token_env) or type(value["allow_private_http"]) is not bool:
        raise ProviderError("invalid remote provider policy")
    return Backend(
        device, url=_string(value["url"], 2048), token_env=token_env,
        ca_file=None if value["ca_file"] is None else str(_path(value["ca_file"])),
        allow_private_http=value["allow_private_http"],
        timeout_ms=_integer(value["timeout_ms"], 100, 10000),
    )


def _provider(family, value):
    if value is None:
        return None
    _shape(value, ("space", "backend", "fallback", "fixture_path", "fixture_sha256"))
    fallback = _backend(value["fallback"]) if value["fallback"] is not None else None
    if fallback is not None and fallback.device != "cpu":
        raise ProviderError("managed fallback must be local CPU")
    backend = _backend(value["backend"])
    if backend.precision is not None and family != "reranking":
        raise ProviderError("precision override is only supported for reranking")
    if fallback is not None and fallback.precision is not None:
        raise ProviderError("managed fallback cannot override precision")
    return Provider(
        _space(family, value["space"]), backend, fallback,
        _path(value["fixture_path"]), _digest(value["fixture_sha256"]),
    )


@lru_cache(maxsize=8)
def _load_config_cached(path, mtime_ns, size, inode, ctime_ns):
    return _load_config_uncached(path)


def _load_config(path):
    # Keyed on (path, mtime_ns, size, inode, ctime_ns) so an in-place edit or
    # an atomic replacement of the config (even one preserving size and
    # mtime) is picked up by a long-lived process (the hub) without a restart.
    try:
        stat = os.stat(path)
        key = (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)
    except OSError:
        key = (None, None, None, None)
    return _load_config_cached(path, *key)


_load_config.cache_clear = _load_config_cached.cache_clear


def _load_config_uncached(path):
    configuration = _json_file(_path(path), 32768)
    _shape(configuration, ("version", "embedding", "reranking"))
    if type(configuration["version"]) is not int or configuration["version"] != 1:
        raise ProviderError("unknown provider configuration version")
    providers = _provider("embedding", configuration["embedding"]), _provider("reranking", configuration["reranking"])
    runtime_dirs = {
        os.path.normcase(entry.backend.runtime_dir): entry.backend.runtime_dir
        for entry in providers if entry is not None and entry.backend.runtime_dir is not None
    }
    if len(runtime_dirs) > 1:
        raise ProviderError("DirectML requires a single ONNX Runtime directory per process")
    if not runtime_dirs:
        return providers

    # CPU and DirectML share the native ONNX Runtime import. Route all local
    # ONNX roles, including CPU fallback, through the same distribution.
    runtime_dir = next(iter(runtime_dirs.values()))

    def bind(backend):
        if backend is not None and backend.device in ("cpu", "directml"):
            return replace(backend, runtime_dir=runtime_dir)
        return backend

    return tuple(
        replace(entry, backend=bind(entry.backend), fallback=bind(entry.fallback))
        if entry is not None else None
        for entry in providers
    )


def configured(family):
    path = os.environ.get(CONFIG_ENV)
    if not path:
        return None
    embedding, reranking = _load_config(path)
    return embedding if family == "embedding" else reranking


def selected_embedding():
    provider = configured("embedding")
    if provider is None:
        raise ProviderError("managed embedding profile requires a configured embedding provider")
    if os.environ.get("ZMEM_EMBEDDING_WORKER") == "1":
        raise ProviderError("managed embedding profile cannot use the MiniLM worker")
    return provider


def reranker_descriptor():
    """The configured managed reranker's identity fields (issue #558 AC3,
    owner in-scope ruling 2026-12-10).

    marker/revision/max_tokens only — artifact sha256 pins, backend
    endpoints and the bearer secret are never serialized. None when no
    reranking provider is configured: honest absence, never a failure."""
    provider = configured("reranking")
    if provider is None:
        return None
    space = provider.space
    return {
        "marker": space.marker,
        "revision": space.revision,
        "max_tokens": space.max_tokens,
    }


def _inputs(space, kind, items):
    if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_BATCH:
        raise ProviderInputError("provider batch exceeds its input limit")
    def text(value):
        if not isinstance(value, str) or not value:
            raise ProviderInputError("invalid provider text field")
        return value[:MAX_INPUT]

    if kind == "rerank":
        if any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in items):
            raise ProviderInputError("invalid provider input pair")
        return [
            [space.query_instruction + text(query),
             space.document_instruction + text(document)]
            for query, document in items
        ]
    prefix = space.query_instruction if kind == "query" else space.document_instruction
    # Match the normal store's accepted text while bounding model input before
    # adding instructions. This is shared by writes, queries, and rebuilds.
    return [prefix + text(value) for value in items]


def _float(value):
    if type(value) not in (float, int) or abs(value) > 1e20 or not math.isfinite(value):
        raise ProviderError("invalid provider numeric output")
    return float(value)


def _results(space, kind, rows, count):
    if not isinstance(rows, list) or len(rows) != count:
        raise ProviderError("invalid provider output count")
    if kind == "rerank":
        return [_float(row) for row in rows]
    results = []
    for row in rows:
        if not isinstance(row, list) or len(row) != space.dimensions:
            raise ProviderError("invalid provider vector dimensions")
        values = [_float(value) for value in row]
        if abs(math.hypot(*values) - 1.0) > 1e-4:
            raise ProviderError("provider embedding is not unit normalized")
        results.append(values)
    return results


def _execute(space, backend, kind, items):
    inputs = _inputs(space, kind, items)
    deadline = _deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise ProviderDeadlineError("provider deadline exhausted")
    if backend.device == "remote":
        from managed_provider_http import RemoteProviderError, request_json

        request_id = uuid4().hex
        try:
            timeout_ms = backend.timeout_ms
            deadline_clipped = False
            if deadline is not None:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                deadline_clipped = remaining_ms <= timeout_ms
                timeout_ms = min(timeout_ms, remaining_ms)
                if timeout_ms < 1:
                    raise ProviderDeadlineError("provider deadline exhausted")
            data = request_json(
                url=backend.url, token_env=backend.token_env, ca_file=backend.ca_file,
                allow_private_http=backend.allow_private_http, timeout_ms=timeout_ms,
                payload={"space": space.identity, "request_id": request_id, "kind": kind, "inputs": inputs},
            )
        except RemoteProviderError as exc:
            if deadline_clipped and str(exc) == "timeout":
                raise ProviderDeadlineError("provider deadline exhausted") from None
            if str(exc) in ("timeout", "transport_error"):
                raise ProviderTransportError("remote provider request failed") from None
            raise ProviderError("remote provider request failed") from None
        if (not isinstance(data, dict) or set(data) != {"space", "request_id", "outputs"}
                or data["space"] != space.identity or data["request_id"] != request_id):
            raise ProviderError("remote provider identity mismatch")
        rows = data["outputs"]
    else:
        from managed_provider_local import LocalProviderError, run_local

        local_runtime_options = (
            {"adapter_index": backend.adapter_index, "runtime_dir": backend.runtime_dir}
            if backend.device == "directml" or backend.runtime_dir is not None else {}
        )
        try:
            rows = run_local(
                model_file=backend.model_file, tokenizer_file=backend.tokenizer_file,
                model_sha256=space.model_sha256, tokenizer_sha256=space.tokenizer_sha256,
                device=backend.device, max_tokens=space.max_tokens, pooling=space.pooling,
                dimensions=space.dimensions, kind=kind, inputs=inputs,
                precision=backend.precision, **local_runtime_options,
            )
        except LocalProviderError:
            raise ProviderError("local provider request failed") from None
    # Local ONNX runs in process and cannot be cancelled. As with the legacy
    # local scorer, discard a result that finishes after the wall-clock budget.
    if deadline is not None and time.monotonic() >= deadline:
        raise ProviderDeadlineError("provider deadline exhausted")
    return _results(space, kind, rows, len(inputs))


def _reference_inputs(kind, items):
    if not isinstance(items, list) or not 2 <= len(items) <= MAX_BATCH:
        raise ProviderError("provider enrollment requires at least two reference inputs")
    if kind == "rerank":
        if any(not isinstance(pair, list) or len(pair) != 2 for pair in items):
            raise ProviderError("invalid reference input pair")
        return items
    if any(not isinstance(item, str) for item in items) or len(set(items)) < 2:
        raise ProviderError("embedding enrollment inputs must be distinct texts")
    return items


def _dot(left, right):
    return math.fsum(a * b for a, b in zip(left, right, strict=True))


@lru_cache(maxsize=32)
def _enroll(provider, backend):
    fixture = _json_file(provider.fixture_path, 4 * 1024 * 1024, provider.fixture_sha256)
    kinds = ("query", "document") if provider.space.family == "embedding" else ("rerank",)
    _shape(fixture, ("space", "reference", *kinds))
    if fixture["space"] != provider.space.identity:
        raise ProviderError("provider enrollment is for a different model space")
    _string(fixture["reference"], 256)
    actual, expected = {}, {}
    for kind in kinds:
        case = fixture[kind]
        _shape(case, ("inputs", "outputs"))
        items = _reference_inputs(kind, case["inputs"])
        expected[kind] = _results(provider.space, kind, case["outputs"], len(items))
        actual[kind] = _execute(provider.space, backend, kind, items)
        if kind == "rerank":
            if any(abs(a - b) > 1e-4 for a, b in zip(actual[kind], expected[kind], strict=True)):
                raise ProviderError("provider enrollment ranking scores differ")
        elif any(1 - _dot(a, b) > 1e-5 for a, b in zip(actual[kind], expected[kind], strict=True)):
            raise ProviderError("provider enrollment embedding differs")
    if kinds == ("rerank",):
        count = len(actual["rerank"])
        if sorted(range(count), key=lambda i: -actual["rerank"][i]) != sorted(
                range(count), key=lambda i: -expected["rerank"][i]):
            raise ProviderError("provider enrollment rank order differs")
    else:
        docs = range(len(actual["document"]))
        for query, reference in zip(actual["query"], expected["query"], strict=True):
            if sorted(docs, key=lambda i: -_dot(query, actual["document"][i])) != sorted(
                    docs, key=lambda i: -_dot(reference, expected["document"][i])):
                raise ProviderError("provider enrollment neighbor order differs")


def run(provider, kind, items, *, deadline=None):
    if kind not in (("query", "document") if provider.space.family == "embedding" else ("rerank",)):
        raise ProviderError("invalid provider request purpose")
    # Reject malformed requests before enrollment or fallback can do any work.
    _inputs(provider.space, kind, items)
    token = _deadline.set(deadline)
    try:
        try:
            if deadline is not None and time.monotonic() >= deadline:
                raise ProviderDeadlineError("provider deadline exhausted")
            _enroll(provider, provider.backend)
            return _execute(provider.space, provider.backend, kind, items)
        except ProviderDeadlineError:
            raise
        except ProviderError:
            if provider.fallback is None:
                raise
        if deadline is not None and time.monotonic() >= deadline:
            raise ProviderDeadlineError("provider deadline exhausted")
        _enroll(provider, provider.fallback)
        return _execute(provider.space, provider.fallback, kind, items)
    finally:
        _deadline.reset(token)


def verify_embedding_backend():
    """On-demand enrolled-backend canary verdict (issue #558, checks C2/FB-012).

    Shared by doctor --verify-embeddings and embedding-health --verify.
    Re-runs enrollment against the configured embedding backend and returns
    {"status", "detail"}: `verified`, `unreachable` (a ProviderTransportError:
    timeout or transport failure) or `failed` (any other failure). Details are
    the constant provider error categories — never URLs or credentials."""
    try:
        provider = selected_embedding()
        _enroll.cache_clear()
        _enroll(provider, provider.backend)
    except Exception as exc:  # noqa: BLE001
        detail = str(exc) or type(exc).__name__
        status = "unreachable" if isinstance(exc, ProviderTransportError) else "failed"
        return {"status": status, "detail": detail[:200]}
    return {"status": "verified", "detail": "enrollment canary passed"}


def pack_vector(vector):
    return struct.pack(f"<{len(vector)}f", *vector)
