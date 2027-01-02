"""Bounded preview pages for interactive memory reads.

Callers own authorization, the read transaction, stable ordering, and the
construction of the eligible candidate stream. A cursor describes a position
in that stream; it never grants access to any row.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import time
from typing import Any, Callable, Iterable, Mapping


CURSOR_VERSION = 1
CURSOR_LIFETIME_SECONDS = 15 * 60
MAX_CURSOR_BYTES = 4096
MIN_EPOCH_SECONDS = -62135596800
MAX_EPOCH_SECONDS = 253402300799


@dataclass(frozen=True)
class BudgetOptions:
    """The page controls chosen by the caller."""

    limit: int
    max_total_rows: int
    max_response_bytes: int
    max_render_tokens: int
    ids_only: bool = False
    cursor: str | None = None


class BudgetError(ValueError):
    """A stable, bounded public error from the preview paging contract."""

    def __init__(self, code: str, *, action: str | None = None,
                 minimum_required_bytes: int | None = None,
                 minimum_required_tokens: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.action = action
        self.minimum_required_bytes = minimum_required_bytes
        self.minimum_required_tokens = minimum_required_tokens

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {"code": self.code}
        if self.action is not None:
            result["action"] = self.action
        if self.minimum_required_bytes is not None:
            result["minimum_required_bytes"] = self.minimum_required_bytes
        if self.minimum_required_tokens is not None:
            result["minimum_required_tokens"] = self.minimum_required_tokens
        return result


def current_time() -> float:
    """Use the existing test clock when configured, else the wall clock."""
    value = os.environ.get("ZMEM_TEST_NOW", "").strip()
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (ValueError, OverflowError):
            pass
    return time.time()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _is_epoch(value: Any) -> bool:
    # Compare before converting to float: attacker-supplied JSON integers can
    # be too large for math.isfinite to convert without OverflowError.
    return (type(value) in (int, float)
            and MIN_EPOCH_SECONDS <= value <= MAX_EPOCH_SECONDS
            and math.isfinite(value))


def _invalid_cursor() -> BudgetError:
    return BudgetError("invalid_cursor")


def _stale_cursor() -> BudgetError:
    return BudgetError("stale_cursor", action="restart")


def decode_cursor(cursor: str | None, *, operation: str, scope: Any,
                  identity: Any, now: float) -> dict[str, Any] | None:
    """Validate cursor framing and scope before re-running a selection.

    The returned ranking time must be used to reconstruct the same ranking.
    The lifetime applies to unmodified issued cursors. This unsigned token is
    a consistency hint and provides neither authorization nor replay protection.
    Authorization still has to be checked on every request. A caller must use
    a persistent store identity that cannot alias a replacement store.
    """
    if not _is_epoch(now):
        raise ValueError("now must be a finite epoch timestamp")
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_BYTES:
        raise _invalid_cursor()
    try:
        encoded = cursor.encode("ascii")
        raw = base64.b64decode(encoded + b"=" * (-len(encoded) % 4),
                               altchars=b"-_", validate=True)
        if len(raw) > MAX_CURSOR_BYTES:
            raise ValueError("cursor too large")
        data = json.loads(raw.decode("utf-8"))
        canonical_token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        if canonical_token != cursor or _canonical(data) != raw:
            raise ValueError("non-canonical cursor")
    except (UnicodeError, ValueError, TypeError, binascii.Error, RecursionError):
        raise _invalid_cursor() from None
    if not isinstance(data, list) or len(data) != 7:
        raise _invalid_cursor()
    version, binding, revision, position, boundary, ranked_at, issued_at = data
    if (type(version) is not int or version != CURSOR_VERSION
            or not _is_digest(binding) or not _is_digest(revision)
            or type(position) is not int or position <= 0
            or not isinstance(boundary, str) or not boundary
            or not _is_epoch(ranked_at) or not _is_epoch(issued_at)
            or ranked_at > issued_at
            or issued_at - ranked_at > CURSOR_LIFETIME_SECONDS):
        raise _invalid_cursor()
    if (binding != _fingerprint([operation, scope, identity])
            or issued_at > now or now - issued_at >= CURSOR_LIFETIME_SECONDS):
        raise _stale_cursor()
    return {"revision": revision, "position": position, "boundary": boundary,
            "ranking_time": ranked_at, "issued_at": issued_at}


def _is_digest(value: Any) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(char in "0123456789abcdef" for char in value))


def _encode_cursor(*, operation: str, scope: Any, identity: Any,
                   revision: str, position: int, boundary: str,
                   ranking_time: float, issued_at: float) -> str:
    # The version defines the tuple positions. Combining the operation,
    # scope and identity into one digest keeps the cursor inside small pages.
    data = [CURSOR_VERSION, _fingerprint([operation, scope, identity]), revision,
            position, boundary, ranking_time, issued_at]
    encoded = base64.urlsafe_b64encode(_canonical(data)).decode("ascii").rstrip("=")
    if len(encoded) > MAX_CURSOR_BYTES:
        raise ValueError("cursor boundary is too large")
    return encoded


def cli_response_bytes(payload: Mapping[str, Any]) -> bytes:
    """Encode exactly the opted-in CLI response, including its LF ending."""
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            + "\n").encode("utf-8")


def _cli_bytes(payload: Mapping[str, Any]) -> int:
    return len(cli_response_bytes(payload))


def mcp_response_bytes(payload: Mapping[str, Any]) -> bytes:
    """Serialize the complete SDK tool result used for an MCP dictionary."""
    from mcp.types import CallToolResult, TextContent
    from pydantic_core import to_json

    value = dict(payload)
    rendered = to_json(value, fallback=str, indent=2).decode("utf-8")
    return CallToolResult(
        content=[TextContent(type="text", text=rendered)],
        structuredContent=value,
    ).model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")


def _row_text(row: Mapping[str, Any]) -> str:
    # Match the existing documented four-characters-per-token estimator. The
    # page renderer includes visible content and source provenance in its cost.
    pieces = (row.get("content"), row.get("preview"), row.get("source_ref"))
    text = "\n".join(part for part in pieces if isinstance(part, str) and part)
    diagnostics = {key: row[key] for key in ("support", "provenance") if key in row}
    return text + ("\n" + json.dumps(diagnostics, ensure_ascii=False) if diagnostics else "")


def _project(row: Mapping[str, Any], ids_only: bool) -> dict[str, Any]:
    if not ids_only:
        return dict(row)
    return {
        "id": row["id"],
        "evidence_available": bool(row.get("evidence_available", False)),
    }


def render_page(rows: Iterable[Mapping[str, Any]], options: BudgetOptions, *,
                operation: str, scope: Any, identity: Any, now: float,
                ranking_time: float | None = None,
                measure: Callable[[Mapping[str, Any]], int | bytes] | None = None,
                diagnostics: Mapping[str, Any] | Callable[
                    [list[dict[str, Any]], int], Mapping[str, Any]] | None = None
                ) -> dict[str, Any]:
    """Return a preview from an in-memory candidate window."""
    candidates = tuple(dict(row) for row in rows)
    return render_page_stream(
        lambda: iter(candidates), options, operation=operation, scope=scope,
        identity=identity, now=now, ranking_time=ranking_time, measure=measure,
        diagnostics=diagnostics,
    )


def render_page_stream(
    rows_factory: Callable[[], Iterable[Mapping[str, Any]]],
    options: BudgetOptions, *, operation: str, scope: Any, identity: Any,
    now: float, ranking_time: float | None = None,
    measure: Callable[[Mapping[str, Any]], int | bytes] | None = None,
    seek_factory: Callable[[Mapping[str, Any] | None], Iterable[Mapping[str, Any]]] | None = None,
    diagnostics: Mapping[str, Any] | Callable[
        [list[dict[str, Any]], int], Mapping[str, Any]] | None = None,
    sliding: bool = False,
) -> dict[str, Any]:
    """Hash and page an authorized window under one consistent read snapshot.

    Both factory calls must return the identical eligible unique-ID ordering.
    Only the bounded page is retained. The caller owns authorization, stable
    ordering, durable identity, and the snapshot across both passes. Optional
    seek_factory resumes strictly after the supplied boundary row via an index.
    ``sliding`` renews the cursor lifetime on each page, for streams whose
    ordering does not depend on the ranking clock.
    ``diagnostics`` can be a function of the rows of a page and of the place
    where the page ends. Each page is then measured with its own diagnostics.
    """
    if not isinstance(options, BudgetOptions):
        raise TypeError("options must be BudgetOptions")
    for value in (options.limit, options.max_total_rows,
                  options.max_response_bytes, options.max_render_tokens):
        if type(value) is not int or value <= 0:
            raise BudgetError("invalid_budget", minimum_required_bytes=1)
    if not isinstance(operation, str) or not operation:
        raise ValueError("operation must be a nonempty string")
    if identity is None or identity == "":
        raise ValueError("a nonempty stable store identity is required")
    if not _is_epoch(now):
        raise ValueError("now must be a finite epoch timestamp")

    if ranking_time is not None and not _is_epoch(ranking_time):
        raise ValueError("ranking_time must be a finite epoch timestamp")

    cursor = decode_cursor(options.cursor, operation=operation, scope=scope,
                           identity=identity, now=now)
    if cursor is not None and not sliding:
        pinned_time = float(cursor["ranking_time"])
        if ranking_time is not None and float(ranking_time) != pinned_time:
            raise _stale_cursor()
        issued_at = float(cursor["issued_at"])
    else:
        pinned_time = float(now if ranking_time is None else ranking_time)
        issued_at = float(now)
    if (not _is_epoch(pinned_time) or pinned_time > issued_at
            or issued_at - pinned_time > CURSOR_LIFETIME_SECONDS):
        raise ValueError("ranking_time must be a plausible issuance clock")

    digest = hashlib.sha256()
    header = _canonical({"operation": operation, "scope": scope, "identity": identity})
    digest.update(len(header).to_bytes(8, "big"))
    digest.update(header)
    total = 0
    boundary = None
    boundary_row = None
    for source in rows_factory():
        row = dict(source)
        mid = row.get("id")
        if not isinstance(mid, str) or not mid:
            raise ValueError("every candidate must have a nonempty string id")
        encoded = _canonical(row)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        total += 1
        if cursor is not None and total == cursor["position"]:
            boundary = mid
            boundary_row = row
    revision = digest.hexdigest()
    start = 0
    if cursor is not None:
        start = cursor["position"]
        if (cursor["revision"] != revision or start > total
                or boundary != cursor["boundary"]):
            raise _stale_cursor()

    measure_payload = measure or _cli_bytes
    # The built-in wire encoders serialize mappings compositionally: the
    # envelope metadata, each result item, and the result-list separator have
    # independent byte costs. Calibrate the separator from the actual encoder
    # on the first pair so SDK formatting changes do not invalidate the count.
    # Arbitrary measurement callbacks may be non-additive and retain the exact
    # full-prefix path below.
    additive_wire = (measure is None or measure is _cli_bytes
                     or measure is mcp_response_bytes)

    def size(payload: Mapping[str, Any]) -> int:
        measured = measure_payload(payload)
        if isinstance(measured, bytes):
            return len(measured)
        if type(measured) is not int or measured < 0:
            raise ValueError("measure must return bytes or a nonnegative byte count")
        return measured

    selected: list[dict[str, Any]] = []
    selected_ids: list[str] = []
    selected_delta_sum = 0
    separator_delta: int | None = None

    def envelope(proposed: list[dict[str, Any]], end: int,
                 final_id: str | None) -> dict[str, Any]:
        next_cursor = None
        if end < total and final_id is not None:
            next_cursor = _encode_cursor(
                operation=operation, scope=scope, identity=identity,
                revision=revision, position=end, boundary=final_id,
                ranking_time=pinned_time, issued_at=issued_at,
            )
        result = {
            "results": proposed,
            "revision": revision,
            "omitted_count": total - end,
            "next_cursor": next_cursor,
        }
        if report is not None:
            result["diagnostics"] = report
        return result

    def describe(rows: list[dict[str, Any]], end: int) -> tuple[Any, int]:
        value = diagnostics(rows, end) if callable(diagnostics) else diagnostics
        return value, 0 if value is None else len(json.dumps(value, ensure_ascii=False))

    primary_count = 0
    fitting = 0
    proposed_accepted_size = 0
    report, report_characters = describe([], start)
    row_characters = fitting_characters = 0
    minimum = None
    minimum_tokens = None
    page_rows = seek_factory(boundary_row) if seek_factory is not None else rows_factory()
    for index, source in enumerate(page_rows):
        if seek_factory is None and index < start:
            continue
        if len(selected) >= options.max_total_rows:
            break
        row = dict(source)
        mid = row.get("id")
        if not isinstance(mid, str) or not mid:
            raise ValueError("every candidate must have a nonempty string id")
        # Linked/unfolded evidence accompanies a primary row but must not use
        # one of the caller's primary slots.
        is_primary = "link_relation" not in row and "unfold_of" not in row
        if is_primary and primary_count >= options.limit:
            break
        projected = _project(row, options.ids_only)
        text = _row_text(projected)
        proposed_end = start + len(selected) + 1
        if callable(diagnostics):
            report, report_characters = describe([*selected, projected], proposed_end)
        row_characters += len(text) + bool(selected)
        token_count = (report_characters + row_characters) // 4
        if additive_wire:
            base_size = size(envelope([], proposed_end, mid))
            row_size = size(envelope([projected], proposed_end, mid))
            row_delta = row_size - base_size
            if selected and separator_delta is None:
                first_size = size(envelope([selected[0]], proposed_end, mid))
                pair_size = size(envelope([selected[0], projected], proposed_end, mid))
                first_delta = first_size - base_size
                separator_delta = pair_size - base_size - first_delta - row_delta
            proposed_size = (base_size + selected_delta_sum + row_delta
                             + len(selected) * (separator_delta or 0))
        else:
            proposed_size = size(envelope([*selected, projected], proposed_end, mid))
        if not selected:
            if proposed_size > options.max_response_bytes:
                minimum = proposed_size
            if token_count > options.max_render_tokens:
                minimum_tokens = token_count
        fits = (token_count <= options.max_render_tokens
                and proposed_size <= options.max_response_bytes)
        # A page with more rows can have shorter diagnostics of its own.
        if not fits and not callable(diagnostics):
            break
        selected.append(projected)
        selected_ids.append(mid)
        if fits:
            fitting = len(selected)
            fitting_characters = row_characters
            proposed_accepted_size = proposed_size
        if additive_wire:
            selected_delta_sum += row_delta
        primary_count += int(is_primary)

    del selected[fitting:], selected_ids[fitting:]
    end = start + len(selected)
    if callable(diagnostics):
        report, report_characters = describe(selected, end)
    rendered_characters = report_characters + fitting_characters
    result = envelope(selected, end, selected_ids[-1] if selected_ids else None)
    if end == start and start < total:
        raise BudgetError("minimum_budget", action="increase_budget_or_use_ids_only",
                          minimum_required_bytes=minimum,
                          minimum_required_tokens=minimum_tokens)
    final_size = size(result)
    if rendered_characters // 4 > options.max_render_tokens:
        raise BudgetError("minimum_budget", action="increase_budget_or_use_ids_only",
                          minimum_required_tokens=rendered_characters // 4)
    if additive_wire and selected and final_size != proposed_accepted_size:
        # If an SDK changes its list formatting, keep exact prefix semantics.
        return render_page_stream(
            rows_factory, options, operation=operation, scope=scope,
            identity=identity, now=now, ranking_time=ranking_time,
            measure=size, seek_factory=seek_factory, diagnostics=diagnostics,
            sliding=sliding,
        )
    if final_size > options.max_response_bytes:
        raise BudgetError("minimum_budget", action="increase_budget_or_use_ids_only",
                          minimum_required_bytes=final_size)
    return result
