"""Issue #713: no "queued" receipt for a write that the hub can never accept.

A PostgreSQL hub has no ``apply_ops`` tool, so nothing can leave the client's
write queue. The CLI runs as a real child process here. Only the ``mcp``
client package is replaced: it answers ``hello`` from a file and logs each
call.

    python -X utf8 -m pytest -q tests/test_a12_postgres_hub_writes.py
"""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import asyncio
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support import a12_hub as a12  # noqa: E402

if str(a12.SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(a12.SCRIPTS_DIR))
from fleet import opqueue, transport  # noqa: E402
from storelib import remote_gate  # noqa: E402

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

# The child keeps normal Python startup and the real CLI entry point. Observe
# requests because Windows chmod cannot establish the POSIX mode contract.
_CACHE_MODE_OBSERVER = r"""
import json
import os
from pathlib import Path
import runpy
import sys

receipt, cache = map(Path, sys.argv[1:3])

def observe(event, args):
    if event != "os.chmod":
        return
    name, mode, _ = args
    if isinstance(name, int):
        return
    path = Path(os.path.abspath(os.fsdecode(name)))
    is_temporary = path.parent == cache.parent and path.name.startswith(cache.name + ".tmp.")
    if path == cache.parent or path == cache or is_temporary:
        with receipt.open("a", encoding="utf-8") as target:
            target.write(json.dumps([str(path), mode]) + "\n")

sys.addaudithook(observe)
sys.argv = sys.argv[3:]
sys.path[0] = os.path.dirname(sys.argv[0])
runpy.run_path(sys.argv[0], run_name="__main__")
"""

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

    def __init__(self, root, hello, *, observe_cache_modes=False):
        # Observe the canonical cache paths used by queue custody.
        root = Path(root).resolve(strict=True)
        self.cache_mode_log = root / "cache-modes.jsonl" if observe_cache_modes else None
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
        if self.cache_mode_log is None:
            return a12.run_store(self.env, *command)
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-c", _CACHE_MODE_OBSERVER,
             str(self.cache_mode_log), str(self.cache()), str(a12.STORE_PY), *command],
            env=self.env, input="", capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)

    def queued(self):
        return [json.loads(line) for path in self.data.rglob("ops-*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()]

    def calls(self):
        if not self._calls.exists():
            return []
        return self._calls.read_text(encoding="utf-8").splitlines()

    def cache(self):
        return self.data / "queue" / "hub-tools.json"


def _tokens(root):
    tokens = Path(root) / "tokens.json"
    a12.write_map(tokens, {a12.TOKEN: a12.entry()})
    return tokens


def _hub_hello(root, *, postgres):
    """What the hub code answers. Only the SDK around it is replaced."""
    with a12.hub(root, str(_tokens(root)), postgres=postgres) as hub:
        assert ("apply_ops" in hub.tools) is (postgres is None)
        return asyncio.run(hub.tools["hello"]())


def _postgres_hello(root):
    return _hub_hello(root, postgres=object())


_SDK_HELLO = """
import asyncio, json, sys
sys.path[:0] = sys.argv[1:]
import mcp_server
server = mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)
answer = asyncio.run(server._tool_manager.call_tool("hello", {}, context=None))
print(json.dumps(answer))
"""


def _sqlite_hello_of_the_real_sdk(root):
    data = Path(root) / "hub-data"
    data.mkdir()
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _SDK_HELLO, str(a12.SERVER_DIR),
         str(a12.SCRIPTS_DIR)],
        env=a12.clean_env(
            root, ZMEM_HOME=a12.REPO_ROOT, ZMEM_STORE=data / "store.sqlite",
            ZMEM_DATA=data, ZMEM_MCP_TOKENS_FILE=_tokens(root)),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120)
    assert result.returncode == 0, result.stderr[-1500:]
    return json.loads(result.stdout.splitlines()[-1])


def _assert_offered(root, hello):
    client = Client(root, hello)
    _assert_queued(client, WRITES["update"], 1)
    cached = json.loads(client.cache().read_text(encoding="utf-8"))
    assert cached["apply_ops"] is True, cached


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


def _auto_capture(client, source, **extra):
    """Run either real capture process against the same SDK as the CLI."""
    prompt = "no, use bun not npm for installs in this project from now on"
    env = dict(client.env, ZMEM_NAMESPACE=a12.NAMESPACE, ZMEM_SESSION="auto",
               ZMEM_CAPTURE_FEEDBACK="1")
    env.update(extra)
    if source == "hook":
        from test_recall_hook_behavior import _resolve_bash
        bash = _resolve_bash()
        assert bash, "the correction hook needs bash"
        command = [bash, str(a12.REPO_ROOT / "hooks/zmem-capture-correction.sh")]
        payload = {"prompt": prompt}
    else:
        command = [sys.executable, "-X", "utf8",
                   str(a12.REPO_ROOT / "hooks/lib/zmem-capture-entry.py")]
        payload = {"kind": "correction", "text": prompt, "namespace": env["ZMEM_NAMESPACE"],
                   "session": "auto"}
    result = subprocess.run(command, env=env, input=json.dumps(payload),
                            capture_output=True, text=True, encoding="utf-8", timeout=12)
    assert result.returncode == 0, result.stderr[-600:]
    if source == "hook":
        envelope = re.fullmatch(r"<<<ZMEM_JSON>>>(.*)<<<END>>>", result.stdout.strip())
        assert envelope, result.stdout
        return json.loads(envelope[1])
    return json.loads(result.stdout or "{}")


def test_correction_hook_refuses_an_unsupported_hub():
    with a12.scratch() as root:
        client = Client(root, _postgres_hello(root))
        result = _auto_capture(client, "hook", ZMEM_CAPTURE_FEEDBACK="0")
        assert "apply_ops" in result.get("additionalContext", ""), result
        assert not client.queued(), "the hook left an undeliverable write"
        assert client.calls() == ["hello"]


def test_deepseek_capture_refuses_an_unsupported_hub():
    with a12.scratch() as root:
        client = Client(root, _postgres_hello(root))
        result = _auto_capture(client, "deepseek")
        assert result.get("ok") is False and result.get("retryable") is False, result
        assert result["reason"] == "hub_missing_apply_ops", result
        assert "apply_ops" in result["hint"] and "status" not in result
        assert not client.queued(), "DeepSeek left an undeliverable write"
        _assert_refused(client, "update", WRITES["update"])
        assert client.calls() == ["hello"], "the CLI and capture must share the answer"


def test_capture_reuses_the_hub_answer_across_hooks():
    with a12.scratch() as root:
        client = Client(root, SQLITE_HELLO)
        result = _auto_capture(client, "hook")
        assert "queued for the hub" in result["additionalContext"], result
        client.answer("down")
        result = _auto_capture(client, "deepseek")
        assert result["ok"] and result["status"] == "pending", result
        assert len(client.queued()) == 2
        assert client.calls() == ["hello"]


def test_invalid_namespace_is_refused_before_asking_the_hub():
    with a12.scratch() as root:
        client = Client(root, _without_apply_ops())
        name = "project:ghp_" + "a1B2c3D4e5" * 4  # synthetic, as in #698
        hook = _auto_capture(client, "hook", ZMEM_NAMESPACE=name)
        assert "namespace" in hook["additionalContext"] and name not in str(hook)
        ds = _auto_capture(client, "deepseek", ZMEM_NAMESPACE=name)
        assert ds["reason"] == "namespace_secret_like" and name not in str(ds)
        assert not client.calls() and not client.queued()


def test_capture_opt_out_does_not_probe_or_queue():
    with a12.scratch() as root:
        client = Client(root, SQLITE_HELLO)
        for source in ("hook", "deepseek"):
            assert not _auto_capture(client, source, ZMEM_CAPTURE_MODE="off")
        assert not client.calls() and not client.queued()


def test_a_slow_hub_does_not_block_auto_capture():
    """Unknown capabilities preserve offline writes within the hook watchdog."""
    for source in ("hook", "deepseek"):
        with a12.scratch() as root:
            client = Client(root, "slow")
            result = _auto_capture(client, source)
            assert client.calls() == ["hello"], "a cold capture must ask the hub"
            assert [row["status"] for row in client.queued()] == ["pending"], result
            if source == "hook":
                assert "queued for the hub" in result["additionalContext"], result
            else:
                assert result["ok"] and result["status"] == "pending", result


def test_unsupported_write_is_refused():
    """#713 AC1."""
    with a12.scratch() as root:
        client = Client(root, _postgres_hello(root))
        for name, command in WRITES.items():
            _assert_refused(client, name, command)


def test_offline_write_still_queues():
    """#713 AC2: an unreachable hub does not refuse a write."""
    with a12.scratch() as root:
        client = Client(root, "down")
        for count, command in enumerate(WRITES.values(), 1):
            result = client.run(command)
            assert result.returncode == 0, result.stderr[-600:]
            receipt = json.loads(result.stdout)
            assert receipt["ok"] is True and receipt["result"] == "queued"
            assert [row["status"] for row in client.queued()] == (
                ["pending"] * count)


def test_a_sqlite_hub_offers_the_tool():
    with a12.scratch() as root:
        _assert_offered(root, _hub_hello(root, postgres=None))


def test_a_sqlite_hub_with_the_real_sdk_offers_the_tool():
    if importlib.util.find_spec("mcp") is None:
        raise unittest.SkipTest("the 'mcp' package is not installed")
    with a12.scratch() as root:
        _assert_offered(root, _sqlite_hello_of_the_real_sdk(root))


def test_a_refusal_keeps_the_queue_folder_private():
    windows = os.name == "nt"
    with a12.scratch() as root:
        client = Client(root, _without_apply_ops(), observe_cache_modes=windows)
        _assert_refused(client, "update", WRITES["update"])
        cache = client.cache()
        if windows:
            log = client.cache_mode_log
            lines = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
            requests = [(Path(path), mode) for path, mode in map(json.loads, lines)]
            assert len(requests) == 3, ("CACHE_MODE_REQUESTS", requests)
            temporary, mode = requests[1]
            assert (requests[0] == (cache.parent, 0o700)
                    and temporary.parent == cache.parent
                    and re.fullmatch(r"hub-tools\.json\.tmp\.[0-9a-f]{8}", temporary.name)
                    and mode == 0o600
                    and requests[2] == (cache, 0o600)), ("CACHE_MODE_REQUESTS", requests)
            assert not list(cache.parent.glob(cache.name + ".tmp.*")), "CACHE_TEMP_LEFTOVER"
            cached = json.loads(cache.read_text(encoding="utf-8"))
            assert cached["apply_ops"] is False
            assert cached["hub"] == hashlib.sha256(
                client.env["ZMEM_REMOTE_URL"].encode("utf-8")).hexdigest()
            assert client.calls() == ["hello"]
            assert client.queued() == []
        else:
            modes = [path.stat().st_mode & 0o777
                     for path in (client.cache().parent, client.cache())]
            assert modes == [0o700, 0o600], [oct(mode) for mode in modes]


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
        damaged = [json.dumps({**cached, **change}) for change in (
            {"asked_at": 10 ** 400}, {"asked_at": None}, {"apply_ops": []})]
        for count, text in enumerate(
                ("{half", "[]", "[" * 5000, *damaged), 4):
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


def _ask_with_a_fake_clock(root, import_s, import_ends):
    """Ask once. Return the answer, the time limit of the SDK import, and the
    time limit plus the grace of each ``hello``."""
    clock = SimpleNamespace(now=100.0)
    joins, waits = [], []

    class Import:
        def __init__(self, target, daemon):
            assert daemon, "a blocked import would hold the process"

        def start(self):
            pass

        def join(self, timeout=None):
            joins.append(timeout)
            clock.now += import_s

        def is_alive(self):
            return not import_ends

    class Executor:
        def run(self, operation, deadline_s):
            waits.append((deadline_s, operation.cancel_grace_s))
            return SQLITE_HELLO

    url = "http://hub.invalid/mcp"
    hub = transport.McpHttp(url=url, token=a12.TOKEN, executor=Executor(),
                            deadline_s=60.0)
    env = a12.clean_env(root, ZMEM_DATA=root, ZMEM_REMOTE_URL=url)
    with patch.dict(os.environ, env, clear=True), patch.multiple(
            remote_gate,
            _import_fleet=lambda: (opqueue, transport),
            _hub=lambda _transport: hub,
            threading=SimpleNamespace(Thread=Import),
            time=SimpleNamespace(monotonic=lambda: clock.now,
                                 time=time.time)):
        return remote_gate._hub_offers_apply_ops(), joins, waits


def test_the_question_has_one_budget_of_three_seconds():
    """docs/FLEET.md: at most 3 seconds, SDK import and hub call together."""
    for import_s, import_ends, expected in (
            (0.0, True, (True, [3.0], [(3.0, 0.0)])),
            (1.25, True, (True, [3.0], [(1.75, 0.0)])),
            (3.0, True, (None, [3.0], [])),
            (3.0, False, (None, [3.0], []))):
        with a12.scratch() as root:
            result = _ask_with_a_fake_clock(root, import_s, import_ends)
            assert result == expected, (import_s, import_ends, result)


def test_a_slow_hub_does_not_hold_a_write():
    """End to end. The wide limit only catches a hang on a slow machine. The
    test above pins the budget."""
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
