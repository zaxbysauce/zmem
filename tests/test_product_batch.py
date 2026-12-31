"""``knowledge read-many``: a bounded, ordered batch read of knowledge notes.

test_batch   order, exact bytes, one store handle, whole-request refusals
test_change  edit/move/delete/retire/pointer advance during a batch, on the
             direct arm and on the private-copy arm of the read-only open
test_close   byte ceiling, cancellation, failures, stage directory cleanup

Every case drives the real ``store.py`` command in a subprocess.  A small
driver (written into the scratch directory) counts store opens and can pause,
signal or fail the command just before the Nth note file is read.  Expected
bodies come from the vault files, never from ``knowledge read``.

Run: python tests/test_product_batch.py
"""

from __future__ import annotations

import os
import tempfile

# Scratch store BEFORE the isolation guard import.
_TMP = tempfile.mkdtemp(prefix="zmem-batch-")
os.environ["ZMEM_STORE"] = os.path.join(_TMP, "store.sqlite")
os.environ.setdefault("ZMEM_MODEL_AUTODOWNLOAD", "0")

import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)

import hashlib
import http.server
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
sys.path.insert(0, str(SCRIPTS_DIR))

from storelib import knowledge as store_knowledge  # noqa: E402

STAGE_PREFIX = "zmem-readonly-copy-"
SNAPSHOT_NOTICE = "read a private snapshot"
TARGETS = ("vault-a", "vault-b", "vault-c", "vault-d")

_DRIVER = r'''
import atexit, json, os, runpy, signal, sqlite3, sys, time
from pathlib import Path

scripts, control = sys.argv[1], Path(sys.argv[2])
actions = json.loads(sys.argv[3])
sys.argv = [os.path.join(scripts, "store.py")] + sys.argv[4:]
sys.path.insert(0, scripts)

from knowledge import documents
from storelib import readonly

counts = {"open": 0, "sweep": 0, "read": 0}


def counted(name, original):
    def wrapper(*args, **kwargs):
        counts[name] += 1
        return original(*args, **kwargs)
    return wrapper


readonly.open_readonly = counted("open", readonly.open_readonly)
readonly._sweep_stale_stages = counted("sweep", readonly._sweep_stale_stages)
original_read = documents.MarkdownStore.read


def hooked_read(self, locator):
    counts["read"] += 1
    number = counts["read"]
    action = actions.get(str(number))
    if action == "pause":
        (control / ("paused-%d" % number)).write_text("x", encoding="utf-8")
        deadline = time.time() + 120
        while not (control / ("go-%d" % number)).exists():
            if time.time() > deadline:
                raise SystemExit("driver: no go file")
            time.sleep(0.02)
    elif action == "sigterm":
        signal.raise_signal(signal.SIGTERM)
    elif action == "sigint":
        signal.raise_signal(signal.SIGINT)
    elif action == "fail":
        raise RuntimeError("injected failure")
    return original_read(self, locator)


documents.MarkdownStore.read = hooked_read
if "at_close" in actions:  # signal as the handle is about to close
    from knowledge import workflow
    original_close = workflow._BatchStore.close

    def closing(store):
        if counts["read"] >= actions["at_close"] and "raised" not in counts:
            counts["raised"] = 1
            signal.raise_signal(signal.SIGTERM)
        original_close(store)

    workflow._BatchStore.close = closing
if "sigterm_at_open" in actions:  # signal inside one store open
    counted_open = readonly.open_readonly

    def signalled_open(*args, **kwargs):
        if counts["open"] + 1 == actions["sigterm_at_open"]:
            signal.raise_signal(signal.SIGTERM)
        return counted_open(*args, **kwargs)

    readonly.open_readonly = signalled_open
if "touch_before_note" in actions:  # a commit between two notes
    from knowledge import workflow
    original_note = workflow._batch_note
    notes_seen = []

    def touching(*args, **kwargs):
        notes_seen.append(1)
        if len(notes_seen) == actions["touch_before_note"]:
            conn = sqlite3.connect(os.environ["ZMEM_STORE"], timeout=10.0)
            conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                         "VALUES ('batch_test_touch', '1')")
            conn.commit()
            conn.close()
        return original_note(*args, **kwargs)

    workflow._batch_note = touching
if "sigterm_at_setup" in actions:  # signal before the first store open
    from knowledge import workflow
    original_parse = workflow._parse_batch

    def signalled_parse(*args, **kwargs):
        signal.raise_signal(signal.SIGTERM)
        return original_parse(*args, **kwargs)

    workflow._parse_batch = signalled_parse
if "sigterm_at_entry" in actions:  # signal as the batch is called
    from knowledge import workflow
    original_batch = workflow.read_many

    def signalled_batch(*args, **kwargs):
        signal.raise_signal(signal.SIGTERM)
        return original_batch(*args, **kwargs)

    workflow.read_many = signalled_batch
if "sigterm_at_write" in actions:  # signal as the reply is encoded to write
    from storelib import response_budget
    original_encode = response_budget.cli_response_bytes

    def signalled_encode(payload):
        if sys._getframe(1).f_code.co_name == "_knowledge_read_many":
            signal.raise_signal(signal.SIGTERM)
        return original_encode(payload)

    response_budget.cli_response_bytes = signalled_encode
if "vanish_at_open" in actions:  # the file goes after the existence check
    original_bounded = documents._read_bounded

    def vanishing(path, max_bytes, what):
        if counts["read"] == actions["vanish_at_open"] and what == "note file":
            os.unlink(str(path))
        return original_bounded(path, max_bytes, what)

    documents._read_bounded = vanishing
atexit.register(lambda: (control / "counts.json").write_text(
    json.dumps(counts), encoding="utf-8"))
runpy.run_path(sys.argv[0], run_name="__main__")
'''


class _World:
    """One scratch store, four vaults and a private temp directory."""

    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="zmem-batch-"))
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        self.vaults = {name: self.root / name for name in TARGETS}
        for vault in self.vaults.values():
            vault.mkdir()
        (self.root / "config.json").write_text(json.dumps({
            "knowledge": {"enabled": True, "targets": {
                name: {"kind": "markdown", "root": str(vault)}
                for name, vault in self.vaults.items()}},
        }), encoding="utf-8")
        self.driver = self.root / "driver.py"
        self.driver.write_text(_DRIVER, encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith("ZMEM_")}
        self.env.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": str(self.root / "store.sqlite"),
            "ZMEM_DATA": str(self.root),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
            "TMPDIR": str(self.scratch),
            "TEMP": str(self.scratch),
            "TMP": str(self.scratch),
        })
        self.locators: dict[str, str] = {}
        self.calls = 0
        proc = self.store("init")
        assert proc.returncode == 0, proc.stderr[-500:]

    def store(self, *argv):
        return subprocess.run(
            [sys.executable, str(STORE_PY), *argv], capture_output=True,
            env=self.env, cwd=str(REPO_ROOT), timeout=180)

    def capture(self, spec: str, text: str) -> None:
        target, key = spec.split(":", 1)
        proc = self.store("knowledge", "capture", "--target", target,
                          "--key", key, "--content", text, "--json")
        assert proc.returncode == 0, (proc.stdout, proc.stderr[-800:])
        self.locators[spec] = json.loads(proc.stdout)["locator"]

    def notes(self, count: int = 10) -> list[str]:
        specs = []
        for index in range(count):
            spec = "%s:note-%d" % (TARGETS[index % len(TARGETS)], index)
            self.capture(spec, "note %d body -- caf\u00e9 \u00e9t\u00e9 %s\n"
                         % (index, "plain words " * 16))
            specs.append(spec)
        return specs

    def path(self, spec: str) -> Path:
        return self.vaults[spec.split(":")[0]].joinpath(
            *self.locators[spec].split("/"))

    def start(self, specs, *extra, actions=None):
        self.calls += 1
        control = self.root / ("control-%d" % self.calls)
        control.mkdir()
        argv = ["knowledge", "read-many"]
        for spec in specs:
            argv += ["--note", spec]
        proc = subprocess.Popen(
            [sys.executable, str(self.driver), str(SCRIPTS_DIR), str(control),
             json.dumps(actions or {}), *argv, *extra],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env,
            cwd=str(REPO_ROOT))
        return proc, control

    def finish(self, started) -> "_Result":
        proc, control = started
        try:
            out, err = proc.communicate(timeout=180)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        counts_path = control / "counts.json"
        counts = (json.loads(counts_path.read_text(encoding="utf-8"))
                  if counts_path.exists() else {})
        return _Result(proc.returncode, out,
                       err.decode("utf-8", "replace"), counts)

    def read_many(self, specs, *extra, actions=None) -> "_Result":
        return self.finish(self.start(specs, *extra, actions=actions))

    def read_while(self, specs, mutate, *, pause_at: int = 1,
                   actions=None) -> "_Result":
        """Run one batch and call ``mutate`` while the command is paused."""
        steps = dict(actions or {})
        steps[str(pause_at)] = "pause"
        started = self.start(specs, actions=steps)
        _wait_for_pause(started, pause_at)
        try:
            mutate()
        finally:
            (started[1] / ("go-%d" % pause_at)).write_text(
                "x", encoding="utf-8")
        return self.finish(started)

    def stages(self) -> list[str]:
        return sorted(p.name for p in self.scratch.glob(STAGE_PREFIX + "*"))

    def retire(self, spec: str) -> None:
        target, key = spec.split(":", 1)
        conn = sqlite3.connect(self.env["ZMEM_STORE"], timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            pointer = store_knowledge.get_pointer(
                conn, "user:global", target, key)
            assert pointer is not None
            conn.execute("BEGIN IMMEDIATE")
            assert store_knowledge.quarantine_pointer_row(
                conn, pointer.row_id, reason="test retire")
            conn.commit()
        finally:
            conn.close()

    def hold_residue(self) -> sqlite3.Connection:
        """Keep a committed -wal open, which forces the private-copy arm."""
        conn = sqlite3.connect(self.env["ZMEM_STORE"], timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
        conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                     "VALUES ('batch_test_residue', '1')")
        conn.commit()
        assert Path(self.env["ZMEM_STORE"] + "-wal").stat().st_size > 0
        return conn

    def close(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


class _Result:
    def __init__(self, code, raw, err, counts) -> None:
        self.code = code
        self.raw = raw
        self.err = err
        self.counts = counts

    def reply(self) -> dict:
        assert self.raw, (self.code, self.err[-1500:])
        return json.loads(self.raw.decode("utf-8"))

    def entries(self) -> list[dict]:
        return self.reply()["entries"]


def _wait_for_pause(started, number: int) -> None:
    proc, control = started
    deadline = time.time() + 120
    while not (control / ("paused-%d" % number)).exists():
        if proc.poll() is not None or time.time() > deadline:
            proc.kill()
            out, err = proc.communicate()
            raise AssertionError("never paused at read %d: %r %s" % (
                number, out[-500:], err.decode("utf-8", "replace")[-1500:]))
        time.sleep(0.02)


def _assert_body(world: _World, spec: str, entry: dict) -> None:
    data = world.path(spec).read_bytes()
    assert entry["status"] == "ok", (spec, entry)
    assert "%s:%s" % (entry["target"], entry["key"]) == spec
    assert entry["content"].encode("utf-8") == data, spec
    assert entry["digest"] == hashlib.sha256(data).hexdigest()
    assert entry["locator"] == world.locators[spec]


def _assert_no_body(entry: dict, status: str, reason: str) -> None:
    assert (entry["status"], entry.get("reason")) == (status, reason), entry
    assert "content" not in entry, entry


def test_batch():
    world = _World()
    try:
        specs = world.notes(10)
        order = specs[::-1]
        result = world.read_many(order, "--max-response-bytes", "100000")
        assert result.code == 0, (result.raw[-800:], result.err[-1500:])
        reply = result.reply()
        assert reply["ok"] is True
        assert len(reply["entries"]) == 10
        for spec, entry in zip(order, reply["entries"]):
            _assert_body(world, spec, entry)
        assert len(result.raw) <= 100000
        assert result.raw.endswith(b"\n") and b"\r" not in result.raw
        assert result.counts == {"open": 1, "sweep": 1, "read": 10}
        assert world.stages() == []

        # Ten valid locators, in one call.
        pinned_order = ["%s:%s" % (s.split(":")[0], world.locators[s])
                        for s in order]
        result = world.read_many(pinned_order)
        assert result.code == 0, (result.raw[-800:], result.err[-1500:])
        assert len(result.entries()) == 10
        for spec, entry in zip(order, result.entries()):
            _assert_body(world, spec, entry)
        assert result.counts == {"open": 1, "sweep": 1, "read": 10}

        # A pinned locator that is still current reads like its key.
        pinned = "vault-a:%s" % world.locators[specs[0]]
        entry = world.read_many([pinned]).entries()[0]
        assert entry["content"].encode("utf-8") == \
            world.path(specs[0]).read_bytes()

        # A note with no live pointer is missing; its neighbours succeed.
        result = world.read_many([specs[0], "vault-a:never-captured"])
        assert result.code == 1
        first, second = result.entries()
        _assert_body(world, specs[0], first)
        _assert_no_body(second, "missing", "no-pointer")

        # A bad request is refused as a whole, before any store open.
        many = ["vault-a:k-%d" % i for i in range(33)]
        for bad in ([], [specs[0], specs[0]], [specs[0], pinned], many,
                    [specs[0], "ghost:note-0"], [specs[0], "vault-a:Bad Key"],
                    [specs[0], "note-without-target"],
                    [specs[0], "vault-a:note-0/abc.md"]):
            result = world.read_many(bad)
            assert result.code == 2, (bad, result.code, result.err[-500:])
            assert result.reply()["ok"] is False
            assert "entries" not in result.reply()
            assert result.counts["open"] == 0, bad
            assert result.counts["read"] == 0, bad

        # Remote mode is refused before any store or hub access.
        del world.env["ZMEM_STORE"]  # remote mode refuses a local store path
        world.env["ZMEM_REMOTE_URL"] = "http://127.0.0.1:9/mcp"
        result = world.read_many([specs[0]])
        assert result.code == 2
        assert "local" in result.reply()["error"]
        assert result.counts["open"] == 0
    finally:
        world.close()


def _change_case(staged: bool) -> None:
    world = _World()
    holder = None
    try:
        specs = world.notes(8)
        keep, edit, move, delete, retire, advance, pinned, tail = specs
        items = [keep, edit, move, delete, retire, advance,
                 "%s:%s" % (pinned.split(":")[0], world.locators[pinned]),
                 tail]
        old = {spec: world.path(spec).read_bytes() for spec in specs}
        if staged:
            holder = world.hold_residue()

        def mutate():
            path = world.path(edit)
            path.write_bytes(old[edit].replace(b"body", b"BODY"))
            assert path.stat().st_size == len(old[edit])
            os.replace(world.path(move), str(world.path(move)) + ".moved")
            world.path(delete).unlink()
            world.retire(retire)
            world.capture(advance, "advanced generation\n")
            world.capture(pinned, "pinned note moved on\n")

        result = world.read_while(items, mutate)
        assert (SNAPSHOT_NOTICE in result.err) is staged, result.err[-800:]
        assert result.code == 1, (result.raw[-800:], result.err[-1500:])
        entries = result.entries()
        _assert_body(world, keep, entries[0])
        _assert_no_body(entries[1], "stale", "digest-mismatch")
        assert entries[1]["actual_digest"] == hashlib.sha256(
            world.path(edit).read_bytes()).hexdigest()
        _assert_no_body(entries[2], "missing", "no-version")
        _assert_no_body(entries[3], "missing", "no-version")
        _assert_no_body(entries[4], "retired", "pointer-retired")
        _assert_body(world, advance, entries[5])
        assert entries[5]["content"] == "advanced generation\n"
        _assert_no_body(entries[6], "stale", "pointer-advanced")
        _assert_body(world, tail, entries[7])
        for spec in (edit, retire, pinned):
            assert old[spec].decode("utf-8")[:40].encode("utf-8") not in \
                result.raw, spec
        assert result.counts["open"] > 1
        assert result.counts["sweep"] == 1
        assert world.stages() == []

        # The pointer changes while the note itself is being read: the old
        # body was already resolved, and it must not be returned.
        for change in ("advance", "retire"):
            spec = "vault-a:during-%s" % change
            world.capture(spec, "first generation of %s\n" % change)
            if change == "advance":
                result = world.read_while(
                    [spec, keep],
                    lambda: world.capture(spec, "second generation\n"))
                _assert_body(world, spec, result.entries()[0])
                assert result.entries()[0]["content"] == "second generation\n"
            else:
                result = world.read_while(
                    [spec, keep], lambda: world.retire(spec))
                _assert_no_body(result.entries()[0], "retired",
                                "pointer-retired")
            _assert_body(world, keep, result.entries()[1])
        assert world.stages() == []
    finally:
        if holder is not None:
            holder.close()
        world.close()


def test_change():
    _change_case(staged=False)
    _change_case(staged=True)


def test_vanished_during_read():
    world = _World()
    try:
        specs = world.notes(2)
        result = world.read_many(specs, actions={"vanish_at_open": 1})
        assert result.code == 1, result.err[-1500:]
        _assert_no_body(result.entries()[0], "missing", "no-version")
        _assert_body(world, specs[1], result.entries()[1])
    finally:
        world.close()


class _KB(http.server.BaseHTTPRequestHandler):
    """The kb-http wire contract, enough for one create and reads."""

    def log_message(self, *args):
        pass

    def _answer(self, status, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.server.notes[self.path] = body["content"]
        self._answer(201, {})

    def do_GET(self):  # noqa: N802
        if self.path in self.server.notes:
            self._answer(200, {"content": self.server.notes[self.path]})
        else:
            self._answer(404, {})


def test_http_target():
    world = _World()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _KB)
    server.notes = {}
    serving = threading.Thread(target=server.serve_forever, daemon=True)
    serving.start()
    try:
        token = world.root / "kb.token"
        token.write_text("fixture", encoding="utf-8")
        config_path = world.root / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["knowledge"]["targets"]["kb-a"] = {
            "kind": "kb-http", "allow_http": True, "token_file": str(token),
            "endpoint": "http://127.0.0.1:%d/api/notes" % server.server_port}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        spec = "kb-a:remote-note"
        world.capture(spec, "a note held by the endpoint\n")

        result = world.read_many([spec])
        assert result.code == 0, (result.raw, result.err[-1500:])
        entry = result.entries()[0]
        assert entry["content"] == "a note held by the endpoint\n"
        assert entry["digest"] == hashlib.sha256(
            entry["content"].encode("utf-8")).hexdigest()

        held, server.notes = server.notes, {}
        _assert_no_body(world.read_many([spec]).entries()[0],
                        "missing", "no-version")
        server.notes = held

        token.unlink()  # a configuration fault, not an absent note
        result = world.read_many([spec])
        assert result.code == 1, result.err[-1500:]
        _assert_no_body(result.entries()[0], "unavailable", "target-error")
    finally:
        server.shutdown()
        server.server_close()
        serving.join(timeout=30)
        world.close()


def test_signal_at_reopen():
    world = _World()
    holder = None
    try:
        specs = world.notes(4)
        holder = world.hold_residue()
        result = world.read_many(
            specs, actions={"touch_before_note": 2, "sigterm_at_open": 2})
        assert result.code == 1, (result.code, result.err[-1500:])
        assert result.counts["open"] == 2
        assert result.counts["read"] == 1, "a note was read after the signal"
        _assert_body(world, specs[0], result.entries()[0])
        assert _statuses(result)[1:] == [("unprocessed", "cancelled")] * 3
        assert world.stages() == []
    finally:
        if holder is not None:
            holder.close()
        world.close()


def test_signal_at_setup():
    world = _World()
    try:
        specs = world.notes(2)
        for action in ("sigterm_at_entry", "sigterm_at_setup"):
            result = world.read_many(specs, actions={action: 1})
            assert result.code == 1, (action, result.code, result.err[-1500:])
            assert _statuses(result) == [("unprocessed", "cancelled")] * 2
            assert result.counts["read"] == 0
            assert world.stages() == []
    finally:
        world.close()


def test_signal_at_write():
    world = _World()
    try:
        specs = world.notes(2)
        result = world.read_many(specs, actions={"sigterm_at_write": 1})
        assert result.code == 0, (result.code, result.err[-1500:])
        for spec, entry in zip(specs, result.entries()):
            _assert_body(world, spec, entry)
    finally:
        world.close()


def _assert_json_refusal(result: _Result) -> None:
    assert result.code == 2, (result.code, result.err[-1500:])
    assert result.reply()["ok"] is False
    assert "Traceback" not in result.err


def test_bad_config_reply():
    world = _World()
    try:
        # Unparsable JSON reads as "disabled"; a wrong key makes the config
        # load itself raise.
        (world.root / "config.json").write_text(
            json.dumps({"knowledge": {"enabled": True, "bogus": 1}}),
            encoding="utf-8")
        result = world.read_many(["vault-a:note-0"])
        assert result.raw, (result.code, result.err[-800:])
        _assert_json_refusal(result)
        assert "bogus" in result.reply()["error"]
    finally:
        world.close()


def test_bad_namespace_reply():
    world = _World()
    try:
        bad = ["user:bad name"]
        if os.name != "nt":  # Windows argv cannot carry a non-UTF-8 byte
            bad.append("user:\udcff")
        for namespace in bad:
            result = world.read_many(["vault-a:note-0"],
                                     "--namespace", namespace)
            _assert_json_refusal(result)
            assert result.counts["open"] == 0
        spec = world.notes(1)[0]
        result = world.read_many([spec], "--namespace", " user:global ")
        _assert_body(world, spec, result.entries()[0])
    finally:
        world.close()


def _statuses(result: _Result) -> list[tuple]:
    return [(e["status"], e.get("reason")) for e in result.entries()]


def _ceiling_case(world: _World, specs) -> None:
    full = world.read_many(specs, "--max-response-bytes", "100000")
    assert full.code == 0, full.err[-800:]
    exact = len(full.raw)
    again = world.read_many(specs, "--max-response-bytes", str(exact))
    assert again.code == 0 and again.raw != b"", again.raw
    assert len(again.raw) == exact

    for ceiling in (exact - 1, exact // 2):
        result = world.read_many(specs, "--max-response-bytes", str(ceiling))
        assert result.code == 1, result.err[-800:]
        assert len(result.raw) <= ceiling
        entries = result.entries()
        done = [e for e in entries if e["status"] == "ok"]
        assert 0 < len(done) < len(specs)
        assert entries[:len(done)] == done
        for spec, entry in zip(specs, done):
            _assert_body(world, spec, entry)
        for entry in entries[len(done):]:
            _assert_no_body(entry, "unprocessed", "byte-ceiling")
        assert [e["key"] for e in entries] == [s.split(":")[1] for s in specs]
        # The first body over the ceiling is the last file that is read.
        assert result.counts["read"] == len(done) + 1

    refused = world.read_many(specs, "--max-response-bytes", "64")
    assert refused.code == 2
    assert refused.reply()["code"] == "minimum_budget"
    assert refused.counts["read"] == 0
    minimum = refused.reply()["minimum_required_bytes"]
    smallest = world.read_many(specs, "--max-response-bytes", str(minimum))
    assert smallest.code == 1 and len(smallest.raw) <= minimum
    assert _statuses(smallest) == [
        ("unprocessed", "byte-ceiling")] * len(specs)


def _interrupted_case(world: _World, specs) -> None:
    for signal_name in ("sigterm", "sigint"):
        result = world.read_many(specs, actions={"3": signal_name})
        assert result.code == 1, (signal_name, result.code,
                                  result.err[-1500:])
        assert SNAPSHOT_NOTICE in result.err
        entries = result.entries()
        for spec, entry in zip(specs[:2], entries[:2]):
            _assert_body(world, spec, entry)
        for entry in entries[2:]:
            _assert_no_body(entry, "unprocessed", "cancelled")
        assert result.counts["read"] == 3
        assert world.stages() == []

    # A signal between the last note and the close still closes the handle.
    result = world.read_many(specs, actions={"at_close": len(specs)})
    assert result.code == 0, (result.code, result.err[-1500:])
    assert result.counts["raised"] == 1
    for spec, entry in zip(specs, result.entries()):
        _assert_body(world, spec, entry)
    assert world.stages() == []

    result = world.read_many(specs, actions={"3": "fail"})
    assert result.code == 1, result.err[-1500:]
    entries = result.entries()
    _assert_no_body(entries[2], "unavailable", "read-error")
    for index in (0, 1, 3, 4):
        _assert_body(world, specs[index], entries[index])
    assert "injected failure" not in result.raw.decode("utf-8")
    assert world.stages() == []

    if os.name != "nt":
        # A parent that cancels its child sends SIGTERM from outside.
        started = world.start(specs, actions={"2": "pause"})
        _wait_for_pause(started, 2)
        assert len(world.stages()) == 1
        started[0].send_signal(signal.SIGTERM)
        result = world.finish(started)
        assert result.code == 1, result.err[-1500:]
        assert _statuses(result)[1:] == [("unprocessed", "cancelled")] * 4
        assert world.stages() == []


def _stage_case(world: _World, specs) -> None:
    live = world.start(specs, actions={"2": "pause"})
    _wait_for_pause(live, 2)
    live_stages = world.stages()
    assert len(live_stages) == 1, live_stages
    # Left behind by a hard-killed reader after the live one started.
    abandoned = world.scratch / (STAGE_PREFIX + "abandoned")
    abandoned.mkdir()
    (abandoned / "store.sqlite").write_bytes(b"leftover")
    os.utime(abandoned, (time.time() - 7200, time.time() - 7200))

    try:
        for _ in range(2):
            result = world.read_many(specs)
            assert result.code == 0, result.err[-1500:]
            assert result.counts["sweep"] == 1
            assert world.stages() == live_stages
    finally:
        (live[1] / "go-2").write_text("x", encoding="utf-8")
    result = world.finish(live)
    assert result.code == 0, result.err[-1500:]
    assert world.stages() == []


def test_close():
    world = _World()
    holder = None
    try:
        specs = world.notes(5)
        _ceiling_case(world, specs)
        assert world.stages() == []
        holder = world.hold_residue()
        _interrupted_case(world, specs)
        _stage_case(world, specs)
    finally:
        if holder is not None:
            holder.close()
        world.close()


if __name__ == "__main__":
    _failed = 0
    _cases = (test_batch, test_change, test_close, test_vanished_during_read,
              test_http_target, test_signal_at_reopen, test_signal_at_setup,
              test_signal_at_write, test_bad_config_reply,
              test_bad_namespace_reply)
    for _case in _cases:
        try:
            _case()
        except Exception:  # noqa: BLE001 - report every node
            import traceback

            traceback.print_exc()
            _failed += 1
            print("FAIL %s" % _case.__name__)
        else:
            print("ok   %s" % _case.__name__)
    shutil.rmtree(_TMP, ignore_errors=True)
    print("Ran %d tests, %d failed" % (len(_cases), _failed))
    sys.exit(1 if _failed else 0)
