"""Issue #634: an opt-in resident reader for the hub's get_memory.

The hub tests call the real tool over a scratch store and record each child
process: a cold read starts ``store.py``, a warm one uses the one worker
``resident_reader.py``. The first read is cold and starts the worker for the
reads after it. Expected answers come from the CLI or from SQL of this
test, not from the worker. Faults that a real worker does not show on request
come from a small worker script with the same protocol.

Run: python tests/test_product_resident.py
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent)]
import test_product_startup as startup  # noqa: E402  (pins a scratch store)
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

OWN, FOREIGN, WAIT_S = startup.OWN, startup.FOREIGN, startup.WAIT_S
LOST = {"error": "the resident reader stopped during the read; "
                 "the read was not repeated"}


class _Children(startup._Children):
    """The store processes in ``started``, the resident ones in ``workers``."""

    def __init__(self):
        super().__init__()
        self.workers = []

    def popen(self):
        workers = self.workers

        class RecordedWorker(super().popen()):
            def __init__(self, argv, *args, **kwargs):
                super().__init__(argv, *args, **kwargs)
                if Path(str(argv[1])).name == "resident_reader.py":
                    workers.append(self)

        return RecordedWorker

    @property
    def counts(self):
        return len(self.workers), len(self.started)


@contextlib.contextmanager
def _hub(opt_in="1", **limits):
    with startup._hub() as hub:
        os.environ["ZMEM_MCP_RESIDENT_READER"] = opt_in
        with mock.patch.dict(getattr(hub.module, "_RESIDENT_LIMITS", {}), limits):
            try:
                yield hub
            finally:
                _stop(hub)


def _stop(hub):
    """End the worker and forget an earlier failure, as a hub restart does."""
    reader = getattr(hub.module, "_resident_reader", None)
    if reader is not None:
        reader.close()
        hub.module._resident_reader = None


def _until(condition, what):
    end = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < end, f"timed out: {what}"
        time.sleep(0.02)


def _settle(hub):
    """Wait until the worker that a read started is ready, or gone."""
    reader = hub.module._resident_reader
    _until(lambda: reader._ready or reader._child is None, "the start of a worker")
    with reader._lock:  # the release of a worker that failed is complete
        pass


def _first(hub, mid):
    """The children after one read, when the worker is ready."""
    children = _Children()
    hub.get("operator", mid, children)
    _settle(hub)
    return children


def _ended(process):
    """The worker is reaped and the hub closed both pipes."""
    return (process.returncode is not None
            and process.stdin.closed and process.stdout.closed)


def _sql(statement, *values):
    with contextlib.closing(sqlite3.connect(
            os.environ["ZMEM_STORE"], timeout=30)) as conn, conn:
        return conn.execute(statement, values).fetchall()


def _contents():
    """A digest of each plain table: sqlite-vec may be absent here."""
    digest = hashlib.sha256()
    for name, sql in _sql("SELECT name, sql FROM sqlite_master "
                          "WHERE type='table' ORDER BY name"):
        digest.update(repr((name, sql)).encode("utf-8"))
        if not (sql or "").upper().startswith("CREATE VIRTUAL"):
            digest.update(repr(_sql(f'SELECT * FROM "{name}"')).encode("utf-8"))
    return digest.hexdigest()


def _beside_store():
    folder = Path(os.environ["ZMEM_STORE"]).parent
    return {path.name for path in folder.iterdir()} | {
        path.name for path in folder.glob(".zmem-open-connections/*")}


def test_reuse():
    """AC1: one worker serves the reads; each answer is that of a cold read."""
    with _hub() as hub:
        mid = startup._add("Relay h\u00f6st \u6f22\u5b57 \U0001f527 feeds pump one", OWN)
        shown = {row: startup._shown(row) for row in (mid, _expired(), _card())}
        expected = shown[mid]
        children = _Children()
        assert hub.get("reader", mid, children)[0] == expected
        _settle(hub)
        for caller in ("reader", "operator", "reader"):
            for row in shown:
                assert hub.get(caller, row, children)[0] == shown[row], (caller, row)
        assert children.counts == (1, 1), (
            f"(workers, store children) = {children.counts} for ten reads")

        before, beside = _contents(), _beside_store()
        for _ in range(5):
            assert hub.get("reader", mid, children)[0] == expected
        # First the files: the connections of _contents would tidy them.
        assert _beside_store() == beside, "a warm read left a file"
        assert _contents() == before, "a warm read changed the store"

        _check_each_change_is_seen(hub, mid, children)
        assert children.counts == (1, 1), children.counts
        _check_store_files(hub, mid, children)
        assert len(children.workers) == 1, "a store command ended the worker"
        _stop(hub)
        _check_alternating(hub)


def _expired():
    """A state row after its expiry: get still shows it."""
    return json.loads(startup._cli(
        "add", "--namespace", OWN, "--type", "state", "--signal", "test",
        "--content", "Pump nine uses relay nine", "--expiry-class", "setting",
        "--inject-until", "2020-01-01T00:00:00Z", "--no-dedup", "--json").stdout)["id"]


def _card():
    """A card with a credential-shaped name, which each read must mask."""
    card = startup._add("Relay card", OWN)
    _sql("UPDATE memory SET type='entity_card', source_ref='card:gone', content=? "
         "WHERE id=?", "Entity: password:12345\nKind: other\n", card)
    assert "password:12345" not in json.dumps(startup._shown(card))
    return card


def _check_each_change_is_seen(hub, mid, children):
    """No answer comes from the state of an earlier request."""
    absent = {"error": f"[zmem] no memory with id {mid}"}

    def read(caller="reader"):
        return hub.get(caller, mid, children)[0]

    _sql("UPDATE memory SET namespace=? WHERE id=?", FOREIGN, mid)
    assert read() == startup._denied(FOREIGN)
    assert read("operator")["namespace"] == FOREIGN
    _sql("UPDATE memory SET namespace=? WHERE id=?", OWN, mid)
    assert read()["namespace"] == OWN
    # The caller loses the scope between two reads, and gets it back.
    hub.reload_map({"reader": [FOREIGN], "operator": None})
    assert read() == startup._denied(OWN)
    hub.reload_map(hub.SCOPES)
    startup._cli("supersede", "--id", mid, "--reason", "rebuilt")
    retired = startup._shown(mid)
    assert retired["superseded_at"] and read() == retired
    # Another process keeps the store open, with its commit in the -wal file.
    with contextlib.closing(sqlite3.connect(os.environ["ZMEM_STORE"])) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("UPDATE memory SET tags='in the log' WHERE id=?", (mid,))
        assert read() == retired, "a row that is not committed"
        conn.commit()
        assert read()["tags"] == "in the log"
    row = _sql("SELECT * FROM memory WHERE id=?", mid)[0]
    _sql("DELETE FROM memory WHERE id=?", mid)
    assert read() == absent and read("operator") == absent
    _sql(f"INSERT INTO memory VALUES ({','.join('?' * len(row))})", *row)
    startup._shown(mid)  # an ordinary open clears the mark of the insert
    assert read()["tags"] == "in the log"


def _check_store_files(hub, mid, children):
    """An idle worker blocks no maintenance and reads the file that is there."""
    folder = Path(os.environ["ZMEM_STORE"]).parent
    startup._cli("backup", "--out-dir", str(folder / "saved"))
    saved = next((folder / "saved").glob("store-*.sqlite"))
    before = startup._shown(mid)
    _sql("UPDATE memory SET tags='after the backup' WHERE id=?", mid)
    assert hub.get("reader", mid, children)[0]["tags"] == "after the backup"
    startup._cli("restore", "--from", str(saved), "--force",
                 "--out-dir", str(folder / "saved"))
    # A restored file can need one ordinary open; the read after it is warm.
    assert hub.get("reader", mid, children)[0] == before
    cold = len(children.started)
    assert hub.get("reader", mid, children)[0] == before
    assert len(children.started) == cold, "the restored store is never read warm"
    extra = startup._add("Relay to purge", OWN)
    shown = startup._shown(extra)
    assert hub.get("reader", extra, children)[0] == shown
    startup._cli("purge", "--id", extra)
    assert hub.get("reader", extra, children)[0] == {
        "error": f"[zmem] no memory with id {extra}"}


def _check_alternating(hub):
    """1000 calls with another caller, project, revision and model each time."""
    mids = [startup._add(f"Pump {number} has relay {number}", OWN)
            for number in range(4)]
    shown = {mid: startup._shown(mid) for mid in mids}
    counters = "retrieval_count, surfaced_count, last_retrieved, last_surfaced"
    counted = _sql(f"SELECT id, {counters} FROM memory ORDER BY id")
    children = _Children()
    writer = sqlite3.connect(os.environ["ZMEM_STORE"], isolation_level=None)
    with contextlib.closing(writer):
        writer.execute("PRAGMA synchronous=OFF")
        denied = _alternate(hub, children, writer, mids, shown)
    assert 0 < denied < 1000
    assert children.counts == (4, 4), children.counts
    assert all(_ended(worker) for worker in children.workers[:3])
    assert _sql(f"SELECT id, {counters} FROM memory ORDER BY id") == counted


def _alternate(hub, children, writer, mids, shown):
    denied = 0
    for call in range(1000):
        if call % 250 == 0:  # the settings of the hub name another model
            os.environ["ZMEM_EMBED_PROFILE"] = ("minilm", "fake")[call // 250 % 2]
        mid, namespace = mids[call % 4], (OWN, FOREIGN)[call // 4 % 2]
        size, model = ((1536, "minilm-onnx"), (64, "fake"))[call // 3 % 2]
        writer.execute(
            "UPDATE memory SET namespace=?, tags=?, embedding=zeroblob(?), "
            "embedding_model=? WHERE id=?",
            (namespace, f"revision-{call}", size, model, mid))
        caller = ("reader", "operator")[call // 2 % 2]
        result = hub.get(caller, mid, children)[0]
        if call % 250 == 0:
            _settle(hub)
        if caller == "reader" and namespace == FOREIGN:
            denied += 1
            assert result == startup._denied(FOREIGN), (call, result)
            continue
        revision = writer.execute(
            "SELECT state_rev FROM memory WHERE id=?", (mid,)).fetchone()[0]
        assert result == {
            **shown[mid], "namespace": namespace, "tags": f"revision-{call}",
            "embedding": f"<{size}-byte blob>", "embedding_model": model,
            "state_rev": revision}, (call, result)
    return denied


def test_retire():
    """AC2: each limit ends the worker, and nothing of it stays."""
    with _hub() as hub:
        mid = startup._add("Relay two feeds pump two", OWN)
        expected = startup._shown(mid)

        def read(children):
            assert hub.get("reader", mid, children)[0] == expected
            _settle(hub)

        limits = getattr(hub.module, "_RESIDENT_LIMITS", {})
        with mock.patch.dict(limits, requests=3):
            children = _Children()
            for _ in range(7):
                read(children)
            assert children.counts == (3, 1), children.counts
            assert [_ended(worker) for worker in children.workers] == [
                True, True, False]
            assert [worker.returncode for worker in children.workers[:2]] == [0, 0]
        _stop(hub)
        assert _ended(children.workers[2]), "the hub stopped, its worker did not"

        # The other time limit is far away, so the wait proves this one.
        for limit in ({"idle_s": 1.0, "lifetime_s": 900.0},
                      {"idle_s": 900.0, "lifetime_s": 2.0}):
            with mock.patch.dict(limits, limit):
                children = _Children()
                assert hub.get("reader", mid, children)[0] == expected
                _until(lambda: _ended(children.workers[0]), limit)
                assert children.workers[0].returncode == 0, limit
                assert hub.get("reader", mid, children)[0] == expected
                assert children.counts == (2, 2), (limit, children.counts)
            _stop(hub)

        # The memory in use is over the limit: one answer, then the end.
        with mock.patch.dict(limits, memory_mib=1):
            children = _first(hub, mid)
            read(children)
            assert children.counts == (2, 1), children.counts
            assert _ended(children.workers[0])
        _stop(hub)

        # A worker that was killed while it was idle.
        children = _first(hub, mid)
        children.workers[0].kill()
        _until(lambda: _ended(children.workers[0]), "a killed worker")
        read(children)
        assert children.counts == (2, 2), children.counts
        _stop(hub)

        _check_idle_worker(hub, mid)
        _check_upgrade(hub, mid, expected)
        _check_replaced_file(hub)
        _check_switched_link(hub)
        _check_kept_lease(hub, mid, expected)
        _check_cancel(hub)
        _check_hub_death(mid)


def _check_idle_worker(hub, mid):
    """Between two reads the worker has no store file and no socket open."""
    children = _first(hub, mid)
    hub.get("reader", mid, children)
    assert children.counts == (1, 1), children.counts
    leases = Path(os.environ["ZMEM_STORE"]).parent / ".zmem-open-connections"
    assert not list(leases.iterdir())
    opened = Path(f"/proc/{children.workers[0].pid}/fd")
    if opened.is_dir():
        targets = [os.readlink(entry) for entry in opened.iterdir()]
        assert targets and not [target for target in targets
                                if "sqlite" in target or "socket:" in target], targets
    _stop(hub)


@contextlib.contextmanager
def _copied_program(hub):
    copy = Path(tempfile.mkdtemp(prefix="program-", dir=hub.folder)) / "scripts"
    shutil.copytree(startup.SCRIPTS, copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    with mock.patch.object(hub.module, "_resolve_store_py",
                           lambda: copy / "store.py"):
        yield copy
        _stop(hub)


def _check_upgrade(hub, mid, expected):
    """A changed program file ends the worker; that read uses the new code."""
    with _copied_program(hub) as copy:
        children = _first(hub, mid)
        os.utime(copy / "storelib" / "recall.py", ns=(10**18, 10**18))
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (2, 2), children.counts
        assert _ended(children.workers[0])
        _settle(hub)
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (2, 2), children.counts


def _check_replaced_file(hub):
    """Another file with the same size and time is a changed program."""
    spec = importlib.util.spec_from_file_location(
        "resident_reader_under_test", startup.SCRIPTS / "resident_reader.py")
    worker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    folder = Path(tempfile.mkdtemp(prefix="replaced-", dir=hub.folder))
    (folder / "storelib").mkdir()
    for name, text in (("program.py", "old"), ("other", "new")):
        (folder / name).write_text(text, encoding="utf-8")
        os.utime(folder / name, ns=(10**18, 10**18))
    with mock.patch.object(worker, "SCRIPTS", folder):
        before = worker._program_files()
        assert before and worker._program_files() == before
        os.replace(folder / "other", folder / "program.py")
        assert worker._program_files() != before, "the replacement is not seen"


def _check_switched_link(hub):
    """ZMEM_HOME goes through a link, and an upgrade switches the link."""
    if os.name == "nt":  # a symbolic link needs a privilege there
        return
    link = Path(tempfile.mkdtemp(prefix="link-", dir=hub.folder)) / "current"
    answer = "say(n=n, started=True)\nsay(n=n, record={**row, 'content': %r}, last=False)"
    with _worker(hub, answer % "old") as old, _worker(hub, answer % "new") as new, \
            mock.patch.object(hub.module, "_resolve_store_py",
                              lambda: link / "store.py"):
        link.symlink_to(old, target_is_directory=True)
        children = _first(hub, "x")
        assert hub.get("operator", "x", children)[0]["content"] == "old"
        link.unlink()
        link.symlink_to(new, target_is_directory=True)
        assert hub.get("operator", "x", children)[0].get("content") != "old", (
            "the worker of the old checkout answered")
        assert _ended(children.workers[0])
        _settle(hub)
        assert hub.get("operator", "x", children)[0]["content"] == "new"


def _check_kept_lease(hub, mid, expected):
    """A worker that cannot delete its open lease ends, so purge can go on."""
    extra = startup._add("Relay to purge beside a lease", OWN)
    with _copied_program(hub) as copy:
        with (copy / "storelib" / "schema.py").open("a", encoding="utf-8") as source:
            source.write("\n\ndef _release_writer_lease(lease):\n    pass\n")
        children = _first(hub, mid)
        assert hub.get("reader", mid, children)[0] == expected
        assert _ended(children.workers[0]), "the worker lives beside its lease"
        startup._cli("purge", "--id", extra)
        assert not _sql("SELECT 1 FROM memory WHERE id=?", extra)


_WORKER = """
import json, os, pathlib, sys, time
here = pathlib.Path(__file__).resolve().parent

def say(**reply):
    sys.stdout.write(json.dumps(reply) + chr(10))
    sys.stdout.flush()

def until(name):
    end = time.monotonic() + 60
    while time.monotonic() < end and not (here / name).exists():
        time.sleep(0.02)

row = {"id": "x", "namespace": "project:startup-own", "content": "from the worker"}
"""


@contextlib.contextmanager
def _worker(hub, body, ready="say(ready=1)", reply='{"id": "x", "namespace": null}',
            **canned):
    """The hub over a canned store.py and a worker that runs ``body``."""
    with hub.canned_store(reply, **canned) as folder:
        (folder / "resident_reader.py").write_text(
            _WORKER + ready + "\nfor line in sys.stdin:\n"
            "    n = json.loads(line)['n']\n    "
            + body.replace("\n", "\n    ") + "\n", encoding="utf-8")
        try:
            yield folder
        finally:
            _stop(hub)


def _check_cancel(hub):
    """A cancel ends the worker only when the worker does that read."""
    async def cancel(task):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            raise AssertionError(f"a cancelled read returned {await task}")

    async def until(condition):
        end = time.monotonic() + WAIT_S
        while not condition():
            assert time.monotonic() < end, "timed out"
            await asyncio.sleep(0.01)

    async def steps(folder):
        children = _Children()
        permits = hub.module._get_read_semaphore()
        idle = permits._value

        def call(mid, counted=children):
            return asyncio.ensure_future(hub.call("operator", mid, counted))

        (folder / "go").touch()
        (folder / "go-first").touch()
        await call("first")
        _settle(hub)
        (folder / "go").unlink()
        (folder / "started").unlink(missing_ok=True)

        # The worker is busy, so the read beside it is cold. Its cancel does
        # not touch the worker.
        busy = call("busy")
        await until((folder / "asked-busy").exists)
        beside = call("beside", _Children())
        await until((folder / "started").exists)
        await cancel(beside)
        (folder / "go-busy").touch()
        assert (await busy)["content"] == "busy"
        assert not _ended(children.workers[0]), "the cancel of another read"
        (folder / "go").touch()
        await until(lambda: permits._value == idle)

        # A cancel before the read got a thread: the read never runs.
        gate = threading.Event()
        with ThreadPoolExecutor(1) as executor, \
                mock.patch.object(hub.module, "_store_executor", executor):
            executor.submit(gate.wait, WAIT_S)
            # Not before the submit: wait_for of Python 3.11 drops a cancel that
            # comes just after the call got its permit.
            with mock.patch.object(executor, "submit", wraps=executor.submit) as submit:
                queued = call("queued")
                await until(lambda: submit.called)
                await cancel(queued)
            gate.set()
            await until(lambda: permits._value == idle)
        assert not (folder / "asked-queued").exists()
        assert not _ended(children.workers[0]), "the cancel of a queued read"

        # The worker does the cancelled read: its answer reaches no other call.
        lost = call("lost")
        await until((folder / "asked-lost").exists)
        await cancel(lost)
        assert permits._value == idle - 1
        (folder / "go-lost").touch()
        await until(lambda: permits._value == idle)
        assert _ended(children.workers[0])
        _settle(hub)
        (folder / "go-last").touch()
        assert (await call("last"))["content"] == "last"

    hub.module._read_semaphore = None
    with _worker(hub, "asked = json.loads(line)['id']\n"
                      "say(n=n, started=True)\n"
                      "(here / ('asked-' + asked)).touch()\n"
                      "until('go-' + asked)\n"
                      "say(n=n, record={**row, 'content': asked}, last=False)",
                 hold=True) as folder:
        asyncio.run(steps(folder))
    hub.module._read_semaphore = None


_DYING_HUB = """
import json, os, sys, threading, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fake_mcp_hub
modules = fake_mcp_hub._sdk_modules(None)
sys.modules.update(modules)
sys.path.insert(0, str(fake_mcp_hub.SERVER_DIR))
import mcp_server

def read():
    return mcp_server._run_resident_get(
        ["get", "--id", sys.argv[3]], None, threading.Event())["ok"]

first, end = read(), time.monotonic() + 60
reader = mcp_server._resident_reader
while not reader._ready and time.monotonic() < end:
    time.sleep(0.02)
print(json.dumps([first and reader._ready and read(), reader._child.pid]), flush=True)
sys.stdin.read()
"""


def _check_hub_death(mid):
    """A hub that is killed leaves no worker."""
    hub = subprocess.Popen(
        [sys.executable, "-X", "utf8", "-c", _DYING_HUB,
         str(startup.ROOT / "tests" / "support"), str(startup.ROOT / "tests"), mid],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        ok, pid = json.loads(hub.stdout.readline())
        assert ok and _running(pid)
    finally:
        hub.kill()
        hub.communicate(timeout=WAIT_S)
    _until(lambda: not _running(pid), "the worker of a killed hub")


def _running(pid):
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except OSError:
            return False
        return stat.rsplit(")", 1)[1].split()[0] not in "ZX"
    sys.path.insert(0, str(startup.SCRIPTS))
    try:
        from host import process_alive
    finally:
        sys.path.remove(str(startup.SCRIPTS))
    return process_alive(pid) is not False


def test_fallback():
    """AC3: only a read that did not start goes to one cold store process."""
    with _hub(opt_in="") as hub:  # the default
        mid = startup._add("Relay three feeds pump three", OWN)
        expected, children = startup._shown(mid), _Children()
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (0, 1), children.counts

    with _hub() as hub:
        _check_not_started(hub)
        _check_started(hub)
        _check_deadline(hub)
        _check_no_thread(hub)
        _check_store_needs_ordinary_open(hub)
        _check_same_errors(hub)
        _check_other_tools(hub)


_COLD = {"id": "x", "namespace": None}  # the reply of the canned store.py
_ANSWER = "say(n=n, started=True)\nsay(n=n, record=row, last=False)"


def _ask(hub, children, mid="x", **arguments):
    return hub.get("operator", mid, children, **arguments)[0]


def _check_not_started(hub):
    # An older checkout has no worker script.
    with hub.canned_store('{"id": "x", "namespace": null}'):
        children = _Children()
        assert _ask(hub, children) == _COLD and children.counts == (0, 1)
    _stop(hub)

    for name, ready in (("another protocol", "say(ready=2)"),
                        ("no start", "sys.exit(3)"),
                        ("noise", "print('hello')")):
        with _worker(hub, _ANSWER, ready):
            children = _first(hub, "x")
            assert _ended(children.workers[0]), name
            # The next read does not start another worker that fails.
            assert _ask(hub, children) == _COLD, name
            assert children.counts == (1, 2), (name, children.counts)

    for name, body in (
            ("it ends at the request", "sys.exit(3)"),
            ("the reply is for another request", "say(n=n + 1, started=True)")):
        with _worker(hub, body):
            children = _first(hub, "x")
            for cold in (2, 3):
                assert _ask(hub, children) == _COLD, name
                assert children.counts == (1, cold), (name, children.counts)
                assert _ended(children.workers[0]), name

    with _worker(hub, "say(n=n, declined='busy', last=False)"):
        children = _first(hub, "x")
        assert _ask(hub, children) == _COLD and _ask(hub, children) == _COLD
        assert children.counts == (1, 3), children.counts

    # An id that the command line can read in another way.
    with _worker(hub, _ANSWER):
        for mid in ("--version", "-x", "a b", "a\nb", "\u00e9", "x" * 200):
            children = _Children()
            _ask(hub, children, mid)
            assert children.counts == (0, 1), (mid, children.counts)


def _check_started(hub):
    """A read that started is an error, not a second read."""
    secret = "text of a row"
    for name, body in (
            ("it ends", "say(n=n, started=True)\nsys.exit(3)"),
            ("it reports a failure", "say(n=n, started=True)\n"
             f"say(n=n, failed='DatabaseError', detail={secret!r}, last=True)"),
            ("half a reply", "say(n=n, started=True)\n"
             f"sys.stdout.write({secret!r})\nsys.exit(0)"),
            ("it hangs", "say(n=n, started=True)\nuntil('never')")):
        with _worker(hub, body):
            children = _first(hub, "x")
            # Only the worker that hangs needs this limit; it is ready already.
            with mock.patch.object(hub.module, "_STORE_TIMEOUT_S", 2):
                result = hub.get("reader", "x", children)[0]
            assert result == LOST, (name, result)
            assert children.counts == (1, 1), (name, children.counts)
            assert _ended(children.workers[0]), name
            # After a failure the next read is a cold one.
            assert _ask(hub, children) == _COLD, name
            assert children.counts == (1, 2), (name, children.counts)


def _check_deadline(hub):
    """The deadline of a caller holds. It can end a worker that hangs, and only
    three such ends in a row pause the workers."""
    with _worker(hub, _ANSWER, "until('start')\nsay(ready=1)") as folder:
        children = _Children()
        assert _ask(hub, children, deadline_ms=10000) == _COLD
        assert not _ended(children.workers[0]), "a deadline ended the start"
        assert _ask(hub, children, deadline_ms=10000) == _COLD
        assert children.counts == (1, 2), children.counts
        (folder / "start").touch()
        _settle(hub)
        assert _ask(hub, children)["content"] == "from the worker"
        assert children.counts == (1, 2), children.counts

    # A tiny deadline does not reach a worker that needs more time than that.
    with _worker(hub, "time.sleep(2.5)\n" + _ANSWER):
        children = _first(hub, "x")
        _ask(hub, children, deadline_ms=210)  # too short for a sure cold answer
        assert not _ended(children.workers[0]), "a tiny deadline ended the worker"
        with mock.patch.object(hub.module, "_RESIDENT_FLOOR_S", 10.0, create=True):
            assert _ask(hub, children, deadline_ms=4000) == _COLD
        assert _ask(hub, children)["content"] == "from the worker"
        assert len(children.workers) == 1 and not _ended(children.workers[0])

    # It hangs before the read: half of the time is for the cold read.
    with _worker(hub, "if (here / 'hang').exists():\n    until('never')\n"
                 + _ANSWER) as folder:
        children = _first(hub, "x")
        (folder / "hang").touch()
        assert _ask(hub, children, deadline_ms=5000) == _COLD
        assert _ended(children.workers[0])
        assert len(children.workers) == 2, "a deadline paused the workers"
        (folder / "hang").unlink()
        _settle(hub)
        assert _ask(hub, children)["content"] == "from the worker"
        (folder / "hang").touch()  # that answer starts the count again
        for workers in (3, 4, 4):
            assert _ask(hub, children, deadline_ms=5000) == _COLD
            _settle(hub)
            assert len(children.workers) == workers, (
                f"{len(children.workers)} workers, not {workers}")
        assert all(_ended(worker) for worker in children.workers)

    # A read that started has all of the time.
    with _worker(hub, "say(n=n, started=True)\ntime.sleep(3.5)\n"
                      "say(n=n, record=row, last=False)"):
        children = _first(hub, "x")
        result = _ask(hub, children, deadline_ms=6900)
        assert result.get("content") == "from the worker", result
        # The timer of the start can fire too late to be cancelled.
        with mock.patch.object(threading.Timer, "cancel", lambda timer: None), \
                mock.patch.object(hub.module, "_RESIDENT_REPLY_S", 2.0):
            result = _ask(hub, children)
        assert result.get("content") == "from the worker", result

    with _worker(hub, "say(n=n, started=True)\n"
                      "if (here / 'hang').exists():\n    until('never')\n"
                      "say(n=n, record=row, last=False)") as folder:
        children = _first(hub, "x")
        (folder / "hang").touch()
        cold = len(children.started)
        late = _ask(hub, children, deadline_ms=6000)
        assert late["error"] == "deadline_exceeded", late
        assert len(children.started) == cold, "a started read was repeated"
        assert len(children.workers) == 2, "a deadline paused the workers"

    # The deadline is over the fixed cap, but not after the try: it still holds.
    with _worker(hub, "until('never')", hold=True) as folder:
        (folder / "go").touch()
        children = _first(hub, "x")
        (folder / "go").unlink()
        with mock.patch.object(hub.module, "_STORE_TIMEOUT_S", 8), \
                mock.patch.object(hub.module, "_RESIDENT_REPLY_S", 1.5):
            late = _ask(hub, children, deadline_ms=9000)
        assert late["error"] == "deadline_exceeded", late
        assert children.counts == (1, 2), children.counts


def _check_no_thread(hub):
    """A hub that can start no thread for the worker still reads."""
    start = threading.Thread.start

    def refuse(thread):
        target = getattr(thread, "_target", None)
        if (isinstance(thread, threading.Timer)
                or "_ResidentReader" in getattr(target, "__qualname__", "")):
            raise RuntimeError("can't start new thread")
        start(thread)

    with _worker(hub, _ANSWER):
        children = _Children()
        with mock.patch.object(threading.Thread, "start", refuse):
            assert _ask(hub, children) == _COLD
        assert _ended(children.workers[0])
        _stop(hub)
        children = _first(hub, "x")
        with mock.patch.object(threading.Thread, "start", refuse):
            assert _ask(hub, children) == _COLD
        assert children.counts == (1, 2), children.counts
        assert _ended(children.workers[0])


def _check_store_needs_ordinary_open(hub):
    """A row or a store that the cold path repairs first goes there."""
    mid = startup._add("Relay four feeds pump four", OWN)
    children = _first(hub, mid)

    def warm():
        before = children.counts
        assert hub.get("operator", mid, children)[0] == startup._shown(mid)
        assert children.counts == before, "not a warm read"

    def cold(why):
        before = children.counts
        result = hub.get("operator", mid, children)[0]
        assert children.counts == (before[0], before[1] + 1), why
        assert result == startup._shown(mid), why
        return result

    fresh = startup._add("Relay eight feeds pump eight", OWN)
    hub.get("operator", fresh, children)
    assert children.counts == (1, 1), "a row that add wrote is read warm at once"
    _sql("UPDATE memory SET content_norm='stale' WHERE id=?", mid)
    assert cold("a stale content_norm")["content_norm"] != "stale"
    warm()
    _sql("UPDATE memory SET namespace='userglobal' WHERE id=?", mid)
    assert cold("a misspelled namespace")["namespace"] == "user:global"
    warm()
    _sql("UPDATE meta SET value=CAST(value AS INTEGER) - 1 WHERE key='schema_version'")
    cold("an older schema")
    warm()
    _sql("DROP TRIGGER memory_au")
    cold("a trigger is missing")
    warm()
    if os.name != "nt":  # a symbolic link needs a privilege there
        store = Path(os.environ["ZMEM_STORE"])
        store.rename(store.with_name("target.sqlite"))
        store.symlink_to(store.with_name("target.sqlite"))
        cold("the store file is a link")
        store.unlink()
        store.with_name("target.sqlite").rename(store)
        warm()
    os.environ["ZMEM_NS_MIGRATION_MAP"] = json.dumps({OWN: str(hub.folder / "none")})
    _sql("UPDATE memory SET namespace=? WHERE id=?", OWN, mid)
    before = children.counts
    for _ in range(2):  # another environment, and then the declined namespace
        assert hub.get("operator", mid, children)[0]["namespace"] == OWN
        _settle(hub)
    assert children.counts == (before[0] + 1, before[1] + 2), children.counts
    del os.environ["ZMEM_NS_MIGRATION_MAP"]
    _stop(hub)

    synced = {key: value for key, value in os.environ.items()
              if key.upper() != "ONEDRIVE"}
    with mock.patch.dict(os.environ, {**synced, "OneDrive": str(hub.folder)}, clear=True):
        children = _first(hub, mid)
        result = hub.get("operator", mid, children)[0]
        assert "refusing" in result["error"], result
        assert children.counts == (1, 2), children.counts
    _stop(hub)


def _check_same_errors(hub):
    """The refusals have the words of the cold path."""
    foreign = startup._add(startup.FOREIGN_TEXT, FOREIGN)
    startup._shown(foreign)
    missing, children = str(uuid.uuid4()), _first(hub, foreign)
    for caller, mid in (("reader", foreign), ("reader", missing),
                        ("operator", missing), ("unknown", foreign)):
        warm = hub.get(caller, mid, children)[0]
        with mock.patch.dict(os.environ, ZMEM_MCP_RESIDENT_READER=""):
            assert hub.get(caller, mid)[0] == warm, (caller, mid)
        assert "error" in warm and startup.FOREIGN_TEXT not in json.dumps(warm)
    assert children.counts == (1, 1), children.counts
    _stop(hub)


def _check_other_tools(hub):
    """No other tool asks the worker, also not for its own checks of a row."""
    # Why recall is not eligible: it counts each row that it returns.
    mid = startup._add("Relay five feeds the credit pump", OWN)
    _sql("UPDATE memory SET confidence=0.9 WHERE id=?", mid)  # over the recall floor
    uses = "SELECT retrieval_count + surfaced_count FROM memory WHERE id=?"
    before = _sql(uses, mid)[0][0]
    found = asyncio.run(hub.call(
        "operator", None, _Children(), tool="recall", query="credit pump", namespace=OWN))
    assert mid in json.dumps(found), found
    assert _sql(uses, mid)[0][0] > before, "recall gave no credit"
    values = {
        "id": "x", "query": "relay", "namespace": OWN, "content": "new text",
        "type": "fact", "reason": "old", "session_id": "s", "note": "a note",
        "moment": "pre_llm", "reservation": str(uuid.uuid4()), "target": "notes",
        "key": "run/a", "ops": [], "limit": 1}
    row = json.dumps({"id": "x", "namespace": OWN, "tags": "", "type": "fact"})
    with _worker(hub, _ANSWER, reply=row):
        assert _ask(hub, _first(hub, "x"))["content"] == "from the worker"
        _stop(hub)
        started = 0
        for name, function in hub.server.tools.items():
            if name == "get_memory":
                continue
            children = _Children()
            with contextlib.suppress(Exception):  # the canned row fits few tools
                asyncio.run(hub.call("operator", None, children, tool=name, **{
                    key: value for key, value in values.items()
                    if key in inspect.signature(function).parameters}))
            assert not children.workers, f"{name} used the resident reader"
            started += bool(children.started)
        assert started >= 10, f"only {started} tools reached the store"


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
