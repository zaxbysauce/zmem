from __future__ import annotations

import argparse
import calendar
import contextlib
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
from storelib import generation as _store_generation
import struct
import subprocess
import sys
import time
import unicodedata
import uuid
import glob
from datetime import datetime, timezone
from pathlib import Path

try:
    import embed_profiles as _profiles
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    import embed_profiles as _profiles  # type: ignore

from storelib.entity import link_memory_entities, relink_memory, split_tag_tokens
from storelib.links import TRUST_DELTA_SUPPORTS, adjust_trust, generate_links_on_write
from storelib.path_pattern import has_column, normalize_pattern, usable_pattern
from storelib.prepared_embedding import (
    PreparedEmbedding, VectorPreparationUnavailable, prepare_embedding,
    prepare_nested_embedding,
)
from storelib.state_expiry import (
    STATE_EXPIRY_CLASSES,
    compute_inject_until,
    state_expiry_days,
    validate_inject_until,
)


def _resolve_expiry(
    type_: str, expiry_class: str | None, inject_until: str | None, tx_now: str
) -> tuple[str | None, str | None]:
    """Validate the v15 (#173) state-expiry arguments and compute the row pair.

    Returns ``(expiry_class, inject_until)`` to store in the `memory_expiry`
    side table, or ``(None, None)`` when the row is not a `state` row. Raises
    the contract's exact `ValueError` strings BEFORE the first `INSERT`, so a
    refused write never leaves a partial row. This is the only writer-level
    type-conditional validation on this path (probe-verified: `add_memory`
    itself does no `ALLOWED_TYPES` check).
    """
    if type_ == "state":
        if expiry_class is None:
            raise ValueError("state memories require expiry_class")
        if expiry_class not in STATE_EXPIRY_CLASSES:
            state_expiry_days(expiry_class)  # raises the exact class error
        if inject_until is None:
            return expiry_class, compute_inject_until(expiry_class, now=tx_now)
        return expiry_class, validate_inject_until(inject_until)
    if expiry_class is not None or inject_until is not None:
        raise ValueError("non-state memories cannot set expiry_class or inject_until")
    return None, None


def deadline_passed(inject_until: str | None, tx_now: str) -> bool:
    """Recall's expiry rule: no deadline means live, an unreadable one is over."""
    return bool(inject_until) and (
        _parse_iso_to_epoch(inject_until) <= _parse_iso_to_epoch(tx_now))


def _expired_state_row(conn: sqlite3.Connection, memory_id: str, tx_now: str) -> bool:
    """True for a state row that recall withholds because its deadline passed."""
    row = conn.execute(
        "SELECT e.inject_until FROM memory m JOIN memory_expiry e ON e.memory_id=m.id "
        "WHERE m.id=? AND m.type='state'", (memory_id,)).fetchone()
    return row is not None and deadline_passed(row[0], tx_now)


def _renew_expired_keeper(conn: sqlite3.Connection, memory_id: str, *,
                          expiry_class: str | None, inject_until: str | None,
                          tx_now: str) -> bool:
    """Give an expired state keeper the live deadline of an equal incoming fact.

    A keeper that is still active keeps its own deadline (issue #173).
    """
    if (inject_until is None
            or _parse_iso_to_epoch(inject_until) <= _parse_iso_to_epoch(tx_now)
            or not _expired_state_row(conn, memory_id, tx_now)):
        return False
    conn.execute(
        "INSERT OR REPLACE INTO memory_expiry (memory_id, inject_until, expiry_class) "
        "VALUES (?,?,?)", (memory_id, inject_until, expiry_class))
    return True


def carry_feedback(conn: sqlite3.Connection, old, successor: str) -> None:
    """Keep the trust and the usage history of a row on its renewed copy.

    `consolidate` reads the exposure counters: with a zero, `--prune` would take
    a fact that was used for one that nobody ever saw. A count and its time go
    together, because prune never takes a surfaced row without a time.
    """
    conn.execute(
        "UPDATE memory SET trust_score=MIN(trust_score, ?), applied_count=?, "
        "violated_count=?, retrieval_count=?, last_retrieved=?, surfaced_count=?, "
        "last_surfaced=? WHERE id=?",
        (old["trust_score"], old["applied_count"], old["violated_count"],
         old["retrieval_count"], old["last_retrieved"], old["surfaced_count"],
         old["last_surfaced"], successor))


def _clear_expiry(conn: sqlite3.Connection, memory_id: str) -> None:
    """Drop the side-table row for a memory being tombstoned/absorbed.

    Part of the #173 defect-class guardrail: EVERY writer that tombstones or
    hard-removes a memory row calls this in the SAME transaction so a
    `memory_expiry` row can never outlive its parent. `memory_vec` cleanup
    stays separate (different lifecycle).
    """
    conn.execute("DELETE FROM memory_expiry WHERE memory_id=?", (memory_id,))


def _resolve_occurrence(
    type_: str,
    occurred_start: str,
    occurred_end: str,
    mentioned_at: str,
    tx_now: str,
) -> tuple[str, str, str] | None:
    """Validate the v17 (#178) event-occurrence arguments.

    Returns the canonical ``(occurred_start, occurred_end, mentioned_at)``
    triple for the `memory_occurrence` side table, or ``None`` for a
    non-event row. Event rows require both occurrence endpoints; the
    endpoints are normalized and clamped through ``temporal.clamp_range``
    with the writer's ``tx_now`` as the prompt timestamp; ``occurred_end``
    must exceed ``occurred_start``; an empty ``mentioned_at`` defaults to
    ``tx_now``. Any non-event row carrying a non-empty occurrence field
    raises the contract's exact ValueError BEFORE the first INSERT, so a
    refused write never leaves a partial row (the #173 discipline).
    """
    from storelib import temporal as _temporal

    if type_ != "event":
        if occurred_start or occurred_end or mentioned_at:
            raise ValueError("occurrence fields require type=event")
        return None
    if not occurred_start or not occurred_end:
        raise ValueError(
            "event memories require occurred_start and occurred_end"
        )
    clamped_start, clamped_end = _temporal.clamp_range(
        occurred_start, occurred_end, prompt_timestamp=tx_now)
    if not clamped_start or not clamped_end:
        raise ValueError(
            "event occurrence range is malformed, inverted, or outside the "
            "temporal window"
        )
    # v18 (#178 review CL2-10): the clamp bounds the temporal window, but at
    # WRITE time it silently rewrote the caller's stated date — an event
    # stated as 2015 stored occurred_start = prompt - 3650d. Keep the clamp
    # (the issue mandates it) but never let a stored value differ from the
    # supplied one without saying so.
    if clamped_start != occurred_start or clamped_end != occurred_end:
        print(
            "[zmem] notice: occurrence endpoints clamped to the temporal "
            f"window ({occurred_start}..{occurred_end} -> "
            f"{clamped_start}..{clamped_end})",
            file=sys.stderr,
        )
    mentioned_eff = mentioned_at.strip() or tx_now
    # Design 3 (issue #178): normalize mentioned_at to canonical UTC via the
    # parse/format pair — clamp_range(x, x) always collapses (end <= start on
    # equal endpoints) so it can never canonicalize a single instant.
    mentioned_parsed = _temporal._parse_ts(mentioned_eff)
    if mentioned_parsed is None:
        raise ValueError(
            "event mentioned_at must be canonical UTC "
            "(YYYY-MM-DDTHH:MM:SSZ)"
        )
    mentioned_eff = _temporal._fmt(mentioned_parsed)
    return (clamped_start, clamped_end, mentioned_eff)


def _clear_occurrence(conn: sqlite3.Connection, memory_id: str) -> None:
    """Drop the v17 occurrence row for a GENERATED row being tombstoned.

    Two-tier law (issue #389): called ONLY by generated-row tombstone
    writers — organize's stale summaries and the entity reconcile merge —
    which keep same-transaction cleanup. User-event tombstones (update /
    supersede / consolidate-absorb) RETAIN the occurrence row per issue
    #389 (as-of recall surfaces it inside the tombstoned row's validity
    window); hard deletes (purge / import-store) still remove it through
    purge._ID_SIDE_TABLES.
    """
    conn.execute(
        "DELETE FROM memory_occurrence WHERE memory_id=?", (memory_id,))


def _resolve_update_expiry(
    type_eff: str,
    expiry_class: str | None,
    inject_until: str | None,
    old_expiry: sqlite3.Row | None,
    tx_now: str,
) -> tuple[str | None, str | None]:
    """Resolve the v15 (#173) side-table pair for an `update_memory` replacement.

    ``old_expiry`` is the OLD row's ``memory_expiry`` record (``None`` when it
    had none). The transition matrix (AC7):

    - non-state result with either expiry flag set → refuse (exact contract
      string).
    - non-state result with neither flag → ``(None, None)`` (the caller's
      tombstone cleanup already removed any old side row).
    - state result, no flags: inherit the old class+timestamp unchanged.
      A state→state update whose old live row has NO ``memory_expiry`` record
      raises the contract's exact
      ``ValueError("state memories require an existing memory_expiry row")``
      before the tombstone (issue #173 Execution step 10 lists this string
      among "the direct writer messages are exact"; there is nothing to
      inherit, and silently inventing a class would change the row's expiry
      without the caller asking).
    - state result, only ``expiry_class``: inherit no timestamp, resupply the
      class TTL from the single transaction timestamp. A missing old side row
      is fine here — the caller supplied the class, so there is something to
      write (same rule as the non-state→state transition).
    - state result, only ``inject_until``: inherit the old class, replace the
      timestamp. With no old side row there is no class to inherit, so the
      contract's ``state memories require expiry_class`` applies.
    - state result, both: replace both (no old row needed); the supplied class
      is still validated against `STATE_EXPIRY_CLASSES` before use, so an
      explicit timestamp cannot smuggle an unknown class past the TTL path.
    """
    if type_eff == "state":
        if expiry_class is None and inject_until is None:
            if old_expiry is None:
                raise ValueError("state memories require an existing memory_expiry row")
            return old_expiry["expiry_class"], old_expiry["inject_until"]
        if expiry_class is None:
            # inject_until only: inherit the old class.
            if old_expiry is None:
                raise ValueError("state memories require expiry_class")
            return (
                old_expiry["expiry_class"],
                validate_inject_until(inject_until),
            )
        # expiry_class supplied (with or without inject_until). The membership
        # check must run even when `inject_until` bypasses TTL calculation —
        # otherwise an explicit timestamp smuggles an unknown class straight
        # into memory_expiry (issue #173 Execution step 10: a state-to-state
        # update with a bad class raises the same exact message as an add).
        if expiry_class not in STATE_EXPIRY_CLASSES:
            state_expiry_days(expiry_class)  # raises the exact class error
        if inject_until is None:
            return expiry_class, compute_inject_until(expiry_class, now=tx_now)
        return expiry_class, validate_inject_until(inject_until)
    if expiry_class is not None or inject_until is not None:
        raise ValueError("non-state memories cannot set expiry_class or inject_until")
    return None, None


def _link_threshold_now() -> float:
    """Live link threshold for stdout notes (PRR-009): write.py's by-value
    LINK_THRESHOLD import is a load-time snapshot that env refresh does not
    update (only storelib.links.LINK_THRESHOLD is refreshed); read the owning
    module at call time so the printed value matches the one generation
    actually used."""
    from storelib import links as _links_live
    return _links_live.LINK_THRESHOLD
from storelib.schema import CAPTURE_MODES, GLOBAL_NAMESPACE, MAX_CONTENT_CHARS, PROMPT_INJECTION_PATTERNS, SIGNAL_CONFIDENCE, TRUST_VIOLATION_FLOOR_DROP, _clear_content_norm_dirty, _commit, _embeddings, _env_float, _normalize_content, _parse_iso_to_epoch, _vec_knn_in_namespace, now_iso

_degraded_embedding_warned = False

# Shared host adapter: path resolution, local-FS safety guard, perms, retry.
# Imported with a safe inline fallback so store.py still runs (with the old,
# pre-Phase-1 resolution chain) if host.py is somehow missing from the checkout.
try:
    import host as _host
except ImportError:
    try:
        sys.path.insert(0, os.path.dirname(__file__))
        import host as _host
    except ImportError:
        _host = None

# Shared single source of truth for the schema version constant AND the
# write-path constants (content cap, allowed type/signal enums). doctor.py and
# the Hermes provider surfaces import the SAME values from schema_meta so they
# can never drift (a stale doctor-side schema copy once made every healthy store
# fail the schema gate — #36 M11; #37 L7/L8 logged the same drift on the content
# cap and signal enum across the MCP/Hermes paths).
# Dependency-free and side-effect-free; resolved from this directory like `host`.
try:
    from schema_meta import (  # noqa: F401
        SUPPORTED_SCHEMA_VERSION,
        SCHEMA_VERSION_KEY,
        MAX_CONTENT_CHARS,
        ALLOWED_TYPES,
        ALLOWED_SIGNALS,
        ALLOWED_TAINTS,
        TAINT_RANK,
        TAINT_TRUSTED_SIGNALS,
        ENTITY_CARD_WATERMARK_PREFIX,
        has_namespace_control,
        is_valid_namespace,
        validate_taint,
        worse_taint,
    )
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    from schema_meta import (  # type: ignore # noqa: F401
        SUPPORTED_SCHEMA_VERSION,
        SCHEMA_VERSION_KEY,
        MAX_CONTENT_CHARS,
        ALLOWED_TYPES,
        ALLOWED_SIGNALS,
        ALLOWED_TAINTS,
        TAINT_RANK,
        TAINT_TRUSTED_SIGNALS,
        ENTITY_CARD_WATERMARK_PREFIX,
        has_namespace_control,
        is_valid_namespace,
        validate_taint,
        worse_taint,
    )

# Host-agnostic correction-pattern engine (issue #46). Pure text library, no
# store I/O, stdlib-only. Resolved from this directory like `host`/`schema_meta`.
try:
    from corrections import detect_patterns as _detect_patterns  # noqa: F401
    from corrections import extract_user_messages as _extract_user_messages  # noqa: F401
    from corrections import classify_error_type as _classify_error_type  # noqa: F401
    from corrections import aggregate_errors as _aggregate_errors  # noqa: F401
    from corrections import SAMPLE_EXTRACT_LIMIT as _SAMPLE_EXTRACT_LIMIT  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(__file__))
    from corrections import detect_patterns as _detect_patterns  # type: ignore # noqa: F401
    from corrections import extract_user_messages as _extract_user_messages  # type: ignore # noqa: F401
    from corrections import classify_error_type as _classify_error_type  # type: ignore # noqa: F401
    from corrections import aggregate_errors as _aggregate_errors  # type: ignore # noqa: F401
    from corrections import SAMPLE_EXTRACT_LIMIT as _SAMPLE_EXTRACT_LIMIT  # type: ignore # noqa: F401

# Dependency-free secret policy shared by store writes, capture sidecars, and
# the live-correction queue.
try:
    from redaction import (  # noqa: F401
        SECRET_CREDENTIAL_PATTERNS,
        SECRET_COMMAND_PATTERNS,
        SECRET_PATTERNS,
        SECRET_REFUSAL_PATTERNS,
        _GENERIC_PATTERNS,
        is_identifier_context_match,
        redact_secret_like_text as _shared_redact_secret_like_text,
    )
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from redaction import (  # type: ignore # noqa: F401
        SECRET_CREDENTIAL_PATTERNS,
        SECRET_COMMAND_PATTERNS,
        SECRET_PATTERNS,
        SECRET_REFUSAL_PATTERNS,
        _GENERIC_PATTERNS,
        is_identifier_context_match,
        redact_secret_like_text as _shared_redact_secret_like_text,
    )


def _warn_fake_active_once() -> None:
    """Issue #63 review round C4 / approved-plan D: operator-guard banner on
    WRITE surfaces when ZMEM_EMBED_PROFILE=fake is active. The embeddings
    module owns the once-per-process state; passive hook read paths stay
    quiet because only writers call this."""
    if _embeddings is not None:
        try:
            _embeddings.warn_fake_active()
        except Exception:
            pass




class AutoCaptureRuntimeError(RuntimeError):
    """PRR-001 (issue #77 round 2): secret-like content that capture_mode=
    auto could NOT safely redact — raised instead of a bare RuntimeError so
    synthesized-write callers (organize) can skip-and-log precisely this
    case without catching unrelated RuntimeErrors. Subclasses RuntimeError
    for backward compatibility with existing ``except RuntimeError`` guards."""


class CapturePolicyRefusal(ValueError):
    """Automatic capture could not safely preserve the record contract.

    Issue #180: carries a stable machine reason (``.reason``) plus the exact
    human message (``.message``, passed to ValueError) — callers branch on
    ``reason`` without parsing prose. Capture-policy refusals are constructed
    with the canonical message ``capture refused: <reason>``; namespace
    validation refusals ride the same type with their own prose message and
    a ``namespace_*`` reason label.
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        self.message = message
        super().__init__(message)


# Stable refusal-reason labels (issue #180). Auto-mode refusals with these
# reasons are QUARANTINEABLE: the importer that caught them appends the
# original row to the quarantine JSONL instead of silently dropping it.
REASON_SOURCE_REF_SECRET_LIKE = "source_ref_secret_like"
REASON_UNREDACTABLE_SECRET = "unredactable_secret"
REASON_SOURCE_REF_UNSAFE_PATH = "source_ref_unsafe_path"
QUARANTINE_REASONS = frozenset({
    REASON_SOURCE_REF_SECRET_LIKE,
    REASON_UNREDACTABLE_SECRET,
    REASON_SOURCE_REF_UNSAFE_PATH,
})


def _capture_refusal(reason: str) -> CapturePolicyRefusal:
    """Build a capture-policy refusal with the canonical message form."""
    return CapturePolicyRefusal(reason, f"capture refused: {reason}")


def is_blank_write_content(content: str) -> bool:
    """Recognize whitespace and format-only input without changing its bytes."""
    return not content or all(
        char.isspace() or unicodedata.category(char) == "Cf" for char in content
    )


def validate_write_content(content: str) -> None:
    if is_blank_write_content(content):
        raise ValueError(
            "refusing write: content is empty. Pass text with --content "
            "or use --content - to read it from stdin."
        )


class ContentTooLarge(ValueError):
    """Content exceeds MAX_CONTENT_CHARS. A dedicated subclass (rather than a
    bare ValueError) so the CLI dispatch can catch it SPECIFICALLY — a broad
    ``except ValueError`` would also swallow unrelated ValueErrors such as
    UnicodeEncodeError (a ValueError subclass), changing stdio-encoding failure
    behavior (#36 M17)."""

def redact_text(text: str) -> tuple[str, int]:
    """THE single secret-redaction helper (issue #65, 10.8).

    Every write path that must sanitize text — CLI/MCP/Hermes ``add``/``update``
    (via ``apply_capture_policy``), ``mine-history`` sample/message redaction,
    and episode/organize summary writes (they route through ``add_memory``) —
    calls THIS function, never a private copy. Returns ``(redacted, count)``;
    count is a DETECTION count (issue #180 idempotence: a value already equal
    to the marker is detected but not rewritten).
    """
    return _redact_secret_like_text(text)


class WriteResult(str):
    """Structured write outcome (issue #65, 10.8): the new/kept memory id (as a
    plain ``str`` subclass so every existing caller that treats the return as an
    id string keeps working) plus the capture-policy warnings as structured
    objects — ``{"type": "redacted", "count": N, "message": ...}`` for automatic
    redactions and ``{"type": "advisory", "message": ...}`` for advisory hits.
    ``deduped`` marks the add-path fold into an existing row. ``fold_exact``
    is true for a normalized-equal fold, false for a non-exact fold, and
    ``None`` when no fold relation applies or its exactness is unknown.
    ``replayed`` marks a response from a committed capture receipt.
    ``keeper_content`` is the text of the row that a fresh add folded into; it
    stays in memory and is None for a stored row and for a replay.
    ``tagged_neighbors`` are the IDs of other rows whose tags this write changed;
    the caller reconciles their procedures after the commit (issue #768)."""

    warnings: list
    deduped: bool
    fold_exact: bool | None
    replayed: bool
    keeper_content: str | None
    tagged_neighbors: list[str]

    def __new__(cls, memory_id: str, *, warnings: list | None = None,
                deduped: bool = False, fold_exact: bool | None = None,
                replayed: bool = False,
                keeper_content: str | None = None,
                tagged_neighbors: list[str] | None = None) -> "WriteResult":
        obj = super().__new__(cls, memory_id)
        obj.warnings = list(warnings or [])
        obj.deduped = deduped
        obj.fold_exact = fold_exact
        obj.replayed = replayed
        obj.keeper_content = keeper_content
        obj.tagged_neighbors = list(tagged_neighbors or [])
        return obj


def _check_secrets(content: str, source_ref: str, tags: str = "",
                   exempt_values: frozenset[str] = frozenset()) -> list[str]:
    """Advisory only. Returns list of warnings. Never blocks. Scans both content
    source_ref, and tags (a token in metadata would otherwise slip through).

    Issue #502 calibration: GENERIC patterns scan ALL matches and warn on the
    FIRST NON-EXEMPT one (an exempt first value never hides a later unlabeled
    one); a match is exempt when its text is a caller-verified repaired value
    (``exempt_values``, the repair lane's row-scoped durability exemption) or
    when its preceding text labels it as a verifiable identifier. The
    identifier-context window never crosses a field join: the boundary passed
    to :func:`redaction.is_identifier_context_match` is the start of the field
    the match sits in (content | source_ref | tags), so a keyword ending one
    field can never exempt a value in the next. Non-generic patterns keep the
    historical first-match-on-the-combined-string behavior and the registry
    order, so the warning list shape is unchanged.

    A warning names the rule and shows no part of the match (issue #758).
    """
    warnings = []
    combined = " ".join((content, source_ref, tags))
    source_ref_start = len(content) + 1
    tags_start = source_ref_start + len(source_ref) + 1
    for pat in SECRET_PATTERNS:
        if pat in _GENERIC_PATTERNS:
            for m in pat.finditer(combined):
                if m.group(0) in exempt_values:
                    continue
                pos = m.start()
                if pos < source_ref_start:
                    boundary = 0
                elif pos < tags_start:
                    boundary = source_ref_start
                else:
                    boundary = tags_start
                if is_identifier_context_match(combined, pos, boundary=boundary):
                    continue
                warnings.append(f"possible secret-like text matched pattern {pat.pattern[:40]!r}...")
                break
            continue
        m = pat.search(combined)
        if m:
            warnings.append(f"possible secret-like text matched pattern {pat.pattern[:40]!r}...")
    return warnings

# The most characters of tags that one row may hold. Import accepts no more
# (issue #722), so every write that joins or stores tags keeps to it.
MAX_TAGS_CHARS = 4096
_ORDINARY_TAG = 3
# The capture policy adds these and readers match them exactly. They go before
# every other tag, also before the structure markers that a caller can send.
_SAFETY_TAGS = ("prompt-injection-risk", "auto-redacted")


def _tag_rank(tag: str) -> int:
    """Order in which tags keep their place in a full row; lowest first.

    Code reads the ranks before ``_ORDINARY_TAG`` back: safety and structure
    markers, then task identities, then attribution.
    """
    folded = tag.casefold()
    if (folded in {"prompt-injection-risk", "auto-redacted", "knowledge", "summary",
                   "topic", "episode", "episode-summary"}
            or folded.startswith(ENTITY_CARD_WATERMARK_PREFIX)):
        return 0
    if folded.startswith(("task:", "zmem:captured:")):
        return 1
    if folded.startswith(("claimed_signal:", "host:", "agent:")):
        return 2
    return _ORDINARY_TAG


def join_tags(*tag_sets: str) -> tuple[str, int]:
    """Union tag sets, the kept row's set first, within ``MAX_TAGS_CHARS``.

    Returns the sorted tags and the number left out. A tag is kept whole or
    left out. The safety markers of any set stay first, then its structure
    markers, then the tags of each set in turn, so incoming tags cannot push out
    those of the kept row.
    Inside one set and rank the given order decides; stored tags are sorted by
    name, so that order does not show which of them is older.
    """
    tags: dict[str, int] = {}  # tag -> the first set that has it
    for index, raw in enumerate(tag_sets):
        for tag in (raw or "").split(","):
            if tag.strip():
                tags.setdefault(tag.strip(), index)
    joined = ",".join(sorted(tags))
    if len(joined) <= MAX_TAGS_CHARS:
        return joined, 0
    # Readers also accept spaces and semicolons between tags. Split such a run
    # when it cannot fit, or when it would hide a tag that code reads.
    pieces: dict[str, int] = {}
    for tag, index in tags.items():
        tokens = split_tag_tokens(tag)
        split = len(tag) > MAX_TAGS_CHARS or any(
            _tag_rank(token) < _ORDINARY_TAG for token in tokens)
        for piece in tokens if split else [tag]:
            pieces.setdefault(piece, index)

    def order(tag: str) -> tuple[bool, int, int]:
        rank = _tag_rank(tag)
        return (tag not in _SAFETY_TAGS, pieces[tag] + 1 if rank else 0, rank)

    kept: list[str] = []
    room = MAX_TAGS_CHARS + 1  # the first tag needs no comma
    for tag in sorted(pieces, key=order):  # stable: given order in each rank
        if len(tag) < room:
            kept.append(tag)
            room -= len(tag) + 1
        elif len(tag) <= MAX_TAGS_CHARS and _tag_rank(tag) == _ORDINARY_TAG:
            break  # a later tag must not take the place of an earlier one
    return ",".join(sorted(kept)), len(pieces) - len(kept)


def fit_tags(tags: str) -> tuple[str, int]:
    """Bound one row's tags; tags within the limit keep their exact bytes."""
    return (tags, 0) if len(tags or "") <= MAX_TAGS_CHARS else join_tags(tags)


def tags_truncated_warning(left_out: int, memory_id: str = "") -> dict:
    row = f" of memory {memory_id}" if memory_id else ""
    return {
        "type": "tags_truncated", "count": left_out, "limit": MAX_TAGS_CHARS,
        "message": f"{left_out} tag(s){row} were left out: a row holds at most "
                   f"{MAX_TAGS_CHARS} characters of tags",
    }


def report_left_out_tags(left_out: int, memory_id: str = "") -> None:
    """Tell the operator about dropped tags where no result carries warnings."""
    if left_out:
        print(f"[zmem] WARNING: {tags_truncated_warning(left_out, memory_id)['message']}",
              file=sys.stderr)


def _merge_tag_strings(*tag_sets: str) -> str:
    return join_tags(*tag_sets)[0]


def _with_policy_marker(tags: str, marker: str) -> str:
    """Add a marker of the capture policy without a limit.

    The caller stores the row, so it bounds the tags with ``fit_tags`` and
    reports the loss. A cut here would hide that loss from it (issue #722).
    """
    return ",".join(sorted({t.strip() for t in (tags or "").split(",") if t.strip()} | {marker}))


def keep_safety_tags(tags: str, stored_tags: str) -> str:
    """Add to ``tags`` the safety markers that ``stored_tags`` has (issue #766).

    For a writer that replaces the tags of an existing row. Like
    ``_with_policy_marker`` it has no limit; the caller bounds the result.
    """
    present, stored = ({t.strip() for t in (value or "").split(",")}
                       for value in (tags, stored_tags))
    for marker in _SAFETY_TAGS:
        if marker in stored - present:
            tags = _with_policy_marker(tags, marker)
    return tags


def _has_injection_risk_tag(tags: str) -> bool:
    """True if the comma-separated `tags` string carries the
    `prompt-injection-risk` tag. Used at READ time to surface the flag in
    recall/recent/list results so the detector is actionable, not write-only
    (#36 M5)."""
    return "prompt-injection-risk" in {
        t.strip() for t in (tags or "").split(",") if t.strip()
    }

def _normalize_capture_mode(mode: str | None) -> str:
    value = (mode or os.environ.get("ZMEM_CAPTURE_MODE") or "manual").strip().lower()
    return value if value in CAPTURE_MODES else "manual"


# Issue #77: `organize:` is a RESERVED structural source_ref prefix — organize
# keys its summary identity on it and consolidate/organize exclude it from
# candidate sets. A manually written `organize:` row can masquerade as a
# structural summary, so every CLI write surface warns (stderr only, never
# rejects, never touches JSON stdout). Canonical definition lives here because
# both storelib.cli and storelib.sync (the JSONL ingest row loop) need the
# exact same bytes.
# PR #385 review F-2 (2026-10-18): `card:` joins the reserved set — entity
# cards key their structural identity on `source_ref=card:<entity_id>`, so an
# ordinary row claiming a card: ref can masquerade as a card. The organize:
# warning line is a PINNED contract (tests/test_organize.py asserts its exact
# bytes), so it stays byte-identical and card: carries its own line; the
# hard refusal for card: lives in add_memory/update_memory below (an
# ordinary write claiming a card: ref raises ValueError before any
# mutation).
RESERVED_SOURCE_REF_PREFIX = ("organize:", "card:", "knowledge:")
RESERVED_SOURCE_REF_WARNING = (
    "[zmem] WARNING: source_ref prefix organize: is reserved for organize summaries"
)
CARD_SOURCE_REF_WARNING = (
    "[zmem] WARNING: source_ref prefix card: is reserved for entity cards"
)
# PR1 (knowledge companion, 2026-11-13): `knowledge:` joins the reserved
# set. Knowledge pointers key their authoritative state on the exact
# `knowledge:<target>:<key>` source_ref; a manually written row claiming
# that prefix would masquerade as a verified pointer. Unlike organize:/
# card: (warn-only at this printer) the hard refusal for knowledge: lives
# in add_memory/update_memory AND the import paths DEMOTE rather than
# refuse (a synced ref is preserved but never newly verified). The single
# grammar authority is storelib.knowledge; this module owns only the raw
# prefix literal (every guard site needs it cheaply, without importing the
# knowledge module — which imports THIS one).
KNOWLEDGE_SOURCE_REF_PREFIX = "knowledge:"


def _has_knowledge_prefix(source_ref: str | None) -> bool:
    """ASCII-case-insensitive ``knowledge:`` prefix test — the Python twin of
    the SQL guards (``NOT LIKE 'knowledge:%'``), which fold ASCII case only
    (issue #493 AC4): a ``KNOWLEDGE:``-prefixed ref must be refused by the
    same write-path admission gates that refuse the lowercase form, exactly
    as every SQL window already excludes it. Unicode case-folding
    (str.lower) is deliberately NOT used: SQLite LIKE folds ASCII only, and
    str.lower would wrongly accept lookalikes (e.g. the Kelvin sign K)."""
    if not source_ref:
        return False
    head = source_ref[:len(KNOWLEDGE_SOURCE_REF_PREFIX)]
    folded = "".join(c.lower() if "A" <= c <= "Z" else c for c in head)
    return folded == KNOWLEDGE_SOURCE_REF_PREFIX


KNOWLEDGE_SOURCE_REF_WARNING = (
    "[zmem] WARNING: source_ref prefix knowledge: is reserved for knowledge "
    "pointers (storelib.knowledge)"
)


class KnowledgePointerRefusal(ValueError):
    """A write targeted a knowledge pointer row through an ordinary writer
    surface. Pointer state mutates only inside the knowledge handler's CAS
    transaction (storelib.knowledge.link_pointer)."""


# The private capability add_memory identity-compares against (PR1): a
# module-private OBJECT registered once by storelib.knowledge at import.
# An object, not a string/flag: no CLI argument, ops payload, or JSONL row
# can carry it, so the reserved knowledge: prefix is unforgeable from any
# serialized writer surface — only knowledge.link_pointer's code path
# passes it. None means NOT REGISTERED (never "registered as None"): the
# guard fails closed on that state, so a module reload that resets this
# global cannot re-open the reserved prefix to ordinary None-default
# writers (review round: `None is not None` used to pass the identity
# check when both sides were None — fail-open).
_KNOWLEDGE_CAPABILITY: object | None = None


def _register_knowledge_capability(capability: object) -> None:
    """Called once by storelib.knowledge at import (it imports this module;
    the reverse import would cycle). Identity-based from then on. Rejects
    None: registering "no capability" would arm the exact fail-open state
    the guard refuses (None is the UNREGISTERED sentinel, and add_memory's
    own default for the private argument is None)."""
    if capability is None:
        raise ValueError(
            "_register_knowledge_capability: the knowledge capability is a "
            "private object, never None (None is the not-registered state "
            "the write guard fails closed on)"
        )
    global _KNOWLEDGE_CAPABILITY
    _KNOWLEDGE_CAPABILITY = capability


def warn_reserved_source_ref(source_ref: str | None) -> None:
    """Emit the reserved-prefix warning for `organize:`/`card:`/
    `knowledge:` source_refs."""
    if not source_ref:
        return
    if source_ref.startswith("organize:"):
        print(RESERVED_SOURCE_REF_WARNING, file=sys.stderr)
    elif source_ref.startswith("card:"):
        print(CARD_SOURCE_REF_WARNING, file=sys.stderr)
    elif _has_knowledge_prefix(source_ref):
        print(KNOWLEDGE_SOURCE_REF_WARNING, file=sys.stderr)

def _redact_secret_like_text(
    text: str, exempt_values: frozenset[str] = frozenset(),
) -> tuple[str, int]:
    return _shared_redact_secret_like_text(text, exempt_values=exempt_values)

def _has_prompt_injection_risk(*values: str) -> bool:
    combined = " ".join(v for v in values if v)
    return any(p.search(combined) for p in PROMPT_INJECTION_PATTERNS)


# Issue #71 F: structured provenance schemes whose source_refs legitimately
# carry hash-shaped text (a db row id, a hindsight run id, a session uuid, a
# content hash in a filename). In capture-mode auto these skip the GENERIC
# hex/base64 secret patterns — which otherwise refuse valid rows — while the
# CREDENTIAL patterns (key=value, PEM headers, gh*_ tokens, AKIA keys) still
# refuse, so an actual credential never rides in on an allowlisted scheme.
_ALLOWED_SOURCE_SCHEMES = (
    "db:", "hindsight:", "session:", "session-stop:v1:", "zmem-queue:", "file:",
)

# `file:` additionally refuses absolute remainders AND parent-traversal
# segments (`../`, `..\` — PRR-008: a relative ref is otherwise accepted, and
# _source_hash reads CWD-relative bytes, so `file:../secrets` would hash
# files outside the project). Relative paths within the project and
# well-known stems (codex-MEMORY.md, MEMORY.md, …) are the sanctioned shapes.
_FILE_REF_ABSOLUTE_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]|~)")
_FILE_REF_TRAVERSAL_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")


def _file_ref_absolute(source_ref: str) -> bool:
    """True for ``file:`` refs that must never auto-store: absolute
    remainders (drive letter, leading slash, UNC prefix, ``~``) or any
    parent-traversal segment. A plain absolute path matches no legacy secret
    pattern, so the legacy scan-and-refuse path alone would silently let it
    through."""
    ref = source_ref or ""
    if not ref.startswith("file:"):
        return False
    remainder = ref[len("file:"):]
    if _FILE_REF_ABSOLUTE_RE.match(remainder):
        return True
    return bool(_FILE_REF_TRAVERSAL_RE.search(remainder))


def _source_ref_allowlisted(source_ref: str) -> tuple[bool, str | None]:
    """(allowlisted, scheme) for the issue #71 F provenance schemes.

    Strict prefix match on the whole source_ref. ``file:`` refs are
    allowlisted only when the remainder is RELATIVE and traversal-free
    (no drive letter, no leading slash/UNC, no ``~``, no ``..`` segment);
    anything else falls through to the refusal rules in
    ``apply_capture_policy``.
    """
    ref = source_ref or ""
    for scheme in _ALLOWED_SOURCE_SCHEMES:
        if ref.startswith(scheme):
            if scheme == "file:" and _file_ref_absolute(ref):
                return False, None
            return True, scheme
    return False, None


def _check_credential_shapes(source_ref: str) -> list[str]:
    """Credential-shape scan for allowlisted source_refs (defense in depth):
    only the EXPLICIT credential patterns — plus the #180 command/URL shapes
    and refusal-only detectors — never the generic hex/base64 ones that
    hash-shaped provenance legitimately trips."""
    hits = []
    for pat in (SECRET_CREDENTIAL_PATTERNS + SECRET_COMMAND_PATTERNS
                + SECRET_REFUSAL_PATTERNS):
        m = pat.search(source_ref or "")
        if m:
            hits.append(f"possible secret-like text matched pattern {pat.pattern[:40]!r}...")
    return hits

def apply_capture_policy(
    *,
    content: str,
    source_ref: str,
    tags: str,
    capture_mode: str,
    exempt_values: frozenset[str] = frozenset(),
    derive_identity: bool = True,
) -> tuple[str, str, str, list[dict]]:
    """Apply capture-time redaction/labeling while preserving provenance.

    THE single capture-policy entry point (issue #180): every importer —
    CLI/MCP/Hermes ``add``/``update`` (via ``add_memory``/``update_memory``),
    JSONL sync, legacy store import, and harvest ingestion — routes through
    this function; nothing else re-implements capture policy.

    Returns structured warnings (issue #65, 10.8): each is a dict with
    ``type`` ("advisory" | "redacted"), ``message`` (the same human text the
    stderr lines have always printed), and for redactions a ``count``.
    Secret-material guarantee: 'redacted' messages carry ONLY counts;
    'advisory' messages carry the rule only, never matched text (issue #758).
    Remote surfaces force capture-mode auto, so only count-only messages
    ever cross a network boundary.

    Mode contract (issue #180): ``manual`` is advisory-only and stores; the
    CLI exits 0. ``reviewed`` RAISES on capture refusals (the issue's Design
    step 1 — an explicit review claim cannot carry a secret-shaped
    source_ref or an unredactable shape) with exit 2 and never quarantines.
    ``auto`` redacts value spans, tags ``auto-redacted``, and raises
    quarantineable refusals (``QUARANTINE_REASONS``): an unsafe source_ref
    (``source_ref_secret_like``), an unsafe ``file:`` shape
    (``source_ref_unsafe_path``), or a detector hit with no safe value span
    (``unredactable_secret``, e.g. ``sudo -S`` — the password arrives on
    stdin, so there is nothing in the row to redact). Importers that catch
    a quarantineable refusal append the original row via
    ``quarantine_import_row`` instead of silently dropping it.

    Idempotence (issue #180 AC8): redaction detects but never rewrites a
    value already equal to ``[REDACTED_SECRET]``, so applying auto mode to
    a row this policy already produced returns byte-identical content,
    source_ref, and tags. Warnings are identical for inputs whose
    detection set is stable across a re-scan (every issue fixture row,
    e.g. ``sshpass -p <value>`` — one placeholder-valued detection on
    both passes); two documented drifts exist beyond that: a placeholder
    value long enough to trip a second pattern re-counts (``--password=``
    + key=value), and an output that no longer matches any pattern emits
    no redaction warning at all. Counts are detections, never byte
    changes.

    ``derive_identity=False`` keeps the ``zmem:captured:`` tags as given, but
    drops one that holds a redaction placeholder. It is for a caller that has
    only the tags of a row, because an identity is derived from the content
    (issue #766).
    """
    mode = _normalize_capture_mode(capture_mode)
    allowlisted, allow_scheme = _source_ref_allowlisted(source_ref)
    # Issue #71 F: the REDACTION scan covers what gets rewritten (content +
    # tags). For an allowlisted source_ref the hash-like shapes are legitimate
    # provenance, so the ref is excluded from the redaction/advisory scan;
    # credential shapes are still refused below.
    secret_hits = _check_secrets(content, "" if allowlisted else source_ref, tags,
                                 exempt_values=exempt_values)
    if allowlisted and mode != "auto":
        # Reviewed/manual keep the original advisory contract: credential
        # shapes in an allowlisted ref stay reviewer-visible (generic
        # hash-like shapes stay silent — that is the allowlist's point).
        secret_hits = secret_hits + _check_credential_shapes(source_ref)
    out_content = content
    out_source_ref = source_ref
    out_tags = tags
    source_warnings = _check_secrets("", source_ref)
    allowlist_warning: dict | None = None
    if mode in ("auto", "reviewed"):
        if allowlisted:
            if _check_credential_shapes(source_ref):
                raise _capture_refusal(REASON_SOURCE_REF_SECRET_LIKE)
            if mode == "auto":
                allowlist_warning = {
                    "type": "source_ref_allowlisted",
                    "scheme": allow_scheme,
                    "message": (
                        f"source_ref uses allowlisted provenance scheme "
                        f"{allow_scheme!r}; hash-like shapes in it are not treated "
                        "as secrets (content scanning unchanged)"
                    ),
                }
        elif _check_credential_shapes(source_ref):
            # Credential shape on a NON-allowlisted ref: the credential is
            # the more specific danger, checked before the file-absolute
            # shape rule below.
            raise _capture_refusal(REASON_SOURCE_REF_SECRET_LIKE)
        elif _file_ref_absolute(source_ref):
            raise _capture_refusal(REASON_SOURCE_REF_UNSAFE_PATH)
        elif source_warnings:
            raise _capture_refusal(REASON_SOURCE_REF_SECRET_LIKE)
        # Issue #180: refusal-only detectors (sudo -S) — no safe value span
        # exists anywhere in the row, so auto/reviewed capture refuses it
        # whole rather than storing a redaction that removes nothing.
        combined_scan = " ".join((content, tags))
        if any(p.search(combined_scan) for p in SECRET_REFUSAL_PATTERNS):
            raise _capture_refusal(REASON_UNREDACTABLE_SECRET)
    if mode == "auto" and secret_hits:
        out_content, content_redactions = _redact_secret_like_text(
            content, exempt_values=exempt_values)
        out_tags, tag_redactions = _redact_secret_like_text(
            tags, exempt_values=exempt_values)
        total = content_redactions + tag_redactions
        if total <= 0:
            # Dead-man switch (PRR-001 kept AutoCaptureRuntimeError as the
            # type so organize's skip-and-log handler still catches it):
            # unreachable while detections are counted, but a regression in
            # the counting must never store secret-like text silently.
            raise AutoCaptureRuntimeError(
                "zmem: refusing automatic capture with likely secrets that could "
                "not be safely redacted"
            )
        warnings = [{
            "type": "redacted",
            "count": total,
            "message": (
                f"automatic capture redacted {total} secret-like value(s); review "
                "the stored memory before trusting it"
            ),
        }]
        out_tags = _with_policy_marker(out_tags, "auto-redacted")
    else:
        warnings = [
            {"type": "advisory", "message": w} for w in secret_hits
        ]
    # Every normal capture surface routes through this policy. Preserve an
    # explicit task tag, otherwise derive one only from one clearly labelled
    # identifier in the post-redaction content. This runs before write-side
    # semantic deduplication on add, update and sync imports.
    from storelib import subject as _subject
    if derive_identity:
        out_tags = _subject.derive_capture_identity(out_tags, out_content)
    else:
        out_tags = _subject.without_masked_capture_tags(out_tags)
    # Scan content, source_ref, AND tags for injection risk: tags are free-form
    # text that is FTS-indexed and surfaced verbatim into model context via
    # recall, so injection text confined to tags must also be tagged. (Symmetric
    # with _check_secrets, which already scans all three for secrets.)
    if _has_prompt_injection_risk(out_content, out_source_ref, out_tags):
        out_tags = _with_policy_marker(out_tags, "prompt-injection-risk")
    if allowlist_warning is not None:
        warnings.append(allowlist_warning)
    return out_content, out_source_ref, out_tags, warnings

QUARANTINE_DIR_NAME = "quarantine"


def _lock_quarantine_exclusive(fd: int) -> None:
    """Exclusive advisory lock on an open quarantine fd, cross-platform
    (``fcntl.flock`` on POSIX, ``msvcrt.locking`` byte 0 on Windows). Waits
    up to ~5s for the previous writer, then raises ``OSError`` (fail-closed:
    callers count ``quarantine_failed`` rather than writing unserialized)."""
    if os.name == "nt":
        import msvcrt
        deadline = time.monotonic() + 5.0
        while True:
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_quarantine(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            # The locked range was taken at offset 0; writes with O_APPEND
            # advance the fd position, and msvcrt.locking UNLCK addresses the
            # range at the CURRENT position — seek back or the unlock always
            # misses (close() releases the lock regardless, but an explicit
            # unlock that works lets the retry loop actually proceed).
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass  # close() releases the lock regardless


def _append_locked(target: Path, payload: bytes, *,
                   rollback: bool = False) -> None:
    """Append ``payload`` to ``target`` under the exclusive writer lock.

    One ``os.open(O_APPEND|O_CREAT, 0o600)`` + ``os.write`` of the whole
    payload with the lock held, so concurrent quarantining processes can
    neither interleave nor overwrite each other's bytes (O_APPEND alone did
    not suffice on Windows: two handles can seek to the same end offset
    before either write lands — the review-round probe measured lost and
    torn lines). With ``rollback=True`` a failure mid-write truncates back
    to the pre-write size first, so a batch lands whole or not at all."""
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        _lock_quarantine_exclusive(fd)
        try:
            pre_size = os.lseek(fd, 0, os.SEEK_END) if rollback else None
            try:
                written = 0
                while written < len(payload):
                    written += os.write(fd, payload[written:])
            except BaseException:
                if pre_size is not None:
                    try:
                        os.ftruncate(fd, pre_size)
                    except OSError:
                        pass
                raise
        finally:
            _unlock_quarantine(fd)
    finally:
        os.close(fd)


def _harden_quarantine_file(quarantine_dir: Path, target: Path) -> None:
    """Owner-only perms on the quarantine dir and ledger file (the file on
    EVERY append, so a pre-existing loose-perm file is tightened)."""
    os.chmod(quarantine_dir, 0o700)
    os.chmod(target, 0o600)
    # Windows: os.chmod only toggles the read-only bit there; tighten the
    # real ACL best-effort when the host helper is importable (review round).
    if os.name == "nt":
        try:
            import host as _host_acl
        except ImportError:
            _host_acl = None
        if _host_acl is not None:
            try:
                _host_acl.set_owner_only_perms(quarantine_dir)
                _host_acl.set_owner_only_perms(target)
            except Exception:
                pass


def _quarantine_line(row: dict, reason: str, stamp: str) -> bytes:
    record = {
        "quarantined_at": stamp,
        "reason": reason,
        "source_ref": row.get("source_ref", ""),
        "row": row,
    }
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            + "\n").encode("utf-8")


def _quarantine_target(data_dir: str | Path, stamp: str) -> tuple[Path, Path]:
    date_part = stamp[:10] if len(stamp) >= 10 else stamp
    quarantine_dir = Path(data_dir) / QUARANTINE_DIR_NAME
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    return quarantine_dir, quarantine_dir / f"{date_part}.jsonl"


def quarantine_import_row(data_dir: str | Path, row: dict, *, reason: str,
                           now: str | None = None,
                           peer_import: bool = False) -> Path | None:
    """Append one refused import row to the deterministic quarantine JSONL.

    Peer refusals are sanitized field by field before writing; unredactable
    payloads are dropped and return None. Raw peer payloads are never recorded.

    Issue #180: importers that catch a quarantineable ``CapturePolicyRefusal``
    (``QUARANTINE_REASONS``) record the ORIGINAL row here instead of silently
    dropping it, so an operator can review and re-ingest it. The record is a
    single UTF-8 JSON object with keys in this order: ``quarantined_at``,
    ``reason``, ``source_ref``, ``row`` — serialized compact
    (``ensure_ascii=False``, ``separators=(",", ":")``) with one terminating
    LF — appended to ``<data_dir>/quarantine/<UTC-date>.jsonl``.

    ``now`` is an ISO-8601 UTC ``YYYY-MM-DDTHH:MM:SSZ`` value; ``None`` calls
    ``schema.now_iso()``. The quarantine directory is created with mode
    ``0o700`` and the file hardened to ``0o600`` on EVERY append (not only
    file creation, so a pre-existing loose-perm file is tightened); an
    ``os.chmod`` failure raises ``OSError``, and any write failure raises the
    original ``OSError`` — callers roll back their current row, count
    ``quarantine_failed``, and return a nonzero result. This helper never
    writes SQLite. Concurrency: the store's writer lease does NOT cover this
    file. Writers serialize on an exclusive advisory byte-range lock held
    across the append (``_append_locked``), which is what keeps concurrent
    quarantining processes line-coherent — O_APPEND alone measured lost and
    torn records under concurrent Win32 writers (review-round probe), and
    the buffered text-mode ``open("a")`` this whole design replaced was
    worse still.
    """
    if peer_import:
        if reason == REASON_UNREDACTABLE_SECRET:
            return None
        def sanitize(value):
            if isinstance(value, str):
                cleaned, _, _, _ = apply_capture_policy(
                    content=value, source_ref="", tags="", capture_mode="auto")
                return cleaned
            if isinstance(value, dict):
                result = {}
                for key, item in value.items():
                    safe_key = sanitize(key)
                    if safe_key in result:
                        raise AutoCaptureRuntimeError("sanitized quarantine keys collide")
                    result[safe_key] = sanitize(item)
                return result
            if isinstance(value, list):
                return [sanitize(item) for item in value]
            return value
        try:
            # A peer may not set a path pattern, so the record has none.
            row = sanitize({key: value for key, value in row.items()
                            if key != "path_pattern"})
        except (CapturePolicyRefusal, AutoCaptureRuntimeError, RecursionError):
            return None
    stamp = now if now is not None else now_iso()
    quarantine_dir, target = _quarantine_target(data_dir, stamp)
    _append_locked(target, _quarantine_line(row, reason, stamp))
    _harden_quarantine_file(quarantine_dir, target)
    return target


def quarantine_import_rows(data_dir: str | Path,
                           records: list[tuple[str, dict]],
                           *, now: str | None = None) -> Path | None:
    """Append a BATCH of refused rows as one locked, all-or-nothing write.

    ``records`` are ``(reason, row)`` pairs shaped exactly like successive
    ``quarantine_import_row`` calls; the encoded lines are concatenated and
    written under a single lock acquisition, so a crash or write failure
    cannot tear the batch mid-records (partial bytes are rolled back via
    ``os.ftruncate`` before the error propagates). Records whose payload —
    reason, source_ref, and row, EXCLUDING the per-call ``quarantined_at``
    stamp — is already in the ledger are skipped, so a re-run after a failed
    import re-flushes instead of duplicating (review round: import-store
    flushes before the destination is touched, and a rare failure after a
    successful flush must not double-record on the successful re-run).
    Perms are hardened exactly like ``quarantine_import_row``. Returns the
    ledger path, or None when every record was already present."""
    stamp = now if now is not None else now_iso()
    quarantine_dir, target = _quarantine_target(data_dir, stamp)
    existing = set()
    # Scan EVERY ledger file, not just today's: a failed-after-flush import
    # re-run that straddles a UTC midnight would otherwise re-append its
    # records into the new date file (review round 3) — the no-duplicates
    # contract is unconditional. Quarantine ledgers are small (records are
    # rare refusals), so the full scan is cheap. A torn historical line
    # matches nothing.
    for ledger in sorted(quarantine_dir.glob("*.jsonl")):
        try:
            with open(ledger, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            continue  # vanished between glob and open: matches nothing
        # Any other OSError — a concurrent writer holding the mandatory
        # Win32 byte-range lock, an ACL denial — propagates: the flush
        # aborts fail-closed rather than dedupe against an incomplete set
        # and append duplicates (review round 5).
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            rec.pop("quarantined_at", None)
            existing.add(json.dumps(
                rec, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")))
    fresh: list[bytes] = []
    for reason, row in records:
        key_rec = {"reason": reason, "source_ref": row.get("source_ref", ""),
                   "row": row}
        if json.dumps(key_rec, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")) in existing:
            continue
        fresh.append(_quarantine_line(row, reason, stamp))
    if not fresh:
        return None
    _append_locked(target, b"".join(fresh), rollback=True)
    _harden_quarantine_file(quarantine_dir, target)
    return target


def _to_win_path(p: str) -> str:
    """Normalize a Cygwin path (/c/..., /tmp/..., /home/...) to Windows form so
    Windows Python can open it. Mirrors to_win_path() in the hook scripts.

    Tries `cygpath -w` first (handles all Cygwin mounts); falls back to a regex
    for /<drive>/ paths (single backslash). If neither applies, returns p unchanged.
    """
    if not p or not p.startswith("/"):
        return p
    # Prefer cygpath when available (Git Bash / Cygwin) — it knows all mounts.
    try:
        import subprocess
        out = subprocess.run(
            ["cygpath", "-w", p], capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    # Regex fallback for /<drive>/... paths. Single backslash, not doubled.
    m = re.match(r"^/([a-zA-Z])/(.*)$", p)
    if m:
        return f"{m.group(1)}:" + "\\" + m.group(2).replace("/", "\\")
    return p

def _source_hash(source_ref: str) -> str:
    """Hash the current content of a mutable markdown source_ref, for staleness checks.

    source_ref format: 'file:<path>' or 'task:<slug>:<file>' or 'db:<table>:<rowid>'.
    Only 'file:' refs are hashed (mutable). db: refs are immutable (episodic). Others: ''.

    Handles Cygwin-style paths (/c/Users/...) by normalizing to Windows format,
    since Windows Python cannot open /c/... paths. If a file: ref cannot be opened
    even after normalization, emits a stderr warning so the staleness feature
    fails LOUD (visible) instead of silent (a no-op that looks like it works).
    """
    if not source_ref.startswith("file:"):
        return ""
    raw = source_ref[5:]
    p = Path(_to_win_path(raw))
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    except OSError:
        print(f"[zmem] WARNING: could not read source_ref for staleness hash: {raw} "
              f"(staleness detection disabled for this memory)", file=sys.stderr)
        return ""

def _managed_embedding_recovery(reason: str) -> str:
    if reason == "imports_missing":
        cause = ("Managed inference was skipped because the embeddings module could not be imported. "
                 "Reinstall the plugin or fix the Python import path.")
    else:
        cause = "Check the configured managed provider or local runtime."
    return f"{cause} Back up the store, then run reembed --all --profile managed --confirm."


def _warn_degraded_embeddings_once(content: str, *, managed_ingest: bool = False,
                                   managed: bool = False,
                                  diagnostic: dict | None = None) -> None:
    """Emit a one-time-per-process warning when a LIVE row will be stored
    without an embedding, naming the reason and the remedy.

    Fires for nonblank content when a live row is about to land unembedded.
    Covers unavailable embeddings (`is_available()` False) and `embed_text()`
    returning None despite availability. The tombstone-history import
    path (which deliberately stores NULL embedding for dead rows) does not go
    through `_detect_duplicate` and so never reaches this warning.

    Scope is one-per-process (see `_degraded_embedding_warned`): hooks/CLI/
    Hermes-MCP each spawn a fresh process per operation, so this is one warning
    per write batch — correct, because each such batch IS landing unembedded.
    """
    global _degraded_embedding_warned
    if _degraded_embedding_warned:
        return
    if not content or not content.strip():
        return
    _degraded_embedding_warned = True
    if managed_ingest:
        reason = (diagnostic or {}).get("reason") or "managed_ingest"
        print(f"[zmem] managed ingest stores text without vectors ({reason}) to keep provider inference "
              "outside the writer transaction. Run reembed --all --profile managed --confirm "
              "after backing up to rebuild the live vectors.", file=sys.stderr)
        return
    reason = (diagnostic or {}).get("reason")
    if reason in {"managed_provider_unavailable", "local_inference_lease_unavailable"} or (
        managed and reason == "imports_missing"
    ):
        print(f"[zmem] WARNING: memory stored without a vector ({reason}). "
              f"{_managed_embedding_recovery(reason)}", file=sys.stderr)
        return
    if _embeddings:
        st = diagnostic
        if st and not st.get("available"):
            reason = st.get("reason") or "unknown"
            models_dir = st.get("models_dir") or "(unknown)"
            missing = st.get("missing_imports") or []
            detail = ""
            artifact = None
            if reason == "imports_missing" and missing:
                detail = f" (missing python modules: {', '.join(missing)})"
            elif reason == "model_file_missing":
                detail = " (minilm.onnx absent from the resolved models dir)"
            elif reason == "tokenizer_missing":
                detail = " (tokenizer.json absent from the resolved models dir)"
            elif reason == "model_checksum_mismatch":
                # #418: the same reason covers both executed artifacts' pins;
                # name the one that failed so the operator fixes the right
                # file (the availability dict carries it additively).
                artifact = st.get("checksum_artifact") or "model"
                detail = (
                    f" (the installed {artifact + '.onnx' if artifact == 'model' else artifact + '.json'}"
                    " failed its SHA-256 pin; run `zmem doctor` for the restore steps)")
            # Issue #131: the write path is the first-live-capture surface for
            # presence-level reasons (is_available()'s gate short-circuits
            # before _ensure_loaded, so a missing model never reaches the load
            # failure branches). Record the once-per-data-dir sentinel here,
            # fail-open — a notice failure never blocks the row.
            try:
                _embeddings.degraded_notice(reason)
            except Exception:
                pass
            print(
                "[zmem] WARNING: memory stored without an embedding — semantic "
                "dedup-on-write, vector recall, and embedding-seeded "
                f"consolidation are disabled for this row. Reason: {reason}{detail}. "
                f"Resolved models_dir: {models_dir}. To enable embeddings, restore the "
                "pinned bytes of the failing file (see the reason above; run `zmem doctor` "
                "for per-artifact restore steps), "
                "install onnxruntime/tokenizers/numpy, then run `reembed` to "
                "backfill. Degraded FTS5/lexical operation remains supported.",
                file=sys.stderr,
            )
            return
    # _embeddings module itself not importable, or availability_status failed.
    print(
        "[zmem] WARNING: memory stored without an embedding — the embeddings "
        "module could not be imported, so semantic dedup-on-write, vector "
        "recall, and embedding-seeded consolidation are disabled. Reinstall "
        "the plugin (or fix sys.path so skills/memory/scripts is importable), "
        "then run `reembed` to backfill. Degraded FTS5/lexical operation "
        "remains supported.",
        file=sys.stderr,
    )


def _append_embedding_unavailable(warnings: list[dict], prepared: PreparedEmbedding) -> None:
    if not prepared.content.strip():
        return
    reason = (prepared.availability or {}).get("reason")
    if reason not in {
        "managed_provider_unavailable", "local_inference_lease_unavailable", "imports_missing",
        "model_file_missing", "tokenizer_missing", "model_checksum_mismatch",
    }:
        return
    message = "Embedding unavailable; check the provider or local installation, then run reembed to backfill."
    if prepared.profile == "managed":
        message = _managed_embedding_recovery(reason)
    warnings.append({"type": "embedding_unavailable", "reason": reason, "message": message})


_DURABLE_KEEPER_FILTER = (
    "AND NOT EXISTS (SELECT 1 FROM memory_expiry WHERE memory_id=memory.id) "
)


def _drop_expired_near_matches(conn, ranked, content: str, live_at: str, *, emit: bool):
    """Leave out expired state rows that only resemble ``content`` (issue #720).

    A fold there would hide the new fact, and a renewal would bring back the old
    text. An equal expired row stays: it is the one to renew.
    """
    normalized = _normalize_content(content)
    kept = []
    for row, similarity in ranked:
        if (_normalize_content(row["content"] or "") != normalized
                and _expired_state_row(conn, row["id"], live_at)):
            if emit:
                print(f"[zmem] dedup skipped: similar memory {row['id']} has expired")
            continue
        kept.append((row, similarity))
    return kept


def _detect_duplicate(
    conn: sqlite3.Connection, content: str, namespace: str,
    dedup_cache: dict | None = None, *,
    tags: str | None = None, type_: str | None = None,
    emit: bool = True, prepared_managed: tuple[str, bytes | None] | None = None,
    prepared: PreparedEmbedding | None = None, durable_keeper_only: bool = False,
    live_at: str | None = None,
) -> tuple[sqlite3.Row | None, float, bytes | None]:
    """Find a duplicate live memory for `content` in `namespace`: semantic
    similarity (if embeddings are available) with an exact-match fallback.

    Returns (existing_row_or_None, similarity, embedding_or_None). The
    embedding is returned too so a fresh insert (no duplicate found) does not
    have to re-embed the same content a second time. Shared by add_memory()
    and ingest-jsonl's per-row insert path — dedup-on-write must behave
    identically for a locally-authored add and a synced row.

    ``dedup_cache`` is an optional per-ingest exact-match cache mapping
    ``(namespace, normalized_content) -> existing_id``. When supplied (by
    ingest-jsonl's batch loop), the exact-match fallback checks the cache first
    (O(1)) instead of re-scanning the whole namespace per row — converting the
    ingest path from O(n²) full scans to one initial scan + n O(1) lookups
    (#36 M9). ``add_memory`` passes None (single-row path, unchanged).
    """
    from storelib.schema import require_embedding_space

    expected_marker = require_embedding_space(conn)
    emb = None
    if prepared is not None:
        emb = prepared.vector_for(content, conn=conn)
    elif _embeddings and (os.environ.get("ZMEM_EMBED_PROFILE") or "").strip().lower() == "managed":
        if prepared_managed is not None and prepared_managed[0] == expected_marker:
            emb = prepared_managed[1]
        elif not conn.in_transaction and expected_marker is not None:
            emb = _embeddings.embed_text(content, expected_marker=expected_marker)
    elif getattr(conn, "in_transaction", False):
        raise VectorPreparationUnavailable("duplicate detection requires a prepared vector in a transaction")
    elif _embeddings:
        if os.environ.get("ZMEM_EMBEDDING_WORKER") == "1":
            available = _embeddings.is_available(purpose="write")
        else:
            available = _embeddings.is_available()
        if available:
            emb = _embeddings.embed_text(content)
    # NOTE: the degraded-embedding warning is NOT emitted here. _detect_duplicate
    # is called before dedup resolution, so warning here would fire (and consume
    # the one-time-per-process flag) even on a duplicate add that inserts NO new
    # row. The warning is emitted at the actual live-row INSERT sites
    # (add_memory + ingest-jsonl) so it only fires when an unembedded row is
    # truly persisted. See _warn_degraded_embeddings_once.

    existing = None
    dedup_sim = 0.0
    keeper_filter = _DURABLE_KEEPER_FILTER if durable_keeper_only else ""
    if emb is not None:
        # Semantic dedup: query vec0 for the ranked above-threshold window in
        # the same namespace, then fall through any subject-vetoed candidate
        # to a compatible runner-up (issue #376). With no identity inputs the
        # first window entry is the nearest — byte-identical to the old
        # single-nearest behavior.
        raw_ranked = _find_semantic_duplicate(conn, emb, namespace, window=True)
        if keeper_filter and raw_ranked:
            ids = [row["id"] for row, _ in raw_ranked]
            expiring_ids = {
                row[0] for row in conn.execute(
                    f"SELECT memory_id FROM memory_expiry WHERE memory_id IN ({','.join('?' * len(ids))})",
                    ids,
                )
            }
            raw_ranked = [(row, sim) for row, sim in raw_ranked if row["id"] not in expiring_ids]
        if live_at is not None:
            raw_ranked = _drop_expired_near_matches(
                conn, raw_ranked, content, live_at, emit=emit)
        ranked = _subject_admit(raw_ranked, tags, type_, emit=emit, content=content)
        if ranked:
            existing, dedup_sim = ranked[0]
    # F-09: run the exact lane whenever no semantic candidate was ADMITTED —
    # including the all-vetoed case, where a compatible exact duplicate
    # beyond the semantic window would otherwise be inserted as a duplicate.
    if existing is None:
        # Fallback: exact-match dedup.
        norm = _normalize_content(content)
        cache_key = (namespace, norm)
        if dedup_cache is not None:
            # The per-ingest cache was pre-populated with EVERY live row's
            # normalized content at ingest start (and is updated as rows
            # insert), so it is AUTHORITATIVE for exact match: a hit means a
            # duplicate exists (fetch it by id), a miss means none exists (no
            # namespace scan needed — this is what converts the ingest path
            # from O(n²) scans to O(1) lookups, #36 M9).
            hit = dedup_cache.get(cache_key)
            if hit:
                # Issue #376: the value is a bounded ordered id list (oldest
                # first; a legacy single-id value still works). Serve
                # NEWEST first — the pre-#376 single-entry cache served the
                # last-inserted equal row, preserved here as the first
                # candidate — batch-fetch in ONE query, restore cache order,
                # and fall through subject-vetoed candidates.
                ids = list(hit) if isinstance(hit, (list, tuple)) else [hit]
                if isinstance(hit, list):
                    ids = list(reversed(ids))
                rows = conn.execute(
                    "SELECT id, content, tags, type FROM memory "
                    f"WHERE id IN ({','.join('?' * len(ids))}) "
                    "AND superseded_at IS NULL "
                    # PR1: pointer rows are excluded from every dedup lane
                    # (a normal fact must never fold into a pointer; the
                    # prefix test is structural, payload-independent).
                    "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
                    f"{keeper_filter}",
                    tuple(ids),
                ).fetchall() if ids else []
                by_id = {r["id"]: r for r in rows}
                ordered = [(by_id[i], 1.0) for i in ids if i in by_id]
                admitted = _subject_admit(ordered, tags, type_, emit=emit, content=content)
                if admitted:
                    existing, dedup_sim = admitted[0]
            # else: cache miss ⇒ no exact-match duplicate; skip the scan.
        else:
            # No cache (single-row add path): indexed lookup on content_norm
            # (#39 E4). The v8 migration backfilled this column for all rows
            # and created idx_memory_content_norm(namespace, content_norm)
            # WHERE superseded_at IS NULL, so this is O(log N) instead of the
            # former O(n) per-row Python normalize/compare. Fall back to the
            # legacy scan if the column is somehow absent (defensive: a
            # pre-v8 store that has not yet run migrate()).
            # Issue #376: collect the bounded equal-content candidate window
            # (rowid-ascending, LIMIT bound+1 with overflow detection) and
            # fall through subject-vetoed candidates to a compatible
            # runner-up; with no identity inputs the first row is the old
            # LIMIT-1 result, byte-identical.
            try:
                rows = conn.execute(
                    "SELECT id, content, tags, type FROM memory "
                    "WHERE namespace=? AND content_norm=? AND superseded_at IS NULL "
                    # PR1: pointer rows never serve as dedup keepers (see the
                    # cache-hit fetch above for the lane-wide rule).
                    "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
                    f"{keeper_filter}ORDER BY rowid LIMIT ?",
                    (namespace, norm, SUBJECT_MAX_EXACT_CANDIDATES + 1),
                ).fetchall()
                admitted = _subject_admit(
                    [(r, 1.0) for r in rows[:SUBJECT_MAX_EXACT_CANDIDATES]],
                    tags, type_, emit=emit, content=content)
                if admitted:
                    existing, dedup_sim = admitted[0]
            except sqlite3.OperationalError:
                # content_norm column absent (pre-v8, unmigrated store): fall
                # back to the legacy scan so dedup still works. Issue #376:
                # collect normalized-equal rows up to the same hard bound in
                # rowid order instead of stopping at the first match.
                candidates = conn.execute(
                    "SELECT id, content FROM memory "
                    "WHERE namespace=? AND superseded_at IS NULL "
                    # PR1: pointer rows never serve as dedup keepers (see the
                    # cache-hit fetch above for the lane-wide rule).
                    "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
                    f"{keeper_filter}ORDER BY rowid",
                    (namespace,),
                )
                eq: list[tuple[sqlite3.Row, float]] = []
                overflow = False
                for c in candidates:
                    if _normalize_content(c["content"]) == norm:
                        if len(eq) > SUBJECT_MAX_EXACT_CANDIDATES:
                            overflow = True
                            break
                        eq.append((c, 1.0))
                del overflow
                full = conn.execute(
                    "SELECT id, content, tags, type FROM memory WHERE id IN "
                    f"({','.join('?' * len(eq))})",
                    tuple(r["id"] for r, _ in eq),
                ).fetchall() if eq else []
                by_id = {r["id"]: r for r in full}
                ordered = [(by_id[r["id"]], 1.0) for r, _ in eq if r["id"] in by_id]
                admitted = _subject_admit(ordered, tags, type_, emit=emit, content=content)
                if admitted:
                    existing, dedup_sim = admitted[0]
    return existing, dedup_sim, emb

_GLOBAL_NEAR_MISS_STEMS = {
    "global", "globals",
    "userglobal", "globaluser",
    "usersglobal", "globalsusers", "usersusersglobal",
    "userglobals", "globalsuser",
}



# Issue #398: closed marker set for trigger-condition structure. Shared by
# the write-time phrasing advisory (lesson rows without a marker) and the
# write-time conditional-contradiction scan (the NEW row must carry one).
TRIGGER_CONDITION_MARKERS = (
    "when", "whenever", "if", "while", "before", "after", "until",
)
_TRIGGER_MARKER_RE = re.compile(
    r"\b(?:" + "|".join(TRIGGER_CONDITION_MARKERS) + r")\b",
    re.IGNORECASE,
)

# Glue words and generic workflow vocabulary do not establish a shared subject.
_OPPOSITION_STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "but", "not", "never", "always", "with",
    "use", "using", "instead", "your", "you", "we", "it", "its", "this",
    "that", "these", "those", "for", "to", "of", "in", "on", "at", "from",
    "every", "each", "any", "all", "is", "are", "was", "were", "be", "been",
    "verify", "check", "first", "then", "than", "so", "such", "when",
    "whenever", "while", "before", "after", "until", "if",
    "both", "same", "only", "still", "because", "verified", "checking",
    "command", "commands", "python", "python3", "repo", "repository", "test",
    "tests", "issue", "runner", "record",
})


def _opposition_subject_tokens(content: str) -> set[str]:
    tokens = re.split(r"[^a-z0-9_.-]+", content.lower())
    return {
        token
        for raw in tokens
        if len(token := raw.strip("_.-")) > 3
        and token not in _OPPOSITION_STOPWORDS
        and any(char.isalpha() for char in token)
    }


def _hostless_project_warning(warns: list, namespace: str) -> None:
    """Issue #246 WARNING-only guard: flag `project:<owner>/<repo>` keys
    that lack a host segment. Rejection was rejected by review (assumption
    A7): hierarchical two-component namespaces are in legitimate suite use.
    The row stores; the structured warning names the canonical form so the
    silent-strand harm (rows unreachable from scope-resolved recall) is at
    least loud. Fail-open by construction (pure string work)."""
    if not namespace.startswith("project:"):
        return
    value = namespace[len("project:"):]
    parts = value.split("/")
    if len(parts) != 2:
        return
    first = parts[0]
    if not first or "." in first or not parts[1]:
        return  # host present (dotted) or not the owner/repo shape
    if any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
           "0123456789_.-" for c in first + parts[1]):
        return  # unexpected characters: do not guess intent
    canonical = f"project:github.com/{value}"
    warns.append({
        "type": "namespace_project_near_miss",
        "canonical": canonical,
        "message": (
            f"namespace {namespace!r} has no host segment and is unreachable "
            f"from scope-resolved recall; the canonical form is "
            f"{canonical!r} (issue #246)"),
    })
    # The stderr line is printed ONCE by the structured-warning emission
    # (_emit_capture_policy_warnings); a direct print here doubled it
    # (PR #407 review, write-path guards findings).


def _conditional_contradiction_scan(conn, namespace: str, content: str,
                                    warns: list) -> None:
    """Check the most recent live rows for a conditional-opposition notice."""
    _conditional_opposition_notice(content, warns, lambda: conn.execute(
        "SELECT id, content FROM memory "
        "WHERE namespace=? AND superseded_at IS NULL "
        "ORDER BY rowid DESC LIMIT 200", (namespace,),
    ).fetchall())


def _conditional_opposition_notice(content: str, warns: list, load_rows) -> None:
    """Issue #398 item 1: notice-only conditional-opposition detection.

    Fires when the NEW row opposes an existing same-namespace row under a
    condition: negation-polarity disagreement (the v11 write-time guard's
    heuristic, reused) AND the new row carries a trigger-condition marker
    AND the pair shares two or more subject tokens covering at least a fifth
    of the shorter subject token set. Notice-only by design: no
    edge insert, no trust delta, no row rewrite (an untrusted caller-driven
    row must never mutate a pre-existing keeper — PR #393 / issue #373).
    Bounded: the 200 most recent live rows in the namespace."""
    from storelib.consolidate import _polarity_signature
    if not _TRIGGER_MARKER_RE.search(content or ""):
        return
    if not _polarity_signature(content):
        return  # the incident shape pairs a negated conditional against an
        # affirmative unconditional row; require the NEW row to be the
        # negated, conditional one
    new_tokens = _opposition_subject_tokens(content)
    if len(new_tokens) < 2:
        return
    try:
        rows = load_rows()
    except Exception:
        return  # fail-open: the notice is advisory, never load-bearing
    for row in rows:
        existing_content = row["content"] or ""
        if _polarity_signature(existing_content):
            continue  # agreeing polarity is corroboration, not opposition
        existing_tokens = _opposition_subject_tokens(existing_content)
        shared_count = len(new_tokens & existing_tokens)
        shorter_size = min(len(new_tokens), len(existing_tokens))
        if shared_count < 2 or shared_count * 5 < shorter_size:
            continue
        warns.append({
            "type": "contradiction_link",
            "opposes": row["id"],
            "message": (
                f"the new row conditionally opposes existing memory "
                f"{row['id']} (both stay live; review with "
                f"`store.py contradict` if deliberate)"),
        })
        print(
            f"[zmem] contradiction-link: the new row conditionally opposes "
            f"existing memory {row['id']} (both stay live; review with "
            f"`store.py contradict` if the opposition is deliberate)",
            file=sys.stderr,
        )
        return  # first match only: one notice, bounded output


def _phrasing_advisory(type_: str, content: str, warns: list) -> None:
    """Issue #398 item 2: non-blocking trigger-condition lint for lesson
    rows. Facts/preferences are exempt (their shape is legitimately
    narrative); the advisory suggests the `When X, do Y, because Z` form
    through the existing structured warnings channel and never blocks."""
    if type_ != "lesson":
        return
    if _TRIGGER_MARKER_RE.search(content or ""):
        return
    warns.append({
        "type": "phrasing_advisory",
        "detail": "lesson has no trigger-condition marker "
                  "(when/whenever/if/while/before/after/until); prefer the "
                  "'When X, do Y, because Z' form so the row can win the "
                  "retrieval races it was written for",
        "message": (
            "lesson has no trigger-condition marker "
            "(when/whenever/if/while/before/after/until); prefer the "
            "'When X, do Y, because Z' form"),
    })


def _global_near_miss_key(ns: str) -> str:
    """Normalize a namespace for global-near-miss comparison: lowercase, then
    strip separators (space, _, -, :, and .) so the common typos collapse
    together. `.` is included because it is a common typo for `:` on US
    keyboards (`user.global`). `user:global` → `userglobal`;
    `users:global` → `usersglobal`; etc. (PRR-009, swarm-pr-review.)"""
    return re.sub(r"[\s:_\-.]+", "", ns.lower())

def _validate_namespace(conn: sqlite3.Connection, namespace: str) -> str:
    """Validate/canonicalize a namespace at write time.

    - Reject empty/None/whitespace-only namespaces.
    - Reject obvious near-miss variants of the global namespace (e.g.
      ``global``, ``userglobal``, ``users:global``) by raising
      ``CapturePolicyRefusal`` naming the canonical ``user:global``. Such rows
      would be unreachable from every automatic hook (issue #18).
    - Trim surrounding whitespace (intentional canonicalization —
      ``add --namespace "  user:global  "`` stores under ``user:global``).
    - Emit a non-fatal note in the refusal message when existing live rows are
      already stranded under the rejected near-miss namespace, naming the
      count. Reconciliation of those legacy rows is a separate data-hygiene
      task (doctor/consolidate); this guard only prevents NEW ones.

    Project/user keys retain their historical later-colon compatibility.  The
    scoped forms ``fleet:``, ``host:``, ``agent:``, and ``domain:`` require one
    non-empty, colon-free value.  Imported legacy rows remain handled by the
    sync path; this guard applies to new writer admission only.
    """
    if namespace is None or not namespace.strip():
        raise CapturePolicyRefusal(
            "namespace_empty",
            "refusing write: namespace is empty; use 'user:global' for "
            "cross-project knowledge or 'project:<name>' for project-scoped"
        )
    trimmed = namespace.strip()

    # Keep writer admission aligned with auth, MCP, doctor, and scope
    # resolution through the common validator. C0 and DEL receive a specific
    # refusal because they cannot safely pass through subprocess argv.
    if has_namespace_control(trimmed):
        raise CapturePolicyRefusal(
            "namespace_control_chars",
            f"refusing write: namespace {trimmed!r} contains a control character"
        )

    # The canonical form passes through untouched.
    if trimmed == GLOBAL_NAMESPACE:
        return trimmed

    key = _global_near_miss_key(trimmed)
    is_near_miss = key in _GLOBAL_NEAR_MISS_STEMS

    if is_near_miss:
        # Report ALL already-stranded near-miss rows (any variant sharing a
        # global-near-miss stem), not just the exact spelling the operator
        # typed — otherwise the "0 existing" message is misleading when other
        # variants exist. _global_near_miss_key is a Python helper (not a SQL
        # UDF), so pull the distinct live namespaces and count in Python. This
        # is the rare refusal path, so the small scan is acceptable.
        stranded = 0
        try:
            distinct_ns = conn.execute(
                "SELECT namespace FROM memory WHERE superseded_at IS NULL"
            ).fetchall()
            for row in distinct_ns:
                # Count only NON-canonical near-miss rows. The canonical
                # `user:global` also normalizes to "userglobal" (a stem), so
                # without this exclusion healthy global rows would be falsely
                # reported as stranded. (PRR-001, swarm-pr-review.)
                if (row["namespace"] != GLOBAL_NAMESPACE
                        and _global_near_miss_key(row["namespace"]) in _GLOBAL_NEAR_MISS_STEMS):
                    stranded += 1
        except sqlite3.OperationalError:
            stranded = 0
        msg = (
            f"refusing write: namespace {trimmed!r} looks like a misspelling of "
            f"the global namespace; use {GLOBAL_NAMESPACE!r} instead."
        )
        if stranded:
            msg += (
                f" ({stranded} existing live row(s) are already stranded under "
                f"a global-near-miss namespace and are unreachable from the "
                "automatic hooks — they are rekeyed automatically the next time "
                "any current client opens the store (issue #71 C), or rekey them "
                "right now with `rekey-namespace --near-miss-global --confirm`.)"
            )
        raise CapturePolicyRefusal("namespace_global_near_miss", msg)
    if not is_valid_namespace(trimmed):
        raise CapturePolicyRefusal(
            "namespace_invalid",
            f"refusing write: namespace {trimmed!r} is invalid; use "
            "project:<name>, user:<name>, fleet:<name>, host:<name>, "
            "agent:<name>, domain:<name>, or the canonical user:global"
        )
    return trimmed

def rekey_namespace(
    conn: sqlite3.Connection,
    *,
    from_namespace: str | None = None,
    to_namespace: str | None = None,
    near_miss_global: bool = False,
    dry_run: bool = False,
    store_dir: str | Path | None = None,
) -> int:
    """Admin re-key: rewrite the ``namespace`` column of live rows.

    This is the remediation path for legacy rows stranded under a global
    near-miss namespace (``global``, ``userglobal``, …) that the write-time
    ``_validate_namespace`` guard now rejects. Such rows are unreachable from
    every automatic hook (issue #18 "Related observation"); this moves them to a
    reachable namespace (default: ``user:global``) so they surface again.

    Two modes:
      - ``near_miss_global=True``: rekeys EVERY live row whose namespace
        normalizes (via ``_global_near_miss_key``) to a stem in
        ``_GLOBAL_NEAR_MISS_STEMS`` to ``to_namespace`` (default ``user:global``).
        ``from_namespace`` is ignored in this mode.
      - ``near_miss_global=False`` (default): rekeys live rows whose namespace
        exactly equals ``from_namespace`` (case-sensitive) to ``to_namespace``.
        ``from_namespace`` is required in this mode.

    ``to_namespace`` is itself validated (must not itself be a near-miss) so the
    command cannot move rows FROM one dead-letter key TO another.

    FB-031 local coordinated rekey guard: ``store_dir`` is the authoritative
    store directory (whose ``knowledge/`` sidecars are coordinated). When
    omitted it is derived from the EXISTING connection (``PRAGMA
    database_list`` — never a second SQLite handle). While a knowledge
    publication is durably in flight under a source or destination
    namespace, the move is refused with
    ``storelib.rekey.RekeyKnowledgeBusy`` before any SQLite or sidecar
    mutation; both sidecar locks stay held through the namespace commit
    (see ``storelib.rekey.knowledge_rekey_fence``).

    Returns the number of rows rekeyed. ``dry_run`` reports the count and the
    candidate namespaces without writing. The write is a single UPDATE under a
    BEGIN IMMEDIATE transaction; superseded rows are left untouched (history).
    """
    # Resolve the default lazily — GLOBAL_NAMESPACE is defined later in the
    # module, so it cannot be a parameter default (evaluated at def time).
    if to_namespace is None:
        to_namespace = GLOBAL_NAMESPACE
    # Validate the destination: trim, reject empty/whitespace (mirror
    # _validate_namespace's empty rule), and never move rows to another dead
    # letter. Without this, `--to ""` (e.g. an unset shell var) would write an
    # empty namespace — a one-way door, since `--from ""` is treated as missing
    # and rows stranded under "" cannot be rekeyed back. (PRR-002/PRR-013.)
    to_namespace = to_namespace.strip()
    if not to_namespace:
        raise ValueError(
            "refusing rekey: destination namespace is empty; use "
            f"{GLOBAL_NAMESPACE!r} or a project:<name> namespace"
        )
    dest_key = _global_near_miss_key(to_namespace)
    if to_namespace != GLOBAL_NAMESPACE and dest_key in _GLOBAL_NEAR_MISS_STEMS:
        raise ValueError(
            f"refusing rekey: destination {to_namespace!r} is itself a global "
            f"near-miss; use {GLOBAL_NAMESPACE!r}"
        )

    # Build the set of source namespaces to rekey.
    if near_miss_global:
        # Scan distinct live namespaces and keep those that normalize to a stem.
        # EXCLUDE the canonical GLOBAL_NAMESPACE: it also normalizes to
        # "userglobal" (a stem), so without this guard `--near-miss-global
        # --to project:x` would silently bulk-move every legit user:global row
        # to project:x — data corruption of the exact tier this tool exists to
        # remediate. (PRR-001, swarm-pr-review.)
        try:
            distinct = conn.execute(
                "SELECT DISTINCT namespace FROM memory WHERE superseded_at IS NULL"
            ).fetchall()
        except sqlite3.OperationalError:
            distinct = []
        sources = [r["namespace"] for r in distinct
                   if r["namespace"] != GLOBAL_NAMESPACE
                   and _global_near_miss_key(r["namespace"]) in _GLOBAL_NEAR_MISS_STEMS]
    else:
        if not from_namespace or not from_namespace.strip():
            raise ValueError(
                "rekey-namespace needs either --near-miss-global or "
                "--from <namespace>"
            )
        sources = [from_namespace]

    if not sources:
        print("[zmem] rekey-namespace: no matching live rows found.")
        return 0

    # Count candidates.
    placeholders = ",".join("?" * len(sources))
    count = conn.execute(
        f"SELECT COUNT(*) AS n FROM memory "
        f"WHERE superseded_at IS NULL AND namespace IN ({placeholders})",
        sources,
    ).fetchone()["n"]

    print(f"[zmem] rekey-namespace: {count} live row(s) under "
          f"{', '.join(repr(s) for s in sources)} -> {to_namespace!r}")
    if dry_run:
        print("[zmem] rekey-namespace: --dry-run, no rows written.")
        return count

    started_tx = False
    try:
        # FB-031 local coordinated rekey guard: the fence spans the whole
        # BEGIN..UPDATE..COMMIT so both knowledge sidecar locks stay held
        # through the namespace commit (a concurrent capture can never
        # observe pre-move state between the UPDATE and the commit), and
        # the refusal fires BEFORE any SQLite mutation. Lazy import for
        # the same cycle reason as the PR1 guard below.
        from storelib.rekey import (knowledge_rekey_fence,
                                    store_dir_from_conn)
        with knowledge_rekey_fence(
                store_dir if store_dir is not None
                else store_dir_from_conn(conn)) as coordination:
            if coordination is not None:
                coordination.refuse_if_active([*sources, to_namespace])
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
                started_tx = True
            _store_generation.bump_mutation_generation(conn)  # issue #474: mutation invalidates recall reuse
            # PR1 guard (shared authority, single implementation): refuse this
            # bulk move BEFORE any mutation when it would concentrate two live
            # VERIFIED knowledge pointer rows for one exact reserved ref into
            # the destination namespace — get_pointer treats that as store
            # corruption. Lazy import: rekey imports this module's siblings
            # (schema/backup/entity) and its own knowledge imports are lazy, so
            # a top-level import would cycle.
            from storelib.rekey import _refuse_pointer_collisions
            _refuse_pointer_collisions(
                conn,
                lambda row: (to_namespace if row["namespace"] in sources
                             else row["namespace"]))
            conn.execute(
                f"UPDATE memory SET namespace=? "
                f"WHERE superseded_at IS NULL AND namespace IN ({placeholders})",
                [to_namespace, *sources],
            )
            # v10 (issue #60): namespace is an extraction input (project:<suffix>
            # mints a project entity). Re-derive the moved rows' entity links from
            # their NEW namespace in the same transaction so the entity lane never
            # surfaces a rekeyed row under its dead old project identity.
            for rid in [r[0] for r in conn.execute(
                f"SELECT id FROM memory WHERE superseded_at IS NULL "
                f"AND namespace=?", (to_namespace,)
            ).fetchall()]:
                relink_memory(conn, rid)
            if started_tx:
                _commit(conn)
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    print(f"[zmem] rekey-namespace: rekeyed {count} row(s).")
    return count

def _default_taint_for_signal(signal: str) -> str:
    """Store-side default taint for a NEW row whose origin the caller did not
    declare (issue #59, 4.7).

    Grounded signals (test/compile/lint/reviewer/user) are trusted evidence
    (human/closeout/test-grounded), so the row defaults to trusted_internal.
    Any other signal (`none` — an agent's ungrounded self-opinion) is
    untrusted_tool. One derivation shared by every surface, so a row's trust
    never depends on which surface wrote it (the CLI derives here; the remote
    agent surfaces — Hermes/MCP — pass an explicit --taint instead when they
    want to declare a different origin, e.g. untrusted_web).
    """
    return "trusted_internal" if signal in TAINT_TRUSTED_SIGNALS else "untrusted_tool"


def _validated_evidence_ids(
    conn: sqlite3.Connection, evidence_ids: list[str] | tuple[str, ...] | None
) -> list[str]:
    """Canonicalize and prevalidate association endpoints before write effects."""
    from storelib.evidence import _missing_evidence_ids, normalize_evidence_ids

    ids = normalize_evidence_ids(evidence_ids)
    if ids:
        missing = _missing_evidence_ids(conn, ids)
        if missing:
            raise ValueError(f"evidence id not found: {missing[0]}")
    return ids


def _emit_capture_policy_warnings(
    warns: list[dict], *, capture_mode: str
) -> None:
    """Render capture-policy notices before a write transaction begins.

    The capture policy has already decided that the write may proceed. Keep
    that caller-visible notice ahead of a lock failure or a later atomic input
    refusal, while keeping association endpoint validation inside the write
    transaction.
    """
    prefix = "WARNING (advisory, before write attempt)"
    if _normalize_capture_mode(capture_mode) == "auto":
        prefix = "NOTICE (automatic capture sanitized; write pending)"
    for warning in warns:
        print(f"[zmem] {prefix}: {warning['message']}", file=sys.stderr)


def prepare_add_content(*, content: str, source_ref: str = "", tags: str = "",
                        capture_mode: str = "manual") -> tuple[str, str, str, list[dict]]:
    """Apply canonical capture policy and validate the admitted content.

    The owning write path handles authorization, operation-specific validation,
    warning delivery, and durable custody of refused automatic captures.
    """
    content, source_ref, tags, warnings = apply_capture_policy(
        content=content, source_ref=source_ref, tags=tags, capture_mode=capture_mode,
    )
    validate_write_content(content)
    tags, left_out = fit_tags(tags)
    if left_out:
        warnings.append(tags_truncated_warning(left_out))
    return content, source_ref, tags, warnings


def prepare_add_embedding(conn, *, content, source_ref="", tags="", capture_mode="manual",
                          allow_worker=True, inference_lease=None):
    content, _, _, _ = prepare_add_content(
        content=content, source_ref=source_ref, tags=tags, capture_mode=capture_mode,
    )
    options = {} if inference_lease is None else {"inference_lease": inference_lease}
    if source_ref and source_ref.startswith("knowledge:"):
        options["knowledge_ref"] = source_ref
    return prepare_embedding(conn, content, embeddings_module=_embeddings,
                             allow_worker=allow_worker, **options)


def prepare_update_embedding(conn, *, mid, content, tags=None, source_ref=None,
                             capture_mode="manual", exempt_values=frozenset(), allow_worker=True):
    row = conn.execute("SELECT tags, source_ref FROM memory WHERE id=?", (mid,)).fetchone()
    if row is None:
        raise ValueError(f"no memory with id {mid}")
    effective, _, _, _ = apply_capture_policy(
        content=content,
        tags=row[0] if tags is None else tags,
        source_ref=row[1] if source_ref is None else source_ref,
        capture_mode=capture_mode, exempt_values=exempt_values,
    )
    validate_write_content(effective)
    if len(effective) > MAX_CONTENT_CHARS:
        raise ContentTooLarge(
            f"content is {len(effective)} chars, over the {MAX_CONTENT_CHARS} limit")
    return prepare_embedding(conn, effective, embeddings_module=_embeddings,
                             allow_worker=allow_worker)


class _SQLiteAddTransaction:
    """Apply add-side keeper reads and mutations in the caller's transaction."""

    def __init__(self, conn: sqlite3.Connection, namespace: str, *, durable_keeper_only: bool):
        self.conn = conn
        self.namespace = namespace
        self.durable_keeper_only = durable_keeper_only

    def eligible_keeper(self, memory_id: str) -> bool:
        return not self.durable_keeper_only or self.conn.execute(
            "SELECT 1 FROM memory_expiry WHERE memory_id=?", (memory_id,),
        ).fetchone() is None

    def content(self, memory_id: str) -> str | None:
        row = self.conn.execute("SELECT content FROM memory WHERE id=?", (memory_id,)).fetchone()
        return None if row is None else row["content"] or ""

    def exact(self, normalized: str) -> list[sqlite3.Row]:
        keeper_filter = _DURABLE_KEEPER_FILTER if self.durable_keeper_only else ""
        try:
            return self.conn.execute(
                "SELECT id, content, tags, type FROM memory "
                "WHERE namespace=? AND content_norm=? "
                "AND superseded_at IS NULL "
                "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
                f"{keeper_filter}ORDER BY rowid LIMIT ?",
                (self.namespace, normalized, SUBJECT_MAX_EXACT_CANDIDATES),
            ).fetchall()
        except sqlite3.OperationalError:
            return []  # pre-v8 store without content_norm

    def polarity_conflict(self, memory_id: str, content: str) -> bool:
        from storelib.consolidate import dedup_polarity_conflict

        return dedup_polarity_conflict(self.conn, memory_id, content)

    def merge_keeper(self, memory_id: str, *, confidence: float, signal: str,
                     tags: str, taint: str, now: str, marker_tags: str,
                     evidence_ids: list[str]) -> int:
        """Merge the incoming metadata; return the number of tags left out."""
        # Apply the support delta with the metadata so watched columns see
        # one logical update. An untrusted re-observation can worsen taint.
        left_out = _merge_on_dedup(
            self.conn, memory_id, confidence, signal, tags, now=now,
            trust_delta=TRUST_DELTA_SUPPORTS, marker_tags=marker_tags,
        )
        row = self.conn.execute("SELECT taint FROM memory WHERE id=?", (memory_id,)).fetchone()
        keeper_taint = row["taint"] if row and row["taint"] else "trusted_internal"
        self.conn.execute("UPDATE memory SET taint=? WHERE id=?",
                          (worse_taint(keeper_taint, taint), memory_id))

        # The tag union can introduce entities even though the body is unchanged.
        relink_memory(self.conn, memory_id)
        if evidence_ids:
            from storelib.evidence import attach_memory_evidence

            attach_memory_evidence(self.conn, memory_id=memory_id, evidence_ids=evidence_ids)
        return left_out


def resolve_add_keeper(candidates, existing, similarity: float, *, content: str,
                       tags: str, type_: str):
    """Resolve the final add keeper against the transaction's live candidates."""
    keeper_content = candidates.content(existing["id"])
    normalized = _normalize_content(content)
    exact = keeper_content is not None and normalized == _normalize_content(keeper_content)
    retargeted = False
    if not exact:
        # The semantic lane may admit a near match ahead of an equal row.
        # Examine the canonical live exact window and fall through subject vetoes.
        ranked = [(row, 1.0) for row in candidates.exact(normalized)]
        if ranked:
            admitted = _subject_admit(ranked, tags, type_, content=content)
            if admitted and admitted[0][0]["id"] != existing["id"]:
                existing = {"id": admitted[0][0]["id"]}
                similarity = 1.0
                exact = retargeted = True

    # Normalization can collapse newlines in quoted spans. Even rows sharing
    # normalized content can therefore disagree on polarity.
    if candidates.polarity_conflict(existing["id"], content):
        print(
            f"[zmem] dedup skipped: polarity disagreement with "
            f"{existing['id']} (similarity={similarity:.3f}); "
            "rows stay separate and link as contradicts"
        )
        existing = None
    return existing, similarity, exact, retargeted


def add_memory(
    conn: sqlite3.Connection,
    *,
    namespace: str,
    type_: str,
    content: str,
    tags: str = "",
    source_ref: str = "",
    confidence: float | None = None,
    signal: str = "none",
    valid_from: str = "",
    capture_mode: str = "manual",
    taint: str | None = None,
    link_attr_propagate: bool = True,
    _dedup_marker_tags: str = "",
    _dedup_marker_ids: set[str] | None = None,
    evidence_ids: list[str] | tuple[str, ...] | None = None,
    expiry_class: str | None = None,
    inject_until: str | None = None,
    now: str | None = None,
    # #179 (entity_card): lineage + card-refresh bypass.
    update_of: str | None = None,
    force_append: bool = False,
    # PR #393 feedback (issue #373 peer harvest): the caller-driven dedup
    # bypass. False (default) keeps dedup-on-write byte-identically; True
    # skips the _detect_duplicate lookup so the row ALWAYS lands as its own
    # row — the subprocess-boundary equivalent of the ingest-jsonl peer
    # lane's in-process _peer_no_dedup marker, which exists because "the
    # merge READS the keeper and WRITES to it (max-confidence lift, tag
    # union, retrieval_count bump), and no field clamp can undo those".
    skip_dedup: bool = False,
    # #178 (event + memory_occurrence): the occurrence triple.
    occurred_start: str = "",
    occurred_end: str = "",
    mentioned_at: str = "",
    # PR1 (knowledge companion): the internal capability object registered
    # by storelib.knowledge. Appended LAST (the #177/#178 signature lesson)
    # and underscore-private: no CLI/ops/JSONL surface can supply it, so an
    # ordinary writer can never claim a reserved knowledge: ref.
    _knowledge_cap: object | None = None,
    _prepared_embedding: PreparedEmbedding | None = None,
    _capture_op_id: str | None = None,
    _scoped_add: bool = False,
    path_pattern: str = "",
) -> WriteResult:
    # #179 (issue #179, Workstream K PR 8): the two append-only card controls.
    # Both are appended AFTER the live keyword set (the #177/#178 signature
    # lesson) and default to ordinary behavior: update_of=None keeps the
    # lineage column empty, force_append=False keeps dedup-on-write. Only the
    # card refresh path (entity.refresh_entity_card) passes
    # type_=entity_card with force_append=True — an ordinary write with the
    # card type is refused, and an ordinary write carrying the reserved
    # watermark tag is refused BEFORE any mutation, so card rows and their
    # watermarks are born only through the refresh path.
    _card_refresh_write = force_append and type_ == "entity_card"
    if type_ == "entity_card" and not _card_refresh_write:
        raise ValueError(
            "type 'entity_card' is card-refresh-only: card rows are born "
            "only through the refresh path (entity-card build|refresh / "
            "organize cadence), never an ordinary add"
        )
    if not _card_refresh_write:
        for _tok in (tags or "").split(","):
            if _tok.strip().startswith(ENTITY_CARD_WATERMARK_PREFIX):
                raise ValueError(
                    f"tag {_tok.strip()!r} carries the reserved "
                    f"{ENTITY_CARD_WATERMARK_PREFIX}prefix: that watermark is "
                    "minted only by the entity-card refresh path"
                )
        # PR #385 review F-2 (PRR-001): an ordinary write cannot CLAIM a card
        # source_ref either — cards key their structural identity on
        # ``card:<entity_id>`` (reserved-prefix list above), so a forged ref
        # would masquerade as a card in the recall suppression resolution.
        # Refused BEFORE any mutation, exactly like the watermark guard; the
        # refresh path (_card_refresh_write) is the only exempt writer.
        if (source_ref or "").startswith("card:"):
            raise ValueError(
                "source_ref prefix card: is reserved for entity cards: card "
                "rows are born only through the entity-card refresh path, "
                "and an ordinary row cannot claim a card identity"
            )
    # PR1 (knowledge companion): an ordinary write cannot CLAIM a knowledge
    # ref either — pointer rows key their authoritative state on the exact
    # reserved `knowledge:` source_ref, so a forged ref would masquerade as
    # a verified pointer (the same F-2/PRR-001 masquerade class card: fixed).
    # Refused BEFORE any mutation; the ONLY exempt writer is
    # storelib.knowledge.link_pointer, which passes the private capability
    # object registered at its import (identity check — not a flag any
    # serialized surface can carry). The registration STATE is checked too:
    # an unregistered module (None — e.g. after a reload reset the global)
    # fails CLOSED for every caller including the None default, never
    # `None is not None`-open (review round).
    if (_has_knowledge_prefix(source_ref)
            and (_KNOWLEDGE_CAPABILITY is None
                 or _knowledge_cap is not _KNOWLEDGE_CAPABILITY)):
        raise ValueError(
            "source_ref prefix knowledge: is reserved for knowledge "
            "pointers: pointer rows are minted only by the knowledge "
            "companion handler (storelib.knowledge.link_pointer), never an "
            "ordinary add"
        )
    # Capture the pre-policy length: value-span redaction GROWS text
    # ([REDACTED_SECRET] is longer than a short value), so an input that fit
    # the cap can overflow it after redaction. That row has no safe storable
    # form — refuse it (reason unredactable_secret) so the auto-mode CLI
    # caller quarantines it instead of losing it to a ContentTooLarge error
    # (review round: a harvest row at exactly MAX was durably lost this way).
    if path_pattern:
        path_pattern = normalize_pattern(path_pattern)
    pre_policy_len = len(content)
    content, source_ref, tags, warns = prepare_add_content(
        content=content,
        source_ref=source_ref,
        tags=tags,
        capture_mode=capture_mode,
    )
    # Validate the namespace: reject empty and obvious near-miss variants of
    # the global namespace so they cannot be created silently. A row stored
    # under e.g. `global` (instead of `user:global`) is unreachable from every
    # automatic hook (issue #18 "Related observation"). Whitespace is trimmed
    # (intentional — `add --namespace "  user:global  "` canonicalizes).
    namespace = _validate_namespace(conn, namespace)
    # Host-less project near-miss (issue #246, WARNING-only per its
    # resolution): `project:<owner>/<repo>` with no host segment is
    # unreachable from every scope-resolved recall (which derives
    # `project:github.com/<owner>/<repo>`), but REJECTING it would break the
    # legitimate hierarchical namespaces already in suite use (e.g.
    # `project:t03/harvest` fixtures) — the row stores, loudly: a structured
    # warning names the canonical form. Only the exactly-two-component shape
    # with a dotless first component is flagged (a dotted first component is
    # a host; one component is a plain project name).
    _hostless_project_warning(warns, namespace)
    if confidence is None:
        confidence = SIGNAL_CONFIDENCE.get(signal, SIGNAL_CONFIDENCE["none"])

    # Taint: caller-declared origin wins; otherwise derive from the signal
    # (the single store-side derivation every surface shares). An unknown
    # taint value is refused, never silently coerced (fail-closed across every
    # write surface — issue #59, 4.7).
    if taint is None:
        taint = _default_taint_for_signal(signal)
    else:
        taint = validate_taint(taint)

    # Enforce the single content-size cap on the CLI/local add path too —
    # previously only ingest-jsonl rejected oversize content, so a >65k row
    # written here broke Tier-3 sync import on another box (#36 M17).
    if len(content) > MAX_CONTENT_CHARS:
        if pre_policy_len <= MAX_CONTENT_CHARS:
            # The ORIGINAL input fit; only redaction growth overflowed the
            # cap. There is no safe storable form of this row.
            raise _capture_refusal(REASON_UNREDACTABLE_SECRET)
        raise ContentTooLarge(
            f"content is {len(content)} chars, over the {MAX_CONTENT_CHARS} limit"
        )

    _emit_capture_policy_warnings(warns, capture_mode=capture_mode)

    # v15 (#173): one clock per writer transaction. `now` is a fixed UTC value
    # supplied by tests; production passes None and gets a single `now_iso()`.
    # Validation runs BEFORE the first INSERT (AC3) so a refused write leaves no
    # partial row, and the same `tx_now` stamps every timestamp this transaction
    # writes (AC7's single-timestamp invariant).
    tx_now = now if now is not None else now_iso()
    expiry_class_eff, inject_until_eff = _resolve_expiry(
        type_, expiry_class, inject_until, tx_now
    )
    # v17 (#178): same validation discipline — before the first INSERT.
    occurrence_eff = _resolve_occurrence(
        type_, occurred_start, occurred_end, mentioned_at, tx_now
    )
    if _capture_op_id is not None:
        if (_normalize_capture_mode(capture_mode) != "auto" or conn.in_transaction
                or _prepared_embedding is not None or _knowledge_cap is not None
                or force_append or update_of is not None or not link_attr_propagate):
            raise ValueError("capture operation ID requires a standalone automatic add")
        if path_pattern:
            raise ValueError("a keyed automatic capture cannot carry a path pattern")
        from storelib.capture_write import submit

        # The queue contains only the policy-screened, validated write intent.
        # Generated wall time stays outside the immutable operation fingerprint.
        result = submit(conn, _capture_op_id, {
            "namespace": namespace, "type_": type_, "content": content,
            "tags": tags, "source_ref": source_ref, "confidence": confidence,
            "signal": signal, "valid_from": valid_from, "taint": taint,
            "evidence_ids": _validated_evidence_ids(conn, evidence_ids),
            "expiry_class": expiry_class, "inject_until": inject_until, "now": now,
            "skip_dedup": skip_dedup, "occurred_start": occurred_start,
            "occurred_end": occurred_end, "mentioned_at": mentioned_at,
        })
        result.warnings[:0] = warns
        return result
    if (not conn.in_transaction
            and (os.environ.get("ZMEM_EMBED_PROFILE") or "").strip().lower() == "managed"):
        _validated_evidence_ids(conn, evidence_ids)
    if _prepared_embedding is None:
        if conn.in_transaction:
            _prepared_embedding = prepare_nested_embedding(content, embeddings_module=_embeddings)
        else:
            _prepared_embedding = prepare_embedding(conn, content, embeddings_module=_embeddings)
    _prepared_embedding.vector_for(content)

    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        _store_generation.bump_mutation_generation(conn)  # issue #474: mutation invalidates recall reuse

        # Validate inside the transaction before dedup/model work. A missing
        # endpoint is an atomic input refusal, never a partial write.
        normalized_evidence_ids = _validated_evidence_ids(conn, evidence_ids)

        # Dedup-on-write: semantic similarity (if embeddings available) or exact
        # match fallback. Semantic dedup catches paraphrases the exact-match miss.
        # Shared with ingest-jsonl (Tier 3 sync import), which must apply the same
        # dedup-on-write semantics to incoming rows without duplicating this logic.
        _warn_fake_active_once()
        _bypass = force_append or skip_dedup
        scope_plan = None
        durable_keeper_only = inject_until_eff is None
        transaction = _SQLiteAddTransaction(conn, namespace, durable_keeper_only=durable_keeper_only)
        if _scoped_add and not _bypass:
            from storelib.scoped_add import plan_add, sqlite_candidates

            emb = _prepared_embedding.vector_for(content, conn=conn)
            candidates = sqlite_candidates(conn, namespace, include_expiry=durable_keeper_only,
                                           live_at=None if durable_keeper_only else tx_now)
            scope_plan = plan_add(candidates, content=content, tags=tags, type_=type_,
                                  confidence=confidence, taint=taint, signal=signal,
                                  embedding=emb, durable_keeper_only=durable_keeper_only)
            warns.extend(scope_plan["warnings"])
            keeper_id = scope_plan["keeper_id"]
            existing = {"id": keeper_id} if keeper_id is not None else None
            dedup_sim, add_fold_exact = scope_plan["similarity"], scope_plan["exact"]
            exact_row_retargeted = False
        else:
            existing, dedup_sim, emb, _legacy = call_detect_duplicate(
                _detect_duplicate, conn, content, namespace, tags=tags,
                type_=type_, emit=not _bypass, prepared=_prepared_embedding,
                durable_keeper_only=durable_keeper_only,
                live_at=None if durable_keeper_only else tx_now)
            if _bypass:
                # A card refresh or an untrusted peer insert must append
                # without mutating any already-established keeper.
                existing = None
            if existing is not None and not transaction.eligible_keeper(existing["id"]):
                existing = None
            if existing:
                existing, dedup_sim, add_fold_exact, exact_row_retargeted = resolve_add_keeper(
                    transaction, existing, dedup_sim, content=content, tags=tags, type_=type_,
                )

        if existing:
            # The search above does not read patterns. An equal row with this
            # pattern is the better keeper; without one, the add still folds.
            kept_pattern = conn.execute(
                "SELECT path_pattern FROM memory WHERE id=?",
                (existing["id"],)).fetchone()[0]
            if kept_pattern != path_pattern:
                twin = _equal_row_with_pattern(
                    conn, namespace=namespace, mid="", content=content, tags=tags,
                    type_=type_, pattern=path_pattern, durable_only=durable_keeper_only)
                if twin:
                    existing, dedup_sim, add_fold_exact = {"id": twin}, 1.0, True
                    kept_pattern = path_pattern
            if exact_row_retargeted:
                # Fires only here — after EVERY fold-rejection guard (polarity
                # above, and there is no further add-path rejection) has
                # accepted the final keeper (Stage-B review rounds 2-3: a
                # notice that promises a merge before the guards decide can
                # contradict a subsequent decline).
                print(
                    "[zmem] dedup re-ranked: the top semantic "
                    "candidate was not content-exact; merging "
                    "into the exact live row "
                    f"{existing['id']} instead"
                )
            marker_tags = (
                _dedup_marker_tags
                if _dedup_marker_tags and _dedup_marker_ids
                and existing["id"] in _dedup_marker_ids else ""
            )
            keeper_content = transaction.content(existing["id"])
            left_out = transaction.merge_keeper(
                existing["id"], confidence=confidence, signal=signal, tags=tags,
                taint=taint, now=tx_now, marker_tags=marker_tags, evidence_ids=normalized_evidence_ids,
            )
            if left_out:
                warns.append(tags_truncated_warning(left_out, existing["id"]))
            renewed = _renew_expired_keeper(
                conn, existing["id"], expiry_class=expiry_class_eff,
                inject_until=inject_until_eff, tx_now=tx_now)
            kept_expiry = conn.execute(
                "SELECT expiry_class, inject_until FROM memory_expiry WHERE memory_id=?",
                (existing["id"],)).fetchone()
            if started_tx:
                _commit(conn)
            report_left_out_tags(left_out, existing["id"])
            if path_pattern and kept_pattern != path_pattern:
                note = ("the supplied path pattern was not applied to existing "
                        f"memory {existing['id']}; set it with update --id ... "
                        "--path-pattern")
                print(f"[zmem] dedup: {note}")
                warns.append({"type": "path_pattern_not_applied",
                              "keeper": existing["id"], "message": note})
            # v15 (#173 PR-review F03): a dedup fold keeps the KEEPER's expiry
            # metadata (the v12 corroboration-only precedent) — make the
            # discard of the caller's resolved pair VISIBLE instead of silent.
            if renewed:
                print(f"[zmem] dedup: expired memory {existing['id']} renewed; "
                      f"it is active until {inject_until_eff}")
            elif expiry_class_eff is not None:
                note = (
                    f"existing memory {existing['id']} kept its "
                    "own expiry metadata; the supplied expiry_class/"
                    "inject_until were not applied"
                )
                print(f"[zmem] dedup: {note}")
                if (kept_expiry is None
                        or tuple(kept_expiry) != (expiry_class_eff, inject_until_eff)):
                    warns.append({"type": "expiry_not_applied",
                                  "keeper": existing["id"], "message": note})
            # v17 (#178): a dedup fold keeps the KEEPER's occurrence data —
            # the discarded row's resolved range is never inserted (no new
            # memory id exists to carry it).
            if occurrence_eff is not None:
                print(
                    f"[zmem] dedup: existing memory {existing['id']} kept its "
                    "own occurrence data; the supplied occurred_start/"
                    "occurred_end were not applied"
                )
            # #469 AC1: a fold discards the INCOMING content entirely (the
            # keeper's content is untouched; only confidence/signal/tags/
            # taint/trust merge). Disclose that disposition explicitly — the
            # refresh notice below names the keeper and similarity but never
            # says the caller's content was dropped, which read as "merged".
            # PR #470 review: on the exact-match lane the identical text IS
            # already stored as the keeper, so the near-dup wording ("not
            # stored anywhere" + re-add advice) would be false there — give
            # that lane its own truthful line. The --no-dedup hint names its
            # command because only store.py add has the flag
            # (apply-ops/organize/episodes folds print this line too).
            # Issue #472 sibling fix: exactness is NORMALIZED CONTENT
            # EQUALITY, not similarity — distinct strings can share an
            # embedding (collision probe: two different words fold at
            # similarity=1.000 under the fake profile), and the similarity
            # key would falsely call such content "exactly contained".
            # PR #485 review: the exactness decision now rides the IN-TX
            # content_norm re-rank above (add_fold_exact), computed against
            # ANY live row — not a post-commit re-read of the top-1 row
            # (which both raced a concurrent purge and missed the true exact
            # keeper sitting behind a colliding candidate).
            if not add_fold_exact:
                print(f"[zmem] dedup: existing memory {existing['id']} folded the "
                      f"incoming add — the incoming content was NOT stored "
                      f"(only metadata merged); the incoming content is not "
                      f"stored anywhere (similarity={dedup_sim:.3f}). "
                      "Re-phrase it as distinct content, or pass --no-dedup "
                      "(a store.py add flag) to store it as its own row")
            else:
                print(f"[zmem] dedup: existing memory {existing['id']} already "
                      f"contains this content (normalized-equal; similarity="
                      f"{dedup_sim:.3f}) — nothing new was stored; the "
                      "equivalent text is already stored in that row")
            print(f"[zmem] dedup: existing memory {existing['id']} refreshed "
                  f"(similarity={dedup_sim:.3f}, threshold={DEDUP_SIMILARITY_THRESHOLD})")
            return WriteResult(existing["id"], warnings=warns, deduped=True,
                               fold_exact=add_fold_exact, keeper_content=keeper_content)

        mid = str(uuid.uuid4())
        shash = _source_hash(source_ref)
        ts = tx_now
        if not valid_from:
            valid_from = ts

        # Determine embedding model name for the embedding_model column.
        # Use the same validated profile as the prepared vector.
        emb_model = _profiles.embedding_model_name(
            _prepared_embedding.profile
        ) if emb is not None else ""
        # This insert-site guard is the PRIMARY warning site (the warning was
        # moved out of _detect_duplicate, which runs before dedup resolution and
        # would consume the one-time flag on a no-op duplicate add). See
        # _warn_degraded_embeddings_once.
        if emb is None:
            _warn_degraded_embeddings_once(content, managed=_prepared_embedding.profile == "managed",
                                           diagnostic=_prepared_embedding.availability)

        conn.execute(
            """INSERT INTO memory
               (id, namespace, type, content, tags, source_ref, source_hash,
                confidence, signal, valid_from, superseded_at, ingestion_ts,
                retrieval_count, last_retrieved, embedding, embedding_model, embedded_at,
                content_norm, valid_until, update_of, taint, path_pattern)
               VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,0,?,?,?,?,?,'', ?, ?, ?)""",
            (mid, namespace, type_, content, tags, source_ref, shash,
             confidence, signal, valid_from, ts, ts, emb, emb_model,
             ts if emb is not None else None, _normalize_content(content),
             update_of or "", taint, path_pattern),
        )
        _clear_content_norm_dirty(conn, mid)
        # Insert into vec0 table if we have an embedding.
        if emb is not None:
            try:
                conn.execute(
                    "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)",
                    [emb, mid],
                )
            except sqlite3.OperationalError:
                pass  # vec0 table not available — embedding stored in memory table only
        # v15 (#173): same-transaction side-table write. `expiry_class_eff` is
        # non-None only for a valid state row (validation ran above, before the
        # first INSERT), so this is guarded by presence rather than re-checking
        # the type. REPLACE keeps an identical re-add idempotent.
        if expiry_class_eff is not None:
            conn.execute(
                "INSERT OR REPLACE INTO memory_expiry "
                "(memory_id, inject_until, expiry_class) VALUES (?,?,?)",
                (mid, inject_until_eff, expiry_class_eff),
            )
        # v17 (#178): same-transaction occurrence write. INSERT OR REPLACE is a
        # sanctioned deviation from the issue's literal duplicate-key exit-2
        # clause: the v15 memory_expiry precedent — a fresh add mints a new
        # memory id so a duplicate PK only arises on an idempotent re-add,
        # which must succeed, not exit 2. `occurrence_eff` is
        # non-None only for a valid event row (validation ran above, before
        # the first INSERT). REPLACE keeps an identical re-add idempotent.
        if occurrence_eff is not None:
            conn.execute(
                "INSERT OR REPLACE INTO memory_occurrence "
                "(memory_id, occurred_start, occurred_end, mentioned_at) "
                "VALUES (?,?,?,?)",
                (mid, occurrence_eff[0], occurrence_eff[1], occurrence_eff[2]),
            )
        # v10 (issue #60, 5.2): deterministic entity extraction on every add.
        # Same transaction as the INSERT, so a failed link rolls back the row.
        link_memory_entities(
            conn, mid, content=content, tags=tags, namespace=namespace,
        )
        # v11 (issue #61, 6.2/6.4): automatic neighbor linking — the
        # namespace-aware neighbors above the link threshold become
        # `related` (or `contradicts` on polarity disagreement, with the
        # −0.10 trust event), and their tags/entity links absorb the new
        # row's (attribute evolution; content is never rewritten). Same
        # transaction as the INSERT: a failed link pass rolls back the write.
        link_report = generate_links_on_write(
            conn, mid, content=content, namespace=namespace, tags=tags, emb=emb,
            propagate_tags=link_attr_propagate, type_=type_,
            planned_neighbors=scope_plan["neighbors"] if scope_plan is not None else None,
        )
        if link_report["related"] or link_report["contradicts"]:
            print(f"[zmem] links: +{link_report['related']} related, "
                  f"+{link_report['contradicts']} contradicts "
                  f"(threshold={_link_threshold_now()})")
        if normalized_evidence_ids:
            from storelib.evidence import attach_memory_evidence
            attach_memory_evidence(conn, memory_id=mid, evidence_ids=normalized_evidence_ids)
        # Issue #398 write-time guards (advisory/notice-only, bounded,
        # fail-open): conditional-contradiction notice + lesson phrasing
        # advisory. The row has already been inserted; these never block,
        # never mutate other rows, and ride the structured warnings channel.
        try:
            _conditional_contradiction_scan(conn, namespace, content, warns)
        except Exception:
            pass
        try:
            _phrasing_advisory(type_, content, warns)
        except Exception:
            pass
        if started_tx:
            _commit(conn)
        if emb is None:
            _append_embedding_unavailable(warns, _prepared_embedding)
        print(f"[zmem] added memory {mid} (ns={namespace}, type={type_}, signal={signal}, conf={confidence}"
              f"{', embedded' if emb is not None else ''})")
        return WriteResult(mid, warnings=warns, tagged_neighbors=link_report["tagged"])
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise

DEDUP_SIMILARITY_THRESHOLD = _env_float("ZMEM_DEDUP_THRESHOLD", 0.85)


def _update_fold_threshold() -> float:
    """Strict reader for ZMEM_UPDATE_FOLD_THRESHOLD (issue #472).

    Unlike ``_env_float`` (which never raises and silently falls back), this
    knob REFUSES malformed values loudly: it is the gate that decides whether
    an update's content is stored or dropped, so a garbage value must never
    silently become the default. Read lazily at update entry (never at import
    time — an eager parse would break unrelated commands), BEFORE the step-1
    tombstone, so a refusal writes nothing.

    Semantics: unset -> 1.0 (exact-content-only folding). Values >= 1.0 are
    VALID and mean the same. A value < 1.0 opts into near-dup semantic folding
    (those folds disclose the content drop on both output surfaces). Must be
    finite and > 0.
    """
    raw = os.environ.get("ZMEM_UPDATE_FOLD_THRESHOLD")
    if raw is None:
        return 1.0
    text = raw.strip()
    if not text:
        raise ValueError(
            "[zmem] ZMEM_UPDATE_FOLD_THRESHOLD is set but empty — unset it "
            "or set it to a number in (0, 1] or any value >= 1.0 (values "
            ">= 1.0 mean exact-content-only folding; values < 1.0 enable "
            "near-dup folding with disclosure)"
        )
    try:
        value = float(text)
    except ValueError:
        raise ValueError(
            f"[zmem] ZMEM_UPDATE_FOLD_THRESHOLD={raw!r} is not a number — "
            "set it to a value in (0, 1] or any value >= 1.0 (values "
            ">= 1.0 mean exact-content-only folding; values < 1.0 enable "
            "near-dup folding with disclosure)"
        ) from None
    if not 0.0 < value < float("inf"):
        raise ValueError(
            f"[zmem] ZMEM_UPDATE_FOLD_THRESHOLD={raw!r} is out of range — "
            "it must be finite and greater than 0 (values >= 1.0 mean "
            "exact-content-only folding; values < 1.0 enable near-dup "
            "folding with disclosure)"
        )
    return value

# Issue #376: frozen observability seam. Process-local int, incremented
# once per candidate-row subject-compatibility EVALUATION (only when both
# the incoming row and the candidate carry at least one task identity).
# Read by the frozen acceptance contract (tests/test_subject_dedup_contract.py)
# to prove candidate work stays bounded; not persisted anywhere.
SUBJECT_COMPAT_EVALS = 0

# Issue #376: hard bound on equal-content candidate collection for the
# indexed exact lane, the legacy exact scan, and the ingest cache window
# (one slot reserved for overflow detection: collect LIMIT bound+1, walk
# the first bound). Fail-safe: overflow stops collection, never scans on.
SUBJECT_MAX_EXACT_CANDIDATES = 32

# Signal rank for merge: higher = stronger.

_SIGNAL_RANK = {"test": 5, "compile": 4, "lint": 3, "reviewer": 2, "user": 2, "none": 1}


def _equal_row_with_pattern(conn, *, namespace: str, mid: str, content: str, tags,
                            type_, pattern: str, durable_only: bool) -> str | None:
    """A live row with equal text and this path pattern, or None (#738).

    The usual search for a keeper does not read patterns. Of two rows with equal
    text it can give the one with another pattern.
    """
    from storelib.consolidate import dedup_polarity_conflict

    rows = conn.execute(
        "SELECT id, content, tags, type FROM memory "
        "WHERE namespace=? AND content_norm=? "
        "AND superseded_at IS NULL AND id<>? "
        "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%') "
        f"{_DURABLE_KEEPER_FILTER if durable_only else ''}"
        "AND path_pattern=? ORDER BY rowid LIMIT ?",
        (namespace, _normalize_content(content), mid, pattern,
         SUBJECT_MAX_EXACT_CANDIDATES)).fetchall()
    admitted = _subject_admit([(row, 1.0) for row in rows], tags, type_,
                              emit=False, content=content)
    if not admitted or dedup_polarity_conflict(conn, admitted[0][0]["id"], content):
        return None
    return admitted[0][0]["id"]


def _subject_admit(ranked, tags, type_, emit: bool = True,
                   content: str | None = None):
    """Issue #376: filter ranked ``(row, sim)`` candidates by task-subject
    compatibility, in rank order, falling through vetoed candidates.

    ``tags is None`` means the caller supplied no identity inputs (legacy
    4-arg detector contract): the ranked list is returned untouched so
    behavior stays byte-identical. A candidate missing tags/type columns
    (legacy rows fetched before this change) is back-filled by id. Each
    candidate whose BOTH sides carry identity increments the
    SUBJECT_COMPAT_EVALS seam once; each vetoed above-threshold candidate
    prints the stable privacy-safe veto line exactly once (reachable even
    when a compatible runner-up is later selected, and when ALL candidates
    are vetoed — the caller then inserts as its own row).
    """
    global SUBJECT_COMPAT_EVALS
    if tags is None:
        return list(ranked)
    from storelib import subject as _subject
    out = []
    for row, sim in ranked:
        keys = row.keys()
        cand_tags = row["tags"] if "tags" in keys else None
        cand_type = row["type"] if "type" in keys else None
        cand_content = row["content"] if "content" in keys else None
        if cand_tags is None or cand_type is None:
            out.append((row, sim))
            continue
        # These helpers receive raw ``cand_tags`` so inherited stored automatic
        # metadata survives a generic keeper's transient re-derivation.
        both_identified = bool(
            _subject._identities_for_merge(tags, content)
            and _subject._identities_for_merge(cand_tags, cand_content)
        )
        if _subject.merge_inadmissible(
            tags, type_, content, cand_tags, cand_type, cand_content,
        ):
            if emit:
                # Keep the frozen observability seam for ordinary explicit
                # subject checks and for the narrow automatic-value guard.
                if both_identified or (
                    _subject._capture_identities_for_merge(tags, content)
                    & _subject._capture_identities_for_merge(cand_tags, cand_content)
                ):
                    SUBJECT_COMPAT_EVALS += 1
                print(_subject.veto_line(row["id"], sim))
            continue
        if both_identified and emit:
            SUBJECT_COMPAT_EVALS += 1
        out.append((row, sim))
    return out



def call_detect_duplicate(
    detector, conn, content: str, namespace: str, *, dedup_cache=None,
    tags=None, type_=None, emit=True, prepared_managed=None, prepared=None, durable_keeper_only=False,
    live_at=None,
):
    """Issue #376: invoke the CALLER-INSTALLED ``detector`` (the per-module
    ``_detect_duplicate`` global — monkeypatch-replaceable) with
    identity inputs when its signature accepts them (per-call
    ``inspect.signature`` binding — the binding is a monkeypatch-replaceable
    module global; a BINDING TypeError selects the plain 4-arg call and the
    caller must apply the subject veto site-side after re-fetching the
    candidate's metadata; an INTERNAL TypeError during execution always
    propagates). ``emit=False`` suppresses the veto line and the
    SUBJECT_COMPAT_EVALS increment on paths whose dedup result is discarded
    (force_append / skip_dedup bypasses — UR-6).

    Returns ``(existing, similarity, embedding, legacy)``.
    """
    import inspect

    signature = inspect.signature(detector)
    try:
        signature.bind(
            conn, content, namespace, dedup_cache=dedup_cache,
            tags=tags, type_=type_, emit=emit,
        )
    except TypeError:
        out = detector(conn, content, namespace, dedup_cache=dedup_cache)
        return out[0], out[1], out[2], True
    options = dict(dedup_cache=dedup_cache, tags=tags, type_=type_, emit=emit)
    if "durable_keeper_only" in signature.parameters:
        options["durable_keeper_only"] = durable_keeper_only
    if live_at is not None and "live_at" in signature.parameters:
        options["live_at"] = live_at
    if prepared is not None and "prepared" in signature.parameters:
        options["prepared"] = prepared
    if prepared_managed is not None and "prepared_managed" in signature.parameters:
        options["prepared_managed"] = prepared_managed
    out = detector(conn, content, namespace, **options)
    return out[0], out[1], out[2], False


def _find_semantic_duplicate(
    conn: sqlite3.Connection, embedding: bytes, namespace: str,
    threshold: float = DEDUP_SIMILARITY_THRESHOLD, *, window: bool = False,
) -> tuple[sqlite3.Row | None, float] | list[tuple[sqlite3.Row, float]]:
    """Find the closest existing memory by embedding cosine similarity.

    Issue #58, 3.2: namespace-aware dedup window. Uses the shared
    ``_vec_knn_in_namespace`` helper so the dedup window widens by
    ``ZMEM_VEC_NS_OVERFETCH_DEFAULT`` (default 8) and a same-namespace
    paraphrase cannot be crowded out by a foreign namespace dominating
    the global vec0 neighborhood. The threshold stays at
    ``DEDUP_SIMILARITY_THRESHOLD`` (0.85); cross-namespace merge is
    still blocked by the helper's namespace filter.

    Returns ``(row, similarity)`` or ``(None, 0.0)`` when no same-
    namespace duplicate above threshold was found.

    Issue #376: with ``window=True`` the return is the RANKED list of ALL
    above-threshold candidates in the KNN window (bounded by k), so the
    caller can fall through a subject-vetoed nearest to a compatible
    runner-up. The compat shape (``window=False``) is unchanged.
    """
    # Ask for 5 vec rows; PRR-012 fix: pass overfetch=None so the helper
    # honors ZMEM_VEC_NS_OVERFETCH exactly like the recall path (the
    # previous explicit overfetch=8 silently ignored the env override).
    knn = _vec_knn_in_namespace(
        conn, embedding, namespaces=[namespace], k=5, overfetch=None,
    )
    if not knn:
        return [] if window else (None, 0.0)

    ranked: list[tuple[sqlite3.Row, float]] = []
    for mid, distance in knn:
        # sqlite-vec distance is cosine distance (0 = identical, 2 = opposite).
        # Convert to cosine similarity: sim = 1 - distance.
        similarity = 1 - distance
        if similarity >= threshold:
            row = conn.execute(
                "SELECT id, confidence, signal, tags, type, content FROM memory "
                "WHERE id=? AND superseded_at IS NULL AND namespace=? "
                # PR1 (knowledge companion): pointer rows are excluded from
                # the SEMANTIC dedup lane too — the vec0 KNN is namespace-
                # filtered but prefix-blind, so the re-fetch carries the
                # reserved-ref predicate (a normal fact must never fold into
                # a pointer row, however similar its payload text).
                "AND (source_ref IS NULL OR source_ref NOT LIKE 'knowledge:%')",
                (mid, namespace),
            ).fetchone()
            if row:
                if window:
                    ranked.append((row, similarity))
                else:
                    return row, similarity
    if window:
        return ranked
    return None, 0.0

def dedup_metadata_changes(
    keeper, new_confidence: float, new_signal: str, new_tags: str,
    *, trust_delta: float = 0.0, marker_tags: str = "",
) -> dict:
    """Compute the keeper's canonical metadata changes without writing to a store."""
    return _dedup_changes(keeper, new_confidence, new_signal, new_tags,
                          trust_delta=trust_delta, marker_tags=marker_tags)[0]


def _dedup_changes(
    keeper, new_confidence: float, new_signal: str, new_tags: str,
    *, trust_delta: float, marker_tags: str,
) -> tuple[dict, int]:
    """The changes, and the number of tags that did not fit in the keeper."""
    merged_confidence = max(keeper["confidence"], new_confidence)
    old_rank = _SIGNAL_RANK.get(keeper["signal"], 1)
    new_rank = _SIGNAL_RANK.get(new_signal, 1)
    merged_signal = new_signal if new_rank > old_rank else keeper["signal"]
    merged_tags, left_out = join_tags(keeper["tags"], new_tags, marker_tags)
    merged_trust = keeper["trust_score"]
    if trust_delta:
        merged_trust = round(max(0.0, min(1.0, merged_trust + trust_delta)), 10)

    # SQLite has triggers watching confidence, tags, and trust_score. Omit
    # unchanged values so a re-observation preserves their update behavior.
    changes = {"signal": merged_signal}
    for column, value, prior in (
        ("confidence", merged_confidence, keeper["confidence"]),
        ("tags", merged_tags, keeper["tags"] or ""),
        ("trust_score", merged_trust, keeper["trust_score"]),
    ):
        if value != prior:
            changes[column] = value
    return changes, left_out


def _merge_on_dedup(
    conn: sqlite3.Connection, mid: str, new_confidence: float, new_signal: str, new_tags: str,
    *, now: str, trust_delta: float = 0.0, marker_tags: str = "",
) -> int:
    """Merge a re-observed memory: upgrade confidence/signal/tags if stronger.

    Returns the number of tags that did not fit in the keeper (issue #722).

    v12 (issue #64): the usage-feedback counters (applied_count/violated_count)
    are deliberately NOT merged — the KEEPER keeps its own feedback history.
    A re-observation is exposure of the same memory, not new usage evidence:
    the observer never applied/violated anything, so importing the incoming
    row's counters (or max-ing them) would fabricate ladder eligibility for
    feedback that was never given. Same policy as the write-time dedup path:
    counters move only through the explicit `feedback` CLI.

    v15 (#173): ``now`` is REQUIRED and is the caller's transaction clock —
    this helper no longer calls ``now_iso()`` internally, so the
    ``last_retrieved`` it writes is the same ``tx_now`` the surrounding
    transaction stamps everywhere else (AC7's single-timestamp invariant). All
    four call sites (add-dedup, update-dedup, consolidate absorb, sync ingest
    fold) pass their own ``tx_now``.
    """
    row = conn.execute(
        "SELECT confidence, signal, tags, trust_score FROM memory WHERE id=?", (mid,)
    ).fetchone()

    if not row:
        return 0

    changes, left_out = _dedup_changes(
        row, new_confidence, new_signal, new_tags,
        trust_delta=trust_delta, marker_tags=marker_tags,
    )
    assignments = ["signal=?", "last_retrieved=?",
                   "retrieval_count=retrieval_count+1"]
    params = [changes.pop("signal"), now]
    for column, value in changes.items():
        assignments.append(f"{column}=?")
        params.append(value)
    conn.execute(
        "UPDATE memory SET " + ", ".join(assignments) + " WHERE id=?",
        (*params, mid),
    )
    return left_out

def supersede_memory(
    conn: sqlite3.Connection, mid: str, reason: str = "", *, at: str | None = None,
    expected_namespace: str | None = None,
) -> bool:
    """Tombstone a memory (mark superseded_at). Does not delete — keeps history.

    ``at`` overrides the superseded_at timestamp (default: now). ingest-jsonl
    uses this to apply a remote tombstone with the ORIGINATING store's
    superseded_at, not the local ingest time — otherwise two synced copies of
    the same tombstone would disagree on when it happened.

    ``expected_namespace`` (issue #109) makes the tombstone CONDITIONAL on the
    target row's namespace: when set and the row lives in a different
    namespace, nothing is written and a ValueError refusal is raised (the CLI
    maps it to the stable exit-2 ``[zmem] namespace guard:`` line). The check
    and the UPDATE run inside this function's own ``BEGIN IMMEDIATE``
    transaction (the CLI path opens a fresh connection, so the pair is
    serialized — no cross-process rekey can land between them); callers that
    pass an already-open transaction rely on the caller's own atomicity, and
    the namespace predicate on the UPDATE itself is the fail-closed backstop
    there. The MCP server pins the scoped token's verified namespace through
    this flag so a namespace-scoped fleet token can never tombstone a row
    outside its allow-list, even under a concurrent rekey race.

    v9 (issue #59, 4.3/4.4): the tombstone ALSO writes ``valid_until`` (same
    timestamp). Point-in-time as-of recall DROPS the ``superseded_at IS NULL``
    filter (a historically-superseded row may have been valid at that instant),
    so a tombstoned row with an empty valid_until would be "valid at every T"
    and resurrect at as-of. ``valid_until`` is the row's real exclusivity end:
    as-of T returns the row only while ``valid_until > T``. ``at`` is applied to
    BOTH columns so a remote tombstone's validity interval matches the
    originating store exactly.

    PR-review PRR-B (issue #59 review round): an ALREADY-tombstoned row is
    REFUSED, never re-tombstoned. Overwriting superseded_at/valid_until with a
    newer now would MOVE the validity end forward (an as-of query in
    (old_end, new_end] would resurrect a dead fact) and destroy the original
    audit reason — a mutation of append-only history. Mirrors update_memory's
    same-condition refusal. ingest-jsonl guards liveness itself before calling
    (sync.py applies remote tombstones only to live local rows), so this guard
    never blocks a legitimate sync.
    """
    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        _store_generation.bump_mutation_generation(conn)  # issue #474: mutation invalidates recall reuse
        row = conn.execute(
            "SELECT id, superseded_at, namespace, source_ref FROM memory WHERE id=?",
            (mid,),
        ).fetchone()
        if not row:
            print(f"[zmem] no memory with id {mid}", file=sys.stderr)
            if started_tx and conn.in_transaction:
                conn.rollback()
            return False
        # Issue #109: the namespace guard fires BEFORE the liveness reveal so
        # a scoped caller cannot use the refusal text as a cross-namespace
        # oracle (a foreign already-tombstoned row is denied on namespace,
        # never on already-superseded). Identity check, not truthiness: an
        # explicitly supplied empty expectation matches no namespace and must
        # fail closed, never fall through to the unguarded path (PR feedback).
        if expected_namespace is not None and row["namespace"] != expected_namespace:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                f"[zmem] namespace guard: memory {mid} lives in namespace "
                f"{row['namespace']}, expected {expected_namespace} — "
                "cross-namespace supersede/invalidate refused (issue #109)"
            )
        # PR1 (knowledge companion): a pointer row's tombstone IS a pointer
        # state transition — an ordinary supersede/invalidate (CLI, ops,
        # ingest's remote-tombstone lane) must never perform it. Tombstoning
        # the authoritative row would read as "pointer gone" and move
        # valid_until outside the handler's CAS, the exact broad-bypass
        # class the plan's "supersede/invalidate need a deliberate supported
        # path" correction closes: only link_pointer's advance/relink (and,
        # later, an authenticated knowledge tombstone op) tombstones pointer
        # rows. Raised as KnowledgePointerRefusal so sync's ingest lane can
        # count it as tombstone_refused instead of a generic malformed row.
        if _has_knowledge_prefix(row["source_ref"]):
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise KnowledgePointerRefusal(
                f"[zmem] memory {mid} is a knowledge pointer row (reserved "
                "knowledge: source_ref): pointer tombstones happen only "
                "inside the knowledge handler's CAS transaction "
                "(storelib.knowledge.link_pointer), never an ordinary "
                "supersede/invalidate"
            )
        if row["superseded_at"] is not None:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                f"[zmem] memory {mid} is already superseded (at "
                f"{row['superseded_at']}); supersede/invalidate refused — "
                "re-tombstoning would move valid_until forward and mutate "
                "append-only history"
            )
        ts = at or now_iso()
        if expected_namespace is not None:
            cur = conn.execute(
                "UPDATE memory SET superseded_at=?, valid_until=?, "
                "supersede_reason=? WHERE id=? AND namespace=?",
                (ts, ts, reason, mid, expected_namespace),
            )
            if cur.rowcount == 0:
                # The SELECT saw the row a moment ago, so a namespace mismatch
                # here means the row moved under us (caller-owned transaction
                # without BEGIN IMMEDIATE); rowcount==0 can also mean the row
                # was deleted in the same window. Either way: fail closed,
                # nothing was written.
                if started_tx and conn.in_transaction:
                    conn.rollback()
                raise ValueError(
                    f"[zmem] namespace guard: memory {mid} no longer lives "
                    f"in namespace {expected_namespace} — the row moved or "
                    "was deleted between read and write; refusing to "
                    "tombstone it (issue #109)"
                )
        else:
            conn.execute(
                "UPDATE memory SET superseded_at=?, valid_until=?, supersede_reason=? WHERE id=?",
                (ts, ts, reason, mid),
            )
        # Also remove from the vec0 table to prevent orphaned vectors consuming KNN slots.
        try:
            conn.execute("DELETE FROM memory_vec WHERE memory_id=?", (mid,))
        except sqlite3.OperationalError:
            pass  # vec0 table not available
        # v15 (#173): a tombstoned row's side-table record must go with it, in
        # the SAME transaction — a live `memory_expiry` row on a dead parent is
        # exactly the orphan the defect-class guardrail targets. This is one of
        # the cleanup sites (update, supersede, consolidate absorb, organize
        # stale-summary, sync tombstone, plus the hard-DELETE paths in
        # purge/import-store via purge._ID_SIDE_TABLES).
        _clear_expiry(conn, mid)
        # Issue #389: the occurrence row is intentionally RETAINED on this
        # soft tombstone — as-of recall surfaces it inside the tombstoned
        # row's validity window; hard delete via purge/_ID_SIDE_TABLES
        # still removes it.
        if started_tx:
            _commit(conn)
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    # The confirmation print interpolates `reason`, which on the ingest-jsonl
    # path is REMOTE-AUTHORED. stdout is strict under a legacy codepage
    # (PYTHONIOENCODING=cp1252 and friends), so a non-representable character
    # in `reason` would raise HERE -- after the commit -- and ingest-jsonl's
    # per-row guard would then count a supersession that actually landed as
    # `malformed`. A cosmetic status line must never be able to misreport a
    # durable write, so its failure is swallowed and retried in ASCII.
    note = f": {reason}" if reason else ""
    try:
        print(f"[zmem] superseded {mid}{note}")
    except UnicodeEncodeError:
        safe_note = note.encode("ascii", "replace").decode("ascii")
        print(f"[zmem] superseded {mid}{safe_note}")
    return True


def update_memory(
    conn: sqlite3.Connection,
    *,
    mid: str,
    content: str,
    namespace: str | None = None,
    type_: str | None = None,
    tags: str | None = None,
    source_ref: str | None = None,
    confidence: float | None = None,
    signal: str | None = None,
    taint: str | None = None,
    capture_mode: str = "manual",
    link_attr_propagate: bool = True,
    expected_old_namespace: str | None = None,
    supersede_reason: str = "updated",
    evidence_ids: list[str] | tuple[str, ...] | None = None,
    expiry_class: str | None = None,
    inject_until: str | None = None,
    now: str | None = None,
    skip_dedup: bool = False,
    exempt_values: frozenset[str] = frozenset(),
    _legacy_metadata_repair: bool = False,
    _prepared_embedding: PreparedEmbedding | None = None,
    path_pattern: str | None = None,
) -> tuple[WriteResult, bool]:
    """Append-only knowledge update (issue #59, 4.2): create a NEW live row
    that replaces ``mid``, tombstone ``mid``, and link the new row back to it
    via ``update_of``.

    ``mid`` must exist and be LIVE — an unknown or already-superseded id is
    refused (raises ValueError; CLI exit 2, nothing written). The old row is
    NEVER content-mutated: ``superseded_at=now, valid_until=now,
    supersede_reason`` set to normalized ``updated`` or ``explicit correction``;
    the new row carries ``valid_from=now,
    valid_until='', update_of=mid``. Namespace/type/tags/source_ref are copied
    from the old row unless overridden; confidence/signal/taint are
    caller-supplied or inherited.

    ``expected_old_namespace`` (issue #109 review follow-up) pins the OLD
    row's namespace the same way ``supersede_memory``'s
    ``expected_namespace`` does: the namespace guard fires BEFORE the
    liveness reveal, the tombstone UPDATE is conditional on the row still
    living in that namespace, and a rowcount==0 backstop (row moved or
    deleted between read and write) fails closed. The MCP server passes the
    verified target namespace here so a scoped token's update can never
    tombstone an old row that has drifted out of the token's allow-list.

    Dedup runs against OTHER live rows — ``mid`` is already tombstoned by that
    point, so it cannot self-match (an unchanged-content "update" still creates
    history). If the new content matches a different live row, the update folds
    into it (metadata merge + worst-of taint) and returns its id with
    ``created_new=False``; append-only history still holds (the old row is
    tombstoned) and ``update_of`` is then not written (there is no new row).

    ``path_pattern`` (issue #738): None inherits the pattern of the old row,
    "" clears it. An update never folds into a row without its pattern, because
    the pattern would be lost.

    Returns ``(result_id, created_new)``. Raises ContentTooLarge for oversize
    content (CLI exit 1, mirroring ``add``), CapturePolicyRefusal for a
    capture-policy refusal, ValueError for unknown / already-superseded ids,
    and — PR #385 review F-2 — for the three card-guard refusals: converting
    an ordinary row INTO ``entity_card``, an explicitly supplied watermark-
    prefix tag, or claiming a ``card:`` source_ref on an ordinary row (a
    pre-existing card row's content-only edit stays allowed).

    Issue #507: every decision this function writes (namespace, type, tags,
    source_ref, confidence, signal, taint, capture policy, size cap, incoming
    taint) is derived from the row RE-READ under a write transaction. When
    the caller's connection is not already in a transaction (the CLI passes
    a bare connection) this function takes its own ``BEGIN IMMEDIATE`` and
    commits or rolls back only the transaction it started. When
    ``conn.in_transaction`` is true the CALLER owns the transaction and no
    second one is begun — the caller must then hold a ``BEGIN IMMEDIATE``
    (the ops applier, rescan_secrets and the organize paths do). A DEFERRED
    caller-owned transaction is not a write lock and is not supported for
    this function.
    """
    # #135 correction lineage is a closed export signal.  Validate before the
    # first read or transaction so an invalid request cannot partially update.
    if not isinstance(supersede_reason, str):
        raise ValueError("update reason must be 'updated' or 'explicit correction'")
    normalized_reason = " ".join(supersede_reason.split()).casefold()
    if normalized_reason not in {"updated", "explicit correction"}:
        raise ValueError("update reason must be 'updated' or 'explicit correction'")

    if path_pattern:
        path_pattern = normalize_pattern(path_pattern)

    # Resolve the old row first — everything else refuses against it.
    old = conn.execute("SELECT * FROM memory WHERE id=?", (mid,)).fetchone()
    if old is None:
        raise ValueError(f"[zmem] no memory with id {mid}; cannot update")
    # Issue #109 follow-up: the namespace guard fires BEFORE the liveness
    # reveal (no cross-namespace oracle), mirroring supersede_memory.
    # Identity check, not truthiness: an explicitly supplied empty
    # expectation matches no namespace and fails closed.
    if expected_old_namespace is not None and old["namespace"] != expected_old_namespace:
        raise ValueError(
            f"[zmem] namespace guard: memory {mid} lives in namespace "
            f"{old['namespace']}, expected {expected_old_namespace} — "
            "cross-namespace update refused (issue #109)"
        )
    if old["superseded_at"] is not None:
        raise ValueError(
            f"[zmem] memory {mid} is already superseded (at "
            f"{old['superseded_at']}); update refused — history is append-only "
            "and this row is no longer live"
        )

    # _validate_namespace validates a STRING (issue #507 keeps it before
    # the lock; the frozen interleave point hooks it there). The string
    # it sees is the caller-supplied namespace or the pre-lock row's —
    # both shape-checks; the under-lock namespace-drift refusal then
    # guarantees the locked row's namespace equals the validated one, so
    # the derivation below never needs to re-validate.
    ns = _validate_namespace(conn, namespace if namespace is not None else old["namespace"])

    # Issue #507: the effective values are derived ONCE, from the row read
    # under the write lock (see the derivation block after the under-lock
    # drift refusals). The pre-lock `old` row is kept only as the PRE-LOCK
    # SNAPSHOT those refusals compare against. The card/knowledge guards,
    # capture policy and the size cap all run on the locked-row-derived
    # values below, so nothing derived can survive from a stale read.

    # PR #385 review F-2 / PR1 (knowledge companion): the card and
    # knowledge guards MOVED under the write lock (issue #507) — they
    # run on the locked-row-derived values inside the transaction, so a
    # row that concurrently became a card or a pointer is refused there
    # rather than forged from the stale pre-lock read. A refused update
    # still leaves the old row and the store bytes untouched (the
    # transaction rolls back).

    # v15 (#173): one clock per transaction; the SAME `ts` stamps the old row's
    # tombstone, the new row's valid_from/ingestion_ts, and the side-table row
    # (AC7's single-timestamp invariant). The old row's side record is read and
    # the pair resolved INSIDE the write transaction (PR-review F21: the old
    # pre-BEGIN read let a concurrent purge/supersede vanish the side row in
    # the read-to-lock window and the inherit path would re-insert the stale
    # pair); validation still runs before the tombstone is written, and the
    # surrounding try/except rolls the transaction back on any refusal.
    tx_now = now if now is not None else now_iso()

    # CI-fed pinned contract (tests/test_evidence.py, "safe redaction counts
    # are reported before a lock failure"): a PRE-LOCK pass on the
    # caller-visible triple so an operator learns their content carried a
    # secret even when the write lock is contended and the update aborts.
    # This pass is a FULL policy evaluation: in auto/reviewed mode it can
    # REFUSE (CapturePolicyRefusal) on the pre-lock inherited tags/source_ref,
    # fail-closed, before the lock is taken. It can refuse an update the
    # locked-row evaluation would accept only when inherited tags were
    # re-merged in place in the read-to-lock window (source_ref has no in-place
    # writer); a retry re-reads and succeeds. Same pre-lock refusal as main.
    # The AUTHORITATIVE policy evaluation stays under the lock (issue #507,
    # locked-row-derived inherited values); its emission below reports only
    # warnings this pass did not already print, so the success path still
    # prints each warning exactly once.
    pre_content, _pre_src, _pre_tags, _pre_warns = apply_capture_policy(
        content=content,
        source_ref=(source_ref if source_ref is not None
                    else old["source_ref"]),
        tags=tags if tags is not None else old["tags"],
        capture_mode=capture_mode,
        exempt_values=exempt_values,
    )
    if not (_legacy_metadata_repair and pre_content == old["content"]):
        validate_write_content(pre_content)
    _emit_capture_policy_warnings(_pre_warns, capture_mode=capture_mode)
    _pre_warn_keys = {(w.get("type"), w.get("message")) for w in _pre_warns}
    if _prepared_embedding is None:
        if conn.in_transaction:
            _prepared_embedding = prepare_nested_embedding(pre_content, embeddings_module=_embeddings)
        else:
            _prepared_embedding = prepare_embedding(
                conn, pre_content, embeddings_module=_embeddings,
                allow_legacy_blank=_legacy_metadata_repair,
            )

    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True

        # Issue #416 (liveness TOCTOU): the liveness read above ran BEFORE
        # the write lock, so a concurrent update of the same row can have
        # tombstoned it (and committed) in the read-to-lock window. Re-check
        # liveness UNDER the lock — the second writer must refuse, never
        # mint a second live successor or re-tombstone history (the refusal
        # mirrors supersede_memory's in-transaction guard). Rollback only
        # when this function owns the transaction; a caller-owned
        # transaction is left to the caller/savepoint owner.
        # Issue #420 (stale-derive refusal): the successor's namespace and
        # taint lineage derive from the PRE-lock read above (the namespace
        # guard, `ns` inheritance, and `incoming_taint`), so the under-lock
        # re-read must revalidate THOSE fields too — a lock re-check only
        # revalidates the fields it reads. An in-place, non-superseding
        # mutation (consolidate taint-raise, namespace rekey) committed in
        # the read-to-lock window otherwise mints a successor with a stale
        # taint or a pre-rekey namespace. Value drift ONLY — a no-op
        # concurrent write cannot spuriously refuse.
        locked_row = conn.execute(
            "SELECT superseded_at, taint, namespace FROM memory WHERE id=?",
            (mid,)).fetchone()
        if locked_row is None:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                f"[zmem] no memory with id {mid}; cannot update "
                "(the row vanished between read and write)"
            )
        if locked_row["superseded_at"] is not None:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                f"[zmem] memory {mid} is already superseded (at "
                f"{locked_row['superseded_at']}); update refused — history "
                "is append-only, this row is no longer live, and a "
                "concurrent update won the race (issue #416)"
            )
        if (locked_row["taint"] != old["taint"]
                or locked_row["namespace"] != old["namespace"]):
            if started_tx and conn.in_transaction:
                conn.rollback()
            # Content-free on the values (review PRR-006): this message
            # passes verbatim through the hub update tool's sanitizer, so
            # it must not disclose the row's (possibly foreign, rekeyed)
            # namespace or trust lineage — field NAMES only.
            raise ValueError(
                f"[zmem] memory {mid} changed under the write lock "
                "(taint and/or namespace drift); update refused — the "
                "successor's trust lineage and namespace derive from the "
                "pre-lock read; re-read and retry (issue #420)"
            )

        # Issue #507: derive everything from the LOCKED row. An explicit
        # caller value always wins; every inherited value, guard, policy
        # decision and derived field below reads `locked` (re-read IN FULL),
        # never the pre-lock snapshot.
        locked = conn.execute(
            "SELECT * FROM memory WHERE id=?", (mid,)).fetchone()
        if locked is None:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                f"[zmem] no memory with id {mid}; cannot update "
                "(the row vanished between read and write)")
        # Final-critic finding 1 + swarm-pr-review CD-002: EVERY namespace
        # this successor stores is the CANONICALIZED one (trimmed,
        # near-miss-checked against the live store) — the raw value
        # regressed update to storing "  project:x  " where add (and update
        # on main) store "project:x", and an INHERITED legacy namespace that
        # predates canonicalization heals here exactly as base's update did
        # (base ran _validate_namespace on old["namespace"] unconditionally).
        ns = _validate_namespace(
            conn, namespace if namespace is not None else locked["namespace"])
        type_eff = type_ if type_ is not None else locked["type"]
        tags_eff = tags if tags is not None else locked["tags"]
        source_ref_eff = (
            source_ref if source_ref is not None else locked["source_ref"])
        conf_eff = confidence if confidence is not None else locked["confidence"]
        sig_eff = signal if signal is not None else locked["signal"]
        # An inherited pattern that is no longer allowed is left out.
        pattern_eff = (path_pattern if path_pattern is not None
                       else usable_pattern(locked["path_pattern"]))

        # The card guards re-run against the LOCKED row (an ordinary row
        # that concurrently became a card, or a card whose watermark moved,
        # is refused here rather than forged from the stale read).
        if type_eff == "entity_card" and locked["type"] != "entity_card":
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                "update refused: type 'entity_card' is card-refresh-only — an "
                "ordinary row cannot be converted into a card (use entity-card "
                "build|refresh / the organize cadence)")
        if tags is not None:
            for _tok in tags.split(","):
                if _tok.strip().startswith(ENTITY_CARD_WATERMARK_PREFIX):
                    if started_tx and conn.in_transaction:
                        conn.rollback()
                    raise ValueError(
                        f"update refused: tag {_tok.strip()!r} carries the "
                        f"reserved {ENTITY_CARD_WATERMARK_PREFIX}prefix: that "
                        "watermark is minted only by the entity-card refresh path")
        if ((source_ref_eff or "").startswith("card:")
                and locked["type"] != "entity_card"):
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                "update refused: source_ref prefix card: is reserved for entity "
                "cards — an ordinary row cannot claim a card identity")
        if (_has_knowledge_prefix(source_ref_eff)
                or _has_knowledge_prefix(locked["source_ref"])):
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ValueError(
                "update refused: source_ref prefix knowledge: is reserved for "
                "knowledge pointers — an ordinary row cannot claim a knowledge "
                "identity, and a pointer row's payload advances only through "
                "the knowledge handler's CAS path (storelib.knowledge.link_pointer)")

        # Capture policy, namespace validation and the size cap run on the
        # locked-row-derived effective values (moved from the pre-lock block).
        # The AUTHORITATIVE evaluation carries the repair lane's
        # row-scoped exemptions too: without them an exempt value that
        # survived beside a value being repaired was redacted anyway by
        # this second pass (the exemption mechanism is new in this PR).
        content_eff, source_ref_eff, tags_eff, warns = apply_capture_policy(
            content=content,
            source_ref=source_ref_eff,
            tags=tags_eff,
            capture_mode=capture_mode,
            exempt_values=exempt_values,
        )
        # Secret rescan can preserve historical blank text while repairing
        # its metadata. Ordinary updates always require nonblank content.
        if not (_legacy_metadata_repair and content_eff == locked["content"]):
            validate_write_content(content_eff)
        tags_eff, left_out = fit_tags(tags_eff)
        if left_out:
            warns.append(tags_truncated_warning(left_out))
        if len(content_eff) > MAX_CONTENT_CHARS:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise ContentTooLarge(
                f"content is {len(content_eff)} chars, over the {MAX_CONTENT_CHARS} limit")
        effective_base = (
            validate_taint(taint) if taint is not None
            else _default_taint_for_signal(sig_eff))
        incoming_taint = worse_taint(
            locked["taint"] or "trusted_internal", effective_base)
        # Delta emission (see the pre-lock pass above): only warnings the
        # pre-lock pass could not have known — e.g. a secret a concurrent
        # writer added to an INHERITED value the locked row now carries.
        _emit_capture_policy_warnings(
            [w for w in warns
             if (w.get("type"), w.get("message")) not in _pre_warn_keys],
            capture_mode=capture_mode)

        # v15 (#173 PR-review F21): resolve the side-table pair against a
        # snapshot taken UNDER the write lock, so a concurrent purge/supersede
        # cannot vanish the old side row between the read and the tombstone.
        old_expiry = conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
            (mid,),
        ).fetchone()
        expiry_class_eff, inject_until_eff = _resolve_update_expiry(
            type_eff, expiry_class, inject_until, old_expiry, tx_now
        )
        # v17 (#178): the occurrence transition matrix, resolved under the
        # same lock. event->event INHERITS the old endpoints onto the
        # replacement id; event->non-event clears (nothing to carry);
        # non-event->event is refused (this surface takes no occurrence
        # params — an event without endpoints violates the writer
        # invariant). An occurrence-less imported event tolerates an
        # event->event edit with nothing to inherit (documented orphan cell).
        old_occurrence = conn.execute(
            "SELECT occurred_start, occurred_end, mentioned_at "
            "FROM memory_occurrence WHERE memory_id=?",
            (mid,),
        ).fetchone()
        old_type = conn.execute(
            "SELECT type FROM memory WHERE id=?", (mid,)
        ).fetchone()
        old_type_eff = old_type[0] if old_type else type_eff
        occurrence_eff = None
        if type_eff == "event":
            if old_type_eff == "event":
                if old_occurrence is not None:
                    occurrence_eff = (
                        old_occurrence[0], old_occurrence[1],
                        old_occurrence[2])
                # No old row (imported occurrence-less event): tolerated —
                # nothing to inherit, nothing to insert.
            else:
                raise ValueError(
                    "occurrence fields require type=event (update cannot "
                    "create an event row: occurrence endpoints are set at "
                    "add time only)"
                )

        normalized_evidence_ids = _validated_evidence_ids(conn, evidence_ids)
        if _prepared_embedding is not None:
            _prepared_embedding.vector_for(content_eff, conn=conn)

        # Issue #472: parse the update-fold gate STRICTLY and LAZILY, before
        # the step-1 tombstone below — a malformed knob refuses the whole
        # update (ValueError -> CLI exit 2) having written nothing. PR #485
        # broad-review r2 (F-05): the knob governs the FOLD, so it is only
        # consulted when dedup is active — `--no-dedup` bypasses the fold
        # entirely and must stay usable under a malformed ambient knob (the
        # bypass's whole point is landing the row regardless of fold policy).
        fold_threshold = _update_fold_threshold() if not skip_dedup else 1.0

        # 1) Tombstone the old row (append-only history). valid_until=now so
        # point-in-time as-of never resurrects it (see supersede_memory).
        # Issue #109 follow-up: when an old-namespace expectation is armed,
        # the tombstone is CONDITIONAL on the row still living in that
        # namespace — a concurrent rekey/delete in the read-to-write window
        # (the SELECT above runs before BEGIN IMMEDIATE) matches zero rows
        # and the backstop fails closed instead of tombstoning a foreign row.
        _store_generation.bump_mutation_generation(conn)  # issue #474: mutation invalidates recall reuse
        ts = tx_now
        if expected_old_namespace is not None:
            cur = conn.execute(
                "UPDATE memory SET superseded_at=?, valid_until=?, supersede_reason=? "
                "WHERE id=? AND namespace=? AND superseded_at IS NULL",
                (ts, ts, normalized_reason, mid, expected_old_namespace),
            )
            if cur.rowcount == 0:
                if started_tx and conn.in_transaction:
                    conn.rollback()
                raise ValueError(
                    f"[zmem] namespace guard: memory {mid} no longer lives "
                    f"in namespace {expected_old_namespace} — the row moved, "
                    "was deleted, or was superseded between read and write; "
                    "refusing to update it (issue #109)"
                )
        else:
            # Issue #416: the tombstone is conditional on the parent still
            # being LIVE — an already-tombstoned row matches zero rows, so a
            # second writer refuses instead of re-tombstoning history (a
            # re-write would move superseded_at/valid_until forward, the
            # as-of-resurrection hazard supersede_memory refuses). The
            # rowcount backstop fails closed exactly like the pinned variant.
            cur = conn.execute(
                "UPDATE memory SET superseded_at=?, valid_until=?, supersede_reason=? "
                "WHERE id=? AND superseded_at IS NULL",
                (ts, ts, normalized_reason, mid),
            )
            if cur.rowcount == 0:
                if started_tx and conn.in_transaction:
                    conn.rollback()
                raise ValueError(
                    f"[zmem] memory {mid} is already superseded or gone; "
                    "update refused — history is append-only and tombstone "
                    "timestamps are immutable (issue #416)"
                )
        try:
            conn.execute("DELETE FROM memory_vec WHERE memory_id=?", (mid,))
        except sqlite3.OperationalError:
            pass  # vec0 table not available
        # v15 (#173): the OLD row's side-table record is cleared with its
        # tombstone, in the SAME transaction. The replacement row's record is
        # written fresh below (a state→state update that inherits re-inserts the
        # inherited pair), so the side table never holds a record keyed to a
        # dead parent.
        _clear_expiry(conn, mid)
        # Issue #389: the OLD row's occurrence row is intentionally RETAINED
        # on this soft tombstone — as-of recall surfaces it inside the
        # tombstoned row's validity window; hard delete via
        # purge/_ID_SIDE_TABLES still removes it.

        # 2) Dedup against OTHER live rows. `mid` is tombstoned above, so it
        # cannot self-match; an unchanged-content update still creates history.
        # Issue #472: --no-dedup bypasses the fold entirely (add's exact
        # shape — the detector still computes the embedding the insert path
        # needs, but never emits a dedup-cached candidate and `existing` is
        # cleared before any guard or merge can act on it).
        _warn_fake_active_once()
        _bypass = skip_dedup
        durable_keeper_only = inject_until_eff is None
        keeper_policy = _SQLiteAddTransaction(conn, ns, durable_keeper_only=durable_keeper_only)
        existing, dedup_sim, emb, _legacy = call_detect_duplicate(
            _detect_duplicate, conn, content_eff, ns, tags=tags_eff,
            type_=type_eff, emit=not _bypass, prepared=_prepared_embedding,
            durable_keeper_only=durable_keeper_only,
            live_at=None if durable_keeper_only else tx_now)
        if _bypass:
            existing = None
        # Issue #472 (PR #485 broad-review r2): the exact-keeper search runs
        # BEFORE the v11 polarity guard, so a polarity-conflicting
        # top-ranked semantic candidate cannot suppress the exact lane and
        # land a duplicate live row of exact content. The polarity guard is
        # NOT skipped for exact keepers, though: it re-runs on the FINAL
        # selected keeper below (the broad-review premise "a norm-equal
        # keeper can never conflict" is false — the polarity signature
        # strips only newline-free quoted spans while normalize_content
        # collapses whitespace, so `"not\nx"` and `"not x"` normalize equal
        # yet conflict; Stage-B reviewer counterexample).
        # Issue #472: the update-fold gate — ONE decision, made BEFORE the
        # expiry guard below so a REJECTED fold can never mutate the keeper
        # (no memory_expiry write, no merge/trust/taint/relink). Exactness is
        # NORMALIZED CONTENT EQUALITY, never similarity: the plan-critic
        # executed a collision probe (distinct strings share embeddings and
        # fold at similarity=1.000 under the fake profile), so a similarity
        # key would both drop distinct content and mislabel it "identical".
        # Default (knob >= 1.0, incl. unset): exact-content folds ONLY —
        # every other update lands as its own live row. A knob < 1.0 opts
        # into near-dup semantic folding; those folds disclose the content
        # drop truthfully on both output surfaces (see the fold branch).
        fold_is_exact = False
        should_fold = False
        exact_row_retargeted = False
        if existing:
            from storelib.consolidate import dedup_polarity_conflict
            keeper_row = conn.execute(
                "SELECT content FROM memory WHERE id=?", (existing["id"],)
            ).fetchone()
            fold_is_exact = bool(
                keeper_row is not None
                and keeper_policy.eligible_keeper(existing["id"])
                and _normalize_content(content_eff)
                == _normalize_content(keeper_row["content"])
            )
            if not fold_is_exact:
                # PR #485 review (top-1 blindspot): the detector returns ONE
                # top-ranked candidate, and its exact lane never runs once a
                # semantic candidate is admitted — a colliding row (or a
                # vector-less keeper, the supported degraded state) can
                # outrank the TRUE exact keeper, refusing an exact-content
                # fold and landing a duplicate live row. Re-rank against the
                # store's own canonical exact basis (content_norm, live rows
                # only, same live-namespace content_norm window) before
                # declining. PR #485 broad-review r2: fall through
                # subject-vetoed exact rows to a compatible runner-up (the
                # detector's own bounded window contract, #376) instead of
                # stopping at the oldest equal row.
                try:
                    exact_rows = conn.execute(
                        "SELECT id, content, tags, type FROM memory "
                        "WHERE namespace=? AND content_norm=? "
                        "AND superseded_at IS NULL AND id<>? "
                        "AND (source_ref IS NULL OR source_ref NOT LIKE "
                        "'knowledge:%') "
                        f"{_DURABLE_KEEPER_FILTER if durable_keeper_only else ''}"
                        "ORDER BY rowid LIMIT ?",
                        (ns, _normalize_content(content_eff), mid,
                         SUBJECT_MAX_EXACT_CANDIDATES),
                    ).fetchall()
                except sqlite3.OperationalError:
                    exact_rows = []  # pre-v8 store without content_norm
                exact_ranked = [(r, 1.0) for r in exact_rows]
                exact_row_retargeted = False
                if exact_ranked:
                    # Review r2 N-A: the re-ranked target must clear the
                    # SAME #376 subject-identity veto the detector lanes
                    # enforce (fall-through included); a vetoed candidate
                    # still prints the stable veto line via _subject_admit.
                    # The re-rank notice deliberately fires AFTER the polarity
                    # guard below has accepted the final keeper (Stage-B
                    # review round 2: a notice that promises a fold before
                    # the guard decides can contradict a subsequent decline).
                    admitted = _subject_admit(
                        exact_ranked, tags_eff, type_eff, content=content_eff)
                    if admitted:
                        exact_row = admitted[0][0]
                        existing = {"id": exact_row["id"]}
                        dedup_sim = 1.000
                        fold_is_exact = True
                        exact_row_retargeted = True
            # Broad-review r2: the fold decision is computed BEFORE any
            # disposition print, so a notice can never promise a disposition
            # the gate then contradicts (under a knob < 1.0 a vetoed exact
            # candidate previously printed "lands as its own live row" and
            # then still folded into the original semantic candidate).
            # Polarity guard runs on the FINAL selected keeper — exact
            # keepers included (Stage-B counterexample: the polarity
            # signature strips only newline-free quoted spans while
            # normalize_content collapses whitespace, so `"not\nx"` and
            # `"not x"` are normalized-equal yet polarity-conflicting).
            if existing is not None and not keeper_policy.eligible_keeper(existing["id"]):
                existing = None
            if existing is not None and \
                    dedup_polarity_conflict(conn, existing["id"], content_eff):
                print(
                    f"[zmem] update dedup skipped: polarity disagreement with "
                    f"{existing['id']} (similarity={dedup_sim:.3f}); rows stay "
                    "separate and link as contradicts"
                )
                existing = None
            if existing is not None:
                should_fold = (
                    fold_is_exact
                    or (fold_threshold < 1.0 and dedup_sim >= fold_threshold)
                )
                if not should_fold:
                    gate_reason = (
                        "(your ZMEM_UPDATE_FOLD_THRESHOLD="
                        f"{fold_threshold:g} gate)"
                        if fold_threshold < 1.0
                        else ("(exact content match only; set "
                              "ZMEM_UPDATE_FOLD_THRESHOLD below 1.0 to fold "
                              "near-duplicates with disclosure)")
                    )
                    print(
                        f"[zmem] update fold skipped: similarity={dedup_sim:.3f} "
                        f"does not clear the update fold gate {gate_reason} — "
                        "the update lands as its own live row"
                    )
                    existing = None
        # Two rows with different patterns never merge; "" is a pattern here.
        if existing and conn.execute(
                "SELECT path_pattern FROM memory WHERE id=?",
                (existing["id"],)).fetchone()[0] != pattern_eff:
            twin = _equal_row_with_pattern(
                conn, namespace=ns, mid=mid, content=content_eff, tags=tags_eff,
                type_=type_eff, pattern=pattern_eff,
                durable_only=durable_keeper_only)
            if twin:
                existing, dedup_sim, fold_is_exact = {"id": twin}, 1.0, True
            else:
                print(f"[zmem] update fold skipped: {existing['id']} has another "
                      "path pattern than this update; rows stay separate")
                existing = None
        if existing:
            dup_id = existing["id"]
            # v15 (#173 PR-review F04): an EXPLICIT expiry request must not be
            # silently destroyed by the dedup fold. State target: install the
            # resolved pair (the update's explicit expiry intent wins, exactly
            # as the non-dedup insert path would). Non-state target: skip the
            # fold entirely (the same escape hatch as the polarity guard
            # above) — the update falls through to the insert path, where the
            # AC7 transition matrix installs the pair on a fresh state row.
            if expiry_class is not None or inject_until is not None:
                dup_type = conn.execute(
                    "SELECT type FROM memory WHERE id=?", (dup_id,)
                ).fetchone()["type"]
                if dup_type == "state":
                    conn.execute(
                        "INSERT OR REPLACE INTO memory_expiry "
                        "(memory_id, inject_until, expiry_class) VALUES (?,?,?)",
                        (dup_id, inject_until_eff, expiry_class_eff),
                    )
                else:
                    print(
                        f"[zmem] dedup skipped: fold target {dup_id} is a "
                        f"{dup_type} row; expiry flags need a state target — "
                        "rows stay separate"
                    )
                    existing = None
        if existing:
            dup_id = existing["id"]
            if exact_row_retargeted:
                # Fires only here — after EVERY fold-rejection guard (polarity
                # above, the fold gate, and the expiry state-target escape
                # hatch) has accepted the final keeper (Stage-B review rounds
                # 2-3: a notice that promises a fold before the guards decide
                # can contradict a subsequent decline).
                print(
                    "[zmem] update dedup re-ranked: the top "
                    "semantic candidate was not content-exact; "
                    "folding into the exact live row "
                    f"{dup_id} instead"
                )
            # v20: fold the support delta into the same watched-column UPDATE
            # as the dedup metadata so this logical write advances state_rev once.
            left_out = _merge_on_dedup(
                conn, dup_id, conf_eff, sig_eff, tags_eff, now=tx_now,
                trust_delta=TRUST_DELTA_SUPPORTS,
            )
            if left_out:
                warns.append(tags_truncated_warning(left_out, dup_id))
            # Issue #720: explicit expiry flags were installed above. An
            # inherited live deadline must not vanish into an expired row.
            if _renew_expired_keeper(
                    conn, dup_id, expiry_class=expiry_class_eff,
                    inject_until=inject_until_eff, tx_now=tx_now):
                print(f"[zmem] update dedup: expired memory {dup_id} renewed; "
                      f"it is active until {inject_until_eff}")
            # The dedup target absorbs the update's lineage: worst-of its own
            # taint and the incoming lineage (S1 — do NOT rely on the shared
            # taint-neutral _merge_on_dedup).
            dup_row = conn.execute(
                "SELECT taint FROM memory WHERE id=?", (dup_id,)
            ).fetchone()
            dup_base = dup_row["taint"] if dup_row and dup_row["taint"] else "trusted_internal"
            conn.execute(
                "UPDATE memory SET taint=? WHERE id=?",
                (worse_taint(dup_base, incoming_taint), dup_id),
            )
            # v10 (issue #60, 5.2): dedup fold unioned tags onto the target —
            # re-derive its entity links (same as add's dedup branch).
            relink_memory(conn, dup_id)
            if normalized_evidence_ids:
                from storelib.evidence import attach_memory_evidence
                attach_memory_evidence(
                    conn, memory_id=dup_id, evidence_ids=normalized_evidence_ids
                )
            # v18 (issue #178): the fold is the event→event transition with an
            # EXISTING target, so the inherited occurrence triple follows the
            # same rule as the non-fold insert below — with the keeper-wins
            # precedent of the add-path fold — and the discard is VISIBLE,
            # matching this PR's own disclosed contract ("folds drop with a
            # visible warning") and the v15 expiry F04 escape hatch above.
            # Branch rules: dup event WITHOUT occurrence → inherit (the
            # documented imported-orphan cell); dup event WITH occurrence →
            # keeper wins, warn; dup non-event → drop with warning (the
            # matrix's "event→non-event cleans" sanctions exactly this).
            if occurrence_eff is not None:
                dup_type_row2 = conn.execute(
                    "SELECT type FROM memory WHERE id=?", (dup_id,)
                ).fetchone()
                dup_is_event = bool(dup_type_row2
                                    and dup_type_row2["type"] == "event")
                dup_has_occurrence = bool(conn.execute(
                    "SELECT 1 FROM memory_occurrence WHERE memory_id=?",
                    (dup_id,)).fetchone())
                if dup_is_event and not dup_has_occurrence:
                    conn.execute(
                        "INSERT INTO memory_occurrence "
                        "(memory_id, occurred_start, occurred_end, "
                        "mentioned_at) VALUES (?,?,?,?)",
                        (dup_id, occurrence_eff[0], occurrence_eff[1],
                         occurrence_eff[2]),
                    )
                    print(f"[zmem] dedup: existing memory {dup_id} inherited "
                          "the occurrence data")
                else:
                    print(
                        f"[zmem] dedup: existing memory {dup_id} kept its own "
                        f"occurrence data; the superseded event's range was "
                        f"dropped"
                        + ("" if dup_is_event else
                           f" (fold target {dup_id} is a non-event row)")
                    )
            if started_tx:
                _commit(conn)
            report_left_out_tags(left_out, dup_id)
            # Issue #472: truthful fold disposition on BOTH output surfaces
            # (the exactness basis — normalized content equality — was
            # computed at the fold gate above; the old wording claimed
            # "new content merged" while the fold drops the incoming text).
            if fold_is_exact:
                print(
                    f"[zmem] update: {mid} superseded; the update matched "
                    f"existing live memory {dup_id} (similarity="
                    f"{dedup_sim:.3f}) — equivalent text (normalized-equal) "
                    f"is already stored in that row; nothing new was stored"
                )
                warns.append({
                    "type": "update_folded",
                    "keeper": dup_id,
                    "similarity": round(dedup_sim, 3),
                    "message": (
                        f"update folded into {dup_id} (similarity="
                        f"{dedup_sim:.3f}): the update's content is "
                        f"normalized-equal to the existing row; nothing new "
                        f"was stored"),
                })
            else:
                print(
                    f"[zmem] update: {mid} superseded; the update FOLDED "
                    f"into existing live memory {dup_id} (similarity="
                    f"{dedup_sim:.3f}) — the update's content was NOT "
                    f"stored (only metadata merged); it is not stored "
                    f"anywhere. To store future updates like this as their "
                    f"own row: pass --no-dedup or re-phrase. (Recovery for "
                    f"dropped text: a fresh `add --no-dedup` — the "
                    f"tombstoned id cannot be re-updated.)"
                )
                warns.append({
                    "type": "update_folded",
                    "keeper": dup_id,
                    "similarity": round(dedup_sim, 3),
                    "message": (
                        f"update folded into {dup_id} (similarity="
                        f"{dedup_sim:.3f}): the update's content was not "
                        f"stored; only metadata merged"),
                })
            return WriteResult(dup_id, warnings=warns), False

        # 3) No dedup hit — insert the NEW live row replacing `mid`.
        new_id = str(uuid.uuid4())
        shash = _source_hash(source_ref_eff)
        # Use the same validated profile as the prepared vector.
        emb_model = _profiles.embedding_model_name(
            _prepared_embedding.profile
        ) if emb is not None else ""
        if emb is None:
            _warn_degraded_embeddings_once(content_eff, managed=_prepared_embedding.profile == "managed",
                                           diagnostic=_prepared_embedding.availability)
        conn.execute(
            """INSERT INTO memory
               (id, namespace, type, content, tags, source_ref, source_hash,
                confidence, signal, valid_from, superseded_at, ingestion_ts,
                retrieval_count, last_retrieved, embedding, embedding_model, embedded_at,
                content_norm, valid_until, update_of, taint, path_pattern)
               VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,0,?,?,?,?,?,'',?,?,?)""",
            (new_id, ns, type_eff, content_eff, tags_eff, source_ref_eff, shash,
             conf_eff, sig_eff, ts, ts, ts, emb, emb_model,
             ts if emb is not None else None, _normalize_content(content_eff),
             mid, incoming_taint, pattern_eff),
        )
        _clear_content_norm_dirty(conn, new_id)
        if emb is not None:
            try:
                conn.execute(
                    "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)",
                    [emb, new_id],
                )
            except sqlite3.OperationalError:
                pass  # vec0 table not available — embedding stored in memory table only
        # v15 (#173): the replacement row's side-table record. `expiry_class_eff`
        # is non-None only for a valid state result (resolved + validated above,
        # before the tombstone), so state→non-state leaves the side table empty
        # and state→state re-inserts the resolved pair under the new id.
        if expiry_class_eff is not None:
            conn.execute(
                "INSERT OR REPLACE INTO memory_expiry "
                "(memory_id, inject_until, expiry_class) VALUES (?,?,?)",
                (new_id, inject_until_eff, expiry_class_eff),
            )
        # v17 (#178): the replacement row's occurrence record —
        # event->event re-inserts the inherited triple under the new
        # id; every other transition left occurrence_eff empty above.
        if occurrence_eff is not None:
            conn.execute(
                "INSERT OR REPLACE INTO memory_occurrence "
                "(memory_id, occurred_start, occurred_end, mentioned_at) "
                "VALUES (?,?,?,?)",
                (new_id, occurrence_eff[0], occurrence_eff[1],
                 occurrence_eff[2]),
            )
        # v10 (issue #60, 5.2): the update's replacement row runs the same
        # deterministic extractor as add. The tombstoned old row KEEPS its
        # links — --as-of recall reaches it through the entity lane's
        # temporal predicate, so history stays linked.
        link_memory_entities(
            conn, new_id, content=content_eff, tags=tags_eff, namespace=ns,
        )
        # v11 (issue #61, 6.2): the replacement row generates its neighbor
        # links exactly like a fresh add (related/contradicts + tag
        # evolution), inside the same transaction.
        link_report = generate_links_on_write(
            conn, new_id, content=content_eff, namespace=ns, tags=tags_eff,
            emb=emb, propagate_tags=link_attr_propagate, type_=type_eff,
        )
        if link_report["related"] or link_report["contradicts"]:
            print(f"[zmem] links: +{link_report['related']} related, "
                  f"+{link_report['contradicts']} contradicts "
                  f"(threshold={_link_threshold_now()})")
        if normalized_evidence_ids:
            from storelib.evidence import attach_memory_evidence
            attach_memory_evidence(conn, memory_id=new_id, evidence_ids=normalized_evidence_ids)
        if started_tx:
            _commit(conn)
        if emb is None:
            _append_embedding_unavailable(warns, _prepared_embedding)
        print(f"[zmem] updated memory {mid} -> {new_id} (ns={ns}, type={type_eff}, "
              f"signal={sig_eff}, conf={conf_eff}, taint={incoming_taint})")
        return WriteResult(new_id, warnings=warns,
                           tagged_neighbors=link_report["tagged"]), True
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise


def rescan_secrets(conn: sqlite3.Connection, *, apply: bool) -> dict:
    """Live-store secret rescan and remediation (issue #181, Workstream L 2).

    Re-evaluates every LIVE memory row through the single capture-policy
    entry point (``apply_capture_policy`` in auto mode) — the same policy
    every importer routes through (#180) — and reports (dry-run) or applies
    (apply) append-only redaction for rows the policy would now change.

    A candidate is a row whose policy-returned content, source_ref, or tags
    differ from the stored values, compared per field (warnings alone never
    make a candidate). A ``CapturePolicyRefusal`` propagates from the scan
    itself: an unredactable row (e.g. a ``sudo -S`` password on stdin) can
    never become a candidate, and the refusal fires before any transaction
    opens, so store bytes never move on the failure path — EXCEPT for
    reserved knowledge pointer rows (PR1 review round): a pointer can never
    be an update_memory candidate (the pointer-edit guard refuses it, and
    routing it there would abort the whole maintenance batch), so a
    secret-suspect pointer — policy-changed payload OR a scan refusal —
    becomes a POINTER SUSPECT instead: quarantined and tombstoned
    individually via the knowledge handler's dedicated maintenance helper
    (storelib.knowledge.quarantine_pointer_row) with the capture reason
    recorded, while ordinary rows continue through the normal batch. A
    clean pointer row (screened at admission) is not a suspect and is left
    untouched. Suspects are counted and listed — never a silent skip and
    never a false-clean report.

    Dry-run performs the SELECT and the policy calls only — no BEGIN,
    INSERT, UPDATE, commit, checkpoint, FTS rebuild, or embedding work.

    Issue #502 repair durability: each row's ``source_repair:<id>`` meta
    record (written ONLY by the repair apply; validated per the trust rule —
    entry shape ``{memory_id, evidence_id, restored, at}`` with ``restored``
    a 40/64-hex run, ``memory_id`` equal to the row id, and ``evidence_id``
    associated with the row) carries VERIFIED values that are exempt from
    generic-pattern detection for that row, at candidate generation AND at
    the applying leg. WITHOUT the exemption a rescan would re-redact a
    repaired row and destroy the verified restoration.

    Apply runs inside ONE atomic batch (issue #502 review rounds 8-9): the
    whole batch is the failure boundary. Rescan-owned transaction: any
    failure (fold, attach, pointer remediation) rolls back the entire
    transaction. Caller-owned transaction: ONE apply-wide SAVEPOINT wraps
    the complete applying leg — any failure rolls the WHOLE batch back to
    the savepoint (the caller's pre-existing work is preserved) and the
    failure surfaces exactly as today. COMMIT OWNERSHIP follows the
    transaction-ownership rule: rescan-owned -> the rescan commits;
    caller-owned -> the savepoint is released on success and NO commit is
    issued here (the caller owns the commit). Under the write lock every
    candidate is REVALIDATED against the CURRENT row state (content, tags,
    source_ref, repair record) — the pre-lock snapshot is never installed;
    a row whose re-computed delta disappeared is skipped. ``update_memory``'s
    ``created_new`` is checked FIRST: a dedup fold is an existing keeper,
    not a successor, and aborts the batch before any association attach or
    repair-meta operation. On a real successor, the FULL association set is
    attached to the successor id through ``attach_memory_evidence`` called
    PER ID (independent idempotent calls — a single batched call would trip
    the 256-id per-write cap), and the repair record is
    VALIDATE-FILTER-REBOUND: only entries valid against the predecessor
    enter the successor's record with ``memory_id`` rewritten to the
    successor (the ONLY code that ever moves or rebinds a repair record;
    entries ignored on the predecessor can never gain validity through a
    move).

    Returns exactly ``{"mode", "rows_scanned", "rows_needing_review",
    "ids"}`` with ``ids`` covering ordinary candidates and pointer
    suspects alike (candidate-only). ``pointer_rows_quarantined`` (the
    suspect count) is a CONDITIONAL key, present only when pointer
    suspects exist — a pointer-free store keeps the legacy result bytes
    unchanged.
    """
    import io as _io
    import json as _json

    # The dry run can read a store from before v21, which has no such column.
    pattern_column = "path_pattern" if has_column(conn) else "''"
    rows = conn.execute(
        f"SELECT id, content, tags, source_ref, {pattern_column} AS path_pattern "
        "FROM memory WHERE superseded_at IS NULL ORDER BY id ASC"
    ).fetchall()
    candidates: list[tuple[str, str, str, str]] = []
    # PR1 review round: reserved pointer rows never route through
    # update_memory (its guard correctly refuses pointer edits), so a
    # secret-suspect pointer would abort the whole batch. They get their
    # own remediation lane instead: quarantine + tombstone via the
    # knowledge handler's dedicated maintenance helper, one row at a time,
    # with the capture reason recorded — never a silent skip, never a
    # false-clean report. A CLEAN pointer row (the screened-at-admission
    # case) is not a candidate and stays untouched, exactly like a clean
    # ordinary row.
    pointer_suspects: list[tuple[str, str]] = []

    def _validated_repair_entries(
            memory_id: str) -> tuple[list[dict], frozenset[str]]:
        """Read + validate the row's ``source_repair:<id>`` record per the
        trust rule, returning (all valid entries eligible for successor
        rebinding, the generic-pattern exemption values).

        Amendment A1-R3: rebinding eligibility and exemption eligibility are
        SEPARATE. ``git_object`` entries (and legacy entries without the
        field — every pre-A1 repair passed cat-file) carry a raw 40/64-hex
        ``restored`` value and contribute it to the exemption set.
        ``trusted_source`` entries NEVER carry ``restored`` (digest-only:
        ``restored_sha256``) — they are valid for rebinding (provenance is
        preserved on the successor) but contribute NOTHING to the exemption
        set, so the fail-safe net re-evaluates the recovered value on every
        rescan. Unknown ``verification_kind`` values fail closed (the entry
        is ignored entirely). Malformed or wrongly-bound entries are IGNORED
        — no exemption from garbage; the row then remediates normally."""
        rec = conn.execute(
            "SELECT value FROM meta WHERE key=?",
            (f"source_repair:{memory_id}",)).fetchone()
        if rec is None:
            return [], frozenset()
        try:
            entries = _json.loads(rec[0])
        except (TypeError, ValueError):
            return [], frozenset()
        if not isinstance(entries, list):
            return [], frozenset()
        assoc = {r[0] for r in conn.execute(
            "SELECT evidence_id FROM memory_evidence WHERE memory_id=?",
            (memory_id,)).fetchall()}
        valid: list[dict] = []
        exempt: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("memory_id") != memory_id:
                continue
            if entry.get("evidence_id") not in assoc:
                continue
            kind = entry.get("verification_kind", "git_object")
            if kind not in ("git_object", "trusted_source"):
                continue  # fail closed: unknown kinds are ignored entirely
            if kind == "trusted_source":
                # Digest-only shape; a raw value is never valid here.
                if "restored" in entry:
                    continue
                digest = entry.get("restored_sha256")
                if (not isinstance(digest, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                    continue
                valid.append(entry)
                continue
            restored = entry.get("restored")
            if (not isinstance(restored, str)
                    or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}",
                                        restored)):
                continue
            valid.append(entry)
            exempt.add(restored)
        return valid, frozenset(exempt)

    def _bad_pattern(row) -> bool:
        """update_memory leaves such a pattern out of the new row."""
        return bool(row["path_pattern"]) and not usable_pattern(row["path_pattern"])

    for row in rows:
        content = row["content"] or ""
        tags = row["tags"] or ""
        source_ref = row["source_ref"] or ""
        is_pointer = _has_knowledge_prefix(source_ref)
        _valid_entries, exempt = _validated_repair_entries(row["id"])
        try:
            new_content, new_source_ref, new_tags, _warnings = (
                apply_capture_policy(content=content, source_ref=source_ref,
                                     tags=tags, capture_mode="auto",
                                     exempt_values=exempt))
        except CapturePolicyRefusal as exc:
            if is_pointer:
                # e.g. an unredactable shape (sudo -S) in a hand-crafted
                # payload: the row can never be auto-remediated — quarantine
                # it rather than aborting every other row's remediation.
                pointer_suspects.append(
                    (row["id"], f"capture refused: {exc.reason}"))
                continue
            raise
        if (new_content != content or new_tags != tags
                or new_source_ref != source_ref or _bad_pattern(row)):
            if is_pointer:
                pointer_suspects.append(
                    (row["id"],
                     "secret-like content under the current capture patterns"))
                continue
            candidates.append((row["id"], new_content, new_tags,
                               new_source_ref))

    result = {
        "mode": "apply" if apply else "dry-run",
        "rows_scanned": len(rows),
        "rows_needing_review": len(candidates) + len(pointer_suspects),
        "ids": sorted([c[0] for c in candidates]
                      + [p[0] for p in pointer_suspects]),
    }
    if pointer_suspects:
        # CONDITIONAL key (review delta-4): a pointer-free store must keep
        # the legacy result bytes EXACTLY — the #181 fixtures pin dry-run
        # stdout byte-for-byte — so the quarantine count is emitted only
        # when pointer suspects actually exist, never as a constant zero.
        result["pointer_rows_quarantined"] = len(pointer_suspects)
    if not apply:
        return result

    prepared = {}
    if not conn.in_transaction:
        for mid, content, _tags, _ref in candidates:
            prepared[mid] = prepare_embedding(
                conn, content, embeddings_module=_embeddings,
                allow_worker=False, allow_legacy_blank=True,
            )

    captured = _io.StringIO()
    started_tx = False
    savepoint: str | None = None
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        else:
            # Apply-wide atomicity (issue #502 review rounds 8-9): the whole
            # batch is the failure boundary in a caller-owned transaction too.
            conn.execute("SAVEPOINT rescan_secrets_batch")
            savepoint = "rescan_secrets_batch"
        with contextlib.redirect_stdout(captured):
            for mid, _snap_content, _snap_tags, _snap_ref in candidates:
                # Under-lock revalidation: re-read ALL policy inputs and the
                # current repair record; the pre-lock snapshot is never
                # installed (review rounds 5 and 8: content AND tags AND
                # source_ref drift).
                cur = conn.execute(
                    "SELECT content, tags, source_ref, path_pattern FROM memory "
                    "WHERE id=? AND superseded_at IS NULL", (mid,)).fetchone()
                if cur is None:
                    continue
                _under_lock_valid, exempt_now = _validated_repair_entries(
                    mid)
                new_content, new_source_ref, new_tags, _w = (
                    apply_capture_policy(
                        content=cur["content"] or "",
                        source_ref=cur["source_ref"] or "",
                        tags=cur["tags"] or "",
                        capture_mode="auto",
                        exempt_values=exempt_now))
                if (new_content == (cur["content"] or "")
                        and new_tags == (cur["tags"] or "")
                        and new_source_ref == (cur["source_ref"] or "")
                        and not _bad_pattern(cur)):
                    continue
                _res, created_new = update_memory(
                    conn,
                    mid=mid,
                    content=new_content,
                    tags=new_tags,
                    source_ref=new_source_ref,
                    capture_mode="auto",
                    exempt_values=exempt_now,
                    _legacy_metadata_repair=True,
                    _prepared_embedding=prepared.get(mid),
                )
                if not created_new:
                    raise ValueError(
                        f"redaction for {mid} folded into an existing row "
                        "(dedup) instead of creating its own replacement; "
                        "append-only lineage is impossible for this batch"
                    )
                # Successor provenance: the FULL association set follows the
                # successor (per-ID calls — a batched call would trip the
                # 256-id per-write cap), then the repair record is
                # VALIDATE-FILTER-REBOUND (only predecessor-valid entries;
                # ignored entries can never gain validity through a move).
                from storelib.evidence import attach_memory_evidence
                successor_id = str(_res)
                assoc_ids = [r[0] for r in conn.execute(
                    "SELECT evidence_id FROM memory_evidence "
                    "WHERE memory_id=?", (mid,)).fetchall()]
                for evidence_id in assoc_ids:
                    attach_memory_evidence(
                        conn, memory_id=successor_id,
                        evidence_ids=[evidence_id])
                valid_entries, _rebind_exempt = _validated_repair_entries(
                    mid)
                if valid_entries:
                    rebound = [dict(entry, memory_id=successor_id)
                               for entry in valid_entries]
                    conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) "
                        "VALUES(?, ?)",
                        (f"source_repair:{successor_id}",
                         _json.dumps(rebound)))
            if pointer_suspects:
                # Lazy import: storelib.knowledge imports THIS module.
                from storelib.knowledge import quarantine_pointer_row
                for mid, reason in pointer_suspects:
                    if not quarantine_pointer_row(conn, mid, reason=reason):
                        raise ValueError(
                            f"pointer quarantine for {mid} found no live "
                            "pointer row; the batch cannot land its "
                            "remediation"
                        )
        if savepoint:
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            _commit(conn)
    except BaseException:
        if savepoint and conn.in_transaction:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif started_tx and conn.in_transaction:
            conn.rollback()
        progress = captured.getvalue()
        if progress.strip():
            sys.stderr.write(progress)
        raise
    progress = captured.getvalue()
    if progress.strip():
        sys.stderr.write(progress)
    return result


class FeedbackTargetError(ValueError):
    """Raised by feedback_memory when the --id does not resolve to a LIVE
    memory row (unknown id, or an id already tombstoned by supersede/
    invalidate). The CLI maps this to exit 1 — an operational refusal, not a
    usage error."""


# v12 (issue #64): the verdict -> counter column map. A fixed dict (not string
# interpolation of user input) so the f-string column below is a closed set.
_FEEDBACK_COLUMNS = {"applied": "applied_count", "violated": "violated_count"}


def feedback_memory(conn: sqlite3.Connection, *, memory_id: str,
                    verdict: str, merged_state: dict | None = None) -> dict:
    """Record explicit usage feedback on one memory row (issue #64, 9.4).

    This is the only SQL writer of memory.applied_count and violated_count.
    An authoritative ingest-jsonl forward merge of an existing row reaches
    these columns only through ``merged_state`` here; it sets merged values,
    does not increment them, and never applies the violation trust drop. Hooks,
    --no-bump recall, PreCompact and Hermes prefetch use only the separate
    retrieval_count/surfaced_count telemetry.

    Semantics:
    - The target must be a LIVE row (superseded_at IS NULL); tombstoned or
      unknown ids raise FeedbackTargetError — feeding back on dead history is
      meaningless and silence would report a refusal as success.
    - The matched counter increments by exactly 1. Counters grow unbounded
      (they are usage event history, not a bounded score).
    - Violated tier: when violated_count CROSSES to 2 (i.e. the selected post-
      increment value equals exactly 2), trust_score drops by the ONE-TIME
      TRUST_VIOLATION_FLOOR_DROP (0.15), clamped at 0.0 like every trust
      delta. Later violations do not re-drop; `signal` is NEVER changed
      (feedback is a usage signal, not a provenance change). A manual-SQL jump
      from 1 to 3 does not fire the drop — counters are CLI-driven by contract.
    - Ingest restores counters verbatim on the INSERT path (a dedup merge
      keeps the KEEPER's own counters — see _merge_on_dedup) and never
      re-applies the drop.

    Transaction contract: feedback_memory opens its own transaction ONLY when
    none is open (the CLI dispatch path — no caller may wrap it in an outer
    transaction; when a caller's transaction is open the function executes in
    it and never rolls the OUTER work back on error).

    Returns {"id", "verdict", "applied_count", "violated_count",
    "trust_score", "trust_dropped"} read back from the row after the write.
    """
    column = _FEEDBACK_COLUMNS.get(verdict)
    if column is None:
        raise ValueError("verdict must be 'applied' or 'violated'")

    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
        _store_generation.bump_mutation_generation(conn)  # issue #474: mutation invalidates recall reuse
        if merged_state is None:
            cur = conn.execute(
                f"UPDATE memory SET {column} = {column} + 1, "
                "trust_score=CASE WHEN ? AND violated_count + 1 = 2 "
                "THEN ROUND(MAX(0.0, trust_score - ?), 10) ELSE trust_score END "
                "WHERE id = ? AND superseded_at IS NULL",
                (verdict == "violated", TRUST_VIOLATION_FLOOR_DROP, memory_id),
            )
        else:
            cur = conn.execute(
                "UPDATE memory SET applied_count=?, violated_count=?, "
                "trust_score=?, confidence=?, tags=?, state_rev=? "
                "WHERE id=? AND superseded_at IS NULL",
                (merged_state["applied_count"], merged_state["violated_count"],
                 merged_state["trust_score"], merged_state["confidence"],
                 merged_state["tags"], merged_state["state_rev"], memory_id),
            )
        if cur.rowcount == 0:
            if started_tx and conn.in_transaction:
                conn.rollback()
            raise FeedbackTargetError(
                f"no live memory with id {memory_id}"
            )
        row = conn.execute(
            "SELECT applied_count, violated_count, trust_score, confidence, tags "
            "FROM memory WHERE id = ?",
            (memory_id,),
        ).fetchone()
        trust_dropped = bool(
            merged_state is None and verdict == "violated"
            and row["violated_count"] == 2 and TRUST_VIOLATION_FLOOR_DROP
        )
        if started_tx:
            _commit(conn)
    except Exception:
        if started_tx and conn.in_transaction:
            conn.rollback()
        raise
    final = conn.execute(
        "SELECT applied_count, violated_count, trust_score "
        "FROM memory WHERE id = ?",
        (memory_id,),
    ).fetchone()
    return {
        "id": memory_id,
        "verdict": verdict,
        "applied_count": final["applied_count"],
        "violated_count": final["violated_count"],
        "trust_score": final["trust_score"],
        "trust_dropped": trust_dropped,
    }
