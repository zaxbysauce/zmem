"""Bounded, namespace-isolated acknowledged-use receipt sidecars.

The delivery ledger owns *what was emitted*.  This module owns the much
narrower, opt-in evidence that an acknowledged emitted id was later cited by
the same local terminal session.  It deliberately stores ids and timestamps
only: transcript bytes never leave the bounded scan.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time
from datetime import datetime
from typing import Any, Callable, Iterable

_MAX_ACKS = 512
_MAX_ACK_BYTES = 128 * 1024
_MAX_RECEIPTS = 128
_MAX_RECEIPT_BYTES = 512 * 1024
_MAX_TRANSCRIPT_BYTES = 4 * 1024 * 1024
_MAX_RECORDS = 8192
_MAX_RECORD_BYTES = 64 * 1024
_FAST_SCAN_FLOOR_MS = 2500
_CITATION_ID = re.compile(r"[A-Za-z0-9_-]+")


def _name(value: str, suffix: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32] + suffix


def _session_token(session_key: str) -> str:
    return hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:32]


def _ops(data_dir: str) -> str:
    path = os.path.join(data_dir, "ops")
    os.makedirs(path, exist_ok=True)
    return path


def _ack_path(data_dir: str, session_key: str) -> str:
    # Per-session opaque history: keeps acknowledgement timing scoped and
    # never exposes a raw terminal identity in a sidecar name or payload.
    return os.path.join(_ops(data_dir), _name(session_key, ".ack-history"))


def receipt_path(data_dir: str, namespace: str) -> str:
    """A namespace-hashed index; no foreign namespace is ever loaded."""
    if not isinstance(namespace, str) or not namespace:
        raise ValueError("receipt namespace must be non-empty")
    return os.path.join(_ops(data_dir), _name(namespace, ".session-receipts"))


def _read(path: str, key: str) -> list[dict[str, Any]]:
    limit = _MAX_ACK_BYTES if key == "acks" else _MAX_RECEIPT_BYTES
    try:
        if os.path.getsize(path) > limit:
            return []
        with open(path, "rb") as handle:
            raw = handle.read(limit + 1)
        if len(raw) > limit:
            return []
        obj = json.loads(raw)
    except (OSError, ValueError, TypeError, RecursionError):
        return []
    values = obj.get(key, []) if isinstance(obj, dict) else []
    return [x for x in values if isinstance(x, dict)] if isinstance(values, list) else []


def _write(path: str, key: str, values: list[dict[str, Any]]) -> bool:
    limit = _MAX_ACK_BYTES if key == "acks" else _MAX_RECEIPT_BYTES
    parts = [json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
             for value in values]
    prefix = ('{"' + key + '":[').encode("ascii")
    suffix = b"]}"
    size = len(prefix) + len(suffix) + sum(map(len, parts)) + max(0, len(parts) - 1)
    start = 0
    if key == "receipts":
        while size > limit and start < len(parts) - 1:
            size -= len(parts[start]) + 1
            start += 1
    if size > limit:
        return False
    payload = prefix + b",".join(parts[start:]) + suffix
    directory = os.path.dirname(path)
    try:
        fd, temp = tempfile.mkstemp(prefix=".zmem-receipt-", dir=directory)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        # Readers can temporarily prevent replacement on Windows.
        for attempt in range(3):
            try:
                os.replace(temp, path)
                break
            except OSError as exc:
                if attempt == 2 or getattr(exc, "winerror", None) not in {5, 32, 33}:
                    raise
                time.sleep(0.01)
        return True
    except OSError:
        try:
            os.unlink(temp)
        except (OSError, UnboundLocalError):
            pass
        return False


def record_acknowledgements_locked(data_dir: str, session_key: str,
                                   ids: Iterable[str], now: float | None = None) -> set[str]:
    """Persist earliest successful ledger admissions while caller holds the ledger lock."""
    now = time.time() if now is None else float(now)
    wanted = {x for x in ids if isinstance(x, str) and x}
    if not wanted:
        return set()
    path = _ack_path(data_dir, session_key)
    entries = _read(path, "acks")
    present = {entry["id"] for entry in entries if isinstance(entry.get("id"), str)}
    fresh = sorted(wanted - present)[:max(0, _MAX_ACKS - len(entries))]
    if not fresh:
        return wanted & present
    entries.extend({"id": memory_id, "ts": now} for memory_id in fresh)
    # A session's first confirmations are the evidence contract.  Do not
    # evict them for later refreshes once the bounded per-session journal is
    # full.
    entries = entries[:_MAX_ACKS]
    retained = {x.get("id") for x in entries if isinstance(x.get("id"), str)}
    return (wanted & retained) if _write(path, "acks", entries) else set()


def _acks_for_session(data_dir: str, session_key: str) -> dict[str, float]:
    result: dict[str, float] = {}
    for entry in _read(_ack_path(data_dir, session_key), "acks"):
        memory_id = entry.get("id")
        if not isinstance(memory_id, str):
            continue
        try:
            stamp = float(entry.get("ts"))
        except (TypeError, ValueError):
            continue
        result[memory_id] = min(result.get(memory_id, stamp), stamp)
    return result


def _timestamp(value: Any) -> float | None:
    try:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            stamp = float(value)
        except ValueError:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                return None
            stamp = date.timestamp()
        return stamp if math.isfinite(stamp) else None
    except (OSError, OverflowError, ValueError):
        return None


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    blocks = value if isinstance(value, list) else [value]
    return " ".join(
        block["text"] for block in blocks
        if isinstance(block, dict) and block.get("type") in (None, "text", "output_text")
        and isinstance(block.get("text"), str)
    )


def _assistant_event(record: dict[str, Any], raw_session_id: str,
                     active_session_id: str | None = None) -> tuple[float, str] | None:
    # Native Claude and Codex records vary, but both retain an assistant role
    # and a raw session identity in either the record or session_meta.
    meta = record.get("session_meta") if isinstance(record.get("session_meta"), dict) else {}
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    record_type = record.get("type")
    if record_type not in (None, "assistant", "message", "response_item"):
        return None
    sid = (record.get("session_id") or record.get("sessionId") or meta.get("id")
           or payload.get("session_id") or payload.get("sessionId")
           or active_session_id)
    if sid != raw_session_id:
        return None
    item = (record.get("response_item") if isinstance(record.get("response_item"), dict)
            else payload if record_type == "response_item" else record)
    if record_type == "response_item" and item.get("type") not in (None, "message"):
        return None
    role = item.get("role") or message.get("role") or record.get("role")
    if role != "assistant":
        return None
    stamp = _timestamp(record.get("timestamp", record.get("ts", item.get("timestamp"))))
    if stamp is None:
        return None
    return stamp, _text(item.get("content", item.get("text", message.get("content",
        message.get("text", record.get("text", ""))))))


def _scan(transcript_path: str, raw_session_id: str, acks: dict[str, float],
          deadline: float | None) -> tuple[dict[str, float], bool]:
    """Return verified citations and whether all records fit the scan limits."""
    found: dict[str, float] = {}
    complete = True
    try:
        source = os.stat(transcript_path)
        if not stat.S_ISREG(source.st_mode) or source.st_size > _MAX_TRANSCRIPT_BYTES:
            return found, False
        with open(transcript_path, "rb") as handle:
            total = 0
            records = 0
            active_session_id: str | None = None
            skipping = False
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    return found, False
                # Producer-side cap: readline(max+1) never allocates an
                # unbounded JSONL record even while the transcript grows.
                raw = handle.readline(min(_MAX_RECORD_BYTES + 1, _MAX_TRANSCRIPT_BYTES - total + 1))
                if not raw:
                    break
                total += len(raw)
                if total > _MAX_TRANSCRIPT_BYTES:
                    return found, False
                if skipping:
                    skipping = not raw.endswith(b"\n")
                    continue
                records += 1
                if records > _MAX_RECORDS:
                    return found, False
                if len(raw) > _MAX_RECORD_BYTES:
                    complete = False
                    skipping = not raw.endswith(b"\n")
                    # The skipped record could have changed the session identity.
                    active_session_id = None
                    continue
                try:
                    record = json.loads(raw.decode("utf-8"))
                except (ValueError, TypeError, RecursionError):
                    continue
                if not isinstance(record, dict):
                    continue
                # Real Codex JSONL emits the session identity once in a
                # session_meta payload and subsequent response_item payloads
                # omit it.  Retain only that raw identity for this bounded
                # scan; a later explicit metadata record replaces it.
                if record.get("type") == "session_meta":
                    meta = record.get("payload") if isinstance(record.get("payload"), dict) else record.get("session_meta")
                    if isinstance(meta, dict):
                        candidate = meta.get("id") or meta.get("session_id") or meta.get("sessionId")
                        if isinstance(candidate, str):
                            active_session_id = candidate
                    continue
                event = _assistant_event(record, raw_session_id, active_session_id)
                if event is None:
                    continue
                stamp, text = event
                for match in _CITATION_ID.finditer(text):
                    memory_id = match[0]
                    acknowledged_at = acks.get(memory_id)
                    if acknowledged_at is not None and stamp > acknowledged_at:
                        found.setdefault(memory_id, stamp)
    except OSError:
        return found, False
    return found, complete


def begin_terminal_receipt_locked(
    data_dir: str, namespace: str, session_key: str, *,
    transcript_path: str | None, receipt_budget_ms: int | None,
    receipt_ids: set[str] | Callable[[set[str]], set[str]] | None,
) -> tuple[dict[str, Any] | None, dict[str, float] | None]:
    """Persist terminal ownership and snapshot acks before the caller scans."""
    path = receipt_path(data_dir, namespace)
    entries = _read(path, "receipts")
    session_token = _session_token(session_key)
    # Fast captures and transient lookup failures may be retried by an
    # explicit no-deadline transcript request.
    upgrade_receipt = bool(transcript_path) and receipt_budget_ms is None
    existing_index = None
    for index, entry in enumerate(entries):
        if entry.get("session") == session_token:
            if entry.get("status") not in {"provisional", "retryable"} or not upgrade_receipt:
                return entry, None
            existing_index = index
            break
    # The Codex terminal fast path deliberately does not even open the
    # acknowledgement journal: it must leave a stable no-credit receipt in a
    # sub-2.5s deadline without a store read.
    acks: dict[str, float] = {}
    lookup_failed = False
    scan_allowed = bool(transcript_path) and (
        receipt_budget_ms is None or receipt_budget_ms >= _FAST_SCAN_FLOOR_MS
    )
    if scan_allowed:
        acks = _acks_for_session(data_dir, session_key)
        if isinstance(receipt_ids, set):
            acks = {k: v for k, v in acks.items() if k in receipt_ids}
        elif acks and callable(receipt_ids):
            try:
                allowed = receipt_ids(set(acks))
                acks = {k: v for k, v in acks.items() if k in set(allowed or ())}
            except Exception:
                acks = {}
                lookup_failed = True
    receipt = {"acknowledged_ids": sorted(acks), "cited_ids": [], "citations": [],
               "created_at": time.time(), "session": session_token,
               "status": "not-scanned" if scan_allowed else "provisional"}
    if lookup_failed:
        receipt["status"] = "retryable"
    if acks:
        from host import process_birth_identity
        receipt.update(status="scanning", owner_pid=os.getpid(),
                       owner_birth=process_birth_identity(os.getpid()))
    if existing_index is not None:
        # This is one atomic rewrite under the caller's delivery-state lock;
        # keep the updated entry newest so byte-cap eviction cannot discard it.
        del entries[existing_index]
    entries.append(receipt)
    entries = entries[-_MAX_RECEIPTS:]
    return (receipt, acks or None) if _write(path, "receipts", entries) else (None, None)


def finish_terminal_receipt_locked(
    data_dir: str, namespace: str, pending: dict[str, Any],
    citations: dict[str, float], *, scanned: bool,
) -> dict[str, Any] | None:
    """Replace only this owner's pending receipt, preserving completed replays."""
    path = receipt_path(data_dir, namespace)
    entries = _read(path, "receipts")
    for index, entry in enumerate(entries):
        if entry.get("session") != pending["session"]:
            continue
        if entry.get("status") != "scanning":
            return entry
        if entry != pending:
            return None
        completed = {k: v for k, v in entry.items() if k not in {"owner_pid", "owner_birth"}}
        status = "scanned" if scanned else ("partial" if citations else "not-scanned")
        completed.update(cited_ids=sorted(citations), citations=sorted(citations), status=status)
        del entries[index]
        entries.append(completed)
        return completed if _write(path, "receipts", entries) else None
    return None


def await_terminal_receipt(data_dir: str, namespace: str, pending: dict[str, Any],
                           deadline: float | None) -> tuple[dict[str, Any] | None, bool]:
    """Return a settled replay, or identify an abandoned scan without taking its result."""
    from host import process_alive, process_birth_identity

    path = receipt_path(data_dir, namespace)
    while True:
        entries = _read(path, "receipts")
        matching = next((entry for entry in entries
                         if entry.get("session") == pending["session"]), None)
        if matching is not None and matching.get("status") != "scanning":
            return matching, False
        if matching != pending:
            return None, False
        pid, birth = pending.get("owner_pid"), pending.get("owner_birth")
        live = process_alive(pid)
        actual_birth = process_birth_identity(pid) if live and birth else None
        if live is False or (actual_birth is not None and actual_birth != birth):
            return None, True
        delay = 0.1
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, False
            delay = min(delay, remaining)
        time.sleep(delay)


def citation_counts(data_dir: str, namespace: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for receipt in _read(receipt_path(data_dir, namespace), "receipts"):
        ids = receipt.get("cited_ids", [])
        if isinstance(ids, list):
            for memory_id in {item for item in ids if isinstance(item, str)}:
                counts[memory_id] = counts.get(memory_id, 0) + 1
    return counts
