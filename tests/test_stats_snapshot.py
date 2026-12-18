#!/usr/bin/env python
"""Issue #609 recurrence-class eradication: stats reads pin to ONE snapshot.

Guardrail for the class defined in the #609 recurrence sweep (multi-query
census reads without a snapshot contract). Sensitive by construction:
a PREDECLARED count oracle fixes every printed stats section from the
PRE-WRITER state; a writer commits BETWEEN stats' internal reads (WAL lets
the writer commit while the reader holds its snapshot); the printed
sections must match the pre-writer oracle exactly. On an unpinned
implementation the post-writer sections observe the committed row and the
count assertions FAIL - the named negative control (mutant: remove the
transaction wrapper) is expected RED at "total=" / "with_embedding=".

Run: python tests/test_stats_snapshot.py  (house convention)
"""
from __future__ import annotations
import io  # noqa: E402
import os as _os  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import struct  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import shutil  # noqa: E402
import unittest  # noqa: E402
from contextlib import redirect_stdout  # noqa: E402
from pathlib import Path  # noqa: E402

sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _store_guard  # noqa: F401  (issue #244 isolation guard)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))


class _CountingConn:
    """Connection facade: counts census SELECTs and fires one writer commit
    between the wrapped stats() call's internal reads (WAL lets the writer
    commit while the reader holds its pinned snapshot)."""

    def __init__(self, conn, store, hook_after):
        self._conn = conn
        self._store = store
        self._hook_after = hook_after
        self.selects = 0
        self.writer_fired = False

    def execute(self, sql, *a, **kw):
        text = str(sql)
        if ("FROM memory" in text or "FROM memory_vec" in text
                or "FROM sqlite_master" in text):
            self.selects += 1
            if self._hook_after is not None and self.selects > self._hook_after:
                self._hook_after = None
                writer = sqlite3.connect(self._store, timeout=5.0)
                try:
                    writer.execute("PRAGMA busy_timeout=5000")
                    blob = struct.pack("<384f", *([0.125] * 384))
                    writer.execute(
                        "INSERT INTO memory(id,namespace,type,content,confidence,"
                        "signal,valid_from,ingestion_ts,taint,embedding,"
                        "embedding_model,embedded_at) VALUES ('pin-c',"
                        "'user:census','fact','x',0.9,'test','2026-01-01T00:00:00Z',"
                        "'2026-01-01T00:00:00Z','trusted_internal',?, 'fixture',"
                        "'2026-01-01T00:00:00Z')", (blob,))
                    writer.commit()
                finally:
                    writer.close()
                self.writer_fired = True
        return self._conn.execute(sql, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class StatsSnapshotPinTest(unittest.TestCase):
    """Named negative control: with the transaction wrapper removed, the
    post-writer sections observe the committed row and the predeclared
    pre-writer count assertions FAIL (mixed totals). GREEN requires the
    one-transaction wrap."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-stats-pin-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        saved_env = {key: _os.environ.get(key) for key in _os.environ
                     if key.startswith("ZMEM_")}

        def restore_env():
            for key in [name for name in _os.environ if name.startswith("ZMEM_")]:
                _os.environ.pop(key, None)
            for key, value in saved_env.items():
                _os.environ[key] = value

        self.addCleanup(restore_env)
        self.store = self.tmp / "store.sqlite"
        _os.environ["ZMEM_STORE"] = str(self.store)
        _os.environ["ZMEM_DATA"] = str(self.tmp)
        _os.environ["ZMEM_MODELS_DIR"] = str(self.tmp / "no-models")
        _os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        self.saved_storelib_modules = {
            name: module for name, module in sys.modules.items()
            if name == "storelib" or name.startswith("storelib.")
        }
        for _cached in list(self.saved_storelib_modules):
            del sys.modules[_cached]

        def restore_modules():
            for name in [m for m in list(sys.modules)
                         if m == "storelib" or m.startswith("storelib.")]:
                del sys.modules[name]
            sys.modules.update(self.saved_storelib_modules)

        self.addCleanup(restore_modules)
        from storelib import schema

        conn = schema.connect()
        schema._prepare_store(conn)
        blob = struct.pack("<384f", *([0.125] * 384))
        for mid in ("pin-a", "pin-b"):
            conn.execute(
                "INSERT INTO memory(id,namespace,type,content,confidence,signal,"
                "valid_from,ingestion_ts,taint,embedding,embedding_model,embedded_at) "
                "VALUES (?, 'user:census','fact','x',0.9,'test','2026-01-01T00:00:00Z',"
                "'2026-01-01T00:00:00Z','trusted_internal',?, 'fixture',"
                "'2026-01-01T00:00:00Z')", (mid, blob))
        conn.execute("INSERT INTO memory_vec(embedding,memory_id) VALUES (?,?)",
                     (blob, "pin-a"))
        conn.commit()
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        conn.close()
        # PREDECLARED PRE-WRITER ORACLE: every printed stats section is fixed
        # from this state before the call runs.
        self.oracle = {
            "total_line": "total=2 live=2 superseded=0",
            "namespace_line": "  user:census: 2",
            "coverage_line": "  with_embedding=2 without_embedding=0",
            "revision_live_line": "  revision fixture: 2 live rows",
        }

    def _direct_count(self):
        conn = sqlite3.connect(self.store, timeout=5.0)
        try:
            return conn.execute("SELECT count(*) FROM memory").fetchone()[0]
        finally:
            conn.close()

    def test_stats_reads_share_one_snapshot(self):
        import sqlite_vec
        from storelib.recall import stats

        reader = sqlite3.connect(self.store, timeout=5.0)
        reader.row_factory = sqlite3.Row
        reader.enable_load_extension(True)
        sqlite_vec.load(reader)
        reader.enable_load_extension(False)
        reader.execute("PRAGMA busy_timeout=5000")
        # The writer fires after the second census SELECT, i.e. BEFORE the
        # coverage and revision sections are read - exactly the mixed-totals
        # window the class describes.
        proxy = _CountingConn(reader, self.store, hook_after=2)
        buf = io.StringIO()
        with redirect_stdout(buf):
            stats(proxy)
        out = buf.getvalue()
        self.assertGreaterEqual(proxy.selects, 5,
                                "the census read sequence must have run")
        self.assertTrue(proxy.writer_fired,
                        "the writer must have committed between census reads")
        # Predeclared oracle assertions (sensitive to mixed totals: an
        # unpinned implementation observes the committed row in the coverage
        # and revision sections and fails these exact lines).
        self.assertIn(self.oracle["total_line"], out)
        self.assertIn(self.oracle["namespace_line"], out)
        self.assertIn(self.oracle["coverage_line"], out)
        self.assertIn(self.oracle["revision_live_line"], out)
        self.assertNotIn("with_embedding=3", out)
        self.assertNotIn("total=3", out)
        self.assertFalse(reader.in_transaction,
                         "the wrap must end its owned read transaction")
        self.assertEqual(self._direct_count(), 3,
                         "sanity: the writer's row really committed")
        reader.close()


    def test_caller_owned_transaction_is_joined(self):
        """P-begin leg 1: when the caller holds a transaction, stats joins
        its snapshot, never commits it, and the caller still owns it."""
        import sqlite_vec
        from storelib.recall import stats

        reader = sqlite3.connect(self.store, timeout=5.0)
        reader.row_factory = sqlite3.Row
        reader.enable_load_extension(True)
        sqlite_vec.load(reader)
        reader.enable_load_extension(False)
        reader.execute("PRAGMA busy_timeout=5000")
        reader.execute("BEGIN")  # caller-owned transaction
        self.assertTrue(reader.in_transaction)
        proxy = _CountingConn(reader, self.store, hook_after=None)
        buf = io.StringIO()
        with redirect_stdout(buf):
            stats(proxy)
        out = buf.getvalue()
        self.assertIn("total=2 live=2 superseded=0", out)
        self.assertTrue(reader.in_transaction,
                        "stats must not commit a caller-owned transaction")
        self.assertEqual(self._direct_count(), 2,
                         "the joined snapshot must see pre-call state")
        reader.rollback()
        reader.close()

    def test_non_sqlite_failure_rolls_back_owned_transaction(self):
        from unittest.mock import patch
        from storelib import recall

        conn = sqlite3.connect(self.store, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        self.assertFalse(conn.in_transaction)
        with patch.object(recall, "_stats_unpinned",
                          side_effect=ValueError("injected non-sqlite failure")):
            with self.assertRaisesRegex(ValueError, "injected non-sqlite failure"):
                recall.stats(conn)
        self.assertFalse(conn.in_transaction,
                         "owned read transaction must roll back for BaseException")
        conn.close()

    def test_failed_begin_without_transaction_propagates(self):
        """P-begin leg 2: a BEGIN failure with NO active transaction
        propagates before any census SELECT runs (R8 fail-closed)."""
        import sqlite_vec
        from storelib.recall import stats

        reader = sqlite3.connect(self.store, timeout=5.0)
        reader.row_factory = sqlite3.Row
        reader.enable_load_extension(True)
        sqlite_vec.load(reader)
        reader.enable_load_extension(False)

        class _BrokenBeginConn:
            def __init__(self, conn):
                self._conn = conn
                self.selects = 0

            def execute(self, sql, *a, **kw):
                text = str(sql)
                if text.strip().upper().startswith("BEGIN"):
                    raise sqlite3.OperationalError("injected begin failure")
                if "SELECT" in text.upper():
                    self.selects += 1
                return self._conn.execute(sql, *a, **kw)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        proxy = _BrokenBeginConn(reader)
        with self.assertRaises(sqlite3.OperationalError):
            stats(proxy)
        self.assertEqual(proxy.selects, 0,
                         "no census SELECT may run after an unverifiable "
                         "BEGIN failure (R8 fail-closed)")
        reader.close()


if __name__ == "__main__":
    unittest.main()
