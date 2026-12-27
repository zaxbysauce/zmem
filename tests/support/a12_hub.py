"""A map-mode hub without the ``mcp`` SDK, for the A12 write tests.

The Linux check runner has no ``mcp`` package. Only the SDK is replaced. The
hub tools, the token map, the engine child process, the store, the client
transport and the client queue are the real ones.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import site
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "hermes-plugin" / "server"
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"

TOKEN = "a12-token-for-tests"
PRINCIPAL = "a12-box"
NAMESPACE = "project:a12"


def entry(**changes):
    """One valid map entry; ``name=None`` removes a field."""
    value = {"principal": PRINCIPAL, "host": "a12-host", "harness": "a12",
             "namespaces": [NAMESPACE],
             "capabilities": ["read", "passive", "write", "mutate"]}
    value.update(changes)
    return {key: item for key, item in value.items() if item is not None}


def write_map(path, value):
    """Write a map (text, or a value for JSON) that the hub agrees to open."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value),
                    encoding="utf-8")
    if os.name == "nt":
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant",
             os.environ.get("USERNAME", "") + ":(F)"],
            capture_output=True, timeout=30, check=True)
    else:
        path.chmod(0o600)


def scratch():
    return tempfile.TemporaryDirectory(prefix="zmem-a12-",
                                       ignore_cleanup_errors=True)


def clean_env(root, **extra):
    """An environment that names no store, queue or hub but the given ones."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("ZMEM_")
           and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
    env.update({
        # A new HOME must not hide the packages of the user site.
        "PYTHONUSERBASE": site.getuserbase(),
        "HOME": str(root), "USERPROFILE": str(root),
        "ZMEM_MODELS_DIR": str(Path(root) / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
    })
    env.update({key: str(value) for key, value in extra.items()})
    return env


def run_store(env, *args, stdin=""):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args], env=env,
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120)


class _Stream:
    def __init__(self, _url, headers=None, **_kwargs):
        self._bearer = (headers or {}).get("Authorization", "")[len("Bearer "):]

    async def __aenter__(self):
        return self._bearer, None, None

    async def __aexit__(self, *_exc):
        return False


class _FastMCP:
    def __init__(self, *_args, token_verifier=None, **_kwargs):
        self.token_verifier = token_verifier
        self.tools = {}

    def tool(self, *_args, **_kwargs):
        def register(function):
            self.tools[function.__name__] = function
            return function
        return register

    def custom_route(self, *_args, **_kwargs):
        return lambda function: function


def _sdk(state):
    class Session:
        def __init__(self, read, _write):
            self._bearer = read

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, tool, arguments):
            server = state["server"]
            access = await server.token_verifier.verify_token(self._bearer)
            if access is None:
                raise PermissionError("401")
            function = server.tools[tool]
            known = inspect.signature(function).parameters
            state["access"] = access
            try:
                payload = await function(**{
                    key: value for key, value in arguments.items()
                    if key in known})
            finally:
                state["access"] = None
            return SimpleNamespace(isError=False, content=[
                SimpleNamespace(text=json.dumps(payload))])

    modules = {}
    for name in ("mcp", "mcp.client", "mcp.client.streamable_http",
                 "mcp.server", "mcp.server.auth", "mcp.server.auth.provider",
                 "mcp.server.auth.settings", "mcp.server.auth.middleware",
                 "mcp.server.auth.middleware.auth_context",
                 "mcp.server.fastmcp"):
        module = modules[name] = types.ModuleType(name)
        module.__path__ = []
        parent, _, leaf = name.rpartition(".")
        if parent:
            setattr(modules[parent], leaf, module)
    modules["mcp"].ClientSession = Session
    modules["mcp.client.streamable_http"].streamablehttp_client = _Stream
    provider = modules["mcp.server.auth.provider"]
    provider.AccessToken = type("AccessToken", (SimpleNamespace,), {})
    provider.TokenVerifier = type("TokenVerifier", (), {})
    modules["mcp.server.auth.settings"].AuthSettings = SimpleNamespace
    modules["mcp.server.auth.middleware.auth_context"].get_access_token = (
        lambda: state.get("access"))
    modules["mcp.server.fastmcp"].FastMCP = _FastMCP
    return modules


def _replaced(name):
    return (name == "mcp" or name.startswith("mcp.")
            or name in ("mcp_server", "auth", "bind_guard"))


@contextlib.contextmanager
def hub(root, tokens_file, *, postgres=None, home=REPO_ROOT, prepare=None):
    """Serve the real hub tools over a scratch store below ``root``.

    ``os.environ`` belongs to the hub inside this block, so a client must get
    its own environment as an argument. ``tokens_file`` is the raw value of
    ``ZMEM_MCP_TOKENS_FILE``. ``home`` is the checkout that holds the engine.
    ``prepare`` gets the ``auth`` module before the hub loads its map.
    """
    data = Path(root) / "hub-data"
    data.mkdir(parents=True, exist_ok=True)
    saved_env, saved_path = dict(os.environ), list(sys.path)
    saved_modules = {name: module for name, module in sys.modules.items()
                     if _replaced(name)}
    state = {}
    env = clean_env(root, ZMEM_HOME=home, ZMEM_STORE=data / "store.sqlite",
                    ZMEM_DATA=data, ZMEM_MCP_TOKENS_FILE=tokens_file)
    try:
        os.environ.clear()
        os.environ.update(env)
        for name in saved_modules:
            del sys.modules[name]
        sys.modules.update(_sdk(state))
        sys.path[:0] = [str(SERVER_DIR), str(SCRIPTS_DIR)]
        import auth
        import mcp_server
        from fleet import transport
        if prepare is not None:
            prepare(auth)
        state["server"] = mcp_server.build_server(
            host="127.0.0.1", port=0, use_tls=False, postgres=postgres)
        yield SimpleNamespace(
            store=data / "store.sqlite", auth=auth,
            tools=state["server"].tools,
            http=transport.McpHttp(
                url="http://hub.invalid/mcp", token=TOKEN,
                executor=transport.DeadlineExecutor(), deadline_s=90.0))
    finally:
        sys.path[:] = saved_path
        for name in [name for name in sys.modules if _replaced(name)]:
            del sys.modules[name]
        sys.modules.update(saved_modules)
        os.environ.clear()
        os.environ.update(saved_env)


def run_module(namespace):
    """Run every ``test_*`` function of a test file without pytest."""
    failed = 0
    for name, function in sorted(namespace.items()):
        if name.startswith("test_") and callable(function):
            try:
                function()
                print("PASS", name)
            except unittest.SkipTest as exc:
                print("SKIP", name, exc)
            except Exception as exc:  # noqa: BLE001 - report all of them
                failed += 1
                print("FAIL", name, type(exc).__name__, exc)
    return 1 if failed else 0
