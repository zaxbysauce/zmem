"""Small, lock-protected state machine for the closeout request hooks.

The request and Stop hooks intentionally share this module: the sidecars live
beside the canonical store, not beside whichever plugin-data variable happened
to be visible to a particular hook invocation.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Iterator

from host import resolve_store_path
from knowledge.locking import LockError, try_lock_nb, unlock


_LOCK_ATTEMPTS = 20
_LOCK_DELAY_SECONDS = 0.05
_FS_ATTEMPTS = 7
_FS_DELAY_SECONDS = 0.04
_LOCK_BUCKETS = 16
_VALID_DISPOSITIONS = {"not_requested"}
_SIDECAR_READ_LIMIT = 16 * 1024
_MAX_BLOCK_COUNTER = 6  # one past the Stop hook's five-block budget
_NONCE_RE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


@dataclass(frozen=True)
class RequestState:
    """The active request as observed from its marker file."""

    nonce: str
    blocks: int
    # Opaque markers are deliberately treated as armed and are normalized only
    # after their stable file identity is rechecked under the bucket lock.
    # ``legacy`` is the older text-only marker shape and is normalized before
    # release.
    editable: bool = True
    legacy: bool = False


def _stem(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


def ops_paths(session_id: str) -> dict[str, Path]:
    """Return the closeout sidecars under the canonical store's ``ops`` dir."""

    ops = resolve_store_path().parent / "ops"
    stem = _stem(session_id)
    return {
        "ops": ops,
        "requested": ops / f"{stem}.closeout-requested",
        "disposition": ops / f"{stem}.closeout-request-disposition.json",
        # Keep a bounded, persistent lock footprint.  A per-session lock file
        # leaks forever and unlinking a lock file is unsafe: waiters can retain
        # descriptors to the old inode while a new waiter locks a new one.
        "lock": _lock_path(ops, stem),
        "wrote": ops / f"{stem}.wrote",
    }


def _lock_path(ops: Path, stem: str) -> Path:
    return ops / f".closeout-request-lock-{int(stem[:2], 16) % _LOCK_BUCKETS}"


@contextmanager
def _locked(paths: dict[str, Path], attempts: int = _LOCK_ATTEMPTS) -> Iterator[None]:
    """Use the existing kernel byte-lock discipline with a finite retry budget."""

    paths["ops"].mkdir(parents=True, exist_ok=True)
    fd = os.open(str(paths["lock"]), os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        for attempt in range(attempts):
            if try_lock_nb(fd):
                acquired = True
                break
            if attempt + 1 < attempts:
                time.sleep(_LOCK_DELAY_SECONDS)
        if not acquired:
            raise TimeoutError("closeout request sidecar remained locked")
        yield
    finally:
        if acquired:
            unlock(fd)
        os.close(fd)


def _sharing_violation(exc: OSError) -> bool:
    return getattr(exc, "winerror", None) in {5, 32, 33} or exc.errno in {
        getattr(os, "EACCES", 13),
        getattr(os, "EBUSY", 16),
    }


def _retry_fs(operation):
    """Retry a finite number of Windows sharing violations, then surface it."""

    for attempt in range(_FS_ATTEMPTS):
        try:
            return operation()
        except OSError as exc:
            if not _sharing_violation(exc) or attempt + 1 == _FS_ATTEMPTS:
                raise
            time.sleep(_FS_DELAY_SECONDS * (attempt + 1))


def _unlink(path: Path, *, missing_ok: bool = False) -> None:
    def remove() -> None:
        try:
            path.unlink()
        except FileNotFoundError:
            if not missing_ok:
                raise
    _retry_fs(remove)


def _atomic_write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        _retry_fs(lambda: os.replace(temporary, path))
    finally:
        try:
            _unlink(Path(temporary), missing_ok=True)
        except FileNotFoundError:
            pass


def _encoded_request(nonce: str, blocks: int) -> str:
    # This stays text-shaped for hook and fixture compatibility.  Appending a
    # later ``blocks:`` line is understood as the current counter, rather than
    # invalidating an arm nonce written by an earlier implementation.
    return f"armed\nnonce:{nonce}\nblocks:{blocks}\n"


def _read_text_cap(path: Path) -> str | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = handle.read(_SIDECAR_READ_LIMIT + 1)
    except FileNotFoundError:
        return None
    return value if len(value) <= _SIDECAR_READ_LIMIT else None


def _read_request_path(path: Path) -> RequestState | None:
    try:
        with path.open("rb") as handle:
            body = handle.read(_SIDECAR_READ_LIMIT + 1)
            stat = os.fstat(handle.fileno())
    except FileNotFoundError:
        return None

    # Old writers store no nonce. Bind the observed bytes to the identity of
    # the opened file so a stale Stop cannot clear an identical later re-arm.
    identity = f"{stat.st_dev:x}:{stat.st_ino:x}:{stat.st_size:x}:{stat.st_mtime_ns:x}:{stat.st_ctime_ns:x}"
    fingerprint = hashlib.sha256(identity.encode("ascii") + b"\0" + body).hexdigest()
    opaque = RequestState(nonce="opaque-" + fingerprint, blocks=0, editable=False)
    if len(body) > _SIDECAR_READ_LIMIT:
        return opaque
    try:
        lines = body.decode("utf-8").splitlines()
    except UnicodeError:
        return opaque
    if lines[:1] != ["armed"]:
        return opaque
    blocks = 0
    nonce = None
    for line in lines[1:]:
        if line.startswith("blocks:"):
            value = line.partition(":")[2].strip()
            if len(value) > 12:
                return opaque
            try:
                blocks = min(_MAX_BLOCK_COUNTER, max(0, int(value)))
            except ValueError:
                return opaque
        elif line.startswith("nonce:"):
            candidate = line.partition(":")[2]
            if _NONCE_RE.fullmatch(candidate):
                nonce = candidate
            else:
                return opaque
    if nonce:
        return RequestState(nonce=nonce, blocks=blocks)
    return RequestState(
        nonce="legacy-" + fingerprint,
        blocks=blocks,
        legacy=True,
    )


def read_request(session_id: str) -> RequestState | None:
    paths = ops_paths(session_id)
    state = _read_request_path(paths["requested"])
    if state is not None and _is_released(state, _disposition_for(paths)):
        # Release persists before unlink so a concurrent Stop hook does not
        # revive, delete, or increment the released arm.
        return None
    return state


def _is_released(state: RequestState, terminal_nonce: str | None) -> bool:
    # A raw legacy marker can be recreated with identical bytes. Only a
    # persistent request identity can establish that this exact arm ended.
    return not state.legacy and state.nonce == terminal_nonce


def _is_explicit_request(prompt: str) -> bool:
    text = prompt.strip()
    if not text or text.startswith(("`", '"', "'", ">")):
        return False
    # A leading code fence or quoted example is documentation, not an action.
    if text.startswith("~~~") or text.startswith("```"):
        return False
    first = text.splitlines()[0].strip().lower()
    normalized = re.sub(r"\s+", " ", first.replace("\u2019", "'"))
    polite = re.match(
        r"^(?:could|would|can) you (?:please )?(?:run|perform|do) (?:a |the )?(?:session )?closeout(?: (?:for )?(?:this )?session)?\s*\??$",
        normalized,
    )
    if polite:
        return True
    if "?" in first:
        return False
    if re.match(r"^(?:do not|don't|dont|never)\b", normalized):
        # This is an explicit closeout instruction, despite the leading
        # negative: it means the session may not end without a closeout.
        return bool(
            re.match(
                r"^(?:do not|don't|dont|never)\s+(?:end|finish|wrap up)\b.*\bwithout\b.*\bcloseout\b",
                normalized,
            )
        )
    # A small set of conversational lead-ins is intentional: users normally
    # ask for this after a successful exchange, not in command syntax.  Keep
    # this anchored so quoted tickets and arbitrary pasted prose do not arm.
    normalized = re.sub(
        r"^(?:great work|thanks|thank you)[.!]\s+(?:also\s+)?",
        "",
        normalized,
    )
    aliases = (
        r"(?:let'?s\s+)?(?:run|perform|do|start)\s+(?:the\s+)?(?:session\s+)?closeout"
        r"(?:\s+(?:for\s+)?(?:this\s+)?session)?(?:\s+now)?",
        r"closeout(?:\s+now|\s+(?:this|the)\s+session(?:\s+now)?(?:\s+before\s+(?:stopping|you\s+stop|ending))?)?",
        r"wrap(?:\s+|-)?up(?:\s+(?:this|the)?\s*session(?:\s+with)?(?:\s+closeout)?)?",
        r"(?:end\s+of|end|finish)\s+(?:this|the)?\s*session(?:\s+with)?(?:\s+closeout)?",
        r"capture\s+(?:what\s+we\s+learned|the\s+session\s+lessons)",
    )
    return any(re.match(r"^(?:please\s+)?" + alias + r"(?:[.!,:;]|$)", normalized) for alias in aliases)


def arm_request(session_id: str, prompt: str) -> bool:
    """Apply a user prompt to request state; return whether an arm remains."""

    paths = ops_paths(session_id)
    explicit = _is_explicit_request(prompt)
    if not explicit:
        # The overwhelmingly common prompt has no arm. Do not create an ops
        # directory or persistent per-session lock just to prove that fact.
        observed = _read_request_path(paths["requested"])
        if observed is None:
            return False
        # Do not let an ordinary prompt erase a marker we could not parse.
        if observed.editable:
            clear_if_matches(session_id, observed.nonce)
        return False
    with _locked(paths):
        current = _read_request_path(paths["requested"])
        released_nonce = _disposition_for(paths)
        if current is not None and _is_released(current, released_nonce):
            current = None
        # Do not reset a live counter or nonce for repeated requests.
        if current is not None:
            return True
        if not paths["wrote"].is_file():
            return False
        _atomic_write(paths["requested"], _encoded_request(secrets.token_hex(16), 0))
        # A new nonce is now durable, so retiring an old terminal record cannot
        # create a window in which the old marker looks live again.
        if released_nonce is not None:
            _unlink(paths["disposition"], missing_ok=True)
        return True


def clear_if_matches(session_id: str, nonce: str) -> bool:
    """Clear only the exact arm observed by a gate invocation."""

    paths = ops_paths(session_id)
    with _locked(paths):
        current = _read_request_path(paths["requested"])
        if current is None or current.nonce != nonce:
            return False
        if _is_released(current, _disposition_for(paths)):
            return False
        _unlink(paths["requested"], missing_ok=True)
        return True


def increment_blocks(session_id: str, nonce: str) -> int | None:
    """Atomically increment the observed arm, or return ``None`` if it changed."""

    paths = ops_paths(session_id)
    with _locked(paths):
        current = _read_request_path(paths["requested"])
        if current is None or current.nonce != nonce:
            return None
        if _is_released(current, _disposition_for(paths)):
            return None
        blocks = min(_MAX_BLOCK_COUNTER, current.blocks + 1)
        # Do not make a synthetic legacy content hash a persistent identity:
        # a later re-created legacy marker could otherwise match a terminal
        # disposition from an earlier release.
        # An opaque marker is stable by file identity under this lock.  Replace
        # it with a canonical fresh arm on its first failed acknowledgement so
        # it remains conservative without trapping every future Stop forever.
        next_nonce = secrets.token_hex(16) if current.legacy or not current.editable else current.nonce
        _atomic_write(paths["requested"], _encoded_request(next_nonce, blocks))
        return blocks


def release(session_id: str) -> bool:
    """Record an operator release of the current request arm.

    An invocation-scoped ``ZMEM_SESSION`` must agree with ``session_id``.  The
    terminal disposition is nonce-bound and survives marker deletion, so the
    CLI can report a meaningful no-op/release outcome without treating it as
    acknowledgement state.
    """

    invocation_session = os.environ.get("ZMEM_SESSION")
    if invocation_session and invocation_session != session_id:
        return False
    paths = ops_paths(session_id)
    with _locked(paths):
        current = _read_request_path(paths["requested"])
        if current is None:
            return False
        if current.legacy:
            # Persist a fresh identity *before* publishing a terminal sidecar.
            # A crash here leaves a live arm, which is safe; a re-created raw
            # legacy marker can never be confused with this fresh release.
            _atomic_write(
                paths["requested"],
                _encoded_request(secrets.token_hex(16), current.blocks),
            )
            current = _read_request_path(paths["requested"])
            if current is None or current.legacy or not current.editable:
                raise OSError("could not normalize legacy closeout request")
        if _is_released(current, _disposition_for(paths)):
            return False
        _atomic_write(
            paths["disposition"],
            json.dumps(
                {"version": 1, "nonce": current.nonce, "disposition": "not_requested"},
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
        )
        _unlink(paths["requested"], missing_ok=True)
        return True


def disposition(session_id: str) -> str | None:
    """Return a validated terminal disposition without conflating it with ack."""

    paths = ops_paths(session_id)
    return _disposition_value(paths)


def _disposition_for(paths: dict[str, Path]) -> str | None:
    """Return the nonce of a well-formed terminal sidecar, if any."""

    terminal = _read_disposition(paths)
    return terminal[0] if terminal else None


def _disposition_value(paths: dict[str, Path]) -> str | None:
    terminal = _read_disposition(paths)
    return terminal[1] if terminal else None


def _read_disposition(paths: dict[str, Path]) -> tuple[str, str] | None:
    try:
        raw = _read_text_cap(paths["disposition"])
        if raw is None:
            return None
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get("disposition")
    nonce = parsed.get("nonce")
    if isinstance(value, str) and value in _VALID_DISPOSITIONS and isinstance(nonce, str) and nonce:
        return nonce, value
    return None


def sweep_terminal_disposition(ops: Path, disposition_path: Path,
                               cutoff: float, dry_run: bool) -> int:
    """Age-sweep one terminal record without reviving an interrupted release.

    Session-start uses one nonblocking lock attempt.  A dry run never creates
    a lock file and therefore returns only a read-only estimate.
    """

    suffix = ".closeout-request-disposition.json"
    stem = disposition_path.name.removesuffix(suffix)
    if not re.fullmatch(r"[0-9a-f]{32}", stem):
        return 0
    try:
        if disposition_path.stat().st_mtime >= cutoff:
            return 0
    except OSError:
        return 0
    marker = ops / f"{stem}.closeout-requested"

    def planned_count() -> int:
        state = _read_request_path(marker)
        terminal_nonce = _disposition_for({"disposition": disposition_path})
        return 2 if state is not None and _is_released(state, terminal_nonce) else 1

    if dry_run:
        try:
            return planned_count()
        except OSError:
            return 0
    paths = {"ops": ops, "lock": _lock_path(ops, stem)}
    removed = 0
    try:
        with _locked(paths, attempts=1):
            try:
                if disposition_path.stat().st_mtime >= cutoff:
                    return 0
            except OSError:
                return 0
            state = _read_request_path(marker)
            terminal_nonce = _disposition_for({"disposition": disposition_path})
            if state is not None and _is_released(state, terminal_nonce):
                # A persisted disposition wins an interrupted release; delete
                # its marker first, never the disposition first.
                _unlink(marker)
                removed = 1
            _unlink(disposition_path)
            return removed + 1
    except (OSError, LockError):
        # Preserve an actually completed marker deletion if the second finite
        # retry budget failed on a sharing violation.
        return removed
