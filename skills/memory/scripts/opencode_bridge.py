#!/usr/bin/env python
"""OpenCode store-side JSON bridge (issue #66 design step 3).

The ONLY OpenCode-side store process: reads ONE JSON request on stdin and
answers either one passive-injection envelope or one explicit-write receipt on
stdout. Never imports the host hook stack, never throws into the caller — an
injection bridge failure answers the EMPTY envelope (every required key
present, ``excluded=[]``), while an explicit write reports ``ok: false``.

Contract highlights (see the issue + trace plan):
- The bridge is the only OpenCode-side selector client.  In local mode it
  calls #158's ``select_and_budget_for_injection`` directly; in fleet mode
  it calls the hub's ``prefetch`` MCP tool.  An ``explicit`` request (the
  ``zmem_recall`` tool) in fleet mode calls the hub's ``recall`` tool instead,
  so the passive delivery filters do not apply to a direct question.  OpenCode passes NO lane
  (``opencode`` is not a permitted injection lane), so both paths omit it.
  A remote client must never open its own SQLite store just because the
  OpenCode hook fired.
- The selector is the sole budget owner: this bridge NEVER calls
  ``apply_token_budget`` a second time on its result.  The hub's ``recall``
  tool has no budget, so only that path applies one here.
- Moments are restricted to the selector's five; anything else is refused
  with the empty envelope + a diagnostic.
- stdin is decoded and stdout is encoded EXPLICITLY as UTF-8 via the raw
  buffers (repo convention, cf. the ``--content -`` sentinel fix for issue
  #460): the process stdio codec must never decide how payload bytes are
  decoded on a cp1252 host.
"""
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid

_BRIDGE_PATH = os.path.dirname(os.path.abspath(__file__))

PERMITTED_MOMENTS = ("session_start", "user_prompt", "pretool", "subagent",
                     "precompact")

# MCP prefetch now carries these optional bounded fields.  Default values are
# deliberately omitted so old hubs retain their byte-identical 5/3/1500
# contract; a client sends fields only when the OpenCode caller overrides a
# bound.  An old hub rejecting an override yields the shared transport's
# visible ``hub-bounds-unsupported`` fail-open envelope (never a local-store
# fallback).
MCP_PREFETCH_LIMIT = 5
MCP_PREFETCH_GLOBAL_LIMIT = 3
MCP_PREFETCH_BUDGET_TOKENS = 1500
# The hub's recall tool silently caps ``limit`` here (50 less its link rows).
MCP_RECALL_MAX_LIMIT = 48
# An older hub takes no ``global_limit``: its project search always matches up to
# this many user:global rows, and a change query adds earlier versions of them.
MCP_RECALL_GLOBAL_LIMIT = 3
GLOBAL_NAMESPACE = "user:global"
# Recall failures where the hub certainly did not search.
RECALL_NOT_RUN = frozenset((
    "empty-query", "zero-limit", "mcp-package-missing", "token-file-invalid",
    "namespace_not_allowed", "capability_denied", "principal_mismatch",
    "authorization_denied", "protocol_incompatible",
    "postgres-recall-unsupported",
))
MAX_REQUEST_BYTES = 300_000
LOCAL_CAPTURE_TIMEOUT_S = 25
LOCAL_CAPTURE_STDOUT_BYTES = 64 * 1024
LOCAL_CAPTURE_STDERR_BYTES = 16 * 1024

# Envelope keys the selector guarantees (storelib.inject
# INJECTION_ENVELOPE_REQUIRED); the empty envelope answers every one.
REQUIRED_KEYS = ("results", "count", "omitted", "reason", "excluded",
                 "candidate_ids", "tokens_used", "tokens_budget",
                 "budget_dropped", "budget_admission", "budget_truncated",
                 "budget_dropped_protected", "arms", "rendered")


def empty_envelope(reason: str, budget: int) -> dict:
    """Fail-open envelope: every required key, nothing else promised."""
    return {
        "results": [],
        "count": 0,
        "omitted": 0,
        "reason": reason,
        "excluded": [],
        "candidate_ids": [],
        "tokens_used": 0,
        "tokens_budget": int(budget),
        "budget_dropped": 0,
        "budget_admission": 0,
        "budget_truncated": 0,
        "budget_dropped_protected": 0,
        "arms": {},
        "rendered": "",
    }


def _resolve_namespace(request: dict) -> str:
    """Request namespace wins; else ZMEM_NAMESPACE; else the canonical
    git-remote resolver over the probed worktree (request worktree, or the
    ZMEM_PROJECT the plugin exports — the same value the launcher derives
    its namespace from); else user:global."""
    requested = str(request.get("namespace") or "").strip()
    if requested:
        return requested
    explicit = os.environ.get("ZMEM_NAMESPACE", "").strip()
    if explicit:
        return explicit
    worktree = str(request.get("worktree")
                   or os.environ.get("ZMEM_PROJECT", "")).strip()
    if worktree:
        try:
            sys.path.insert(0, _BRIDGE_PATH)
            import host as _host  # noqa: PLC0415 - deliberate local import
            resolved = _host.resolve_namespace(worktree)
            if resolved:
                return resolved
        except Exception:  # noqa: BLE001 - fall through to the default
            pass
    return "user:global"


def _request_bound(request: dict, key: str, default: int) -> int:
    """Read one optional numeric bridge field without erasing an explicit 0.

    ``0`` is meaningful for the row caps (request no rows from that tier), so
    the historic ``value or default`` idiom would silently change a valid
    OpenCode override into the default.  Empty/missing remains backwards
    compatible with the old bridge's default behavior.
    """
    value = request.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("%s must be an integer" % key)
    # Preserve the historic JSON/string bridge tolerance for ordinary decimal
    # integer strings, but never silently truncate a JSON float (1.5 -> 1)
    # before the hub's strict bounded-field validator sees it.
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value):
        value = int(value)
    if not isinstance(value, int):
        raise ValueError("%s must be an integer" % key)
    minimum, maximum = (1, 6000) if key == "budget_tokens" else (0, 50)
    if not minimum <= value <= maximum:
        raise ValueError(f"{key} must be between {minimum} and {maximum}")
    return value


def _prefetch_remote(*, query: str, namespace: str, session_id: str,
                     moment: str, limit: int, global_limit: int,
                     budget_tokens: int, reserve: bool = False) -> dict:
    """Fetch one passive envelope from the configured fleet hub.

    ``fleet.transport`` is the canonical MCP client boundary shared by the
    other harnesses.  Keeping this small bridge on that boundary is
    intentional: it preserves token-file handling, client-protocol and
    deadline negotiation, and the transport's fail-open ``hub-unreachable``
    envelope.  In particular, do not fall back to ``storelib`` after a remote
    failure: a fallback would turn a temporary hub outage into a private,
    divergent OpenCode store.  Bound fields are passed only when non-default;
    this keeps calls to old hubs backwards-compatible while allowing updated
    hubs to preserve the explicit OpenCode tool contract.

    ``reserve`` selects rows without marking them as delivered. This client
    never acknowledges them, so the hub lets the reservation expire.
    """
    from fleet.transport import DeadlineExecutor, McpHttp, resolve_deadline_s

    url = (os.environ.get("ZMEM_MCP_URL", "").strip()
           or os.environ.get("ZMEM_REMOTE_URL", "").strip())
    if not url:
        raise ValueError("MCP transport selected without a hub URL")
    client = McpHttp(
        url=url,
        executor=DeadlineExecutor(),
        # None intentionally delegates to the shared token resolver, which
        # honors ZMEM_MCP_TOKEN_FILE before ZMEM_MCP_TOKEN.
        token=None,
        deadline_s=resolve_deadline_s(),
    )
    kwargs = {}
    if limit != MCP_PREFETCH_LIMIT:
        kwargs["limit"] = limit
    if global_limit != MCP_PREFETCH_GLOBAL_LIMIT:
        kwargs["global_limit"] = global_limit
    if budget_tokens != MCP_PREFETCH_BUDGET_TOKENS:
        kwargs["budget_tokens"] = budget_tokens
    if reserve:
        kwargs["reserve"] = True
    return client.prefetch(
        query,
        namespace=namespace,
        session_id=session_id,
        moment=moment,
        ops_tokens=[],
        lane=None,
        **kwargs,
    )


def _recall_remote(*, query: str, namespace: str, limit: int,
                   global_limit: "int | None", budget_tokens: int) -> dict:
    """Answer an explicit OpenCode recall with the hub's ``recall`` tool.

    ``global_limit`` None means that the caller set no bound. A hub that lists
    the argument applies it. For an older hub the bridge cuts the answer.

    A search that did not run answers a named ``reason`` plus a ``message``,
    so it cannot be read as "nothing found". There is no fallback to
    ``prefetch`` or to a client-local store.
    """
    from fleet import transport

    url = (os.environ.get("ZMEM_MCP_URL", "").strip()
           or os.environ.get("ZMEM_REMOTE_URL", "").strip())
    if not url:
        raise ValueError("MCP transport selected without a hub URL")
    if not query.strip():
        return _recall_failure("empty-query", budget_tokens)
    # The hub raises a limit of 0 to 1, so a request for no rows stops here.
    if limit == 0 or (global_limit == 0 and namespace == GLOBAL_NAMESPACE):
        return _recall_failure("zero-limit", budget_tokens)
    try:
        transport._resolve_token(None, os.environ)
    except transport._TokenFileInvalid:
        return _recall_failure("token-file-invalid", budget_tokens)
    failures: list[BaseException] = []

    async def call(*args: object, **kwargs: object) -> object:
        # The shared transport folds a hub refusal into ``empty-pool``; keep
        # the exception so the refusal code survives.
        try:
            return await transport._load_mcp_call()(*args, **kwargs)
        except Exception as exc:
            failures.append(exc)
            raise

    client = transport.McpHttp(
        url=url, executor=transport.DeadlineExecutor(), token=None,
        call_fn=call, deadline_s=transport.resolve_deadline_s())
    cap = global_limit if namespace != GLOBAL_NAMESPACE else None
    payload = client.recall(query, namespace=namespace, limit=limit,
                            global_limit=cap)
    older_hub = cap is not None and bool(failures) and getattr(
        failures[-1], "prefetch_bounds_unsupported", False)
    all_capped = older_hub and namespace == "*"
    if older_hub:
        # The client stopped at the tool schema, before a search. This hub has
        # one ranked list for all namespaces. Ask for the most rows, so that
        # the global rows which are removed below do not hide project rows.
        failures.clear()
        payload = client.recall(query, namespace=namespace, limit=(
            MCP_RECALL_MAX_LIMIT if all_capped else limit))
    else:
        cap = None  # the hub took the bound, or there is none
    rows = payload.get("results")
    if payload.get("ok") is False or not isinstance(rows, list):
        reason = (transport._knowledge_refusal_code(failures[-1])
                  if failures else None)
        if reason is None:
            cause = failures[-1] if failures else None
            if payload.get("reason") == "authorization_denied":
                reason = "authorization_denied"
            elif (isinstance(cause, ImportError)
                    and str(cause.name or "").split(".")[0] == "mcp"):
                reason = "mcp-package-missing"
            elif str(cause) in ("deadline_exceeded", "protocol_incompatible"):
                reason = str(cause)
            elif payload.get("reason") == transport.REASON_HUB_UNREACHABLE:
                reason = transport.REASON_HUB_UNREACHABLE
            elif "authority:postgresql" in (
                    client.hello().get("capabilities") or []):
                reason = "postgres-recall-unsupported"
            else:
                reason = "hub-recall-failed"
        return _recall_failure(reason, budget_tokens)
    # The hub's recall tool does not budget its rows, and the tool promises
    # ``budget_tokens``. This is the only budget pass on this path.
    from storelib.inject import apply_token_budget, budget_note

    # ``omitted`` and ``arms`` are totals of the hub: they can count rows that
    # are removed here.
    injection_risk = payload.get("injection_risk") or 0
    received = len(rows)
    rows, removed = _cap_global_rows(rows, cap)
    short = card_cut = False
    unnamed = 0
    if all_capped:
        rows, short, card_cut, unnamed = _cut_ranked_rows(rows, limit)
    if len(rows) != received:  # do not count a row that is not returned
        injection_risk = sum(1 for row in rows if isinstance(row, dict)
                             and row.get("prompt_injection_risk"))
    usable = [row for row in rows if _usable_row(row)]
    skipped = len(rows) - len(usable)
    if skipped and not usable:
        out = _recall_failure("rows-unreadable", budget_tokens)
        out["skipped_rows"] = skipped
        if removed:
            out["global_rows_removed"] = len(removed)
        return out
    rows, tokens_used, dropped, stats = apply_token_budget(
        usable, budget_tokens, with_stats=True, legacy_injection_wire=False)
    omitted = (payload.get("omitted") or 0) + dropped
    out = empty_envelope(
        "ok" if rows else "all-omitted" if dropped
        else "global-limit" if removed
        else "all-omitted" if omitted else "no-match", budget_tokens)
    out.update(
        results=rows, count=len(rows), omitted=omitted,
        candidate_ids=[row.get("id") for row in rows],
        tokens_used=tokens_used, budget_dropped=stats["dropped"],
        budget_admission=stats["admission_used"],
        budget_truncated=stats["truncated"],
        budget_dropped_protected=stats["dropped_protected"],
        excluded=payload.get("excluded") or [],
        arms=payload.get("arms") or {},
        injection_risk=injection_risk)
    # The hub leaves out the project rows that an entity card stands for, so
    # they are gone when the card is removed or cut here. And in a search of
    # all namespaces the list of the hub can end before the project rows.
    missing = card_cut or bool(removed and short) or any(
        row.get("type") == "entity_card" for row in removed)
    notes = []
    if removed:
        out["global_rows_removed"] = len(removed)
        if missing or not rows:
            notes.append("%d matching user:global rows were removed "
                         "(global_limit)." % len(removed))
    if missing:
        notes.append(
            "Project rows that also match can be missing from this answer.")
    if unnamed:
        notes.append("%d withheld earlier version%s left out, because the hub "
                     "does not name the newer row." % (
                         unnamed, " was" if unnamed == 1 else "s were"))
    if notes:
        out["message"] = " ".join(notes)
    if skipped:
        out["skipped_rows"] = skipped
    if limit > MCP_RECALL_MAX_LIMIT:
        out["limit_applied"] = MCP_RECALL_MAX_LIMIT
    if (cap is not None and cap > MCP_RECALL_GLOBAL_LIMIT
            and not all_capped
            and sum(row["namespace"] == GLOBAL_NAMESPACE for row in usable)
            <= MCP_RECALL_GLOBAL_LIMIT):
        out["global_limit_applied"] = MCP_RECALL_GLOBAL_LIMIT
    if rows:
        from storelib.recall import _format_fenced_recall

        out["rendered"] = _format_fenced_recall(
            rows, "Memories returned by an explicit zmem_recall",
            budget_note=budget_note(stats) or None)
    return out


def _cap_global_rows(rows: list,
                     global_limit: "int | None") -> "tuple[list, list]":
    """Enforce ``global_limit`` on the answer of a hub that cannot be told it.

    Returns (kept, removed). A kept row loses a reference to a removed row; a
    contested row keeps its marker without the id.
    """
    if global_limit is None:
        return rows, []
    kept: list = []
    removed: list = []
    left = global_limit
    for row in rows:
        if isinstance(row, dict) and row.get("namespace") == GLOBAL_NAMESPACE:
            if left < 1:
                removed.append(row)
                continue
            left -= 1
        kept.append(row)
    gone = {row["id"] for row in removed if isinstance(row.get("id"), str)}
    for i, row in enumerate(kept):
        if isinstance(row, dict):
            kept[i] = {key: value for key, value in row.items() if not (
                key in ("link_of", "update_of") and isinstance(value, str)
                and value in gone)}
    return kept, removed


def _cut_ranked_rows(rows: list,
                     limit: int) -> "tuple[list, bool, bool, int]":
    """Cut the ranked rows of an older hub's answer to ``limit``.

    Returns (kept, True when there are fewer than ``limit`` ranked rows, True
    when an entity card was cut, the number of withheld earlier versions that
    were cut because no row names them). As on the hub, the rows that it adds
    after them do not count: linked rows and earlier versions, which go when
    their head is cut or removed, and belief heads, which stand for source rows
    that the hub left out. A withheld earlier version does not name its head: it
    follows the newer row that names it in ``update_of``. Without such a row it
    stays only when nothing was cut, so that it cannot look like an earlier
    version of another row.
    """
    kept: list = []
    cut: list = []
    ranked = unnamed = 0
    card_cut = False
    newer: dict = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("update_of"), str):
            newer.setdefault(row["update_of"], row.get("id"))
    for row in rows:
        fields = row if isinstance(row, dict) else {}
        head = fields.get("unfold_of") or fields.get("link_of")
        if head:
            keep = head not in cut
        elif "link_relation" in fields or "contested_link" in fields:
            keep = False  # _cap_global_rows removed its head
        elif "unfold_hop" in fields:
            follows = newer.get(str(fields.get("id")))
            keep = follows not in cut if follows else not cut
            if not follows and not keep:
                unnamed += 1
        elif fields.get("type") == "belief_head":
            keep = True
        else:
            ranked += 1
            keep = ranked <= limit
            if not keep and fields.get("type") == "entity_card":
                card_cut = True
        if keep:
            kept.append(row)
        else:
            cut.append(fields.get("id"))
    return kept, ranked < limit, card_cut, unnamed


def _recall_failure(reason: str, budget_tokens: int) -> dict:
    """A named failure that cannot be read as "nothing found"."""
    out = empty_envelope(reason, budget_tokens)
    if reason in RECALL_NOT_RUN:
        text = "zmem recall did not run (%s)."
    elif reason == "rows-unreadable":
        text = "zmem recall could not read the returned rows (%s)."
    else:
        text = "zmem recall failed (%s); the hub may or may not have searched."
    out["message"] = (text % reason
                      + " This does not mean that no memory matches.")
    return out


def _usable_row(row: object) -> bool:
    """True when the budget and fence code can carry this hub row.

    One row at a time: a failure over the whole list does not name the bad row.
    """
    from storelib.inject import apply_token_budget
    from storelib.recall import _format_fenced_recall

    if not isinstance(row, dict) or not isinstance(
            row.get("confidence"), (int, float)):
        return False
    try:
        apply_token_budget([row], 6000, legacy_injection_wire=False)
        _format_fenced_recall([row], "probe")
    except Exception:  # noqa: BLE001 - one bad row must not fail the recall
        return False
    return True


def _capture_result(*, ok: bool, reason: str = "", **fields: object) -> dict:
    """A small, agent-visible write receipt.

    The hub's native ``add`` response already has this shape.  Keeping local
    results identical makes a successful write, a dedup fold, policy
    quarantine, authorization refusal, and an offline hub failure observable
    without ever pretending that a local fallback reached the fleet.
    """
    out: dict = {"ok": bool(ok)}
    if reason:
        out["reason"] = reason
    out.update(fields)
    return out


def _normalize_capture_response(payload: object, *, refusal: str = "hub-write-refused",
                               allow_queued: bool = False) -> dict:
    """Normalize current and older hub/CLI write receipts.

    The hub's established ``_write_response`` success shape is
    ``{result,id,warnings}``, while newer local CLI paths add ``ok``.  Accept
    only those recognized durable outcomes: a stored/deduped receipt needs a
    real id, and a policy-quarantined row is the one intentional no-id success.
    In particular, a legacy raw/no-id ``stored`` response can never become a
    false acknowledgement.
    """
    if not isinstance(payload, dict):
        return _capture_result(ok=False, reason="capture-invalid-response")
    explicit_ok = payload.get("ok")
    if isinstance(explicit_ok, bool) and not explicit_ok:
        if (allow_queued and payload.get("result") == "quarantined"
                and payload.get("reason") == "capture_backlog_quarantined"):
            operation_id = payload.get("op_id")
            try:
                parsed_id = (uuid.UUID(operation_id)
                             if isinstance(operation_id, str) else None)
            except (ValueError, AttributeError, TypeError):
                parsed_id = None
            if (parsed_id is not None and str(parsed_id) == operation_id):
                return _capture_result(
                    ok=False, reason="capture_backlog_quarantined",
                    op_id=operation_id)
            return _capture_result(ok=False, reason="capture-invalid-response")
        return payload
    if payload.get("error"):
        # Do not reflect raw hub/store error text into model context.  Scoped
        # authorization codes normally arrive through McpHttp as a typed
        # ``ok:false, reason=<code>`` result and were handled above.
        return _capture_result(ok=False, reason=refusal)
    result = payload.get("result")
    if allow_queued and result == "queued":
        operation_id = payload.get("op_id")
        try:
            parsed_id = uuid.UUID(operation_id) if isinstance(operation_id, str) else None
        except (ValueError, AttributeError, TypeError):
            parsed_id = None
        if (payload.get("ok") is True and parsed_id is not None
                and str(parsed_id) == operation_id):
            return _capture_result(ok=True, result="queued", op_id=str(parsed_id))
        return _capture_result(ok=False, reason="capture-invalid-response")
    memory_id = payload.get("id")
    if result in ("stored", "deduped") and isinstance(memory_id, str) \
            and memory_id:
        out = _capture_result(ok=True, id=memory_id, result=result)
    elif result == "quarantined" and memory_id is None:
        out = _capture_result(ok=True, id=None, result=result)
    else:
        return _capture_result(ok=False, reason="capture-invalid-response")
    if isinstance(payload.get("warnings"), list):
        out["warnings"] = payload["warnings"]
    if isinstance(payload.get("created_new"), bool):
        out["created_new"] = payload["created_new"]
    return out


def _capture_remote(*, content: str, type_: str, namespace: str,
                    session_id: str, tags: str, signal: str, taint: str,
                    expiry_class: str, inject_until: str) -> dict:
    """Write directly to the authorized hub; never degrade into local state."""
    from fleet.transport import DeadlineExecutor, McpHttp, resolve_deadline_s

    url = (os.environ.get("ZMEM_MCP_URL", "").strip()
           or os.environ.get("ZMEM_REMOTE_URL", "").strip())
    if not url:
        raise ValueError("MCP transport selected without a hub URL")
    client = McpHttp(url=url, executor=DeadlineExecutor(), token=None,
                     deadline_s=resolve_deadline_s())
    return client.add(
        content,
        type_=type_, namespace=namespace, signal=signal,
        # Provenance is host-owned.  The tool schema deliberately has no
        # source_ref argument, so a model cannot claim another session.
        source_ref="session:" + session_id,
        tags=tags, taint=taint,
        expiry_class=expiry_class or None,
        inject_until=inject_until or None,
    )


def _drain_capture_pipe(pipe, sink: bytearray, cap: int,
                        exceeded: threading.Event) -> None:
    """Read one child pipe to a finite byte cap, then close it."""
    try:
        while True:
            chunk = pipe.read(8192)
            if not chunk:
                return
            remaining = cap - len(sink)
            if remaining <= 0:
                exceeded.set()
                return
            sink.extend(chunk[:remaining])
            if len(chunk) > remaining:
                exceeded.set()
                return
    finally:
        try:
            pipe.close()
        except Exception:  # noqa: BLE001 - reader cleanup is best effort
            pass


def _capture_local(*, content: str, type_: str, namespace: str,
                   session_id: str, tags: str, signal: str, taint: str,
                   expiry_class: str, inject_until: str,
                   capture_op_id: str = "", capture_source_ts: str = "") -> dict:
    """Use the normal ``store.py add --capture-mode auto`` contract locally.

    This intentionally does not reimplement capture policy or dedup in the
    OpenCode adapter.  The CLI is the existing local writer: it owns redaction,
    quarantine, dedup, provenance validation, and the structured receipt.
    """
    store_py = os.path.join(_BRIDGE_PATH, "store.py")
    # Use store.py's stdin sentinel for every content payload.  This keeps
    # memory text out of Windows argv/process inspection and avoids argv caps
    # for otherwise-valid 32KiB+ captures.
    argv = [
        sys.executable, store_py, "add",
        f"--namespace={namespace}", "--type", type_,
        "--content", "-", "--signal", signal, "--taint", taint,
        "--source-ref", "session:" + session_id,
        "--capture-mode", "auto", "--json",
    ]
    if tags:
        argv += [f"--tags={tags}"]
    if expiry_class:
        argv += ["--expiry-class", expiry_class]
    if inject_until:
        argv += ["--inject-until", inject_until]
    if capture_op_id:
        argv += ["--capture-op-id", capture_op_id]
    if capture_source_ts:
        argv += ["--capture-source-ts", capture_source_ts]
    # store.py bounds persisted content; bridge input is independently capped
    # below.  Read each pipe on its own bounded reader so an invalid child
    # cannot deadlock on stderr or grow bridge memory without limit.  We do
    # not expose stderr because it can contain policy diagnostics about the
    # submitted content; the structured receipt is the public API.
    stdout = bytearray()
    stderr = bytearray()
    exceeded = threading.Event()

    try:
        # A private, bounded request has already entered this bridge.  Feeding
        # a TemporaryFile as stdin avoids an unbounded pipe-writer thread if
        # the child exits early, while still preserving store.py's normal
        # ``--content -`` contract.
        with tempfile.TemporaryFile(mode="w+b") as content_input:
            content_input.write(content.encode("utf-8"))
            content_input.seek(0)
            child = subprocess.Popen(
                argv, stdin=content_input, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=False,
            )
            failure = _wait_capture_child(child, stdout, stderr, exceeded)
    except OSError:
        return _capture_result(ok=False, reason="local-capture-spawn-failed")
    except UnicodeEncodeError:
        return _capture_result(ok=False, reason="invalid-capture-request")
    # Recheck AFTER pipe-reader joins: the final child chunk can overflow
    # after poll observes its exit, and an overflow must never look successful.
    if failure:
        return _capture_result(ok=False, reason=failure)
    if exceeded.is_set():
        return _capture_result(ok=False, reason="local-capture-output-too-large")
    if child.returncode is None:
        return _capture_result(ok=False, reason="local-capture-timeout")
    raw = bytes(stdout).decode("utf-8", errors="replace").strip()
    if child.returncode == 2:
        try:
            error_payload = json.loads(raw)
        except (TypeError, ValueError):
            error_payload = None
        normalized_error = _normalize_capture_response(
            error_payload, refusal="local-write-refused", allow_queued=True)
        if (normalized_error.get("reason") == "capture_backlog_quarantined"
                and capture_op_id
                and normalized_error.get("op_id") == capture_op_id):
            return normalized_error
        return _capture_result(ok=False, reason="local-capture-failed")
    if child.returncode != 0:
        return _capture_result(ok=False, reason="local-capture-failed")
    # A clean local CLI receipt includes ok=true even for the policy's
    # successful quarantine outcome, so preserve it verbatim.
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    normalized = _normalize_capture_response(
        payload, refusal="local-write-refused", allow_queued=True)
    if normalized.get("result") == "queued" and (
            not capture_op_id or normalized.get("op_id") != capture_op_id):
        return _capture_result(ok=False, reason="local-capture-invalid-response")
    if normalized.get("reason") == "capture-invalid-response":
        return _capture_result(ok=False, reason="local-capture-invalid-response")
    return normalized


def _wait_capture_child(child: subprocess.Popen, stdout: bytearray,
                        stderr: bytearray, exceeded: threading.Event) -> str:
    """Bounded completion for one local CLI writer and both output streams."""
    assert child.stdout is not None and child.stderr is not None
    readers = [
        threading.Thread(target=_drain_capture_pipe,
                         args=(child.stdout, stdout, LOCAL_CAPTURE_STDOUT_BYTES,
                               exceeded),
                         daemon=True),
        threading.Thread(target=_drain_capture_pipe,
                         args=(child.stderr, stderr, LOCAL_CAPTURE_STDERR_BYTES,
                               exceeded),
                         daemon=True),
    ]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + LOCAL_CAPTURE_TIMEOUT_S
    failure = ""
    while child.poll() is None:
        if exceeded.is_set():
            failure = "local-capture-output-too-large"
            child.kill()
            break
        if time.monotonic() >= deadline:
            failure = "local-capture-timeout"
            child.kill()
            break
        time.sleep(0.01)
    try:
        child.wait(timeout=1)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=1)
        failure = failure or "local-capture-timeout"
    for reader in readers:
        reader.join(timeout=1)
    if any(reader.is_alive() for reader in readers):
        for pipe in (child.stdout, child.stderr):
            try:
                pipe.close()
            except Exception:  # noqa: BLE001 - child has been reaped
                pass
        for reader in readers:
            reader.join(timeout=1)
        if any(reader.is_alive() for reader in readers):
            return "local-capture-reader-timeout"
    if failure:
        # The child has been killed and reaped; callers reject any partial
        # apparent-success JSON with this exact reason.
        return failure
    return ""


def run_capture_request(request: dict) -> dict:
    """Execute an explicit native OpenCode capture.

    A configured MCP endpoint is authoritative.  In particular an auth or
    network failure is returned as the hub transport receipt and never writes
    into the client's SQLite path.  Standalone OpenCode uses the ordinary local
    add path above.  Namespace authorization and hub provenance attribution
    remain server-owned on the remote leg.
    """
    try:
        session_id = str(request.get("session_id") or "").strip()
        if not session_id:
            return _capture_result(ok=False, reason="no-session")
        content = str(request.get("content") or "").strip()
        type_ = str(request.get("type") or "").strip()
        if not content or not type_:
            return _capture_result(ok=False, reason="invalid-capture-request")
        namespace = _resolve_namespace(request)
        tags = str(request.get("tags") or "").strip()
        signal = str(request.get("signal") or "none").strip()
        taint = str(request.get("taint") or "untrusted_tool").strip()
        if taint not in {"untrusted_tool", "untrusted_web"}:
            return _capture_result(ok=False, reason="invalid-taint")
        expiry_class = str(request.get("expiry_class") or "").strip()
        inject_until = str(request.get("inject_until") or "").strip()
        capture_op_id = str(request.get("capture_op_id") or "").strip()
        capture_source_ts = str(request.get("capture_source_ts") or "").strip()
        sys.path.insert(0, _BRIDGE_PATH)
        from fleet.transport import TransportMode, resolve_transport_mode
        mode, reason = resolve_transport_mode(os.environ)
        if mode is TransportMode.mcp:
            # Before the call: the hub refuses this name too, but the name is
            # then in its request (issue #758).
            from redaction import namespace_has_credential
            if namespace_has_credential(namespace):
                return _capture_result(ok=False, reason="namespace_secret_like")
            result = _capture_remote(
                content=content, type_=type_, namespace=namespace,
                session_id=session_id, tags=tags, signal=signal, taint=taint,
                expiry_class=expiry_class, inject_until=inject_until)
        elif mode is TransportMode.local:
            if request.get("capture_identity_unavailable") is True:
                # Keep explicit captures writable if the host cannot provide
                # verified identity. Without a verified key, custody is not
                # claimed and the ordinary automatic writer decides outcome.
                capture_op_id = ""
                capture_source_ts = ""
            if capture_op_id:
                try:
                    parsed_id = uuid.UUID(capture_op_id)
                except (ValueError, AttributeError, TypeError):
                    return _capture_result(ok=False, reason="invalid-capture-op-id")
                if str(parsed_id) != capture_op_id:
                    return _capture_result(ok=False, reason="invalid-capture-op-id")
                capture_op_id = str(parsed_id)
            if capture_source_ts:
                if not capture_op_id or re.fullmatch(
                        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z",
                        capture_source_ts) is None:
                    return _capture_result(ok=False, reason="invalid-capture-source-ts")
            result = _capture_local(
                content=content, type_=type_, namespace=namespace,
                session_id=session_id, tags=tags, signal=signal, taint=taint,
                expiry_class=expiry_class, inject_until=inject_until,
                capture_op_id=capture_op_id, capture_source_ts=capture_source_ts)
        else:
            return _capture_result(ok=False, reason="transport-unavailable:" + str(reason))
        return _normalize_capture_response(
            result, allow_queued=(mode is TransportMode.local))
    except Exception as exc:  # noqa: BLE001 - explicit writes report failure
        try:
            sys.stderr.write("[zmem-opencode] capture failure: %s\n" % (exc,))
        except Exception:  # noqa: BLE001
            pass
        return _capture_result(ok=False, reason="bridge-error")


def run_request(request: dict) -> dict:
    """Run one injection request through the #158 selector. Fail-open."""
    if request.get("operation") == "capture":
        return run_capture_request(request)
    budget = 1500  # safe default for the fail-open path
    try:
        # Cast inside the try (review R8/F-008): a hostile budget_tokens
        # ("abc", 1e999) must fail open into the empty envelope, not crash
        # the bridge before the guard can convert the failure.
        budget = _request_bound(request, "budget_tokens", 1500)
        moment = str(request.get("moment") or "")
        if moment not in PERMITTED_MOMENTS:
            raise ValueError("moment not permitted for opencode: %r"
                             % moment)
        session_id = str(request.get("session_id") or "").strip()
        if not session_id:
            raise ValueError("session_id is required (issue #66: an "
                             "unsessioned drive must not inject under a "
                             "shared identity)")
        query = str(request.get("query") or "")
        namespace = _resolve_namespace(request)
        limit = _request_bound(request, "limit", MCP_PREFETCH_LIMIT)
        global_limit = _request_bound(request, "global_limit",
                                      MCP_PREFETCH_GLOBAL_LIMIT)

        # Import only the transport selector before importing storelib.  That
        # ordering is the fleet boundary: remote mode must not even connect to
        # (and thereby create) a client-local SQLite database.
        sys.path.insert(0, _BRIDGE_PATH)
        from fleet.transport import TransportMode, resolve_transport_mode
        mode, _reason = resolve_transport_mode(os.environ)
        if mode is TransportMode.mcp and request.get("explicit") is True:
            envelope = _recall_remote(
                query=query,
                namespace=namespace,
                limit=limit,
                global_limit=(None if request.get("global_limit") in (None, "")
                              else global_limit),
                budget_tokens=budget,
            )
        elif mode is TransportMode.mcp:
            envelope = _prefetch_remote(
                query=query,
                namespace=namespace,
                session_id=session_id,
                moment=moment,
                limit=limit,
                global_limit=global_limit,
                budget_tokens=budget,
                reserve=request.get("reserve") is True,
            )
        elif mode is TransportMode.local:
            import storelib  # noqa: PLC0415 - local path only

            conn = storelib.connect()
            try:
                envelope = storelib.select_and_budget_for_injection(
                    conn,
                    query=query,
                    namespace=namespace,
                    moment=moment,
                    session_id=session_id,
                    lane=None,  # opencode is not a permitted injection lane
                    limit=limit,
                    global_limit=global_limit,
                    budget_tokens=budget,
                    no_telemetry=True,
                )
            finally:
                conn.close()
        else:
            raise RuntimeError("OpenCode transport unavailable: %s" % _reason)
        # Optional selector keys ride along (injection_risk,
        # candidate_lanes, budget_note); `excluded` is [] when empty by the
        # selector's own contract. Normalize the one optional that may be
        # absent so consumers never KeyError on it.
        envelope.setdefault("excluded", [])
        return envelope
    except Exception as exc:  # noqa: BLE001 - fail open, never throw
        try:
            sys.stderr.write("[zmem-opencode] bridge failure: %s\n" % (exc,))
        except Exception:  # noqa: BLE001 - diagnostic is best-effort
            pass
        return empty_envelope("bridge-error", budget)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError("request exceeds bridge input limit")
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("[zmem-opencode] bridge stdin failure: %s\n" % (exc,))
        out = empty_envelope("bridge-error", 1500)
    else:
        try:
            request = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(request, dict):
                raise ValueError("request must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("[zmem-opencode] bridge decode failure: %s\n"
                             % (exc,))
            out = empty_envelope("bridge-error", 1500)
        else:
            out = run_request(request)
    payload = json.dumps(out, ensure_ascii=False) + "\n"
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  newline="\n")
    sys.stdout.write(payload)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
