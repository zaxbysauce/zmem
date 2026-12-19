"""Session identity registry shared by every SessionStart writer (FC-1).

The closeout gate refuses an ack for a session id that no host session ever
registered (see ``cli.py``'s closeout family). That needs exactly TWO
implementations of the registry, not one per host: one append used by every
writer, and one verification used by the gate. Duplicating either is how
this check goes silently wrong — an inverted ``anonymous-`` predicate on the
writer side, or a verifier that disagrees with the writer, either refuses
every closeout or verifies none of them, and neither shows up as a failure
in the writer's own tests.

The registry is a PRESENCE check on a file the local user can write: it
catches an id that never belonged to a session on this box. It does not
prove a session is genuine (a deliberate forgery is out of scope), and it
must never be deleted to clear a refusal — that disables the check for every
session on the box.

On-disk contract (first shipped with this check; there is no prior data to
migrate): one JSON object per line in ``<ops dir>/sessions.jsonl`` with the
fields ``session_id``, ``ts``, ``host`` and ``anonymous``. Readers key on
``session_id`` and ``anonymous`` and ignore unknown fields, so a later
additive field is forward-compatible.
"""

from __future__ import annotations

import json
import os
import sys
import time

MANIFEST_NAME = "sessions.jsonl"

_DECISIONS_LOG = "zmem-decisions.log"


def _safe_token(value, limit: int = 128) -> str:
    """A bounded, single-line form of an id for the decision log."""
    text = "".join(ch if (ch.isalnum() or ch in "._:@-") else "_"
                   for ch in str(value))
    return text[:limit] or "-"


def iter_jsonl_records(lines, accept=None):
    """Yield complete JSON records from JSONL text, resynchronizing only over
    CONCATENATED complete values.

    A torn prefix is deliberately not guessed at: it is ambiguous with an
    object nested inside it, and any tail heuristic that accepts the former
    promotes the latter. The writer repairs the line boundary instead
    (see ``register_session``).
    """
    decoder = json.JSONDecoder()
    for line in lines:
        text = line.strip()
        if not text:
            continue
        index = 0
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text):
                break
            try:
                record, index = decoder.raw_decode(text, index)
            except (TypeError, ValueError, RecursionError):
                break
            if accept is None or accept(record):
                yield record


def is_registry_record(record) -> bool:
    """The on-disk contract's identity shape (see the module docstring)."""
    return (isinstance(record, dict)
            and isinstance(record.get("session_id"), str)
            and isinstance(record.get("anonymous"), bool))


def _record_failure(ops_dir: str, session_id: str, exc: BaseException) -> None:
    """Record a failed registry append where an operator or agent can see it.

    The decision log is the payloads' existing audit surface; when even that
    cannot be written (unwritable/full/locked data directory), stderr is the
    last non-silent channel. Never raises.
    """
    line = ("[%d] zmem-hook status=silent reason=registry-write-failed "
            "ids=[] all=[] exc=0 sid=%s moment=session_start\n"
            % (int(time.time()), _safe_token(session_id)))
    try:
        parent = os.path.dirname(os.path.abspath(ops_dir))
        path = os.path.join(parent, _DECISIONS_LOG)
        try:
            if os.path.getsize(path) >= 262144:
                # Shift the existing segments before rotating in the active
                # log: a bare replace would clobber the hook rotator's
                # newest segment.
                for index in (2, 1):
                    newer = path + ".%d" % index
                    if os.path.exists(newer):
                        os.replace(newer, path + ".%d" % (index + 1))
                os.replace(path, path + ".1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
        return
    except Exception:  # noqa: BLE001 - diagnostics are best-effort
        pass
    try:
        sys.stderr.write(line)
    except Exception:  # noqa: BLE001 - stderr may be closed
        pass


def registry_path(ops_dir: str) -> str:
    """The registry file living beside the per-session closeout markers."""
    return os.path.join(ops_dir, MANIFEST_NAME)


def _lock_handle(handle):
    """Advisory whole-file lock for the append boundary; bounded, optional.

    Returns an unlock callable, or None when no lock could be taken (the
    append then proceeds best-effort exactly as before). Locking is not part
    of the data format - it only serializes the read-repair-write window.
    """
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        for _ in range(100):
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

                def _unlock():
                    # The lock region starts at the position held at lock
                    # time; writes move the offset, so rewind before unlock.
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                return _unlock
            except OSError:
                time.sleep(0.01)
        return None
    import fcntl
    for _ in range(100):
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            time.sleep(0.01)
    return None


def append_line(path: str, data: bytes) -> None:
    """Append bytes to a line-oriented sidecar, repairing a torn boundary first.

    A torn tail without its trailing newline must not fuse with this line:
    insert the missing newline instead of truncating, so a complete
    predecessor record is preserved. The read-repair-write window is
    serialized by an advisory lock where the platform provides one (bounded;
    best-effort when it cannot be taken). Callers own error handling.
    """
    try:
        handle_ctx = open(path, "a+b")
    except PermissionError:
        # A write-only sidecar cannot be inspected; keep the base-level
        # behaviour (plain append) instead of failing the write entirely.
        # One leading newline separates a possibly torn predecessor without
        # ever truncating data (an empty line is skipped by every reader).
        with open(path, "ab") as handle:
            handle.write(b"\n" + data)
        return
    with handle_ctx as handle:
        unlock = _lock_handle(handle)
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b"\n":
                    handle.write(b"\n")
            handle.write(data)
        finally:
            if unlock is not None:
                try:
                    unlock()
                except OSError:
                    pass


def append_jsonl_record(path: str, record: dict) -> None:
    """Append one JSONL record with boundary repair (see ``append_line``)."""
    append_line(path, (json.dumps(record, separators=(",", ":"))
                       + "\n").encode("utf-8"))


def register_session(ops_dir: str, session_id: str, host: str,
                     *, anonymous: bool | None = None) -> bool:
    """Append ONE identity record; best-effort, never raises.

    ``anonymous`` defaults to the same ``anonymous-`` convention the SessionStart
    payload uses for host-less invocations, so a writer cannot disagree with the
    verifier over what counts as anonymous.

    Returns True only when a record line was written. False means "this session
    start continues unchanged, and this session's closeout will report
    unverified" — never an exception and never a failed host session start.
    """
    try:
        if anonymous is None:
            anonymous = session_id.startswith("anonymous-")
        os.makedirs(ops_dir, exist_ok=True)
        record = {
            "session_id": session_id,
            "ts": time.time(),
            "host": str(host or ""),
            "anonymous": bool(anonymous),
        }
        path = registry_path(ops_dir)
        append_jsonl_record(path, record)
        return True
    except Exception as exc:  # noqa: BLE001 - registry writes are best-effort
        _record_failure(ops_dir, session_id, exc)
        return False


def session_verified(registry_file: str, session_id: str) -> bool | None:
    """Tri-state answer for one session id.

    ``None``  no registry file at all — an unverified pre-upgrade install, so
              the gate keeps its historical behaviour.
    ``True``  a matching record whose ``anonymous`` is exactly ``False``.
    ``False`` anything else: an absent id, an anonymous record, a non-dict
              line, or an unreadable/undecodable file. Missing and malformed
              entries fail CLOSED once the registry exists.
    """
    if not os.path.exists(registry_file):
        return None
    try:
        with open(registry_file, "r", encoding="utf-8") as handle:
            for record in iter_jsonl_records(handle, is_registry_record):
                if (record.get("session_id") == session_id
                        and record.get("anonymous") is False):
                    return True
    except (OSError, ValueError, RecursionError):
        # UnicodeDecodeError (a non-UTF8 byte) is a ValueError, and a deeply
        # nested line raises RecursionError: either way the file is
        # unreadable as a registry, which is a refusal, never a crash.
        return False
    return False
