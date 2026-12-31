"""Issue #623: one store child for a scoped get, and less work at CLI start.

The hub tests call the real tool over a scratch store and count the store
processes that it starts. Only the ``mcp`` SDK is a stand-in
(tests/support/fake_mcp_hub.py), also where the real package is installed.
The start-up test checks what a command builds, not how long it takes.

Run: python tests/test_product_startup.py
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import builtins
import contextlib
import dis
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-623-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "tests" / "support")]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
from product_budget_mcp_fixture import _owner_only  # noqa: E402

OWN = "project:startup-own"
FOREIGN = "project:startup-foreign"
FOREIGN_TEXT = "Foreign tenant text that no reader of the own scope may see"
WAIT_S = 60


def _denied(namespace):
    """The refusal of today, word for word."""
    return {
        "error": "namespace_not_allowed",
        "namespace": namespace,
        "detail": ("this token is scoped; pass one of its allowed namespaces "
                   "explicitly (reads without a namespace span every "
                   "namespace and are denied for scoped tokens)"),
    }


def _cli(*args, code=0, env=None):
    done = subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args], env=env,
        stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT_S)
    assert done.returncode == code, (args, done.returncode, done.stderr[-800:])
    return done


def _add(content, namespace):
    return json.loads(_cli(
        "add", "--namespace", namespace, "--type", "fact", "--tags",
        "pump,relay", "--source-ref", "session:startup-623", "--no-dedup",
        "--content", content, "--json").stdout)["id"]


def _shown(mid):
    """The record as the CLI prints it: the independent expected payload."""
    return json.loads(_cli("get", "--id", mid).stdout)


def _change_row(mid, namespace, content):
    with contextlib.closing(sqlite3.connect(
            os.environ["ZMEM_STORE"], timeout=30)) as conn, conn:
        changed = conn.execute(
            "UPDATE memory SET namespace=?, content=? WHERE id=?",
            (namespace, content, mid)).rowcount
    assert changed == 1


class _Children:
    """Record each store process; ``before``/``replied`` run at its edges."""

    def __init__(self):
        self.started = []
        self.before = self.replied = None

    def popen(self):
        children = self

        class RecordedPopen(subprocess.Popen):
            def __init__(self, argv, *args, **kwargs):
                self.store_child = (
                    isinstance(argv, (list, tuple)) and len(argv) > 1
                    and Path(str(argv[1])).name == "store.py")
                if self.store_child and children.before:
                    children.before()
                super().__init__(argv, *args, **kwargs)
                if self.store_child:
                    children.started.append(self)

            def communicate(self, *args, **kwargs):
                output = super().communicate(*args, **kwargs)
                if self.store_child and children.replied:
                    children.replied()
                return output

        return RecordedPopen


class _Hub:
    """The hub tools in principal-map mode, with two kinds of caller."""

    SCOPES = {"reader": [OWN], "operator": None}

    def __init__(self, module, folder):
        self.module, self.folder = module, folder
        self._map_file = folder / "principals.json"
        self.write_map(self.SCOPES)
        os.environ.pop("ZMEM_MCP_TOKEN", None)
        os.environ["ZMEM_MCP_TOKENS_FILE"] = str(self._map_file)
        self.server = module.build_server(host="127.0.0.1", port=0)

    def write_map(self, scopes):
        entries = {}
        for name, namespaces in scopes.items():
            entry = {"principal": name, "host": "test-host", "harness": "claude"}
            if namespaces is not None:
                entry["namespaces"] = namespaces
            entries["startup-test-" + name * 4] = entry
        self._map_file.write_text(json.dumps(entries), encoding="utf-8")
        _owner_only(self._map_file)

    def reload_map(self, scopes):
        self.write_map(scopes)
        assert self.server.token_verifier._map.force_reload()

    async def call(self, caller, mid, children, tool="get_memory", **arguments):
        if mid is not None:
            arguments["id"] = mid
        context = sys.modules["mcp.server.auth.middleware.auth_context"]
        with mock.patch.object(context, "get_access_token",
                               lambda: SimpleNamespace(client_id=caller)), \
                mock.patch("subprocess.Popen", children.popen()):
            return await self.server.tools[tool](**arguments)

    def get(self, caller, mid, children=None, **arguments):
        children = children or _Children()
        return asyncio.run(self.call(caller, mid, children, **arguments)), children

    @contextlib.contextmanager
    def canned_store(self, reply="", error="", code=0, hold=False, linger=False):
        """Replace store.py by a script with a fixed answer.

        With ``hold`` the script answers only after the file ``go`` exists.
        With ``linger`` it answers, makes the file ``printed`` and stays.
        """
        folder = Path(tempfile.mkdtemp(prefix="canned-", dir=self.folder))
        (folder / "reply").write_text(reply, encoding="utf-8")
        (folder / "error").write_text(error, encoding="utf-8")
        (folder / "store.py").write_text(
            "import pathlib, sys, time\n"
            "here = pathlib.Path(__file__).resolve().parent\n"
            "(here / 'started').touch()\n"
            f"end = time.monotonic() + {WAIT_S if hold else 0}\n"
            "while time.monotonic() < end and not (here / 'go').exists():\n"
            "    time.sleep(0.02)\n"
            "sys.stdout.buffer.write((here / 'reply').read_bytes())\n"
            "sys.stdout.buffer.flush()\n"
            "(here / 'printed').touch()\n"
            f"time.sleep({WAIT_S if linger else 0})\n"
            "sys.stderr.buffer.write((here / 'error').read_bytes())\n"
            f"sys.exit({code})\n", encoding="utf-8")
        with mock.patch.object(self.module, "_resolve_store_py",
                               lambda: folder / "store.py"):
            yield folder


@contextlib.contextmanager
def _hub():
    folder = Path(tempfile.mkdtemp(prefix="hub-", dir=_SCRATCH))
    with fake_mcp_hub.fake_hub(folder, "startup-test-unused-token") as base:
        yield _Hub(base.module, folder)


def test_single():
    """AC1: an authorized get starts one child and returns what it checked."""
    with _hub() as hub:
        mid = _add("Relay h\u00f6st \u6f22\u5b57 \U0001f527 keeps pump seven on schedule", OWN)
        expected = _shown(mid)
        assert expected["id"] == mid and expected["namespace"] == OWN
        assert "\u6f22\u5b57 \U0001f527" in expected["content"]
        assert expected["tags"] and expected["source_ref"]
        assert {"entities", "episodes", "state_rev"} <= set(expected)

        for caller in ("reader", "operator"):
            result, children = hub.get(caller, mid)
            assert result == expected, (caller, result)
            assert len(children.started) == 1, (
                f"{caller}: {len(children.started)} store children for one get")
            assert children.started[0].returncode == 0


_BUILT = """
import argparse, json, runpy, sys, unicodedata
built, looked_up = [], [0]
add_parser, category = argparse._SubParsersAction.add_parser, unicodedata.category

def recorded(self, name, **kwargs):
    if self.dest == "cmd":
        built.append(name)
    return add_parser(self, name, **kwargs)

def counted(char):
    looked_up[0] += 1
    return category(char)

argparse._SubParsersAction.add_parser = recorded
unicodedata.category = counted
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit:
    pass
sys.stderr.write(chr(10) + json.dumps([built, looked_up[0]]))
"""

_FULL_MAIN = """
import sys
sys.path.insert(0, sys.argv.pop(1))
import store
store.main()
"""


def _built(*argv):
    done = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _BUILT, str(STORE_PY), *argv],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT_S)
    return json.loads(done.stderr.decode("utf-8").splitlines()[-1])


def _commands(parser):
    return next(action for action in parser._actions
                if isinstance(action, argparse._SubParsersAction)).choices


def _grammar(parser):
    """All that a parser accepts and shows, with its nested parsers."""
    rows = [parser.prog, parser.format_help(), parser._defaults]
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            rows.append((action.dest, action.required, {
                name: _grammar(child) for name, child in action.choices.items()}))
        else:
            rows.append((type(action), {
                key: value for key, value in vars(action).items()
                if key != "container"}))
    return rows


def test_startup():
    """AC2: a command builds only its own parser, with the same behaviour."""
    folder = Path(tempfile.mkdtemp(prefix="cli-", dir=_SCRATCH))
    env = {**fake_mcp_hub.strip_zmem_env(os.environ),
           "ZMEM_STORE": str(folder / "store.sqlite"), "ZMEM_DATA": str(folder),
           "ZMEM_MODELS_DIR": str(folder / "missing-models"),
           "ZMEM_MODEL_AUTODOWNLOAD": "0", "COLUMNS": "100"}
    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay h\u00f6st \u6f22\u5b57 \U0001f527 holds steady", OWN)
        query = ("relay h\u00f6st \u6f22\u5b57", "--namespace", OWN, "--json",
                 "--no-bump")
        for command, options in {
                "get": ("--id", mid), "list": ("--json",),
                "search": ("--text", *query), "recall": ("--query", *query),
                "recent": ("--namespace", OWN, "--json", "--no-bump")}.items():
            built, looked_up = _built(command, *options)
            assert built == [command], (
                f"{command} built {len(built)} subcommand parsers")
            # The import looked up the category of all 1114112 code points.
            assert looked_up < 10000, f"{looked_up} category look-ups"

        _check_parsers()
        _check_same_answers(mid, query)


def _check_parsers():
    sys.path.insert(0, str(SCRIPTS))
    try:
        from storelib import cli, entity
    finally:
        sys.path.remove(str(SCRIPTS))
    full = _commands(cli._build_parser()[0])
    assert len(full) > 90, len(full)
    for argv in ((), ("--help",), ("no-such-command",)):
        assert _built(*argv)[0][-len(full):] == list(full), argv
    for command, parser in full.items():
        lean = _commands(cli._build_parser(command)[0])
        assert list(lean) == [command]
        assert _grammar(lean[command]) == _grammar(parser), command

    # main() reads only names that exist, also in branches no test enters.
    unknown = {step.argval for step in dis.get_instructions(cli.main)
               if step.opname == "LOAD_GLOBAL"
               and not hasattr(cli, step.argval)
               and not hasattr(builtins, step.argval)}
    assert not unknown, unknown

    # The display mask still drops each format character, and only those.
    for char in map(chr, range(0x110000)):
        if unicodedata.category(char) == "Cf":
            assert entity._display_fold(f"pass{char}word") == "password", ascii(char)
    assert entity._display_fold("\u4e2d\u0301\u6587") == "\u4e2d\u0301\u6587"


def _check_same_answers(mid, query):
    for argv in (
            (), ("--help",), ("ge",), ("--", "get", "--id", mid),
            ("get",), ("get", "--help"), ("get", "--i", mid),
            ("get", "--id", "no-such-id"), ("get", "--id", mid, "--bogus"),
            ("get", "--id", mid, "h\u00f6st"), ("list", "--limit", "-1"),
            ("list", "--li", "3", "--json"), ("search", "--text", *query),
            ("recall", "--query", *query),
            ("recall", "--query", "x", "--diagnostics"),
            ("prefetch", "--limit", "51"),
            ("add", "--namespace", OWN, "--type", "fact", "--content", "x",
             "--include-outcome"),
            ("update", "--id", mid, "--content", "x", "--operation-id", "y"),
            ("source", "--id", "x", "--bogus"), ("entity-card",)):
        answers = []
        for start in ((str(STORE_PY),), ("-c", _FULL_MAIN, str(SCRIPTS))):
            done = subprocess.run(
                [sys.executable, "-X", "utf8", *start, *argv],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT_S)
            answers.append((done.returncode, done.stdout, done.stderr))
        assert answers[0] == answers[1], (argv, answers)
        assert answers[0][1] or answers[0][2], argv


def test_refusals_unchanged():
    """Each refusal has the words and the shape that it had before #623."""
    with _hub() as hub:
        foreign = _add(FOREIGN_TEXT, FOREIGN)
        retired = _add("Relay nine was the spare before the rebuild", OWN)
        _cli("supersede", "--id", retired, "--reason", "rebuilt")
        missing = str(uuid.uuid4())

        def answer(caller, mid):
            result, children = hub.get(caller, mid)
            if "error" in result:
                assert len(children.started) == 1, (caller, mid)
            return result

        assert answer("reader", foreign) == _denied(FOREIGN)
        for caller in ("reader", "operator"):
            assert answer(caller, missing) == {
                "error": f"[zmem] no memory with id {missing}"}
            # get shows history, so a superseded row in scope is not refused.
            assert answer(caller, retired) == _shown(retired)
        assert answer("operator", foreign) == _shown(foreign)
        _cli("supersede", "--id", foreign, "--reason", "gone")
        assert answer("reader", foreign) == _denied(FOREIGN)
        assert answer("a-principal-that-left", foreign) == _denied(FOREIGN)

        shape = {"error": "unexpected get payload shape"}
        for reply, operator in (
                ("", shape), ("[]", shape), ("null", shape), ("7", shape),
                ("{}", {}), ('{"id": "x"}', {"id": "x"}),
                ('{"id": "x", "namespace": null}', {"id": "x", "namespace": None}),
                ("not json", {"error": "non-JSON from store.py get: Expecting "
                                       "value: line 1 column 1 (char 0)"})):
            with hub.canned_store(reply):
                assert answer("operator", "x") == operator, reply
                assert answer("reader", "x") == _denied(None), reply
        for error, text in (("[zmem] get: store is busy\n", "[zmem] get: store is busy"),
                            ("", "store command failed (no diagnostic)")):
            with hub.canned_store(error=error, code=2):
                for caller in ("reader", "operator"):
                    assert answer(caller, "x") == {"error": text}


def test_parity():
    """AC3: a change or a cancel during the read releases no ineligible row."""
    with _hub() as hub:
        # The row moves to another tenant at the reply boundary. The caller
        # may get the row that was checked, never the row as it is now.
        moved = _add("Relay eleven feeds the north pump", OWN)
        before = _shown(moved)
        children = _Children()

        def move_once():
            children.replied = None
            _change_row(moved, FOREIGN, FOREIGN_TEXT)

        children.replied = move_once
        result, _ = hub.get("reader", moved, children)
        assert FOREIGN_TEXT not in json.dumps(result), (
            "the reader got a row that another tenant owns")
        assert result == before
        assert len(children.started) == 1
        # No earlier answer is kept for the next call.
        assert hub.get("reader", moved)[0] == _denied(FOREIGN)

        # The row moves before the child reads it.
        late = _add("Relay twelve feeds the south pump", OWN)
        children = _Children()
        children.before = lambda: _change_row(late, FOREIGN, FOREIGN_TEXT)
        assert hub.get("reader", late, children)[0] == _denied(FOREIGN)

        # The caller loses the scope, or its map entry, while the child runs.
        kept = _add("Relay thirteen feeds the east pump", OWN)
        for caller, scopes in (
                ("reader", {"reader": [FOREIGN], "operator": None}),
                ("reader", {"operator": None}),
                ("operator", {"operator": [FOREIGN]}),
                ("operator", {"reader": [OWN]})):
            children = _Children()
            children.replied = lambda scopes=scopes: hub.reload_map(scopes)
            result, _ = hub.get(caller, kept, children)
            assert result == _denied(OWN), (caller, scopes, result)
            assert len(children.started) == 1
            hub.reload_map(hub.SCOPES)
        assert hub.get("reader", kept)[0] == _shown(kept)

        _check_cancelled_reads(hub)


def _check_cancelled_reads(hub):
    row = {"id": "x", "namespace": OWN, "content": "held back"}

    async def until(condition):
        end = time.monotonic() + WAIT_S
        while not condition():
            assert time.monotonic() < end, "timed out"
            await asyncio.sleep(0.01)

    async def cancel_then_call_again(folder):
        children = _Children()
        permits = hub.module._get_read_semaphore()
        idle = permits._value
        task = asyncio.ensure_future(hub.call("reader", "x", children))
        await until((folder / "started").exists)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            raise AssertionError(f"a cancelled read returned {await task}")
        # The hub still owns the child: its permit comes back at its exit.
        assert children.started[0].returncode is None
        assert permits._value == idle - 1
        (folder / "go").touch()
        await until(lambda: permits._value == idle)
        assert len(children.started) == 1
        assert children.started[0].returncode == 0
        # The next call reads again and does not see the dropped answer.
        (folder / "reply").write_text(
            json.dumps({**row, "namespace": FOREIGN}), encoding="utf-8")
        assert await hub.call("reader", "x", children) == _denied(FOREIGN)
        assert len(children.started) == 2

    hub.module._read_semaphore = None
    with hub.canned_store(json.dumps(row), hold=True) as folder:
        asyncio.run(cancel_then_call_again(folder))

    # A caller deadline kills the child and releases no payload.
    hub.module._read_semaphore = None
    with hub.canned_store(json.dumps(row), hold=True):
        result, children = hub.get("reader", "x", deadline_ms=3000)
    assert set(result) == {"error", "deadline_ms", "detail"}, result
    assert result["error"] == "deadline_exceeded", result
    assert "timed out" in result["detail"], result
    assert len(children.started) == 1
    assert children.started[0].returncode not in (None, 0)


def test_error_text():
    """The error of a failed store process holds no row that it printed."""
    with _hub() as hub:
        foreign = _add("[zmem] " + FOREIGN_TEXT, FOREIGN)
        row = json.dumps(_shown(foreign), indent=2)
        calls = {
            "get_memory": {}, "supersede": {}, "invalidate": {"reason": "old"},
            "update": {"content": "new text"},
            "recall": {"query": "relay", "namespace": OWN},
            "search": {"query": "relay", "namespace": OWN},
            "recent": {"namespace": OWN}, "list_memories": {"namespace": OWN}}
        leaks = []

        def ask(tool, caller, **more):
            mid = "x" if tool in ("get_memory", "supersede", "invalidate",
                                  "update") else None
            children = _Children()
            result = asyncio.run(hub.call(
                caller, mid, children, tool=tool, **calls[tool], **more))
            assert "error" in result and len(children.started) == 1, (tool, result)
            shown = json.dumps(result)
            if any(part in shown for part in (foreign, FOREIGN, FOREIGN_TEXT)):
                leaks.append((tool, caller, sorted(more), shown[:120]))
            return result

        for reply in (row, "[zmem] " + FOREIGN_TEXT):
            with hub.canned_store(reply, code=1):
                for tool in calls:
                    for caller in ("reader", "operator"):
                        result = ask(tool, caller)
                        if not leaks:
                            assert result["error"] == (
                                "store command failed (no diagnostic)"), result
        for tool in ("get_memory", "supersede", "invalidate", "update", "recall"):
            with hub.canned_store(row, linger=True) as folder:
                result = ask(tool, "reader", deadline_ms=15000)
                assert (folder / "printed").exists(), "killed before it printed"
                if not leaks:
                    assert result["error"] == "deadline_exceeded", result
        # The time limit of the hub itself has no deadline mark.
        with hub.canned_store(row, linger=True) as folder, \
                mock.patch.object(hub.module, "_STORE_TIMEOUT_S", 5):
            ask("get_memory", "reader")
            assert (folder / "printed").exists(), "killed before it printed"
        with hub.canned_store("[zmem] " + FOREIGN_TEXT, linger=True):
            ask("get_memory", "reader", deadline_ms=15000)
        assert not leaks, "\n".join(map(str, leaks))

        # A killed write still names the change that it reported.
        with hub.canned_store("[zmem] superseded x\n", linger=True):
            result = ask("supersede", "operator", deadline_ms=15000)
        assert "[zmem] superseded x" in result["detail"], result
        # knowledge --json reports its failure as an object on stdout.
        with hub.canned_store('{"ok": false, "error": "store unavailable: busy"}',
                              code=2):
            result = asyncio.run(hub.call(
                "reader", None, _Children(), tool="knowledge_pointer",
                target="notes", key="run/a", namespace=OWN))
        assert "store unavailable: busy" in result["error"], result


_PURE_READ = """
import json, sys
sys.path.insert(0, sys.argv[1])
import storelib
version = storelib.PURE_READ_VERSION
out = {"version": version,
       "found": storelib.pure_read_memory(sys.argv[2], version=version),
       "missing": storelib.pure_read_memory("no-such-id", version=version)}
try:
    storelib.pure_read_memory(sys.argv[2], version=version + 1)
except ValueError as exc:
    out["refused"] = str(exc)
out["fleet"] = sorted(name for name in sys.modules
                      if name.split(".")[0] == "fleet"
                      or name == "storelib.remote_gate")
print(json.dumps(out))
"""


def _pure_read(mid, env):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _PURE_READ, str(SCRIPTS), mid],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT_S)


def _pure_env(folder):
    """A store in ``folder``; its private copies go to a folder beside it."""
    scratch = folder.with_name(folder.name + "-tmp")
    scratch.mkdir()
    return {**fake_mcp_hub.strip_zmem_env(os.environ),
            "ZMEM_STORE": str(folder / "store.sqlite"), "ZMEM_DATA": str(folder),
            "ZMEM_MODELS_DIR": str(folder / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0", "TMPDIR": str(scratch),
            "TMP": str(scratch), "TEMP": str(scratch)}


def _files(folder):
    """Each path below ``folder``, with the bytes of all but the -shm file."""
    return {path.relative_to(folder).as_posix(): (
        path.read_bytes() if path.is_file() and not path.name.endswith("-shm")
        else None) for path in folder.rglob("*")}


def test_pure_read_leaves_no_file():
    """The pure read adds, changes and leaves no file beside the store."""
    folder = Path(tempfile.mkdtemp(prefix="quiet-", dir=_SCRATCH))
    env = _pure_env(folder)
    store, scratch = Path(env["ZMEM_STORE"]), Path(env["TMPDIR"])
    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay fourteen feeds the spare pump", OWN)
        with contextlib.closing(sqlite3.connect(store)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert store.read_bytes()[18:20] == b"\x02\x02", "not a WAL store"
        before = _files(folder)
        assert not [name for name in before if name.endswith(("-wal", "-shm"))]
        done = _pure_read(mid, env)
        assert done.returncode == 0, done.stderr[-800:]
        assert sorted(_files(folder)) == sorted(before), "quiet WAL store"
        assert _files(folder) == before
        assert not list(scratch.iterdir()), "a copy of the store is left"

        # A writer that is still open keeps its commit in the -wal file.
        with contextlib.closing(sqlite3.connect(store)) as conn:
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("UPDATE memory SET content='in the log' WHERE id=?", (mid,))
            conn.commit()
            before = _files(folder)
            assert before["store.sqlite-wal"], "the store has no residue"
            done = _pure_read(mid, env)
            assert done.returncode == 0, done.stderr[-800:]
            assert json.loads(done.stdout)["found"]["content"] == "in the log"
            assert _files(folder) == before
        assert not list(scratch.iterdir()), "a copy of the store is left"


_CHANGED_READ = """
import json, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import storelib
from storelib import pure_read, schema
real, reads = pure_read.memory_record, []

def then_changed(conn, mid):
    record = real(conn, mid)
    reads.append(record["content"])
    if len(reads) == 1 and "change" in sys.argv:
        writer = sqlite3.connect(schema.STORE_PATH)
        writer.execute("UPDATE memory SET content='after' WHERE id=?", (mid,))
        writer.commit()
        writer.close()
    if len(reads) == 1 and "fail" in sys.argv:
        raise sqlite3.DatabaseError("mixed pages")
    return record

pure_read.memory_record = then_changed
found = storelib.pure_read_memory(sys.argv[2], version=1)
print(json.dumps([found["content"], reads]))
"""


def test_pure_read_of_a_changed_store():
    """A store that changes during the read is read again, from one state."""
    folder = Path(tempfile.mkdtemp(prefix="changed-", dir=_SCRATCH))
    env = _pure_env(folder)
    with mock.patch.dict(os.environ, env, clear=True):
        for steps in (["change"], ["change", "fail"], ["fail"]):
            mid = _add("before", OWN)
            done = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", _CHANGED_READ, str(SCRIPTS),
                 mid, *steps],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT_S)
            if steps == ["fail"]:  # the store did not change: a real failure
                assert done.returncode and b"mixed pages" in done.stderr, done
                continue
            assert done.returncode == 0, (steps, done.stderr[-800:])
            assert json.loads(done.stdout) == ["after", ["before", "after"]], steps
            assert b"private snapshot" in done.stderr
    assert not list(Path(env["TMPDIR"]).iterdir()), "a copy of the store is left"


def test_pure_read_not_local():
    """A store that is not on a local disk gives RuntimeError."""
    folder = Path(tempfile.mkdtemp(prefix="synced-", dir=_SCRATCH))
    env = _pure_env(folder)
    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay sixteen feeds the far pump", OWN)
    synced = {key: value for key, value in env.items() if key.upper() != "ONEDRIVE"}
    done = _pure_read(mid, {**synced, "OneDrive": str(folder)})
    assert done.returncode and b"RuntimeError: zmem: refusing" in done.stderr, (
        done.stderr[-800:])


def test_pure_read_of_a_link():
    """A linked store file is refused: its log is beside the target."""
    if os.name == "nt":
        return  # a symbolic link needs a privilege there
    folder = Path(tempfile.mkdtemp(prefix="link-", dir=_SCRATCH))
    env = _pure_env(folder)
    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay seventeen feeds the linked pump", OWN)
    link = folder / "link.sqlite"
    link.symlink_to(env["ZMEM_STORE"])
    done = _pure_read(mid, {**env, "ZMEM_STORE": str(link)})
    assert done.returncode and b"is a symbolic link" in done.stderr, (
        done.stderr[-800:])


def test_pure_read_not_migrated():
    """A store with an older or no version stamp gives RuntimeError."""
    folder = Path(tempfile.mkdtemp(prefix="stamp-", dir=_SCRATCH))
    env = _pure_env(folder)
    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay fifteen feeds the old pump", OWN)
        assert _pure_read(mid, env).returncode == 0
        served = []
        for change in ("UPDATE meta SET value=CAST(value AS INTEGER) - 1 "
                       "WHERE key='schema_version'",
                       "DELETE FROM meta WHERE key='schema_version'"):
            with contextlib.closing(sqlite3.connect(env["ZMEM_STORE"])) as conn, conn:
                assert conn.execute(change).rowcount == 1
            done = _pure_read(mid, env)
            if not (done.returncode
                    and b"RuntimeError: store schema" in done.stderr):
                served.append((change, done.returncode, done.stderr[-200:]))
        assert not served, "\n".join(map(str, served))


def test_pure_read():
    """The version 1 pure read for #634: same record, no store or fleet effect."""
    folder = Path(tempfile.mkdtemp(prefix="pure-", dir=_SCRATCH))
    env = _pure_env(folder)
    remote = {**env, "ZMEM_REMOTE_URL": "http://hub.invalid/mcp"}

    absent = _pure_read("x", env)
    assert absent.returncode != 0 and b"FileNotFoundError" in absent.stderr
    assert not (folder / "store.sqlite").exists()

    with mock.patch.dict(os.environ, env, clear=True):
        mid = _add("Relay \u6f22\u5b57 feeds the west pump", OWN)
        expected = _shown(mid)
        # An ordinary command repairs this namespace when it opens the store.
        stray = _add("A stray global note", OWN)
        _change_row(stray, "userglobal", "A stray global note")

        def contents():
            with contextlib.closing(sqlite3.connect(env["ZMEM_STORE"])) as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                # Not iterdump: it needs the module of each virtual table, and
                # sqlite-vec is not loaded here. Their data is in plain tables.
                digest = hashlib.sha256()
                for name, sql in conn.execute(
                        "SELECT name, sql FROM sqlite_master WHERE type='table' "
                        "ORDER BY name").fetchall():
                    digest.update(repr((name, sql)).encode("utf-8"))
                    if not (sql or "").upper().startswith("CREATE VIRTUAL"):
                        for row in conn.execute(f'SELECT * FROM "{name}"'):
                            digest.update(repr(row).encode("utf-8"))
                return digest.hexdigest()

        before = contents()
        done = _pure_read(mid, remote)
        assert done.returncode == 0, done.stderr[-800:]
        out = json.loads(done.stdout)
        assert out["version"] == 1
        assert out["found"] == expected
        assert out["missing"] is None
        assert "version" in out["refused"]
        assert out["fleet"] == []
        assert contents() == before
        assert _shown(stray)["namespace"] == "user:global"
        assert contents() != before, "the control command changed nothing"

        # Like get, it shows history: the caller decides what it releases.
        _cli("supersede", "--id", mid, "--reason", "rebuilt")
        assert json.loads(_pure_read(mid, env).stdout)["found"] == _shown(mid)


if __name__ == "__main__":
    _suite = unittest.TestSuite(
        unittest.FunctionTestCase(check) for name, check in sorted(globals().items())
        if name.startswith("test_") and callable(check))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(_suite).wasSuccessful())
