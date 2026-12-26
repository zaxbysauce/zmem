"""Tracked regression tests for the #558 provider-space surfaces (FC-5).

The generic CI loop installs the MCP SDK and sqlite-vec. These checks use
the store and doctor CLIs and storelib. The vector-backed cases skip when
sqlite-vec is absent.
The Hermes hub descriptor is covered in test_hermes_provider_space_descriptor.py.
The offline snapshot payload limit is covered in test_t11_offline_snapshot_supp.py.
"""
import _store_guard  # noqa: F401  (import runs the guard)
import json
import os
import re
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
        # The labeled live-row count, not any numeric token on the line.
        self.assertEqual(
            int(re.search(r"revision rev-alpha: (\d+) live rows", line).group(1)),
            2)
        self.assertIn("missing", line.lower())
        self.assertIn("native", line.lower())
        beta_lines = [line for line in p.stdout.splitlines()
                      if "rev-beta" in line]
        self.assertTrue(beta_lines)
        self.assertEqual(
            int(re.search(r"revision rev-beta: (\d+) live rows",
                          beta_lines[0]).group(1)),
            1)

    def test_stats_keeps_census_when_vec0_module_is_unavailable(self):
        """memory_vec listed in sqlite_master but its vec0 module unloadable:
        the native column degrades, the revision/blob/live counts still print."""
        self._seed_audit_store()
        import subprocess

        conn = sqlite3.connect(os.environ["ZMEM_STORE"])
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute(
            "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) "
            "VALUES ('table', 'memory_vec', 'memory_vec', 0, "
            "'CREATE VIRTUAL TABLE memory_vec USING zmem_absent_module(x)')")
        conn.commit()
        conn.close()
        env = dict(os.environ, PYTHONUTF8="1")
        p = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "stats"],
            capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        alpha = [line for line in p.stdout.splitlines()
                 if "revision rev-alpha" in line]
        self.assertTrue(alpha, p.stdout[-600:])
        self.assertIn("2 live rows", alpha[0])
        self.assertIn("2 with blob", alpha[0])
        self.assertIn("native index unavailable", alpha[0])
        self.assertNotIn("embedding revisions: unavailable", p.stdout)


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


class PeakRssProbeTest(unittest.TestCase):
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


class VerifyBackendVerdictTest(unittest.TestCase):
    """FB-012: the canary verdict is classified from the exception TYPE
    (ProviderTransportError), shared by doctor and embedding-health."""

    def setUp(self):
        import managed_provider as mp

        self.mp = mp
        self._tmp = tempfile.TemporaryDirectory(prefix="zmem-558-verdict-")
        self.scratch = Path(self._tmp.name)
        self._saved = {k: os.environ.get(k) for k in
                       ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
                        "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_EMBED_PROFILE",
                        "ZMEM_PROVIDER_CONFIG", "ZMEM_TEST_VERDICT_TOKEN")}
        os.environ["ZMEM_STORE"] = str(self.scratch / "store.sqlite")
        os.environ["ZMEM_DATA"] = str(self.scratch)
        os.environ["ZMEM_MODELS_DIR"] = str(self.scratch / "no-models")
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"
        os.environ["ZMEM_TEST_VERDICT_TOKEN"] = "verdict-secret"
        os.environ["ZMEM_EMBED_PROFILE"] = "Managed"  # case-insensitive gate

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.mp._load_config.cache_clear()
        self.mp._enroll.cache_clear()
        self._tmp.cleanup()

    def _configure(self, port, wrong_fixture_space=False):
        import hashlib

        space = {
            "revision": "rev-verdict", "model_sha256": "1" * 64,
            "tokenizer_sha256": "2" * 64, "dimensions": 2, "max_tokens": 64,
            "pooling": "mean", "normalization": "l2",
            "query_instruction": "query: ", "document_instruction": "doc: ",
        }
        identity = self.mp._space("embedding", space).identity
        if wrong_fixture_space:
            identity = "zmem-space-v1:" + "0" * 64
        fixture = {
            "space": identity, "reference": "verdict fixture",
            "query": {"inputs": ["query: a", "query: b"],
                      "outputs": [[1.0, 0.0], [0.0, 1.0]]},
            "document": {"inputs": ["doc: a", "doc: b"],
                         "outputs": [[1.0, 0.0], [0.0, 1.0]]},
        }
        fixture_path = self.scratch / "fixture.json"
        raw = json.dumps(fixture).encode("utf-8")
        fixture_path.write_bytes(raw)
        config = {
            "version": 1,
            "embedding": {
                "space": space,
                "backend": {
                    "device": "remote", "url": f"http://127.0.0.1:{port}/embed",
                    "token_env": "ZMEM_TEST_VERDICT_TOKEN", "ca_file": None,
                    "allow_private_http": True, "timeout_ms": 2000},
                "fallback": None,
                "fixture_path": str(fixture_path),
                "fixture_sha256": hashlib.sha256(raw).hexdigest(),
            },
            "reranking": None,
        }
        path = self.scratch / "provider.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        os.environ["ZMEM_PROVIDER_CONFIG"] = str(path)
        self.mp._load_config.cache_clear()
        self.mp._enroll.cache_clear()

    @staticmethod
    def _unused_port():
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _doctor_verdict(self):
        import doctor

        return doctor._verify_managed_backend()

    def _cli_verdict(self):
        import subprocess

        # embedding-health needs an existing store; create it under the
        # artifact-free fake profile first.
        init = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "stats"],
            capture_output=True, text=True, timeout=120,
            env=dict(os.environ, PYTHONUTF8="1", ZMEM_EMBED_PROFILE="fake"))
        self.assertEqual(init.returncode, 0, init.stderr[-300:])
        env = dict(os.environ, PYTHONUTF8="1")
        p = subprocess.run(
            [sys.executable, str(SCRIPTS / "store.py"), "embedding-health",
             "--verify", "--json"],
            capture_output=True, text=True, timeout=120, env=env)
        return json.loads(p.stdout)["backend_verify"], p

    def test_refused_port_is_unreachable_in_doctor_and_cli(self):
        self._configure(self._unused_port())
        doctor_verdict = self._doctor_verdict()
        self.assertEqual(doctor_verdict["status"], "unreachable", doctor_verdict)
        cli_verdict, proc = self._cli_verdict()
        self.assertEqual(cli_verdict["status"], "unreachable", proc.stdout[-400:])
        for verdict in (doctor_verdict, cli_verdict):
            # Constant category message: no URL, port or token.
            self.assertEqual(verdict["detail"], "remote provider request failed")
            self.assertNotIn("verdict-secret", json.dumps(verdict))
            self.assertNotIn("127.0.0.1", json.dumps(verdict))

    def test_transport_error_is_a_provider_error_subclass(self):
        self.assertTrue(issubclass(
            self.mp.ProviderTransportError, self.mp.ProviderError))

    def test_non_transport_failure_is_failed_in_doctor_and_cli(self):
        self._configure(self._unused_port(), wrong_fixture_space=True)
        doctor_verdict = self._doctor_verdict()
        self.assertEqual(doctor_verdict["status"], "failed", doctor_verdict)
        cli_verdict, proc = self._cli_verdict()
        self.assertEqual(cli_verdict["status"], "failed", proc.stdout[-400:])

    def test_message_text_no_longer_decides_the_verdict(self):
        """A non-transport error whose text mentions 'refused' stays failed."""
        self._configure(self._unused_port())
        original = self.mp._enroll

        def boom(*_args, **_kwargs):
            raise self.mp.ProviderError("connection refused by policy")

        boom.cache_clear = lambda: None
        self.mp._enroll = boom
        try:
            verdict = self.mp.verify_embedding_backend()
        finally:
            self.mp._enroll = original
        self.assertEqual(verdict["status"], "failed")

    def test_config_edit_in_place_is_picked_up(self):
        """F-09: the config cache is keyed on (path, mtime_ns, size)."""
        self._configure(self._unused_port())
        first = self.mp.configured("embedding")
        path = Path(os.environ["ZMEM_PROVIDER_CONFIG"])
        document = json.loads(path.read_text(encoding="utf-8"))
        document["embedding"]["backend"]["timeout_ms"] = 1234
        path.write_text(json.dumps(document, indent=2), encoding="utf-8")
        second = self.mp.configured("embedding")
        self.assertEqual(first.backend.timeout_ms, 2000)
        self.assertEqual(second.backend.timeout_ms, 1234)


if __name__ == "__main__":
    import unittest

    unittest.main(verbosity=2)
