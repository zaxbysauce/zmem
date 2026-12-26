"""Issue #717: a correction queue that cannot be read is never overwritten."""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import atexit
import builtins
import json
import os
import shutil
import subprocess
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


def _scratch():
    scratch = Path(tempfile.mkdtemp(prefix="zmem-a12-queue-"))
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    return scratch


def _queue_with(count):
    directory = _scratch()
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


def test_clear_all_deletes_corrupt_bytes():
    directory, path = _queue_with(0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"first bad")
    assert cq.append_queue(NS, _item(1), queue_dir=directory)  # sets it aside
    path.write_bytes(b"second bad")
    # Another namespace whose file name starts like a kept copy of this one.
    other = path.with_name(path.name + ".corrupt-other.json")
    other.write_text("[]", encoding="utf-8")
    deleted = []
    assert cq.clear_queue(NS, queue_dir=directory, deleted_corrupt=deleted) == 0
    assert len(deleted) == 2, deleted
    assert sorted(p.name for p in path.parent.iterdir()
                  if not p.name.endswith(".lock")) == [other.name]


def test_deeply_nested_queue_does_not_block_appends():
    directory, path = _queue_with(0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"[" * 200000)
    assert cq.admit_queue(NS, _item(1), queue_dir=directory)["ok"]
    assert len(list(path.parent.glob(path.name + ".corrupt-*"))) == 1


def _child(code, data):
    """Run `code` against the default queue dir under `data`."""
    env = dict(os.environ)
    env.pop("ZMEM_CAPTURE", None)
    env.update(ZMEM_DATA=str(data), ZMEM_STORE=str(data / "store.sqlite"),
               ZMEM_MODELS_DIR=str(data / "no-models"),
               ZMEM_MODEL_AUTODOWNLOAD="0", PYTHONPATH=str(SCRIPTS))
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code], capture_output=True,
        text=True, encoding="utf-8", env=env, timeout=60, check=False)


def _queue_clear(data, *args):
    env = dict(os.environ, ZMEM_DATA=str(data),
               ZMEM_STORE=str(data / "store.sqlite"))
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"),
         "queue-clear", "--namespace", NS] + list(args),
        capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=60, check=False)


def test_cli_clear_all_says_what_it_deleted():
    data = _scratch()
    path = cq.queue_path_for(NS, data / "queue")
    path.parent.mkdir()
    path.write_bytes(b"not json")
    result = _queue_clear(data, "--all")
    assert result.returncode == 0, result.stdout
    assert "deleted 1 corrupt queue file" in result.stdout, result.stdout
    assert not path.exists()


def test_cli_read_failure_is_named_and_not_a_clear():
    data = _scratch()
    path = cq.queue_path_for(NS, data / "queue")
    path.mkdir(parents=True)  # a directory: open() fails with OSError
    for args in (["--all"], ["--id", "x"]):
        result = _queue_clear(data, *args)
        assert result.returncode == 2, result.stdout
        assert "read failed" in result.stdout, result.stdout
        assert "cleared" not in result.stdout, result.stdout
    assert path.is_dir()


def test_cli_unexpected_failure_is_not_exit_zero():
    data = _scratch()
    result = _child(
        "import correction_queue as cq, sys\n"
        "def boom(*a, **k): raise RuntimeError('x')\n"
        "cq.clear_queue = boom\n"
        "from storelib.mine import cmd_queue_clear\n"
        "sys.exit(cmd_queue_clear(namespace='project:x', ids=None, "
        "clear_all=True, drop_stale=False))\n", data)
    assert "failed" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 2, result.returncode


def _queue_list(data, as_json):
    result = _child(
        "import sys\n"
        "from storelib.mine import cmd_queue_list\n"
        "sys.exit(cmd_queue_list(namespace=%r, as_json=%r))\n"
        % (NS, as_json), data)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_cli_list_names_kept_copies():
    data = _scratch()
    path = cq.queue_path_for(NS, data / "queue")
    path.parent.mkdir()
    path.write_bytes(b"not json secret-content")
    for as_json in (False, True):  # still in place: cannot be read
        out = _queue_list(data, as_json)
        assert path.name in out and "no correction" not in out, out
        assert "secret-content" not in out, out
    assert json.loads(out)["unreadable"] == path.name, out
    assert cq.append_queue(NS, _item(1), queue_dir=path.parent)  # set aside
    [kept] = path.parent.glob("*.corrupt-*")
    assert cq.clear_queue(NS, ids=[cq.load_queue(NS, path.parent)[0]["id"]],
                          queue_dir=path.parent) == 1
    text = _queue_list(data, False)
    assert "1 damaged" in text and kept.name in text, text
    assert "offered again" not in text, text
    listed = json.loads(_queue_list(data, True))
    assert listed["kept_copies"] == {"count": 1, "files": [kept.name]}, listed
    assert "secret-content" not in text, text


def test_retain_leaves_an_unreadable_queue_alone():
    data = _scratch()
    path = cq.queue_path_for(NS, data / "queue")
    path.mkdir(parents=True)
    result = _child(
        "from storelib.retain import write_candidates\n"
        "item = {'id': 'a', 'namespace': %r, 'retain_hash': 'h'}\n"
        "print(write_candidates([item], namespace=%r))\n" % (NS, NS), data)
    assert result.stdout.strip() == "(0, 0, False, 0)", (
        result.stdout + result.stderr)
    assert path.is_dir() and list(path.iterdir()) == []


def test_first_item():
    directory = _scratch() / "new"
    assert cq.append_queue(NS, _item(1), queue_dir=directory)
    assert len(cq.load_queue(NS, directory)) == 1


def test_failed_clear_forgets_nothing():
    """The items stay queued, so the reviewed record must not change."""
    for clear_all in (False, True):
        with tempfile.TemporaryDirectory(
                prefix="zmem-a12-queue-", ignore_cleanup_errors=True) as tmp:
            directory = Path(tmp)
            path = cq.queue_path_for(NS, directory)
            assert cq.append_queue(
                NS, dict(_item(1), id="pending", retain_hash="h"),
                queue_dir=directory)
            reviewed = ["id-%d" % n for n in range(cq.HANDLED_IDS_MAX)]
            handled = cq._handled_path_for(NS, directory)
            handled.write_text(json.dumps(reviewed), encoding="utf-8")
            real_write, real_unlink = cq._atomic_write, Path.unlink

            def write(target, items):
                return target != path and real_write(target, items)

            def unlink(self, *args, **kwargs):
                if self == path:
                    raise PermissionError("injected sharing violation")
                return real_unlink(self, *args, **kwargs)

            with mock.patch.object(cq, "_atomic_write", write), \
                    mock.patch.object(Path, "unlink", unlink):
                try:
                    cq.clear_queue(NS, ids=None if clear_all else ["pending"],
                                   queue_dir=directory)
                except OSError:
                    pass
                else:
                    raise AssertionError("clear succeeded")
            assert [i["id"] for i in cq.load_queue(NS, directory)] == [
                "pending"]
            assert json.loads(handled.read_text(encoding="utf-8")) == (
                reviewed), ("failed clear changed the record", clear_all)


def test_clear_that_cannot_list_copies_forgets_nothing():
    directory = _scratch()
    path = cq.queue_path_for(NS, directory)
    assert cq.append_queue(
        NS, dict(_item(1), id="pending", retain_hash="h"), queue_dir=directory)
    handled = cq._handled_path_for(NS, directory)
    handled.write_text('["earlier"]', encoding="utf-8")
    before = path.read_bytes()

    def fail(target):
        raise PermissionError("injected directory read failure")

    with mock.patch.object(cq, "_corrupt_copies", fail):
        try:
            cq.clear_queue(NS, queue_dir=directory)
        except OSError:
            pass
        else:
            raise AssertionError("clear succeeded")
    assert path.read_bytes() == before
    assert json.loads(handled.read_text(encoding="utf-8")) == ["earlier"], (
        "unlisted copies changed the record")


def test_cli_partial_clear_names_what_is_gone():
    with tempfile.TemporaryDirectory(
            prefix="zmem-a12-queue-", ignore_cleanup_errors=True) as tmp:
        data = Path(tmp)
        path = cq.queue_path_for(NS, data / "queue")
        path.parent.mkdir()
        path.write_bytes(b"not json")
        assert cq.append_queue(NS, _item(1), queue_dir=path.parent)
        [kept] = path.parent.glob("*.corrupt-*")
        before = path.read_bytes()
        result = _child(
            "import pathlib, sys\n"
            "real = pathlib.Path.unlink\n"
            "def unlink(self, *a, **k):\n"
            "    if self.name == %r: raise PermissionError('injected')\n"
            "    return real(self, *a, **k)\n"
            "pathlib.Path.unlink = unlink\n"
            "from storelib.mine import cmd_queue_clear\n"
            "sys.exit(cmd_queue_clear(namespace=%r, ids=None, "
            "clear_all=True, drop_stale=False))\n" % (path.name, NS), data)
        assert result.returncode == 2, result.stdout + result.stderr
        assert not kept.exists() and path.read_bytes() == before
        assert "no items were removed" in result.stdout, result.stdout
        assert kept.name in result.stdout, (
            "partial clear is not reported", result.stdout)


def test_cli_list_says_reviewed_candidates_can_return():
    data = _scratch()
    handled = cq._handled_path_for(NS, data / "queue")
    handled.parent.mkdir()
    handled.write_bytes(b"not json")
    assert cq.load_handled_ids(NS, handled.parent) == set()  # set aside
    [kept] = handled.parent.glob("*.corrupt-*")
    text = _queue_list(data, False)
    assert kept.name in text, text
    assert "already reviewed can be offered again" in text, (
        "queue-list hides that reviewed candidates return", text)


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
