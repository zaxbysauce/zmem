"""Stand-in for the ``mcp`` client package, for tests without the real one.

Put ``tests/support/fake_mcp`` on PYTHONPATH and ``hermes-plugin/server/
mcp_client.py`` talks to a test hub over a plain TCP socket: one JSON line
``{"tool": ..., "arguments": ...}`` per call, one JSON line back. Connection
errors are real, so an unreachable hub is classified as in production.
"""
import asyncio
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

_LINE_LIMIT = 128 * 1024 * 1024


async def _roundtrip(url, request):
    parts = urlsplit(url)
    reader, writer = await asyncio.open_connection(
        parts.hostname, parts.port, limit=_LINE_LIMIT)
    try:
        writer.write(json.dumps(request).encode("utf-8") + b"\n")
        await writer.drain()
        line = await reader.readline()
    finally:
        writer.close()
    if not line:
        raise ConnectionResetError("test hub closed the connection")
    return json.loads(line)


class ClientSession:
    def __init__(self, read, _write):
        self._url = read

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def initialize(self):
        await _roundtrip(self._url, {"tool": "initialize", "arguments": {}})

    async def list_tools(self, cursor=None):
        fields = dict.fromkeys(
            ("reserve", "limit", "global_limit", "budget_tokens"), {})
        return SimpleNamespace(nextCursor=None, tools=[
            SimpleNamespace(name="prefetch", inputSchema={"properties": fields}),
            SimpleNamespace(name="prefetch_ack", inputSchema={}),
        ])

    async def call_tool(self, name, arguments):
        answer = await _roundtrip(
            self._url, {"tool": name, "arguments": arguments})
        return SimpleNamespace(
            isError=False, content=[SimpleNamespace(text=json.dumps(answer))])
