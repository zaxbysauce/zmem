"""The local write-inference lease is process-owned and crash-released."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

import _store_guard  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import prepared_embedding as prepared  # noqa: E402


# The child uses only a test-owned path, then waits until killed. The parent
# retains and reaps it in all paths; the outer test runner owns both processes.
CHILD = """
import os, pathlib, sys, time
sys.path.insert(0, sys.argv[1])
from storelib import prepared_embedding as prepared
path = pathlib.Path(os.environ['ZMEM_TEST_LEASE_PATH'])
prepared._lease_path = lambda: path
with prepared._LocalInferenceLease(timeout=5):
    pathlib.Path(os.environ['ZMEM_TEST_READY_PATH']).write_text('ready', encoding='utf-8')
    time.sleep(30)
"""


def test_cross_process_contention_and_crash_release(tmp_path, monkeypatch):
    lease_path = tmp_path / "lease"
    ready_path = tmp_path / "ready"
    monkeypatch.setattr(prepared, "_lease_path", lambda: lease_path)
    env = os.environ.copy()
    env.update(ZMEM_TEST_LEASE_PATH=str(lease_path), ZMEM_TEST_READY_PATH=str(ready_path))
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(SCRIPTS)], env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 8
        while not ready_path.exists():
            if child.poll() is not None:
                pytest.fail(f"lease owner exited before acquiring: {child.returncode}")
            if time.monotonic() >= deadline:
                pytest.fail("lease owner did not acquire within deadline")
            time.sleep(0.02)

        started = time.monotonic()
        with pytest.raises(prepared.VectorPreparationUnavailable, match="timed out"):
            with prepared._LocalInferenceLease(timeout=0.2):
                pytest.fail("contending process acquired owned lease")
        assert time.monotonic() - started < 3

        # Kill rather than ask the child to leave its context: the OS must
        # release the lock when its owner disappears unexpectedly.
        child.kill()
        child.wait(timeout=5)
        with prepared._LocalInferenceLease(timeout=2):
            pass
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
