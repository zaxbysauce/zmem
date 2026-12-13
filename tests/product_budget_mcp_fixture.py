"""In-process, bounded Streamable HTTP fixture for product-budget wire tests.

The fixture imports the production MCP server lazily, serves its real ASGI app
through httpx's ASGI transport, and never opens a network listener.
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Mapping


_RESPONSE_CAP = 64 * 1024
_REQUEST_TIMEOUT_S = 10.0
_PROTOCOL_VERSION = "2025-03-26"
_DEFAULT_TOKEN = "zmem-product-budget-fixture-synthetic-token"


def _owner_only(path: Path) -> None:
    """Restrict fixture map permissions; POSIX mode and Windows protected DACL."""
    if os.name != "nt":
        os.chmod(path, 0o600)
        return
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    result = subprocess.run(
        [str(icacls), str(path), "/inheritance:r", "/grant", os.environ["USERNAME"] + ":(F)"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=10, check=False,
    )
    if result.returncode:
        raise OSError("icacls could not pin the synthetic token map to its owner")


def _result_slice(body: bytes) -> bytes:
    """Return the exact JSON byte span of the JSON-RPC result value."""
    decoder = json.JSONDecoder()
    text = body.decode("utf-8")
    root = decoder.raw_decode(text)[0]
    if not isinstance(root, dict) or "result" not in root:
        raise ValueError("MCP response has no JSON-RPC result")
    marker = '"result"'
    key_at = text.find(marker)
    if key_at < 0:
        raise ValueError("MCP response result key is missing")
    colon = text.find(":", key_at + len(marker))
    start = colon + 1
    while start < len(text) and text[start].isspace():
        start += 1
    _, end = decoder.raw_decode(text, start)
    return body[len(text[:start].encode("utf-8")):len(text[:end].encode("utf-8"))]


def _payload(result: Any) -> Any:
    if isinstance(result, dict) and "structuredContent" in result:
        return result["structuredContent"]
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    try:
                        return json.loads(item["text"])
                    except ValueError:
                        pass
    return result


@dataclass
class ProductBudgetMcpFixture:
    server: Any
    implementation: Any
    app: Any
    client: Any
    verifier: Any
    principal_map: Any
    verified_token: Any
    token: str
    map_path: Path
    key: str
    session_id: str | None = None

    async def _request(self, message: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": _PROTOCOL_VERSION,
        }
        if self.session_id is not None:
            headers["MCP-Session-Id"] = self.session_id
        response = await asyncio.wait_for(
            self.client.post("/mcp", headers=headers, json=message),
            timeout=_REQUEST_TIMEOUT_S,
        )
        body = response.content
        if message.get("method") == "initialize":
            self.session_id = response.headers.get("mcp-session-id")
        if len(body) > _RESPONSE_CAP:
            raise ValueError(f"MCP producer response exceeded {_RESPONSE_CAP} bytes")
        response.raise_for_status()
        if "text/event-stream" in response.headers.get("content-type", ""):
            events = [line[6:].strip() for line in body.splitlines()
                      if line.startswith(b"data: ")]
            if not events:
                raise ValueError("MCP SSE response contained no data event")
            body = events[-1]
        data = json.loads(body)
        return body, data

    async def tool_names(self) -> set[str]:
        _, response = await self._request({
            "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/list",
            "params": {},
        })
        return {tool["name"] for tool in response["result"]["tools"]}

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call one tool; return exact encoded MCP result and business payload."""
        request_id = uuid.uuid4().hex
        raw, response = await self._request({
            "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        })
        if "error" in response:
            raise RuntimeError(f"MCP tools/call failed: {response['error']!r}")
        result = response.get("result")
        return {
            "result_bytes": _result_slice(raw),
            "result": result,
            "payload": _payload(result),
        }


@contextlib.asynccontextmanager
async def product_budget_mcp_fixture(
    *,
    repo_root: str | os.PathLike[str],
    environment: Mapping[str, str | None],
    token: str = _DEFAULT_TOKEN,
    principal: str = "product-budget-test",
    namespace: str = "project:product-budget-test",
    include_global: bool = False,
    postgres_inventory: bool = False,
    host: str = "synthetic-fixture",
    harness: str = "codex",
) -> AsyncIterator[ProductBudgetMcpFixture]:
    """Start the real production MCP app under bounded, local ASGI transport.

    `environment` is applied before importing/building the server and restored
    on exit. Set ZMEM_STORE, ZMEM_HOME, ZMEM_MODEL_AUTODOWNLOAD and
    ZMEM_MODELS_DIR there. A fresh scoped synthetic token map is always used.
    """
    import httpx

    repo = Path(repo_root).resolve()
    server_dir = repo / "hermes-plugin" / "server"
    previous: dict[str, str | None] = {}
    managed_env = set(environment) | {
        "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_TOKENS_FILE"
    }
    for name in managed_env:
        previous[name] = os.environ.get(name)
    for name, value in environment.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = str(value)

    temp = tempfile.TemporaryDirectory(prefix="zmem-product-budget-mcp-")
    client = None
    manager = None
    manager_started = False
    old_path = sys.path.copy()
    hup = getattr(signal, "SIGHUP", None)
    previous_hup = signal.getsignal(hup) if hup is not None else None
    try:
        map_path = Path(temp.name) / "principals.json"
        mapping = {
            token: {
                "principal": principal,
                "namespaces": [namespace, "user:global"] if include_global else [namespace],
                "host": host,
                "harness": harness,
            }
        }
        map_path.write_text(json.dumps(mapping), encoding="utf-8")
        _owner_only(map_path)
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ.pop("ZMEM_MCP_TOKEN_FILE", None)
        os.environ["ZMEM_MCP_TOKENS_FILE"] = str(map_path)

        spec = importlib.util.spec_from_file_location(
            f"zmem_product_budget_server_{uuid.uuid4().hex}",
            server_dir / "mcp_server.py",
        )
        if spec is None or spec.loader is None:
            raise ImportError("cannot load production MCP server module")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        server = module.build_server(
            host="127.0.0.1", port=8765, use_tls=False,
            postgres=object() if postgres_inventory else None,
        )
        verifier = getattr(server, "_token_verifier", None)
        principal_map = getattr(verifier, "_map", None)
        if principal_map is None:
            principal_map = getattr(server, "_principal_map", None)
        verified_token = await asyncio.wait_for(
            verifier.verify_token(token), timeout=_REQUEST_TIMEOUT_S
        )
        if verified_token is None:
            raise RuntimeError("synthetic fixture token did not verify")
        app = server.streamable_http_app()

        # Bound response production inside ASGI send, before httpx accumulates
        # bytes. The cap is per response, including streaming chunks.
        async def bounded_app(scope, receive, send):
            sent = 0
            async def bounded_send(message):
                nonlocal sent
                if message.get("type") == "http.response.body":
                    sent += len(message.get("body", b""))
                    if sent > _RESPONSE_CAP:
                        raise ValueError("ASGI MCP response exceeded 64 KiB")
                await send(message)
            await app(scope, receive, bounded_send)

        manager = app.router.lifespan_context(app)
        await manager.__aenter__()
        manager_started = True
        transport = httpx.ASGITransport(app=bounded_app)
        client = httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765",
            timeout=httpx.Timeout(_REQUEST_TIMEOUT_S),
        )
        fixture = ProductBudgetMcpFixture(
            server=server, implementation=module, app=app, client=client, verifier=verifier,
            principal_map=principal_map, verified_token=verified_token,
            token=token, map_path=map_path, key=token,
        )
        # Initialize the negotiated HTTP session before any tools/call.
        _, initialized = await fixture._request({
            "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "initialize",
            "params": {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {}, "clientInfo": {"name": "zmem-product-budget-test", "version": "1"},
            },
        })
        if "error" in initialized:
            raise RuntimeError(f"MCP initialize failed: {initialized['error']!r}")
        await asyncio.wait_for(
            client.post("/mcp", headers={
                "Authorization": f"Bearer {token}",
                "MCP-Protocol-Version": _PROTOCOL_VERSION,
                "MCP-Session-Id": fixture.session_id or "",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }, json={"jsonrpc": "2.0", "method": "notifications/initialized"}),
            timeout=_REQUEST_TIMEOUT_S,
        )
        yield fixture
    finally:
        if client is not None:
            await client.aclose()
        if manager_started and manager is not None:
            await manager.__aexit__(None, None, None)
        temp.cleanup()
        sys.path[:] = old_path
        if hup is not None and previous_hup is not None:
            signal.signal(hup, previous_hup)
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
