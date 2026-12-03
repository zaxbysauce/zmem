"""Portable lane diagnostics and opt-in paired controls for Deployment Test."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import embeddings  # noqa: E402


def test_paired_controls(tmp_path: Path) -> None:
    """Run the frozen guest cohort with an authenticated isolated Codex CLI."""
    raw_config = os.environ.get("ZMEM_TEST_CODEX_ROLLOUT")
    if not raw_config:
        pytest.skip("Deployment Test runtime and pinned model are required")
    fixture = REPO_ROOT / "tests" / "fixtures" / "codex_rollout" / "run_paired_controls.py"
    config = json.loads(raw_config)
    required = {"codex", "node", "bash", "model-dir", "model-file", "model-sha256"}
    assert set(config) == required
    assert all(isinstance(value, str) and value for value in config.values())
    runtime_args = [part for name, value in config.items() for part in (f"--{name}", value)]
    subprocess.run(
        [sys.executable, "-B", str(fixture), "--kit", str(REPO_ROOT),
         "--report", str(tmp_path / "paired.json"), *runtime_args],
        cwd=REPO_ROOT, check=True, timeout=1000, stdin=subprocess.DEVNULL,
    )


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
