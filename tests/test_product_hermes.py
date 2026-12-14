"""Baseline acceptance checks for issue #615 Hermes ACK discovery."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import _store_guard  # noqa: F401
from test_hermes_evidence import _load_provider as _load_hermes_provider


class ProductHermesTest(unittest.TestCase):
    def setUp(self):
        self.plugin = _load_hermes_provider()
        self.tmp = tempfile.TemporaryDirectory(prefix="u03-hermes-")
        self.provider = self.plugin.ZmemMemoryProvider()

    def tearDown(self):
        self.tmp.cleanup()

    def _initialize(self, remote=False):
        keys = ("ZMEM_HERMES_MODE", "ZMEM_MCP_URL", "ZMEM_MCP_TOKEN",
                "ZMEM_MCP_TOKEN_FILE", "ZMEM_REMOTE_URL",
                "ZMEM_HERMES_DEADLINE_S")
        saved = {key: os.environ.get(key) for key in keys}
        for key in keys:
            os.environ.pop(key, None)
        if remote:
            os.environ["ZMEM_MCP_URL"] = "https://hub.example.test/mcp"
        self.addCleanup(self._restore_environment, saved)
        self.provider.initialize("u03-session", hermes_home=self.tmp.name)

    @staticmethod
    def _restore_environment(saved):
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    @staticmethod
    def _ack_schema(schemas):
        return next((schema for schema in schemas
                     if schema.get("name") == "zmem_prefetch_ack"), None)

    def test_modes(self):
        schema = self._ack_schema(self.provider.get_tool_schemas())
        self.assertIn("Availability is conditional", schema["description"])
        self.assertEqual(set(schema), {"name", "description", "parameters"})
        self._initialize(remote=False)
        self.assertIsNone(self._ack_schema(self.provider.get_tool_schemas()))
        self.provider = self.plugin.ZmemMemoryProvider()
        self._initialize(remote=True)
        schema = self._ack_schema(self.provider.get_tool_schemas())
        self.assertIsNotNone(schema)
        self.assertIn("Availability is conditional", schema["description"])
        self.assertEqual(set(schema), {"name", "description", "parameters"})

    def test_local(self):
        self._initialize(remote=False)
        result = json.loads(self.provider.handle_tool_call(
            "zmem_prefetch_ack", {"reservation": "a" * 32}))
        self.assertEqual(result.get("error"), "unsupported_mode")
        self.assertIsNone(self._ack_schema(
            self.provider.get_tool_schemas()))

    def test_remote(self):
        self._initialize(remote=True)
        schema = self._ack_schema(self.provider.get_tool_schemas())
        self.assertIsNotNone(schema)
        self.assertTrue(callable(getattr(self.provider._transport,
                                         "prefetch_ack", None)))
        prefetch_ack = self.provider._transport.prefetch_ack
        self.provider._transport.prefetch_ack = None
        self.assertIsNone(self._ack_schema(self.provider.get_tool_schemas()))
        self.provider._transport.prefetch_ack = prefetch_ack
        self.assertIsNotNone(self._ack_schema(self.provider.get_tool_schemas()))
        reservation = "a" * 32
        outcomes = [
            {"committed": ["fixture-id"], "duplicate": False, "expired": False},
            {"committed": [], "duplicate": True, "expired": False},
            {"committed": [], "duplicate": False, "expired": True},
        ]
        # Keep the real McpHttp ACK wrapper and replace only its wire call.
        supported = {"operations_version": 1, "operations": {"prefetch_ack": {}}}
        wire = Mock(side_effect=[
            supported, outcomes[0],
            supported, outcomes[1],
            supported, outcomes[2],
            supported, asyncio.CancelledError(),
            {"operations_version": 1, "operations": {},
             "capabilities": ["prefetch-reservations"]},
            {"capabilities": ["prefetch-reservations"]}, outcomes[0],
            {"ok": False, "reason": "deadline_exceeded"},
        ])
        self.provider._transport._run_tool = wire
        self.assertIsNotNone(self._ack_schema(self.provider.get_tool_schemas()))
        wire.assert_not_called()

        def acknowledge():
            return json.loads(self.provider.handle_tool_call(
                "zmem_prefetch_ack", {"reservation": reservation}))

        for expected in outcomes:
            self.assertEqual(acknowledge(), expected)
        cancelled = acknowledge()
        self.assertFalse(cancelled["ok"])
        self.assertTrue(cancelled["reason"])
        self.assertEqual(acknowledge()["error"], "unsupported_mode")
        self.assertEqual(acknowledge(), outcomes[0])
        unavailable = acknowledge()
        self.assertEqual(unavailable, {"error": "unavailable"})

        requests = [call.args for call in wire.call_args_list]
        self.assertEqual([name for name, _ in requests], [
            "hello", "prefetch_ack", "hello", "prefetch_ack", "hello",
            "prefetch_ack", "hello", "prefetch_ack", "hello", "hello",
            "prefetch_ack", "hello",
        ])
        for name, args in requests:
            self.assertGreaterEqual(args["deadline_ms"], 1)
            self.assertLessEqual(args["deadline_ms"], 1000)
            if name == "prefetch_ack":
                self.assertEqual(args["reservation"], reservation)

        self._assert_remaining_ack_budget()

    def _assert_remaining_ack_budget(self):
        self.provider = self.plugin.ZmemMemoryProvider()
        self._initialize(remote=True)
        transport = self.provider._transport
        supported = {
            "operations_version": 1,
            "operations": {"prefetch_ack": {}},
        }
        outcome = {
            "committed": ["slow-hub-fixture"],
            "duplicate": False,
            "expired": False,
        }
        now = [0.0]

        def slow_call(name, arguments):
            now[0] += 0.3
            return supported if name == "hello" else outcome

        transport._run_tool = Mock(side_effect=slow_call)
        with patch.object(
                self.plugin, "time",
                SimpleNamespace(monotonic=lambda: now[0])):
            result = json.loads(self.provider.handle_tool_call(
                "zmem_prefetch_ack", {"reservation": "b" * 32}))

        self.assertEqual(result, outcome)
        requests = transport._run_tool.call_args_list
        self.assertEqual([call.args[0] for call in requests],
                         ["hello", "prefetch_ack"])
        self.assertEqual(requests[0].args[1]["deadline_ms"], 1000)
        self.assertEqual(requests[1].args[1]["deadline_ms"], 700)

        # A discovery call that consumes the absolute budget cannot be
        # followed by an ACK, even when the hub advertises support.
        now[0] = 0.0

        def exhausted_hello(name, arguments):
            now[0] = 1.0
            return supported

        transport._run_tool = Mock(side_effect=exhausted_hello)
        with patch.object(
                self.plugin, "time",
                SimpleNamespace(monotonic=lambda: now[0])):
            unavailable = json.loads(self.provider.handle_tool_call(
                "zmem_prefetch_ack", {"reservation": "c" * 32}))
        self.assertEqual(unavailable, {"error": "unavailable"})
        self.assertEqual(
            [call.args[0] for call in transport._run_tool.call_args_list],
            ["hello"],
        )

        # If the budget has already expired before discovery, do not send
        # hello or ACK.
        moments = iter((0.0, 1.0))
        transport._run_tool = Mock()
        with patch.object(
                self.plugin, "time",
                SimpleNamespace(monotonic=lambda: next(moments))):
            unavailable = json.loads(self.provider.handle_tool_call(
                "zmem_prefetch_ack", {"reservation": "d" * 32}))
        self.assertEqual(unavailable, {"error": "unavailable"})
        transport._run_tool.assert_not_called()


def _run_case(method_name):
    result = unittest.TestResult()
    ProductHermesTest(methodName=method_name).run(result)
    failures = [message for _, message in result.failures + result.errors]
    if failures:
        raise AssertionError("\n".join(failures))


def test_modes():
    _run_case("test_modes")


def test_local():
    _run_case("test_local")


def test_remote():
    _run_case("test_remote")


if __name__ == "__main__":
    unittest.main()
