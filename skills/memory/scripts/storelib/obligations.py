"""Bounded, local-only passive-recall obligations.

The sidecar deliberately stores references, never memory text.  Its public
functions are used by the CLI/injector while the delivery ledger owns the
acknowledgement ordering.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from storelib.delivery_ledger import (
    _atomic_write_json,
    _delivery_state_lock,
    _hashed_name,
    _session_key,
)

_MAX_ENTRIES = 64
_MAX_BYTES = 64 * 1024
_MAX_OPERATION = 512
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,191}$")
_GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")
_UNSAFE_OPERATION_RE = re.compile(r"[|&;<>`$(){}\[\]\\\r\n]|(?:^|\s)#[^\n]*$")
_CANONICAL_OPERATION_RE = re.compile(r"[-A-Za-z0-9_./:=]+(?: [-A-Za-z0-9_./:=]+)*")


class ObligationCapacityError(ValueError):
    """The session-wide obligation sidecar reached its storage limit."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _valid_namespace(value: object) -> bool:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 256:
        return False
    try:
        from schema_meta import is_valid_namespace
        return bool(is_valid_namespace(value))
    except Exception:
        return False


def _valid_reference(namespace: object, session_id: object, memory_id: object) -> bool:
    return (_valid_namespace(namespace) and isinstance(session_id, str) and bool(session_id.strip())
            and isinstance(memory_id, str) and _ID_RE.fullmatch(memory_id) is not None)


def normalize_operation(operation: object) -> str:
    """Return a strict single-command canonical spelling, or ``''``.

    This is intentionally a positive parser, not a shell parser: quotes,
    expansions, redirection and compounds remain on the normal recall path.
    """
    if not isinstance(operation, str):
        return ""
    text = re.sub(r"[ \t]+", " ", operation.strip(" \t"))
    if not text or len(text) > _MAX_OPERATION or _UNSAFE_OPERATION_RE.search(text):
        return ""
    if not _CANONICAL_OPERATION_RE.fullmatch(text):
        return ""
    executable, *arguments = text.split(" ")
    executable = executable.rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if _has_auth_options(executable, arguments):
        return ""
    try:
        from storelib.recall import _classify_credential
        if _classify_credential({"content": text}):
            return ""
    except Exception:
        return ""
    return text


def _has_auth_options(executable: str, arguments: list[str]) -> bool:
    long_options = {
        "curl": {"--user", "--proxy-user", "--oauth2-bearer"},
        "mysql": {"--password", "--password1", "--password2", "--password3"},
        "mariadb": {"--password"},
        "aws": {"--aws-access-key-id", "--aws-secret-access-key", "--aws-session-token",
                "--access-key-id", "--secret-access-key", "--session-token"},
    }.get(executable, set())
    short_options = {"curl": ("-u", "-U"), "mysql": ("-p",), "mariadb": ("-p",)}.get(executable, ())
    return any(argument.partition("=")[0] in long_options or argument.startswith(short_options)
               for argument in arguments)


def _is_cheap_read(operation: str) -> bool:
    parts = operation.split(" ")
    return (operation == "pwd" or parts[0] == "ls"
            or (parts[:2] == ["git", "status"]
                and len(parts) <= 3
                and (len(parts) == 2 or parts[2] in {"--short", "--porcelain", "--branch", "-s"}))
            or (parts[0] in {"cat", "head", "tail"} and len(parts) >= 2))


def _obligations_path(data_dir: str, session_key: str) -> Optional[str]:
    name = _hashed_name(session_key, ".obligations")
    if not name or not data_dir:
        return None
    return os.path.join(data_dir, "ops", name)


def _read_entries(path: Optional[str], *, for_write: bool = False) -> list[dict[str, str]]:
    if not path:
        return []
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("obligation file exceeds byte limit")
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, list) or len(parsed) > _MAX_ENTRIES:
            raise ValueError("obligation file has invalid structure or entry count")
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError) as exc:
        if for_write:
            raise OSError("obligation file could not be read safely") from exc
        return []
    result: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        memory_id, namespace = item.get("memory_id"), item.get("namespace")
        operation, expires_at = item.get("operation"), item.get("expires_at")
        if (not isinstance(memory_id, str) or not _ID_RE.fullmatch(memory_id)
                or not _valid_namespace(namespace)
                or not isinstance(operation, str) or len(operation) > _MAX_OPERATION
                or not _CANONICAL_OPERATION_RE.fullmatch(operation)
                or _parse_time(expires_at) is None):
            continue
        entry = {"memory_id": memory_id, "namespace": namespace,
                 "operation": operation, "expires_at": expires_at}
        if "generation" in item:
            generation = item["generation"]
            if not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation):
                continue
            entry["generation"] = generation
        result.append(entry)
    return result


def _write_entries(path: Optional[str], entries: list[dict[str, str]]) -> None:
    if not path:
        return
    if not entries:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return
    # Match the actual encoding used by _atomic_write_json.
    encoded = json.dumps(entries).encode("utf-8")
    if len(entries) > _MAX_ENTRIES or len(encoded) > _MAX_BYTES:
        raise ObligationCapacityError("obligation state exceeds bound")
    _atomic_write_json(path, entries)


def eligible_memory(conn: Any, namespace: str, memory_id: str) -> Optional[dict]:
    """Return only an exact, currently injectable memory row."""
    if not _valid_namespace(namespace) or not isinstance(memory_id, str) or not _ID_RE.fullmatch(memory_id):
        return None
    now = _utc_now()
    try:
        row = conn.execute(
            "SELECT id,namespace,type,content,tags,source_ref,source_hash,confidence,signal,"
            "valid_from,valid_until,superseded_at,update_of,taint,trust_score,"
            "applied_count,violated_count FROM memory WHERE id=? AND namespace=?",
            (memory_id, namespace),
        ).fetchone()
        if row is None:
            return None
        value = dict(row) if hasattr(row, "keys") else {
            "id": row[0], "namespace": row[1], "type": row[2], "content": row[3],
            "tags": row[4], "source_ref": row[5], "source_hash": row[6],
            "confidence": row[7], "signal": row[8], "valid_from": row[9],
            "valid_until": row[10], "superseded_at": row[11], "update_of": row[12],
            "taint": row[13], "trust_score": row[14], "applied_count": row[15],
            "violated_count": row[16],
        }
        if value.get("superseded_at"):
            return None
        if value.get("valid_from"):
            valid_from = _parse_time(value["valid_from"])
            if valid_from is None or valid_from > now:
                return None
        if value.get("valid_until"):
            valid_until = _parse_time(value["valid_until"])
            if valid_until is None or valid_until <= now:
                return None
        try:
            expiry = conn.execute("SELECT inject_until FROM memory_expiry WHERE memory_id=?", (memory_id,)).fetchone()
        except Exception:
            return None
        if expiry is not None:
            inject_until = _parse_time(expiry[0])
            if inject_until is None or inject_until <= now:
                return None
        from storelib.recall import _classify_credential
        if _classify_credential(value):
            return None
        return value
    except Exception:
        return None


def _live_entry(conn: Any, namespace: str, entry: dict[str, str]) -> Optional[dict[str, str]]:
    if entry.get("namespace") != namespace or _parse_time(entry.get("expires_at")) is None:
        return None
    if _parse_time(entry["expires_at"]) <= _utc_now():
        return None
    if normalize_operation(entry.get("operation")) != entry.get("operation"):
        return None
    if eligible_memory(conn, namespace, entry.get("memory_id", "")) is None:
        return None
    return dict(entry)


def _unexpired_entries(entries: list[dict[str, str]], now: datetime) -> list[dict[str, str]]:
    return [entry for entry in entries
            if (expiry := _parse_time(entry.get("expires_at"))) is not None and expiry > now]


def pending_marker_locked(data_dir: str, namespace: str, session_key: str,
                          memory_id: str, operation: Optional[str],
                          generation: Optional[str]) -> bool:
    """Whether an unexpired exact pending marker exists (caller owns lock)."""
    if not (_valid_namespace(namespace) and session_key and _ID_RE.fullmatch(memory_id or "")):
        return False
    entries = _unexpired_entries(_read_entries(_obligations_path(data_dir, session_key)), _utc_now())
    return any(entry["namespace"] == namespace and entry["memory_id"] == memory_id
               and entry["operation"] == operation and entry.get("generation") == generation
               and normalize_operation(entry["operation"]) == operation
               for entry in entries)


def put(conn: Any, data_dir: str, namespace: str, session_id: str, memory_id: str,
        operation: str, expires_at: str) -> dict:
    normalized = normalize_operation(operation)
    if not _valid_reference(namespace, session_id, memory_id):
        raise ValueError("invalid obligation reference")
    if not normalized or _is_cheap_read(normalized):
        raise ValueError("unsupported obligation operation")
    expiry = _parse_time(expires_at)
    if expiry is None or eligible_memory(conn, namespace, memory_id) is None:
        raise ValueError("ineligible obligation reference")
    entry = {"memory_id": memory_id, "namespace": namespace,
             "operation": normalized, "expires_at": expires_at}
    session_key = _session_key(session_id)
    with _delivery_state_lock(data_dir):
        path = _obligations_path(data_dir, session_key)
        # Expired historical entries never consume the fixed 64-reference
        # budget.  An expired *new* request remains a successful no-op, which
        # preserves the public lifecycle contract and C2's expiry fixture.
        now = _utc_now()
        entries = _unexpired_entries(_read_entries(path, for_write=True), now)
        if expiry > now:
            previous = next((old for old in entries if old["namespace"] == namespace
                             and old["memory_id"] == memory_id), None)
            if previous is not None:
                entries.remove(previous)
            stored = dict(entry)
            if previous is not None and previous["operation"] == normalized:
                # Legacy markers retain their absent generation on refresh so
                # an in-flight legacy ACK can still settle that same marker.
                if "generation" in previous:
                    stored["generation"] = previous["generation"]
            else:
                stored["generation"] = uuid.uuid4().hex
            entries.append(stored)
        _write_entries(path, entries)
    return dict(entry)


def pending(conn: Any, data_dir: str, namespace: str, session_id: str, *,
            include_generation: bool = False) -> list[dict]:
    if not _valid_namespace(namespace) or not session_id:
        return []
    path = _obligations_path(data_dir, _session_key(session_id))
    entries = [entry for entry in _read_entries(path) if _live_entry(conn, namespace, entry)]
    if not include_generation:
        for entry in entries:
            entry.pop("generation", None)
    return entries


def preview_entries(conn: Any, data_dir: str, namespace: str, session_id: str,
                    limit: int = 3) -> list[dict]:
    if not isinstance(limit, int) or limit <= 0:
        return []
    return pending(conn, data_dir, namespace, session_id)[:min(limit, 3)]


def _remove_locked(data_dir: str, namespace: str, session_key: str, memory_id: str) -> bool:
    path = _obligations_path(data_dir, session_key)
    entries = _read_entries(path, for_write=True)
    kept = [entry for entry in entries if not (
        entry["namespace"] == namespace and entry["memory_id"] == memory_id)]
    if len(kept) == len(entries):
        return False
    _write_entries(path, kept)
    return True


def remove_confirmed_locked(data_dir: str, namespace: str, session_key: str,
                            memory_id: str, operation: Optional[str],
                            generation: Optional[str]) -> None:
    """Remove a confirmed delivery while the caller already owns the lock."""
    if pending_marker_locked(data_dir, namespace, session_key, memory_id, operation, generation):
        _remove_locked(data_dir, namespace, session_key, memory_id)


def remove(data_dir: str, namespace: str, session_id: str, memory_id: str) -> bool:
    if not _valid_reference(namespace, session_id, memory_id):
        raise ValueError("invalid obligation reference")
    with _delivery_state_lock(data_dir):
        return _remove_locked(data_dir, namespace, _session_key(session_id), memory_id)


def clear_for_session_locked(data_dir: str, session_key: str) -> None:
    """Terminal clear; caller owns the delivery-state lock."""
    path = _obligations_path(data_dir, session_key)
    if path:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
