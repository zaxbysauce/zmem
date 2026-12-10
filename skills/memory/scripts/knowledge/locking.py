"""Compatibility imports for the knowledge sidecar lock API."""

from sidecar_lock import LockError, try_lock_nb, unlock

__all__ = ["LockError", "try_lock_nb", "unlock"]
