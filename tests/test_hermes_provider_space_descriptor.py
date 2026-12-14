"""Issue #558 (C1): the hub's hello `provider_space` descriptor resolution.

Covers the failure legs of `_provider_space_descriptor` in
hermes-plugin/server/mcp_server.py: the managed profile gate is
case-insensitive, a worker deployment still reports the configured space,
an unloadable provider module can never kill the hello, and an
unresolvable space logs one non-secret warning.

Run: python -X utf8 tests/test_hermes_provider_space_descriptor.py
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "hermes-plugin" / "server"

_TMP = tempfile.mkdtemp(prefix="zmem-558-hello-")
atexit.register(shutil.rmtree, _TMP, True)
os.environ.update({
    "ZMEM_STORE": os.path.join(_TMP, "store.sqlite"),
    "ZMEM_DATA": _TMP,
    "ZMEM_MODEL_AUTODOWNLOAD": "0",
    "PYTHONIOENCODING": "utf-8",
})
for _k in ("ZMEM_HOME", "ZMEM_PROVIDER_CONFIG", "ZMEM_EMBEDDING_WORKER"):
    os.environ.pop(_k, None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)

try:
    import mcp  # noqa: F401,E402
    MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - CI installs requirements.txt
    MCP_AVAILABLE = False


def _write_provider_config(directory: Path) -> Path:
    scripts = REPO_ROOT / "skills" / "memory" / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import managed_provider as mp
    finally:
        sys.path.remove(str(scripts))
    space = {
        "revision": "rev-hello", "model_sha256": "1" * 64,
        "tokenizer_sha256": "2" * 64, "dimensions": 2, "max_tokens": 64,
        "pooling": "mean", "normalization": "l2",
        "query_instruction": "query: ", "document_instruction": "doc: ",
    }
    fixture = directory / "fixture.json"
    raw = json.dumps({"space": mp._space("embedding", space).identity}).encode()
    fixture.write_bytes(raw)
    config = {
        "version": 1,
        "embedding": {
            "space": space,
            "backend": {"device": "cpu",
                        "model_file": str((directory / "model.bin").resolve()),
                        "tokenizer_file": str((directory / "tok.bin").resolve())},
            "fallback": None,
            "fixture_path": str(fixture.resolve()),
            "fixture_sha256": hashlib.sha256(raw).hexdigest(),
        },
        "reranking": None,
    }
    path = directory / "provider.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


@unittest.skipUnless(MCP_AVAILABLE, "mcp SDK not installed")
class ProviderSpaceDescriptorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["ZMEM_HOME"] = str(REPO_ROOT)
        sys.path.insert(0, str(SERVER_DIR))
        import mcp_server

        cls.server = mcp_server
        cls.config = _write_provider_config(Path(_TMP))

    def setUp(self):
        keys = ("ZMEM_EMBED_PROFILE", "ZMEM_PROVIDER_CONFIG",
                "ZMEM_EMBEDDING_WORKER")
        saved = {k: os.environ.get(k) for k in keys}

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)
        self.server._provider_space_warned = False
        self.server._managed_provider_module = None
        self.addCleanup(setattr, self.server, "_managed_provider_module", None)
        os.environ["ZMEM_EMBED_PROFILE"] = " Managed "
        os.environ["ZMEM_PROVIDER_CONFIG"] = str(self.config)
        os.environ.pop("ZMEM_EMBEDDING_WORKER", None)

    def test_mixed_case_profile_reports_the_space(self):
        descriptor = self.server._provider_space_descriptor()
        self.assertIsNotNone(descriptor)
        self.assertEqual(descriptor["revision"], "rev-hello")
        self.assertEqual(descriptor["dimensions"], 2)

    def test_worker_deployment_still_reports_the_configured_space(self):
        os.environ["ZMEM_EMBEDDING_WORKER"] = "1"
        descriptor = self.server._provider_space_descriptor()
        self.assertIsNotNone(descriptor)
        self.assertEqual(descriptor["revision"], "rev-hello")

    def test_non_managed_profile_reports_none(self):
        os.environ["ZMEM_EMBED_PROFILE"] = "minilm"
        self.assertIsNone(self.server._provider_space_descriptor())

    def test_module_load_failure_cannot_kill_hello(self):
        for error in (SystemExit(2), OSError("denied")):
            with self.subTest(error=type(error).__name__), mock.patch.object(
                    self.server, "_managed_provider_standalone",
                    side_effect=error):
                self.assertIsNone(self.server._provider_space_descriptor())

    def test_unloadable_module_logs_one_warning(self):
        # docs/MANAGED-VECTOR-PROVIDERS.md promises one hub warning when the
        # provider module cannot be loaded (raised or returned None).
        for outcome in ({"side_effect": OSError("C:/secret/path denied")},
                        {"return_value": None}):
            self.server._provider_space_warned = False
            with self.subTest(outcome=sorted(outcome)), mock.patch.object(
                    self.server, "_managed_provider_standalone", **outcome), \
                    self.assertLogs(self.server.logger, level="WARNING") as logs:
                self.assertIsNone(self.server._provider_space_descriptor())
                self.assertIsNone(self.server._provider_space_descriptor())
            self.assertEqual(len(logs.records), 1)
            self.assertIn("managed provider module unavailable", logs.output[0])
            self.assertNotIn("secret", logs.output[0])

    def test_unresolvable_space_logs_one_non_secret_warning(self):
        os.environ["ZMEM_PROVIDER_CONFIG"] = str(Path(_TMP) / "missing.json")
        with self.assertLogs(self.server.logger, level="WARNING") as logs:
            self.assertIsNone(self.server._provider_space_descriptor())
            self.assertIsNone(self.server._provider_space_descriptor())
        self.assertEqual(len(logs.records), 1)
        text = logs.output[0]
        self.assertIn("provider space resolve failed", text)
        self.assertNotIn("missing.json", text)

    def test_managed_profile_without_provider_config_warns_once(self):
        os.environ.pop("ZMEM_PROVIDER_CONFIG", None)
        with self.assertLogs(self.server.logger, level="WARNING") as logs:
            self.assertIsNone(self.server._provider_space_descriptor())
            self.assertIsNone(self.server._provider_space_descriptor())
        self.assertEqual(len(logs.records), 1)
        self.assertIn("no configured embedding provider", logs.output[0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
