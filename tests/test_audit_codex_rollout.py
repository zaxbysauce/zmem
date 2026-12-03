"""Portable lane diagnostics and opt-in paired controls for Deployment Test."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import embeddings  # noqa: E402


def test_embedding_health_timeout_bounds_pipe_read(tmp_path: Path) -> None:
    fixture = REPO_ROOT / "tests" / "fixtures" / "codex_rollout" / "run_paired_controls.py"
    spec = importlib.util.spec_from_file_location("rollout_fixture", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    stalled = tmp_path / "stalled.py"
    stalled.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    with pytest.raises(subprocess.TimeoutExpired):
        module.verify_lane(stalled, dict(os.environ), tmp_path, "minilm", timeout=0.2)


def test_embedding_health_rejects_oversized_output(tmp_path: Path) -> None:
    fixture = REPO_ROOT / "tests" / "fixtures" / "codex_rollout" / "run_paired_controls.py"
    spec = importlib.util.spec_from_file_location("rollout_fixture", fixture)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    noisy = tmp_path / "noisy.py"
    noisy.write_text("import sys\nsys.stdout.write('x' * 20000)\nsys.stdout.flush()\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exceeded its evidence limit"):
        module.verify_lane(noisy, dict(os.environ), tmp_path, "minilm", timeout=5)


def test_wrong_attribute_admission_rejects_retrieved_candidate(tmp_path: Path) -> None:
    """Trace a real lexical candidate through the production admission seam."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")}
    env.update(ZMEM_DATA=str(tmp_path), ZMEM_STORE=str(tmp_path / "store.sqlite"),
               ZMEM_MODELS_DIR=str(tmp_path / "missing-model"), ZMEM_MODEL_AUTODOWNLOAD="0",
               ZMEM_INJECT="1", PYTHONUTF8="1", ROLLOUT_TRACE=str(tmp_path / "partition.json"))
    entry = SCRIPTS / "store.py"
    common = dict(cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
    subprocess.run([sys.executable, str(entry), "add", "--namespace", "project:rollout-test",
                    "--type", "fact", "--content", "The Kennet unsealed parcel is sent to Rowan Dock.",
                    "--tags", "kennet,parcel", "--signal", "test", "--confidence", "0.9"], **common)
    trace = tmp_path / "trace_recall.py"
    trace.write_text(
        "import json, os, runpy, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "from storelib import recall\n"
        "original = recall.partition_prompt_assertions\n"
        "def record(frame, rows):\n"
        "    drops, survivors = original(frame, rows)\n"
        "    with open(os.environ['ROLLOUT_TRACE'], 'w', encoding='utf-8') as out:\n"
        "        json.dump({'candidates': [r['id'] for r in rows], 'drops': drops, "
        "'survivors': [r['id'] for r in survivors]}, out)\n"
        "    return drops, survivors\n"
        "recall.partition_prompt_assertions = record\n"
        f"sys.argv = [{str(entry)!r}] + sys.argv[1:]\n"
        f"runpy.run_path({str(entry)!r}, run_name='__main__')\n", encoding="utf-8")
    subprocess.run([sys.executable, str(trace), "recall", "--for-injection", "--json",
                    "--session-id", "rollout-wrong-attribute", "--moment", "user_prompt",
                    "--lane", "codex", "--namespace", "project:rollout-test", "--query",
                    "What does the Kennet unsealed parcel cost?", "--no-bump"], **common)
    evidence = json.loads((tmp_path / "partition.json").read_text(encoding="utf-8"))
    assert len(evidence["candidates"]) == 1
    candidate_id = evidence["candidates"][0]
    assert evidence["drops"] == {candidate_id: "orthogonal"}
    assert candidate_id not in evidence["survivors"]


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


if __name__ == "__main__":
    selection = [str(Path(__file__).resolve()) + "::test_installed_lane_selection",
                 str(Path(__file__).resolve()) + "::test_wrong_attribute_admission_rejects_retrieved_candidate",
                 str(Path(__file__).resolve()) + "::test_embedding_health_timeout_bounds_pipe_read",
                 str(Path(__file__).resolve()) + "::test_embedding_health_rejects_oversized_output"]
    if os.environ.get("ZMEM_TEST_CODEX_ROLLOUT"):
        selection.append(str(Path(__file__).resolve()) + "::test_paired_controls")
    raise SystemExit(pytest.main(["-v", *selection]))
