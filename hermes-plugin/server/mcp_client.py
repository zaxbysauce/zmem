"""zmem MCP client — call one zmem MCP tool over StreamableHTTP and print it.

Issue #122 (Hermes compatibility parity): the remote passive prefetch
transport for the ``pre_llm_call`` reflect hook. The hook (stdlib-only,
sync) runs this file as a SUBPROCESS with ONE selector call per hook
invocation::

    python hermes-plugin/server/mcp_client.py --url <ZMEM_MCP_URL> \
        call prefetch --query <user_message> --namespace <namespace> \
        --session-id <session_id> --moment user_prompt \
        --lane hermes-compat [--ops-token <token> ...]

``moment=user_prompt`` and ``lane=hermes-compat`` are supplied by the
compatibility caller every time. The server's #159 selector owns the gate,
the one 1,500-token budget, the delivery ledger and the ``rendered`` fence;
this client validates the envelope boundary and prints the COMPLETE
selector envelope (all required keys, ``rendered`` included) as compact
JSON + one final LF. The hook merges its pending local failure text ahead
of ``rendered`` and commits the operation cursor only after a rendered
response — fail-open: ANY client failure (missing ``mcp`` lib, bad token,
refused connection, timeout, malformed envelope) is the hook's signal to
proceed without injection.

Usage:
    python mcp_client.py --url http://host:8765/mcp \
        [--token <secret> | --token-file <path>] \
        call prefetch --query <text> --namespace <ns> --session-id <sid> \
            --moment user_prompt --lane hermes-compat [--ops-token <t> ...]

Exit codes: 0 success · 1 transport/empty/invalid-envelope (fail-open
signal) · 2 usage or missing token · 3 the ``mcp`` package is absent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

# The closed #158/#159 selector-envelope key set; every key must be present
# or the response is a failed prefetch (issue #122).
_SELECTOR_ENVELOPE_KEYS = (
    "results", "count", "omitted", "reason", "excluded", "candidate_ids",
    "tokens_used", "tokens_budget", "budget_dropped", "budget_admission",
    "budget_truncated", "budget_dropped_protected", "arms", "rendered",
)

# Tool-refusal values proven content-free (stable machine codes the server
# actually mints for whole-call authorization decisions — namespace guard,
# revoked/uncapable token, impersonation; never prose, never a secret).
# Only these may cross the wire boundary as a structured code.
TOOL_REFUSAL_CODES = ("namespace_not_allowed", "capability_denied",
                      "principal_mismatch")


class ToolAnsweredError(RuntimeError):
    """The hub answered the call, and the answer is an error."""

    hub_answered = True


class ToolRefusalError(ToolAnsweredError):
    """A tool's structured refusal carrying one SAFE machine code.

    Still a :class:`RuntimeError`, so every legacy ``except RuntimeError``
    caller keeps its exact behavior; ``safe_code`` is always one of
    :data:`TOOL_REFUSAL_CODES` — arbitrary tool error text is never
    reflected into it (the knowledge transport reads only this attribute).
    """

    def __init__(self, code: str) -> None:
        if code not in TOOL_REFUSAL_CODES:
            raise ValueError("not a safe refusal code: %r" % (code,))
        super().__init__(code)
        self.safe_code = code


def _resolve_token(args: argparse.Namespace) -> str:
    if args.token:
        return args.token
    token_file = args.token_file or os.environ.get("ZMEM_MCP_TOKEN_FILE", "")
    if token_file:
        p = Path(token_file).expanduser()
        if p.is_file():
            raw = p.read_text(encoding="utf-8")
            # Same sniff rule as server auth.py: a file starting with '{' is
            # the JSON form {"token": ..., "namespaces": [...]} — take the
            # token field (the server enforces the namespaces); anything else
            # is a bare token file.
            if raw.lstrip().startswith("{"):
                try:
                    obj = json.loads(raw)
                    tok = obj.get("token") if isinstance(obj, dict) else None
                    if isinstance(tok, str) and tok.strip():
                        return tok.strip()
                except ValueError:
                    pass
                print(f"mcp_client: token file {p} starts with '{{' but is "
                      "not a valid {'token': ...} JSON object",
                      file=sys.stderr)
                return ""
            return raw.strip()
    env_token = os.environ.get("ZMEM_MCP_TOKEN", "")
    return env_token.strip()


class UnsupportedPrefetchBounds(RuntimeError):
    """The hub did not advertise the requested prefetch or recall fields."""
    prefetch_bounds_unsupported = True


# Tool schemas are a compatibility probe, not an unbounded discovery crawl.
# A compliant zmem hub exposes prefetch in its first tiny page; the finite cap
# prevents a malicious or broken cursor from extending a passive hook's
# network work beyond its transport deadline.
_MAX_PREFETCH_SCHEMA_PAGES = 8
# Optional fields that an older hub does not list and would silently ignore.
_PROBED_FIELDS = {
    "prefetch": {"limit", "global_limit", "budget_tokens"},
    "recall": {"global_limit"},  # issue #769
    "recall_preview": {"global_limit"},
}


async def _call(url: str, token: str, tool: str, arguments: dict, *,
                deadline_at_dispatch: Callable[[], int] | None = None) -> dict:
    """Call one MCP tool and return the parsed JSON object (the selector
    envelope for ``prefetch``). Raises on transport/tool errors; envelope
    key validation happens in ``main`` so its exit codes stay exact."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with streamablehttp_client(url, headers=headers) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            requested = _PROBED_FIELDS.get(tool, set()).intersection(arguments)
            wants_reservation = arguments.get("reserve") is True
            if wants_reservation:
                requested.add("reserve")
            supported = True
            if tool in _PROBED_FIELDS and requested:
                # Some older hubs silently discard unknown fields. Require both
                # the reserve field and the ACK tool before selecting anything.
                cursor = None
                seen_cursors: set[object] = set()
                found_tool = False
                found_ack = not wants_reservation
                for _ in range(_MAX_PREFETCH_SCHEMA_PAGES):
                    page = await session.list_tools(cursor=cursor)
                    for candidate in page.tools:
                        if candidate.name == tool:
                            schema = candidate.inputSchema
                            properties = schema.get("properties", {}) if isinstance(schema, dict) else {}
                            if not isinstance(properties, dict) or not requested.issubset(properties):
                                supported = False
                                break
                            found_tool = True
                        elif candidate.name == "prefetch_ack":
                            found_ack = True
                    if not supported or (found_tool and found_ack):
                        break
                    next_cursor = getattr(page, "nextCursor", None)
                    if (not isinstance(next_cursor, str) or not next_cursor
                            or next_cursor in seen_cursors):
                        supported = False
                        break
                    seen_cursors.add(next_cursor)
                    cursor = next_cursor
                else:
                    supported = False
                supported = supported and found_tool and found_ack
            if supported:
                if deadline_at_dispatch is not None:
                    arguments = {**arguments, "deadline_ms": deadline_at_dispatch()}
                result = await session.call_tool(tool, arguments)
    if not supported:
        if wants_reservation:
            raise RuntimeError("hub-reservation-unsupported")
        raise UnsupportedPrefetchBounds("hub-bounds-unsupported")
    preview_tool = tool in ("recall_preview", "list_memories_preview")
    if getattr(result, "isError", False):
        errs = " | ".join(
            getattr(b, "text", "") for b in (result.content or [])
            if getattr(b, "text", None)
        ).strip()
        if preview_tool and errs == f"Unknown tool: {tool}":
            return {"ok": False, "reason": "bounded-page-unsupported"}
        raise ToolAnsweredError(f"tool returned isError=True: {errs[:200]}")
    parts = []
    for block in (result.content or []):
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text)
    joined = "\n".join(parts)
    # FastMCP serializes the tool's dict return into a JSON text block; the
    # prefetch envelope must cross this boundary whole (never a bare context
    # string — issue #122).
    stripped = joined.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            raise ValueError("prefetch response is not valid JSON")
        if isinstance(obj, dict):
            if obj.get("error") and not preview_tool:
                err_text = str(obj["error"])[:200]
                # A whitelisted refusal code becomes the typed error (the
                # knowledge transport classifies it without string-guessing);
                # every other error stays a RuntimeError with its text.
                if err_text in TOOL_REFUSAL_CODES:
                    raise ToolRefusalError(err_text)
                raise ToolAnsweredError(err_text)
            return obj
    raise ValueError("prefetch response was not a JSON object")


def main() -> int:
    parser = argparse.ArgumentParser(prog="mcp_client.py",
                                     description="call one zmem MCP tool")
    parser.add_argument("--url", required=True,
                        help="MCP endpoint URL (ZMEM_MCP_URL)")
    parser.add_argument("--token", default="",
                        help="bearer token (defaults to ZMEM_MCP_TOKEN)")
    parser.add_argument("--token-file", default="",
                        help="file holding the bearer token "
                             "(defaults to ZMEM_MCP_TOKEN_FILE)")
    sub = parser.add_subparsers(dest="action", required=True)
    call = sub.add_parser("call", help="call a tool")
    call.add_argument("tool", help="tool name, e.g. prefetch")
    call.add_argument("--query", dest="query", type=str, default="",
                      help="query text for prefetch")
    call.add_argument("--namespace", dest="namespace", type=str, default="",
                      help="memory namespace for prefetch")
    call.add_argument("--session-id", dest="session_id", type=str, default="",
                      help="full session id for prefetch")
    call.add_argument("--moment", dest="moment",
                      choices=("session_start", "user_prompt", "pretool",
                               "subagent", "precompact"),
                      default=None,
                      help="runtime injection moment")
    call.add_argument("--lane", dest="lane",
                      choices=("claude", "codex", "zcode", "deepseek",
                               "hermes-provider", "hermes-compat"),
                      default=None,
                      help="runtime host lane")
    call.add_argument("--ops-token", dest="ops_tokens", action="append",
                      default=[],
                      help="Operation token from the pretool ring "
                           "(repeatable)")
    call.add_argument("--reserve", action="store_true", help="reserve prefetch delivery for a later ACK")
    call.add_argument("--reservation", default="", help="reservation ID for prefetch_ack")
    call.add_argument("--deadline-ms", type=int, help="remaining MCP request time in milliseconds")
    args = parser.parse_args()

    token = _resolve_token(args)
    if not token:
        print("mcp_client: no token (set ZMEM_MCP_TOKEN or --token-file)",
              file=sys.stderr)
        return 2

    if args.action == "call":
        if args.tool == "prefetch":
            if not args.namespace or not args.session_id \
                    or not args.moment or not args.lane:
                print("mcp_client.py: error: prefetch requires --namespace, "
                      "--session-id, --moment, and --lane", file=sys.stderr)
                return 2
        arguments: dict = {}
        if args.tool == "prefetch":
            arguments = {
                "query": args.query,
                "namespace": args.namespace,
                "session_id": args.session_id,
                "moment": args.moment,
                "lane": args.lane,
                "ops_tokens": list(args.ops_tokens),
            }
            if args.reserve:
                arguments["reserve"] = True
        elif args.tool == "prefetch_ack":
            if not args.reservation:
                parser.error("prefetch_ack requires --reservation")
            arguments["reservation"] = args.reservation
        else:
            if args.namespace:
                arguments["namespace"] = args.namespace
            if args.tool == "session_start":
                if args.lane:
                    arguments["lane"] = args.lane
                if args.session_id:
                    arguments["session_id"] = args.session_id
        if args.deadline_ms is not None:
            arguments["deadline_ms"] = args.deadline_ms
        try:
            envelope = asyncio.run(_call(args.url, token, args.tool,
                                         arguments))
        except ImportError as exc:
            print(f"mcp_client: the 'mcp' package is required for remote "
                  f"prefetch ({exc}); install hermes-plugin/server/"
                  "requirements.txt on this box", file=sys.stderr)
            return 3
        except Exception as exc:
            print(f"mcp_client: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        except BaseException as exc:  # noqa: BLE001 — see PRR-010 disposition
            # anyio cancellation surfaces a BaseExceptionGroup (a
            # BaseException subclass) that the generic handler above cannot
            # catch. This is still a subprocess whose only job is to die
            # cleanly — map it to the same rc-1 fail-open signal instead of
            # a raw traceback.
            print(f"mcp_client: {type(exc).__name__} during MCP call; "
                  "treating as failure", file=sys.stderr)
            return 1
        if args.tool == "prefetch" and (
                not isinstance(envelope, dict)
                or any(k not in envelope for k in _SELECTOR_ENVELOPE_KEYS)):
            print("mcp_client: invalid prefetch envelope", file=sys.stderr)
            return 1
        sys.stdout.write(json.dumps(envelope, ensure_ascii=False,
                                    separators=(",", ":")) + "\n")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
