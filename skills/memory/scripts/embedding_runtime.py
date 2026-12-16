"""Load the existing verified inference pipeline in the foreground worker."""
from __future__ import annotations

import os
import platform

import embed_profiles
from embedding_identity import expected_manifest


def load_backend():
    profile = embed_profiles.resolve_active_profile()
    manifest = expected_manifest(profile)
    if profile == "fake":
        return {**manifest, "runtime": platform.python_version()}, embed_profiles.fake_embed

    # This process owns inference only. Prevent ambient client autodownload
    # opt-ins from making the worker fetch an artifact at startup.
    os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
    import embeddings
    from managed_provider_directml import load_configured_onnxruntime

    # A worker startup is a read-side probe, not evidence that the local
    # embedding path is degraded. Only local loads own the shared notice.
    embeddings._ensure_loaded(notice=False)
    session = embeddings._session
    if (session is None or embeddings._tokenizer is None
            or embeddings._model_checksum_ok is not True):
        raise RuntimeError("verified embedding artifacts unavailable")
    # The existing loader verified both pins against the exact buffers fed to
    # the session and tokenizer. Only the CPU model space is admitted in v1.
    if session.get_providers() != [manifest["provider"]]:
        raise RuntimeError("unsupported embedding execution provider")
    manifest["runtime"] = load_configured_onnxruntime().__version__
    return manifest, embeddings.embed_text
