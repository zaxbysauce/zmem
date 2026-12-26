"""Local revision-checked correction and durable replay."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import sys
from time import time

from storelib import capture_backlog, generation, links, write
from storelib.schema import _commit, _parse_iso_to_epoch

_REVISION_PREFIX = "zmem-correction-v1:"
_RECEIPT_PREFIX = "correction_receipt:"
MAX_RECEIPTS = 65536
_BOUND_FIELDS = (
    "id", "namespace", "type", "content", "tags", "source_ref", "confidence",
    "signal", "taint", "state_rev", "ingestion_ts", "valid_from", "valid_until",
    "correction_expiry", "correction_class", "correction_start", "correction_end",
    "correction_mentioned", "correction_incarnation", "correction_generation",
)


class CorrectionConflict(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _digest(parts: tuple) -> str:
    data = json.dumps(parts, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def _snapshot(conn: sqlite3.Connection, mid: str):
    return conn.execute(
        """SELECT m.*, e.inject_until AS correction_expiry,
                  e.expiry_class AS correction_class,
                  o.occurred_start AS correction_start,
                  o.occurred_end AS correction_end,
                  o.mentioned_at AS correction_mentioned,
                  (SELECT value FROM meta WHERE key=?) AS correction_incarnation,
                  COALESCE((SELECT value FROM meta WHERE key=?), '0') AS correction_generation
           FROM memory m
           LEFT JOIN memory_expiry e ON e.memory_id=m.id
           LEFT JOIN memory_occurrence o ON o.memory_id=m.id
           WHERE m.id=?""",
        (generation.INCARNATION_KEY, generation.GENERATION_KEY, mid),
    ).fetchone()


def _revision(conn: sqlite3.Connection, row, instant: float) -> str | None:
    if (row is None or row["superseded_at"] is not None
            or row["type"] == "entity_card"
            or write._has_knowledge_prefix(row["source_ref"] or "")):
        return None
    # Historical recall compares canonical whole-second timestamps. A row
    # with a fractional start later than the current history tick must wait.
    if row["valid_from"] and _parse_iso_to_epoch(row["valid_from"]) > int(instant):
        return None
    for expiry in (row["valid_until"], row["correction_expiry"]):
        if expiry and _parse_iso_to_epoch(expiry) <= instant:
            return None
    try:
        target = capture_backlog.target_identity(conn)
    except (capture_backlog.BacklogError, OSError):
        return None
    if target["incarnation"] != (row["correction_incarnation"] or ""):
        return None
    return _REVISION_PREFIX + _digest((
        _REVISION_PREFIX, target, *(row[k] for k in _BOUND_FIELDS),
    ))


def read_revision(conn: sqlite3.Connection, mid: str, *, now: float | None = None) -> str | None:
    return _revision(conn, _snapshot(conn, mid), now if now is not None else time())


def read_with_revision(conn: sqlite3.Connection, mid: str) -> dict | None:
    """Read the returned row and its revision from the same snapshot."""
    row = _snapshot(conn, mid)
    if row is None:
        return None
    result = {k: row[k] for k in row.keys() if not k.startswith("correction_")}
    token = _revision(conn, row, time())
    if token is not None:
        result["revision"] = token
    return result


def _require_revision(conn: sqlite3.Connection, mid: str, expected: str, now: float) -> None:
    if read_revision(conn, mid, now=now) != expected:
        raise CorrectionConflict("revision_conflict", "Memory revision changed; refresh before correcting.")


def _replay(conn: sqlite3.Connection, key: str, fingerprint: str) -> write.WriteResult | None:
    record = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if record is None:
        return None
    try:
        receipt = json.loads(record[0])
        if not isinstance(receipt, list) or len(receipt) != 2:
            raise ValueError
        existing, successor = receipt
        if (not isinstance(existing, str) or re.fullmatch(r"[0-9a-f]{64}", existing) is None
                or not isinstance(successor, str) or not successor):
            raise ValueError
    except (TypeError, ValueError, RecursionError) as exc:
        raise CorrectionConflict("receipt_unavailable", "The correction receipt is unreadable.") from exc
    if existing != fingerprint:
        raise CorrectionConflict("operation_conflict", "Operation ID already belongs to a different correction.")
    if conn.execute("SELECT 1 FROM memory WHERE id=?", (successor,)).fetchone() is None:
        raise CorrectionConflict("receipt_unavailable", "The correction receipt's memory is unavailable.")
    return write.WriteResult(successor)


def correct(
    conn: sqlite3.Connection, *, mid: str, content: str, expected_revision: str,
    operation_id: str, capture_mode: str | None = None,
    default_capture_mode: str = "manual",
) -> tuple[write.WriteResult, bool]:
    if conn.in_transaction:
        raise RuntimeError("conditional correction requires its own write transaction")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_id):
        raise CorrectionConflict("invalid_operation_id", "Use 1–128 ASCII letters, digits, hyphens, or underscores.")
    if not re.fullmatch(re.escape(_REVISION_PREFIX) + r"[0-9a-f]{64}", expected_revision):
        raise CorrectionConflict("invalid_revision", "Use the revision from get --with-revision.")
    key = _RECEIPT_PREFIX + operation_id
    fingerprint = _digest((mid, content, expected_revision, capture_mode))
    existing = _replay(conn, key, fingerprint)
    if existing is not None:
        return existing, True
    effective_mode = write._normalize_capture_mode(
        capture_mode if capture_mode is not None else default_capture_mode,
    )
    preparation_error = None
    prepared = None
    try:
        _require_revision(conn, mid, expected_revision, time())
        if effective_mode == "auto" and write.redact_text(content)[0] != content:
            raise CorrectionConflict(
                "correction_requires_sanitized_content",
                "Remove secret-like material before submitting a correction.",
            )
        prepared = write.prepare_update_embedding(
            conn, mid=mid, content=content, capture_mode=effective_mode,
        )
    except ValueError as exc:
        # A competing correction may have committed since the early receipt
        # lookup. Settle its receipt and the error under the writer lock.
        preparation_error = exc

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = _replay(conn, key, fingerprint)
        if existing is not None:
            conn.rollback()
            return existing, True
        now = time()
        _require_revision(conn, mid, expected_revision, now)
        if preparation_error is not None:
            raise preparation_error
        if conn.execute(
            "SELECT 1 FROM meta WHERE key >= ? AND key < ? LIMIT 1 OFFSET ?",
            (_RECEIPT_PREFIX, "correction_receipt;", MAX_RECEIPTS - 1),
        ).fetchone() is not None:
            raise CorrectionConflict("receipt_capacity", "This store cannot admit another correction receipt.")
        result, created_new = write.update_memory(
            conn, mid=mid, content=content, capture_mode=effective_mode,
            supersede_reason="explicit correction", skip_dedup=True,
            now=datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            _prepared_embedding=prepared,
        )
        if not created_new:
            raise RuntimeError("conditional correction must create a successor")
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            (key, json.dumps((fingerprint, str(result)), separators=(",", ":"))),
        )
        _commit(conn)
        return result, False
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _renewable(conn: sqlite3.Connection, mid: str):
    row = _snapshot(conn, mid)
    if row is None:
        raise ValueError(f"unknown memory {mid}; nothing was renewed")
    if row["superseded_at"] is not None:
        raise ValueError(
            f"memory {mid} is superseded; renew the live row that replaced it, or add the fact again")
    if row["type"] != "state":
        raise ValueError(
            f"memory {mid} has type {row['type']}; only state memories expire and can be renewed")
    return row


def _carry_disputes(conn: sqlite3.Connection, old_id: str, new_id: str) -> list[dict]:
    """Copy open contradictions; return a warning for each one that cannot go along.

    Each one already had its effect on trust. An import can leave a pair with
    one direction, and recall reads an edge from both ends, so an edge that only
    comes in counts too. A namespace map can move one end of a pair. A link never
    crosses namespaces, so the old row keeps such an edge as history: it must not
    block the renewal, and it must not vanish without a word.
    """
    links._ensure_contradiction_authority(conn)
    namespace = conn.execute("SELECT namespace FROM memory WHERE id=?", (new_id,)).fetchone()[0]
    disputes: dict[str, float] = {}
    for edge in links.links_for_memory(conn, old_id):  # highest score first
        if edge["relation"] == "contradicts":
            disputes.setdefault(edge["other"], edge["score"])
    not_carried = []
    for other, score in disputes.items():
        rival = conn.execute(
            "SELECT namespace FROM memory WHERE id=? AND superseded_at IS NULL", (other,)).fetchone()
        if rival is None:
            continue
        if rival[0] != namespace:
            not_carried.append({
                "type": "contradiction_not_carried", "memory": other,
                "message": f"the contradiction with memory {other} was not carried to {new_id}: "
                           f"that memory is now in namespace {rival[0]}, and links never cross "
                           "namespaces"})
            continue
        pending = conn.execute(
            "SELECT 1 FROM contradiction_authority WHERE a=? AND b=? AND state='pending'",
            tuple(sorted((old_id, other)))).fetchone() is not None
        if pending:
            links.add_link_pair(conn, new_id, other, "contradicts", score,
                                apply_trust=False, inferred=True)
        else:
            for src, dst in ((new_id, other), (other, new_id)):
                links.add_link(conn, src, dst, "contradicts", score, _imported=True)
    return not_carried


def renew_state(
    conn: sqlite3.Connection, *, mid: str, expiry_class: str | None = None,
    inject_until: str | None = None, capture_mode: str = "manual",
) -> tuple[write.WriteResult, str]:
    """Replace a live state row by a successor with the same text and a new deadline.

    Returns the successor and its deadline. The successor keeps the taint, the
    trust score, the usage counters, the evidence and the open contradictions,
    so a renewal never makes a fact look better than it was (issue #721). A
    contradiction that cannot be copied is named in the warnings of the result.
    """
    if conn.in_transaction:
        raise RuntimeError("renewal requires its own write transaction")
    old = _renewable(conn, mid)
    content = old["content"]
    kept_text, kept_ref, _, _ = write.apply_capture_policy(
        content=content, source_ref=old["source_ref"] or "", tags=old["tags"] or "",
        capture_mode=capture_mode)
    if kept_text != content or kept_ref != (old["source_ref"] or ""):
        raise ValueError(
            f"the capture policy would change the text of memory {mid}; "
            "correct it with update instead of renewing it")
    prepared = write.prepare_update_embedding(
        conn, mid=mid, content=content, capture_mode=capture_mode)

    conn.execute("BEGIN IMMEDIATE")
    try:
        old = _renewable(conn, mid)
        if old["content"] != content:
            raise ValueError(f"memory {mid} changed during the renewal; retry")
        now = write.now_iso()
        deadline_class, deadline = write._resolve_expiry(
            "state", expiry_class or old["correction_class"], inject_until, now)
        if _parse_iso_to_epoch(deadline) <= _parse_iso_to_epoch(now):
            raise ValueError("--inject-until must be in the future")
        if inject_until is None and _parse_iso_to_epoch(old["correction_expiry"]) >= (
                _parse_iso_to_epoch(deadline)):
            raise ValueError(
                f"memory {mid} is already active until {old['correction_expiry']}; "
                "the class default is not later, so pass --inject-until")
        result, created_new = write.update_memory(
            conn, mid=mid, content=content, expiry_class=deadline_class,
            inject_until=deadline, capture_mode=capture_mode, skip_dedup=True,
            now=now, _prepared_embedding=prepared,
        )
        if not created_new:
            raise RuntimeError("a renewal must create a successor")
        successor = str(result)
        not_carried = _carry_disputes(conn, mid, successor)
        write.carry_feedback(conn, old, successor)
        generation.bump_mutation_generation(conn)
        from storelib.evidence import attach_memory_evidence
        # One call for each ID: a batch call has a lower limit than a row can hold.
        for evidence in conn.execute(
                "SELECT evidence_id FROM memory_evidence WHERE memory_id=?", (mid,)).fetchall():
            attach_memory_evidence(conn, memory_id=successor, evidence_ids=[evidence[0]])
        _commit(conn)
        result.warnings.extend(not_carried)
        for warning in not_carried:
            print(f"[zmem] WARNING: {warning['message']}", file=sys.stderr)
        return result, deadline
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
