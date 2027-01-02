"""Durable client operation queue and its per-principal loss journals.

The selected default store keeps its historical sibling queue. Custom store
filenames have independent queues so sharing a data directory does not share
pending operations or loss evidence.

Queue mutations use an inter-process lock. Records are redacted before they
reach disk and JSONL writes have projected byte limits. Readers can resume
after a torn record. Staged expiry and refusal records are written before the
queue is replaced. A retry rewrites previously staged evidence durably before
it can prune, and a terminal receipt resolves any staged expiry for that op.
The expired journal has a size and an age limit. A record that a limit removes
stays counted in the journal.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shlex
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

QUEUE_DIR_NAME = "queue"
_DEFAULT_MAX_BYTES = 10 * 1024 * 1024
_DEFAULT_MAX_AGE_DAYS = 7.0
_EXPIRED_RECORD_MAX_AGE_DAYS = 30.0
_PENDING_LIMIT = 5
_LINE_CAP = 200
# The hub refuses any batch over 256 ops (mcp_server apply_ops) — the
# flush chunks to that limit so a large backlog drains instead of wedging.
FLUSH_CHUNK = 256
# The hub refuses a request above 4 MiB, and its apply-ops an input above it
# (issue #772). A batch keeps a reserve for the envelope of the request, and for
# the type and tags that ``_sent_ops`` writes into old captures.
REQUEST_MAX_BYTES = 4 * 1024 * 1024
FLUSH_MAX_BYTES = REQUEST_MAX_BYTES - 16 * 1024
REFUSAL_STATUSES = ("rejected", "blocked")
_OP_FIELDS = ("op_id", "op", "args", "depends_on", "client_seq")
NAMESPACE_SECRET_LIKE = "namespace_secret_like"
NAMESPACE_REFUSAL = ("the namespace looks like a credential; nothing was "
                     "queued. Give another namespace, for example with "
                     "--namespace")
OPERATION_TOO_LARGE = "operation_too_large"
# What a caller says when ``enqueue`` refuses an operation with this error.
REFUSAL_TEXT = {
    NAMESPACE_SECRET_LIKE: NAMESPACE_REFUSAL,
    OPERATION_TOO_LARGE: ("the operation is too large for one request to the "
                          "hub; nothing was queued. Split the text into "
                          "shorter ones")}

# Bootstrap sibling imports (host.py, redaction.py) the same way broker.py
# does, so `import fleet.opqueue` works standalone.
_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


class QueueOverflowError(RuntimeError):
    """The queue is at its bound — the enqueue is REFUSED, never dropped."""


def _source(env=None):
    return os.environ if env is None else env


def _host_config():
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import host
    return host


def _store_queue_dir(store: Path) -> Path:
    base = store.parent / QUEUE_DIR_NAME
    filename = os.path.normcase(store.name)
    if filename == "store.sqlite":
        return base
    # The containing directory already scopes the identity. Keying only the
    # resolved filename keeps a store and its queue together on relocation.
    identity = filename.encode("utf-8", errors="surrogatepass")
    return base / "stores" / hashlib.sha256(identity).hexdigest()


def queue_dir(env=None) -> Path:
    """Resolve custody by the selected store, without modifying the environment."""
    store = _host_config().resolve_store_path(env).resolve()
    return _store_queue_dir(store)


def queue_directory_hints(env=None) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Return legacy and ambiguous queue locations for read-only diagnosis."""
    host = _host_config()
    selected = host.resolve_store_path(env)
    active = _store_queue_dir(selected.resolve()).resolve()
    paths = [selected.parent / QUEUE_DIR_NAME]
    data_dir = host.configured_data_dir(env)
    if data_dir is not None:
        paths.append(data_dir / QUEUE_DIR_NAME)
    candidates = {}
    sibling_queues = set()
    for path in paths:
        candidate = path.resolve()
        if candidate != active:
            candidates[candidate] = None
        sibling = path.parent / "store.sqlite"
        if sibling.is_file():
            sibling_queues.add(_store_queue_dir(sibling.resolve()).resolve())
    legacy = tuple(path for path in candidates if path not in sibling_queues)
    ambiguous = tuple(path for path in candidates if path in sibling_queues)
    return legacy, ambiguous


def legacy_queue_dirs(env=None) -> tuple[Path, ...]:
    """Return only the earlier locations without a known active sibling."""
    legacy, _ = queue_directory_hints(env)
    return legacy


def queue_path(principal: str, env=None) -> Path:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in principal)
    return queue_dir(env) / f"ops-{safe or 'local'}.jsonl"


def _max_bytes(env=None, key: str = "ZMEM_OPQUEUE_MAX_BYTES",
               default: int = _DEFAULT_MAX_BYTES) -> int:
    raw = _source(env).get(key, "").strip()
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def _refused_max_bytes(env=None) -> int:
    return _max_bytes(env, "ZMEM_OPQUEUE_REFUSED_MAX_BYTES", _max_bytes(env))


def _max_age_days(env=None) -> float:
    raw = _source(env).get("ZMEM_OPQUEUE_MAX_AGE_DAYS", "").strip()
    try:
        value = float(raw)
        return value if value > 0 else _DEFAULT_MAX_AGE_DAYS
    except ValueError:
        return _DEFAULT_MAX_AGE_DAYS


def _harden(path: Path, mode: int = 0o600) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


@contextlib.contextmanager
def _queue_lock(path: Path):
    """An inter-process advisory lock over one queue file's read-modify-
    write window (enqueue's read+append and the whole-file rewrites). The
    hook and the broker are separate processes racing on the SAME file; a
    plain read-then-replace silently destroys a concurrent append. The
    lock file is per-queue and never deleted (delete-on-close would race
    with waiters)."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _read_file(path: Path, *, max_bytes: int | None = None,
               strict: bool = False) -> tuple[list[dict[str, Any]], str]:
    """Read intact JSONL rows and carry torn lines through any rewrite."""
    try:
        if max_bytes is None:
            text = path.read_text(encoding="utf-8", errors="replace")
        else:
            with path.open("rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                _check_queue_size(path, size, max_bytes)
                raw = handle.read(size + 1)
                if len(raw) != size:
                    raise OSError(f"{path.name} changed during journal read")
            text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
    except FileNotFoundError:
        return [], ""
    except OSError:
        if strict or max_bytes is not None:
            raise
        return [], ""
    entries: list[dict[str, Any]] = []
    torn_parts: list[str] = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            torn_parts.append(line)
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries, "\n".join(torn_parts)


def _read_entries(path: Path) -> list[dict[str, Any]]:
    return _read_file(path)[0]


def _sync_parent_directory(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def _write_entries(path: Path, entries: list[dict[str, Any]],
                   torn_tail: str = "", *, max_bytes: int | None = None,
                   strict_sync: bool = False) -> None:
    body = "".join(json.dumps(e, ensure_ascii=True) + "\n" for e in entries)
    if torn_tail:
        body += ("" if torn_tail.startswith("\n") else "\n") + torn_tail
    if max_bytes is not None:
        _check_queue_size(path, len(body.replace("\n", os.linesep).encode("utf-8")), max_bytes)
    suffix = ".tmp.rewrite" if strict_sync else ".tmp." + uuid.uuid4().hex[:8]
    tmp = path.with_name(path.name + suffix)
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        _harden(tmp)
        os.replace(tmp, path)
        if strict_sync:
            _sync_parent_directory(path)
        elif max_bytes is not None:
            try:
                _sync_parent_directory(path)
            except OSError as exc:
                # The replacement is already visible. Return the committed
                # operation identity and report uncertain crash durability.
                logging.getLogger(__name__).warning(
                    "fleet queue replaced but directory sync failed: %s", exc)
    finally:
        tmp.unlink(missing_ok=True)
    _harden(path)


def _check_queue_size(path: Path, projected_bytes: int, max_bytes: int) -> None:
    if projected_bytes > max_bytes:
        raise QueueOverflowError(
            f"op queue {path.name} is at the {max_bytes}-byte "
            "bound; enqueue refused (never silently dropped)")


def expired_journal_path(principal: str, env=None) -> Path:
    return queue_path(principal, env).with_suffix(".expired.jsonl")


def refused_journal_path(principal: str, env=None) -> Path:
    return queue_path(principal, env).with_suffix(".refused.jsonl")


def read_journal(path: Path, env=None) -> list[dict[str, Any]]:
    """Read an entire loss journal within its bound, or report incomplete I/O."""
    limit = (_refused_max_bytes(env) if path.name.endswith(".refused.jsonl")
             else _max_bytes(env))
    return _read_file(path, max_bytes=limit)[0]


def expired_total(principal: str, env=None,
                  queue_ids: set[str] | None = None) -> int | None:
    """Count only journal rows with no matching queue row, or report unknown."""
    try:
        if queue_ids is None:
            entries, _ = _read_file(queue_path(principal, env), strict=True)
            queue_ids = _entry_ids(entries)
        rows = read_journal(expired_journal_path(principal, env), env)
    except (OSError, QueueOverflowError):
        return None
    return len(_entry_ids(rows) - queue_ids) + removed_records(rows)


def removed_records(rows: list[dict[str, Any]]) -> int:
    """Count the expired records that a journal limit has removed."""
    return sum(row["removed_records"] for row in rows
               if type(row.get("removed_records")) is int)


def _entry_ids(rows: list[dict[str, Any]]) -> set[str]:
    return {row["op_id"] for row in rows if isinstance(row.get("op_id"), str)}


def refusal_metadata(entry: Mapping[str, Any]) -> dict[str, str]:
    """Return operational identifiers without retaining arbitrary error text."""
    op = entry.get("op")
    if op not in ("add", "capture", "update", "supersede", "invalidate"):
        op = "op"
    receipt = entry.get("receipt")
    error = receipt.get("error") if isinstance(receipt, Mapping) else entry.get("error")
    if error not in ("namespace_not_allowed", NAMESPACE_SECRET_LIKE,
                     "capability_denied", "dependency_not_committed",
                     "vector_preparation_retry", "invalid_operation",
                     OPERATION_TOO_LARGE,
                     "principal_map_unavailable"):
        error = "operation_rejected"
    return {"op": op, "error": error}


def _append_loss_journal(journal: Path, records: list[dict[str, Any]],
                         max_bytes: int) -> None:
    """Commit requested evidence before a queue mutation can discard its rows."""
    if not records:
        return
    journal.with_name(journal.name + ".tmp.rewrite").unlink(missing_ok=True)
    existing, torn = _read_file(journal, max_bytes=max_bytes)
    recorded = _entry_ids(existing)
    retry = bool(recorded & _entry_ids(records))
    fresh = []
    for record in records:
        op_id = record["op_id"]
        if op_id not in recorded:
            fresh.append(record)
            recorded.add(op_id)
    if retry:
        # A visible append may have survived a failed writeback. Rewriting
        # through a new synced file makes the evidence durable on retry.
        _write_entries(journal, [*existing, *fresh], torn,
                       max_bytes=max_bytes, strict_sync=True)
        return

    body = "".join(json.dumps(record, ensure_ascii=True) + "\n" for record in fresh)
    try:
        with journal.open("rb") as probe:
            size = os.fstat(probe.fileno()).st_size
            if size:
                probe.seek(-1, os.SEEK_END)
                if probe.read(1) != b"\n":
                    body = "\n" + body
    except FileNotFoundError:
        size = 0
    projected = size + len(body.replace("\n", os.linesep).encode("utf-8"))
    _check_queue_size(journal, projected, max_bytes)
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(body)
        handle.flush()
        os.fsync(handle.fileno())
    _harden(journal)
    _sync_parent_directory(journal)


def _archive_refusals(journal: Path, records: list[dict[str, Any]],
                      max_bytes: int) -> None:
    """Archive refusals, or name the step that makes room (issue #768).

    No record is removed here: the refusals are the only trace of writes that
    were never stored, so the operator moves them away."""
    try:
        _append_loss_journal(journal, records, max_bytes)
    except QueueOverflowError as exc:
        needed = _rows_size(records)
        if needed > max_bytes:
            # An empty archive is too small as well, so a move cannot help.
            with contextlib.suppress(FileNotFoundError):
                needed += journal.stat().st_size
            step = ("raise the limit: set ZMEM_OPQUEUE_REFUSED_MAX_BYTES="
                    f"{2 * needed}")
        else:
            # Not *.jsonl: doctor and cutover read each such file as a queue.
            target = journal.with_name(
                f"{journal.name}.{time.strftime('%Y%m%dT%H%M%S')}-"
                f"{uuid.uuid4().hex[:8]}.old")
            step = "move the archive away, which keeps its records. To do so, "
            if os.name != "nt":
                step += "run: " + shlex.join(["mv", str(journal), str(target)])
            elif any(char in str(journal) for char in "%$`!["):
                # cmd or PowerShell can expand it inside the quotes.
                step += f"rename {journal} to {target}"
            else:
                step += f'run: move "{journal}" "{target}"'
        raise QueueOverflowError(f"{exc}. To queue again, {step}") from exc


def _rows_size(rows: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(row, ensure_ascii=True)) + len(os.linesep)
               for row in rows)


def _record_aged(row: Mapping[str, Any], now: float) -> bool:
    expired_at = row.get("expired_at")
    return (isinstance(expired_at, (int, float)) and expired_at
            < now - _EXPIRED_RECORD_MAX_AGE_DAYS * 86400.0)


def _expired_journal_due(journal: Path, max_bytes: int, now: float) -> bool:
    """Is the journal over a limit? Reads no more than its oldest record."""
    try:
        with journal.open(encoding="utf-8", errors="replace") as handle:
            if os.fstat(handle.fileno()).st_size > max_bytes:
                return True
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and "expired_at" in row:
                    return _record_aged(row, now)
    except FileNotFoundError:
        pass
    return False


def _trim_expired_journal(journal: Path, records: list[dict[str, Any]],
                          queue_ids: set[str], max_bytes: int,
                          now: float) -> list[dict[str, Any]]:
    """Apply the limits, and return ``records`` in a form that then fits.

    The removal and its count are one atomic replace. The records of this
    prune are never removed: a retry after a failed queue rewrite would count
    them again. When they alone are too large, they lose their arguments."""
    rows, torn = _read_file(journal, strict=True)
    record_ids = _entry_ids(records)
    settled = [row for row in rows if "removed_records" not in row
               and not _entry_ids([row]) & record_ids]
    staged = [row for row in rows if _entry_ids([row]) & record_ids]
    staged_ids = _entry_ids(staged)
    fresh = [row for row in records if row["op_id"] not in staged_ids]
    kept = [row for row in settled if not _record_aged(row, now)]
    # Room for the largest count row that this call can write.
    room = max_bytes - _rows_size([{
        "removed_records": removed_records(rows) + len(settled)}])
    needed = _rows_size([*kept, *staged, *fresh])
    if torn:
        # A rewrite puts a blank line before it. An append ends it, but a retry
        # (a staged record) rewrites the journal and does not append.
        tail = "\n" + torn + ("\n" if fresh and not staged else "")
        needed += len(tail.replace("\n", os.linesep).encode("utf-8"))
    if needed <= room and len(kept) == len(settled):
        return records
    if needed > room and torn:
        # No loss to count: an append that broke off left its op in the queue.
        torn, needed = "", _rows_size([*kept, *staged, *fresh])
    evicted = 0
    while needed > room and evicted < len(kept):
        needed -= _rows_size([kept[evicted]])
        evicted += 1
    kept = kept[evicted:]
    if needed > room:
        fields = ("op_id", "op", "status", "expired_at")
        staged, records = ([{k: row[k] for k in fields if k in row}
                            for row in part] for part in (staged, records))
        fresh = [row for row in records if row["op_id"] not in staged_ids]
        _check_queue_size(
            journal, max_bytes - room + _rows_size([*staged, *fresh]), max_bytes)
    # A record that the queue still holds is not a loss yet.
    removed = removed_records(rows) + len(
        _entry_ids(settled) - _entry_ids(kept) - queue_ids)
    _write_entries(journal, [*([{"removed_records": removed}] if removed else []),
                             *kept, *staged],
                   torn, max_bytes=max_bytes, strict_sync=True)
    return records


def _discard_stale_expiries(journal: Path, ids: set[str], max_bytes: int) -> None:
    """Remove expiry records superseded by terminal outcomes under the queue lock."""
    if not ids:
        return
    try:
        journal.stat()
    except FileNotFoundError:
        return
    journal.with_name(journal.name + ".tmp.rewrite").unlink(missing_ok=True)
    rows, torn = _read_file(journal, max_bytes=max_bytes)
    kept = [row for row in rows
            if not isinstance(row.get("op_id"), str) or row["op_id"] not in ids]
    # A previous replace can be visible even if its parent sync failed.
    # Re-establish durability before releasing terminal custody on retry.
    _write_entries(journal, kept, torn, max_bytes=max_bytes, strict_sync=True)


def _partition_by_age(entries: list[dict[str, Any]], max_age_days: float
                      ) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
                                 list[dict[str, Any]]]:
    """Separate current rows and aged pending/terminal outcomes."""
    cutoff = time.time() - max_age_days * 86400.0
    kept: list[dict[str, Any]] = []
    expired: list[dict[str, Any]] = []
    retired: list[dict[str, Any]] = []
    for entry in entries:
        try:
            ts = float(entry.get("enqueued_at", 0))
        except (TypeError, ValueError):
            ts = 0.0
        if ts >= cutoff or not isinstance(entry.get("op_id"), str):
            kept.append(entry)
        elif entry.get("status") == "pending":
            expired.append(entry)
        else:
            retired.append(entry)
    return kept, expired, retired


def _redact_args(args: Mapping[str, Any],
                 op_ids: "tuple[str, ...]" = ()) -> dict[str, Any]:
    """Redact EVERY string arg before disk (the module contract says the
    ENTRIES are redacted, not two privileged keys — a secret in tags or
    source_ref would otherwise sit on disk for up to the retention
    window).

    ``namespace`` stays as it is. It is an identity and often a path, and a
    marker in it would put several projects under one name on the hub (issue
    #698). ``enqueue`` refuses a namespace that holds a credential, and
    ``_mask_refused_name`` masks it in an entry that is already here.

    An operation ID looks like a secret (32 hex characters). A target that is
    one of ``op_ids`` stays, or the hub could not find that operation (issue
    #772). The queue file already holds these IDs as plain text."""
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from redaction import is_hex_session_ref, redact_training_text
    out = {}
    for key, value in args.items():
        if key == "namespace" or (
                key == "source_ref" and isinstance(value, str)
                and is_hex_session_ref(value)) or (
                key in ("id_or_dep", "id") and isinstance(value, str)
                and value in op_ids):
            out[key] = value
        elif isinstance(value, str):
            redacted, _count = redact_training_text(value)
            out[key] = redacted
        else:
            out[key] = value
    return out


def _mask_refused_name(entry: dict[str, Any]) -> None:
    """Mask the namespace of a finished entry that was refused because of it.

    The entry stays in the file until its retention ends, and it is not sent
    again, so the name is not needed any more (issue #758)."""
    args, receipt = entry.get("args"), entry.get("receipt")
    if (entry.get("status") == "pending" or not isinstance(args, dict)
            or not isinstance(receipt, Mapping)
            or receipt.get("error") != NAMESPACE_SECRET_LIKE):
        return
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from redaction import mask_namespace
    args["namespace"] = mask_namespace(str(args.get("namespace") or ""))


def _namespace_has_credential(args: Mapping[str, Any]) -> bool:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    from redaction import namespace_has_credential
    return namespace_has_credential(str(args.get("namespace") or ""))


def deliverable(value: Any) -> bool:
    """False for a value that no request to the hub can hold.

    The HTTP client writes strict JSON in UTF-8, so one lone surrogate or one
    NaN would fail each flush of the whole chunk (issue #768)."""
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except ValueError:
        return False
    return True


def valid_dependency(value: Any) -> bool:
    """False for a ``depends_on`` that is not an operation ID. Without this check
    an operation could be applied before its dependency (issue #772)."""
    return value is None or (
        isinstance(value, str) and value != "" and deliverable(value))


def _sent_size(entry: Mapping[str, Any]) -> int:
    """The bytes of an entry as the hub gives it to apply-ops: one UTF-8 line.
    Its form in the request is not larger."""
    line = json.dumps({k: entry.get(k) for k in _OP_FIELDS}, ensure_ascii=False)
    return len(line.encode("utf-8", "surrogatepass")) + len("\r\n")


def _sent_ops(rows: list[dict[str, Any]], env=None) -> list[dict[str, Any]]:
    """The queued rows as a request holds them."""
    from capture_quality import remote_capture_enabled
    ops = [{k: row.get(k) for k in _OP_FIELDS} for row in rows]
    for op in ops if remote_capture_enabled(_source(env)) else ():
        # An older hook queued the detector class as the type (#698). A
        # masked namespace stays refused: it can name several projects.
        args = op["args"] if isinstance(op["args"], dict) else {}
        if (op["op"] == "capture" and args.get("signal") == "user"
                and args.get("type") in ("auto", "explicit", "positive", "guardrail")
                and "[REDACTED_" not in str(args.get("namespace"))):
            op["args"] = {**args, "type": "lesson",
                          "tags": "correction-" + args["type"]}
    return ops


def _too_large(entry: dict[str, Any], env=None) -> bool:
    """True when the hub would refuse a request that holds only this entry."""
    if _sent_size(entry) <= FLUSH_MAX_BYTES:
        return False
    [op] = _sent_ops([entry], env)
    # The request of ``McpHttp.apply_ops``, with numbers that are not shorter.
    request = {"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {
        "name": "apply_ops", "arguments": {
            "ops": [op], "principal": "", "client_protocol": 1,
            "deadline_ms": 99999}}}
    body = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    return max(len(body.encode("utf-8", "surrogatepass")),
               _sent_size(op)) > REQUEST_MAX_BYTES


def _refuse_undeliverable(principal: str, entries: list[dict[str, Any]],
                          env=None) -> bool:
    """Refuse the pending entries that can never reach the hub.

    An older client queued a name that ``enqueue`` refuses now, because it knew
    a token only in its real case (issue #698), or an entry is not
    ``deliverable``, or it is too large for a request of its own (issue #772).
    An entry that depends on a refused one is blocked: ``flush`` would otherwise
    look for the refused entry each time and stop there.
    Returns whether an entry changed."""
    receipts: dict[str, dict[str, Any]] = {}
    for entry in entries:
        op_id, args = entry.get("op_id"), entry.get("args")
        dependency = entry.get("depends_on")
        if entry.get("status") != "pending" or not isinstance(op_id, str):
            continue
        if isinstance(args, Mapping) and _namespace_has_credential(args):
            receipts[op_id] = {"op_id": op_id, "status": "rejected",
                               "error": NAMESPACE_SECRET_LIKE}
        elif (not valid_dependency(dependency)
              or not deliverable({k: entry.get(k) for k in _OP_FIELDS})):
            receipts[op_id] = {"op_id": op_id, "status": "rejected",
                               "error": "invalid_operation"}
        elif _too_large(entry, env):
            receipts[op_id] = {"op_id": op_id, "status": "rejected",
                               "error": OPERATION_TOO_LARGE}
        elif isinstance(dependency, str) and dependency in receipts:
            receipts[op_id] = {"op_id": op_id, "status": "blocked",
                               "error": "dependency_not_committed"}
    if receipts:
        mark_receipts(principal, list(receipts.values()), env)
    return bool(receipts)


def enqueue(principal: str, op: str, args: Mapping[str, Any],
            depends_on: Optional[str] = None, client_seq: Optional[int] = None,
            env=None, dedup_key: Optional[str] = None,
            legacy_dedup_key: Optional[str] = None) -> dict[str, Any]:
    """Append one redacted op entry; returns the entry as queued plus the
    additive ``expired_dropped`` count for aged pending rows pruned here.
    Aged refusals retain separate, bounded operational evidence.

    ``dedup_key`` (issue #374 capture replay suppression): when a live
    entry already carries the same key the enqueue is a no-op that returns
    the existing entry. A refused entry was never stored, so it does not
    absorb a repeat (issue #698).

    A namespace that holds a credential is refused: the result has status
    ``rejected`` and error ``namespace_secret_like``, and nothing is written.
    This is not an exception, because a caller can answer an exception with a
    local copy of the raw text. An operation that no request can hold is refused
    in the same way with ``operation_too_large`` (issue #772)."""
    if _namespace_has_credential(args):
        return {"op_id": uuid.uuid4().hex, "op": op, "status": "rejected",
                "error": NAMESPACE_SECRET_LIKE, "expired_dropped": 0}
    path = queue_path(principal, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    # A hardened directory must keep the owner +x bit: 0o600 on a POSIX
    # directory removes search permission, so even the owner cannot stat
    # inside it and the next enqueue dies with EACCES at path.exists().
    _harden(path.parent, 0o700)

    with _queue_lock(path):
        # Preserve the pre-reap sequence high-water mark even if every prior
        # entry has expired, but never deduplicate against an expired entry.
        prior_entries, torn_tail = _read_file(path, strict=True)
        seqs = [int(e.get("client_seq", 0)) for e in prior_entries
                if isinstance(e.get("client_seq"), int)]
        entries, expired_rows, retired_rows = _partition_by_age(
            prior_entries, _max_age_days(env))
        live = [e for e in entries
                if e.get("status") not in REFUSAL_STATUSES]
        if dedup_key:
            for e in live:
                if e.get("dedup_key") == dedup_key:
                    return {**e, "expired_dropped": 0}
        # Legacy capture keys were shared across all project namespaces in
        # this principal's queue. Match them only when the stored operation
        # proves it belongs to the requested namespace, under the same lock
        # as the append. Other operation types retain their existing behavior.
        namespace = args.get("namespace")
        if (op == "capture" and legacy_dedup_key and isinstance(namespace, str)
                and namespace):
            for e in live:
                stored_args = e.get("args")
                if (e.get("op") == "capture" and e.get("dedup_key") == legacy_dedup_key
                        and isinstance(stored_args, dict)
                        and stored_args.get("namespace") == namespace):
                    return {**e, "expired_dropped": 0}
        next_seq = (seqs[-1] + 1) if seqs else 1
        if client_seq is None:
            client_seq = next_seq
        if client_seq <= (seqs[-1] if seqs else 0):
            raise ValueError(
                f"client_seq {client_seq} is not monotonic "
                f"(last is {seqs[-1] if seqs else 0})")

        entry = {
            "op_id": uuid.uuid4().hex,
            "op": op,
            "args": _redact_args(args, (
                *_entry_ids(prior_entries),
                *([depends_on] if isinstance(depends_on, str) else []))),
            "depends_on": depends_on,
            "client_seq": client_seq,
            "status": "pending",
            "enqueued_at": time.time(),
        }
        if _too_large(entry, env):
            return {"op_id": entry["op_id"], "op": op, "status": "rejected",
                    "error": OPERATION_TOO_LARGE, "expired_dropped": 0}
        if dedup_key:
            entry["dedup_key"] = dedup_key
        max_bytes = _max_bytes(env)
        if expired_rows or retired_rows:
            now = time.time()
            expiry_journal = expired_journal_path(principal, env)
            # Preserve durable refusal custody before touching expiry evidence.
            _archive_refusals(refused_journal_path(principal, env), [
                {"op_id": row["op_id"], "status": row["status"],
                 "refused_at": now, **refusal_metadata(row)}
                for row in retired_rows if row.get("status") in REFUSAL_STATUSES
            ], _refused_max_bytes(env))
            _append_loss_journal(expiry_journal, _trim_expired_journal(
                expiry_journal, [
                    {**row, "status": "expired", "expired_at": now}
                    for row in expired_rows
                ], _entry_ids(prior_entries), max_bytes, now), max_bytes)
            _discard_stale_expiries(expiry_journal, _entry_ids(retired_rows), max_bytes)
            _write_entries(path, [*entries, entry], torn_tail, max_bytes=max_bytes)
            return {**entry, "expired_dropped": len(expired_rows)}
        size_before = path.stat().st_size if path.exists() else 0
        # PROJECTED bound: refuse when THIS entry would carry the file past
        # its cap (a check-before-append can be overshot by the entry's own
        # size — the docstring promises the bound, so enforce it).
        entry_bytes = len(json.dumps(entry, ensure_ascii=True)
                          .encode("utf-8")) + 1
        _check_queue_size(path, size_before + entry_bytes, max_bytes)
        with path.open("a", encoding="utf-8") as handle:
            # Torn-tail fusion guard: a crash mid-append can leave the file
            # without its trailing newline — appending would fuse the new
            # record onto the fragment and lose BOTH.
            if size_before > 0:
                with path.open("rb") as probe:
                    probe.seek(-1, os.SEEK_END)
                    if probe.read(1) != b"\n":
                        handle.write("\n")
            handle.write(json.dumps(entry, ensure_ascii=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _harden(path)
        # The age limit must also reach a queue that expires nothing. The
        # entry is durable, so a journal error must not refuse it.
        now = time.time()
        expiry_journal = expired_journal_path(principal, env)
        try:
            if _expired_journal_due(expiry_journal, max_bytes, now):
                _trim_expired_journal(
                    expiry_journal, [], _entry_ids(prior_entries), max_bytes, now)
        except (OSError, QueueOverflowError) as exc:
            logging.getLogger(__name__).warning(
                "expired journal not trimmed: %s", exc)
    return {**entry, "expired_dropped": 0}


def pending(principal: str, env=None) -> list[dict[str, Any]]:
    return [e for e in _read_entries(queue_path(principal, env))
            if e.get("status") == "pending"]


def mark_receipts(principal: str, receipts: list[Mapping[str, Any]],
                  env=None, *, pending_before=frozenset()) -> None:
    """Update matching entries' status/receipt by op_id (locked atomic
    rewrite; a torn tail is preserved, never deleted). ``pending_before`` has
    the IDs that were pending when the calling flush read the queue."""
    path = queue_path(principal, env)
    with _queue_lock(path):
        entries, torn = _read_file(path, strict=True)
        by_op = {r["op_id"]: r for r in receipts
                 if isinstance(r, Mapping) and isinstance(r.get("op_id"), str)}
        queued_ids = _entry_ids(entries)
        late_delivered = {op_id for op_id, receipt in by_op.items()
                          if op_id not in queued_ids
                          and receipt.get("status") in ("committed", "duplicate")}
        _discard_stale_expiries(expired_journal_path(principal, env),
                                late_delivered, _max_bytes(env))
        # A retryable vector failure must stay queued, along with blocked
        # descendants. Include the last receipt on still-pending entries so
        # the relationship survives separately receipted flush chunks.
        outcomes = {}
        for entry in entries:
            if entry.get("status") != "pending":
                continue
            op_id = entry.get("op_id")
            outcome = by_op.get(op_id, entry.get("receipt"))
            if isinstance(op_id, str) and isinstance(outcome, Mapping):
                outcomes[op_id] = outcome
        # An entry that an earlier marking kept, and that gets no answer here,
        # stays too (issue #772). Entries without a receipt do not count, so a
        # dependency cycle ends.
        retryable = {op_id for op_id, outcome in outcomes.items()
                     if op_id not in by_op
                     or (outcome.get("status") == "rejected"
                         and outcome.get("error") == "vector_preparation_retry")}
        blocked_children: dict[str, list[str]] = {}
        for entry in entries:
            op_id, dependency = entry.get("op_id"), entry.get("depends_on")
            if (entry.get("status") != "pending" or not isinstance(op_id, str)
                    or not isinstance(dependency, str)):
                continue
            outcome = outcomes.get(op_id, {})
            if (outcome.get("status") == "blocked"
                    and outcome.get("error") == "dependency_not_committed"):
                blocked_children.setdefault(dependency, []).append(op_id)
        # A second flush can commit the parent while this flush waits for its
        # answer (issue #772). The next flush sends the child again. A parent
        # that was delivered before this flush can belong to another principal
        # or store, so there the answer is final.
        frontier = [*retryable, *_entry_ids([
            entry for entry in entries
            if entry.get("status") in ("committed", "duplicate")
        ]).intersection(pending_before)]
        while frontier:
            for child in blocked_children.get(frontier.pop(), ()):
                if child not in retryable:
                    retryable.add(child)
                    frontier.append(child)
        changed = False
        for entry in entries:
            receipt = by_op.get(entry.get("op_id"))
            if receipt is not None and entry.get("status") == "pending":
                status = ("pending" if entry.get("op_id") in retryable
                          else receipt.get("status", "committed"))
                evidence = {k: v for k, v in receipt.items() if k != "op_id"}
                if entry.get("status") != status or entry.get("receipt") != evidence:
                    entry["status"] = status
                    entry["receipt"] = evidence
                    _mask_refused_name(entry)
                    changed = True
        if not changed:
            return
        _write_entries(path, entries, torn)


def operation_preview(entry: Mapping[str, Any], limit: int = _LINE_CAP) -> str:
    """Collapse the existing redacted live text to the caller's display limit."""
    import re
    args = entry.get("args")
    if not isinstance(args, Mapping):
        return ""
    head = args.get("content") or args.get("reason") or ""
    return re.sub(r"\s+", " ", str(head)).strip()[:limit]


def render_pending(overlay_text: str, principal: str, env=None) -> str:
    """Append bounded ``[PENDING]`` lines for the principal's pending ops:
    the NEWEST five (during an outage the write the operator just made
    must be visible, not the oldest) plus, when more than five are
    pending, one exact hidden-count line — ``+<n> more queued op(s) not
    shown`` with n = pending count minus five (no line when n == 0)."""
    rows = pending(principal, env)
    if not rows:
        return overlay_text
    shown = rows[-_PENDING_LIMIT:]
    hidden = len(rows) - len(shown)
    lines = [overlay_text] if overlay_text else []
    lines.append("[PENDING] queued ops not yet confirmed by the hub:")
    for row in shown:
        lines.append(f"[PENDING] {row.get('op', 'op')}: {operation_preview(row)}")
    if hidden > 0:
        lines.append(f"+{hidden} more queued op(s) not shown")
    return "\n".join(lines)


def _with_expired_total(principal: str, env, result: Optional[dict[str, Any]],
                        queue_ids: set[str]) -> Optional[dict[str, Any]]:
    """Copy a transport result before adding the locally observed loss total."""
    if isinstance(result, dict):
        return {**result, "expired_total": expired_total(principal, env, queue_ids)}
    return result


def flush(principal: str, http, env=None,
          deadline_ms: Optional[int] = None, *,
          absolute_deadline: Optional[float] = None) -> Optional[dict[str, Any]]:
    """Send the pending batch to the hub apply_ops tool under the caller's
    REMAINING deadline; mark receipts per chunk. A chunk has at most
    ``FLUSH_CHUNK`` ops and ``FLUSH_MAX_BYTES``.

    The hub request carries NO principal: the authenticated request
    context (the machine's token) IS the identity — a synthetic client-
    chosen id like ``local`` is unroutable at the hub in every auth mode
    and deadlocked the whole queue (review B1). Returns the LAST hub
    result (with the additive ``expired_total`` key — the durable expiry
    count read from the per-principal journal after the staged-row
    exclusion), or None if no chunk was sent. The optional monotonic
    cutoff limits the entire batch; otherwise the budget is applied per
    chunk."""
    all_entries = _read_entries(queue_path(principal, env))
    if _refuse_undeliverable(principal, all_entries, env):
        all_entries = _read_entries(queue_path(principal, env))
    rows = [entry for entry in all_entries if entry.get("status") == "pending"]
    if not rows:
        return None
    queue_ids = _entry_ids(all_entries)
    pending_before = _entry_ids(rows)
    result: Optional[dict[str, Any]] = None
    # A transiently failed child can outlive its committed parent in the
    # pending view. Replay the exact ancestor operations so the hub rebuilds
    # its principal-scoped dependency and canonical-id map on this request.
    # Leave ordinary first-pass chunking unchanged.
    entries_by_id = {e.get("op_id"): e for e in all_entries
                     if isinstance(e.get("op_id"), str)}
    committed_this_flush: set[str] = set()
    start = 0
    while start < len(rows):
        chunk = []
        chunk_bytes = 0
        included = set()
        while start < len(rows):
            row = rows[start]
            receipt = row.get("receipt") or {}
            retry = (isinstance(receipt, Mapping)
                     and (receipt.get("error") == "vector_preparation_retry"
                          or (receipt.get("status") == "blocked"
                              and receipt.get("error") == "dependency_not_committed")))
            ancestors = []
            if retry:
                dependency = row.get("depends_on")
                seen = {row.get("op_id")}
                while dependency and dependency not in included:
                    if not isinstance(dependency, str) or dependency in seen:
                        return _with_expired_total(
                            principal, env,
                            {"ok": False,
                             "error": "dependency_replay_unavailable"},
                            queue_ids)
                    seen.add(dependency)
                    ancestor = entries_by_id.get(dependency)
                    if (ancestor is None
                            or ancestor.get("status") in REFUSAL_STATUSES):
                        # It aged out of the queue file, or it was refused in a
                        # flush that broke off before this row. The hub looks in
                        # its ledger and decides; an error here would stop the
                        # whole queue each time (issue #772).
                        break
                    if ancestor.get("status") not in (
                            "pending", "committed", "duplicate"):
                        return _with_expired_total(
                            principal, env,
                            {"ok": False,
                             "error": "dependency_replay_unavailable"},
                            queue_ids)
                    ancestors.append(ancestor)
                    # apply_ops checks the replay ledger before dependency
                    # resolution. Replaying the nearest committed ancestor
                    # seeds this batch's dependency set and canonical map, so
                    # older committed history need not be resent.
                    if (ancestor.get("status") in ("committed", "duplicate")
                            or dependency in committed_this_flush):
                        break
                    dependency = ancestor.get("depends_on")
                ancestors.reverse()
            additions = [entry for entry in [*ancestors, row]
                         if entry.get("op_id") not in included]
            added_bytes = sum(map(_sent_size, additions))
            if (len(chunk) + len(additions) > FLUSH_CHUNK
                    or chunk_bytes + added_bytes > FLUSH_MAX_BYTES):
                if chunk:
                    break
                if len(additions) > FLUSH_CHUNK:
                    return _with_expired_total(
                        principal, env,
                        {"ok": False, "error": "dependency_replay_too_large"},
                        queue_ids)
                # Too large with its ancestors or for a batch, so send the row
                # alone: ``_refuse_undeliverable`` checked that it fits. The hub
                # finds a committed ancestor in its ledger (issue #772). An
                # ancestor that is still pending was sent before this row and
                # waits for a vector: ``mark_receipts`` then keeps both.
                additions, added_bytes = [row], _sent_size(row)
            chunk_bytes += added_bytes
            for entry in additions:
                chunk.append(entry)
                included.add(entry.get("op_id"))
            start += 1
        ops = _sent_ops(chunk, env)
        chunk_deadline_ms = deadline_ms
        if absolute_deadline is not None:
            remaining_ms = int((absolute_deadline - time.monotonic()) * 1000)
            if remaining_ms < 1:
                break
            chunk_deadline_ms = (remaining_ms if deadline_ms is None
                                 else min(deadline_ms, remaining_ms))
        result = http.apply_ops(ops, principal="",
                                deadline_ms=chunk_deadline_ms)
        if isinstance(result, dict) and result.get("ok") is True:
            committed_this_flush.update(
                receipt.get("op_id") for receipt in result.get("receipts") or []
                if isinstance(receipt, Mapping)
                and receipt.get("status") in ("committed", "duplicate")
                and isinstance(receipt.get("op_id"), str))
            mark_receipts(principal, result.get("receipts") or [], env,
                          pending_before=pending_before)
        else:
            break
    return _with_expired_total(principal, env, result, queue_ids)
