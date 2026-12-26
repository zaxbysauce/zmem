"""Issue #734: every refusal of a rekey sidecar lock closes its descriptor."""
import os
import sys
from pathlib import Path

import pytest

import _store_guard  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from storelib import rekey  # noqa: E402

rekey._ensure_knowledge_package()
from knowledge import locking  # noqa: E402


def _record(monkeypatch):
    opened, closed = [], []
    real_open, real_close = os.open, os.close

    def open_(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        opened.append(fd)
        return fd

    def close_(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(rekey.os, "open", open_)
    monkeypatch.setattr(rekey.os, "close", close_)
    return opened, closed


def _assert_refused_and_closed(tmp_path, monkeypatch, try_lock, match):
    path = tmp_path / "journal.json.lock"
    monkeypatch.setattr(locking, "try_lock_nb", try_lock)
    opened, closed = _record(monkeypatch)
    with pytest.raises(rekey.RekeyKnowledgeBusy, match=match):
        rekey._open_sidecar_lock(path, 0.0)
    assert len(opened) == 1 and closed == opened, (opened, closed)
    assert path.exists(), "the persistent lock file is never removed"


def test_fatal_lock_error_closes_the_descriptor(tmp_path, monkeypatch):
    def fatal(fd):
        raise locking.LockError("unlockable descriptor")

    _assert_refused_and_closed(tmp_path, monkeypatch, fatal, "fatal error")


def test_busy_lock_closes_the_descriptor_once(tmp_path, monkeypatch):
    _assert_refused_and_closed(tmp_path, monkeypatch, lambda fd: False, "busy")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
