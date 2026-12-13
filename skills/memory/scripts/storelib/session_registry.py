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
import time

MANIFEST_NAME = "sessions.jsonl"


def registry_path(ops_dir: str) -> str:
    """The registry file living beside the per-session closeout markers."""
    return os.path.join(ops_dir, MANIFEST_NAME)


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
        with open(registry_path(ops_dir), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        return True
    except Exception:  # noqa: BLE001 - registry writes are best-effort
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
            for line in handle:
                try:
                    record = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    # RecursionError: json.loads on a deeply nested line.
                    # It is not a ValueError, and this reader must never
                    # crash the closeout gate (the sibling readers catch it
                    # too).
                    continue
                if (isinstance(record, dict)
                        and record.get("session_id") == session_id
                        and record.get("anonymous") is False):
                    return True
    except (OSError, ValueError, RecursionError):
        # UnicodeDecodeError (a non-UTF8 byte) is a ValueError, and a deeply
        # nested line raises RecursionError: either way the file is
        # unreadable as a registry, which is a refusal, never a crash.
        return False
    return False
