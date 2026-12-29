"""Issue #289 (Workstream T PR 10): the remote-mode CLI gate.

When ``ZMEM_REMOTE_URL`` is set, the user-facing ``store.py`` subcommands
route through the fleet backend instead of a local store — no split brain:

- ROUTE-WRITE (``add``/``update``/``supersede``/``invalidate``): enqueue a
  T-09 typed op (``fleet.opqueue``) and print a receipt; never open a local
  store.  Refused when the hub answered that it has no ``apply_ops`` tool.
- ROUTE-READ (``recall``/``search``/``recent``/``list``/``get``): call the
  hub's MCP tools through ``fleet.transport.McpHttp``, print the envelope
  plus the pre-flush pending overlay.
- ALLOW-LOCAL: store-independent sidecar / transcript commands and the
  read-only no-create probes keep their local execution (hooks depend on
  them; none writes the memory table).  PR1 adds ``knowledge`` here as a
  helper sidecar — the knowledge workflow itself enforces the mode (in
  remote mode: no local store, pointer ops via the separate
  capability-gated knowledge delivery queue, never ROUTE-WRITE).
- REFUSE: everything else exits 2 with ``this command runs on the hub;
  ZMEM_REMOTE_URL is set``.

The hub cannot express every local flag, so the routed bands REFUSE flags
whose semantics would otherwise be silently dropped (the plan-critic
honesty contract): a routed command carries only the flags in its allow
list below, and the allow lists are exhaustive.

Called once from ``storelib.cli.main()`` right after the post-parse
coupling checks and BEFORE any store access; a ``None`` return means the
caller continues on the unchanged local path.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

REMOTE_URL_ENV = "ZMEM_REMOTE_URL"
REFUSAL_MESSAGE = "this command runs on the hub; ZMEM_REMOTE_URL is set"

# The routed write band — T-09 op kinds (storelib/ops.py _OP_KINDS).
_ROUTE_WRITE = ("add", "update", "supersede", "invalidate")
# The routed read band — served by the hub's MCP tools.
_ROUTE_READ = ("recall", "search", "recent", "list", "get")
# Store-independent sidecars, transcript miners and read-only no-create
# probes.  Verified at issue #289: failures/signals/corrections read
# transcripts; queue-* are the correction-queue sidecar; source-exists /
# source-ref-exists query read-only and answer exists:false on an absent
# store; ops-append writes the operation ring; retain/retain-adapt write
# the correction-queue review sidecar; ledger-clear/delivery-clear touch
# the delivery-ledger sidecar; hermes-reflect and hermes-context
# commit-cursor write ops-token sidecars.  ``hermes-context`` is allowed
# ONLY for --action commit-cursor (ack-failure deletes memory meta rows).
_ALLOW_LOCAL = frozenset({
    "failures", "signals", "corrections", "queue-list", "queue-clear",
    "queue-add", "source-exists", "source-ref-exists", "ops-append",
    "retain", "retain-adapt", "ledger-clear", "delivery-clear",
    "hermes-reflect", "hermes-context", "ops-enqueue",
    # PR1 (knowledge companion): the knowledge CLI is a helper SIDECAR —
    # it runs locally (config, markdown vault / KB HTTP targets, journal
    # and delivery sidecars in the data dir) and the WORKFLOW enforces
    # the mode itself: in remote mode it never opens or creates a local
    # store (the ZMEM_STORE refusal above applies) and pointer ops ride
    # the separate capability-gated knowledge delivery queue, never this
    # gate's ROUTE-WRITE op-queue lane.
    "knowledge",
})
_HERMES_CONTEXT_ALLOWED_ACTIONS = frozenset({"commit-cursor"})

# Exhaustive allow lists (dest -> parser default).  A dest absent from the
# allow map that holds a value DIFFERENT from the recorded default was
# explicitly supplied and is refused.  Keep in sync with the argparse
# definitions in cli.py when flags are added — a future flag missing here
# reverts to silent-drop, which the honesty contract forbids (the
# supp test suite pins one flag per command; since #428
# tests/test_tasktext_correlation_supp.py enumerates EVERY recall/recent
# dest from the live parser and fails on any that is neither refused here
# nor forwarded).
_READ_DEFAULTS: dict[str, dict[str, Any]] = {
    "recall": {
        "hybrid": False, "no_hybrid": False, "no_mmr": False,
        "no_bump": False, "for_injection": False, "prompt_timestamp": None,
        "as_of": None, "include_global": False, "global_limit": 3,
        "min_confidence": None, "link_hops": 1, "link_budget": 2,
        "explain": False, "diagnostics": False, "target": None, "no_unfold": False,
        "exclude": None, "moment": None, "lane": None, "session_id": None,
        "ops_token": [], "principal": None, "harness": None,
        "authorized_namespace": [], "include_cross_project": False,
        "legacy_unscoped": False, "delegation_prompt": "",
        "consume_tasktext": False,
        # Issue #428: correlation ids for the task-text park/consume — the
        # hub read tools carry neither (and the fleet lane never parks).
        "delegation_agent_id": "", "consume_agent_id": "",
        # Issue #428 Phase 4.2 sweep (same silent-drop class, found by the
        # dest-completeness guardrail): the #397 pretool state hint has no
        # hub recall parameter; refuse it by name instead of dropping it.
        "state_hint": None,
    },
    "search": {
        "exact": False, "include_global": False, "global_limit": 3,
        "no_bump": False, "as_of": None, "exclude": None,
    },
    "recent": {
        "min_confidence": None, "no_bump": False, "for_injection": False,
        "include_global": False, "global_limit": 3, "as_of": None,
        "exclude": None, "session_id": None, "moment": None, "lane": None,
        "delegation_prompt": "", "ops_token": [], "principal": None,
        "harness": None, "authorized_namespace": [],
        "include_cross_project": False, "legacy_unscoped": False,
        "consume_tasktext": False,
        "delegation_agent_id": "", "consume_agent_id": "",
    },
    "list": {},
    "get": {},
}
_WRITE_REFUSALS: dict[str, tuple[tuple[str, Any], ...]] = {
    # add/update: the applier (storelib/ops.py) carries namespace/type/
    # content/tags/signal/source_ref/capture_mode AND, since #326, the expiry
    # pair — expiry_class/inject_until queue for both commands, so they left
    # this table. `event` still needs occurrence endpoints the applier does
    # not take, and a state ADD still needs its expiry metadata (the writer
    # unconditionally requires expiry_class; see _refuse_write_flags).
    "add": (
        ("confidence", None), ("taint", None), ("evidence", None),
        ("no_dedup", False), ("include_outcome", False),
        ("occurred_start", ""), ("occurred_end", ""), ("mentioned_at", ""),
    ),
    "update": (
        ("confidence", None), ("evidence", None), ("reason", None),
        ("expected_old_namespace", None), ("taint", None),
        # Issue #472: the queued-op payload cannot carry the bypass, so an
        # explicit --no-dedup must refuse loudly here rather than queue a
        # foldable update with the flag silently dropped (mirrors add).
        ("no_dedup", False),
    ),
    "supersede": (("expected_namespace", None),),
    "invalidate": (("expected_namespace", None),),
}
_WRITE_REFUSED_TYPES = frozenset({"event"})


def is_remote_mode(env: Optional[dict[str, str]] = None) -> bool:
    """True iff ``ZMEM_REMOTE_URL`` is set nonempty."""
    source = os.environ if env is None else env
    return bool((source.get(REMOTE_URL_ENV, "") or "").strip())


def _scripts_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _import_fleet():
    scripts = str(_scripts_dir())
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from fleet import opqueue, transport  # noqa: PLC0415 - lazy by design
    return opqueue, transport


_LIVE_READ_KEYS = ("results", "count", "omitted", "injection_risk",
                   "tokens_used", "tokens_budget", "arms", "excluded")


def _offline_read(cmd: str, args: Any):
    """Issue #290 (T-11): the CLI offline serve.  A VALID unexpired broker
    snapshot answers a hub-unreachable read with the live envelope key set
    PLUS exactly one ``offline_snapshot`` provenance key (the label) and a
    stderr note (stdout stays JSON-parseable).  An expired or missing
    snapshot keeps the CURRENT error contract — the CLI reports
    ``hub-unreachable`` (the disclosed asymmetry vs the Inject path's
    snapshot-expired reason).  Returns the payload dict or None.
    """
    from fleet import snapshot as fleet_snapshot  # noqa: PLC0415
    env = dict(os.environ)
    try:
        label = fleet_snapshot.offline_label(env)
    except ValueError as exc:
        # Issue #291 (review PRR-024): offline_label -> _load -> the
        # data-dir resolver, which raises StoreConfigError on a refused
        # configuration BEFORE the guarded _serve_* calls below - the CLI
        # offline lane must keep its hub-unreachable contract, never an
        # import traceback.
        try:
            import host as _host  # noqa: PLC0415
            if not isinstance(exc, _host.StoreConfigError):
                raise
        except ImportError:
            raise exc
        return None
    if label is None:
        return None
    payload = None
    try:
        limit = max(1, min(int(getattr(args, "limit", 0) or 5), 50))
    except (TypeError, ValueError):
        limit = 5
    if cmd in ("recall", "search"):
        query = args.query if cmd == "recall" else args.text
        payload, _state = fleet_snapshot._serve_offline_read(  # noqa: SLF001
            env, query=query, namespace=args.namespace or "",
            moment="user_prompt", session_id="cli-offline", lane=None,
            limit=limit)
    elif cmd == "recent":
        payload = fleet_snapshot._serve_offline_recent(  # noqa: SLF001
            env, args.namespace, limit=limit)
    elif cmd == "list":
        payload = fleet_snapshot._serve_offline_list(  # noqa: SLF001
            env, args.namespace, limit=args.limit,
            include_superseded=bool(getattr(
                args, "include_superseded", False)))
    elif cmd == "get":
        payload = fleet_snapshot._serve_offline_get(  # noqa: SLF001
            env, args.id)
    if not isinstance(payload, dict) or not payload:
        return None
    if cmd in ("recall", "search", "recent"):
        # Project the selector's internal envelope down to the LIVE
        # envelope key set (store.py recall --json shape) so the offline
        # answer carries exactly the live keys + the one provenance key.
        payload = {k: v for k, v in payload.items() if k in _LIVE_READ_KEYS}
        if not payload.get("excluded"):
            # Live parity: an empty `excluded` is omitted entirely.
            payload.pop("excluded", None)
    payload["offline_snapshot"] = label
    print(f"[zmem] hub unreachable; answering from {label}",
          file=sys.stderr)
    return payload


def _refuse(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"[zmem] {msg}", file=sys.stderr)
    sys.exit(2)


def _supplied(args: Any, dest: str, default: Any) -> bool:
    value = getattr(args, dest, default)
    if isinstance(default, bool) or isinstance(value, bool):
        return bool(value) is not bool(default)
    return value != default


def _refuse_write_flags(cmd: str, args: Any) -> None:
    for dest, default in _WRITE_REFUSALS[cmd]:
        if _supplied(args, dest, default):
            flag = dest.replace("_", "-")
            _refuse(
                f"--{flag} is not supported in remote mode (ZMEM_REMOTE_URL "
                f"is set); the queued-op route carries only the fields this "
                f"command's applier honors")
    if getattr(args, "type", None) in _WRITE_REFUSED_TYPES:
        _refuse(
            f"--type {args.type} is not supported in remote mode "
            f"(ZMEM_REMOTE_URL is set); its occurrence semantics do "
            f"not travel through the queued-op route")
    # FB-4b: an update whose type is EXPLICITLY non-state can be refused up
    # front (the writer would reject it at apply time; the action-time
    # consult only covers an OMITTED type).
    if (cmd == "update" and getattr(args, "type", None) is not None
            and getattr(args, "type", None) != "state"
            and (getattr(args, "expiry_class", None)
                 or getattr(args, "inject_until", None))):
        _refuse(
            "--expiry-class/--inject-until require --type state or an "
            "omitted --type (the target's type resolves at action time); "
            "this update names a non-state type")
    # FB-13: an inject_until that cannot parse is rejected up front rather
    # than queued to fail at apply time.
    if (cmd in ("add", "update")
            and (getattr(args, "inject_until", None) or "").strip()):
        try:
            from storelib.state_expiry import validate_inject_until
            validate_inject_until(str(args.inject_until).strip())
        except ValueError as exc:
            _refuse(f"--inject-until is not a valid UTC ISO-8601 instant: "
                    f"{exc}")
    if (cmd == "add" and getattr(args, "type", None) == "state"
            and not (getattr(args, "expiry_class", None) or "").strip()):
        # #326: the applier forwards the expiry pair now, so a state add
        # CARRYING --expiry-class queues fine — but one without it would only
        # convert this up-front refusal into a pending receipt that rejects
        # at apply time (the writer unconditionally requires expiry_class
        # for new state rows). Refuse up front, exactly like the T-09 rule.
        _refuse(
            "--type state in remote mode requires --expiry-class "
            "(ZMEM_REMOTE_URL is set); a queued state add without expiry "
            "metadata would be rejected at apply time")


_PAGE_FLAG_DEFAULTS = {
    "max_response_bytes": None, "max_total_rows": None,
    "max_render_tokens": None, "ids_only": False, "cursor": None,
}


def _remote_page_options(args: Any) -> dict[str, Any]:
    return {
        key: getattr(args, key) for key, default in _PAGE_FLAG_DEFAULTS.items()
        if _supplied(args, key, default)
    }


def _refuse_read_flags(cmd: str, args: Any) -> None:
    for dest, default in _READ_DEFAULTS[cmd].items():
        if _supplied(args, dest, default):
            flag = dest.replace("_", "-")
            _refuse(
                f"--{flag} is not supported in remote mode (ZMEM_REMOTE_URL "
                f"is set); the hub read tools accept only query, namespace "
                f"and limit")


def _resolve_content(args: Any) -> str:
    from storelib.write import validate_write_content

    content = args.content
    if content == "-":
        # Read the raw buffer and decode UTF-8 explicitly (issue #460, PR
        # #461 review F-003): a bare sys.stdin.read() decodes with the
        # process locale codec — cp1252 on a default Windows install —
        # mojibake-ing non-ASCII content and, for cp1252's undefined bytes,
        # producing lone surrogates that cannot be re-encoded for the hub
        # transport. Same policy as the local dispatch site in cli.py,
        # including its default universal newlines (newline=None): the \r\n
        # a text-mode parent emits on Windows is normalized back to \n (on
        # Windows the base text-layer read did the same; on POSIX it did not
        # translate), so remote and local writes of the same piped content
        # queue identical text.
        content = io.TextIOWrapper(
            sys.stdin.buffer, encoding="utf-8", errors="replace"
        ).read()
    try:
        validate_write_content(content)
    except ValueError as exc:
        _refuse(str(exc))
    return content


def _capture_mode(args: Any) -> str:
    # Same resolution as the local dispatch sites (cli.py add/update):
    # the operator's ZMEM_CAPTURE_MODE intent wins over the unset flag.
    if args.capture_mode:
        return args.capture_mode
    raw = (os.environ.get("ZMEM_CAPTURE_MODE", "") or "").strip().lower()
    if not raw:
        return "auto"
    return raw if raw in ("auto", "manual", "reviewed") else "manual"


def _enqueue_write(cmd: str, args: Any) -> None:
    opqueue, _transport = _import_fleet()
    # PRR-001 (PR #400 review): build the per-command dict FIRST so
    # _resolve_content runs EXACTLY once — the previous shape evaluated the
    # add-shaped dict literal (which reads stdin for `--content -`) before
    # discarding it for update, so a piped `update --content -` queued empty
    # content behind a success receipt.
    if cmd == "update":
        op_args: dict[str, Any] = {
            "id": args.id,
            "content": _resolve_content(args),
            "namespace": args.namespace,
            "type": args.type,
            "tags": args.tags or "",
            "source_ref": args.source_ref or "",
            "signal": args.signal,
            "capture_mode": _capture_mode(args),
        }
        # #326: the expiry pair queues for updates (the applier forwards it).
        if getattr(args, "expiry_class", None):
            op_args["expiry_class"] = args.expiry_class
        if getattr(args, "inject_until", None):
            op_args["inject_until"] = args.inject_until
    elif cmd in ("supersede", "invalidate"):
        op_args = {"id": args.id, "reason": args.reason or ""}
    else:  # add
        op_args = {
            "namespace": args.namespace,
            "type": args.type,
            "content": _resolve_content(args),
            "tags": args.tags or "",
            "signal": args.signal or "none",
            "source_ref": args.source_ref or "",
            "capture_mode": _capture_mode(args),
        }
        # #326: a state add carries its expiry metadata (refused up front
        # without --expiry-class; see _refuse_write_flags).
        if getattr(args, "expiry_class", None):
            op_args["expiry_class"] = args.expiry_class
        if getattr(args, "inject_until", None):
            op_args["inject_until"] = args.inject_until
    entry = opqueue.enqueue("local", cmd, op_args, env=dict(os.environ))
    if entry.get("status") == "rejected":
        _refuse(opqueue.NAMESPACE_REFUSAL)
    queue_path = opqueue.queue_path("local", env=dict(os.environ))
    print(json.dumps({
        "ok": True,
        "op_id": entry.get("op_id"),
        "op": cmd,
        "status": entry.get("status", "pending"),
        "queue": str(queue_path),
        "result": "queued",
        # Issue #703: propagate the enqueue-side expiry prune count (the
        # additive key enqueue already returns) so the caller sees how
        # many expired PENDING rows THIS enqueue dropped.
        "expired_dropped": entry.get("expired_dropped", 0),
    }))
    sys.exit(0)


def _read_error(reason: str, detail: str) -> None:
    print(f"[zmem] {detail}", file=sys.stderr)
    print(json.dumps({"ok": False, "reason": reason}))
    sys.exit(1)


def _hub(transport_module: Any, *, reconnect_cutoffs: tuple[float, float] | None = None) -> Any:
    env = dict(os.environ)
    return transport_module.McpHttp(
        url=env[REMOTE_URL_ENV].strip(),
        executor=transport_module.DeadlineExecutor(),
        deadline_s=transport_module.resolve_deadline_s(env),
        reconnect_cutoffs=reconnect_cutoffs,
    )


def _expected_read_keys(cmd: str, envelope: dict[str, Any]) -> bool:
    # Issue #290 (T-11): subset semantics — an offline-served payload
    # (live keys + exactly one additive `offline_snapshot` provenance
    # key) is accepted by construction; no extension needed.
    if cmd == "list":
        # The hub list_memories tool returns the list --json object
        # (recall.py list_memory), never a recall envelope.
        return {"namespace", "count", "memories"} <= set(envelope)
    required = {"results", "count", "omitted", "injection_risk",
                "tokens_used", "tokens_budget"}
    if cmd in ("recall", "search"):
        required = required | {"arms"}
    return required.issubset(envelope)



def _custom_prefetch_bounds(args: Any) -> dict[str, int]:
    bounds = {}
    for name, default in (("limit", 5), ("global_limit", 3), ("budget_tokens", 1500)):
        value = getattr(args, name, None)
        if value is not None and value != default:
            bounds[name] = value
    return bounds


def _forward_prefetch(args: Any, http: Any, remaining_ms: int) -> Any:
    """One hub prefetch call for the remote CLI lane (issue #339 review R2-1:
    extracted so the forwarding contract - the caller's consume grant rides
    the hub call VERBATIM; the remote lane is a transport, not a grant
    authority - has a direct, non-vacuous pin)."""
    return http.prefetch(
        args.query, namespace=args.namespace,
        session_id=args.session_id, moment=args.moment,
        ops_tokens=list(getattr(args, "ops_tokens", []) or []),
        lane=args.lane, reserve=bool(args.reserve),
        deadline_ms=max(1, remaining_ms),
        consume_tasktext=bool(getattr(args, "consume_tasktext", False)),
        prompt_timestamp=getattr(args, "prompt_timestamp", None),
        **_custom_prefetch_bounds(args))


def _prepare_mcp_client() -> None:
    # Import the SDK before starting the short reconnect flush. A failed
    # optional import leaves the transport's normal error handling in place.
    try:
        import mcp  # noqa: F401
        import mcp.client.streamable_http  # noqa: F401
    except Exception:  # noqa: BLE001
        pass


def _report_expired_total(opqueue, env, result: Any) -> None:
    """Write only a bounded expiry count/status to stderr; stdout stays the
    hub or offline prefetch envelope."""
    if isinstance(result, dict) and "expired_total" in result:
        total = result["expired_total"]
        if type(total) is not int or total < 0:
            total = None
    else:
        try:
            total = opqueue.expired_total("local", env)
        except Exception:  # noqa: BLE001 - an unreadable journal is unknown
            total = None
    if type(total) is int and (total == 0 or not isinstance(result, dict)):
        return
    shown = str(total) if type(total) is int and total > 0 else "unknown"
    print(f"[zmem] ops-flush expired_total={shown}", file=sys.stderr)


def _route_prefetch(args: Any) -> None:
    """Remote prefetch (issue #374): forwarded = query, namespace,
    optional nondefault row and token bounds,
    session-id, moment, lane, reserve, ops-token, prompt-timestamp (#389
    AC8 — the hub prefetch tool and the offline snapshot serve both carry
    it); REFUSED = --exclude (the
    hub prefetch tool accepts no exclusion parameter) and client-asserted
    --principal/--harness (remote identity is the AUTHENTICATED token); the
    refusal names the flag. Offline (hub unreachable) serves the FULL
    injection envelope from the T-11 snapshot with no live reservation for
    default bounds. Custom bounds require the live hub."""
    opqueue, transport = _import_fleet()
    for flag, value in (("--exclude", getattr(args, "exclude_ids", None)),
                        ("--principal", getattr(args, "principal", None)),
                        ("--harness", getattr(args, "harness", None)),
                        # input-only or local-only prefetch flags: named
                        # refusal (never a silent drop) per the honesty
                        # contract — the hub passive tool has no
                        # state-hint / for-injection / authorized-
                        # namespace parameters.
                        ("--state-hint", getattr(args, "state_hint", None)),
                        ("--for-injection",
                         bool(getattr(args, "for_injection", False))),
                        ("--authorized-namespace",
                         getattr(args, "authorized_namespace", None) or None),
                        # Issue #428: the fleet lane never parks (the
                        # broker's PreToolUse delegation prompt is the
                        # prefetch QUERY, never a hub park), so a remote
                        # consume id has nothing to match — named refusal
                        # instead of silently dropping it while the consume
                        # grant rides the hub call.
                        ("--consume-agent-id",
                         getattr(args, "consume_agent_id", "") or None)):
        if value:
            _refuse(
                f"{flag} is not supported in remote mode (ZMEM_REMOTE_URL "
                f"is set); remote prefetch identity is the authenticated "
                f"hub principal and the hub tool accepts no exclusions")
    env = dict(os.environ)
    deadline_s = transport.resolve_deadline_s(env)
    started = time.monotonic()
    deadline = started + deadline_s
    deepseek = getattr(args, "lane", None) == "deepseek"
    headroom = min(2.0, deadline_s, max(0.0, 15.8 - 2 * deadline_s)) if deepseek else 0.0
    # Leave time for CLI startup, local receipt I/O, and launcher settlement.
    overall_cutoff = started + 13.75
    if headroom > 0.0:
        response_cutoff = min(deadline + headroom, overall_cutoff)
        http = _hub(transport, reconnect_cutoffs=(deadline, response_cutoff))
    else:
        http = _hub(transport)
    # Charge cold SDK startup to the first window. The per-command CLI
    # can exit while a slow import is still running in the daemon thread.
    preparation = threading.Thread(target=_prepare_mcp_client, daemon=True)
    preparation.start()
    preparation.join(max(0.0, deadline - time.monotonic()))
    # A timed join can return while the SDK imports are still running.
    prepared = not preparation.is_alive()
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    reconnect_result = None
    flush_result = None
    if prepared and remaining_ms > 1:
        try:
            if deepseek:
                reconnect_result = opqueue.flush(
                    "local", http, env=env, absolute_deadline=deadline)
                flush_result = reconnect_result
            else:
                flush_slice_ms = max(1, min(2000, remaining_ms // 4))
                flush_cutoff = min(
                    deadline, time.monotonic() + flush_slice_ms / 1000.0)
                flush_result = opqueue.flush(
                    "local", http, env=env,
                    deadline_ms=flush_slice_ms,
                    absolute_deadline=flush_cutoff)
        except Exception:  # noqa: BLE001 - flush is best-effort, never fatal
            flush_result = {}  # Preserve reporting for a failed attempt.
        _report_expired_total(opqueue, env, flush_result)
    try:
        if not prepared:
            raise TimeoutError("MCP client preparation did not finish")
        if deepseek and isinstance(reconnect_result, dict):
            if reconnect_result.get("reason") == "hub-unreachable":
                raise TimeoutError("reconnect flush could not reach the hub")
            if reconnect_result.get("ok") is True:
                # A successful DeepSeek write earns a separate read window.
                # The two windows must still fit the launcher's watchdog.
                deadline = min(deadline + deadline_s + headroom,
                               time.monotonic() + deadline_s, overall_cutoff)
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms < 1:
            raise TimeoutError("prefetch deadline exceeded")
        result = _forward_prefetch(args, http, remaining_ms)
    except Exception as exc:  # noqa: BLE001 - offline leg
        if not _custom_prefetch_bounds(args):
            envelope, state = _offline_prefetch(args)
            if envelope is not None:
                _emit_json(envelope)
                return
        _refuse(f"hub-unreachable: {exc.__class__.__name__}")
        return
    # A dead/unreachable hub answers {ok: False, reason: hub-unreachable}
    # WITHOUT raising — the offline arm must engage on that shape too.
    if (isinstance(result, dict) and result.get("ok") is not True
            and result.get("reason") == "hub-unreachable"
            and not _custom_prefetch_bounds(args)):
        envelope, state = _offline_prefetch(args)
        if envelope is not None:
            _emit_json(envelope)
            return
    _emit_json(result)


def _offline_prefetch(args: Any):
    """Full injection envelope from the T-11 snapshot (no reservation)."""
    try:
        scripts = str(_scripts_dir())
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        from fleet import snapshot as fleet_snapshot
    except Exception:  # noqa: BLE001
        return None, None
    try:
        # Issue #389 (AC8): the prompt's own clock rides the offline serve
        # too (_serve_offline_read threads it into the selector — the serve
        # must not fall back to this process's wall clock when the caller
        # supplied one).
        envelope, state = fleet_snapshot._serve_offline_read(
            dict(os.environ), query=args.query, namespace=args.namespace,
            moment=args.moment or "user_prompt",
            session_id=args.session_id or "", lane=args.lane or "deepseek",
            prompt_timestamp=getattr(args, "prompt_timestamp", None))
        envelope = dict(envelope)
        envelope.pop("reservation", None)
        return envelope, state
    except Exception:  # noqa: BLE001
        return None, None


def _route_ack(args: Any) -> None:
    """Remote prefetch-ack (issue #374): McpHttp.prefetch_ack."""
    opqueue, transport = _import_fleet()
    http = _hub(transport)
    try:
        http.prefetch_ack(args.reservation, deadline_ms=2000)
        _emit_json({"ok": True, "reservation": args.reservation})
    except Exception as exc:  # noqa: BLE001
        _emit_json({"ok": False,
                    "error": "prefetch-ack failed: %s"
                             % exc.__class__.__name__})


def _emit_json(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.exit(0)


def _write_remote_page(encoded: str, exit_code: int = 0) -> None:
    if hasattr(sys.stdout, "buffer"):
        sys.stdout.buffer.write(encoded.encode("utf-8"))
    else:
        sys.stdout.write(encoded)
    sys.exit(exit_code)


def _remote_page_error(code: str, action: str, **detail) -> None:
    _write_remote_page(json.dumps({"error": code, "code": code,
                                  "action": action, **detail},
                                 separators=(",", ":")) + "\n", 2)


def _route_bounded_read(cmd: str, args: Any, options: dict[str, Any],
                        opqueue: Any, transport: Any) -> None:
    if not getattr(args, "json", True):
        _remote_page_error("json_required", "enable_json")
    options.setdefault("max_response_bytes", 65536)
    byte_cap = options["max_response_bytes"]
    if type(byte_cap) is not int or not 512 <= byte_cap <= 1048576:
        _remote_page_error("invalid_budget", "adjust_budget",
                           minimum_required_bytes=512)
    env = dict(os.environ)
    deadline = time.monotonic() + transport.resolve_deadline_s(env)
    if opqueue.render_pending("", "local", env=env):
        _remote_page_error("pending_overlay_unsupported", "retry_without_overlay")
    http = _hub(transport)
    expected_revision = None
    previous_rows = None
    while True:
        remaining_ms = int((deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            _remote_page_error("bounded_page_unavailable", "retry")
        common = {"namespace": args.namespace, "limit": args.limit,
                  "deadline_ms": remaining_ms, **options}
        if cmd == "recall":
            payload = http.recall(args.query, **common)
        else:
            payload = http.list_memories(
                include_superseded=bool(getattr(args, "include_superseded", False)),
                **common,
            )
        if not isinstance(payload, dict):
            _remote_page_error("bounded_page_unsupported", "use_a_supported_hub")
        if payload.get("ok") is False:
            if payload.get("reason") == "bounded-page-unsupported":
                _remote_page_error("bounded_page_unsupported", "use_a_supported_hub")
            _remote_page_error("bounded_page_unavailable", "retry")
        code = payload.get("code") or payload.get("error")
        if code in ("deadline_exceeded", "protocol_incompatible"):
            action = "retry" if code == "deadline_exceeded" else "use_a_supported_hub"
            _remote_page_error(code, action)
        if code in ("invalid_budget", "minimum_budget", "response_budget_too_small",
                    "invalid_cursor", "stale_cursor", "unavailable",
                    "bounded_page_unavailable"):
            action = ("restart" if code.endswith("_cursor") else
                      "retry" if code in ("unavailable", "bounded_page_unavailable")
                      else "adjust_budget")
            minimum = payload.get("minimum_required_bytes")
            detail = {"minimum_required_bytes": minimum} if (
                type(minimum) is int and 0 < minimum <= 16777216
            ) else {}
            minimum_tokens = payload.get("minimum_required_tokens")
            if type(minimum_tokens) is int and 0 <= minimum_tokens <= 16777216:
                detail["minimum_required_tokens"] = minimum_tokens
            _remote_page_error(code, action, **detail)
        if payload.get("error") == "namespace_not_allowed":
            _remote_page_error("namespace_not_allowed", "choose_allowed_namespace")
        rows = payload.get("results")
        revision = payload.get("revision")
        omitted = payload.get("omitted_count")
        cursor = payload.get("next_cursor")
        row_cap = options.get("max_total_rows", 100)
        if (not isinstance(rows, list) or type(row_cap) is not int
                or len(rows) > row_cap or not isinstance(revision, str)
                or not revision or len(revision) > 256
                or type(omitted) is not int or omitted < 0
                or not (cursor is None or isinstance(cursor, str) and 0 < len(cursor) <= 4096)
                or (bool(omitted) != bool(cursor))
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                       for row in rows)):
            _remote_page_error("bounded_page_unsupported", "use_a_supported_hub")
        if options.get("ids_only") and any(
                set(row) != {"id", "evidence_available"}
                or type(row["evidence_available"]) is not bool for row in rows):
            _remote_page_error("bounded_page_unsupported", "use_a_supported_hub")
        rendered = "\n".join(
            "\n".join(value for key in ("content", "preview", "source_ref")
                      if isinstance(value := row.get(key), str) and value)
            for row in rows
        )
        token_cap = options.get("max_render_tokens", 2048)
        if type(token_cap) is not int or len(rendered) // 4 > token_cap:
            _remote_page_error("bounded_page_unsupported", "use_a_supported_hub")
        if expected_revision is not None and (
            revision != expected_revision or rows != previous_rows[:len(rows)]
            or len(rows) + omitted != len(previous_rows) + previous_omitted
        ):
            _remote_page_error("stale_cursor", "restart")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        size = len(encoded.encode("utf-8"))
        if size <= byte_cap:
            _write_remote_page(encoded)
        if len(rows) < 2:
            _remote_page_error("minimum_budget", "adjust_budget",
                               minimum_required_bytes=size)
        # Repartition the original bounded selector, never the previous
        # response. The hub owns both the next position and its revision.
        expected_revision = revision
        previous_rows = rows
        previous_omitted = omitted
        options["max_total_rows"] = len(rows) // 2


def _route_read(cmd: str, args: Any) -> None:
    opqueue, transport = _import_fleet()
    if cmd in ("list", "recall") and (options := _remote_page_options(args)):
        _route_bounded_read(cmd, args, options, opqueue, transport)
    # Ordinary remote reads prepare the client before starting their clock.
    _prepare_mcp_client()
    started = time.monotonic()
    # The overlay renders BEFORE the flush: it names the ops that were
    # pending when this command started (disclosed semantics — a flush
    # inside this call may commit them before the envelope prints).
    overlay = opqueue.render_pending("", "local", env=dict(os.environ))
    http = _hub(transport)
    deadline_s = transport.resolve_deadline_s(dict(os.environ))
    remaining_ms = int(max(0.0, deadline_s - (time.monotonic() - started)) * 1000)
    if remaining_ms > 1:
        flush_result = None
        flush_env = dict(os.environ)
        flush_slice_ms = max(1, min(2000, remaining_ms // 2))
        flush_cutoff = min(
            started + deadline_s,
            time.monotonic() + flush_slice_ms / 1000.0)
        try:
            flush_result = opqueue.flush(
                "local", http, env=flush_env,
                deadline_ms=flush_slice_ms,
                absolute_deadline=flush_cutoff)
        except Exception:  # noqa: BLE001 - flush is best-effort, never fatal
            flush_result = {}  # Preserve reporting for a failed attempt.
        _report_expired_total(opqueue, flush_env, flush_result)
    # The read gets its OWN full deadline window (the flush shares only its
    # bounded slice), so a healthy-hub read is never starved by the flush.
    kw = {"deadline_ms": int(deadline_s * 1000)}
    if cmd == "recall":
        result = http.recall(args.query, namespace=args.namespace,
                             limit=args.limit, **kw)
    elif cmd == "search":
        result = http.search(args.text, namespace=args.namespace,
                             limit=args.limit, **kw)
    elif cmd == "recent":
        result = http.recent(namespace=args.namespace, limit=args.limit, **kw)
    elif cmd == "list":
        result = http.list_memories(
            namespace=args.namespace, limit=args.limit,
            include_superseded=bool(getattr(args, "include_superseded", False)),
            **kw)
    else:  # get
        result = http.get_memory(args.id, **kw)
    if not isinstance(result, dict):
        _read_error("hub-response-invalid",
                    f"hub {cmd} returned a non-object response")
    if cmd == "get":
        # Local `get` prints the row JSON (exit 0) or a stderr line + 1.
        # The transport's reason is preserved: a connect-level failure
        # reports hub-unreachable; hub-refused is reserved for hub-ANSWERED
        # refusals (not found / namespace-guard denial).
        if result.get("ok") is False:
            reason = str(result.get("reason") or "hub-refused")
            if reason == "hub-unreachable":
                # Issue #290 (T-11): a valid snapshot answers offline —
                # row JSON + the offline_snapshot provenance key (exit 0).
                offline = _offline_read(cmd, args)
                if offline is not None:
                    print(json.dumps(offline, indent=2))
                    sys.exit(0)
            _read_error(reason, f"hub get failed: {result}")
        if result.get("error"):
            _read_error("hub-refused",
                        f"hub get failed: {result.get('error')}")
        print(json.dumps(result, indent=2))
        sys.exit(0)
    if result.get("ok") is False or not _expected_read_keys(cmd, result):
        reason = result.get("reason")
        if reason not in ("hub-unreachable", "authorization_denied"):
            reason = "hub-response-invalid"
        if reason == "hub-unreachable":
            # Issue #290 (T-11): a valid unexpired snapshot answers with
            # the live envelope key set + exactly one offline_snapshot
            # provenance key (expired/missing keeps this error contract).
            offline = _offline_read(cmd, args)
            if offline is not None and _expected_read_keys(cmd, offline):
                print(json.dumps(offline, indent=2))
                sys.exit(0)
        _read_error(reason, f"hub {cmd} failed: {json.dumps(result)[:300]}")
    print(json.dumps(result, indent=2))
    if overlay:
        print(overlay)
    sys.exit(0)


# No write is queued for a hub that answered that it has no ``apply_ops`` tool,
# for example a PostgreSQL hub: only that tool empties the op queue (issue
# #713). One hub URL is asked once in this many seconds, and the answer is
# kept in the queue directory: it has the tool, it does not, no answer.
_HUB_TOOLS_FILE = "hub-tools.json"
_HUB_TOOLS_TTL_S = {True: 3600, False: 300, None: 60}
_HUB_TOOLS_BUDGET_S = 3.0


def _apply_ops_offered(hello: Any) -> Optional[bool]:
    """Read one ``hello`` answer. None: it holds no usable tool list."""
    if not isinstance(hello, dict):
        return None
    operations = hello.get("operations")
    if isinstance(operations, dict) and "hello" in operations:
        return "apply_ops" in operations
    capabilities = hello.get("capabilities")  # hubs before ``operations``
    if isinstance(capabilities, list) and capabilities:
        return "apply-ops" in capabilities
    return None


def _hub_offers_apply_ops() -> Optional[bool]:
    """The cached or fresh answer of this hub; None when it is not known.

    A question holds the caller for at most ``_HUB_TOOLS_BUDGET_S``, SDK import
    included. A valid cached answer needs no question. No text of the hub is
    stored or returned.
    """
    opqueue, transport = _import_fleet()
    env = dict(os.environ)
    hub = hashlib.sha256(
        env[REMOTE_URL_ENV].strip().encode("utf-8", "replace")).hexdigest()
    cache = opqueue.queue_dir(env) / _HUB_TOOLS_FILE
    try:
        with cache.open("rb") as handle:
            known = json.loads(handle.read(4096))
        age = time.time() - known["asked_at"]
        if (known["hub"] == hub
                and 0 <= age < _HUB_TOOLS_TTL_S[known["apply_ops"]]):
            return known["apply_ops"]
    except Exception:  # noqa: BLE001 - missing or damaged in any way: ask
        pass

    deadline = time.monotonic() + _HUB_TOOLS_BUDGET_S
    preparation = threading.Thread(target=_prepare_mcp_client, daemon=True)
    preparation.start()
    preparation.join(_HUB_TOOLS_BUDGET_S)
    remaining_ms = int((deadline - time.monotonic()) * 1000)
    offered = None
    if not preparation.is_alive() and remaining_ms > 0:
        try:
            offered = _apply_ops_offered(
                _hub(transport).hello(deadline_ms=remaining_ms))
        except Exception:  # noqa: BLE001 - unknown, the write still queues
            pass
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        opqueue._harden(cache.parent, 0o700)  # noqa: SLF001 - as enqueue does
        opqueue._write_entries(cache, [{  # noqa: SLF001 - atomic and private
            "hub": hub, "apply_ops": offered, "asked_at": time.time()}])
    except OSError:
        pass  # the next write asks again
    return offered


def capture_hub_refusal(namespace: str) -> Optional[str]:
    """A remote capture must not promise delivery to a hub without apply_ops.

    Let enqueue report an invalid namespace locally, without probing the hub.
    Unknown capabilities (including a timed out hello) retain offline writes.
    The same three-second budget as the CLI fits the 12 s hook watchdog and
    the DeepSeek capture launcher's 15 s timeout.
    """
    from redaction import namespace_has_credential
    if not namespace_has_credential(namespace) and _hub_offers_apply_ops() is False:
        return "The hub does not offer apply_ops. Nothing was queued."
    return None


def _refuse_undeliverable_write() -> None:
    if _hub_offers_apply_ops() is False:
        _refuse("the hub does not offer the apply_ops tool, so a queued "
                "write could never reach it; nothing was queued")


def handle_remote(args: Any) -> None:
    """Route a parsed ``store.py`` invocation in remote mode.

    Terminates the process (exit 0/1/2) for every band except ALLOW-LOCAL,
    for which it RETURNS so the caller continues on the unchanged local
    path (the caller only invokes this in remote mode)."""
    cmd = args.cmd
    explicit_store = (os.environ.get("ZMEM_STORE", "") or "").strip()
    if explicit_store:
        _refuse(
            "configuration error: ZMEM_STORE is set together with "
            "ZMEM_REMOTE_URL — a local memory store and a remote hub "
            "cannot both be honored. ZMEM_DATA alone is legal in remote "
            "mode (it names the local data dir: op queue, sidecars, "
            "broker cache); unset ZMEM_STORE to use the hub")
    if cmd in _ALLOW_LOCAL:
        if cmd == "hermes-context":
            action = getattr(args, "action", "")
            if action not in _HERMES_CONTEXT_ALLOWED_ACTIONS:
                # ack-failure deletes memory meta rows — hub-side only.
                _refuse(REFUSAL_MESSAGE)
        if cmd == "ops-enqueue":
            _refuse_undeliverable_write()
        return
    if cmd in _ROUTE_WRITE:
        _refuse_write_flags(cmd, args)
        _refuse_undeliverable_write()
        _enqueue_write(cmd, args)
        return
    if cmd == "prefetch":
        _route_prefetch(args)
        return
    if cmd == "prefetch-ack":
        _route_ack(args)
        return
    if cmd == "ops-flush" and getattr(args, "local", False):
        _refuse("ops-flush --local is refused in remote mode "
                "(ZMEM_REMOTE_URL is set); remote flush rides the hub "
                "apply_ops path")
    if cmd in _ROUTE_READ:
        _refuse_read_flags(cmd, args)
        _route_read(cmd, args)
        return
    _refuse(REFUSAL_MESSAGE)
