"""Bounded optional fleet-prefetch protocol tests for OpenCode."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
SERVER = REPO_ROOT / "hermes-plugin" / "server" / "mcp_server.py"


def _envelope() -> dict:
    return {
        "results": [], "count": 0, "omitted": 0, "reason": "empty-pool",
        "excluded": [], "candidate_ids": [], "tokens_used": 0,
        "tokens_budget": 1500, "budget_dropped": 0,
        "budget_admission": 0, "budget_truncated": 0,
        "budget_dropped_protected": 0, "arms": {}, "rendered": "",
    }


class TransportBoundsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sys.path.insert(0, str(SCRIPTS))
        from fleet.transport import DeadlineExecutor, McpHttp  # noqa: PLC0415
        cls.DeadlineExecutor = DeadlineExecutor
        cls.McpHttp = McpHttp

    def test_default_omits_bound_fields_but_override_forwards_them(self):
        seen: list[dict] = []

        async def call(_url, _token, _tool, arguments):
            seen.append(dict(arguments))
            return _envelope()

        client = self.McpHttp(url="http://hub.invalid/mcp",
                              executor=self.DeadlineExecutor(), call_fn=call)
        client.prefetch("q", namespace="project:bounds", session_id="default",
                        moment="user_prompt", ops_tokens=[], lane=None)
        client.prefetch("q", namespace="project:bounds", session_id="override",
                        moment="user_prompt", ops_tokens=[], lane=None,
                        limit=2, global_limit=0, budget_tokens=2200)
        self.assertFalse({"limit", "global_limit", "budget_tokens"}
                         & set(seen[0]))
        self.assertEqual({key: seen[1][key] for key in
                          ("limit", "global_limit", "budget_tokens")},
                         {"limit": 2, "global_limit": 0,
                          "budget_tokens": 2200})

    def test_old_hub_rejection_of_override_is_visible(self):
        async def reject(_url, _token, _tool, _arguments):
            class LegacyHub(RuntimeError):
                prefetch_bounds_unsupported = True
            raise LegacyHub("hub-bounds-unsupported")

        client = self.McpHttp(url="http://hub.invalid/mcp",
                              executor=self.DeadlineExecutor(), call_fn=reject)
        envelope = client.prefetch(
            "q", namespace="project:bounds", session_id="old-hub",
            moment="user_prompt", ops_tokens=[], lane=None, budget_tokens=2200)
        self.assertEqual(envelope["reason"], "hub-bounds-unsupported")
        self.assertEqual(envelope["rendered"], "")


class SchemaNegotiationBoundsTest(unittest.TestCase):
    def test_missing_prefetch_schema_stops_after_eight_pages(self):
        """A hostile cursor cannot turn a passive read into an endless crawl."""
        keys = ("mcp", "mcp.client", "mcp.client.streamable_http")
        saved = {key: sys.modules.get(key) for key in keys}
        calls: list[object] = []

        class _Page:
            tools = []

            def __init__(self, cursor):
                self.nextCursor = "next-" + str(len(calls))

        class _Session:
            def __init__(self, *_args):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                return None

            async def list_tools(self, *, cursor=None):
                calls.append(cursor)
                return _Page(cursor)

            async def call_tool(self, *_args):  # pragma: no cover - must not run
                raise AssertionError("schema cap should stop before call_tool")

        class _Stream:
            async def __aenter__(self):
                return None, None, None

            async def __aexit__(self, *_args):
                return None

        try:
            mcp = types.ModuleType("mcp")
            mcp.ClientSession = _Session
            mcp.__path__ = []
            client = types.ModuleType("mcp.client")
            client.__path__ = []
            streamable = types.ModuleType("mcp.client.streamable_http")
            streamable.streamablehttp_client = lambda *_args, **_kwargs: _Stream()
            mcp.client = client
            client.streamable_http = streamable
            sys.modules.update({"mcp": mcp, "mcp.client": client,
                                "mcp.client.streamable_http": streamable})
            spec = importlib.util.spec_from_file_location(
                "zmem_prefetch_bounds_mcp_client",
                REPO_ROOT / "hermes-plugin" / "server" / "mcp_client.py")
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            with self.assertRaises(module.UnsupportedPrefetchBounds):
                asyncio.run(module._call("http://hub.invalid/mcp", "token",
                                         "prefetch", {
                                             "limit": 2,
                                             "query": "q",
                                         }))
            self.assertEqual(len(calls), 8)
        finally:
            sys.modules.pop("zmem_prefetch_bounds_mcp_client", None)
            for key, value in saved.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value

    def test_reserve_requires_both_prefetch_field_and_ack_tool(self):
        from unittest import mock

        class Page:
            def __init__(self, tools, next_cursor=None):
                self.tools = tools
                self.nextCursor = next_cursor

        class Session:
            pages = []
            invoked = []
            def __init__(self, *_args): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *_args): pass
            async def initialize(self): pass
            async def list_tools(self, *, cursor=None):
                return self.pages[0 if cursor is None else 1]
            async def call_tool(self, name, args):
                self.invoked.append((name, args))
                return types.SimpleNamespace(
                    isError=False, content=[types.SimpleNamespace(text='{"rendered": ""}')],
                )

        class Stream:
            async def __aenter__(self): return None, None, None
            async def __aexit__(self, *_args): pass

        mcp = types.ModuleType("mcp")
        mcp.ClientSession = Session
        mcp.__path__ = []
        client = types.ModuleType("mcp.client")
        client.__path__ = []
        stream = types.ModuleType("mcp.client.streamable_http")
        stream.streamablehttp_client = lambda *_args, **_kwargs: Stream()
        modules = {"mcp": mcp, "mcp.client": client, "mcp.client.streamable_http": stream}
        def prefetch(properties):
            return types.SimpleNamespace(name="prefetch", inputSchema={"properties": properties})
        ack = types.SimpleNamespace(name="prefetch_ack", inputSchema={"properties": {}})
        spec = importlib.util.spec_from_file_location(
            "zmem_reservation_probe_test", REPO_ROOT / "hermes-plugin/server/mcp_client.py",
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        with mock.patch.dict(sys.modules, modules):
            for pages in ([Page([prefetch({}), ack])],
                          [Page([prefetch({"reserve": {}})])]):
                Session.pages = pages
                Session.invoked = []
                with self.assertRaisesRegex(RuntimeError, "hub-reservation-unsupported"):
                    asyncio.run(module._call("http://hub.invalid/mcp", "token",
                                             "prefetch", {"reserve": True}))
                self.assertEqual(Session.invoked, [])
            Session.pages = [Page([prefetch({"reserve": {}})], "next"), Page([ack])]
            Session.invoked = []
            result = asyncio.run(module._call("http://hub.invalid/mcp", "token",
                                               "prefetch", {"reserve": True}))
            self.assertEqual(result, {"rendered": ""})
            self.assertEqual(Session.invoked, [("prefetch", {"reserve": True})])


try:
    import mcp  # noqa: F401
    MCP_AVAILABLE = True
except Exception:
    MCP_AVAILABLE = False


@unittest.skipUnless(MCP_AVAILABLE, "mcp package unavailable")
class HubBoundValidationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        server_dir = str(SERVER.parent)
        if server_dir not in sys.path:
            sys.path.insert(0, server_dir)
        spec = importlib.util.spec_from_file_location("zmem_bounds_mcp_server",
                                                       SERVER)
        assert spec is not None and spec.loader is not None
        cls.server = importlib.util.module_from_spec(spec)
        sys.modules["zmem_bounds_mcp_server"] = cls.server
        spec.loader.exec_module(cls.server)

    @classmethod
    def tearDownClass(cls) -> None:
        sys.modules.pop("zmem_bounds_mcp_server", None)

    def test_hub_bound_validator_accepts_extended_and_rejects_caps(self):
        valid, error = self.server._optional_prefetch_bound(
            2200, "budget_tokens", minimum=1, maximum=6000)
        self.assertEqual(valid, 2200)
        self.assertIsNone(error)
        for value in (6001, 0, True, 1.5, "not-a-number"):
            valid, error = self.server._optional_prefetch_bound(
                value, "budget_tokens", minimum=1, maximum=6000)
            self.assertIsNone(valid)
            self.assertIsInstance(error, dict)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
