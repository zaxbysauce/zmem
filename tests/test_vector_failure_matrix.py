"""Write preparation distinguishes an absent installation from failure."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import _store_guard  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
from storelib import prepared_embedding as prepared  # noqa: E402


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "fake")
    monkeypatch.delenv("ZMEM_WRITE_EMBEDDING_WORKER", raising=False)
    monkeypatch.setattr(prepared, "_lease_path", lambda: tmp_path / "lease")


def test_prepared_content_and_profile_binding(monkeypatch):
    embedder = SimpleNamespace(embed_text=Mock(return_value=b"vector"))
    result = prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "Hello", embeddings_module=embedder)
    assert result.vector_for("Hello") == b"vector"
    embedder.embed_text.assert_called_once_with("Hello")
    with pytest.raises(prepared.StalePreparedEmbedding):
        result.vector_for("hello")
    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "minilm")
    with pytest.raises(prepared.StalePreparedEmbedding):
        result.vector_for("Hello")


@pytest.mark.parametrize("reason", ["imports_missing", "model_file_missing", "tokenizer_missing"])
def test_absent_local_installation_can_degrade(reason):
    embedder = SimpleNamespace(embed_text=lambda _: None, availability_status=lambda **_: {"reason": reason})
    result = prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "text", embeddings_module=embedder)
    assert result.vector_for("text") is None


def test_confirmed_local_absence_skips_the_lease(monkeypatch):
    embedder = SimpleNamespace(
        local_backend_unavailable_reason=lambda: "model_file_missing",
        embed_text=Mock(side_effect=AssertionError("missing model must not load")),
    )
    lease = Mock()
    monkeypatch.setattr(prepared, "_LocalInferenceLease", lease)
    result = prepared.prepare_embedding(
        SimpleNamespace(in_transaction=False), "text", embeddings_module=embedder
    )
    assert result.vector_for("text") is None
    assert result.availability["reason"] == "model_file_missing"
    lease.assert_not_called()


@pytest.mark.parametrize("reason", ["ok", "model_load_failed", "model_checksum_mismatch", "unknown_profile"])
def test_other_local_failure_is_not_degraded(reason):
    embedder = SimpleNamespace(embed_text=lambda _: None, availability_status=lambda **_: {"reason": reason})
    with pytest.raises(prepared.VectorPreparationUnavailable):
        prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "text", embeddings_module=embedder)


def test_never_prepares_inside_a_transaction():
    with pytest.raises(RuntimeError, match="no active transaction"):
        prepared.prepare_embedding(SimpleNamespace(in_transaction=True), "text", embeddings_module=None)


def test_worker_failure_is_not_degraded(monkeypatch):
    monkeypatch.setenv("ZMEM_WRITE_EMBEDDING_WORKER", "1")
    class WorkerError(RuntimeError):
        pass
    monkeypatch.setitem(sys.modules, "embedding_client", SimpleNamespace(
        WorkerError=WorkerError, request=Mock(side_effect=WorkerError())
    ))
    with pytest.raises(prepared.VectorPreparationUnavailable):
        prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "text", embeddings_module=None)


def test_failed_worker_uses_leased_local_fallback(monkeypatch):
    monkeypatch.setenv("ZMEM_WRITE_EMBEDDING_WORKER", "1")
    class WorkerError(RuntimeError):
        pass
    monkeypatch.setitem(sys.modules, "embedding_client", SimpleNamespace(
        WorkerError=WorkerError, request=Mock(side_effect=WorkerError())
    ))
    local = Mock(return_value=b"local-vector")
    result = prepared.prepare_embedding(
        SimpleNamespace(in_transaction=False), "text", embeddings_module=SimpleNamespace(embed_text=local)
    )
    assert result.vector_for("text") == b"local-vector"
    local.assert_called_once_with("text")


def test_failed_worker_and_absent_local_do_not_degrade(monkeypatch):
    monkeypatch.setenv("ZMEM_WRITE_EMBEDDING_WORKER", "1")
    class WorkerError(RuntimeError):
        pass
    monkeypatch.setitem(sys.modules, "embedding_client", SimpleNamespace(
        WorkerError=WorkerError, request=Mock(side_effect=WorkerError())
    ))
    local = SimpleNamespace(embed_text=Mock(return_value=None))
    with pytest.raises(prepared.VectorPreparationUnavailable):
        prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "text", embeddings_module=local)


def test_failed_worker_and_confirmed_absence_do_not_degrade_or_lease(monkeypatch):
    monkeypatch.setenv("ZMEM_WRITE_EMBEDDING_WORKER", "1")
    class WorkerError(RuntimeError):
        pass
    monkeypatch.setitem(sys.modules, "embedding_client", SimpleNamespace(
        WorkerError=WorkerError, request=Mock(side_effect=WorkerError())
    ))
    local = SimpleNamespace(
        local_backend_unavailable_reason=lambda: "imports_missing",
        embed_text=Mock(side_effect=AssertionError("missing runtime must not load")),
    )
    lease = Mock()
    monkeypatch.setattr(prepared, "_LocalInferenceLease", lease)
    with pytest.raises(prepared.VectorPreparationUnavailable):
        prepared.prepare_embedding(SimpleNamespace(in_transaction=False), "text", embeddings_module=local)
    lease.assert_not_called()


def test_nested_preparation_does_not_start_model_work(monkeypatch):
    embedder = SimpleNamespace(
        local_backend_absence_status=lambda: {
            "available": False,
            "reason": "imports_missing",
            "models_dir": "scratch-models",
            "missing_imports": ["onnxruntime"],
        },
        embed_text=Mock(side_effect=AssertionError("no inference in a nested write")),
    )
    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "minilm")
    result = prepared.prepare_nested_embedding("text", embeddings_module=embedder)
    assert result.vector_for("text") is None
    assert result.availability["models_dir"] == "scratch-models"
    assert result.availability["missing_imports"] == ["onnxruntime"]
    embedder.local_backend_absence_status = lambda: None
    with pytest.raises(prepared.VectorPreparationUnavailable):
        prepared.prepare_nested_embedding("text", embeddings_module=embedder)
    embedder.embed_text.assert_not_called()


def test_missing_home_is_a_typed_lease_failure(monkeypatch):
    def missing_home():
        raise RuntimeError("could not determine home directory")

    monkeypatch.setattr(prepared, "_lease_path", missing_home)
    with pytest.raises(prepared.VectorPreparationUnavailable, match="lease unavailable"):
        with prepared._LocalInferenceLease():
            pytest.fail("a lease was acquired without a home directory")
