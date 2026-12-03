"""Portable Codex rollout regressions; guest CLI outcomes remain separate."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import embeddings  # noqa: E402


def test_installed_lane_selection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Report the default MiniLM request and its lexical fallback accurately."""
    monkeypatch.setenv("ZMEM_MODELS_DIR", str(tmp_path))
    monkeypatch.delenv("ZMEM_EMBED_PROFILE", raising=False)
    monkeypatch.delenv("ZMEM_MODEL_AUTODOWNLOAD", raising=False)
    monkeypatch.setattr(
        embeddings,
        "_try_download_model",
        lambda *args, **kwargs: pytest.fail("diagnostics must not download models"),
    )

    degraded = embeddings.availability_status()
    assert degraded["requested_profile"] == "minilm"
    assert degraded["effective_lane"] == "lexical"
    assert degraded["lane_reason"] == degraded["reason"]
    assert degraded["lane_reason"]

    # The healthy result exercises the same public diagnostic contract without
    # requiring a model runtime or claiming guest-installed model behavior.
    monkeypatch.setattr(
        embeddings,
        "_availability_status_impl",
        lambda: {"profile": "minilm", "available": True, "reason": "ok"},
    )
    healthy = embeddings.availability_status()
    assert healthy["requested_profile"] == "minilm"
    assert healthy["effective_lane"] == "unverified"
    assert healthy["lane_reason"] == "model_and_store_not_verified"

    # An explicit profile remains authoritative even when the diagnostic sees
    # an otherwise healthy model status.
    monkeypatch.setenv("ZMEM_EMBED_PROFILE", "fake")
    explicit = embeddings.availability_status()
    assert explicit["requested_profile"] == "fake"
    assert explicit["effective_lane"] == "unverified"
    assert explicit["lane_reason"] == "model_and_store_not_verified"
