"""Issue #708: dash-prefixed text traverses each actual Python producer."""
from __future__ import annotations
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    _guard_tmp = tempfile.TemporaryDirectory(prefix="zmem-a12-guard-")
    os.environ["ZMEM_STORE"] = str(Path(_guard_tmp.name) / "store.sqlite")
import _store_guard  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "support"))
import deepseek_harness as harness  # noqa: E402


class DashQueries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-a12-dash-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = root / "store.sqlite"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_") and k not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
        env.update(ZMEM_STORE=str(self.store), ZMEM_DATA=str(root), ZMEM_HOME=str(ROOT),
                   ZMEM_MCP_TOKEN="a12-test-token", ZMEM_MODELS_DIR=str(root / "missing"),
                   ZMEM_MODEL_AUTODOWNLOAD="0")
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        harness.seed_store(self.store, root, [("user:global", "fact", "ordinary acceptance memory")])

    def test_hermes(self):
        agent = types.ModuleType("agent")
        memory_provider = types.ModuleType("agent.memory_provider")
        memory_provider.MemoryProvider = type("MemoryProvider", (), {})
        agent.memory_provider = memory_provider
        name = "a12_hermes_provider"
        spec = importlib.util.spec_from_file_location(name, ROOT / "hermes-plugin" / "__init__.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"agent": agent, "agent.memory_provider": memory_provider, name: module}):
            spec.loader.exec_module(module)
            provider = module.ZmemMemoryProvider()
            for query in ("-cobalt", "-windlass", "ordinary"):
                with self.subTest(query=query):
                    result = json.loads(provider._tool_search({"query": query}))
                    self.assertNotIn("error", result, result)
                    self.assertIsInstance(result.get("results"), list, result)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "MCP package required")
    def test_mcp(self):
        sys.path.insert(0, str(ROOT / "hermes-plugin" / "server"))
        self.addCleanup(sys.path.remove, str(ROOT / "hermes-plugin" / "server"))
        import mcp_server
        server = mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)
        for name in ("recall", "search"):
            for query in ("-cobalt", "-windlass", "ordinary"):
                with self.subTest(tool=name, query=query):
                    result = asyncio.run(server._tool_manager.call_tool(name, {"query": query, "namespace": "user:global"}, context=None))
                    self.assertNotIn("error", result, result)
                    self.assertIsInstance(result.get("results"), list, result)


def test_dash_query():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(DashQueries)
    result = unittest.TestResult()
    suite.run(result)
    assert result.wasSuccessful() and result.testsRun == 2 and not result.skipped, (result.errors, result.failures, result.skipped)


if __name__ == "__main__":
    unittest.main()
