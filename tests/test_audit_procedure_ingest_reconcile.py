"""Authoritative ingest must reconcile installed procedures whose source row it changes.

Issue #503's forward merge is the one ingest write that changes ``confidence``,
``trust_score`` and ``tags`` (and the usage counters) on an EXISTING row. Issue #568
binds every installed procedure to a digest of exactly those substantive fields of its
source rows (``procedures._source_revision``; the counters are excluded on purpose, so
ordinary feedback growth does not stale a procedure) and reconciles after its own
writers. Before this test the ingest lane did not, so a forward merge could change a
pinned source and leave the procedure installed on stale evidence (implementation
review, round 10, R15, found after the rebase onto #568).

Both ingest lanes end in ``_ingest_row``; each is driven at the handler with the
keyword arguments its own call site passes (``cmd_ingest_jsonl`` and
``cmd_ingest_jsonl_strict``), because the CLI refuses the upstream fixture's
non-UUID row id as malformed before the handler runs.

The same review's R14 is the sibling gap in ``update``: a dedup fold rewrites the
KEEPER row's confidence, signal, tags and taint while the command reconciled only the
superseded id. That gap predates this PR (it is on main) and is fixed here because
the fix is one reconcile call in a command this PR touches.

Run: python -X utf8 tests/test_audit_procedure_ingest_reconcile.py
"""
from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
# Module-top env pin (before ANY storelib / guard import): storelib freezes its
# store path at first import, and the guard refuses an unpinned run.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-proc-ingest-reconcile-"))
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"), "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"), "ZMEM_MODEL_AUTODOWNLOAD": "0",
                   "PYTHONIOENCODING": "utf-8"})
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(SCRIPTS))

import _store_guard  # noqa: F401,E402  (issue #244 isolation guard; after the env pin)
import test_procedures as _procedures_tests  # noqa: E402  (module alias: its class must not be collected here)
from storelib import procedures  # noqa: E402
from storelib.sync import _ingest_row  # noqa: E402

PINNED = "success-one"

# Each lane's call-site arguments, verbatim from cmd_ingest_jsonl / cmd_ingest_jsonl_strict.
DEFAULT_LANE = dict(allow_tombstones=False, capture_mode="manual", dedup_cache=None,
                    pair_expiry=None, pair_outcome=None, merge_existing=True,
                    peer_import=False, merge_stats={"merged": 0, "conflict_skipped": 0})
STRICT_LANE = dict(allow_tombstones=False, capture_mode="manual", preserve_ids=True,
                   merge_existing=True, peer_import=False,
                   merge_stats={"merged": 0, "conflict_skipped": 0}, quarantine_ledger=False)


class IngestReconcilesInstalledProcedures(unittest.TestCase):
    def _seeded(self):
        harness = _procedures_tests.ProcedureLifecycleTests(
            "test_rekey_cli_retires_linked_install_after_the_namespace_commit")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        return harness._seed_cli_installed_procedure()  # command, env, db, procedure_id, installed

    def _exported(self, command, env):
        out = subprocess.run([*command, "export-jsonl", "--namespace", "project:alpha"], env=env,
                             check=True, capture_output=True, text=True, encoding="utf-8", timeout=120)
        # The export carries several record kinds; only memory rows carry `id`.
        return {r["id"]: r for r in map(json.loads, filter(str.strip, out.stdout.splitlines()))
                if r.get("kind") == "memory"}[PINNED]

    def _status(self, db, procedure_id):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return procedures.procedure_status(conn, procedure_id)[0]
        finally:
            conn.close()

    def _changed_row(self, command, env):
        """The pinned row as a peer would send it after a confidence correction."""
        row = self._exported(command, env)
        row["confidence"] = 0.5
        row["state_rev"] = int(row.get("state_rev") or 0) + 1
        return row

    def _ingest(self, db, row, lane):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        noise = io.StringIO()
        with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise):
            outcome = _ingest_row(conn, row, **lane)
        conn.close()
        return outcome

    def _confidence(self, db):
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT confidence FROM memory WHERE id=?", (PINNED,)).fetchone()[0]

    def _assert_forward_merge_retires(self, lane, name):
        command, env, db, procedure_id, installed = self._seeded()
        self.assertEqual(self._status(db, procedure_id), "current")
        outcome = self._ingest(db, self._changed_row(command, env), lane)
        self.assertEqual(outcome, "skipped", "%s: the handler's existing-row outcome is unchanged" % name)
        self.assertEqual(self._confidence(db), 0.5, "%s: the forward merge landed the confidence change" % name)
        self.assertEqual(self._status(db, procedure_id), "stale", "%s: the source revision changed" % name)
        self.assertFalse(installed.exists(),
                         "%s: a forward merge changed a pinned source; the installation must be reconciled" % name)

    def test_default_lane_forward_merge_retires_the_installation(self):
        self._assert_forward_merge_retires(DEFAULT_LANE, "default lane")

    def test_strict_lane_forward_merge_retires_the_installation(self):
        self._assert_forward_merge_retires(STRICT_LANE, "strict lane")

    def test_a_conflict_skipped_row_leaves_the_installation_in_place(self):
        command, env, db, procedure_id, installed = self._seeded()
        row = self._changed_row(command, env)
        row["content"] = row["content"] + " (a divergent peer edit)"
        self._ingest(db, row, DEFAULT_LANE)
        self.assertNotEqual(self._confidence(db), 0.5, "nothing was merged")
        self.assertEqual(self._status(db, procedure_id), "current", "nothing was merged")
        self.assertTrue(installed.is_dir(), "nothing was merged, so nothing may be retired")


    def test_an_update_fold_retires_the_keepers_installation(self):
        """R14 (round 10): `update` folds a near-duplicate into a KEEPER row and
        rewrites that row's tags; before the fix only args.id was reconciled."""
        command, env, db, procedure_id, installed = self._seeded()
        with contextlib.closing(sqlite3.connect(db)) as conn:
            keeper = conn.execute("SELECT content FROM memory WHERE id=?", (PINNED,)).fetchone()[0]
            conn.execute("""INSERT INTO memory(id, namespace, type, content, confidence, signal, valid_from,
                              ingestion_ts, applied_count, violated_count, taint, trust_score, tags)
                            VALUES ('11111111-2222-4333-8444-555555555555', 'project:alpha', 'fact', ?, 0.9,
                                    'success', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 3, 0, 'trusted_internal', 0.9,
                                    '["procedural"]')""", (keeper + " Draft copy.",))
            conn.commit()
        result = subprocess.run(
            [*command, "update", "--id", "11111111-2222-4333-8444-555555555555",
             "--content", keeper, "--tags", "fold-rewritten"], env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            tags = conn.execute("SELECT tags FROM memory WHERE id=?", (PINNED,)).fetchone()[0]
        self.assertIn("fold-rewritten", tags, "precondition: the fold rewrote the keeper's tags")
        self.assertEqual(self._status(db, procedure_id), "stale", "the keeper's source revision changed")
        self.assertFalse(installed.exists(),
                         "an update fold changed a pinned source; the keeper's installation must be reconciled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
