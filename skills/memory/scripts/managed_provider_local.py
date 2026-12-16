"""Pinned, local ONNX inference for operator-managed embedding/rerank models.

This module is intentionally lazy: importing it does not import an inference
runtime or load artifacts. Model bytes and tokenizer bytes are verified before
either runtime object is constructed, and are passed directly to the loaders
so the bytes consumed are the bytes that were pinned.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from pathlib import Path
from typing import Any


class LocalProviderError(RuntimeError):
    """A generic local provider failure (details are intentionally omitted)."""


_MODEL_MAX_BYTES = 768 * 1024 * 1024
_TOKENIZER_MAX_BYTES = 16 * 1024 * 1024
_MAX_BATCH = 128
_MAX_TEXT_CHARS = 32_768
_MAX_TOKENS = 8192
_CACHE_MAX_ENTRIES = 2
_HEX256 = re.compile(r"^[0-9a-f]{64}$")
_PAST_INPUT = re.compile(r"past_key_values\.(0|[1-9][0-9]?)\.(key|value)")
_CACHE_LOCK = threading.RLock()
_CACHE: dict[
    tuple[str, str, str, str, str, str | None, int, str | None],
    tuple[Any, Any, tuple[tuple[int, ...], tuple[int, ...]]],
] = {}


def _source_metadata(path: Path) -> tuple[int, ...]:
    try:
        info = path.stat()
        if not path.is_file():
            raise LocalProviderError("artifact unavailable")
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    except LocalProviderError:
        raise
    except Exception as exc:
        raise LocalProviderError("artifact unavailable") from exc


def _read_pinned(path: Path, expected: str, byte_limit: int) -> tuple[bytes, tuple[int, ...]]:
    if not isinstance(expected, str) or not _HEX256.fullmatch(expected):
        raise LocalProviderError("invalid artifact pin")
    try:
        before = _source_metadata(path)
        size = before[2]
        if size <= 0 or size > byte_limit:
            raise LocalProviderError("artifact bounds")
        # Bound the allocation by the observed file size. One extra byte
        # detects growth between stat and the read.
        with path.open("rb") as stream:
            data = stream.read(size + 1)
    except LocalProviderError:
        raise
    except Exception as exc:
        raise LocalProviderError("artifact unavailable") from exc
    after = _source_metadata(path)
    if before != after or not data or len(data) > byte_limit or len(data) != size:
        raise LocalProviderError("artifact bounds")
    if hashlib.sha256(data).hexdigest() != expected:
        raise LocalProviderError("artifact pin mismatch")
    return data, after


class _OpenVINOInput:
    def __init__(self, port: Any):
        self.name = port.get_any_name()
        type_name = port.get_element_type().get_type_name()
        if type_name not in ("i32", "i64"):
            raise LocalProviderError("unsupported tensor type")
        self.type = {"i32": "tensor(int32)", "i64": "tensor(int64)"}[type_name]


class _OpenVINOSession:
    """Small adapter matching the ONNX Runtime input/run surface below."""

    def __init__(self, compiled: Any):
        self._compiled = compiled
        self._inputs = [_OpenVINOInput(port) for port in compiled.inputs]
        self._outputs = list(compiled.outputs)

    def get_inputs(self) -> list[Any]:
        return self._inputs

    def run(self, _output_names: Any, feed: dict[str, Any]) -> list[Any]:
        import numpy as np

        request = self._compiled.create_infer_request()
        result = request.infer(feed)
        return [np.asarray(result[port]) for port in self._outputs]


def _decoder_inputs(names: dict[str, Any], feed: dict[str, Any], batch: int) -> None:
    """Bind empty past state for an ONNX decoder used without generation."""
    import numpy as np

    pending = names.keys() - feed.keys()
    if not pending:
        return
    layers: dict[int, set[str]] = {}
    for name in pending:
        match = _PAST_INPUT.fullmatch(name)
        if match is None:
            raise LocalProviderError("unsupported model inputs")
        index, part = match.groups()
        item = names[name]
        shape = getattr(item, "shape", ())
        dtype = {"tensor(float)": np.float32, "tensor(float16)": np.float16}.get(item.type)
        if (not dtype or not isinstance(shape, (list, tuple)) or len(shape) != 4
                or type(shape[1]) is not int or not 1 <= shape[1] <= 256
                or (shape[2] != 0 and not isinstance(shape[2], str))
                or type(shape[3]) is not int or not 1 <= shape[3] <= 512):
            raise LocalProviderError("unsupported decoder cache input")
        layers.setdefault(int(index), set()).add(part)
        feed[name] = np.empty((batch, shape[1], 0, shape[3]), dtype=dtype)
    if ("position_ids" not in feed or len(layers) > 64 or set(layers) != set(range(len(layers)))
            or any(parts != {"key", "value"} for parts in layers.values())):
        raise LocalProviderError("unsupported decoder cache layout")


def _load(
    model_file: str, tokenizer_file: str, model_sha256: str,
    tokenizer_sha256: str, device: str, *, precision: str | None = None,
    adapter_index: int = 0, runtime_dir: str | None = None,
) -> tuple[Any, Any]:
    if not isinstance(model_file, str) or not model_file or not isinstance(tokenizer_file, str) or not tokenizer_file:
        raise LocalProviderError("invalid artifact")
    if not isinstance(model_sha256, str) or not _HEX256.fullmatch(model_sha256):
        raise LocalProviderError("invalid artifact pin")
    if not isinstance(tokenizer_sha256, str) or not _HEX256.fullmatch(tokenizer_sha256):
        raise LocalProviderError("invalid artifact pin")
    if precision is not None and (device != "gpu" or precision != "f32"):
        raise LocalProviderError("unsupported precision override")
    try:
        model_path = Path(model_file).resolve(strict=True)
        tokenizer_path = Path(tokenizer_file).resolve(strict=True)
    except Exception as exc:
        raise LocalProviderError("artifact unavailable") from exc
    key = (
        str(model_path), model_sha256, str(tokenizer_path), tokenizer_sha256,
        device, precision, adapter_index, runtime_dir,
    )
    with _CACHE_LOCK:
        current_meta = (_source_metadata(model_path), _source_metadata(tokenizer_path))
        cached = _CACHE.get(key)
        if cached is not None and cached[2] == current_meta:
            return cached[0], cached[1]
        model_data, model_meta = _read_pinned(model_path, model_sha256, _MODEL_MAX_BYTES)
        tokenizer_data, tokenizer_meta = _read_pinned(tokenizer_path, tokenizer_sha256, _TOKENIZER_MAX_BYTES)
        verified_meta = (model_meta, tokenizer_meta)
        if verified_meta != current_meta:
            raise LocalProviderError("artifact changed during load")
        try:
            from tokenizers import Tokenizer
            tokenizer = Tokenizer.from_buffer(tokenizer_data)
            if device == "cpu":
                from managed_provider_directml import load_onnxruntime

                ort = load_onnxruntime(runtime_dir)

                options = ort.SessionOptions()
                options.intra_op_num_threads = min(2, max(1, os.cpu_count() or 1))
                options.inter_op_num_threads = 1
                options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                for key_name in ("session.intra_op.allow_spinning", "session.inter_op.allow_spinning"):
                    try:
                        options.add_session_config_entry(key_name, "0")
                    except Exception:
                        pass
                session = ort.InferenceSession(
                    model_data, sess_options=options, providers=["CPUExecutionProvider"]
                )
                if session.get_providers() != ["CPUExecutionProvider"]:
                    raise LocalProviderError("CPU provider unavailable")
            elif device == "directml":
                from managed_provider_directml import create_session

                session = create_session(model_data, adapter_index=adapter_index, runtime_dir=runtime_dir)
            elif device == "gpu":
                import openvino as ov

                core = ov.Core()
                model = core.read_model(model=model_data)
                del model_data  # OpenVINO owns the parsed weights.
                properties = {"INFERENCE_PRECISION_HINT": ov.Type.f32} if precision == "f32" else None
                compiled = core.compile_model(model, "GPU", properties) if properties else core.compile_model(model, "GPU")
                del model
                actual = compiled.get_property("EXECUTION_DEVICES")
                raw_devices = actual.split(",") if isinstance(actual, str) else actual
                devices = [str(part).strip().upper() for part in raw_devices if str(part).strip()]
                if not devices or any(part != "GPU" and not part.startswith("GPU.") for part in devices):
                    raise LocalProviderError("GPU execution not confirmed")
                if precision == "f32":
                    for device_name in devices:
                        full_name = str(core.get_property(device_name, "FULL_DEVICE_NAME"))
                        if "INTEL(R) ARC(TM) PRO B50 GRAPHICS" not in full_name.upper():
                            raise LocalProviderError("f32 precision override requires Intel Arc B50")
                    actual_precision = compiled.get_property("INFERENCE_PRECISION_HINT")
                    if actual_precision != ov.Type.f32:
                        raise LocalProviderError("f32 inference precision not confirmed")
                session = _OpenVINOSession(compiled)
            else:
                raise LocalProviderError("unsupported device")
        except LocalProviderError:
            raise
        except Exception as exc:
            raise LocalProviderError("local runtime unavailable") from exc
        # Keep the cache bounded. Evicting an old session releases its references.
        if cached is None and len(_CACHE) >= _CACHE_MAX_ENTRIES:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = (session, tokenizer, verified_meta)
        return session, tokenizer


def _validate_inputs(kind: str, inputs: list, max_tokens: int) -> list[str] | list[tuple[str, str]]:
    if not isinstance(inputs, list) or len(inputs) > _MAX_BATCH:
        raise LocalProviderError("invalid batch")
    if kind in ("query", "document"):
        if any(not isinstance(item, str) or len(item) > _MAX_TEXT_CHARS for item in inputs):
            raise LocalProviderError("invalid input")
        return inputs
    if kind == "rerank":
        pairs: list[tuple[str, str]] = []
        for item in inputs:
            if (not isinstance(item, (list, tuple)) or len(item) != 2
                    or any(not isinstance(part, str) or len(part) > _MAX_TEXT_CHARS for part in item)):
                raise LocalProviderError("invalid pair")
            pairs.append((item[0], item[1]))
        return pairs
    raise LocalProviderError("invalid task")


def _build_feed(
    session: Any, tokenizer: Any, texts: list[str], max_tokens: int,
    pairs: list[tuple[str, str]] | None = None,
) -> tuple[dict[str, Any], Any]:
    import numpy as np

    rows = []
    type_rows = []
    mask_rows = []
    truncating = None
    for index, text in enumerate(texts):
        if pairs is None:
            encoding = tokenizer.encode(text)
        else:
            first, second = pairs[index]
            encoding = tokenizer.encode(first, second)
        if len(encoding.ids) > max_tokens:
            # Configure a call-local clone so truncation keeps special tokens
            # and concurrent requests continue using the pinned tokenizer.
            if truncating is None:
                truncating = type(tokenizer).from_str(tokenizer.to_str())
                truncating.enable_truncation(max_length=max_tokens, strategy="longest_first")
            if pairs is None:
                encoding = truncating.encode(text)
            else:
                original_sequences = set(encoding.sequence_ids)
                encoding = truncating.encode(first, second)
                sequence_ids = list(encoding.sequence_ids)
                if first and 0 in original_sequences and 0 not in sequence_ids:
                    raise LocalProviderError("pair truncation dropped first segment")
                if second and 1 in original_sequences and 1 not in sequence_ids:
                    raise LocalProviderError("pair truncation dropped second segment")
            if len(encoding.ids) > max_tokens:
                raise LocalProviderError("encoding exceeds token limit")
        ids = list(encoding.ids)
        type_ids = list(encoding.type_ids)
        attention_mask = list(encoding.attention_mask)
        if not (len(ids) == len(type_ids) == len(attention_mask)):
            raise LocalProviderError("invalid encoding")
        type_rows.append(type_ids)
        mask_rows.append(attention_mask)
        rows.append(ids)
    if any(not row or len(type_rows[index]) != len(row) or len(mask_rows[index]) != len(row)
           or not any(mask_rows[index]) for index, row in enumerate(rows)):
        raise LocalProviderError("empty encoding")
    width = max(map(len, rows)) if rows else 0
    pad_id = tokenizer.padding["pad_id"] if tokenizer.padding else 0
    if type(pad_id) is not int or pad_id < 0:
        raise LocalProviderError("invalid tokenizer padding")
    ids = np.full((len(rows), width), pad_id, dtype=np.int64)
    mask = np.zeros((len(rows), width), dtype=np.int64)
    types = np.zeros((len(rows), width), dtype=np.int64)
    for index, row in enumerate(rows):
        ids[index, :len(row)] = row
        mask[index, :len(row)] = mask_rows[index]
        types[index, :len(row)] = type_rows[index]
    inputs = session.get_inputs()
    names = {item.name: item for item in inputs}
    if "input_ids" not in names or "attention_mask" not in names:
        raise LocalProviderError("unsupported model inputs")

    def typed(value: Any, item: Any) -> Any:
        type_name = str(getattr(item, "type", ""))
        if "int32" in type_name:
            return value.astype(np.int32)
        if "int64" in type_name:
            return value.astype(np.int64)
        raise LocalProviderError("unsupported tensor type")

    feed = {"input_ids": typed(ids, names["input_ids"]),
            "attention_mask": typed(mask, names["attention_mask"])}
    if "token_type_ids" in names:
        feed["token_type_ids"] = typed(types, names["token_type_ids"])
    if "position_ids" in names:
        positions = np.maximum(np.cumsum(mask, axis=1) - 1, 0)
        feed["position_ids"] = typed(positions, names["position_ids"])
    _decoder_inputs(names, feed, len(texts))
    return feed, mask


def run_local(
    *, model_file: str, tokenizer_file: str, model_sha256: str, tokenizer_sha256: str,
    device: str, max_tokens: int, pooling: str, dimensions: int, kind: str,
    inputs: list, precision: str | None = None,
    adapter_index: int = 0, runtime_dir: str | None = None,
) -> list:
    """Run pinned local inference and return normalized vectors or scalar logits."""
    if (type(max_tokens) is not int or not 1 <= max_tokens <= _MAX_TOKENS
            or type(dimensions) is not int or not 1 <= dimensions <= 65_536):
        raise LocalProviderError("invalid model bounds")
    if device not in ("cpu", "gpu", "directml"):
        raise LocalProviderError("unsupported device")
    if device != "directml" and adapter_index != 0:
        raise LocalProviderError("adapter index requires the DirectML backend")
    if device == "gpu" and runtime_dir is not None:
        raise LocalProviderError("ONNX Runtime directory does not apply to OpenVINO")
    if type(adapter_index) is not int or not 0 <= adapter_index <= 63:
        raise LocalProviderError("invalid DirectML adapter index")
    if precision is not None and (device != "gpu" or precision != "f32"):
        raise LocalProviderError("unsupported precision override")
    if precision is not None and kind != "rerank":
        raise LocalProviderError("precision override is only supported for reranking")
    if kind in ("query", "document") and pooling not in ("mean", "last"):
        raise LocalProviderError("unsupported pooling")
    if kind == "rerank" and (pooling != "logit" or dimensions != 1):
        raise LocalProviderError("unsupported pooling")
    checked_inputs = _validate_inputs(kind, inputs, max_tokens)
    if not checked_inputs:
        return []
    local_runtime_options = (
        {"adapter_index": adapter_index, "runtime_dir": runtime_dir}
        if device == "directml" or runtime_dir is not None else {}
    )
    session, tokenizer = _load(
        model_file, tokenizer_file, model_sha256, tokenizer_sha256, device,
        precision=precision, **local_runtime_options,
    )
    texts = ["" for _ in checked_inputs] if kind == "rerank" else checked_inputs
    try:
        feed, mask = _build_feed(
            session, tokenizer, texts, max_tokens,
            pairs=checked_inputs if kind == "rerank" else None,
        )
    except LocalProviderError:
        raise
    except Exception as exc:
        raise LocalProviderError("local input preparation failed") from exc
    try:
        output_names = None
        if kind != "rerank" and any(_PAST_INPUT.fullmatch(name) for name in feed):
            if "last_hidden_state" not in {item.name for item in session.get_outputs()}:
                raise LocalProviderError("unsupported decoder embedding output")
            output_names = ["last_hidden_state"]
        outputs = session.run(output_names, feed)
        import numpy as np
        arrays = [np.asarray(output) for output in outputs]
        if kind == "rerank":
            candidates = [array.reshape(len(texts), -1) for array in arrays
                          if array.size == len(texts)]
            if len(candidates) != 1 or candidates[0].shape != (len(texts), 1):
                raise LocalProviderError("invalid score output")
            scores = candidates[0][:, 0].astype(np.float32)
            if not np.isfinite(scores).all():
                raise LocalProviderError("non-finite output")
            return [float(value) for value in scores]
        hidden = [array for array in arrays if array.ndim == 3
                  and array.shape[0] == len(texts) and array.shape[1] == mask.shape[1]
                  and array.shape[2] == dimensions]
        if len(hidden) != 1:
            raise LocalProviderError("invalid embedding output")
        states = hidden[0].astype(np.float32, copy=False)
        if not np.isfinite(states).all():
            raise LocalProviderError("non-finite output")
        if pooling == "mean":
            weights = mask[:, :, None].astype(np.float32)
            pooled = (states * weights).sum(axis=1) / np.maximum(weights.sum(axis=1), 1.0)
        else:
            last = np.where(mask != 0, np.arange(mask.shape[1]), -1).max(axis=1)
            pooled = states[np.arange(len(texts)), last]
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        if not np.isfinite(norms).all() or np.any(norms <= 1e-12):
            raise LocalProviderError("invalid embedding norm")
        vectors = (pooled / norms).astype(np.float32)
        return [row.tolist() for row in vectors]
    except LocalProviderError:
        raise
    except Exception as exc:
        raise LocalProviderError("local inference failed") from exc
