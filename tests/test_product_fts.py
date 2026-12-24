"""AC4-AC6 (issue #629) fts-maintenance product checks.

RED at base, GREEN after the fix.

Pinned CLI surface (frozen; the implementer must honor these):

- ``store.py fts-maintenance --preview --json`` → envelope
  ``{"ok": true, "mode": "preview", "actions": [...], "index": {...},
  "estimated_work": {...}, "free_space": {...}, "readers": {...},
  "unknown": [...]}`` — NO writes; unknown stats listed ONLY in "unknown".
- ``store.py fts-maintenance --confirm --budget-pages N --json`` →
  ``{"ok": true, "mode": "merge", "budget_pages": N, "elapsed_ms": ...,
  "active_index_bytes_before": ..., "active_index_bytes_after": ...,
  "merge_changes": <int >= 0>, "work_remaining":
  "converged"|"pending"|"unknown", "next_action": "...",
  "busy": false}``; on contention ``"busy": true`` + non-empty
  ``next_action`` (yield, no corruption).
  ``merge_changes`` is the pinned receipt key for ACTUAL merge work (the
  ``conn.total_changes`` delta across the merge statement — an integer
  work counter, NOT pages). Work/no-op rule (SQLite FTS5 §6.8-6.9):
  delta >= 2 ⇒ work performed; delta < 2 ⇒ no-op ⇒ converged. Byte
  shrinkage alone never proves progress or convergence. CHECK_WRONG
  amendments (plan-critic Rounds 1-2, PC-5/PC-8); RED at base, GREEN
  after the fix.
- ``store.py fts-maintenance --status --json`` → ``{"ok": true, "mode":
  "status", "converged": bool, "active_index_bytes": N, "free_pages": N,
  "file_size": N, "work_remaining": ...}`` — the three size numbers are
  DISTINCT fields.

fixtures: per-instance TemporaryDirectory; ZMEM_MODEL_AUTODOWNLOAD=0;
journal_mode is forced DELETE after init for deterministic file-byte checks,
with an explicit WAL snapshot regression case.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(SCRIPTS_DIR / "storelib"))

NS = "project:fts"
MATCH_TERM = "quotamark"
TS = "2026-02-03T04:05:06Z"
INSERT_SQL = (
    "INSERT INTO memory (id, namespace, type, content, tags, "
    "source_ref, source_hash, confidence, signal, valid_from, "
    "ingestion_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
PREVIEW_KEYS = {"ok", "mode", "actions", "index", "estimated_work",
                "free_space", "readers", "unknown"}


class _Base(unittest.TestCase):
    """Per-instance store with >=200 rows, memory_fts populated,
    journal_mode DELETE forced (deterministic file bytes)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-prod-fts-")
        self.store_path = Path(self.tmp) / "store.sqlite"
        self._saved = {k: os.environ.get(k) for k in
                       ("ZMEM_STORE", "ZMEM_MODEL_AUTODOWNLOAD",
                        "ZMEM_RECALL_NARROW")}
        os.environ["ZMEM_STORE"] = str(self.store_path)
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ.pop("ZMEM_RECALL_NARROW", None)
        for mod in list(sys.modules.keys()):
            if mod == "store" or mod.startswith("storelib"):
                del sys.modules[mod]
        import storelib.schema as schema_mod
        self._schema = schema_mod
        conn = schema_mod.connect()
        schema_mod.init_db(conn)
        rows = [self._row(f"fts-{i:04d}",
                          f"{MATCH_TERM} payload row {i:04d} "
                          f"maintenance candidate chunk {i:04d}")
                for i in range(200)]
        # fragment the seeding (PC-8 round 2): commit every ~25 rows so
        # the FTS index holds multiple level-0 segments and a merge can
        # do real work (a single-transaction seed legitimately no-ops a
        # merge on this scale).
        for start in range(0, len(rows), 25):
            conn.executemany(INSERT_SQL, rows[start:start + 25])
            conn.commit()
        # deterministic byte assertions: WAL -> DELETE + full checkpoint
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        self.assertEqual(
            str(mode).lower(), "delete",
            "[fixture] journal_mode must be DELETE for deterministic "
            f"file-byte assertions (got {mode!r})")
        fts_count = conn.execute(
            "SELECT count(*) FROM memory_fts").fetchone()[0]
        self.assertGreaterEqual(
            fts_count, 200,
            "[fixture] inserts must populate memory_fts via triggers")
        conn.close()

    def tearDown(self):
        for key, val in self._saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _row(rid, content):
        return (rid, NS, "fact", content, "", "", "",
                0.9, "test", TS, TS)

    def run_fts(self, args, timeout=60, store_path=None):
        env = dict(os.environ)
        env["ZMEM_STORE"] = str(store_path or self.store_path)
        env["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        env.pop("ZMEM_RECALL_NARROW", None)
        argv = [sys.executable, "-X", "utf8",
                "skills/memory/scripts/store.py", "fts-maintenance",
                *args, "--json"]
        try:
            return subprocess.run(argv, cwd=str(REPO_ROOT), env=env,
                                  capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            self.fail(f"fts-maintenance {args} timed out after {timeout}s")

    @staticmethod
    def _env(proc, ac, args):
        try:
            return json.loads(proc.stdout.strip())
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"[{ac}] fts-maintenance {' '.join(args)} envelope is not "
                f"JSON: {exc} stdout={proc.stdout[:300]!r} "
                f"stderr={proc.stderr[:300]!r}") from exc

    def _sizes(self):
        out = []
        for suffix in ("", "-wal", "-journal"):
            p = Path(str(self.store_path) + suffix)
            out.append(p.stat().st_size if p.exists() else -1)
        return tuple(out)

    def _fts_enum(self):
        conn = sqlite3.connect(self.store_path.as_uri() + "?mode=ro",
                               uri=True)
        try:
            return [r[0] for r in conn.execute(
                "SELECT rowid FROM memory_fts WHERE memory_fts MATCH ?",
                (MATCH_TERM,))]
        finally:
            conn.close()


class test_preview(_Base):
    """AC4: preview reports state without writing.

    RED at base, GREEN after the fix.
    """

    def test_preview(self):
        before = self._sizes()
        proc = self.run_fts(["--preview"])
        self.assertEqual(
            proc.returncode, 0,
            f"[AC4] fts-maintenance --preview must exit 0 "
            f"rc={proc.returncode} err={proc.stderr[:400]}")
        env = self._env(proc, "AC4", ["--preview"])
        self.assertIs(env.get("ok"), True, "[AC4] envelope ok must be true")
        self.assertEqual(env.get("mode"), "preview", "[AC4] mode must be preview")
        actions = env.get("actions")
        self.assertIsInstance(actions, list, "[AC4] actions must be a list")
        self.assertTrue(actions, "[AC4] actions must be non-empty")
        for key in ("index", "estimated_work", "free_space", "readers"):
            self.assertIsInstance(env.get(key), dict,
                                  f"[AC4] {key} must be a dict")
        self.assertIsInstance(env.get("unknown"), list,
                              "[AC4] unknown must be a list")
        extra = set(env) - PREVIEW_KEYS
        self.assertFalse(
            extra,
            f"[AC4] unexpected envelope keys — unknown stats must live "
            f"ONLY in 'unknown', never fabricated: {sorted(extra)}")
        after = self._sizes()
        self.assertEqual(
            before, after,
            f"[AC4] preview must not write (file/journal bytes unchanged): "
            f"{before} -> {after}")

        # busy-reader leg (CHECK_WRONG amendment, PC-8a): a second
        # connection holds an open read transaction while preview runs;
        # preview must still succeed, report readers constraints, and
        # perform NO writes. RED at base, GREEN after the fix.
        conn2 = sqlite3.connect(str(self.store_path))
        try:
            conn2.isolation_level = None
            conn2.execute("BEGIN")
            held = conn2.execute(
                "SELECT id FROM memory LIMIT 1").fetchone()
            self.assertIsNotNone(
                held, "[AC4] busy-reader fixture must read a row")
            before_busy = self._sizes()
            proc_busy = self.run_fts(["--preview"])
            self.assertEqual(
                proc_busy.returncode, 0,
                f"[AC4] preview with a busy reader must exit 0 "
                f"rc={proc_busy.returncode} err={proc_busy.stderr[:400]}")
            env_busy = self._env(proc_busy, "AC4", ["--preview"])
            self.assertIs(
                env_busy.get("ok"), True,
                "[AC4] busy-reader preview ok must be true")
            self.assertEqual(
                env_busy.get("mode"), "preview",
                "[AC4] busy-reader preview mode must be preview")
            self.assertIsInstance(
                env_busy.get("readers"), dict,
                "[AC4] preview must return readers constraints while a "
                "reader is active")
            after_busy = self._sizes()
            self.assertEqual(
                before_busy, after_busy,
                f"[AC4] busy-reader preview must not write "
                f"(file/journal bytes unchanged): "
                f"{before_busy} -> {after_busy}")
        finally:
            try:
                conn2.rollback()
            finally:
                conn2.close()


class test_slice(_Base):
    """AC5: bounded confirm slice, yield on contention, resumable.

    RED at base, GREEN after the fix.
    """

    def test_slice(self):
        enum_before = self._fts_enum()
        self.assertTrue(enum_before,
                        "[AC5] fixture must enumerate memory_fts rows")

        proc1 = self.run_fts(["--confirm", "--budget-pages", "1"])
        self.assertEqual(
            proc1.returncode, 0,
            f"[AC5] bounded slice 1 must exit 0 rc={proc1.returncode} "
            f"err={proc1.stderr[:400]}")
        env1 = self._env(proc1, "AC5", ["--confirm", "--budget-pages", "1"])
        self.assertIs(env1.get("ok"), True, "[AC5] slice 1 ok must be true")
        self.assertEqual(env1.get("mode"), "merge", "[AC5] mode must be merge")
        self.assertEqual(env1.get("budget_pages"), 1,
                         "[AC5] budget_pages must echo the requested N")
        self.assertIn(env1.get("work_remaining"),
                      {"pending", "converged", "unknown"},
                      "[AC5] work_remaining must be a pinned value")
        if env1.get("busy"):
            self.assertTrue(
                env1.get("next_action"),
                "[AC5] busy must carry a non-empty next_action (yield)")
        self.assertEqual(
            enum_before, self._fts_enum(),
            "[AC5] slice 1 must not corrupt FTS result enumeration")

        # PROGRESS receipt (CHECK_WRONG amendments, PC-5/PC-8): the
        # envelope must carry the pinned merge_changes key (actual work =
        # conn.total_changes delta across the merge statement — an
        # integer work counter, NOT pages). The fragmented seed gives
        # multiple level-0 FTS segments, so the first slice on this
        # non-converged fixture must do REAL work: delta >= 2 per the
        # FTS5 work/no-op rule. RED at base, GREEN after the fix.
        self.assertIn(
            "merge_changes", env1,
            "[AC5] merge envelope must expose the pinned merge_changes "
            "receipt key")
        mc1 = env1.get("merge_changes")
        self.assertIsInstance(
            mc1, int, "[AC5] merge_changes must be an int")
        self.assertNotIsInstance(
            mc1, bool, "[AC5] merge_changes must not be a bool")
        self.assertGreaterEqual(
            mc1, 2,
            f"[AC5] the first slice on the fragmented (non-converged) "
            f"fixture must perform real merge work (merge_changes >= 2 "
            f"per the FTS5 work/no-op rule), got {mc1!r}")
        print(f"[AC5] slice 1 merge_changes={mc1}")

        # CONTENTION leg (CHECK_WRONG amendment, PC-8b): a second
        # connection holds BEGIN EXCLUSIVE over the store; the slice must
        # either yield (busy:true + non-empty next_action) or fail with an
        # actionable error, FTS enumeration stays intact, and a slice
        # after the lock is released must succeed.
        conn2 = sqlite3.connect(str(self.store_path))
        try:
            conn2.isolation_level = None
            conn2.execute("BEGIN EXCLUSIVE")
            conn2.execute("SELECT count(*) FROM memory").fetchone()
            proc_c = self.run_fts(["--confirm", "--budget-pages", "1"])
            if proc_c.returncode == 0:
                env_c = self._env(proc_c, "AC5",
                                  ["--confirm", "--budget-pages", "1"])
                self.assertIs(
                    env_c.get("ok"), True,
                    "[AC5] blocked slice ok must be true when it yields")
                self.assertTrue(
                    env_c.get("busy"),
                    "[AC5] a slice blocked by an exclusive reader/writer "
                    "must report busy:true (yield), got "
                    f"busy={env_c.get('busy')!r}")
                self.assertTrue(
                    env_c.get("next_action"),
                    "[AC5] busy must carry a non-empty next_action")
            else:
                err = (proc_c.stderr or "").strip()
                self.assertTrue(
                    err,
                    "[AC5] a blocked slice that fails must carry an "
                    "actionable stderr error")
                low = err.lower()
                self.assertTrue(
                    any(tok in low for tok in
                        ("busy", "locked", "contend", "try again",
                         "unavailable")),
                    "[AC5] a blocked slice error must be actionable "
                    f"(busy/locked/try-again guidance): {err[:300]!r}")
        finally:
            try:
                conn2.rollback()
            finally:
                conn2.close()
        self.assertEqual(
            enum_before, self._fts_enum(),
            "[AC5] contention must not corrupt FTS result enumeration")
        proc_post = self.run_fts(["--confirm", "--budget-pages", "1"])
        self.assertEqual(
            proc_post.returncode, 0,
            f"[AC5] a slice after contention is released must succeed "
            f"rc={proc_post.returncode} err={proc_post.stderr[:400]}")
        env_post = self._env(proc_post, "AC5",
                             ["--confirm", "--budget-pages", "1"])
        self.assertIs(env_post.get("ok"), True,
                      "[AC5] post-contention slice ok must be true")
        self.assertIn(env_post.get("work_remaining"),
                      {"pending", "converged", "unknown"},
                      "[AC5] post-contention work_remaining must be a "
                      "pinned value")
        self.assertEqual(
            enum_before, self._fts_enum(),
            "[AC5] post-contention slice must not corrupt FTS result "
            "enumeration")

        # reopen in a fresh store.py subprocess: resume a second slice
        proc2 = self.run_fts(["--confirm", "--budget-pages", "1"])
        self.assertEqual(
            proc2.returncode, 0,
            f"[AC5] reopened slice 2 must resume and exit 0 "
            f"rc={proc2.returncode} err={proc2.stderr[:400]}")
        env2 = self._env(proc2, "AC5", ["--confirm", "--budget-pages", "1"])
        self.assertIs(env2.get("ok"), True, "[AC5] slice 2 ok must be true")
        self.assertIn(env2.get("work_remaining"),
                      {"pending", "converged", "unknown"},
                      "[AC5] slice 2 work_remaining must be a pinned value")
        self.assertEqual(
            enum_before, self._fts_enum(),
            "[AC5] slice 2 must not corrupt FTS result enumeration")


class test_done(_Base):
    """AC6: converged status with three distinct size fields; repeat
    confirm on a converged store performs no new writes.

    RED at base, GREEN after the fix.
    """

    def test_done(self):
        converged = False
        env_status = {}
        for i in range(10):
            proc = self.run_fts(["--confirm", "--budget-pages", "200"])
            self.assertEqual(
                proc.returncode, 0,
                f"[AC6] slice {i} must exit 0 rc={proc.returncode} "
                f"err={proc.stderr[:400]}")
            env = self._env(proc, "AC6",
                            ["--confirm", "--budget-pages", "200"])
            self.assertIs(env.get("ok"), True,
                          f"[AC6] slice {i} ok must be true")
            status = self.run_fts(["--status"])
            self.assertEqual(
                status.returncode, 0,
                f"[AC6] --status must exit 0 rc={status.returncode} "
                f"err={status.stderr[:400]}")
            env_status = self._env(status, "AC6", ["--status"])
            self.assertIs(env_status.get("ok"), True,
                          "[AC6] status ok must be true")
            self.assertEqual(env_status.get("mode"), "status",
                             "[AC6] status mode must be 'status'")
            if env_status.get("converged") is True:
                converged = True
                break
        self.assertTrue(
            converged,
            "[AC6] index must report converged within 10 slices of "
            "budget 200")

        a = env_status.get("active_index_bytes")
        f = env_status.get("free_pages")
        fs = env_status.get("file_size")
        for name, val in (("active_index_bytes", a),
                          ("free_pages", f),
                          ("file_size", fs)):
            self.assertIsInstance(
                val, int,
                f"[AC6] {name} must be a distinct numeric field (int)")
            self.assertNotIsInstance(
                val, bool, f"[AC6] {name} must not be a bool")
        self.assertGreaterEqual(
            len({a, f, fs}), 2,
            f"[AC6] the three size fields must be DISTINCT values, not "
            f"one number under three names (got {a!r}, {f!r}, {fs!r})")
        self.assertIn(env_status.get("work_remaining"),
                      {"converged", "pending", "unknown"},
                      "[AC6] status work_remaining must be a pinned value")

        # converged store: one more confirm must perform NO new writes
        before = self._sizes()
        proc = self.run_fts(["--confirm", "--budget-pages", "200"])
        self.assertEqual(
            proc.returncode, 0,
            f"[AC6] final confirm must exit 0 rc={proc.returncode} "
            f"err={proc.stderr[:400]}")
        env = self._env(proc, "AC6", ["--confirm", "--budget-pages", "200"])
        self.assertIs(env.get("ok"), True, "[AC6] final confirm ok")
        work = env.get("work_remaining")
        self.assertEqual(
            work, "converged",
            f"[AC6] the final confirm on a converged store must report "
            f"work_remaining == 'converged', got {work!r}")
        # convergence proof (CHECK_WRONG amendments, PC-5/PC-8): the
        # no-op rule is merge_changes < 2 AND file bytes unchanged AND
        # work_remaining "converged" — byte shrinkage alone never proves
        # convergence, and merge_changes is a work counter, NOT pages.
        # RED at base, GREEN after the fix.
        mc = env.get("merge_changes")
        self.assertIsInstance(
            mc, int,
            f"[AC6] final confirm must expose an int merge_changes, "
            f"got {mc!r}")
        self.assertNotIsInstance(
            mc, bool, "[AC6] merge_changes must not be a bool")
        self.assertLess(
            mc, 2,
            f"[AC6] a converged store's final confirm must be a no-op "
            f"(merge_changes < 2 per the FTS5 work/no-op rule), "
            f"got {mc!r}")
        self.assertEqual(
            before, self._sizes(),
            f"[AC6] no new writes on an already complete plan: "
            f"{before} -> {self._sizes()}")


class test_feedback_regressions(_Base):
    """Budget, convergence, empty-store, and read-only feedback regressions."""

    def test_empty_index_is_converged_and_confirm_does_not_write(self):
        empty_path = Path(self.tmp) / "empty.sqlite"
        conn = sqlite3.connect(str(empty_path))
        try:
            self._schema.init_db(conn)
        finally:
            conn.close()
        before = empty_path.read_bytes()

        proc_status = self.run_fts(["--status"], store_path=empty_path)
        self.assertEqual(proc_status.returncode, 0, proc_status.stderr[:400])
        status = self._env(proc_status, "F006", ["--status"])
        self.assertIs(status.get("converged"), True)
        self.assertEqual(status.get("work_remaining"), "converged")
        proc_preview = self.run_fts(["--preview"], store_path=empty_path)
        self.assertEqual(proc_preview.returncode, 0, proc_preview.stderr[:400])
        preview = self._env(proc_preview, "F006", ["--preview"])
        self.assertEqual(preview["index"].get("segments"), 0)

        proc_confirm = self.run_fts(
            ["--confirm", "--budget-pages", "1"], store_path=empty_path)
        self.assertEqual(proc_confirm.returncode, 0, proc_confirm.stderr[:400])
        confirm = self._env(
            proc_confirm, "F006", ["--confirm", "--budget-pages", "1"])
        self.assertEqual(confirm.get("merge_changes"), 0)
        self.assertEqual(confirm.get("work_remaining"), "converged")
        self.assertEqual(
            empty_path.read_bytes(), before,
            "[F006] confirming an already converged empty index must not write")

    def test_budget_is_falsifiable_and_interleaved_receipts_match_status(self):
        conn = sqlite3.connect(str(self.store_path))
        try:
            # Separate commits create many real FTS5 segments and enough
            # postings for a one-page budget to differ from an unbounded one.
            for start in range(0, 2000, 25):
                rows = []
                for rid in range(start, start + 25):
                    content = (f"{MATCH_TERM} budget-{rid} " +
                               " ".join(f"budgettoken{rid}_{j}"
                                         for j in range(40)))
                    rows.append(self._row(f"budget-{rid}", content))
                conn.executemany(INSERT_SQL, rows)
                conn.commit()
        finally:
            conn.close()

        small_path = Path(self.tmp) / "small-budget.sqlite"
        large_path = Path(self.tmp) / "large-budget.sqlite"
        shutil.copy2(self.store_path, small_path)
        shutil.copy2(self.store_path, large_path)

        initial_proc = self.run_fts(["--status"], store_path=small_path)
        self.assertEqual(initial_proc.returncode, 0, initial_proc.stderr[:400])
        initial = self._env(initial_proc, "F004", ["--status"])
        self.assertEqual(initial.get("work_remaining"), "pending")
        initial_preview_proc = self.run_fts(["--preview"], store_path=small_path)
        self.assertEqual(initial_preview_proc.returncode, 0,
                         initial_preview_proc.stderr[:400])
        initial_preview = self._env(
            initial_preview_proc, "F004", ["--preview"])
        self.assertGreater(initial_preview["index"].get("segments", 0), 1)

        small_proc = self.run_fts(
            ["--confirm", "--budget-pages", "1"], store_path=small_path)
        large_proc = self.run_fts(
            ["--confirm", "--budget-pages", "1000000"],
            store_path=large_path)
        self.assertEqual(small_proc.returncode, 0, small_proc.stderr[:400])
        self.assertEqual(large_proc.returncode, 0, large_proc.stderr[:400])
        small = self._env(
            small_proc, "F004", ["--confirm", "--budget-pages", "1"])
        large = self._env(
            large_proc, "F004", ["--confirm", "--budget-pages", "1000000"])
        self.assertLess(small.get("merge_changes", 0),
                        large.get("merge_changes", 0))
        self.assertEqual(small.get("work_remaining"), "pending")
        small_status_proc = self.run_fts(["--status"], store_path=small_path)
        small_status = self._env(small_status_proc, "F001", ["--status"])
        self.assertEqual(small_status.get("work_remaining"), "pending")

        # Ordinary writes between slices must not make a receipt claim
        # convergence while the same committed snapshot still has segments.
        for cycle in range(6):
            with sqlite3.connect(str(small_path)) as writer:
                rows = [
                    self._row(
                        f"interleaved-{cycle}-{rid}",
                        f"{MATCH_TERM} interleaved-{cycle}-{rid} "
                        + " ".join(f"writer{cycle}_{rid}_{j}"
                                   for j in range(12)))
                    for rid in range(25)
                ]
                writer.executemany(INSERT_SQL, rows)
                writer.commit()
            proc = self.run_fts(
                ["--confirm", "--budget-pages", "1"], store_path=small_path)
            self.assertEqual(proc.returncode, 0, proc.stderr[:400])
            receipt = self._env(
                proc, "F001", ["--confirm", "--budget-pages", "1"])
            status_proc = self.run_fts(["--status"], store_path=small_path)
            self.assertEqual(status_proc.returncode, 0, status_proc.stderr[:400])
            current = self._env(status_proc, "F001", ["--status"])
            self.assertEqual(receipt.get("work_remaining"),
                             current.get("work_remaining"))
            self.assertEqual(current.get("converged"),
                             receipt.get("work_remaining") == "converged")

    def test_deleted_rows_converge_with_bounded_slices(self):
        deleted_path = Path(self.tmp) / "deleted.sqlite"
        shutil.copy2(self.store_path, deleted_path)
        with sqlite3.connect(str(deleted_path)) as conn:
            conn.execute("DELETE FROM memory")
            conn.commit()

        converged = False
        for index in range(10):
            proc = self.run_fts(
                ["--confirm", "--budget-pages", "200"],
                store_path=deleted_path)
            self.assertEqual(proc.returncode, 0, proc.stderr[:400])
            receipt = self._env(
                proc, "F001", ["--confirm", "--budget-pages", "200"])
            status_proc = self.run_fts(["--status"], store_path=deleted_path)
            self.assertEqual(status_proc.returncode, 0, status_proc.stderr[:400])
            status = self._env(status_proc, "F001", ["--status"])
            self.assertEqual(receipt.get("work_remaining"),
                             status.get("work_remaining"))
            if status.get("converged") is True:
                converged = True
                break
        self.assertTrue(converged, "[F001] deleted-row segments must converge")

    def test_wal_preview_is_snapshot_based_and_leaves_no_store_sidecars(self):
        wal_path = Path(self.tmp) / "quiet-wal.sqlite"
        shutil.copy2(self.store_path, wal_path)
        conn = sqlite3.connect(str(wal_path))
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
        finally:
            conn.close()

        before_db = wal_path.read_bytes()
        before_sidecars = {
            path.name for path in wal_path.parent.glob(wal_path.name + "-*")
        }
        proc = self.run_fts(["--preview"], store_path=wal_path)
        self.assertEqual(proc.returncode, 0, proc.stderr[:400])
        preview = self._env(proc, "F010", ["--preview"])
        self.assertEqual(preview["readers"].get("journal_mode"), "wal")
        self.assertEqual(wal_path.read_bytes(), before_db)
        self.assertEqual(
            {path.name for path in wal_path.parent.glob(wal_path.name + "-*")},
            before_sidecars,
            "[F010] preview must not leave WAL or shared-memory sidecars")

        # A pinned read must stay internally consistent when a writer commits
        # after the first read but before preview/status finish their queries.
        snapshot_path = Path(self.tmp) / "snapshot-wal.sqlite"
        shutil.copy2(self.store_path, snapshot_path)
        writer = sqlite3.connect(str(snapshot_path))
        handle = None
        try:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute(INSERT_SQL, self._row("wal-before", "wal before"))
            writer.commit()
            from storelib.readonly import open_readonly
            from storelib import fts_maintenance
            handle = open_readonly(snapshot_path, pin_snapshot=True)
            read_conn = handle.conn
            read_conn.execute("BEGIN DEFERRED")
            before_count = read_conn.execute(
                "SELECT count(*) FROM memory_fts_docsize").fetchone()[0]
            writer.execute(INSERT_SQL, self._row("wal-after", "wal after"))
            writer.commit()
            after_count = read_conn.execute(
                "SELECT count(*) FROM memory_fts_docsize").fetchone()[0]
            self.assertEqual(before_count, after_count)
            self.assertTrue(fts_maintenance.preview(read_conn)["ok"])
            self.assertTrue(fts_maintenance.status(read_conn)["ok"])
        finally:
            if handle is not None:
                handle.close()
            writer.close()

    def test_busy_path_and_invalid_budget_use_json_error_envelopes(self):
        missing = Path(self.tmp) / "busy-missing.sqlite"
        proc = self.run_fts(
            ["--confirm", "--budget-pages", "1"], store_path=missing)
        self.assertEqual(proc.returncode, 2)
        error = self._env(proc, "F008", ["--confirm", "--budget-pages", "1"])
        self.assertIs(error.get("ok"), False)
        self.assertEqual(error.get("mode"), "merge")
        self.assertNotIn("busy", error)
        self.assertEqual(proc.stderr, "")

        negative = self.run_fts(["--confirm", "--budget-pages", "-1"])
        self.assertEqual(negative.returncode, 2)
        negative_error = self._env(
            negative, "F013", ["--confirm", "--budget-pages", "-1"])
        self.assertIs(negative_error.get("ok"), False)
        self.assertEqual(negative_error.get("mode"), "merge")
        self.assertIn("positive", negative_error.get("error", ""))
        self.assertEqual(negative.stderr, "")

    def test_positive_noop_restarts_once_with_negative_budget(self):
        from storelib import fts_maintenance

        budget = 1_000_000
        merge_calls = []
        real_conn = sqlite3.connect(str(self.store_path))

        class _OneNoopMergeProbe:
            """Turn the positive continuation into a no-op, then use real FTS."""

            def __init__(self, conn):
                self.conn = conn

            @property
            def in_transaction(self):
                return self.conn.in_transaction

            @property
            def total_changes(self):
                return self.conn.total_changes

            def execute(self, sql, params=()):
                if "VALUES('merge', ?)" in sql:
                    merge_calls.append(params[0])
                    if len(merge_calls) == 1:
                        # Exercise the real total_changes no-op branch without
                        # depending on a SQLite build's usermerge thresholds.
                        return self.conn.execute("SELECT 1")
                return self.conn.execute(sql, params)

            def commit(self):
                return self.conn.commit()

            def rollback(self):
                return self.conn.rollback()

        real_segment_state = fts_maintenance._segment_state
        segment_calls = 0

        def pinned_merge_in_progress(conn):
            nonlocal segment_calls
            segment_calls += 1
            if segment_calls <= 2:
                # The first observation makes merge_slice issue +N. The
                # second keeps multiple segments after its forced no-op.
                return (3, True)
            return real_segment_state(conn)

        probe = _OneNoopMergeProbe(real_conn)
        try:
            with mock.patch.object(
                    fts_maintenance, "_segment_state",
                    side_effect=pinned_merge_in_progress):
                receipt = fts_maintenance.merge_slice(probe, budget)
            current = fts_maintenance.status(real_conn)
        finally:
            real_conn.close()

        self.assertEqual(merge_calls, [budget, -budget])
        self.assertGreaterEqual(receipt.get("merge_changes", 0), 2)
        self.assertEqual(receipt.get("work_remaining"), "converged")
        self.assertTrue(current.get("converged"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
