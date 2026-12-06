"""Shared timestamps for fixtures that must remain live in expiry tests."""

from datetime import datetime, timedelta, timezone


def future_timestamp(*, days=30, relative_to=None, fractional_seconds=None):
    """Return a UTC timestamp safely after wall time or a pinned test instant."""
    if relative_to is None:
        base = datetime.now(timezone.utc)
    elif isinstance(relative_to, str):
        base = datetime.fromisoformat(relative_to.replace("Z", "+00:00"))
    else:
        base = relative_to

    value = (base + timedelta(days=days)).replace(microsecond=0)
    result = value.strftime("%Y-%m-%dT%H:%M:%S")
    if fractional_seconds is not None:
        result += f".{fractional_seconds}"
    return result + "Z"
