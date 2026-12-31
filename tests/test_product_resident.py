"""Issue #634: an opt-in resident reader for the hub's get_memory.

The hub tests call the real tool over a scratch store and record each child
process: a cold read starts ``store.py``, a warm one uses the one worker
``resident_reader.py``. Expected answers come from the CLI or from SQL of this
test, not from the worker. Faults that a real worker does not show on request
come from a small worker script with the same protocol.

Run: python tests/test_product_resident.py
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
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
        expected = startup._shown(mid)
        children = _Children()
        for caller in ("reader", "operator", "reader"):
            assert hub.get(caller, mid, children)[0] == expected, caller
        assert children.counts == (1, 0), (
            f"(workers, store children) = {children.counts} for three reads")

        before, beside = _contents(), _beside_store()
        for _ in range(5):
            assert hub.get("reader", mid, children)[0] == expected
        # First the files: the connections of _contents would tidy them.
        assert _beside_store() == beside, "a warm read left a file"
        assert _contents() == before, "a warm read changed the store"

        _check_each_change_is_seen(hub, mid, children)
        assert children.counts == (1, 0), children.counts
        _check_store_files(hub, mid, children)
        assert len(children.workers) == 1, "a store command ended the worker"
        _stop(hub)
        _check_alternating(hub)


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
    assert children.counts == (4, 0), children.counts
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

        limits = getattr(hub.module, "_RESIDENT_LIMITS", {})
        with mock.patch.dict(limits, requests=3):
            children = _Children()
            for _ in range(7):
                read(children)
            assert children.counts == (3, 0), children.counts
            assert [_ended(worker) for worker in children.workers] == [
                True, True, False]
            assert [worker.returncode for worker in children.workers[:2]] == [0, 0]
        _stop(hub)
        assert _ended(children.workers[2]), "the hub stopped, its worker did not"

        for limit in ({"idle_s": 1.0}, {"lifetime_s": 2.0}):
            with mock.patch.dict(limits, limit):
                children = _Children()
                read(children)
                _until(lambda: _ended(children.workers[0]), limit)
                assert children.workers[0].returncode == 0, limit
                read(children)
                assert children.counts == (2, 0), (limit, children.counts)
            _stop(hub)

        # The memory in use is over the limit: one answer, then the end.
        with mock.patch.dict(limits, memory_mib=1):
            children = _Children()
            read(children)
            read(children)
            assert children.counts == (2, 0), children.counts
            assert all(_ended(worker) for worker in children.workers)
        _stop(hub)

        # A worker that was killed while it was idle.
        children = _Children()
        read(children)
        children.workers[0].kill()
        _until(lambda: _ended(children.workers[0]), "a killed worker")
        read(children)
        _stop(hub)

        _check_idle_worker(hub, mid)
        _check_upgrade(hub, mid, expected)
        _check_cancel(hub)
        _check_hub_death(mid)


def _check_idle_worker(hub, mid):
    """Between two reads the worker has no store file and no socket open."""
    children = _Children()
    hub.get("reader", mid, children)
    leases = Path(os.environ["ZMEM_STORE"]).parent / ".zmem-open-connections"
    assert not list(leases.iterdir())
    opened = Path(f"/proc/{children.workers[0].pid}/fd")
    if opened.is_dir():
        targets = [os.readlink(entry) for entry in opened.iterdir()]
        assert targets and not [target for target in targets
                                if "sqlite" in target or "socket:" in target], targets
    _stop(hub)


def _check_upgrade(hub, mid, expected):
    """A changed program file ends the worker; that read uses the new code."""
    copy = Path(tempfile.mkdtemp(prefix="upgrade-", dir=hub.folder)) / "scripts"
    shutil.copytree(startup.SCRIPTS, copy,
                    ignore=shutil.ignore_patterns("__pycache__"))
    with mock.patch.object(hub.module, "_resolve_store_py",
                           lambda: copy / "store.py"):
        children = _Children()
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (1, 0), children.counts
        os.utime(copy / "storelib" / "recall.py", ns=(10**18, 10**18))
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (1, 1), children.counts
        assert _ended(children.workers[0])
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (2, 1), children.counts
    _stop(hub)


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
    """A cancelled read ends the worker; its answer reaches no other call."""
    async def cancel_then_call_again(folder):
        children = _Children()
        permits = hub.module._get_read_semaphore()
        idle = permits._value

        async def until(condition):
            end = time.monotonic() + WAIT_S
            while not condition():
                assert time.monotonic() < end, "timed out"
                await asyncio.sleep(0.01)

        task = asyncio.ensure_future(hub.call("reader", "first", children))
        await until((folder / "asked").exists)
        # The worker is busy, so another read is a cold one.
        beside = _Children()
        assert (await hub.call("operator", "other", beside))["namespace"] is None
        assert beside.counts == (0, 1), beside.counts
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            raise AssertionError(f"a cancelled read returned {await task}")
        assert permits._value == idle - 1
        (folder / "go").touch()
        await until(lambda: permits._value == idle)
        assert _ended(children.workers[0])
        result = await hub.call("operator", "second", children)
        assert result["content"] == "second", result
        assert len(children.workers) == 2 and not _ended(children.workers[1])

    hub.module._read_semaphore = None
    with _worker(hub, "asked = json.loads(line)['id']\n"
                      "say(n=n, started=True)\n"
                      "(here / 'asked').touch()\n"
                      "until('go')\n"
                      "say(n=n, record={**row, 'content': asked}, last=False)") as folder:
        asyncio.run(cancel_then_call_again(folder))
    hub.module._read_semaphore = None


_DYING_HUB = """
import json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fake_mcp_hub
modules = fake_mcp_hub._sdk_modules(None)
sys.modules.update(modules)
sys.path.insert(0, str(fake_mcp_hub.SERVER_DIR))
import mcp_server
done = mcp_server._run_resident_get(["get", "--id", sys.argv[3]])
print(json.dumps([done["ok"], mcp_server._resident_reader._child.pid]), flush=True)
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
    with _hub(opt_in="") as hub:  # the default: the path of today
        mid = startup._add("Relay three feeds pump three", OWN)
        expected, children = startup._shown(mid), _Children()
        assert hub.get("reader", mid, children)[0] == expected
        assert children.counts == (0, 1), children.counts

    with _hub() as hub:
        _check_not_started(hub)
        _check_started(hub)
        _check_store_needs_ordinary_open(hub)
        _check_same_errors(hub)
        _check_other_tools(hub)


def _check_not_started(hub):
    cold = {"id": "x", "namespace": None}

    def ask(children, mid="x", **arguments):
        return hub.get("operator", mid, children, **arguments)[0]

    # An older checkout has no worker script.
    with hub.canned_store('{"id": "x", "namespace": null}'):
        children = _Children()
        assert ask(children) == cold and children.counts == (0, 1)
    _stop(hub)

    answer = "say(n=n, record=row, last=False)"
    for name, body, ready in (
            ("another protocol", answer, "say(ready=2)"),
            ("no start", answer, "sys.exit(3)"),
            ("noise", answer, "print('hello')"),
            ("it ends at the request", "sys.exit(3)", "say(ready=1)"),
            ("the reply is for another request",
             "say(n=n + 1, started=True)", "say(ready=1)")):
        with _worker(hub, body, ready):
            children = _Children()
            assert ask(children) == cold, name
            assert children.counts == (1, 1), (name, children.counts)
            assert _ended(children.workers[0]), name
            # The next read does not wait for another failure.
            assert ask(children) == cold, name
            assert children.counts == (1, 2), (name, children.counts)

    with _worker(hub, "say(n=n, declined='busy', last=False)"):
        children = _Children()
        assert ask(children) == cold and ask(children) == cold
        assert children.counts == (1, 2), children.counts

    # It hangs before the read: the rest of the time is for the cold read.
    with _worker(hub, "until('never')"), \
            mock.patch.object(hub.module, "_RESIDENT_REPLY_S", 1.0, create=True):
        children = _Children()
        assert ask(children) == cold
        assert children.counts == (1, 1), children.counts
        assert _ended(children.workers[0])
    # A caller with a deadline still gets the answer of the cold read.
    with _worker(hub, "until('never')"):
        children = _Children()
        assert ask(children, deadline_ms=12000) == cold
        assert children.counts == (1, 1), children.counts

    # The deadline is over the fixed cap, but not after the try: it still holds.
    with _worker(hub, "until('never')", hold=True), \
            mock.patch.object(hub.module, "_STORE_TIMEOUT_S", 6), \
            mock.patch.object(hub.module, "_RESIDENT_REPLY_S", 3.0, create=True):
        children = _Children()
        late = ask(children, deadline_ms=7000)
        assert late["error"] == "deadline_exceeded", late
        assert children.counts == (1, 1), children.counts

    # An id that the command line can read in another way.
    with _worker(hub, answer):
        for mid in ("--version", "-x", "a b", "a\nb", "\u00e9", "x" * 200):
            children = _Children()
            ask(children, mid)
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
        with _worker(hub, body), \
                mock.patch.object(hub.module, "_RESIDENT_REPLY_S", 5.0, create=True):
            children = _Children()
            for caller in ("reader", "operator"):
                if caller == "reader":
                    result = hub.get(caller, "x", children)[0]
                    assert result == LOST, (name, result)
                    assert children.counts == (1, 0), (name, children.counts)
                    assert _ended(children.workers[0]), name
                else:  # after a failure the next read is a cold one
                    assert hub.get(caller, "x", children)[0]["id"] == "x"
                    assert children.counts == (1, 1), (name, children.counts)


def _check_store_needs_ordinary_open(hub):
    """A row or a store that the cold path repairs first goes there."""
    mid = startup._add("Relay four feeds pump four", OWN)
    children = _Children()

    def warm():
        before = children.counts
        assert hub.get("operator", mid, children)[0] == startup._shown(mid)
        assert children.counts == before, "not a warm read"

    def cold(why):
        before = children.counts
        result = hub.get("operator", mid, children)[0]
        assert children.counts == (max(before[0], 1), before[1] + 1), why
        assert result == startup._shown(mid), why
        return result

    assert hub.get("operator", mid, children)[0] == startup._shown(mid)
    assert children.counts == (1, 0), "a row that add wrote is read warm at once"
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
    assert hub.get("operator", mid, children)[0]["namespace"] == OWN
    assert children.counts == (before[0] + 1, before[1] + 1), children.counts
    del os.environ["ZMEM_NS_MIGRATION_MAP"]
    _stop(hub)

    synced = {key: value for key, value in os.environ.items()
              if key.upper() != "ONEDRIVE"}
    with mock.patch.dict(os.environ, {**synced, "OneDrive": str(hub.folder)}, clear=True):
        children = _Children()
        result = hub.get("operator", mid, children)[0]
        assert "refusing" in result["error"], result
        assert children.counts == (1, 1), children.counts
    _stop(hub)


def _check_same_errors(hub):
    """The refusals have the words of the cold path."""
    foreign = startup._add(startup.FOREIGN_TEXT, FOREIGN)
    startup._shown(foreign)
    missing, children = str(uuid.uuid4()), _Children()
    for caller, mid in (("reader", foreign), ("reader", missing),
                        ("operator", missing), ("unknown", foreign)):
        warm = hub.get(caller, mid, children)[0]
        with mock.patch.dict(os.environ, ZMEM_MCP_RESIDENT_READER=""):
            assert hub.get(caller, mid)[0] == warm, (caller, mid)
        assert "error" in warm and startup.FOREIGN_TEXT not in json.dumps(warm)
    assert children.counts == (1, 0), children.counts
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
    with _worker(hub, "say(n=n, started=True)\nsay(n=n, record=row, last=False)",
                 reply=row):
        assert hub.get("reader", "x", _Children())[0]["content"] == "from the worker"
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
