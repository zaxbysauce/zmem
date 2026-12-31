"""Shared fleet transport — lifted from hermes-plugin/transport.py (issue #287).

One module, three responsibilities, shared by every harness adapter (the
Hermes plugin re-exports it from ``hermes-plugin/transport.py``; the T-08
broker imports it as ``fleet.transport``):

- Mode selection: :func:`resolve_transport_mode` decides, from configuration
  only, whether a provider runs a local ``store.py`` subprocess or an
  MCP-over-HTTP transport.  Precedence: ``ZMEM_HERMES_MODE`` explicit >
  ``ZMEM_MCP_URL`` > ``ZMEM_REMOTE_URL`` (issue #287 adds the third selector;
  ``ZMEM_MCP_URL`` stays the historical alias so existing Hermes configs are
  unchanged) > resolvable local store.  It never opens a socket and never
  spawns a process.
- Deadline: :class:`DeadlineExecutor` runs every transport operation in a
  daemon worker under ``ZMEM_HERMES_DEADLINE_S`` (default 6.0; always below
  the Hermes manager's 8.0 s join). A DeepSeek prefetch following a
  successful queue flush can use a separate read window under the same
  per-phase ceiling and the DeepSeek launcher's outer watchdog.
- Transports: :class:`LocalSubprocess` and :class:`McpHttp` return the
  COMPLETE parsed #158/#159 selector envelope.  Failure classes split into
  two observably distinct reasons (issue #287 AC4): an unreachable hub or a
  deadline hit returns ``reason="hub-unreachable"``; an honestly empty but
  healthy pool keeps ``reason="empty-pool"``.  Both fail open with zero
  numeric fields so a caller merely extracts ``rendered``.

The transport never imports ``storelib``, opens SQLite, or reads/writes the
delivery ledger; the store subprocess (local or hub-side) owns all of those.

Protocol (T-06/T-07): every hub call carries ``client_protocol`` (the client
major) and ``deadline_ms`` (the remaining budget); the hub gates both per
call.  ``hello`` is available for doctor/T-12 negotiation but is NEVER a
pre-flight gate inside the broker hot path.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import math
import os
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from enum import Enum
import logging
from pathlib import Path
from typing import Any, Optional, TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)

# fleet/ sits at <repo>/skills/memory/scripts/fleet/transport.py — the repo
# root is four levels up (fleet -> scripts -> memory -> skills -> repo).
_REPO_ROOT = Path(__file__).resolve().parents[4]
_STORE_PY_REL = Path("skills") / "memory" / "scripts" / "store.py"
_DEADLINE_ENV = "ZMEM_HERMES_DEADLINE_S"
_DEADLINE_DEFAULT_S = 6.0
_DEADLINE_MAX_S = 8.0
_POST_CANCEL_GRACE_S = 1.0
_INVALID_DEADLINE_WARNING = (
    "transport: invalid ZMEM_HERMES_DEADLINE_S; using 6.0\n")
_INVALID_TOKEN_FILE_WARNING = "transport: invalid token file\n"

# issue #287 AC4: the distinct unreachable reason.  It is a BROKER-side /
# transport-side reason only — the hub can never be unreachable to itself,
# and it is deliberately NOT added to the store's closed inject-silent
# reason vocabulary (schema_meta mirrors); it surfaces in broker-log lines,
# the broker envelope and doctor, never in hub envelopes.
REASON_HUB_UNREACHABLE = "hub-unreachable"
REASON_EMPTY_POOL = "empty-pool"
# Issue #700: the hub rejected the credentials (HTTP 401 or 403). Also a
# client-side reason only, outside the closed vocabulary.
REASON_AUTHORIZATION_DENIED = "authorization_denied"
# Issue #699: the hub answered a report with a refusal.
REASON_HUB_REFUSED = "hub-refused"
# Not hub-unreachable: our own limit ended the call and the hub may be up.
# Only McpHttp.snapshot returns it; it is never an envelope reason.
REASON_TIME_LIMIT = "time-limit"
# A client requested bounded prefetch overrides and the hub rejected the
# versioned optional fields.  This is deliberately distinct from an empty
# healthy pool: callers can ask operators to update the hub instead of
# silently treating a limit/budget override as the default contract.
REASON_HUB_BOUNDS_UNSUPPORTED = "hub-bounds-unsupported"

# The closed #158/#159 envelope contract (mirrors storelib/inject.py:45-52):
# 14 required keys, three optional pass-through keys.  The transports return
# exactly this dict on success and the same shape zeroed on every failure.
_ENVELOPE_REQUIRED_KEYS = (
    "results", "count", "omitted", "reason", "excluded", "candidate_ids",
    "tokens_used", "tokens_budget", "budget_dropped", "budget_admission",
    "budget_truncated", "budget_dropped_protected", "arms", "rendered",
)

# T-06 client protocol major (the broker speaks protocol 1; the hub's
# supported_protocol_majors gates it per call).
CLIENT_PROTOCOL_MAJOR = 1


class TransportMode(str, Enum):
    """How a provider reaches the store: local subprocess or MCP."""

    local = "local"
    mcp = "mcp"


def _resolve_zmem_home() -> Optional[Path]:
    """Locate the zmem checkout; mirrors ``hermes-plugin/__init__.py``.

    ``ZMEM_HOME`` expanded and, when it names an existing directory,
    authoritative — a directory that lacks ``skills/memory/scripts/store.py``
    yields no local store with NO in-tree fallback (a remote-only box must
    not accidentally resolve the plugin's own checkout).  A ``ZMEM_HOME``
    that does not name a directory falls through to the in-tree checkout
    that ships this module, exactly like the provider's own resolver.
    """
    raw = os.environ.get("ZMEM_HOME", "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_dir():
            return candidate
    root = _REPO_ROOT
    if (root / _STORE_PY_REL).is_file():
        return root
    return None


def _resolve_store_py() -> Optional[Path]:
    """Absolute ``store.py`` path, or ``None`` when no local store resolves."""
    home = _resolve_zmem_home()
    if home is None:
        return None
    candidate = home / _STORE_PY_REL
    return candidate if candidate.is_file() else None


def resolve_transport_mode(
    env: Mapping[str, str] | None = None,
) -> tuple[Optional[TransportMode], str]:
    """Select the transport from configuration only.

    Precedence: an explicit ``ZMEM_HERMES_MODE`` wins (``local`` requires a
    resolvable local store and never falls back to MCP; ``mcp`` is taken at
    face value; anything else is invalid).  Without an explicit mode a
    nonempty ``ZMEM_MCP_URL`` selects MCP; then a nonempty
    ``ZMEM_REMOTE_URL`` (issue #287) selects MCP; otherwise a resolvable
    local ``store.py`` selects local; otherwise nothing is available.

    Returns ``(mode_or_None, reason)`` where the failure reasons are exactly
    ``mode=<value> invalid``, ``mode=none unavailable``, and
    ``mode=local unavailable: local store missing``.
    """
    source = os.environ if env is None else env
    explicit = (source.get("ZMEM_HERMES_MODE", "") or "").strip()
    if explicit:
        if explicit == TransportMode.local.value:
            if _resolve_store_py() is not None:
                return TransportMode.local, "mode=local"
            return None, "mode=local unavailable: local store missing"
        if explicit == TransportMode.mcp.value:
            return TransportMode.mcp, "mode=mcp"
        return None, "mode={} invalid".format(explicit)
    if (source.get("ZMEM_MCP_URL", "") or "").strip():
        return TransportMode.mcp, "mode=mcp (url)"
    if (source.get("ZMEM_REMOTE_URL", "") or "").strip():
        return TransportMode.mcp, "mode=mcp (remote-url)"
    if _resolve_store_py() is not None:
        return TransportMode.local, "mode=local (auto)"
    return None, "mode=none unavailable"


def resolve_deadline_s(env: Mapping[str, str] | None = None) -> float:
    """Resolve ``ZMEM_HERMES_DEADLINE_S`` with the 6.0 default.

    Unset/empty → 6.0 silently.  Nonnumeric, nonfinite, zero, negative, and
    ``>= 8.0`` values all resolve to 6.0 and emit exactly one stderr warning
    line per resolution.
    """
    source = os.environ if env is None else env
    raw = (source.get(_DEADLINE_ENV, "") or "").strip()
    if not raw:
        return _DEADLINE_DEFAULT_S
    try:
        value = float(raw)
    except ValueError:
        value = None
    if (value is None or not math.isfinite(value) or value <= 0.0
            or value >= _DEADLINE_MAX_S):
        sys.stderr.write(_INVALID_DEADLINE_WARNING)
        return _DEADLINE_DEFAULT_S
    return value


def _empty_envelope(reason: str = REASON_EMPTY_POOL) -> dict[str, Any]:
    """The full envelope shape returned on every transport failure class.

    ``reason`` distinguishes an honestly empty pool (the hub answered) from
    an unreachable hub / deadline hit (issue #287 AC4); the default keeps
    the historical ``empty-pool`` bytes for every existing caller.
    """
    return {
        "results": [],
        "count": 0,
        "omitted": 0,
        "reason": reason,
        "excluded": [],
        "candidate_ids": [],
        "tokens_used": 0,
        "tokens_budget": 0,
        "budget_dropped": 0,
        "budget_admission": 0,
        "budget_truncated": 0,
        "budget_dropped_protected": 0,
        "arms": {},
        "rendered": "",
    }


def _unreachable_envelope() -> dict[str, Any]:
    """The fail-open envelope for connect failures and deadline hits."""
    return _empty_envelope(REASON_HUB_UNREACHABLE)


def _coerce_envelope(payload: Any) -> dict[str, Any]:
    """Return ``payload`` only when it is a complete envelope with text
    ``rendered``; otherwise the empty envelope."""
    if isinstance(payload, dict) and all(
            key in payload for key in _ENVELOPE_REQUIRED_KEYS):
        if isinstance(payload.get("rendered"), str):
            return payload
    return _empty_envelope()


def _query_args(query: str) -> list[str]:
    """One ``--query`` pair; a leading-dash value rides the ``=`` form."""
    return ["--query=" + query] if query.startswith("-") else ["--query", query]


# Issue #389 (AC8): strict ISO-8601 gate for a prompt-supplied timestamp at
# the transport boundary.  The parse mirrors the store CLI's argparse
# ``_iso8601`` type exactly — including its conditional ``astimezone(utc)``
# conversion (tz-aware values only) — so any value admitted here is
# guaranteed to convert there: a forwarded timestamp can never crash
# (exit 1) or exit-2 the store child.  (PR #458 review CS-1: offset
# boundary instants like 0001-01-01T00:00:00+05:00 parse but their
# astimezone raises OverflowError, so the conversion runs here under the
# same try; naive values never call into the platform's local-time
# functions, which on Windows raise OSError outside ~1970-3001 —
# closeout-critic round 1.)  An absent, non-string, or unconvertible value
# is dropped (never an error); the store keeps its ZMEM_TEST_NOW/now clock
# seam.  This body is the canonical fleet copy (the broker shares it); the
# hook body, the hermes plugin, and the MCP server carry verbatim duplicates
# (one rule, four trees — each must stay standalone-importable).
_PROMPT_TS_MAX = 64


def _valid_prompt_timestamp(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > _PROMPT_TS_MAX:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return value


class _LocalOperation:
    """A cancellable ``store.py`` subprocess run (the deadline kill hook)."""

    def __init__(self, cmd: list[str], env: Optional[dict[str, str]] = None):
        self._cmd = cmd
        self._env = env
        self._proc: Optional[subprocess.Popen] = None
        # PR #458 review CS-3: retained so the caller can sniff a mixed-
        # version argparse rejection (exit 2 names the flag on stderr)
        # even though the run contract returns stdout only.
        self.stderr_text: str = ""

    def __call__(self) -> str:
        self._proc = subprocess.Popen(
            self._cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=self._env)
        out, err = self._proc.communicate()
        self.stderr_text = err or ""
        return out or ""

    def cancel(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()


class DeadlineExecutor:
    """Run one operation under a wall-clock deadline in a daemon worker.

    On timeout the operation's ``cancel()`` hook (when present) is invoked.
    Legacy operations get a short grace join. An MCP operation carrying a
    caller's remaining budget requests cancellation and returns immediately.
    """

    def run(self, fn: Callable[[], T], deadline_s: float) -> Optional[T]:
        outcome: dict[str, Any] = {}

        def _work() -> None:
            try:
                outcome["value"] = fn()
            except BaseException as exc:  # noqa: BLE001 - recorded, re-raised below
                outcome["error"] = exc

        worker = threading.Thread(target=_work, daemon=True, name="zmem-transport")
        worker.start()
        worker.join(deadline_s)
        if worker.is_alive():
            remaining_response_s = getattr(fn, "remaining_response_s", None)
            if remaining_response_s is not None and (remaining := remaining_response_s()) > 0:
                worker.join(remaining)
        if worker.is_alive():
            cancel = getattr(fn, "cancel", None)
            if cancel is not None:
                try:
                    cancel()
                except Exception:  # noqa: BLE001 - best-effort kill
                    pass
            worker.join(getattr(fn, "cancel_grace_s", _POST_CANCEL_GRACE_S))
            return None
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")


def _load_mcp_call() -> Callable[..., Awaitable[dict[str, Any]]]:
    """Load ``hermes-plugin/server/mcp_client.py`` (stdlib-only) and return
    its ``_call``.  Resolved from the shared repo root, not the sibling
    directory the pre-lift module used."""
    path = _REPO_ROOT / "hermes-plugin" / "server" / "mcp_client.py"
    spec = importlib.util.spec_from_file_location("zmem_mcp_client_transport", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["zmem_mcp_client_transport"] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module._call


class _TokenFileInvalid(Exception):
    """Raised when ``ZMEM_MCP_TOKEN_FILE`` is malformed JSON — the warning is
    emitted at the raise site and the operation fails into the empty
    envelope rather than proceeding with no credentials."""


def _resolve_token(explicit: Optional[str], env: Mapping[str, str]) -> str:
    """Token precedence: constructor token > token file > ``ZMEM_MCP_TOKEN``.

    A token file may be a bare token body or a JSON document with a nonempty
    string ``token`` field.  A malformed JSON file emits the
    ``transport: invalid token file`` warning and raises
    ``_TokenFileInvalid`` so the caller returns the empty envelope.
    """
    if explicit:
        return explicit
    token_file = (env.get("ZMEM_MCP_TOKEN_FILE", "") or "").strip()
    if token_file:
        try:
            body = Path(token_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            body = ""
        stripped = body.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                sys.stderr.write(_INVALID_TOKEN_FILE_WARNING)
                raise _TokenFileInvalid(token_file)
            token = parsed.get("token") if isinstance(parsed, dict) else None
            if isinstance(token, str) and token.strip():
                return token.strip()
            return ""
        if stripped:
            return stripped
    return (env.get("ZMEM_MCP_TOKEN", "") or "").strip()


def _remaining_deadline_ms(deadline_s: float, started: float) -> int:
    """Remaining budget in whole milliseconds, floored at 1 (a zero budget
    reads as a legacy call hub-side; the caller has already decided to go)."""
    remaining_ms = int((deadline_s - (time.monotonic() - started)) * 1000.0)
    return remaining_ms if remaining_ms > 0 else 1


class _McpToolOperation:
    """One MCP tool call: token resolution, the HTTP call, and the
    coroutine's private loop, with a deadline-driven ``cancel`` hook.
    Generalizes the pre-lift ``_McpPrefetchOperation`` to any tool."""

    def __init__(self, *, url: str, explicit_token: str | None,
                 call_fn: Callable[
                     [str, str, str, dict[str, Any]],
                     Awaitable[dict[str, Any]]] | None,
                 tool: str, arguments: dict[str, Any], cancel_grace_s: float = _POST_CANCEL_GRACE_S,
                 apply_deadlines: tuple[float, float] | None = None):
        self._url = url
        self.cancel_grace_s = cancel_grace_s
        self._explicit_token = explicit_token
        self._call_fn = call_fn
        self._tool = tool
        self._arguments = arguments
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._task: Optional[asyncio.Task] = None
        self._cancelled = threading.Event()
        self._apply_deadlines = apply_deadlines
        self._dispatch_lock = threading.Lock()
        self._dispatch_window_closed = False
        self._dispatched = False

    def _deadline_at_dispatch(self, first_cutoff: float, response_cutoff: float) -> int:
        with self._dispatch_lock:
            now = time.monotonic()
            if self._dispatch_window_closed or now >= first_cutoff or self._cancelled.is_set():
                raise TimeoutError("MCP apply dispatch deadline exceeded")
            remaining_ms = int((response_cutoff - now) * 1000)
            if remaining_ms < 1:
                raise TimeoutError("MCP apply response deadline exceeded")
            self._dispatched = True
            return remaining_ms

    def remaining_response_s(self) -> float:
        if self._apply_deadlines is None:
            return 0.0
        with self._dispatch_lock:
            self._dispatch_window_closed = True
            if not self._dispatched:
                return 0.0
            return max(0.0, self._apply_deadlines[1] - time.monotonic())

    def __call__(self) -> dict[str, Any]:
        token = _resolve_token(self._explicit_token, os.environ)
        call = self._call_fn
        if call is None:
            call = _load_mcp_call()
        if self._cancelled.is_set():
            raise asyncio.CancelledError

        async def invoke():
            # Cancellation can arrive after task creation but before its
            # first step, ahead of the queued task.cancel callback.
            if self._cancelled.is_set():
                raise asyncio.CancelledError
            if self._apply_deadlines is not None:
                first_cutoff, response_cutoff = self._apply_deadlines
                return await call(self._url, token, self._tool, self._arguments,
                                  deadline_at_dispatch=lambda: self._deadline_at_dispatch(
                                      first_cutoff, response_cutoff))
            return await call(self._url, token, self._tool, self._arguments)

        self._loop = asyncio.new_event_loop()
        try:
            self._task = self._loop.create_task(invoke())
            return self._loop.run_until_complete(self._task)
        finally:
            self._loop.close()
            self._loop = None

    def cancel(self) -> None:
        with self._dispatch_lock:
            self._cancelled.set()
        task, loop = self._task, self._loop
        if task is not None and not task.done() and loop is not None:
            loop.call_soon_threadsafe(task.cancel)


def _is_unreachable_exception(exc: BaseException, _depth: int = 0) -> bool:
    """Classify a transport exception as hub-unreachable (AC4).

    Only connection/timeout classes mean the hub could not be reached:
    builtin ``ConnectionError``/timeouts, and connect/timeout/transport
    errors raised by the HTTP stack (``httpx.*``/``anyio.*``/``mcp.*`` by
    module + name). The async HTTP stack may surface the raw connect error
    WRAPPED — an anyio task-group ``ExceptionGroup`` or a bare ``Group`` —
    so the walk recurses into group sub-exceptions and the ``__cause__``/
    ``__context__`` chain before deciding (a plain group name classifies as
    NOT unreachable, which on POSIX made a refused connect collapse back
    into ``empty-pool`` — caught by frozen C4 on ubuntu CI).  A local
    misconfiguration — a malformed token file (``_TokenFileInvalid``), a
    missing ``mcp`` package, a missing client module — keeps the historical
    ``empty-pool`` fail-open reason (the hub was never attempted), which the
    transport tests pin.
    """
    if _depth > 8:
        return False
    if isinstance(exc, _TokenFileInvalid):
        return False
    if isinstance(exc, (ConnectionError, asyncio.TimeoutError, TimeoutError)):
        return True
    module = type(exc).__module__ or ""
    name = type(exc).__name__
    if module.split(".", 1)[0] in ("httpx", "anyio", "mcp", "http.client"):
        if ("Connect" in name or "Timeout" in name
                or "Transport" in name or name in ("ReadError", "WriteError")):
            return True
    # Wrapped failures: recurse into exception-group sub-exceptions...
    if hasattr(exc, "exceptions"):
        for sub in exc.exceptions:  # type: ignore[attr-defined]
            if _is_unreachable_exception(sub, _depth + 1):
                return True
    # ...and the cause/context chain.
    for linked in (exc.__cause__, exc.__context__):
        if linked is not None and linked is not exc:
            if _is_unreachable_exception(linked, _depth + 1):
                return True
    return False


def _failure_reason(exc: BaseException) -> str:
    """Classify a tool-call failure honestly: rejected credentials are
    authorization_denied; a connect-level failure is hub-unreachable; a
    LOCAL misconfiguration (missing mcp package, malformed token file)
    keeps the historical empty-pool reason instead of flagging a hub
    outage."""
    if isinstance(exc, HubAuthorizationError):
        return REASON_AUTHORIZATION_DENIED
    return (REASON_HUB_UNREACHABLE if _is_unreachable_exception(exc)
            else REASON_EMPTY_POOL)


class HubAuthorizationError(Exception):
    """The hub answered HTTP 401 or 403.

    Raised in place of the SDK exception, which can carry the request headers.
    The message is fixed, so a log line cannot print the token.
    """

    safe_code = REASON_AUTHORIZATION_DENIED

    def __init__(self) -> None:
        super().__init__("the hub rejected the client credentials")


# The SAFE machine codes a hub-side refusal of a KNOWLEDGE call can carry:
# the server's whole-call denial codes (mirroring mcp_client's
# TOOL_REFUSAL_CODES) plus ``authorization_denied``, synthesized here for
# HTTP 401/403 found in the exception chain.  Stable enum values —
# classified exactly, never by substring.
KNOWLEDGE_REFUSAL_CODES = ("namespace_not_allowed", "authorization_denied",
                           "capability_denied", "principal_mismatch")


def _knowledge_refusal_code(exc: BaseException, _depth: int = 0) \
        -> str | None:
    """The safe refusal code for a failed hub call, or None.

    Core calls use only its ``authorization_denied`` answer (``_run_tool``);
    knowledge calls use every code. Reads only the
    whitelisted ``safe_code`` attribute minted by mcp_client's
    ToolRefusalError — never arbitrary tool error text — and walks the
    cause/context/ExceptionGroup chain for an HTTP 401/403 status error
    (the async stack surfaces those wrapped)."""
    if _depth > 8:
        return None
    code = str(getattr(exc, "safe_code", "") or "")
    if code in KNOWLEDGE_REFUSAL_CODES:
        return code
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "authorization_denied"
    if hasattr(exc, "exceptions"):
        for sub in exc.exceptions:  # type: ignore[attr-defined]
            found = _knowledge_refusal_code(sub, _depth + 1)
            if found is not None:
                return found
    for linked in (exc.__cause__, exc.__context__):
        if linked is not None and linked is not exc:
            found = _knowledge_refusal_code(linked, _depth + 1)
            if found is not None:
                return found
    return None


class _DeadlineExceeded(TimeoutError):
    """Our own time limit ended the call; the hub may be reachable."""


class McpHttp:
    """The zmem MCP tools over HTTP; no network before the operation.

    Every method fails open: connect errors and deadline hits return the
    ``hub-unreachable`` envelope (or ``{"ok": False, "reason": ...}`` for
    the non-envelope tools); a healthy-but-empty pool keeps the hub's own
    ``empty-pool`` reason.  Every call carries ``client_protocol`` and
    ``deadline_ms`` (T-06/T-07).
    """

    def __init__(self, *, url: str, executor: DeadlineExecutor,
                 token: str | None = None,
                 call_fn: Callable[
                     [str, str, str, dict[str, Any]],
                     Awaitable[dict[str, Any]]] | None = None,
                 deadline_s: float = 6.0,
                 reconnect_cutoffs: tuple[float, float] | None = None) -> None:
        self._url = url
        self._executor = executor
        self._token = token
        self._call_fn = call_fn
        self._deadline_s = deadline_s
        self._reconnect_cutoffs = reconnect_cutoffs

    def _run_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
        """One tool call under the deadline; raises on failure (callers
        classify), returns the parsed payload otherwise. A caller-supplied
        ``deadline_ms`` also bounds the client wait, including connection and
        protocol setup. Legacy calls keep the constructor budget and grace."""
        started = time.monotonic()
        arguments = dict(arguments)
        arguments.setdefault("client_protocol", CLIENT_PROTOCOL_MAJOR)
        supplied = arguments.get("deadline_ms")
        deadline = self._deadline_s
        cancel_grace = _POST_CANCEL_GRACE_S
        if type(supplied) is int and supplied >= 0:
            if supplied == 0:
                raise TimeoutError("MCP request deadline exceeded")
            deadline = min(supplied, deadline * 1000) / 1000
            cancel_grace = 0.0
        if supplied is None:
            arguments["deadline_ms"] = _remaining_deadline_ms(
                self._deadline_s, started)
        apply_deadlines = None
        if (tool == "apply_ops" and self._reconnect_cutoffs is not None
                and self._call_fn is None):
            first_cutoff, response_cutoff = self._reconnect_cutoffs
            first_cutoff = min(started + deadline, first_cutoff)
            if first_cutoff <= started:
                raise TimeoutError("MCP apply dispatch deadline exceeded")
            deadline = first_cutoff - started
            response_cutoff = min(started + self._deadline_s, response_cutoff)
            if response_cutoff > first_cutoff:
                apply_deadlines = (first_cutoff, response_cutoff)
        operation = _McpToolOperation(
            url=self._url, explicit_token=self._token, call_fn=self._call_fn,
            tool=tool, arguments=arguments, cancel_grace_s=cancel_grace,
            apply_deadlines=apply_deadlines)
        denied = False
        try:
            result = self._executor.run(operation, deadline)
        except (Exception, asyncio.CancelledError) as exc:
            # A rejected request can also close the stream, so this check
            # comes before any hub-unreachable check.
            denied = (_knowledge_refusal_code(exc)
                      == REASON_AUTHORIZATION_DENIED)
            if not denied:
                raise
        if denied:
            # Outside the handler: the SDK exception must not become the
            # context of this one.
            raise HubAuthorizationError()
        if result is None:
            raise _DeadlineExceeded("MCP request deadline exceeded")
        return result

    def _envelope_call(self, tool: str, arguments: dict[str, Any], *,
                       custom_bounds: bool = False) -> dict[str, Any]:
        """Envelope-tool call with the failure reasons kept apart."""
        try:
            payload = self._run_tool(tool, arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: %s failed open: %s", tool, exc)
            if _is_unreachable_exception(exc):
                return _unreachable_envelope()
            if custom_bounds and getattr(exc, "prefetch_bounds_unsupported", False):
                return _empty_envelope(REASON_HUB_BOUNDS_UNSUPPORTED)
            return _empty_envelope(_failure_reason(exc))
        if payload is None or not isinstance(payload, dict):
            logger.debug("zmem transport: %s returned no envelope", tool)
            return _unreachable_envelope()
        return _coerce_envelope(payload)

    def prefetch(self, query: str, *, namespace: str, session_id: str,
                 moment: str, ops_tokens: list[str],
                 lane: str = "hermes-provider",
                 client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                 deadline_ms: int | None = None,
                 reserve: bool = False,
                 consume_tasktext: bool = False,
                 prompt_timestamp: str | None = None,
                 limit: int | None = None,
                 global_limit: int | None = None,
                 budget_tokens: int | None = None) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "query": query,
            "namespace": namespace,
            "session_id": session_id,
            "moment": moment,
            "lane": lane,
            "ops_tokens": list(ops_tokens),
            "client_protocol": client_protocol,
            "deadline_ms": deadline_ms,
            "reserve": reserve,
        }
        # Issue #339: the SubagentStart consume grant rides the prefetch
        # arguments ONLY when the caller (the broker's SubagentStart lane)
        # sets it; the hub tool appends --consume-tasktext to the store argv
        # only then, so an ungranted remote prefetch never drains a parked
        # delegation.
        if consume_tasktext:
            arguments["consume_tasktext"] = True
        # Issue #389 (AC8): the prompt's own clock rides the hub request
        # ONLY when a strict-ISO value is present (validated here; the hub
        # tool validates again at its own store argv boundary).
        prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
        if prompt_ts:
            arguments["prompt_timestamp"] = prompt_ts
        # Bounds are OPTIONAL protocol additions.  Existing harnesses omit
        # them byte-for-byte; OpenCode supplies them only for a non-default
        # caller override.  Old hubs reject the unknown fields, which becomes
        # the visible ``hub-bounds-unsupported`` envelope below rather than a
        # default-bound result that falsely claims the override was honored.
        custom_bounds = False
        if limit is not None:
            arguments["limit"] = limit
            custom_bounds = True
        if global_limit is not None:
            arguments["global_limit"] = global_limit
            custom_bounds = True
        if budget_tokens is not None:
            arguments["budget_tokens"] = budget_tokens
            custom_bounds = True
        if custom_bounds:
            return self._envelope_call("prefetch", arguments, custom_bounds=True)
        return self._envelope_call("prefetch", arguments)

    def session_start(self, namespace: str, session_id: str,
                      lane: str = "hermes-provider",
                      limit: int | None = None,
                      client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                      deadline_ms: int | None = None) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "namespace": namespace,
            "session_id": session_id,
            "lane": lane,
            "client_protocol": client_protocol,
            "deadline_ms": deadline_ms,
        }
        if limit is not None:
            # Issue #289: forward the caller's row cap (the provider's
            # session-start pull clamps 1..50; without this the hub would
            # silently serve its own default).
            arguments["limit"] = limit
        return self._envelope_call("session_start", arguments)

    def hello(self, client_protocol: int = CLIENT_PROTOCOL_MAJOR,
              deadline_ms: int | None = None) -> dict[str, Any]:
        """T-06 handshake (protocol majors, schema, profiles, capabilities).

        Never used as a pre-flight gate in the broker hot path — a failed
        hello must not block the moment's own call.
        """
        try:
            payload = self._run_tool("hello", {
                "client_protocol": client_protocol,
                "deadline_ms": deadline_ms,
            })
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: hello failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        if not isinstance(payload, dict):
            return {"ok": False, "reason": REASON_EMPTY_POOL}
        return payload

    def snapshot(self, client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                 deadline_ms: int | None = None) -> dict[str, Any]:
        """T-11 (#290): pull the hub's scoped snapshot payload (rows +
        revocations + advisory revision), NOT an injection envelope.

        Best-effort like hello: a failure returns ``{"ok": False}`` and
        the caller (fleet.snapshot._refresh) keeps any existing snapshot.
        """
        try:
            payload = self._run_tool("snapshot", {
                "client_protocol": client_protocol,
                "deadline_ms": deadline_ms,
            })
        except _DeadlineExceeded:
            return {"ok": False, "reason": REASON_TIME_LIMIT}
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: snapshot failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        if not isinstance(payload, dict):
            return {"ok": False, "reason": REASON_EMPTY_POOL}
        return payload

    def prefetch_ack(self, reservation: str,
                     client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                     deadline_ms: int | None = None) -> dict[str, Any]:
        """T-05 delivery ack; fire-and-forget callers ignore the result."""
        try:
            payload = self._run_tool("prefetch_ack", {
                "reservation": reservation,
                "client_protocol": client_protocol,
                "deadline_ms": deadline_ms,
            })
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: prefetch_ack failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": REASON_EMPTY_POOL}

    def session_end(self, namespace: str, session_id: str,
                    client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                    deadline_ms: int | None = None) -> dict[str, Any]:
        try:
            result = self._run_tool("session_end", {
                "namespace": namespace, "session_id": session_id,
                "client_protocol": client_protocol, "deadline_ms": deadline_ms,
            })
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - best-effort closeout
            return {"ok": False, "reason": _failure_reason(exc)}
        return result if isinstance(result, dict) else {"ok": False, "reason": REASON_EMPTY_POOL}

    def stop_evidence(self, namespace: str, session_id: str | None = None,
                      agent_id: str | None = None, count: int = 0,
                      details: list | None = None,
                      client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                      deadline_ms: int | None = None) -> dict[str, Any]:
        """Issue #287 AC2/AC3: send bounded, redacted, path-free Stop /
        SubagentStop failure evidence to the hub's ``stop_evidence`` tool.

        The first argument is deliberately POSITIONAL in the broker call
        (``http.stop_evidence(namespace, session_id=..., ...)``).
        """
        arguments: dict[str, Any] = {
            "namespace": namespace,
            "session_id": session_id or "",
            "count": count,
            "details": list(details or []),
            "client_protocol": client_protocol,
            "deadline_ms": deadline_ms,
        }
        if agent_id:
            arguments["agent_id"] = agent_id
        try:
            payload = self._run_tool("stop_evidence", arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: stop_evidence failed open: %s", exc)
            if getattr(exc, "hub_answered", False):
                return {"ok": False, "reason": REASON_HUB_REFUSED}
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": REASON_EMPTY_POOL}

    def apply_ops(self, ops: list, principal: str = "",
                  client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                  deadline_ms: int | None = None) -> dict[str, Any]:
        """Issue #288: send a typed-op batch to the hub's ``apply_ops``."""
        arguments: dict[str, Any] = {
            "ops": list(ops),
            "principal": principal,
            "client_protocol": client_protocol,
            "deadline_ms": deadline_ms,
        }
        try:
            payload = self._run_tool("apply_ops", arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            logger.debug("zmem transport: apply_ops failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": REASON_HUB_UNREACHABLE}

    def apply_knowledge_ops(
            self, ops: list, principal: str = "",
            client_protocol: int = CLIENT_PROTOCOL_MAJOR,
            deadline_ms: int | None = None) -> dict[str, Any]:
        """PR1 (knowledge companion): apply ``knowledge_link`` ops ONLY.

        A deliberately SEPARATE method from :meth:`apply_ops` so the
        knowledge delivery lane (knowledge/delivery.py) can never leak a
        knowledge op into — or be mistaken for — the core operation queue.
        The caller MUST have verified the hub's ``hello`` capabilities
        advertise ``knowledge_link_v1`` first; this method performs no
        fallback of any kind (an old hub gets the structured refusal, the
        entries stay queued). Every op in ``ops`` must be a
        ``knowledge_link`` envelope; anything else is refused client-side
        (a mixed core/knowledge batch is exactly the poisoning this split
        exists to prevent). Fails closed: connect errors and deadline hits
        return ``{"ok": False, "reason": ...}`` envelopes, never raise.
        """
        for op in ops:
            if not isinstance(op, dict) or op.get("op") != "knowledge_link":
                return {
                    "ok": False,
                    "reason": "knowledge-batch-refused",
                    "detail": "apply_knowledge_ops carries only "
                              "knowledge_link ops (never a mixed core "
                              "batch)",
                }
        arguments: dict[str, Any] = {
            "ops": list(ops),
            "principal": principal,
            "client_protocol": client_protocol,
            "deadline_ms": deadline_ms,
        }
        try:
            payload = self._run_tool("apply_ops", arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            refusal = _knowledge_refusal_code(exc)
            if refusal is not None:
                # The hub DENIED the call (scoped token / authorization):
                # a stable nonretryable reason, never collapsed into
                # empty-pool (which would requeue the denial forever).
                logger.debug(
                    "zmem transport: apply_knowledge_ops refused: %s",
                    refusal)
                return {"ok": False, "reason": refusal}
            logger.debug(
                "zmem transport: apply_knowledge_ops failed closed: %s",
                exc)
            if _is_unreachable_exception(exc):
                return {"ok": False, "reason": REASON_HUB_UNREACHABLE}
            return {"ok": False, "reason": REASON_EMPTY_POOL}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": REASON_HUB_UNREACHABLE}

    def knowledge_pointer(
            self, target: str, key: str, *, namespace: str | None = None,
            deadline_ms: int | None = None) -> dict[str, Any]:
        """PR1 (knowledge companion): read ONE authoritative knowledge
        pointer row from the hub's ``knowledge_pointer`` tool.

        This is the remote capture path's predecessor lookup — the way a
        SECOND host stakes the pointer the hub actually holds instead of
        its own local sidecar.  Read-only and metadata-only (row id,
        version, logical id, locator, digest, summary — never a token,
        never a note body).  The caller MUST have verified the hub's
        ``hello`` capabilities advertise ``knowledge_link_v1`` first; this
        wrapper performs no fallback of any kind (no core queue, no raw-DB
        route) and fails open with ``{"ok": False, "reason": ...}`` like
        every read wrapper — EXCEPT a hub-side refusal (scoped-token
        namespace denial, HTTP 401/403), which returns its stable code
        (``namespace_not_allowed``/``authorization_denied``) so the caller
        can refuse to fall back past the hub's access decision.  The
        pointer CAS at apply time remains the safety net, so a merely
        failed read can only cost an honest cas_stale.
        """
        arguments: dict[str, Any] = {
            "target": target,
            "key": key,
            "deadline_ms": deadline_ms,
        }
        if namespace is not None:
            arguments["namespace"] = namespace
        try:
            payload = self._run_tool("knowledge_pointer", arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            refusal = _knowledge_refusal_code(exc)
            if refusal is not None:
                logger.debug(
                    "zmem transport: knowledge_pointer refused: %s",
                    refusal)
                return {"ok": False, "reason": refusal}
            logger.debug(
                "zmem transport: knowledge_pointer failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": "hub-response-invalid"}

    def tier0_get(self, client_protocol: int = CLIENT_PROTOCOL_MAJOR,
                  deadline_ms: int | None = None) -> dict[str, Any]:
        """Issue #287: fetch the hub-owned canonical user-level core.md
        (content + revision) for the broker's Tier-0 cache."""
        try:
            payload = self._run_tool("tier0_get", {
                "client_protocol": client_protocol,
                "deadline_ms": deadline_ms,
            })
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: tier0_get failed open: %s", exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": REASON_EMPTY_POOL}

    # ---- Issue #289 (T-10): explicit-tool routing -------------------------
    #
    # Thin wrappers over the hub's existing MCP tools plus the two new
    # read tools (list_memories / get_memory).  Every wrapper fails open
    # with {"ok": False, "reason": <r>} — the CLI gate and the Hermes
    # provider surface the reason instead of guessing.

    def _explicit_call(self, tool: str, arguments: dict[str, Any],
                       default_reason: str) -> dict[str, Any]:
        arguments.setdefault("client_protocol", CLIENT_PROTOCOL_MAJOR)
        arguments.setdefault("deadline_ms", None)
        try:
            payload = self._run_tool(tool, arguments)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
            logger.debug("zmem transport: %s failed open: %s", tool, exc)
            return {"ok": False, "reason": _failure_reason(exc)}
        return payload if isinstance(payload, dict) else {
            "ok": False, "reason": default_reason}

    def recall(self, query: str, *, namespace: str | None = None,
               limit: int | None = None,
               global_limit: int | None = None,
               deadline_ms: int | None = None,
               **page_options: Any) -> dict[str, Any]:
        args: dict[str, Any] = {"query": query, "deadline_ms": deadline_ms}
        if namespace is not None:
            args["namespace"] = namespace
        if limit is not None:
            args["limit"] = limit
        if global_limit is not None:
            args["global_limit"] = global_limit
        tool = "recall_preview" if page_options else "recall"
        return self._explicit_call(tool, {**args, **page_options}, "hub-response-invalid")

    def search(self, query: str, *, namespace: str | None = None,
               limit: int | None = None,
               prompt_timestamp: str | None = None,
               deadline_ms: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"query": query, "deadline_ms": deadline_ms}
        if namespace is not None:
            args["namespace"] = namespace
        if limit is not None:
            args["limit"] = limit
        # Issue #389 (AC8): the prompt's own clock rides the hub search
        # request only when a strict-ISO value is present (the hub's search
        # tool validates again at its store argv boundary).
        prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
        if prompt_ts is not None:
            args["prompt_timestamp"] = prompt_ts
        return self._explicit_call("search", args, "hub-response-invalid")

    def recent(self, *, namespace: str | None = None,
               limit: int | None = None,
               deadline_ms: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"deadline_ms": deadline_ms}
        if namespace is not None:
            args["namespace"] = namespace
        if limit is not None:
            args["limit"] = limit
        return self._explicit_call("recent", args, "hub-response-invalid")

    def list_memories(self, *, namespace: str | None = None,
                      limit: int | None = None, include_superseded: bool = False,
                      deadline_ms: int | None = None,
                      **page_options: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "include_superseded": include_superseded,
            "deadline_ms": deadline_ms,
        }
        if namespace is not None:
            args["namespace"] = namespace
        if limit is not None:
            args["limit"] = limit
        tool = "list_memories_preview" if page_options else "list_memories"
        return self._explicit_call(tool, {**args, **page_options}, "hub-response-invalid")

    def get_memory(self, memory_id: str,
                   deadline_ms: int | None = None) -> dict[str, Any]:
        return self._explicit_call(
            "get_memory", {"id": memory_id, "deadline_ms": deadline_ms},
            "hub-response-invalid")

    def add(self, content: str, *, type_: str = "fact",
            namespace: str | None = None, signal: str = "none",
            source_ref: str = "", tags: str = "", taint: str = "untrusted_tool",
            expiry_class: str | None = None,
            inject_until: str | None = None,
            deadline_ms: int | None = None,
            include_outcome: bool = False,
            inspect_spelling: bool = False) -> dict[str, Any]:
        args: dict[str, Any] = {
            "content": content, "type": type_, "signal": signal,
            "source_ref": source_ref or None, "tags": tags or None,
            "taint": taint, "deadline_ms": deadline_ms,
        }
        if namespace is not None:
            args["namespace"] = namespace
        # #326: state rows ride the hub with their expiry metadata.
        if expiry_class is not None:
            args["expiry_class"] = expiry_class
        if inject_until is not None:
            args["inject_until"] = inject_until
        if include_outcome:
            args["include_outcome"] = True
        if inspect_spelling:
            args["inspect_spelling"] = True
        return self._explicit_call("add", args, "empty-pool")

    def supersede(self, memory_id: str, reason: str = "",
                  deadline_ms: int | None = None) -> dict[str, Any]:
        return self._explicit_call(
            "supersede",
            {"id": memory_id, "reason": reason or None,
             "deadline_ms": deadline_ms},
            "empty-pool")

    def update(self, memory_id: str, content: str, *,
               namespace: str | None = None, type_: str | None = None,
               tags: str | None = None, source_ref: str | None = None,
               signal: str | None = None, taint: str = "untrusted_tool",
               expiry_class: str | None = None,
               inject_until: str | None = None,
               deadline_ms: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {
            "id": memory_id, "content": content, "taint": taint,
            "deadline_ms": deadline_ms,
        }
        if namespace is not None:
            args["namespace"] = namespace
        if type_ is not None:
            args["type"] = type_
        if tags is not None:
            args["tags"] = tags
        if source_ref is not None:
            args["source_ref"] = source_ref
        if signal is not None:
            args["signal"] = signal
        # #326: expiry updates ride the hub (state targets resolve their
        # effective type at apply time on the hub side).
        if expiry_class is not None:
            args["expiry_class"] = expiry_class
        if inject_until is not None:
            args["inject_until"] = inject_until
        return self._explicit_call("update", args, "empty-pool")

    def invalidate(self, memory_id: str, reason: str,
                   deadline_ms: int | None = None) -> dict[str, Any]:
        return self._explicit_call(
            "invalidate",
            {"id": memory_id, "reason": reason, "deadline_ms": deadline_ms},
            "empty-pool")


class LocalSubprocess:
    """One ``store.py prefetch`` subprocess per call, under the deadline."""

    def __init__(self, *, store_py: str, executor: DeadlineExecutor,
                 deadline_s: float = 6.0) -> None:
        self._store_py = store_py
        self._executor = executor
        self._deadline_s = deadline_s

    def prefetch(self, query: str, *, namespace: str, session_id: str,
                 moment: str, ops_tokens: list[str],
                 lane: str = "hermes-provider",
                 consume_tasktext: bool = False,
                 prompt_timestamp: str | None = None,
                 limit: int | None = None,
                 global_limit: int | None = None,
                 budget_tokens: int | None = None) -> dict[str, Any]:
        argv = [sys.executable or "python", self._store_py, "prefetch"]
        argv.extend(_query_args(query))
        argv.extend(["--namespace", namespace, "--session-id", session_id,
                     "--moment", moment, "--lane", lane])
        for token in ops_tokens:
            argv.extend(["--ops-token", token])
        # Issue #339: forward the SubagentStart consume grant to the local
        # store argv (mirror of the hub-side MCP param).
        if consume_tasktext:
            argv.append("--consume-tasktext")
        # Issue #389 (AC8): forward the prompt's own clock to the local
        # store argv — strict-ISO validated at this argv boundary (the gate
        # mirrors the store's parse AND its UTC conversion, so a forwarded
        # value can never be rejected by the store's parser), and an
        # absent/invalid one forwards nothing (the store keeps its
        # ZMEM_TEST_NOW/now seam).  PR #458 review CS-3: against a store
        # checkout PREDATING this flag the argparse still exit-2s — that
        # mixed-version skew is sniffed below and fails LOUD (the hub lane's
        # "Fail LOUD with an actionable message" convention), never silent.
        prompt_ts = _valid_prompt_timestamp(prompt_timestamp)
        if prompt_ts:
            argv.extend(["--prompt-timestamp", prompt_ts])
        if limit is not None:
            argv.extend(["--limit", str(limit)])
        if global_limit is not None:
            argv.extend(["--global-limit", str(global_limit)])
        if budget_tokens is not None:
            argv.extend(["--budget-tokens", str(budget_tokens)])
        argv.append("--json")
        child_env = os.environ.copy()
        child_env.setdefault("ZMEM_CAPTURE", "1")
        op = _LocalOperation(argv, child_env)
        try:
            stdout = self._executor.run(op, self._deadline_s)
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - fail open
            logger.debug("zmem transport: local prefetch failed open: %s", exc)
            return _empty_envelope()
        if stdout is None or not stdout.strip():
            if prompt_ts and "unrecognized arguments" in op.stderr_text \
                    and "prompt-timestamp" in op.stderr_text:
                # PRR-458-003: mirror the hub lane's mixed-version
                # actionability (mcp_server sniff) — LOUD, never a silent
                # empty-envelope blackout.
                logger.warning(
                    "zmem transport: store.py at ZMEM_HOME predates this "
                    "server (no prefetch --prompt-timestamp support): "
                    "update the zmem checkout ZMEM_HOME points at to "
                    ">= 0.151.0")
            logger.debug("zmem transport: local prefetch returned no output")
            return _empty_envelope()
        try:
            payload = json.loads(stdout)
        except ValueError:
            logger.debug("zmem transport: local prefetch stdout was not JSON")
            return _empty_envelope()
        return _coerce_envelope(payload)


def tier0_revision(content: str) -> str:
    """Stable revision token for a cached Tier-0 core.md body."""
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()[:16]
