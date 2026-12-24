"""Issue #717: a correction queue that cannot be read is never overwritten."""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import builtins
import sys
import tempfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "memory" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import correction_queue as cq  # noqa: E402

NS = "project:a12-queue"


def _item(n):
    return cq.make_item(
        message="queued correction %d" % n, type_="auto", patterns="p",
        confidence=0.7, sentiment="correction", decay_days=90,
        session="s", namespace=NS, host="claude")


def _queue_with(count):
    directory = Path(tempfile.mkdtemp(prefix="zmem-a12-queue-"))
    for n in range(count):
        assert cq.append_queue(NS, _item(n), queue_dir=directory)
    return directory, cq.queue_path_for(NS, directory)


def _fail_one_read(path):
    """Patch correction_queue's open so the first read of `path` fails."""
    failed = []

    def flaky(file, mode="r", *args, **kwargs):
        if not failed and mode == "r" and Path(file) == path:
            failed.append(True)
            raise PermissionError("injected sharing violation")
        return builtins.open(file, mode, *args, **kwargs)

    return mock.patch.object(cq, "open", flaky, create=True)


def test_transient_read_error_keeps_queue():
    directory, path = _queue_with(5)
    before = path.read_bytes()
    with _fail_one_read(path):
        result = cq.admit_queue(NS, _item(99), queue_dir=directory)
    assert result == {"ok": False, "retryable": True,
                      "reason": "queue_unreadable"}, result
    assert path.read_bytes() == before
    assert cq.admit_queue(NS, _item(99), queue_dir=directory)["ok"]
    assert len(cq.load_queue(NS, directory)) == 6


def test_read_error_refuses_every_clear():
    for kwargs in ({}, {"ids": ["nope"]}, {"drop_stale": True}):
        directory, path = _queue_with(2)
        before = path.read_bytes()
        with _fail_one_read(path):
            try:
                cq.clear_queue(NS, queue_dir=directory, **kwargs)
            except OSError:
                pass
            else:
                raise AssertionError("clear succeeded: %r" % (kwargs,))
        assert path.read_bytes() == before


def test_corrupt_queue_is_kept_aside():
    for bad in (b"{ torn [ write", b'{"count": 1}', b"\xff\xfe\x00"):
        directory, path = _queue_with(0)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bad)
        assert cq.append_queue(NS, _item(1), queue_dir=directory)
        kept = list(path.parent.glob(path.name + ".corrupt-*"))
        assert [p.read_bytes() for p in kept] == [bad], kept
        assert len(cq.load_queue(NS, directory)) == 1


def test_clear_all_keeps_corrupt_bytes():
    directory, path = _queue_with(1)
    path.write_bytes(b"not json")
    assert cq.clear_queue(NS, queue_dir=directory) == 0
    kept = list(path.parent.glob(path.name + ".corrupt-*"))
    assert [p.read_bytes() for p in kept] == [b"not json"]


def test_first_item():
    directory = Path(tempfile.mkdtemp(prefix="zmem-a12-queue-")) / "new"
    assert cq.append_queue(NS, _item(1), queue_dir=directory)
    assert len(cq.load_queue(NS, directory)) == 1


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
