"""Portable nonblocking byte locks for persistent sidecar files.

Keep the lock file in place. The kernel releases the lock when its owner
closes the descriptor or exits. Only lock contention returns False.
"""

from __future__ import annotations

import errno
import os

if os.name == "nt":  # pragma: no branch - platform selection
    import msvcrt
else:  # pragma: no cover - exercised on POSIX hosts
    import fcntl

__all__ = [
    "LockError",
    "try_lock_nb",
    "unlock",
]


class LockError(RuntimeError):
    """A FATAL failure of the byte-lock discipline itself (content-free:
    never paths, never note content).  Lock CONTENTION is not an error —
    ``try_lock_nb`` reports it as ``False`` for the retry loops."""


# The errno values that mean CONTENTION per platform branch: the lock is
# held by another writer and a bounded retry is the correct response.
# Windows ``msvcrt.locking`` reports a held-lock violation as EACCES.
# Nonblocking ``flock`` reports EWOULDBLOCK (often an alias for EAGAIN).
# Retain EDEADLK from the Windows locking error set for compatibility.
# EINTR is retryable the same way (the attempt was interrupted before it
# could say anything about the lock).
_CONTENTION_ERRNOS = frozenset((
    errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK,
    errno.EINTR,
))


def try_lock_nb(fd: int) -> bool:
    """Attempt one non-blocking exclusive byte lock.  Never deletes or
    overwrites anything; returns False when another writer holds it.
    A FATAL OSError (a descriptor that cannot be locked at all) raises
    :class:`LockError` instead of masquerading as contention."""
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - POSIX hosts
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in _CONTENTION_ERRNOS:
            return False
        raise LockError(
            "knowledge sidecar byte lock failed (%s)"
            % exc.__class__.__name__) from exc


def unlock(fd: int) -> None:
    """Release the byte lock (best-effort; the kernel also releases it
    when the holder exits)."""
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover - POSIX hosts
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
