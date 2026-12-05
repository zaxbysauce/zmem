"""Writers that change a row's procedure-digest fields reconcile its installed procedures.

Issue #568 binds every installed procedure to a digest of the substantive fields of its
source rows (``procedures._source_revision``: everything the row carries except the two usage
counters, so ordinary feedback growth does not stale a procedure) and reconciles after its own
writers. Several other writers change those fields on an EXISTING row: the ingest forward merge
(#503, this branch), the ingest dedup fold's keeper, a permitted ingest tombstone, the ``update``
dedup fold's keeper and the ``episode-close`` summary fold. Before this file none of them
reconciled, so each could leave a procedure installed on stale evidence (implementation review
round 10 R14/R15 and the plan critic's round 9, after the rebase onto #568). Only the forward merge
is new in this branch; the rest predate it and are fixed here with the same mechanism.

The ingest lanes are driven in two ways, each matching its caller's real transaction shape. The
strict lane owns one transaction around every row, so the handler cannot reconcile inside it: it
records the changed ids and the owner reconciles after the commit. Those tests go through the real
CLI path on a UUID-id fixture (both CLI lanes reject a non-UUID id before the handler). The default
lane calls the handler with no outer transaction, as its caller does, and is driven at the handler
with its call site's keyword arguments. The strict lane never folds (it is identity-preserving),
so the dedup fold has no strict-lane test; a control pins that. The episode summary fold needs
semantic similarity, which a model-less host cannot produce, so that one test stubs the duplicate
detector and covers only the reconcile after the commit.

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
from unittest.mock import patch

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
# The upstream fixture's ids, as UUIDs, so the strict CLI lane will accept its rows.
UUIDS = {
    "success-one": "11111111-2222-4333-8444-555555555555",
    "success-two": "11111111-2222-4333-8444-555555555556",
    "counterexample": "11111111-2222-4333-8444-555555555557",
}

# The default lane's call-site arguments, verbatim from cmd_ingest_jsonl.
DEFAULT_LANE = dict(allow_tombstones=False, capture_mode="manual", dedup_cache=None,
                    pair_expiry=None, pair_outcome=None, merge_existing=True,
                    peer_import=False, merge_stats={"merged": 0, "conflict_skipped": 0})


def _uuid_harness(case):
    """The upstream lifecycle fixture with UUID ids, so the strict CLI lane accepts
    its rows (a local class, so unittest does not collect its twenty-odd tests
    from this module). The ids are remapped AFTER the upstream seed, because the
    seed classifies a row as a success by the `success-` prefix of its id."""
    class _UuidHarness(_procedures_tests.ProcedureLifecycleTests):
        pass

    harness = _UuidHarness("test_rekey_cli_retires_linked_install_after_the_namespace_commit")
    harness.setUp()
    case.addCleanup(harness.doCleanups)
    harness.conn.executemany("UPDATE memory SET id=? WHERE id=?", [(v, k) for k, v in UUIDS.items()])
    harness.conn.executemany("UPDATE memory_evidence SET memory_id=? WHERE memory_id=?",
                             [(v, k) for k, v in UUIDS.items()])
    harness.conn.commit()
    # The attributed-outcome ledger names the memory id too.
    for path in sorted(harness.root.rglob("*.jsonl")):
        lines = path.read_text(encoding="utf-8").splitlines()
        changed = []
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                changed.append(line)
                continue
            if isinstance(record, dict) and record.get("memory_id") in UUIDS:
                record["memory_id"] = UUIDS[record["memory_id"]]
                changed.append(json.dumps(record))
            else:
                changed.append(line)
        path.write_text("".join(l + "\n" for l in changed), encoding="utf-8")

    def make_procedure():
        # The upstream method names the fixture ids literally.
        return _procedures_tests.create_procedure(
            harness.conn, namespace="project:alpha", title="Verify migration before rollout",
            trigger="When a deployment changes the persisted schema",
            steps=["Inspect the schema delta.", "Run the targeted migration test."],
            verification="Confirm rollback and read paths in staging.",
            source_memory_ids=[UUIDS["success-one"], UUIDS["success-two"]],
            counterexample_memory_ids=[UUIDS["counterexample"]])

    harness.conn.commit()
    harness.make_procedure = make_procedure
    return harness._seed_cli_installed_procedure()


class WritersReconcileInstalledProcedures(unittest.TestCase):
    def _seeded(self, uuid_ids=False):
        if uuid_ids:
            return _uuid_harness(self)
        harness = _procedures_tests.ProcedureLifecycleTests(
            "test_rekey_cli_retires_linked_install_after_the_namespace_commit")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        return harness._seed_cli_installed_procedure()  # command, env, db, procedure_id, installed

    def _exported(self, command, env, memory_id):
        out = subprocess.run([*command, "export-jsonl", "--namespace", "project:alpha"], env=env,
                             check=True, capture_output=True, text=True, encoding="utf-8", timeout=120)
        # The export carries several record kinds; only memory rows carry `id`.
        return {r["id"]: r for r in map(json.loads, filter(str.strip, out.stdout.splitlines()))
                if r.get("kind") == "memory"}[memory_id]

    def _status(self, db, procedure_id):
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            return procedures.procedure_status(conn, procedure_id)[0]
        finally:
            conn.close()

    def _confidence(self, db, memory_id):
        with contextlib.closing(sqlite3.connect(db)) as conn:
            return conn.execute("SELECT confidence FROM memory WHERE id=?", (memory_id,)).fetchone()[0]

    def _ingest_default(self, db, row, **override):
        """The default lane: the handler with no outer transaction, as cmd_ingest_jsonl calls it."""
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        noise = io.StringIO()
        with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise):
            outcome = _ingest_row(conn, row, **{**DEFAULT_LANE, "merge_stats": {"merged": 0, "conflict_skipped": 0}, **override})
        conn.close()
        return outcome

    def _strict_file(self, rows):
        path = _SCRATCH / ("strict-%d.jsonl" % len(list(_SCRATCH.iterdir())))
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
        return path

    def _ingest_strict(self, command, env, rows, *flags):
        """The strict lane through the real CLI: one transaction around the whole file."""
        path = self._strict_file(rows)
        result = subprocess.run([*command, "ingest-jsonl", "--in", str(path), "--strict", *flags],
                                env=env, capture_output=True, text=True, encoding="utf-8", timeout=180)
        return result

    # ---- forward merge (#503) ---------------------------------------------------------

    def _merge_row(self, command, env, memory_id):
        """The pinned row as a peer would send it after a confidence correction."""
        row = self._exported(command, env, memory_id)
        row["confidence"] = 0.5
        row["state_rev"] = int(row.get("state_rev") or 0) + 1
        return row

    def test_default_lane_forward_merge_retires_the_installation(self):
        command, env, db, procedure_id, installed = self._seeded()
        self.assertEqual(self._status(db, procedure_id), "current")
        outcome = self._ingest_default(db, self._merge_row(command, env, PINNED))
        self.assertEqual(outcome, "skipped", "the handler's existing-row outcome is unchanged")
        self.assertEqual(self._confidence(db, PINNED), 0.5, "the forward merge landed")
        self.assertEqual(self._status(db, procedure_id), "stale", "the source revision changed")
        self.assertFalse(installed.exists(),
                         "a forward merge changed a pinned source; the installation must be reconciled")

    def test_strict_lane_forward_merge_retires_the_installation(self):
        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        pinned = UUIDS[PINNED]
        result = self._ingest_strict(command, env, [self._merge_row(command, env, pinned)])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self._confidence(db, pinned), 0.5, "the forward merge landed")
        self.assertEqual(self._status(db, procedure_id), "stale", "the source revision changed")
        self.assertFalse(installed.exists(),
                         "the strict lane commits the same merge and must reconcile after its commit")

    def test_a_conflict_skipped_row_leaves_the_installation_in_place(self):
        command, env, db, procedure_id, installed = self._seeded()
        row = self._merge_row(command, env, PINNED)
        row["content"] = row["content"] + " (a divergent peer edit)"
        self._ingest_default(db, row)
        self.assertNotEqual(self._confidence(db, PINNED), 0.5, "nothing was merged")
        self.assertEqual(self._status(db, procedure_id), "current", "nothing was merged")
        self.assertTrue(installed.is_dir(), "nothing was merged, so nothing may be retired")

    # ---- dedup fold into an existing keeper ------------------------------------------

    def _near_duplicate(self, command, env, memory_id):
        """A new row that the ingest dedup fold merges into `memory_id`."""
        row = dict(self._exported(command, env, memory_id))
        row["id"] = "99999999-8888-4777-8666-555555555555"
        row["confidence"] = 1.0
        return row

    def _assert_fold_retires(self, db, procedure_id, installed, memory_id, lane):
        self.assertEqual(self._confidence(db, memory_id), 1.0, "%s: the fold rewrote the keeper" % lane)
        self.assertEqual(self._status(db, procedure_id), "stale", "%s: the keeper's revision changed" % lane)
        self.assertFalse(installed.exists(), "%s: the keeper's installation must be reconciled" % lane)

    def test_default_lane_dedup_fold_retires_the_keepers_installation(self):
        command, env, db, procedure_id, installed = self._seeded()
        outcome = self._ingest_default(db, self._near_duplicate(command, env, PINNED))
        self.assertEqual(outcome, "deduped")
        self._assert_fold_retires(db, procedure_id, installed, PINNED, "default lane")

    def test_strict_lane_never_folds_so_nothing_is_reconciled(self):
        """The strict lane is identity-preserving: a near-duplicate lands as its
        own row and the keeper is not touched, so there is no fold to reconcile."""
        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        pinned = UUIDS[PINNED]
        row = self._near_duplicate(command, env, pinned)
        result = self._ingest_strict(command, env, [row])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            landed = conn.execute("SELECT COUNT(*) FROM memory WHERE id=? AND superseded_at IS NULL",
                                  (row["id"],)).fetchone()[0]
        self.assertEqual(landed, 1, "precondition: the near-duplicate landed as its own live row")
        self.assertEqual(self._confidence(db, pinned), 0.9, "the keeper was not folded into")
        self.assertEqual(self._status(db, procedure_id), "current")
        self.assertTrue(installed.is_dir(), "nothing changed, so nothing may be retired")

    # ---- permitted tombstone -----------------------------------------------------------

    def _tombstone_row(self, command, env, memory_id):
        row = self._exported(command, env, memory_id)
        row["superseded_at"] = "2026-02-01T00:00:00Z"
        return row

    def test_default_lane_tombstone_retires_the_installation(self):
        command, env, db, procedure_id, installed = self._seeded()
        outcome = self._ingest_default(db, self._tombstone_row(command, env, PINNED),
                                       allow_tombstones=True)
        self.assertEqual(outcome, "tombstoned")
        self.assertFalse(installed.exists(),
                         "a tombstoned source can no longer back an installed procedure")

    def test_strict_lane_tombstone_retires_the_installation(self):
        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        result = self._ingest_strict(command, env, [self._tombstone_row(command, env, UUIDS[PINNED])],
                                     "--allow-tombstones")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(installed.exists(),
                         "the strict lane commits the same tombstone and must reconcile after it")

    # ---- the strict transaction boundary -------------------------------------------------

    def test_an_import_inside_a_callers_transaction_is_refused_before_it_is_read(self):
        """R17 (implementation review, round 11). Inside a caller's transaction the
        import could only land as a savepoint (strict) or be written without the
        commit its reconciliation waits for (legacy). Both refuse instead, before
        the file is even read, leaving the caller's transaction as it was."""
        from storelib import sync as sync_module

        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        pinned = UUIDS[PINNED]
        missing = str(_SCRATCH / "does-not-exist.jsonl")
        entries = {
            "strict": lambda conn: sync_module.cmd_ingest_jsonl_strict(
                conn, in_path=missing, source_ref=None),
            "auto-strict and legacy": lambda conn: sync_module.cmd_ingest_jsonl(
                conn, in_path=missing, source_ref=None),
        }
        for name, enter in entries.items():
            with self.subTest(name):
                conn = sqlite3.connect(db)
                conn.row_factory = sqlite3.Row  # the production shape
                self.addCleanup(conn.close)
                conn.execute("BEGIN")
                noise = io.StringIO()
                with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise):
                    rc = enter(conn)
                # On the SAME connection and BEFORE any rollback, so a written
                # then rolled-back value cannot pass as "nothing was written".
                self.assertTrue(conn.in_transaction, "the caller's transaction is left open")
                self.assertEqual(conn.execute("SELECT confidence FROM memory WHERE id=?",
                                              (pinned,)).fetchone()[0], 0.9, "nothing was written")
                self.assertEqual(rc, 2)
                self.assertIn("inside an open transaction", noise.getvalue())
                conn.rollback()
        self.assertEqual(self._status(db, procedure_id), "current")
        self.assertTrue(installed.is_dir())

    def test_a_rolled_back_strict_import_retires_nothing(self):
        """The rows to reconcile live only for the length of the import: a failure
        after one row merged rolls the merge back and must not retire anything."""
        from storelib import sync as sync_module

        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        pinned = UUIDS[PINNED]
        other = dict(self._exported(command, env, UUIDS["success-two"]))
        other["confidence"] = 0.4
        other["state_rev"] = int(other.get("state_rev") or 0) + 1
        path = self._strict_file([self._merge_row(command, env, pinned), other])
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        spool, _ = sync_module._stage_sync_source(str(path), force_strict=True)
        self.addCleanup(spool.close)
        real_ingest_row = sync_module._ingest_row
        seen = []
        observed = []

        def fail_on_the_second_row(handler_conn, obj, **kwargs):
            seen.append(obj["id"])
            if len(seen) == 2:
                # Inside the import's own transaction, before it is rolled
                # back: the first row's merge HAS been written (uncommitted).
                observed.append(handler_conn.execute(
                    "SELECT confidence FROM memory WHERE id=?", (pinned,)).fetchone()[0])
                raise RuntimeError("injected failure after the first row merged")
            return real_ingest_row(handler_conn, obj, **kwargs)

        noise = io.StringIO()
        with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise), \
                patch.object(sync_module, "_ingest_row", fail_on_the_second_row):
            with self.assertRaises(RuntimeError):
                sync_module._strict_ingest_staged(conn, spool, source_ref=None,
                                                  allow_tombstones=False, capture_mode=None)
        self.assertEqual(len(seen), 2, "precondition: the first row was applied before the failure")
        self.assertEqual(observed, [0.5], "precondition: the first row's merge was written before the failure")
        self.assertFalse(conn.in_transaction, "the failed import left no transaction open")
        self.assertEqual(self._confidence(db, pinned), 0.9, "the merge was rolled back")
        self.assertEqual(self._status(db, procedure_id), "current")
        self.assertTrue(installed.is_dir(), "a rolled-back import must retire nothing")

    # ---- `update` and `episode-close` folds --------------------------------------------

    def test_an_update_fold_retires_the_keepers_installation(self):
        """R14 (round 10): `update` folds a near-duplicate into a KEEPER row and
        rewrites that row's tags; before the fix only args.id was reconciled."""
        command, env, db, procedure_id, installed = self._seeded()
        with contextlib.closing(sqlite3.connect(db)) as conn:
            keeper = conn.execute("SELECT content FROM memory WHERE id=?", (PINNED,)).fetchone()[0]
            conn.execute("""INSERT INTO memory(id, namespace, type, content, confidence, signal, valid_from,
                              ingestion_ts, applied_count, violated_count, taint, trust_score, tags)
                            VALUES ('11111111-2222-4333-8444-555555555555', 'project:alpha', 'fact', ?, 0.9,
                                    'success', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', 3, 0,
                                    'trusted_internal', 0.9, '["procedural"]')""", (keeper + " Draft copy.",))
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

    def test_an_episode_summary_fold_retires_the_keepers_installation(self):
        """`episode-close --summary` writes the extractive summary through
        add_memory inside its own transaction; when that folds into a member row,
        the member's digest fields change. The fold needs semantic similarity, so
        the duplicate detector is stubbed to return the pinned member: this test
        covers the reconcile after the commit, not the detector."""
        from storelib import episodes as episodes_module
        from storelib import write as write_module

        self._uuid = True
        command, env, db, procedure_id, installed = self._seeded(uuid_ids=True)
        pinned = UUIDS[PINNED]
        self.assertEqual(self._status(db, procedure_id), "current")
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        noise = io.StringIO()
        with contextlib.redirect_stdout(noise), contextlib.redirect_stderr(noise), \
                patch.object(write_module, "_detect_duplicate",
                             lambda *a, **k: ({"id": pinned}, 0.95, None, False)):
            episode = episodes_module.episode_open(conn, namespace="project:alpha")
            episodes_module.episode_add(conn, episode_id=episode["id"], memory_id=pinned)
            episodes_module.episode_close(conn, episode_id=episode["id"], with_summary=True)
        self.assertIn("folded into member memory", noise.getvalue(),
                      "precondition: the summary folded into the pinned member")
        self.assertEqual(self._status(db, procedure_id), "stale", "the keeper's revision changed")
        self.assertFalse(installed.exists(),
                         "the summary fold changed a pinned source; the installation must be reconciled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
