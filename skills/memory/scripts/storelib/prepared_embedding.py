"""Prepare write embeddings before acquiring a database write transaction.

Local inference is serialized across processes for the current OS user.  The
separate runtime directory is deliberate: acquiring this lease must never
disturb the embedding worker's discovery record or its ownership lock.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import errno
import os
from pathlib import Path
import time

import embed_profiles
from embedding_identity import expected_manifest
from embedding_runtime_dir import RuntimeDirectory
from schema_meta import normalize_content


class VectorPreparationUnavailable(RuntimeError):
    """Inference could not safely produce the requested vector; retry later."""


class EmbeddingLeaseDenied(VectorPreparationUnavailable):
    """The lease folder cannot be used; a retry cannot fix it."""

    def __init__(self, path, cause):
        super().__init__(f"embedding_lease_denied: fix {path} "
                         f"({type(cause).__name__}: {cause})")
        self.path, self.cause = path, cause


# Besides PermissionError: read-only file system, not a folder, symlink loop.
_PERMANENT_ERRNOS = (errno.EROFS, errno.ENOTDIR, errno.ELOOP)
# Not ready, data error, device failure: a PermissionError in Python, but a
# drive fault that can pass.
_DEVICE_WINERRORS = (21, 23, 31)


class StalePreparedEmbedding(ValueError):
    """The prepared vector no longer belongs to this content or profile."""


def _model_identity(profile: str) -> tuple:
    return tuple(expected_manifest(profile).values())


def _selected_managed_provider():
    from managed_provider import ProviderError, selected_embedding

    try:
        return selected_embedding()
    except ProviderError as exc:
        raise embed_profiles.ProfileError(str(exc)) from None


@dataclass(frozen=True)
class PreparedEmbedding:
    """A vector bound to its input and the active profile at preparation time."""

    content: str
    normalized_content: str
    profile: str
    vector: bytes | None
    availability: dict | None = field(default=None, repr=False, compare=False)
    managed_marker: str | None = field(default=None, repr=False)
    managed_provider: object | None = field(default=None, repr=False, compare=False)
    model_identity: tuple = field(init=False, repr=False)

    def __post_init__(self) -> None:
        identity = (self.managed_marker,) if self.profile == "managed" else _model_identity(self.profile)
        object.__setattr__(self, "model_identity", identity)

    def vector_for(self, content: str, *, conn=None) -> bytes | None:
        # Real embedders may distinguish case and whitespace even when dedup
        # normalizes them, so require both exact and canonical input equality.
        try:
            profile = ("managed" if (os.environ.get(embed_profiles.PROFILE_ENV) or "").strip().lower() == "managed"
                       else embed_profiles.resolve_active_profile())
        except embed_profiles.ProfileError as exc:
            raise StalePreparedEmbedding("embedding profile changed") from exc
        if profile == "managed":
            try:
                provider = _selected_managed_provider()
            except embed_profiles.ProfileError as exc:
                raise StalePreparedEmbedding("managed provider configuration changed") from exc
            if provider != self.managed_provider:
                raise StalePreparedEmbedding("managed provider configuration changed")
            identity = (provider.space.marker,)
        else:
            identity = _model_identity(profile)
        if (content != self.content or normalize_content(content) != self.normalized_content
                or profile != self.profile or identity != self.model_identity):
            raise StalePreparedEmbedding("embedding input or model identity changed")
        if self.profile == "managed" and conn is not None:
            from storelib.managed_index import require_space
            require_space(conn, self.managed_marker)
        elif self.vector is not None and conn is not None:
            row = conn.execute("SELECT value FROM meta WHERE key='embedding_profile'").fetchone()
            if row is not None and row[0] != self.profile:
                raise StalePreparedEmbedding("store embedding profile changed; retry with the current profile")
        return self.vector


def _lease_path() -> Path:
    # Shared by this user's sessions and intentionally independent of the
    # configured worker discovery directory (which has a different owner).
    return Path.home() / ".zmem-write-embedding-lease"


def _lock_busy(exc: OSError) -> bool:
    if os.name == "nt":
        return getattr(exc, "winerror", None) in (32, 33)
    return exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK)


class _LocalInferenceLease:
    """Bounded, OS-owned exclusive lease; process death closes the lock."""

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        self.runtime = None

    def __enter__(self):
        deadline = time.monotonic() + self.timeout
        try:
            path = _lease_path()
        except (OSError, RuntimeError) as exc:
            raise VectorPreparationUnavailable("local inference lease unavailable") from exc
        while True:
            runtime = RuntimeDirectory(path, create=True)
            try:
                runtime.__enter__()
            except OSError as exc:
                if not _lock_busy(exc):
                    # Checked after _lock_busy: Windows sharing and lock
                    # violations are PermissionError too.
                    if getattr(exc, "winerror", None) not in _DEVICE_WINERRORS and (
                            isinstance(exc, PermissionError)
                            or exc.errno in _PERMANENT_ERRNOS):
                        refused = getattr(exc, "refused_path", path)
                        raise EmbeddingLeaseDenied(refused, exc) from exc
                    raise VectorPreparationUnavailable("local inference lease unavailable") from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise VectorPreparationUnavailable("local inference lease timed out") from exc
                time.sleep(min(0.05, remaining))
            else:
                self.runtime = runtime
                return self

    def __exit__(self, *args):
        if self.runtime is not None:
            self.runtime.__exit__(*args)
            self.runtime = None

    def close(self):
        self.__exit__(None, None, None)


_DEFAULT_EMBEDDER = object()


def _local_absence(embeddings_module):
    if embeddings_module is None:
        return {"available": False, "reason": "imports_missing"}
    probe = getattr(embeddings_module, "local_backend_absence_status", None)
    if callable(probe):
        return probe()
    probe = getattr(embeddings_module, "local_backend_unavailable_reason", None)
    reason = probe() if callable(probe) else None
    if reason in {"imports_missing", "model_file_missing", "tokenizer_missing"}:
        return {"available": False, "reason": reason}
    return None


def prepare_nested_embedding(content: str, *, embeddings_module) -> PreparedEmbedding:
    """Join an existing transaction only when no model or worker work is needed."""
    profile = ("managed" if (os.environ.get(embed_profiles.PROFILE_ENV) or "").strip().lower() == "managed"
               else embed_profiles.resolve_active_profile())
    normalized = normalize_content(content)
    if profile == "managed":
        provider = _selected_managed_provider()
        marker = provider.space.marker
        return PreparedEmbedding(content, normalized, profile, None,
                                 {"available": False, "reason": "managed_ingest"}, marker, provider)
    if not content.strip():
        return PreparedEmbedding(content, normalized, profile, None)
    if os.environ.get("ZMEM_WRITE_EMBEDDING_WORKER") != "1":
        if profile == "fake" and embeddings_module is not None:
            return PreparedEmbedding(content, normalized, profile, embed_profiles.fake_embed(content))
        status = _local_absence(embeddings_module)
        if status is not None:
            return PreparedEmbedding(content, normalized, profile, None, status)
    raise VectorPreparationUnavailable("prepare the vector before opening the transaction")


def prepare_embedding(conn, content: str, *, embeddings_module=_DEFAULT_EMBEDDER,
                      allow_worker: bool = True, allow_legacy_blank: bool = False,
                      knowledge_ref: str | None = None,
                      inference_lease: _LocalInferenceLease | None = None) -> PreparedEmbedding:
    """Prepare a vector outside SQL; absent or checksum-rejected installs may degrade.

    The worker is separately opted in for writes. Its authenticated request
    validates model identity, shape, and finite values. When it fails, try the
    leased local embedder; never accept an unembedded row after worker failure.
    """
    if inference_lease is not None and inference_lease.runtime is None:
        raise RuntimeError("embedding preparation requires the reserved inference lease")
    if getattr(conn, "in_transaction", False):
        raise RuntimeError("embedding preparation requires no active transaction")
    if not isinstance(content, str) or (not content.strip() and not allow_legacy_blank):
        raise ValueError("embedding content must be nonblank")
    profile = ("managed" if (os.environ.get(embed_profiles.PROFILE_ENV) or "").strip().lower() == "managed"
               else embed_profiles.resolve_active_profile())
    if profile == "managed":
        from managed_provider import ProviderError, pack_vector, run
        provider = _selected_managed_provider()
        marker = provider.space.marker
        if conn is not None:
            from storelib.managed_index import require_space
            require_space(conn, marker)
        vector = None
        status = None
        if content.strip() and embeddings_module is None:
            # This path did not call the managed provider.
            status = _local_absence(None)
        elif content.strip():
            try:
                # Enrollment and fallback can both invoke a local model. Hold
                # the same per-user lease for the entire provider request.
                local = (provider.backend.device != "remote" or
                         (provider.fallback is not None and provider.fallback.device != "remote"))
                with _LocalInferenceLease() if local and inference_lease is None else nullcontext():
                    document = content
                    if knowledge_ref:
                        from storelib.knowledge import pointer_document
                        document = pointer_document(content, knowledge_ref)
                    vector = pack_vector(run(provider, "document", [document])[0])
            except VectorPreparationUnavailable:
                status = {"available": False, "reason": "local_inference_lease_unavailable"}
            except ProviderError:
                status = {"available": False, "reason": "managed_provider_unavailable"}
        return PreparedEmbedding(content, normalize_content(content), profile, vector, status, marker, provider)
    identity = _model_identity(profile)
    canonical = normalize_content(content)
    if not content.strip():
        return PreparedEmbedding(content, canonical, profile, None)
    worker_failed = False
    vector = None
    status = None
    if allow_worker and os.environ.get("ZMEM_WRITE_EMBEDDING_WORKER") == "1":
        import embedding_client
        try:
            vector = embedding_client.request("embed", content)
        except embedding_client.WorkerError:
            worker_failed = True
        if not worker_failed and not isinstance(vector, bytes):
            raise VectorPreparationUnavailable("invalid write embedding worker result")
    if vector is None:
        if embeddings_module is _DEFAULT_EMBEDDER:
            import embeddings as embeddings_module
        status = _local_absence(embeddings_module)
        if status is not None and worker_failed:
            raise VectorPreparationUnavailable("write embedding worker and local embedder unavailable")
    if vector is None and status is None:
        # The fake profile uses a deterministic hash and never loads a model.
        fake_local = (profile == "fake" and not worker_failed
                      and getattr(embeddings_module, "__name__", None) == "embeddings")
        lease = (nullcontext() if inference_lease is not None or fake_local
                 else _LocalInferenceLease())
        with lease:
            # Keep the historical one-positional-argument seam used by fake
            # profiles and existing embedders. Heavy imports/loading occur only
            # after the cross-process lease has been acquired.
            try:
                vector = embeddings_module.embed_text(content)
                if vector is None:
                    if worker_failed:
                        raise VectorPreparationUnavailable("write embedding worker and local embedder unavailable")
                    status = embeddings_module.availability_status(purpose="write")
                    checksum_rejected = (
                        status.get("reason") == "model_checksum_mismatch"
                        and status.get("available") is False
                        and status.get("checksum_ok") is False
                    )
                    if not checksum_rejected and status.get("reason") not in {
                        "imports_missing", "model_file_missing", "tokenizer_missing"
                    }:
                        raise VectorPreparationUnavailable("local embedding failed")
            except VectorPreparationUnavailable:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                raise VectorPreparationUnavailable("local embedding failed") from exc
    if embed_profiles.resolve_active_profile() != profile or _model_identity(profile) != identity:
        raise StalePreparedEmbedding("embedding model identity changed during preparation")
    return PreparedEmbedding(content, canonical, profile, vector, status)
