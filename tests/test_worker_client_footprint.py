"""Worker-mode availability must keep ML runtime imports in the worker process."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DRIVER = REPO_ROOT / "tests" / "frozen" / "drv_v_p2_client_import_footprint.py"


class WorkerClientFootprintTests(unittest.TestCase):
    def _run_driver(self, profile: str) -> None:
        env = os.environ.copy()
        env["ZMEM_EMBED_PROFILE"] = profile
        env["ZMEM_EMBEDDING_WORKER"] = "1"
        with tempfile.TemporaryDirectory(prefix="zmem-worker-footprint-") as scratch:
            env.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
            env["ZMEM_EMBEDDING_WORKER_DIR"] = str(Path(scratch) / "unavailable")
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(DRIVER)],
                cwd=REPO_ROOT,
                env=env,
                timeout=30,
                check=False,
            )
        self.assertEqual(result.returncode, 0)

    def test_fake_profile_availability_does_not_import_heavy_runtime(self) -> None:
        self._run_driver("fake")

    def test_real_profile_availability_does_not_import_heavy_runtime(self) -> None:
        self._run_driver("minilm")


if __name__ == "__main__":
    unittest.main()
