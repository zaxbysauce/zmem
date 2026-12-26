"""Acceptance checks for issue #703 AC4 propagation (PC-4 alternative) —
the next-flush expiry report on BOTH flush paths.

C12/C13 are RED at base, GREEN after the fix: at base neither the local
flush output nor the remote flush result reports the durable expired
count; after the fix both surfaces carry `expired_total` (read from the
per-principal expired journal).

Runs under pytest and standalone (CI convention):
``python -X utf8 -m pytest -q tests/test_a12_expiry_report_flush.py`` or
``python tests/test_a12_expiry_report_flush.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import sys
import tempfile
import time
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
    "ZMEM_MCP_URL", "ZMEM_REMOTE_URL", "ZMEM_OPQUEUE_MAX_BYTES",
    "ZMEM_OPQUEUE_MAX_AGE_DAYS",
)


class _HubStub:
    def __init__(self, responses):
        self.responses = list(responses)

    def apply_ops(self, ops, principal="", deadline_ms=None):
        if not self.responses:
            return {"ok": False, "error": "stub_exhausted"}
        return self.responses.pop(0)


class ExpiryReportFlushBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a12-expiry-report-")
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
        from fleet import opqueue
        self.opqueue = opqueue

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _seed_expiry(self, aged_count=2):
        """ aged_count aged pending entries (expired at the next enqueue)
        plus one live entry, so the journal holds EXACTLY aged_count
        durable expiries (PC-4 consult: the exact total, not >=1)."""
        for i in range(aged_count):
            old = self.opqueue.enqueue(
                "local", "capture",
                {"content": f"a12 expiry aged probe {i}", "type": "fact",
                 "namespace": "user:global", "capture_mode": "auto",
                 "signal": "user", "confidence": 0.5,
                 "source_ref": "session:a12probe"},
                env=self.env)
            qpath = self.opqueue.queue_path("local", self.env)
            lines = []
            for line in qpath.read_text(encoding="utf-8").splitlines():
                obj = json.loads(line)
                if obj.get("op_id") == old["op_id"]:
                    obj["enqueued_at"] = time.time() - 8 * 86400.0
                lines.append(json.dumps(obj))
            qpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.opqueue.enqueue(
            "local", "capture",
            {"content": "a12 expiry live probe", "type": "fact",
             "namespace": "user:global", "capture_mode": "auto",
             "signal": "user", "confidence": 0.5,
             "source_ref": "session:a12probe"},
            env=self.env)

    def _seed_staged(self, count=1):
        """PC-3 rounds 5-6: STAGED journal rows — journalled but still
        pending (the crash-after-journal-fsync boundary). Appended
        directly to the journal with op_ids of LIVE pending entries; the
        flush reports must exclude them from expired_total. Two distinct
        staged rows kill the int(bool(staged_ids)) subtraction mutant
        (consult round 6)."""
        journal = self.opqueue.queue_path("local", self.env).with_name(
            self.opqueue.queue_path("local", self.env).name.replace(
                ".jsonl", ".expired.jsonl"))
        journal.parent.mkdir(parents=True, exist_ok=True)
        ids = []
        for i in range(count):
            live = self.opqueue.enqueue(
                "local", "capture",
                {"content": f"a12 expiry staged probe {i}", "type": "fact",
                 "namespace": "user:global", "capture_mode": "auto",
                 "signal": "user", "confidence": 0.5,
                 "source_ref": "session:a12probe"},
                env=self.env)
            staged = {"op_id": live["op_id"], "op": "capture",
                      "args": {"content": f"a12 expiry staged probe {i}"},
                      "client_seq": 99 + i, "status": "expired",
                      "enqueued_at": time.time() - 8 * 86400.0,
                      "expired_at": time.time()}
            with journal.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(staged) + "\n")
            ids.append(live["op_id"])
        return ids


class LocalFlushReportsExpiredTest(ExpiryReportFlushBase):
    """C12 (issue #703 AC4 via PC-4): the local flush output reports the
    durable expired count. RED at base, GREEN after the fix."""

    def test_local_flush_reports_expired_total(self):
        import subprocess
        self._seed_expiry(aged_count=3)
        self._seed_staged(count=2)
        r = subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-flush", "--local", "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=180, env=self.env)
        self.assertEqual(r.returncode, 0,
                         f"the live entry must apply: {r.stderr[:200]}")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        expired_total = out.get("expired_total")
        if expired_total is None:
            self.fail(
                "local flush reported no expired total "
                f"(output keys: {sorted(out)!r}; the next-flush expiry "
                "report is missing on the LOCAL flush path)")
        # PC-4 (consult): the EXACT integer total — a clamp-to-1 mutant or
        # a count+1 mutant dies here.
        self.assertEqual(expired_total, 3, out)
        # PC-3 round 5: STAGED rows (journalled but still pending) are
        # EXCLUDED — a mutant removing the pending-row subtraction from
        # PC-3 rounds 5-6: STAGED rows are EXCLUDED — a mutant removing the
        # pending-row subtraction from _cmd_ops_flush reports 5 (all five
        # journal rows: 3 real expiries + 2 staged) and dies here.
        self.assertEqual(expired_total, 3,
                         "the staged row must be excluded from "
                         "expired_total")
        # Zero-expiry control: a fresh queue with only live ops reports 0.
        env2 = dict(self.env)
        env2["ZMEM_STORE"] = os.path.join(self._tmp, "store2.sqlite")
        env2["ZMEM_DATA"] = os.path.join(self._tmp, "data2")
        os.environ["ZMEM_STORE"] = env2["ZMEM_STORE"]
        os.environ["ZMEM_DATA"] = env2["ZMEM_DATA"]
        self.opqueue.enqueue(
            "local", "capture",
            {"content": "a12 expiry zero control", "type": "fact",
             "namespace": "user:global", "capture_mode": "auto",
             "signal": "user", "confidence": 0.5,
             "source_ref": "session:a12probe"},
            env=env2)
        r2 = subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-flush", "--local", "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=180, env=env2)
        self.assertEqual(r2.returncode, 0, r2.stderr[:200])
        out2 = json.loads(r2.stdout.strip().splitlines()[-1])
        self.assertEqual(out2.get("expired_total"), 0, out2)


class RemoteFlushReportsExpiredTest(ExpiryReportFlushBase):
    """C13 (issue #703 AC4 via PC-4): the remote flush result reports the
    durable expired count. RED at base, GREEN after the fix."""

    def test_remote_flush_reports_expired_total(self):
        self._seed_expiry(aged_count=2)
        self._seed_staged(count=2)
        stub = _HubStub([{"ok": True, "receipts": []}])
        result = self.opqueue.flush("local", stub, env=self.env)
        self.assertIsNotNone(result, "a pending entry must be flushed")
        self.assertTrue(result.get("ok"), result)
        expired_total = result.get("expired_total")
        if expired_total is None:
            self.fail(
                "remote flush reported no expired total "
                f"(result keys: {sorted(result)!r}; the next-flush expiry "
                "report is missing on the REMOTE flush path)")
        # PC-4 (consult): the EXACT integer total for the seeded expiries.
        self.assertEqual(expired_total, 2, result)
        # PC-3 round 5: STAGED rows are EXCLUDED on the remote path too —
        # a mutant removing the pending-row subtraction from opqueue.flush
        # PC-3 rounds 5-6: STAGED rows are EXCLUDED on the remote path too
        # — a mutant removing the pending-row subtraction from
        # opqueue.flush reports 4 (all four journal rows: 2 real expiries
        # + 2 staged) and dies here.
        self.assertEqual(expired_total, 2,
                         "the staged row must be excluded from "
                         "expired_total")
        # PC-4 round 3: ZERO-expiry remote control with a live op — a
        # constant expired_total = 2 mutant in opqueue.flush dies here.
        env2 = dict(self.env)
        env2["ZMEM_STORE"] = os.path.join(self._tmp, "store2.sqlite")
        env2["ZMEM_DATA"] = os.path.join(self._tmp, "data2")
        os.environ["ZMEM_STORE"] = env2["ZMEM_STORE"]
        os.environ["ZMEM_DATA"] = env2["ZMEM_DATA"]
        self.opqueue.enqueue(
            "local", "capture",
            {"content": "a12 expiry remote zero control", "type": "fact",
             "namespace": "user:global", "capture_mode": "auto",
             "signal": "user", "confidence": 0.5,
             "source_ref": "session:a12probe"},
            env=env2)
        stub2 = _HubStub([{"ok": True, "receipts": []}])
        result2 = self.opqueue.flush("local", stub2, env=env2)
        self.assertIsNotNone(result2, "a live entry must be flushed")
        self.assertTrue(result2.get("ok"), result2)
        self.assertEqual(result2.get("expired_total"), 0, result2)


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


def test_local_flush_reports_expired_total():
    _run_one(LocalFlushReportsExpiredTest, "test_local_flush_reports_expired_total")


def test_remote_flush_reports_expired_total():
    _run_one(RemoteFlushReportsExpiredTest, "test_remote_flush_reports_expired_total")


if __name__ == "__main__":
    unittest.main()
