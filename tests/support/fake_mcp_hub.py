"""Pure-Python stand-in for the ``mcp`` SDK, client side and hub side.

The Linux check runner has no ``mcp`` package. Everything around the SDK stays
real: the hub's tool functions, its token verifier, the engine, the store, and
the client's ``McpHttp`` and ``mcp_client._call``.

``fake_hub`` serves the real hub tools in process. ``fake_client`` answers
every client call with a caller-supplied coroutine, whose optional ``offered``
attribute returns the arguments of each tool.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "hermes-plugin" / "server"
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"

_HUB_MODULES = ("mcp_server", "auth", "bind_guard")


class HTTPStatusError(Exception):
    """Same name, module and ``response`` attribute as the httpx class."""

    def __init__(self, message, response):
        super().__init__(message)
        self.response = response


HTTPStatusError.__module__ = "httpx"


class ConnectError(Exception):
    """The httpx class for a refused connection."""


ConnectError.__module__ = "httpx"


class TaskGroupError(Exception):
    """The ``exceptions`` shape that an anyio task group raises."""

    def __init__(self, *exceptions):
        super().__init__("unhandled errors in a TaskGroup (%d sub-exception)"
                         % len(exceptions))
        self.exceptions = exceptions


def http_status_error(status, *, text="", headers=None):
    """A rejected request as SDK 1.x surfaces it: ``raise_for_status`` inside
    a task group."""
    return TaskGroupError(HTTPStatusError(
        text or "Client error '%d' for url 'http://hub.invalid/mcp'" % status,
        SimpleNamespace(status_code=status, headers=headers or {})))


class _Stream:
    def __init__(self, _url, headers=None, **_kwargs):
        bearer = (headers or {}).get("Authorization", "")
        self._token = bearer[len("Bearer "):] if bearer else ""

    async def __aenter__(self):
        return self._token, None, None

    async def __aexit__(self, *_exc):
        return False


def _session_class(handler):
    class Session:
        def __init__(self, read, _write):
            self._token = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def initialize(self):
            return None

        async def list_tools(self, cursor=None):
            offered = getattr(handler, "offered", lambda: {
                "prefetch": ("limit", "global_limit", "budget_tokens",
                             "reserve"),
                "prefetch_ack": ()})
            return SimpleNamespace(nextCursor=None, tools=[
                SimpleNamespace(name=name, inputSchema={
                    "properties": {field: {} for field in fields}})
                for name, fields in offered().items()])

        async def call_tool(self, tool, arguments):
            payload = await handler(self._token, tool, arguments)
            return SimpleNamespace(isError=False, content=[
                SimpleNamespace(text=json.dumps(payload))])

    return Session


class _FastMCP:
    def __init__(self, *_args, token_verifier=None, **_kwargs):
        self.token_verifier = token_verifier
        self.tools = {}

    def tool(self, name=None, **_kwargs):
        def register(function):
            self.tools[name or function.__name__] = function
            return function
        return register

    def custom_route(self, *_args, **_kwargs):
        return lambda function: function


class _AccessToken(SimpleNamespace):
    pass


class _TokenVerifier:
    pass


def _sdk_modules(handler):
    names = ("mcp", "mcp.client", "mcp.client.streamable_http", "mcp.server",
             "mcp.server.auth", "mcp.server.auth.provider",
             "mcp.server.auth.settings", "mcp.server.auth.middleware",
             "mcp.server.auth.middleware.auth_context", "mcp.server.fastmcp")
    modules = {name: types.ModuleType(name) for name in names}
    for name, module in modules.items():
        module.__path__ = []
        parent, _, leaf = name.rpartition(".")
        if parent:
            setattr(modules[parent], leaf, module)
    modules["mcp"].ClientSession = _session_class(handler)
    modules["mcp.client.streamable_http"].streamablehttp_client = _Stream
    modules["mcp.server.auth.provider"].AccessToken = _AccessToken
    modules["mcp.server.auth.provider"].TokenVerifier = _TokenVerifier
    modules["mcp.server.auth.settings"].AuthSettings = SimpleNamespace
    modules["mcp.server.auth.middleware.auth_context"].get_access_token = (
        lambda: None)
    modules["mcp.server.fastmcp"].FastMCP = _FastMCP
    return modules


def _owned(name):
    return name == "mcp" or name.startswith("mcp.") or name in _HUB_MODULES


@contextlib.contextmanager
def fake_client(handler):
    """Install the stand-in; ``handler(token, tool, arguments)`` answers."""
    saved = {name: module for name, module in sys.modules.items()
             if _owned(name)}
    for name in saved:
        del sys.modules[name]
    sys.modules.update(_sdk_modules(handler))
    try:
        yield
    finally:
        for name in [name for name in sys.modules if _owned(name)]:
            del sys.modules[name]
        sys.modules.update(saved)


def strip_zmem_env(env):
    """Drop every variable that could select a store, a queue or a hub."""
    return {key: value for key, value in env.items()
            if not key.startswith("ZMEM_")
            and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}


@contextlib.contextmanager
def fake_hub(data_dir, token):
    """The real hub tools over a scratch store.

    ``os.environ`` belongs to the hub inside this block, so a client must get
    its own environment as an argument. Yields an object with ``call`` (one
    tool, called directly), ``http`` (the real client transport) and ``store``.
    """
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    store = data_dir / "store.sqlite"
    saved_env = dict(os.environ)
    saved_path = list(sys.path)
    state = {}

    async def handler(bearer, tool, arguments):
        server = state["server"]
        if await server.token_verifier.verify_token(bearer) is None:
            raise http_status_error(401)
        function = server.tools[tool]
        accepted = inspect.signature(function).parameters
        return await function(**{key: value for key, value in arguments.items()
                                 if key in accepted})

    # The schemas of the real tools, as FastMCP derives them.
    handler.offered = lambda: {
        name: inspect.signature(function).parameters
        for name, function in state["server"].tools.items()}

    os.environ.clear()
    os.environ.update(strip_zmem_env(saved_env))
    os.environ.update({
        "ZMEM_HOME": str(REPO_ROOT),
        "ZMEM_STORE": str(store),
        "ZMEM_DATA": str(data_dir),
        "ZMEM_MODELS_DIR": str(data_dir / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_MCP_TOKEN": token,
        "ZMEM_MCP_DEFAULT_NS": "project:fake-hub",
        "PYTHONIOENCODING": "utf-8",
    })
    try:
        with fake_client(handler):
            sys.path[:0] = [str(SERVER_DIR), str(SCRIPTS_DIR)]
            import mcp_server
            from fleet import transport
            state["server"] = mcp_server.build_server(
                host="127.0.0.1", port=0, use_tls=False)

            def http(bearer=token):
                return transport.McpHttp(
                    url="http://hub.invalid/mcp", token=bearer,
                    executor=transport.DeadlineExecutor(), deadline_s=90.0)

            async def call(tool, **arguments):
                return await state["server"].tools[tool](**arguments)

            yield SimpleNamespace(store=store, http=http, call=call,
                                  module=mcp_server)
    finally:
        sys.path[:] = saved_path
        os.environ.clear()
        os.environ.update(saved_env)
