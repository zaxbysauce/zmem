"""Windows DirectML adapter for pinned local ONNX models."""

from __future__ import annotations

import importlib
from importlib.machinery import PathFinder
import os
from pathlib import Path
import sys
from threading import Lock

# Import the sibling eagerly: a caller may drop this directory from sys.path
# after importing embeddings, so a call-time import would fail and read as a
# missing runtime.
from managed_provider import ProviderError, configured
from managed_provider_local import LocalProviderError


_RUNTIME_IMPORT_LOCK = Lock()


class _SequentialSession:
    """DirectML permits only one concurrent Run per inference session."""

    def __init__(self, session):
        self._session = session
        self._run_lock = Lock()

    def get_inputs(self):
        return self._session.get_inputs()

    def get_outputs(self):
        return self._session.get_outputs()

    def run(self, output_names, feed):
        with self._run_lock:
            return self._session.run(output_names, feed)


def load_onnxruntime(runtime_dir: str | None):
    # Legacy and managed consumers share sys.modules and this import lock.
    with _RUNTIME_IMPORT_LOCK:
        return _load_onnxruntime(runtime_dir)


def _load_onnxruntime(runtime_dir: str | None):
    if runtime_dir is None:
        import onnxruntime

        return onnxruntime
    root = Path(runtime_dir).resolve(strict=True)
    if not root.is_dir():
        raise LocalProviderError("DirectML runtime directory is unavailable")
    # The optional directory isolates the DirectML wheel from a system CPU
    # install. Never reload a native module already imported from elsewhere.
    importlib.invalidate_caches()
    spec = PathFinder.find_spec("onnxruntime", [str(root)])
    if spec is None or spec.origin is None or not Path(spec.origin).resolve().is_relative_to(root):
        raise LocalProviderError("the configured DirectML runtime was not found")
    sys.path.insert(0, str(root))
    try:
        runtime = importlib.import_module("onnxruntime")
    finally:
        sys.path.remove(str(root))
    if not Path(runtime.__file__).resolve().is_relative_to(root):
        raise LocalProviderError("the configured DirectML runtime was not loaded")
    return runtime


def load_configured_onnxruntime():
    """Select the process-wide managed runtime for legacy ONNX consumers."""
    try:
        for family in ("embedding", "reranking"):
            provider = configured(family)
            if provider is not None and provider.backend.runtime_dir is not None:
                return load_onnxruntime(provider.backend.runtime_dir)
    except ProviderError:
        # An invalid managed setup does not disable the legacy CPU profiles.
        pass
    return load_onnxruntime(None)


def create_session(model_bytes: bytes, *, adapter_index: int, runtime_dir: str | None):
    if os.name != "nt":
        raise LocalProviderError("DirectML requires Windows")
    ort = load_onnxruntime(runtime_dir)
    provider = "DmlExecutionProvider"
    if provider not in ort.get_available_providers():
        raise LocalProviderError("DirectML execution provider is unavailable")
    options = ort.SessionOptions()
    options.enable_mem_pattern = False
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        model_bytes, sess_options=options,
        providers=[(provider, {"device_id": adapter_index})],
    )
    if session.get_providers()[:1] != [provider]:
        raise LocalProviderError("DirectML session fell back to CPU")
    session.disable_fallback()
    return _SequentialSession(session)
