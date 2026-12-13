"""Reusable acceptance assertions for the #620 evidence response contract.

The current base exposes MCP tools through FastMCP's ToolManager (which returns
Python dictionaries), but has no byte/token-cap MCP parameters and no existing
test that captures serialized application tool-result bytes. The wire
assertion below therefore requires an actual ASGI request adapter supplied by
the caller; it never re-encodes a ToolManager dictionary and calls that parity.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping


TOKEN_BUDGET_CASES = (512, 1024, 2048)
CHARS_PER_TOKEN = 4


def independent_render_token_count(rendered_text: str) -> int:
    """Recompute the shipped deterministic 4-character estimate independently."""
    return len(rendered_text or "") // CHARS_PER_TOKEN


def _application_result(raw: bytes) -> dict[str, Any]:
    """Decode the exact emitted MCP application result, not JSON-RPC framing."""
    assert isinstance(raw, bytes), "adapter must return captured application-result bytes"
    result = json.loads(raw.decode("utf-8"))
    assert isinstance(result, dict)
    assert isinstance(result.get("content"), list), "MCP content wrapper missing"
    assert ("structuredContent" in result) or ("isError" in result), (
        "application result must retain its MCP structured/error wrapper"
    )
    return result


async def assert_mcp_wire_budget_matrix(
    request: Callable[..., Mapping[str, Any]],
    *,
    byte_ceiling: int,
    multibyte_marker: str = "東京",
) -> None:
    """Exercise the real local MCP ASGI request at 512/1024/2048 render tokens.

    request(max_response_bytes=..., max_render_tokens=...) must make a real
    request against the default streamable HTTP app and return:
      * application_result_bytes: the exact emitted JSON substring for the MCP
        tool result, including content/structuredContent/isError wrappers;
      * rendered_text: a separately assembled rendering of fixture evidence,
        not the implementation's reported token count;
      * payload: the decoded application-level result.

    JSON-RPC framing and the caller-controlled request ID are deliberately
    excluded. The adapter must slice result bytes from the captured response;
    do not re-encode a returned Python dictionary.
    """
    assert byte_ceiling > 0
    assert multibyte_marker
    for token_cap in TOKEN_BUDGET_CASES:
        outcome = await request(
            max_response_bytes=byte_ceiling,
            max_render_tokens=token_cap,
        )
        assert isinstance(outcome, Mapping)
        raw = outcome.get("application_result_bytes")
        rendered = outcome.get("rendered_text")
        payload = outcome.get("payload")
        assert isinstance(raw, bytes)
        assert isinstance(rendered, str)
        assert isinstance(payload, dict)
        assert len(raw) <= byte_ceiling, (
            f"complete MCP application result exceeded {byte_ceiling} bytes "
            f"at render cap {token_cap}: emitted {len(raw)}"
        )
        result = _application_result(raw)
        assert multibyte_marker.encode("utf-8") in raw, (
            "fixture must emit the multibyte UTF-8 marker in the exact wire bytes"
        )
        structured = result.get("structuredContent")
        if structured is not None:
            assert structured == payload
        measured = independent_render_token_count(rendered)
        assert measured <= token_cap, (
            f"independently measured render cost {measured} exceeds {token_cap}"
        )
        assert payload.get("results") is not None or payload.get("error"), (
            "bounded request must return results or a structured bounded error"
        )


def assert_bounded_minimum_budget_error(
    application_result_bytes: bytes,
    payload: Mapping[str, Any],
    *,
    byte_ceiling: int,
    minimum_required_bytes: int,
) -> None:
    """Pin the irreducible-envelope refusal without pretending it is success."""
    assert len(application_result_bytes) <= byte_ceiling
    assert minimum_required_bytes > byte_ceiling
    assert payload.get("error") or payload.get("code"), payload
    assert payload.get("minimum_required_bytes") == minimum_required_bytes


def assert_mcp_ids_first_details(
    projected: Mapping[str, Any],
    *,
    expected_ids: set[str],
    get_detail: Callable[[str], Mapping[str, Any]],
    denied_id: str | None = None,
) -> None:
    """Check body-free projection and real get-by-ID results under current grant."""
    rows = projected.get("results")
    assert isinstance(rows, list)
    assert {row.get("id") for row in rows} == expected_ids
    assert all("content" not in row for row in rows)
    assert all(isinstance(row.get("evidence_available"), bool) for row in rows)
    assert isinstance(projected.get("revision"), str) and projected["revision"]
    assert isinstance(projected.get("omitted_count"), int)
    for memory_id in expected_ids:
        detail = get_detail(memory_id)
        assert detail.get("id") == memory_id
        assert detail.get("content")
    if denied_id is not None:
        denied = get_detail(denied_id)
        assert denied.get("error") == "namespace_not_allowed", denied
        assert denied.get("id") != denied_id
        assert "content" not in denied


async def assert_mcp_grant_cursor(
    *,
    server: Any,
    verifier: Any,
    access_token: Any,
    token_key: str,
    map_path: str | Path,
    namespace: str,
    tool: str,
    continuation_args: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Reduce grants, reload the existing verifier, and reject its old cursor.

    The caller first obtains a cursor under a token map scoped to both
    namespace and user:global, then passes those continuation arguments. This
    reuses the verified test_t02_principal seam: _map.force_reload(), the same
    minted AccessToken, and auth_context_var around ToolManager calls. The
    map entry must use a test-only token; its old contents are restored.
    """
    path = Path(map_path)
    old_text = path.read_text(encoding="utf-8")
    mapping = json.loads(old_text)
    entry = mapping[token_key]
    old_namespaces = entry.get("namespaces")
    assert isinstance(old_namespaces, list)
    assert namespace in old_namespaces
    assert "user:global" in old_namespaces
    entry["namespaces"] = [namespace]

    async def invoke() -> Mapping[str, Any]:
        from mcp.server.auth.middleware.auth_context import auth_context_var
        from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

        context_token = auth_context_var.set(AuthenticatedUser(access_token))
        try:
            return await server._tool_manager.call_tool(
                tool, dict(continuation_args), context=None
            )
        finally:
            auth_context_var.reset(context_token)

    token_map = getattr(verifier, "_map", None)
    try:
        path.write_text(json.dumps(mapping), encoding="utf-8")
        assert token_map is not None and hasattr(token_map, "force_reload")
        token_map.force_reload()
        result = await invoke()
        assert isinstance(result, Mapping)
        assert result.get("code") == "stale_cursor", result
        assert result.get("action") == "restart", result
        assert result.get("results", []) == [], (
            "stale continuation must not substitute a different row"
        )
        return result
    finally:
        path.write_text(old_text, encoding="utf-8")
        if token_map is not None and hasattr(token_map, "force_reload"):
            token_map.force_reload()


def assert_remote_final_budget(
    stdout: bytes,
    *,
    byte_ceiling: int,
    expected_payload: Mapping[str, Any],
    expected_overlay: str | None = None,
) -> None:
    """Count complete remote stdout bytes, including JSON/newline/pending overlay."""
    assert isinstance(stdout, bytes)
    assert len(stdout) <= byte_ceiling, (
        f"remote CLI emitted {len(stdout)} bytes over {byte_ceiling}"
    )
    text = stdout.decode("utf-8")
    decoder = json.JSONDecoder()
    first = None
    end = None
    offset = 0
    for line in text.splitlines(keepends=True):
        if not line.lstrip().startswith("{"):
            offset += len(line)
            continue
        try:
            first, consumed = decoder.raw_decode(text[offset:].lstrip())
            end = offset + (len(text[offset:]) - len(text[offset:].lstrip())) + consumed
            break
        except ValueError:
            offset += len(line)
    assert isinstance(first, dict), "remote stdout must contain a JSON envelope"
    assert dict(first) == dict(expected_payload)
    if expected_overlay is not None:
        assert expected_overlay in text[end or 0:], (
            "pending overlay must be present and included in the byte count"
        )
    assert stdout.endswith(b"\n")


def assert_remote_flag_refusal(
    *,
    returncode: int,
    stdout: bytes,
    stderr: bytes,
    flag: str,
) -> None:
    """Pin remote_gate's existing named-refusal contract for unsupported flags."""
    combined = (stdout + b"\n" + stderr).decode("utf-8", errors="replace")
    assert returncode == 2
    assert f"{flag} is not supported in remote mode" in combined
    assert "ZMEM_REMOTE_URL is set" in combined


# Capability evidence rules for caller-owned cases:
# - local SQLite MCP is the only backend for which these request assertions
#   are defined at this base;
# - remote list/recall currently call hub namespace/limit operations, while
#   remote_gate rejects unsupported flags by name before routing;
# - the offline snapshot path projects the legacy live envelope and has no
#   byte-cap interface; require an explicit unsupported/refusal result there;
# - PostgreSQL MCP response-cap parity is not established by the cited writer
#   behavior. Keep it a reported unsupported lane unless a real PG adapter
#   advertises and exercises the operation. Never feed SQLite results through
#   a PostgreSQL-named fake to claim parity.
# - Offline cap behavior is also absent in the current snapshot projection.
#   The caller should apply assert_remote_flag_refusal to the cap flag for an
#   explicitly refused offline lane; do not reuse a legacy snapshot payload
#   and mark it as capped.
