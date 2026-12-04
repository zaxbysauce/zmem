"""Prepare write embeddings before acquiring a database write transaction.

Local inference is serialized across processes for the current OS user.  The
separate runtime directory is deliberate: acquiring this lease must never
disturb the embedding worker's discovery record or its ownership lock.
"""
from __future__ import annotations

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


class StalePreparedEmbedding(ValueError):
    """The prepared vector no longer belongs to this content or profile."""


def _model_identity(profile: str) -> tuple:
    return tuple(expected_manifest(profile).values())


@dataclass(frozen=True)
class PreparedEmbedding:
    """A vector bound to its input and the active profile at preparation time."""

    content: str
    normalized_content: str
    profile: str
    vector: bytes | None
    availability: dict | None = field(default=None, repr=False, compare=False)
    model_identity: tuple = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_identity", _model_identity(self.profile))

    def vector_for(self, content: str, *, conn=None) -> bytes | None:
        # Real embedders may distinguish case and whitespace even when dedup
        # normalizes them, so require both exact and canonical input equality.
        try:
            profile = embed_profiles.resolve_active_profile()
        except embed_profiles.ProfileError as exc:
            raise StalePreparedEmbedding("embedding profile changed") from exc
        if (content != self.content or normalize_content(content) != self.normalized_content
                or profile != self.profile or _model_identity(profile) != self.model_identity):
            raise StalePreparedEmbedding("embedding input or model identity changed")
        if self.vector is not None and conn is not None:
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
        while True:
            runtime = RuntimeDirectory(_lease_path(), create=True)
            try:
                runtime.__enter__()
            except OSError as exc:
                if not _lock_busy(exc):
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


_DEFAULT_EMBEDDER = object()


def prepare_embedding(conn, content: str, *, embeddings_module=_DEFAULT_EMBEDDER,
                      allow_worker: bool = True, allow_legacy_blank: bool = False) -> PreparedEmbedding:
    """Prepare a vector outside SQL; only absent local installs may degrade.

    The worker is separately opted in for writes. Its authenticated request
    validates model identity, shape, and finite values. When it fails, try the
    leased local embedder; never accept an unembedded row after worker failure.
    """
    if getattr(conn, "in_transaction", False):
        raise RuntimeError("embedding preparation requires no active transaction")
    if not isinstance(content, str) or (not content.strip() and not allow_legacy_blank):
        raise ValueError("embedding content must be nonblank")
    profile = embed_profiles.resolve_active_profile()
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
        known_absence = getattr(embeddings_module, "local_backend_unavailable_reason", None)
        reason = known_absence() if callable(known_absence) else None
        if reason in {"imports_missing", "model_file_missing", "tokenizer_missing"}:
            if worker_failed:
                raise VectorPreparationUnavailable("write embedding worker and local embedder unavailable")
            status = {"available": False, "reason": reason}
    if vector is None and embeddings_module is None:
        if worker_failed:
            raise VectorPreparationUnavailable("write embedding worker and local embedder unavailable")
    elif vector is None and status is None:
        with _LocalInferenceLease():
            # Keep the historical one-positional-argument seam used by fake
            # profiles and existing embedders. Heavy imports/loading occur only
            # after the cross-process lease has been acquired.
            try:
                vector = embeddings_module.embed_text(content)
                if vector is None:
                    if worker_failed:
                        raise VectorPreparationUnavailable("write embedding worker and local embedder unavailable")
                    status = embeddings_module.availability_status(purpose="write")
                    if status.get("reason") not in {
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
