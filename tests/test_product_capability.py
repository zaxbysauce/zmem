"""Baseline acceptance checks for issue #613 operation discovery.

These checks use the public MCP hello and tools/list surfaces.  The small
backend doubles provide only the attributes used by build_server so the
contract can be exercised without provisioning PostgreSQL.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "hermes-plugin" / "server"
sys.path.insert(0, str(ROOT / "tests"))
import _store_guard  # noqa: F401
sys.path.insert(0, str(SERVER_DIR))

MCP_AVAILABLE = importlib.util.find_spec("mcp") is not None


class _Postgres:
    schema_version = 20


class _PostgresWriter:
    pass


@unittest.skipUnless(MCP_AVAILABLE, "MCP server tests require the mcp package")
class ProductCapabilityTest(unittest.TestCase):
    def setUp(self):
        import mcp_server
        self.mcp_server = mcp_server
        self.saved_env = {key: os.environ.get(key) for key in (
            "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_POSTGRES_DSN",
            "ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO",
            "ZMEM_MCP_POSTGRES_WRITER_CONNINFO", "ZMEM_HOME",
            "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MCP_TOKENS_FILE")}
        for key in self.saved_env:
            os.environ.pop(key, None)
        scratch = tempfile.TemporaryDirectory(prefix="zmem-u03-mcp-")
        self.addCleanup(scratch.cleanup)
        os.environ.update(
            ZMEM_MCP_TOKEN="test-token-for-suite",
            ZMEM_HOME=str(ROOT),
            ZMEM_STORE=str(Path(scratch.name) / "store.sqlite"),
            ZMEM_DATA=scratch.name,
        )

    def tearDown(self):
        for key, value in self.saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _server(self, postgres=False, *, writer=True):
        if not postgres:
            return self.mcp_server.build_server(host="127.0.0.1", port=0)
        tokens = Path(os.environ["ZMEM_DATA"]) / "test-principals.json"
        tokens.write_text(json.dumps({
            "test-token-for-suite": {
                "principal": "test-u03", "host": "test-host", "harness": "claude",
                "namespaces": ["project:test-u03"],
            },
        }), encoding="utf8")
        tokens.chmod(0o600)
        with mock.patch.dict(os.environ, {"ZMEM_MCP_TOKENS_FILE": str(tokens)}):
            return self.mcp_server.build_server(
                host="127.0.0.1", port=0,
                postgres=_Postgres(),
                postgres_writer=_PostgresWriter() if writer else None)

    def _hello(self, server):
        return asyncio.run(server._tool_manager.call_tool(
            "hello", {}, context=None))

    def _tool_names(self, server):
        return {tool.name for tool in server._tool_manager.list_tools()}

    def _assert_operation_contract(self, server, backend):
        hello = self._hello(server)
        self.assertEqual(hello["operations_version"], 1)
        operations = hello["operations"]
        tools = self._tool_names(server)
        self.assertEqual(set(operations), tools)
        if backend == "sqlite":
            batch_scope = operations["apply_ops"]["scope"]
            self.assertIn("namespace_authorized_when_scoped", batch_scope)
            self.assertIn("identifier_authorized_when_scoped", batch_scope)
            for name in ("recall_preview", "list_memories_preview"):
                preview = operations[name]
                self.assertIn("namespace_authorized_when_scoped", preview["scope"])
                self.assertEqual(preview["deadline"], "optional_caller_budget_ms")
                self.assertEqual(preview["retry"], "safe")
        else:
            self.assertNotIn("apply_ops", operations)
            self.assertNotIn("recall_preview", operations)
            self.assertNotIn("list_memories_preview", operations)
        self.assertLessEqual(len(operations), 32)
        for name, descriptor in operations.items():
            with self.subTest(tool=name, backend=backend):
                self.assertEqual(descriptor["backend"], backend)
                self.assertIsInstance(descriptor["scope"], list)
                self.assertTrue(all(isinstance(x, str)
                                    for x in descriptor["scope"]))
                self.assertIsInstance(descriptor["projections"], list)
                self.assertTrue(all(isinstance(x, str)
                                    for x in descriptor["projections"]))
                self.assertIsNone(descriptor["deadline_ms"])
                self.assertIn(descriptor["deadline"], {
                    "optional_caller_budget_ms", "not_supported",
                })
                if name == "hello":
                    self.assertEqual(descriptor["deadline"], "not_supported")
                if name == "prefetch":
                    self.assertEqual(descriptor["deadline"],
                                     "optional_caller_budget_ms")
                self.assertIsInstance(descriptor["outcomes"], list)
                self.assertTrue(all(isinstance(x, str)
                                    for x in descriptor["outcomes"]))
                self.assertIn(descriptor["retry"], {
                    "safe", "same_identity", "reconcile"})

    def test_advertise(self):
        self._assert_operation_contract(self._server(), "sqlite")
        self._assert_operation_contract(self._server(postgres=True),
                                        "postgresql")

    def test_retry(self):
        hello = self._hello(self._server(postgres=True))
        operations = hello["operations"]
        self.assertEqual(operations["prefetch_ack"]["retry"], "same_identity")
        self.assertEqual(operations["add"]["retry"], "reconcile")
        for descriptor in operations.values():
            self.assertIn(descriptor["retry"], {
                "safe", "same_identity", "reconcile"})

    def test_compat(self):
        hello = self._hello(self._server())
        self.assertEqual(hello["protocol"], self.mcp_server._PROTOCOL_MAJOR)
        self.assertEqual(hello["capabilities"], sorted(hello["capabilities"]))
        for capability in ("protocol-negotiation", "namespace-scoping",
                           "prefetch-reservations", "delivery-ledger"):
            self.assertIn(capability, hello["capabilities"])
        read_only = self._hello(self._server(postgres=True, writer=False))
        writable = self._hello(self._server(postgres=True))
        self.assertIn("list_memories", hello["operations"])
        self.assertNotIn("list_memories", read_only["operations"])
        self.assertNotIn("add", read_only["operations"])
        self.assertIn("add", writable["operations"])
        self.assertEqual(read_only["protocol"], hello["protocol"])


def _run_case(method_name):
    if not MCP_AVAILABLE:
        raise unittest.SkipTest("MCP server tests require the mcp package")
    case = ProductCapabilityTest(methodName=method_name)
    case.setUp()
    try:
        getattr(case, method_name)()
    finally:
        try:
            case.tearDown()
        finally:
            case.doCleanups()


def test_advertise():
    _run_case("test_advertise")


def test_retry():
    _run_case("test_retry")


def test_compat():
    _run_case("test_compat")


if __name__ == "__main__":
    unittest.main()
