"""Acceptance checks for issue #705 (AC9-AC11) â€” the local flush drains any
queue length in 256-op chunks.

AC9/AC10 are RED at base, GREEN after the fix:
- AC9: at base `ops-flush --local` sends the whole queue as ONE apply-ops
  batch, which refuses past the 256-op limit â€” 300 writes exit 1 and stay
  waiting; after the fix the flush chunks to 256 and applies all of them.
- AC10: at base a failing apply-ops call marks nothing (the whole batch is
  lost from receipt bookkeeping); after the fix each chunk's receipts are
  marked, so a failing second chunk keeps the first chunk's receipts and
  leaves only the rest waiting.
AC11 is PRESERVING: GREEN at base and at head â€” 256 writes or fewer behave
exactly as before.

Runs under pytest and standalone (CI convention):
``python -X utf8 -m pytest -q tests/test_a42_local_flush.py`` or
``python tests/test_a42_local_flush.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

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


class LocalFlushBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a42-flush-")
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

    def _enqueue(self, count, tag="a42"):
        ids = []
        for i in range(count):
            entry = self.opqueue.enqueue(
                "local", "capture",
                {"content": f"{tag} backlog probe {i}", "type": "fact",
                 "namespace": "user:global", "capture_mode": "auto",
                 "signal": "user", "confidence": 0.5,
                 "source_ref": "session:a42probe"},
                env=self.env)
            ids.append(entry["op_id"])
        return ids

    def _flush_cli(self):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-flush", "--local", "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=300, env=self.env)

    def _store_rows(self, tag):
        import sqlite3
        store = os.environ["ZMEM_STORE"]
        conn = sqlite3.connect(store)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM memory WHERE content LIKE ?",
                (f"{tag} backlog probe%",)).fetchone()[0]
        finally:
            conn.close()

    def _pending_ids(self):
        return [e["op_id"] for e in self.opqueue.pending("local", self.env)]


class MoreThanOneBatchTest(LocalFlushBase):
    """AC9 (issue #705): 300 waiting writes all apply in one local flush.
    RED at base, GREEN after the fix."""

    def test_more_than_one_batch(self):
        tag = "a42 ac9"
        self._enqueue(300, tag=tag)
        self.assertEqual(len(self._pending_ids()), 300)
        r = self._flush_cli()
        if r.returncode != 0:
            self.fail(
                "local flush failed past the 256-op limit "
                f"(exit {r.returncode}; stderr={r.stderr.strip()[:160]!r}; "
                f"still waiting={len(self._pending_ids())}; AC9 requires all "
                "300 writes to apply in one ops-flush --local)")
        self.assertEqual(len(self._pending_ids()), 0,
                         "AC9: the queue must drain completely")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out.get("count"), 300, out)
        self.assertEqual(len(out.get("receipts") or []), 300, out)
        # PC-8: the writes must be REALLY applied — committed receipts for
        # fresh unique writes and the rows present in the real store.
        statuses = {rc.get("status") for rc in out.get("receipts") or []}
        self.assertEqual(statuses, {"committed"},
                         f"AC9: every receipt must be committed: {statuses}")
        self.assertEqual(self._store_rows(tag), 300,
                         "AC9: the 300 writes must exist in the store")


class PartialFailureTest(LocalFlushBase):
    """AC10 (issue #705): a failing second chunk keeps the first chunk's
    receipts and leaves only the rest waiting."""

    def test_partial_failure(self):
        ids = self._enqueue(300)
        from storelib import cli as cli_mod

        def fake_run(argv, **kw):
            # Behave like the REAL apply-ops boundary: a payload over the
            # 256-op limit is refused outright (the authentic base failure);
            # a within-limit chunk gets receipts; the SECOND chunk call is
            # injected a subprocess failure.
            payload_lines = str(kw.get("input", "")).splitlines()
            if len(payload_lines) > 256:
                return mock.Mock(
                    returncode=2, stdout="",
                    stderr="[zmem] apply-ops: batch exceeds the 256-op limit")
            if not hasattr(fake_run, "calls"):
                fake_run.calls = 0
            fake_run.calls += 1
            payload_ids = [json.loads(l).get("op_id")
                           for l in payload_lines]
            if fake_run.calls == 1:
                receipts = [{"op_id": oid, "op": "capture",
                             "status": "committed"} for oid in payload_ids]
                out = io.StringIO(json.dumps(
                    {"ok": True, "count": len(receipts),
                     "receipts": receipts}) + "\n")
                return mock.Mock(returncode=0,
                                 stdout=out.getvalue(), stderr="")
            return mock.Mock(returncode=1, stdout="",
                             stderr="[zmem] apply-ops: injected chunk failure")

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with mock.patch("subprocess.run", side_effect=None) as patched:
                patched.side_effect = fake_run
                rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
        if len(self._pending_ids()) != 44:
            self.fail(
                "chunk failure lost all receipts "
                f"(still waiting={len(self._pending_ids())}; AC10 requires "
                "the first chunk's receipts marked (256 committed) and only "
                "the remaining 44 left waiting)")
        self.assertEqual(rc, 1, "a failing chunk must exit non-zero")
        entries = self.opqueue._read_entries(
            self.opqueue.queue_path("local", self.env))
        committed = {e["op_id"] for e in entries
                     if e.get("status") == "committed"}
        self.assertEqual(len(committed), 256,
                         "the first chunk's receipts must be marked")


class OneBatchTest(LocalFlushBase):
    """AC11 (issue #705, PRESERVING): 256 writes or fewer behave exactly as
    before (GREEN at base and at head)."""

    def test_one_batch(self):
        tag = "a42 ac11"
        self._enqueue(256, tag=tag)
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0,
                         f"base behavior regressed: {r.stderr[:200]}")
        self.assertEqual(len(self._pending_ids()), 0)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out.get("count"), 256, out)
        # PC-8: the writes must be REALLY applied (rows in the real store).
        statuses = {rc.get("status") for rc in out.get("receipts") or []}
        self.assertEqual(statuses, {"committed"},
                         f"AC11: every receipt must be committed: {statuses}")
        self.assertEqual(self._store_rows(tag), 256,
                         "AC11: the 256 writes must exist in the store")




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

def test_one_batch():
    _run_one(OneBatchTest, "test_one_batch")

def test_partial_failure():
    _run_one(PartialFailureTest, "test_partial_failure")

def test_more_than_one_batch():
    _run_one(MoreThanOneBatchTest, "test_more_than_one_batch")

if __name__ == "__main__":
    unittest.main()