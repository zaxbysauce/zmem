"""Tracked regression tests for the #558 provider-space surfaces (FC-5).

Runs in the CI generic loop WITHOUT the mcp SDK: every surface here is
testable through the store/doctor CLIs and storelib directly. The hub
descriptor (mcp_server surfaces) and the snapshot payload-cap boundary are
exercised by the frozen trace checks; their tracked-regression coverage is
recorded as a residual in the PR body.
"""
import _store_guard  # noqa: F401  (import runs the guard)
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))


class _Base(unittest.TestCase):
    def setUp(self):
        # FC-14 (final critic round 2): the audit fixture DROPS memory_vec,
        # which requires the sqlite-vec extension to have created it. Without
        # the extension the seed crashes instead of degrading — skip visibly.
        try:
            import sqlite_vec  # noqa: F401
        except ImportError:
            self.skipTest("requires the sqlite-vec extension (fixture drops memory_vec)")
        self._tmp = tempfile.TemporaryDirectory(prefix="zmem-558-fc5-")
        scratch = Path(self._tmp.name)
        self.scratch = scratch
        self._saved = {k: os.environ.get(k) for k in
                       ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
                        "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_EMBED_PROFILE",
                        "ZMEM_PROVIDER_CONFIG")}
        os.environ["ZMEM_STORE"] = str(scratch / "store.sqlite")
        os.environ["ZMEM_DATA"] = str(scratch)
        os.environ["ZMEM_MODELS_DIR"] = str(scratch / "no-models")
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ["ZMEM_EMBED_PROFILE"] = "fake"

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _seed_audit_store(self):
        """A blob-bearing store whose native vector table is absent, at two
        revisions — the frozen audit's own state."""
        sys.path.insert(0, str(SCRIPTS))
        for name in ("storelib", "storelib.schema"):
            sys.modules.pop(name, None)
        from storelib import schema

        conn = schema.connect()
        schema.init_db(conn)
        schema.migrate(conn)
        for revision, count in (("rev-alpha", 2), ("rev-beta", 1)):
            for i in range(count):
                conn.execute(
                    "INSERT INTO memory (id, namespace, type, content, "
                    "confidence, signal, embedding, embedding_model, "
                    "source_ref, valid_from, ingestion_ts) VALUES "
                    "(?, ?, 'fact', ?, 0.5, 'test', ?, ?, 'fc5', "
                    "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                    (f"fc5-{revision}-{i}", "project:fc5", f"row {i}",
                     b"\x00" * 16, revision),
                )
        conn.commit()
        conn.execute("DROP TABLE memory_vec")
        conn.commit()
        conn.close()
        for name in ("storelib", "storelib.schema"):
            sys.modules.pop(name, None)


class StatsCensusByRevisionTest(_Base):
    """C5 surface: stats answers in the audit state and attributes
    membership per revision with visibility on the same line."""

    def test_stats_reports_per_revision_in_audit_state(self):
        self._seed_audit_store()
        import subprocess

        env = dict(os.environ, PYTHONUTF8="1")
        p = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "stats"],
            capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        alpha_lines = [line for line in p.stdout.splitlines()
                       if "rev-alpha" in line]
        self.assertTrue(alpha_lines)
        line = alpha_lines[0]
        numbers = [int(token) for token in __import__("re").findall(
            r"\d+", line)]
        self.assertIn(2, numbers)
        self.assertIn("missing", line.lower())
        self.assertIn("native", line.lower())
        beta_lines = [line for line in p.stdout.splitlines()
                      if "rev-beta" in line]
        self.assertTrue(beta_lines)
        self.assertIn(1, [int(token) for token in __import__("re").findall(
            r"\d+", beta_lines[0])])


class ReembedCheckAbsentIndexTest(_Base):
    """C5 surface: reembed --check answers a census (exit 0) marked
    native_index_absent instead of refusing when memory_vec is absent."""

    def test_check_answers_in_audit_state(self):
        self._seed_audit_store()
        import subprocess

        env = dict(os.environ, PYTHONUTF8="1")
        p = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "reembed", "--check",
             "--no-auto-rekey"],
            capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        self.assertIn("native_index_absent", p.stdout)
        self.assertIn("rev-alpha", p.stdout)


class PeakRssProbeTest(_Base):
    """FC-3: the Windows/POSIX peak-RSS probe returns a real positive
    measurement (never a fake zero) on this platform."""

    def test_peak_rss_positive(self):
        scripts_root = Path(__file__).resolve().parents[1] / "scripts"
        sys.path.insert(0, str(scripts_root))
        for name in ("eval_locomo_store",):
            sys.modules.pop(name, None)
        from eval_locomo_store import _peak_rss_mb

        value = _peak_rss_mb()
        self.assertIsNotNone(value)
        self.assertGreater(value, 0.0)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
