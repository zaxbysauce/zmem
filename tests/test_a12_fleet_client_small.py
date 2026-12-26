"""Acceptance checks for issue #704 (AC7-AC8) â€” no unreachable queues, no
lost broker-log lines.

AC7 is RED at base, GREEN after the fix: at base `ops-enqueue --principal
laptop` exits 0 and writes ops-laptop.jsonl although every shipped flush
(broker flush and ops-flush --local) reads ops-local.jsonl only; after the
fix the CLI refuses such a principal with a non-zero exit and queues nothing.
AC8 is RED at base, GREEN after the fix: at base the broker log's
read-modify-write-replace with no lock loses lines under parallel writers;
after the fix every concurrent line survives.

Runs under pytest and standalone (CI convention):
``python -X utf8 -m pytest -q tests/test_a12_fleet_client_small.py`` or
``python tests/test_a12_fleet_client_small.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_PIN_KEYS = (
    "ZMEM_HOME", "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_INJECT",
    "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_TOKENS_FILE",
    "ZMEM_MCP_URL", "ZMEM_REMOTE_URL",
)

_WRITER_CODE = (
    "import sys; "
    "sys.path.insert(0, sys.argv[1]); "
    "import fleet.broker as b; "
    "b._log_record({'probe': 'a12-ac8', 'writer': sys.argv[2]}); "
    "print('wrote', sys.argv[2])"
)


class FleetClientSmallBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a12-fleet-")
        self._saved = {k: os.environ.get(k) for k in _PIN_KEYS}
        for k in _PIN_KEYS:
            os.environ.pop(k, None)
        os.environ.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(self._tmp, "store.sqlite"),
            "ZMEM_DATA": self._tmp,
            "ZMEM_MODELS_DIR": os.path.join(self._tmp, "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        self.env = dict(os.environ)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)


class ForeignPrincipalIsRefusedTest(FleetClientSmallBase):
    """AC7 (issue #704): a principal no flush reads is refused, queueing
    nothing."""

    def test_foreign_principal_is_refused(self):
        r = subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-enqueue", "--principal", "laptop", "--op", "capture",
             "--args", json.dumps({"content": "a12 laptop probe",
                                   "namespace": "user:global",
                                   "type": "fact"}),
             "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=120, env=self.env)
        laptop_queue = Path(self._tmp) / "queue" / "ops-laptop.jsonl"
        if r.returncode == 0:
            self.fail(
                "ops-enqueue accepted a principal no flush reads "
                f"(exit 0; ops-laptop.jsonl exists={laptop_queue.exists()}; "
                "AC7 requires a non-zero exit and queueing nothing)")
        self.assertFalse(laptop_queue.exists(),
                         "AC7: nothing may be queued for the refused "
                         f"principal (found {laptop_queue})")
        # The local principal must still be accepted (boundary control: the
        # check is shown to accept the case just inside the bound).
        ok = subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-enqueue", "--op", "capture",
             "--args", json.dumps({"content": "a12 local probe",
                                   "namespace": "user:global",
                                   "type": "fact"}),
             "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=120, env=self.env)
        self.assertEqual(ok.returncode, 0, ok.stderr)


class ParallelLogLinesTest(FleetClientSmallBase):
    """AC8 (issue #704): 20 processes logging one line each at the same
    time keep 20 lines."""

    def test_parallel_log_lines(self):
        import fleet.broker as broker
        rounds = 3
        for round_index in range(rounds):
            procs = [subprocess.Popen(
                [sys.executable, "-c", _WRITER_CODE, str(SCRIPTS_DIR),
                 f"{round_index}-{i}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=str(SCRIPTS_DIR), env=self.env)
                for i in range(20)]
            for p in procs:
                p.wait(timeout=60)
            log = broker._data_dir() / broker._BROKER_LOG_NAME
            kept = len([l for l in log.read_text(
                encoding="utf-8").splitlines() if l.strip()])
            expected = 20 * (round_index + 1)
            if kept != expected:
                self.fail(
                    "parallel broker-log writers lost lines "
                    f"(round {round_index + 1}: kept {kept} of {expected} "
                    "cumulative lines; AC8 requires every concurrent line "
                    "to survive)")




def _run_one(case, name):
    """Run one unittest check under the published module-level pytest name
    (published-argv parity) while the class form serves the CI direct
    runner. Re-raises the target assertion's own diagnostic."""
    import unittest as _ut
    suite = _ut.TestSuite([case(name)])
    runner = _ut.TextTestRunner(verbosity=0, stream=sys.stderr)
    result = runner.run(suite)
    for _test, text in (result.failures + result.errors):
        raise AssertionError(text)

def test_parallel_log_lines():
    _run_one(ParallelLogLinesTest, "test_parallel_log_lines")

def test_foreign_principal_is_refused():
    _run_one(ForeignPrincipalIsRefusedTest, "test_foreign_principal_is_refused")

if __name__ == "__main__":
    unittest.main()