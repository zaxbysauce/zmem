#!/usr/bin/env python3
"""Live correction-capture queue for zmem (issue #47, PR 2/4 of the
claude-reflect port).

Ported from claude-reflect (https://github.com/BayramAnnakov/claude-reflect),
MIT-licensed, `scripts/lib/reflect_utils.py` (queue item shape + per-project
queue scoping) and `scripts/capture_learning.py` (hook flow). Attribution
retained per the MIT license.

Why a sidecar queue instead of a direct store write:
  - zmem's design invariant is that HOOKS NEVER WRITE TO THE STORE; hooks nudge,
    and the agent writes via the closeout skill. So the UserPromptSubmit capture
    hook appends candidates to a plaintext sidecar queue here, and the `/closeout`
    skill reviews the queue and calls `add` only for what clears the bar.
  - The queue lives under the SAME data dir as the store (host.resolve_store_path()
    .parent / "queue"), namespace-scoped to one file per namespace, so a candidate
    captured during a Claude Code session is reviewable at the next `/closeout` run
    in ANY host operating on the same repo — the same single-brain model as the
    store.

Design rules (zmem invariants):
  - Stdlib-only, Python 3.11+, cross-platform (Windows CI).
  - The queue is a local plaintext file like the store; the write-time secret
    scan is ADVISORY only (never blocks; redacts in `auto`, annotates
    `secret_warning` in `manual`).
  - Reads are fail-open: a corrupt/unreadable/missing file loads as []. Writes
    never rest on that answer (issue #717): an unreadable file is left alone and
    a corrupt one is moved aside before a new queue starts.

This module is named `correction_queue` (NOT `queue`) specifically to avoid
shadowing Python's stdlib `queue` module. The secret pattern registry lives
in `redaction.py` (the single source of truth since the registry moved out of
this file); this module re-imports it so the queue's redaction can never
drift from the capture policy's.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

# Secret shapes and redaction are dependency-free shared capture policy. Keep
# these imports public for compatibility with callers that historically read
# them from ``correction_queue``.
from redaction import (  # noqa: E402,F401
    SECRET_CREDENTIAL_PATTERNS,
    SECRET_GENERIC_PATTERNS,
    SECRET_PATTERNS,
    redact_secret_like_text,
)

# Capture modes: "auto" redacts before writing; "manual"/"reviewed" keep the
# original wording and set secret_warning so a reviewer sees it. Matches the
# store's CAPTURE_MODES.
CAPTURE_MODES = ("auto", "reviewed", "manual")

# ---------------------------------------------------------------------------
# Queue constants
# ---------------------------------------------------------------------------
# Cap the queue so a runaway detector cannot grow the file unbounded. Oldest
# (by timestamp, chronological FIFO) items roll off first.
MAX_QUEUE_SIZE = 100

# Subdir of the store's data dir that holds the per-namespace queue files.
QUEUE_DIR_NAME = "queue"

# Namespace filename suffix.
QUEUE_EXTENSION = ".json"

# Bound on the per-namespace record of reviewed auto-retain ids (issue #719).
HANDLED_IDS_MAX = 1000

# Item schema version, so the consumer (closeout) can branch if the shape ever
# changes without silently mis-reading an old file.
SCHEMA_VERSION = 1

# A queued item is flagged `stale` when it has sat past its decay_days. Stale
# items are never auto-deleted by load (the cap is the de-facto roll-off; the
# closeout `queue-clear --drop-stale` prunes them). Threshold guard: decay_days
# must be a positive number or the item is never stale.
_MIN_DECAY_DAYS = 1


def _env(name: str) -> str:
    """Read an env var at call time (never cache) so tests can monkeypatch and
    hooks can pick up the launcher's env changes."""
    return os.environ.get(name, "")


# ---------------------------------------------------------------------------
# Capture-mode helpers (reading the SAME registry via redaction.py)
# ---------------------------------------------------------------------------
def normalize_capture_mode() -> str:
    """Resolve the effective capture mode: ZMEM_CAPTURE_MODE env, else "manual".
    Any unknown value falls back to "manual" (the store's policy)."""
    value = _env("ZMEM_CAPTURE_MODE").strip().lower()
    return value if value in CAPTURE_MODES else "manual"


def now_iso() -> str:
    """ISO-8601 UTC timestamp (matches the store's `.json` timestamp format)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# Namespace → filesystem-safe filename encoding
# ---------------------------------------------------------------------------
# Provably collision-free, reversible, Windows-safe encoding of a namespace
# string ("project:github.com/foo/bar") into a single queue filename.
#
#   '_'  -> '__'          (escape the escape char: a single leading '_' in the
#                          output always begins an escape -> no ambiguity)
#   ':'  -> '_c'
#   '/'  -> '_s'
#   '\\' -> '_b'
#   any other char not in [A-Za-z0-9.-] -> '_x' + 2-digit lowercase hex PER
#                                          UTF-8 BYTE of the code point (1-4
#                                          bytes), e.g. 'é' (U+00E9) ->
#                                          '_xc3_xa9'. Covers Windows-invalid
#                                          < > : " | ? * and control chars, and
#                                          stays collision-free for EVERY
#                                          Unicode code point because the full
#                                          UTF-8 encoding (not just the low
#                                          byte) is represented.
#   [A-Za-z0-9.-] -> literal             ('.' is valid mid-filename on Windows)
#
# Example: 'project:github.com/foo/bar' -> 'project_cgithub.com_sfoo_sbar'.
# Every output char belongs to a unique class (literal / '__' / '_c' / '_s' /
# '_b' / '_x'+2hex for one UTF-8 byte), so two distinct inputs can never map to
# the same filename and the inverse is deterministic.
_SAFE_CH = re.compile(r"[A-Za-z0-9.-]")
_HEX = "0123456789abcdef"


def encode_namespace(namespace: str) -> str:
    out: List[str] = []
    for ch in str(namespace or ""):
        if ch == "_":
            out.append("__")
        elif ch == ":":
            out.append("_c")
        elif ch == "/":
            out.append("_s")
        elif ch == "\\":
            out.append("_b")
        elif _SAFE_CH.match(ch):
            out.append(ch)
        else:
            # One token per UTF-8 byte so the full code point is captured:
            # encoding only the low 8 bits of ord(ch) would let two DIFFERENT
            # chars sharing a low byte (e.g. U+00C0 'À' and U+01C0 'ǀ') collide.
            # 'replace' keeps this total/no-raise even for an unpaired surrogate
            # in a namespace string (a pathological input -> lossy, never a crash).
            for b in ch.encode("utf-8", "replace"):
                out.append("_x" + _HEX[(b >> 4) & 0xF] + _HEX[b & 0xF])
    return "".join(out)


def decode_namespace(filename: str) -> str:
    """Inverse of encode_namespace (for diagnostics). Never raises; returns the
    input unchanged if the encoded form is malformed."""
    f = filename
    if f.endswith(QUEUE_EXTENSION):
        f = f[: -len(QUEUE_EXTENSION)]
    out: List[str] = []
    i = 0
    n = len(f)
    while i < n:
        ch = f[i]
        if ch == "_" and i + 1 < n:
            nxt = f[i + 1]
            if nxt == "_":
                out.append("_"); i += 2; continue
            if nxt in ("c", "s", "b"):
                out.append({"_c": ":", "_s": "/", "_b": "\\"}["_" + nxt]); i += 2; continue
            if nxt == "x":
                # One UTF-8 byte per '_xNN' token; gather the contiguous byte
                # run and decode it back to the original code point(s).
                j = i
                raw = bytearray()
                while j + 3 < n and f[j] == "_" and f[j + 1] == "x":
                    hb = f[j + 2:j + 4]
                    if len(hb) != 2 or not all(_h in _HEX for _h in hb):
                        break
                    raw.append(int(hb, 16))
                    j += 4
                if raw:
                    try:
                        out.append(raw.decode("utf-8"))
                    except UnicodeDecodeError:
                        # Fail-soft: never raise on a malformed encoded name.
                        out.append("".join(chr(b) for b in raw))
                    i = j
                    continue
        out.append(ch); i += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# Queue location + I/O
# ---------------------------------------------------------------------------
def _resolve_data_dir() -> Path:
    """Resolve the data dir the queue lives under. Prefer the resolved store's
    parent (so the queue follows ZMEM_STORE/ZMEM_DATA/legacy chain identically
    to the store), falling back to ~/.zmem."""
    try:
        import host as _host
        return _host.resolve_store_path().parent
    except Exception as exc:
        try:
            import host as _host_check
            if isinstance(exc, _host_check.StoreConfigError):
                # Issue #291: a REFUSED configuration (a directory variable
                # naming an existing file) must fail loudly — the ~/.zmem
                # fallback below is for an UNAVAILABLE resolver, never a
                # reason to silently relocate correction sidecars.
                raise
        except ImportError:
            pass
        # Fail-open location: default box-wide data dir.
        return Path(os.path.expanduser("~")) / ".zmem"


def resolve_queue_dir() -> Path:
    """The directory holding per-namespace queue files. Same data dir as the
    store -> cross-host single-brain queue."""
    return _resolve_data_dir() / QUEUE_DIR_NAME


def queue_path_for(namespace: str, queue_dir: Optional[Path] = None) -> Path:
    base = Path(queue_dir) if queue_dir is not None else resolve_queue_dir()
    return base / (encode_namespace(namespace) + QUEUE_EXTENSION)


def _assert_local_fs(queue_dir: Path) -> bool:
    """Best-effort local-FS guard on the queue dir, inheriting the store's
    posture (refuse OneDrive/UNC). Returns True if the queue may proceed, False
    if it must be disabled (a refused location would risk a silently-teared
    rename). Never raises."""
    try:
        import host as _host
        _host.assert_local_fs(queue_dir)
        return True
    except Exception:
        return False


def _harden(path: Path) -> None:
    """Best-effort owner-only permission hardening (chmod 0600/0700 or Windows
    ACL), mirroring the store's `set_owner_only_perms`. Never raises. The queue
    can hold verbatim (possibly secret-bearing) corrections, so it gets the same
    defense-in-depth as the store even though an unwritable location can never
    block capture (the write still happens; only the permission layer is best-
    effort)."""
    try:
        import host as _host
        _host.set_owner_only_perms(path)
    except Exception:
        pass


def _read_list(path: Path) -> list:
    """Read a JSON list. Missing -> []; unreadable raises OSError; bytes that
    are not a JSON list raise ValueError."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise ValueError("not a JSON list")
    return data


class QueueReadError(OSError):
    """A queue or record file exists but its bytes cannot be read."""


def _shown_name(path: Path) -> str:
    """The file name for a message. It holds the namespace, so a name with a
    credential is masked (issue #758)."""
    encoded, extension, rest = path.name.rpartition(QUEUE_EXTENSION)
    try:
        from redaction import namespace_has_credential
        hide = namespace_has_credential(decode_namespace(encoded or path.name))
    except Exception:
        hide = True  # the check did not run
    return "[REDACTED_SECRET]" + extension + rest if hide else path.name


def _load_for_write(path: Path) -> list:
    """Read ahead of a write (caller holds queue_lock). A corrupt file is kept
    under another name; raises OSError when the bytes cannot be read or moved."""
    try:
        return _read_list(path)
    except (ValueError, RecursionError):  # RecursionError: very deep JSON
        pass
    except OSError as exc:
        raise QueueReadError(str(exc)) from exc
    kept = path.with_name(path.name + ".corrupt-" + uuid.uuid4().hex)
    os.replace(str(path), str(kept))
    _harden(kept)
    import sys
    print("zmem: corrupt queue file kept as %s" % _shown_name(kept),
          file=sys.stderr)
    return []


def _corrupt_copies(path: Path) -> List[Path]:
    """The copies _load_for_write set aside for exactly this file."""
    prefix = path.name + ".corrupt-"
    return [p for p in path.parent.glob(prefix + "*")
            if re.fullmatch(r"[0-9a-f]{32}", p.name[len(prefix):])]


def _now_epoch() -> float:
    return time.time()


def _parse_iso_ts(ts: str) -> Optional[float]:
    """Parse an ISO-8601 UTC timestamp produced by now_iso(). None on any
    malformed value (a bad timestamp is never stale — fail toward showing)."""
    try:
        import datetime
        dt = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
        return dt.timestamp()
    except Exception:
        return None


def _flag_stale(items: List[dict], now: float | None = None) -> List[dict]:
    """Annotate each item with `stale: bool` (decay_days elapsed since
    timestamp). Never deletes; each call recomputes against the current clock."""
    if now is None:
        now = _now_epoch()
    for it in items:
        if not isinstance(it, dict):
            continue
        try:
            decay = float(it.get("decay_days") or 0)
        except (TypeError, ValueError):
            decay = 0
        ts = it.get("timestamp")
        parsed = _parse_iso_ts(ts) if isinstance(ts, str) else None
        stale = False
        if parsed is not None and decay >= _MIN_DECAY_DAYS:
            stale = (now - parsed) > decay * 86400
        it["stale"] = bool(stale)
    return items


def load_queue(namespace: str, queue_dir: Optional[Path] = None,
               report: Optional[dict] = None) -> List[dict]:
    """Load a namespace's queue items (stale-flagged). Fail-open: missing/corrupt
    -> []. `report` receives what that hides, from the same read: `unreadable`
    (name of a queue file that cannot be read) and `kept` (names of the damaged
    copies kept aside); file names, never content. Read-only: never write a
    queue back from this answer."""
    path = queue_path_for(namespace, queue_dir)
    try:
        items = _read_list(path)
    except Exception:
        items = []
        if report is not None:
            report["unreadable"] = path.name
    if report is not None:
        try:
            report["kept"] = sorted(
                p.name for p in _corrupt_copies(path)
                + _corrupt_copies(_handled_path_for(namespace, queue_dir)))
        except OSError:
            pass
    # Defensive: only dict items are valid queue entries.
    items = [it for it in items if isinstance(it, dict)]
    return _flag_stale(items)


def load_queue_for_write(namespace: str, queue_dir: Optional[Path] = None) -> List[dict]:
    """load_queue for a caller that will write (holds queue_lock): raises
    OSError instead of reading an unreadable queue as empty."""
    items = _load_for_write(queue_path_for(namespace, queue_dir))
    return _flag_stale([it for it in items if isinstance(it, dict)])


def refresh_queued_locked(namespace: str, newer: dict,
                          queue_dir: Optional[Path] = None) -> bool:
    """Bring queued group items up to date (caller holds queue_lock). Only
    items still queued change, so a reviewed one stays gone, and a smaller
    count (a shorter transcript window) never replaces a larger one."""
    try:
        items = load_queue_for_write(namespace, queue_dir)
    except OSError:
        return False
    changed = False
    for item in items:
        update = newer.get(item.get("id"))
        if not update or update["occurrences"] < item.get("occurrences", 0):
            continue
        for key in ("occurrences", "review_priority", "evidence_ids"):
            if item.get(key) != update[key]:
                item[key] = update[key]
                changed = True
    return not changed or _atomic_write(
        queue_path_for(namespace, queue_dir), items)


def _handled_path_for(namespace: str, queue_dir: Optional[Path] = None) -> Path:
    return queue_path_for(namespace, queue_dir).with_suffix(".handled")


def load_handled_ids(namespace: str, queue_dir: Optional[Path] = None) -> set:
    """Ids of auto-retain candidates already reviewed (caller holds queue_lock).
    Raises OSError when the record cannot be read."""
    ids = _load_for_write(_handled_path_for(namespace, queue_dir))
    return {i for i in ids if isinstance(i, str)}


def _record_handled(namespace: str, items: List[dict],
                    queue_dir: Optional[Path] = None) -> Optional[list]:
    """Remember the auto-retain ids among `items` (they carry retain_hash), so
    a later run over the same evidence does not queue them again. Returns the
    record as it was, or None when nothing changed. Raises OSError on
    failure."""
    new = [it["id"] for it in items
           if it.get("retain_hash") and isinstance(it.get("id"), str)]
    if not new:
        return None
    path = _handled_path_for(namespace, queue_dir)
    before = _load_for_write(path)
    kept = [i for i in before if i not in new]
    if not _atomic_write(path, (kept + new)[-HANDLED_IDS_MAX:]):
        raise OSError("handled-id record write failed")
    return before


def _undo_handled(namespace: str, before: Optional[list],
                  queue_dir: Optional[Path] = None) -> None:
    """Put the record back after a clear that left its items queued: they are
    not reviewed, and older ids must not be evicted for them. Best effort."""
    if before is not None:
        _atomic_write(_handled_path_for(namespace, queue_dir), before)


def _atomic_write(path: Path, items: List[dict]) -> bool:
    """Write `items` atomically (temp file + os.replace). Returns True on
    success; False (fail-open) on any error. os.replace is atomic on Windows
    for a same-volume rename.

    Inherits the store's local-FS guard: a queue under OneDrive/UNC risks a
    silently-teared rename, so when the location is refused the write is
    DISABLED (returns False; the queue stays untouched) rather than risking a
    torn sidecar. The rejection cost is a lost candidate, never a corrupt store.
    """
    if not _assert_local_fs(path.parent):
        return False
    try:
        parent = path.parent
        parent.mkdir(parents=True, exist_ok=True)
        # Harden the queue dir on EVERY write (not just when newly created): a
        # dir created by an earlier/unhardened version would otherwise stay
        # outside owner-only protection. Idempotent and never raises.
        _harden(parent)
        tmp = path.with_name(path.name + ".tmp." + uuid.uuid4().hex)
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(items, f)
                f.flush()
                os.fsync(f.fileno())
            # Harden the temp BEFORE os.replace so no reader can catch verbatim
            # content in the rename-to-final window; retain final-path hardening
            # afterward for defense in depth (perms survive the atomic rename).
            _harden(tmp)
            os.replace(str(tmp), str(path))
            _harden(path)
            return True
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    except Exception:
        return False


def _protected_item(item: dict) -> bool:
    """Preserve explicit instructions, including legacy DeepSeek entries."""
    kind = item.get("type")
    if kind in ("explicit", "guardrail") or item.get("class") in ("explicit", "guardrail"):
        return True
    if not item.get("explicit_correction"):
        return False
    if kind == "auto":  # Older hooks marked every heuristic match explicit.
        return False
    if kind == "correction":
        try:
            import corrections
            return corrections.detect_patterns(str(item.get("message") or ""))[0] in ("explicit", "guardrail")
        except Exception:
            return True  # An unclassifiable legacy entry is protected.
    return True


def _append_queue_locked(namespace: str, item: dict, queue_dir: Optional[Path] = None,
                         *, allow_eviction: bool = True) -> dict:
    """Admit under queue_lock; protect explicit instructions from eviction."""
    if not isinstance(item.get("id"), str) or not item["id"]:
        return {"ok": False, "retryable": True, "reason": "identity_unavailable"}
    try:
        items = load_queue_for_write(namespace, queue_dir)
    except Exception:
        return {"ok": False, "retryable": True, "reason": "queue_unreadable"}
    key = item.get("dedup_key")
    if key:
        for existing in items:
            if existing.get("dedup_key") == key:
                if not isinstance(existing.get("id"), str) or not existing["id"]:
                    return {"ok": False, "retryable": True, "reason": "identity_unavailable"}
                return {"ok": True, "deduped": True, "id": existing.get("id")}
    # Do not silently discard multiple existing entries to repair a previously
    # oversized queue. The caller can prune it explicitly and retry.
    if len(items) > MAX_QUEUE_SIZE:
        return {"ok": False, "retryable": True, "reason": "queue_oversized"}
    evicted_id = None
    if len(items) >= MAX_QUEUE_SIZE:
        if not allow_eviction:
            return {"ok": False, "retryable": True, "reason": "queue_full"}
        eligible = [it for it in items if not _protected_item(it)]
        if not eligible:
            return {"ok": False, "retryable": True, "reason": "queue_full"}
        def _ts_key(it):
            ts = it.get("timestamp")
            parsed = _parse_iso_ts(ts) if isinstance(ts, str) else None
            return parsed if parsed is not None else 0.0
        victim = min(eligible, key=_ts_key)
        evicted_id = victim.get("id")
        if not isinstance(evicted_id, str) or not evicted_id:
            return {"ok": False, "retryable": True, "reason": "eviction_identity_unavailable"}
        items.remove(victim)
    items.append(item)
    if not _atomic_write(queue_path_for(namespace, queue_dir), items):
        return {"ok": False, "retryable": True, "reason": "write_failed"}
    result = {"ok": True, "id": item.get("id")}
    if evicted_id is not None:
        result["evicted_id"] = evicted_id
    return result


def admit_queue(namespace: str, item: dict, queue_dir: Optional[Path] = None,
                *, allow_eviction: bool = True) -> dict:
    """Return admission and eviction identities under the shared lock."""
    with queue_lock(namespace, queue_dir) as acquired:
        if not acquired:
            return {"ok": False, "retryable": True, "reason": "lock_held"}
        return _append_queue_locked(namespace, item, queue_dir, allow_eviction=allow_eviction)


def append_queue(namespace: str, item: dict, queue_dir: Optional[Path] = None,
                 *, allow_eviction: bool = True) -> bool:
    """Append under the shared lock, preserving the historical boolean API."""
    return bool(admit_queue(namespace, item, queue_dir, allow_eviction=allow_eviction)["ok"])


def _clear_queue_locked(
    namespace: str,
    ids: Optional[list] = None,
    drop_stale: bool = False,
    queue_dir: Optional[Path] = None,
    deleted_corrupt: Optional[list] = None,
) -> int:
    """Remove items from a namespace's queue. Returns the number removed.
    - ids set  -> remove items whose `id` is in ids.
    - drop_stale True -> also remove stale items with confidence < 0.6
      (low-confidence manual candidates past their decay window).
    - ids None and not drop_stale -> clear the whole queue: removes the file,
      corrupt or not, and the corrupt copies set aside earlier. Their names are
      appended to `deleted_corrupt` as each one goes, so after an OSError it
      says what is already gone; the queue itself goes last.
    Writes are atomic. An unsuccessful read or write raises OSError."""
    if ids is None and not drop_stale:
        # Count what is being removed for a symmetric API (whole-queue clear
        # returns the number of items cleared, like the id/stale path).
        path = queue_path_for(namespace, queue_dir)
        corrupt = False
        try:
            before = [it for it in _read_list(path) if isinstance(it, dict)]
        except (ValueError, RecursionError):
            before, corrupt = [], True
        except OSError as exc:
            raise QueueReadError(str(exc)) from exc
        reviewed = _record_handled(namespace, before, queue_dir)
        try:
            # An explicit clear really deletes the text, earlier copies
            # included; listed here because _record_handled can set one aside.
            doomed = (_corrupt_copies(path)
                      + _corrupt_copies(_handled_path_for(namespace, queue_dir)))
            for target in doomed + [path]:
                target.unlink(missing_ok=True)
                if deleted_corrupt is not None and (corrupt or target != path):
                    deleted_corrupt.append(target.name)
        except OSError:
            _undo_handled(namespace, reviewed, queue_dir)
            raise
        return len(before)

    items = load_queue_for_write(namespace, queue_dir)
    id_set = set(ids or [])
    kept = []
    removed = []
    for it in items:
        drop_by_id = id_set and it.get("id") in id_set
        drop_by_stale = (
            drop_stale
            and it.get("stale")
            and (it.get("confidence") if isinstance(it.get("confidence"), (int, float)) else 0) < 0.6
        )
        if drop_by_id or drop_by_stale:
            removed.append(it)
        else:
            kept.append(it)
    if removed:
        # Record first: a failure here leaves the items queued.
        reviewed = _record_handled(namespace, removed, queue_dir)
        if not _atomic_write(queue_path_for(namespace, queue_dir), kept):
            _undo_handled(namespace, reviewed, queue_dir)
            raise OSError("queue update failed; no items removed")
    return len(removed)


def clear_queue(namespace: str, ids: Optional[list] = None, drop_stale: bool = False,
                queue_dir: Optional[Path] = None,
                deleted_corrupt: Optional[list] = None) -> int:
    """Remove queue items while holding the same lock used by admissions."""
    with queue_lock(namespace, queue_dir) as acquired:
        if not acquired:
            raise TimeoutError("queue lock held; retry clearing the queue")
        return _clear_queue_locked(namespace, ids, drop_stale, queue_dir,
                                   deleted_corrupt)


# ---------------------------------------------------------------------------
# Item construction
# ---------------------------------------------------------------------------
def make_item(
    *,
    message: str,
    type_: str,
    patterns: str,
    confidence: float,
    sentiment: str,
    decay_days: int,
    session: str,
    namespace: str,
    host: str,
    capture_mode: Optional[str] = None,
) -> dict:
    """Build a queue item for a captured correction.

    Shape (superset of store.py cmd_corrections' item, so the closeout rubric is
    identical): {schema_version, id, message, type, patterns, confidence,
    sentiment, decay_days, timestamp(ISO-8601 UTC), session, namespace, host,
    source:"live-capture"}.

    Secret handling: `secret_warning` is derived from the ORIGINAL message. In
    `auto` mode the stored `message` is the redacted form (and secret_warning is
    still True, so a reader knows the original contained a secret — matching
    cmd_corrections). In `manual`/`reviewed` mode the ORIGINAL message is kept so
    a reviewer can read it, with secret_warning=True.
    """
    mode = capture_mode if capture_mode else normalize_capture_mode()
    redacted, redactions = redact_secret_like_text(message)
    item = {
        "schema_version": SCHEMA_VERSION,
        "id": uuid.uuid4().hex,
        "message": redacted if (redactions and mode == "auto") else message,
        "type": type_,
        "patterns": patterns,
        "confidence": confidence,
        "sentiment": sentiment,
        "decay_days": decay_days,
        "timestamp": now_iso(),
        "session": session,
        "namespace": namespace,
        "host": host,
        "source": "live-capture",
    }
    if redactions:
        item["secret_warning"] = True
        if mode == "auto":
            item["_message_secret_checked"] = True
    return item


def queue_lock(namespace: str, queue_dir: Optional[Path] = None):
    """Acquire the shared queue lock or yield False for a retryable refusal."""
    import contextlib
    import host
    path = queue_path_for(namespace, queue_dir)
    lock = path.with_suffix(path.suffix + ".lock")

    @contextlib.contextmanager
    def _cm():
        # Disable age-only reclaim: a live writer can hold the lock longer
        # than 30 seconds. Reclaim only a provably dead, exact token.
        token = host.acquire_lock(lock, float("inf"))
        if token is None:
            holder = host.read_lock_holder_pid(lock)
            if not holder or not holder[0]:
                import sys
                print(f"zmem: queue lock {lock.with_name(_shown_name(lock))} has no verifiable owner; stop all writers before removing it, then retry", file=sys.stderr)
            if holder and holder[0] and host.process_alive(holder[1]) is False:
                if host.break_phantom_lock(lock, holder[0], 30):
                    token = host.acquire_lock(lock, float("inf"))
        acquired = bool(token and token != host._NO_LOCK_TOKEN)
        try:
            yield acquired
        finally:
            if acquired:
                host.release_lock(lock, token)
    return _cm()
