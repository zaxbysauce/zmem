"""Isolated launcher for the byte-frozen #476 embedding transaction check.

Run from the repository root with: python -X utf8 tests/frozen/run_v_p3a_embed_outside_tx.py
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main() -> int:
    repo_root = Path(__file__).resolve().parents[2]
    driver = repo_root / "tests" / "frozen" / "drv_v_p3a_embed_outside_tx.py"
    env = os.environ.copy()
    env.pop("ZMEM_EMBEDDING_WORKER", None)
    env.pop("ZMEM_WRITE_EMBEDDING_WORKER", None)

    with tempfile.TemporaryDirectory(prefix="zmem-frozen-v-p3a-") as scratch:
        # Keep any temporary files created by Python or the driver inside this
        # launcher-owned directory, which is removed when the check completes.
        env["TMPDIR"] = scratch
        env["TEMP"] = scratch
        env["TMP"] = scratch
        completed = subprocess.run(
            [sys.executable, "-X", "utf8", str(driver)],
            cwd=repo_root,
            env=env,
            check=False,
        )
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
