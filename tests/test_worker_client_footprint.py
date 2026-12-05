"""Worker-mode availability must keep ML runtime imports in the worker process."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _store_guard  # noqa: F401 (issue #244 isolation guard)

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "tests" / "frozen" / "drv_v_p2_client_import_footprint.py"


class WorkerClientFootprintTests(unittest.TestCase):
    def _run_driver(self, profile: str) -> None:
        env = os.environ.copy()
        env["ZMEM_EMBED_PROFILE"] = profile
        env["ZMEM_EMBEDDING_WORKER"] = "1"
        env["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        with tempfile.TemporaryDirectory(prefix="zmem-worker-footprint-") as scratch:
            env.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
            env["ZMEM_MODELS_DIR"] = str(Path(scratch) / "models")
            env["ZMEM_EMBEDDING_WORKER_DIR"] = str(Path(scratch) / "unavailable")
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(DRIVER)],
                cwd=REPO_ROOT,
                env=env,
                timeout=30,
                check=False,
            )
        self.assertEqual(result.returncode, 0)

    def test_worker_runtime_dependencies_import_in_separate_interpreter(self) -> None:
        """Fail closed if the dependency-enabled lane cannot exercise ML imports."""
        with tempfile.TemporaryDirectory(prefix="zmem-worker-ml-imports-") as scratch:
            models = Path(scratch) / "models"
            models.mkdir()
            env = os.environ.copy()
            env.update(
                ZMEM_EMBED_PROFILE="minilm",
                ZMEM_EMBEDDING_WORKER="1",
                ZMEM_MODEL_AUTODOWNLOAD="0",
                ZMEM_MODELS_DIR=str(models),
                ZMEM_EMBEDDING_WORKER_DIR=str(Path(scratch) / "unavailable"),
                TEMP=scratch,
                TMP=scratch,
                TMPDIR=scratch,
            )
            probe = (
                "import importlib; "
                "mods=('onnxruntime','tokenizers','numpy'); "
                "[importlib.import_module(m) for m in mods]"
            )
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=REPO_ROOT, env=env,
                timeout=30, check=False,
            )
            self.assertEqual(
                result.returncode, 0,
                "worker ML imports must be usable in the dependency-enabled lane",
            )

    def test_fake_profile_availability_does_not_import_heavy_runtime(self) -> None:
        self._run_driver("fake")

    def test_real_profile_availability_does_not_import_heavy_runtime(self) -> None:
        self._run_driver("minilm")


if __name__ == "__main__":
    unittest.main()
