"""Issue #713: no "queued" receipt for a write that the hub can never accept.

A PostgreSQL hub has no ``apply_ops`` tool, so nothing can leave the client's
write queue. The CLI runs as a real child process here. Only the ``mcp``
client package is replaced: it answers ``hello`` from a file and logs each
call.

    python -X utf8 -m pytest -q tests/test_a12_postgres_hub_writes.py
"""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import a12_hub as a12  # noqa: E402

_FAKE_CLIENT = '''
import asyncio, json, os
from types import SimpleNamespace

class ClientSession:
    def __init__(self, *_args):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self, *_exc):
        return False
    async def initialize(self):
        pass
    async def call_tool(self, tool, arguments):
        with open(os.environ["A12_CALLS"], "a", encoding="utf-8") as log:
            log.write(tool + "\\n")
        with open(os.environ["A12_HELLO"], encoding="utf-8") as source:
            answer = json.load(source)
        if answer == "down":
            raise ConnectionRefusedError("a12: the hub is down")
        if answer == "slow":
            await asyncio.sleep(60)
        return SimpleNamespace(isError=False, content=[
            SimpleNamespace(text=json.dumps(answer))])
'''
_FAKE_STREAM = '''
class streamablehttp_client:
    def __init__(self, *_args, **_kwargs):
        pass
    async def __aenter__(self):
        return None, None, None
    async def __aexit__(self, *_exc):
        return False
'''

WRITES = {
    "update": ("update", "--id", "row-1", "--content", "a12 new text"),
    "supersede": ("supersede", "--id", "row-1", "--reason", "a12"),
    "invalidate": ("invalidate", "--id", "row-1", "--reason", "a12"),
}
ADD = ("add", "--namespace", a12.NAMESPACE, "--type", "fact",
       "--content", "a12 new note")
OPS_ENQUEUE = ("ops-enqueue", "--op", "add", "--json", "--args", json.dumps(
    {"type": "fact", "content": "a12 tool note", "namespace": a12.NAMESPACE}))
SQLITE_HELLO = {"protocol": 1, "capabilities": ["apply-ops"],
                "operations": {"hello": {}, "apply_ops": {}}}


class Client:
    """The CLI in remote mode, against a hub that gives one fixed answer."""

    def __init__(self, root, hello):
        root = Path(root)
        package = root / "fake-sdk" / "mcp"
        (package / "client").mkdir(parents=True)
        (package / "__init__.py").write_text(_FAKE_CLIENT, encoding="utf-8")
        (package / "client" / "__init__.py").write_text("", encoding="utf-8")
        (package / "client" / "streamable_http.py").write_text(
            _FAKE_STREAM, encoding="utf-8")
        self.data = root / "client"
        self._hello, self._calls = root / "hello.json", root / "calls.log"
        self.env = a12.clean_env(
            root, ZMEM_DATA=self.data, ZMEM_REMOTE_URL="http://hub.invalid/mcp",
            ZMEM_MCP_TOKEN=a12.TOKEN, PYTHONPATH=root / "fake-sdk",
            A12_HELLO=self._hello, A12_CALLS=self._calls)
        self.answer(hello)

    def answer(self, hello):
        self._hello.write_text(json.dumps(hello), encoding="utf-8")

    def run(self, command):
        return a12.run_store(self.env, *command)

    def queued(self):
        return [json.loads(line) for path in self.data.rglob("ops-*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()]

    def calls(self):
        if not self._calls.exists():
            return []
        return self._calls.read_text(encoding="utf-8").splitlines()

    def cache(self):
        return self.data / "queue" / "hub-tools.json"


def _postgres_hello(root):
    """What the real hub answers when its authority is PostgreSQL."""
    tokens = Path(root) / "tokens.json"
    a12.write_map(tokens, {a12.TOKEN: a12.entry()})
    with a12.hub(root, str(tokens), postgres=object()) as hub:
        assert "apply_ops" not in hub.tools
        return asyncio.run(hub.tools["hello"]())


def _assert_refused(client, name, command):
    result = client.run(command)
    assert result.returncode != 0 and not client.queued(), (
        "%s: exit %d, %d op(s) queued, stdout %s" % (
            name, result.returncode, len(client.queued()),
            result.stdout.strip()[:400]))
    assert "apply_ops" in result.stderr, (name, result.stderr[-400:])
    assert "queued\"" not in result.stdout, result.stdout


def _assert_queued(client, command, count):
    result = client.run(command)
    assert result.returncode == 0, result.stderr[-600:]
    assert len(client.queued()) == count, client.queued()


def test_unsupported_write_is_refused():
    """#713 AC1."""
    with a12.scratch() as root:
        client = Client(root, _postgres_hello(root))
        for name, command in WRITES.items():
            _assert_refused(client, name, command)


def test_offline_write_still_queues():
    """#713 AC2: an unreachable hub neither refuses nor delays a write."""
    with a12.scratch() as root:
        client = Client(root, "down")
        for count, command in enumerate(WRITES.values(), 1):
            result = client.run(command)
            assert result.returncode == 0, result.stderr[-600:]
            receipt = json.loads(result.stdout)
            assert receipt["ok"] is True and receipt["result"] == "queued"
            assert [row["status"] for row in client.queued()] == (
                ["pending"] * count)


def test_add_and_ops_enqueue_are_refused():
    with a12.scratch() as root:
        client = Client(root, _postgres_hello(root))
        _assert_refused(client, "add", ADD)
        _assert_refused(client, "ops-enqueue", OPS_ENQUEUE)


def test_the_answer_is_cached():
    """One question for many writes, for each of the three answers."""
    for hello in (SQLITE_HELLO, _without_apply_ops(), "down"):
        with a12.scratch() as root:
            client = Client(root, hello)
            for command in (*WRITES.values(), ADD, OPS_ENQUEUE):
                client.run(command)
            assert client.calls() == ["hello"], (hello, client.calls())


def _without_apply_ops():
    return {"protocol": 1, "capabilities": ["authority:postgresql"],
            "operations": {"hello": {}}}


def test_the_cached_answer_ends():
    """Another hub, an old answer, a clock that went back, a damaged file."""
    with a12.scratch() as root:
        client = Client(root, _without_apply_ops())
        _assert_refused(client, "update", WRITES["update"])
        client.answer(SQLITE_HELLO)
        _assert_refused(client, "update", WRITES["update"])

        client.env["ZMEM_REMOTE_URL"] = "http://other.invalid/mcp"
        _assert_queued(client, WRITES["update"], 1)
        assert len(client.calls()) == 2
        for count, shift in enumerate((-7 * 86400, 86400), 2):
            cached = json.loads(client.cache().read_text(encoding="utf-8"))
            cached["asked_at"] = time.time() + shift
            client.cache().write_text(json.dumps(cached), encoding="utf-8")
            _assert_queued(client, WRITES["update"], count)
            assert len(client.calls()) == count + 1
        for count, text in enumerate(("{half", "[]", "[" * 5000), 4):
            client.cache().write_text(text, encoding="utf-8")
            _assert_queued(client, WRITES["update"], count)
            assert len(client.calls()) == count + 1


def test_an_old_refusal_does_not_block_an_offline_write():
    with a12.scratch() as root:
        client = Client(root, _without_apply_ops())
        _assert_refused(client, "update", WRITES["update"])
        cached = json.loads(client.cache().read_text(encoding="utf-8"))
        cached["asked_at"] -= 86400
        client.cache().write_text(json.dumps(cached), encoding="utf-8")
        client.answer("down")
        _assert_queued(client, WRITES["update"], 1)


def test_a_slow_hub_does_not_hold_a_write():
    with a12.scratch() as root:
        client = Client(root, "slow")
        started = time.monotonic()
        _assert_queued(client, WRITES["update"], 1)
        assert time.monotonic() - started < 25, "the question has no limit"
        assert client.calls() == ["hello"], "the hub was never asked"


def test_strange_answers_mean_unknown():
    """Only a well-formed tool list can refuse a write."""
    for hello in ({"ok": False, "reason": "denied"}, {"operations": []},
                  {"operations": {}}, {"operations": {"apply_ops": {}}},
                  {"capabilities": "apply-ops"}, [], None, "text"):
        with a12.scratch() as root:
            _assert_queued(Client(root, hello), WRITES["update"], 1)


def test_capabilities_decide_for_a_hub_without_operations():
    for capabilities, refused in ((["authority:postgresql"], True),
                                  (["apply-ops"], False)):
        with a12.scratch() as root:
            client = Client(root, {"capabilities": capabilities})
            if refused:
                _assert_refused(client, "update", WRITES["update"])
            else:
                _assert_queued(client, WRITES["update"], 1)


def test_hub_text_stays_out_of_the_terminal_and_the_cache():
    hostile = "\x1b]0;a12-hostile\x07" + "x" * 50_000
    with a12.scratch() as root:
        client = Client(root, {
            "operations": {"hello": {}, hostile: {"text": hostile}},
            "capabilities": [hostile], "zmem_version": hostile})
        result = client.run(WRITES["update"])
        assert result.returncode != 0 and not client.queued()
        cache = client.cache().read_text(encoding="utf-8")
        for text in (result.stdout, result.stderr, cache):
            assert "a12-hostile" not in text and len(text) < 1000
        assert "hub.invalid" not in cache


if __name__ == "__main__":
    sys.exit(a12.run_module(globals()))
