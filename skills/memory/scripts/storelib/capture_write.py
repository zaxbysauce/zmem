"""Bind an automatic capture to one normal write and one durable receipt."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time
from uuid import UUID

from storelib import capture_backlog, write
from storelib.prepared_embedding import StalePreparedEmbedding, VectorPreparationUnavailable

_RECEIPT_PREFIX = "capture_backlog_receipt:"
_RECEIPT_BOUNDS = (_RECEIPT_PREFIX, "capture_backlog_receipt;")
_RECEIPT_FLOOR = "capture_backlog_source_floor_ms"
_VERSION_INDEX = len(_RECEIPT_PREFIX) + 15
_VARIANT_INDEX = len(_RECEIPT_PREFIX) + 20
_RETIRE_BATCH = 128
MAX_RECEIPTS = 65536
MAX_LEGACY_RECEIPTS = 4096
REPLAY_WINDOW_MS = 30 * 24 * 60 * 60 * 1000
FUTURE_SKEW_MS = 5 * 60 * 1000
_PAYLOAD_FIELDS = frozenset({
    "namespace", "type_", "content", "tags", "source_ref", "confidence", "signal",
    "valid_from", "taint", "evidence_ids", "expiry_class", "inject_until", "now",
    "skip_dedup", "occurred_start", "occurred_end", "mentioned_at",
})


class QueuedCapture(Exception):
    def __init__(self, op_id: str):
        self.op_id = op_id
        super().__init__("automatic capture queued")


class AdmissionUnavailable(RuntimeError):
    """The local source retains custody because durable admission failed."""


def operation_id(value: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("capture operation ID must be a UUID") from exc


def source_timestamp(value: str, op_id: str) -> str:
    try:
        if not value.endswith("Z"):
            raise ValueError
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo != timezone.utc:
            raise ValueError
    except ValueError as exc:
        raise ValueError("capture source timestamp must be in UTC") from exc
    stamp = _event_ms(op_id)
    if stamp is not None:
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        if (parsed - epoch) // timedelta(milliseconds=1) != stamp:
            raise ValueError("capture source timestamp does not match the operation ID")
    return parsed.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _event_ms(op_id):
    value = UUID(op_id)
    return value.int >> 80 if value.version == 7 else None


def _wall_ms():
    return time.time_ns() // 1_000_000


def _source_floor(conn, wall_ms):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (_RECEIPT_FLOOR,)).fetchone()
    recorded = int(row[0]) if row else 0
    return max(recorded, wall_ms - REPLAY_WINDOW_MS, 0)


def _check_new_delivery(conn, op_id):
    stamp = _event_ms(op_id)
    if stamp is None:
        return
    wall_ms = _wall_ms()
    if stamp < _source_floor(conn, wall_ms):
        raise capture_backlog.TerminalError("capture operation replay window has closed")
    if stamp > wall_ms + FUTURE_SKEW_MS:
        raise capture_backlog.TerminalError("capture source time is in the future")


def _receipt_count(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM meta WHERE key >= ? AND key < ?", _RECEIPT_BOUNDS,
    ).fetchone()[0]


def _legacy_receipt_count(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM meta WHERE key >= ? AND key < ? "
        "AND NOT (substr(key, ?, 1)='7' AND substr(key, ?, 1) IN ('8','9','a','b'))",
        (*_RECEIPT_BOUNDS, _VERSION_INDEX, _VARIANT_INDEX),
    ).fetchone()[0]


def receipt_status(conn):
    return {"count": _receipt_count(conn), "limit": MAX_RECEIPTS,
            "legacy_count": _legacy_receipt_count(conn), "legacy_limit": MAX_LEGACY_RECEIPTS}


def legacy_reserved(conn, active):
    """Legacy slots that queued captures reserve for their eventual receipts.

    Active operations that already have a receipt are not counted twice.
    """
    return sum(
        _event_ms(item) is None and conn.execute("SELECT 1 FROM meta WHERE key=?",
                                                (_RECEIPT_PREFIX + item,)).fetchone() is None
        for item in active
    )


def _reserve_legacy_slot(conn, op_id, active):
    # A queue acknowledgement reserves space for its eventual legacy receipt.
    # Ignore the operation being applied.
    reserved = legacy_reserved(conn, (item for item in active if item != op_id))
    if _legacy_receipt_count(conn) + reserved >= MAX_LEGACY_RECEIPTS:
        raise AdmissionUnavailable("legacy capture receipt capacity reached")


def _reserve_receipt(conn, op_id, active_ids):
    operations = None
    if _event_ms(op_id) is None:
        operations = active_ids()
        _reserve_legacy_slot(conn, op_id, operations)
    if _receipt_count(conn) < MAX_RECEIPTS:
        return

    # A source can no longer submit keys below the floor. Already-accepted
    # rows own their effects regardless of age, including a live replay lease.
    # The floor and deletion commit in the same target transaction.
    floor = _source_floor(conn, _wall_ms())
    encoded = f"{floor:012x}"
    upper = _RECEIPT_PREFIX + encoded[:8] + "-" + encoded[8:]
    active = operations if operations is not None else active_ids()
    candidates = conn.execute(
        "SELECT key FROM meta WHERE key >= ? AND key < ? "
        "AND substr(key, ?, 1)='7' AND substr(key, ?, 1) IN ('8','9','a','b') "
        "ORDER BY key LIMIT ?",
        (_RECEIPT_PREFIX, upper, _VERSION_INDEX, _VARIANT_INDEX, len(active) + _RETIRE_BATCH),
    ).fetchall()
    candidates = [row for row in candidates if row[0][len(_RECEIPT_PREFIX):] not in active]
    if not candidates:
        raise AdmissionUnavailable("capture receipt capacity reached")
    conn.executemany("DELETE FROM meta WHERE key=?", candidates[:_RETIRE_BATCH])
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_RECEIPT_FLOOR, str(floor)),
    )


@contextmanager
def _replay_receipt_custody(conn, target):
    with ExitStack() as custody:
        yield False, lambda: custody.enter_context(capture_backlog.receipt_guard(conn, target))


def _receipt(conn, key, fingerprint):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    try:
        recorded, memory_id, deduped = json.loads(row[0])
    except (TypeError, ValueError) as exc:
        raise capture_backlog.TerminalError("invalid capture receipt") from exc
    if not isinstance(memory_id, str) or not memory_id or type(deduped) is not bool:
        raise capture_backlog.TerminalError("invalid capture receipt")
    if recorded != fingerprint:
        raise capture_backlog.TerminalError("capture operation ID has a different payload")
    return write.WriteResult(memory_id, deduped=deduped, replayed=True)


def apply(conn, op_id: str, payload: dict, target, *, direct=False, inference_lease=None):
    """Prepare using the current model, then write the effect and receipt together."""
    try:
        return _apply(conn, op_id, payload, target, direct=direct,
                      inference_lease=inference_lease)
    except write.CapturePolicyRefusal as exc:
        if direct:
            raise
        raise capture_backlog.TerminalError("capture refused by current policy") from exc
    finally:
        if inference_lease is not None:
            # Receipt hits and validation failures can return before preparation.
            inference_lease.close()


def _apply(conn, op_id, payload, target, *, direct, inference_lease):
    if not isinstance(payload, dict) or payload.keys() != _PAYLOAD_FIELDS:
        raise capture_backlog.TerminalError("unsupported capture payload")
    if conn.in_transaction:
        raise RuntimeError("capture application requires its own target transaction")
    key = _RECEIPT_PREFIX + operation_id(op_id)
    if capture_backlog.target_identity(conn) != target:
        raise capture_backlog.TerminalError("capture target changed")
    fingerprint = capture_backlog.fingerprint(payload)
    existing = _receipt(conn, key, fingerprint)
    if existing is not None:
        return existing

    options = {} if inference_lease is None else {"inference_lease": inference_lease}
    try:
        staged = write.prepare_add_embedding(
            conn, content=payload["content"], source_ref=payload["source_ref"],
            tags=payload["tags"], capture_mode="auto", **options,
        )
    finally:
        if inference_lease is not None:
            inference_lease.close()
    # Managed-provider exhaustion is represented as an unembedded intent on
    # main after #577. Keyed automatic captures can retain custody and retry;
    # ordinary writes and intentional model-absent lexical behavior stay on
    # the normal writer path.
    reason = (staged.availability or {}).get("reason")
    if staged.profile == "managed" and staged.vector is None and reason in {
        "local_inference_lease_unavailable", "managed_provider_unavailable",
    }:
        raise VectorPreparationUnavailable("managed capture embedding unavailable")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if capture_backlog.target_identity(conn) != target:
            raise capture_backlog.TerminalError("capture target changed")
        existing = _receipt(conn, key, fingerprint)
        if existing is not None:
            conn.commit()
            return existing
        if staged.profile == "managed":
            from storelib.managed_index import ManagedIndexError, require_space

            try:
                require_space(conn, staged.managed_marker)
            except ManagedIndexError as exc:
                raise StalePreparedEmbedding("managed capture embedding space changed") from exc
        custody = (capture_backlog.direct_custody(conn, op_id, payload, target, include_active=True)
                   if direct else _replay_receipt_custody(conn, target))
        with custody as (already_queued, active_ids):
            if already_queued:
                raise QueuedCapture(op_id)
            if direct:
                _check_new_delivery(conn, op_id)
            _reserve_receipt(conn, op_id, active_ids)
            result = write.add_memory(conn, capture_mode="auto", _prepared_embedding=staged, **payload)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?)",
                (key, json.dumps([fingerprint, str(result), result.deduped], separators=(",", ":"))),
            )
            write._commit(conn)
            return result
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def submit(conn, op_id: str, payload: dict):
    """Accept a retryable automatic operation only after the sidecar commits."""
    op_id = operation_id(op_id)
    target = capture_backlog.target_identity(conn)
    key = _RECEIPT_PREFIX + op_id
    fingerprint = capture_backlog.fingerprint(payload)
    existing = _receipt(conn, key, fingerprint)
    if existing is not None:
        return existing
    try:
        state = capture_backlog.lookup(conn, op_id, payload, expected_identity=target)
    except (OSError, sqlite3.Error, capture_backlog.BacklogPressure) as exc:
        raise AdmissionUnavailable("capture backlog unavailable") from exc
    if state == "applied":
        existing = _receipt(conn, key, fingerprint)
        if existing is not None:
            return existing
        _check_new_delivery(conn, op_id)
        raise capture_backlog.TerminalError("capture was already applied and its receipt is unavailable")
    if state:
        raise QueuedCapture(op_id)
    _check_new_delivery(conn, op_id)

    def existing_or_admit():
        receipt = _receipt(conn, key, fingerprint)
        if receipt is None:
            _check_new_delivery(conn, op_id)
        return receipt

    try:
        return apply(conn, op_id, payload, target, direct=True)
    except (StalePreparedEmbedding, VectorPreparationUnavailable):
        if capture_backlog.target_identity(conn) != target:
            raise capture_backlog.TerminalError("capture target changed")
        try:
            receipt = capture_backlog.enqueue(
                conn, op_id, payload, expected_identity=target,
                applied=existing_or_admit,
                reserve=(lambda active: _reserve_legacy_slot(conn, op_id, active))
                if _event_ms(op_id) is None else None,
            )
        except (OSError, sqlite3.Error, capture_backlog.BacklogPressure) as exc:
            raise AdmissionUnavailable("capture backlog unavailable") from exc
        if receipt is not None:
            return receipt
        raise QueuedCapture(op_id) from None
    except (OSError, sqlite3.Error, capture_backlog.BacklogPressure) as exc:
        raise AdmissionUnavailable("capture backlog unavailable") from exc
