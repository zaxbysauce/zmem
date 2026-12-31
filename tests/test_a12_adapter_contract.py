"""Issue #709: the DeepSeek tools and the correction hook ship no refused call.

tests/fixtures/adapter_payloads.json has one row for each call. ``produce``
takes the payload from the real adapter: the DeepSeek tools run under node
with a store.py that only records its argv; the correction hook runs under
bash and leaves its operation in the queue. ``send_*`` gives that payload to
the real parser, engine and hub tool on scratch stores. Only the MCP SDK is a
stand-in, and no hub is contacted.

Run: python tests/test_a12_adapter_contract.py
"""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
SUPPORT_DIR = REPO_ROOT / "tests" / "support"
STORE_PY = SCRIPTS_DIR / "store.py"
TOOLS_MJS = REPO_ROOT / "deepseek-plugin" / "tools.mjs"
HOOK = REPO_ROOT / "hooks" / "zmem-capture-correction.sh"
TABLE = json.loads((REPO_ROOT / "tests" / "fixtures" / "adapter_payloads.json")
                   .read_text(encoding="utf-8"))
ROWS = TABLE["rows"]
HOOK_NS = "project:contract"
TOKEN = "test-709"
# The hub tool that each CLI read calls in remote mode.
HUB_TOOLS = {"recall": "recall", "search": "search", "recent": "recent",
             "list": "list_memories", "get": "get_memory"}

sys.path[:0] = [str(SUPPORT_DIR), str(SCRIPTS_DIR)]
import fake_mcp_hub  # noqa: E402
from fleet import opqueue  # noqa: E402

# Registers the adapter's tools. With a tool name it also runs that tool.
_NODE_DRIVER = """
let raw = ""; process.stdin.setEncoding("utf8");
for await (const c of process.stdin) raw += c;
const spec = JSON.parse(raw);
const { registerTools } = await import(spec.module);
const tools = {};
registerTools({ tools: { register: (t) => { tools[t.name] = t; } } });
const out = { tools: {} };
for (const [name, t] of Object.entries(tools)) {
  out.tools[name] = Object.keys(t.parameters || {});
}
if (spec.tool) {
  const result = await tools[spec.tool].execute(spec.args);
  out.error = result.isError ? result.error : null;
}
process.stdout.write(JSON.stringify(out));
"""

# Stands for store.py while a tool runs: records the argv, answers success.
_RECORDER = """import json, os, sys
argv = sys.argv[1:]
with open(os.environ["ZMEM_TEST_ARGV_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
reply = {}
if argv[0] == "ops-enqueue":
    reply = {"ok": True, "op_id": "recorded", "status": "pending"}
elif argv[0] == "ops-flush":
    reply = {"receipts": [{"op_id": "recorded", "status": "committed"}]}
print(json.dumps(reply))
"""

# store.py in remote mode, with an MCP SDK whose hub answers every tool.
_REMOTE_DRIVER = """import runpy, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fake_mcp_hub

async def handler(token, tool, arguments):
    print("HUB-CALL " + tool, file=sys.stderr)
    return {"results": [], "count": 0, "omitted": 0, "injection_risk": "none",
            "tokens_used": 0, "tokens_budget": 0, "arms": {},
            "namespace": "user:global", "memories": []}

with fake_mcp_hub.fake_client(handler):
    sys.argv = sys.argv[3:]
    runpy.run_path(sys.argv[0], run_name="__main__")
"""


# --- scratch environment -------------------------------------------------

@contextlib.contextmanager
def _sandbox():
    with tempfile.TemporaryDirectory(prefix="zmem-709-",
                                     ignore_cleanup_errors=True) as tmp:
        yield Path(tmp)


def _env(box, data="data", **extra):
    """A child environment that can reach only ``box``."""
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    for key in [k for k in env if k.startswith(("CLAUDE_PLUGIN", "ZCODE_PLUGIN"))
                or k in ("CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR")]:
        del env[key]
    data_dir = box / data
    home = box / "home"
    data_dir.mkdir(parents=True, exist_ok=True)
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home), USERPROFILE=str(home),
        ZMEM_DATA=str(data_dir), ZMEM_STORE=str(data_dir / "store.sqlite"),
        ZMEM_MODELS_DIR=str(box / "no-models"), ZMEM_MODEL_AUTODOWNLOAD="0",
        PYTHONUTF8="1", GIT_TERMINAL_PROMPT="0",
        # The launcher and the hook call a bare "python".
        PATH=str(Path(sys.executable).parent) + os.pathsep
        + env.get("PATH", ""))
    env.update(extra)
    return env


def _run(argv, env, stdin=""):
    return subprocess.run(
        argv, input=stdin, capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, cwd=str(REPO_ROOT), timeout=120, check=False)


def _store(env, argv, stdin=""):
    """The real CLI. A usage error or a failure is an assertion error."""
    done = _run([sys.executable, "-X", "utf8", str(STORE_PY), *argv], env, stdin)
    assert done.returncode == 0, "store.py %s: exit %d: %s" % (
        argv, done.returncode, done.stderr[-800:])
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise AssertionError("store.py %s: no JSON: %r %s" % (
            argv, done.stdout[:300], done.stderr[-500:]))


def _apply(env, ops):
    return _store(env, ["apply-ops", "--in", "-", "--json"],
                  "".join(json.dumps(op) + "\n" for op in ops))["receipts"]


def _seed(env):
    receipt = _apply(env, [{"op_id": "seed", "op": "add",
                            "args": dict(TABLE["seed"], signal="user")}])[0]
    assert receipt["status"] == "committed", receipt
    return receipt["canonical_id"]


# --- produce: the payload comes from the adapter ---------------------------

def _node():
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is missing: DeepSeek tools cannot run")
    return node


def _bash():
    from test_recall_hook_behavior import _resolve_bash
    bash = _resolve_bash()
    if not bash:
        raise unittest.SkipTest("bash is missing: the correction hook cannot run")
    return bash


def _drive(env, tool=None, args=None):
    done = _run([_node(), "--input-type=module", "-e", _NODE_DRIVER], env,
                json.dumps({"module": TOOLS_MJS.as_uri(), "tool": tool,
                            "args": args}))
    assert done.returncode == 0, done.stderr[-1500:]
    return json.loads(done.stdout)


def _adapter_tools():
    """{tool name: declared parameters}, as the adapter registers them."""
    with _sandbox() as box:
        return _drive(_env(box))["tools"]


def _produce_tool(row, box, seed_id):
    root = box / "recorder"
    scripts = root / "skills" / "memory" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "store.py").write_text(_RECORDER, encoding="utf-8")
    log = box / "argv.jsonl"
    args = {key: seed_id if value == "$SEED_ID" else value
            for key, value in row["args"].items()}
    out = _drive(_env(box, "producer", ZMEM_ROOT=str(root),
                      ZMEM_TEST_ARGV_LOG=str(log)), row["tool"], args)
    assert out["error"] is None, out["error"]
    assert log.exists(), "the tool made no store.py call"
    return {"argv": [json.loads(line) for line in
                     log.read_text(encoding="utf-8").splitlines()]}


def _produce_hook(row, box, seed_id):
    env = _env(box, "producer", ZMEM_ROOT=str(REPO_ROOT),
               ZMEM_REMOTE_URL="http://hub.invalid/mcp",
               ZMEM_NAMESPACE=HOOK_NS, ZMEM_SESSION="session-709",
               ZMEM_HOST="claude")
    done = _run([_bash(), str(HOOK)], env,
                json.dumps({"prompt": row["prompt"]}))
    assert done.returncode == 0, done.stderr
    queue = opqueue.queue_path("local", env)
    lines = (queue.read_text(encoding="utf-8").splitlines()
             if queue.exists() else [])
    # The hook exits 0 when it fails, so an empty queue is the failure.
    assert len(lines) == 1, "the hook queued %d operations: %s %s" % (
        len(lines), done.stdout, done.stderr)
    entry = json.loads(lines[0])
    return {"ops": [{key: entry[key] for key in ("op_id", "op", "args")}]}


def produce(row, box, seed_id):
    producer = {"deepseek": _produce_tool,
                "correction-hook": _produce_hook}[row["adapter"]]
    return producer(row, box, seed_id)


# --- send: the payload meets the real parser and engine --------------------

def _is_write(payload):
    return "ops" in payload or payload["argv"][0][0] == "ops-enqueue"


def _check_write(row, receipts, store, seed_id):
    assert len(receipts) == 1, "expected one receipt: %s" % receipts
    receipt = receipts[0]
    assert receipt["status"] == "committed", "refused receipt: %s" % receipt
    conn = sqlite3.connect(store)
    conn.row_factory = sqlite3.Row
    try:
        found = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM memory")}
    finally:
        conn.close()
    expect = row["expect"]
    stored = found[receipt["canonical_id"]]
    for column, value in expect.get("row", {}).items():
        assert stored[column] == value, "%s is %r, not %r" % (
            column, stored[column], value)
    if expect.get("retired"):
        assert found[seed_id]["superseded_at"], "the target is still live"


def send_local(row, payload, env, seed_id):
    """The parser, then for a write the engine, on this machine's store."""
    if "ops" in payload:
        receipts = _apply(env, payload["ops"])
    elif _is_write(payload):
        names = [argv[0] for argv in payload["argv"]]
        assert names == ["ops-enqueue", "ops-flush"], names
        enqueued = _store(env, payload["argv"][0])
        flushed = _store(env, payload["argv"][1])
        assert flushed["ok"], flushed
        receipts = flushed["receipts"]
        assert [r["op_id"] for r in receipts] == [enqueued["op_id"]], receipts
    else:
        assert len(payload["argv"]) == 1, payload
        result = _store(env, payload["argv"][0])
        wanted = row["expect"].get("contains")
        assert not wanted or wanted in json.dumps(result), (
            "%r is not in %s" % (wanted, json.dumps(result)[:500]))
        return
    _check_write(row, receipts, env["ZMEM_STORE"], seed_id)


def send_hub(row, payload, box, seed_id):
    """A queued write, flushed by the real client to the real hub tool."""
    client = _env(box, "client")
    if "ops" in payload:
        for op in payload["ops"]:
            opqueue.enqueue("local", op["op"], op["args"], env=client)
    else:
        _store(client, payload["argv"][0])
    # fake_hub runs in this process: keep its home inside the sandbox too.
    home = str(box / "home")
    with mock.patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
        with fake_mcp_hub.fake_hub(box / "hub", TOKEN) as hub:
            opqueue.flush("local", hub.http(), client)
            entries = [json.loads(line) for line in opqueue.queue_path(
                "local", client).read_text(encoding="utf-8").splitlines()]
            receipts = [entry.get("receipt") or {"status": entry["status"]}
                        for entry in entries]
            _check_write(row, receipts, str(hub.store), seed_id)


def send_remote_read(payload, box):
    """A read in remote mode: the CLI must accept it and call the hub."""
    env = _env(box, "remote", ZMEM_REMOTE_URL="http://hub.invalid/mcp",
               ZMEM_MCP_TOKEN=TOKEN)
    del env["ZMEM_STORE"]  # remote mode refuses a local store
    argv = payload["argv"][0]
    done = _run([sys.executable, "-X", "utf8", "-c", _REMOTE_DRIVER,
                 str(SUPPORT_DIR), str(SCRIPTS_DIR), str(STORE_PY), *argv], env)
    wanted = "HUB-CALL " + HUB_TOOLS[argv[0]]
    assert done.returncode == 0 and wanted in done.stderr.splitlines(), (
        "remote mode refused %s or made no %s: exit %d: %s" % (
            argv, wanted, done.returncode, done.stderr[-800:]))


def run_row(row, tamper=None):
    """Produce one row's payload and send it everywhere that it can go."""
    with _sandbox() as box:
        env = _env(box)
        seed_id = _seed(env)
        # The hub starts from the same store as the local leg.
        (box / "hub").mkdir()
        with contextlib.closing(sqlite3.connect(env["ZMEM_STORE"])) as source:
            with contextlib.closing(sqlite3.connect(
                    box / "hub" / "store.sqlite")) as target:
                source.backup(target)
        payload = produce(row, box, seed_id)
        if tamper:
            tamper(payload)
        send_local(row, payload, env, seed_id)
        if _is_write(payload):
            send_hub(row, payload, box, seed_id)
        else:
            send_remote_read(payload, box)


def table_problems(tools, rows):
    """What the table lacks, or names that the adapter no longer has."""
    problems = []
    mine = [row for row in rows if row["adapter"] == "deepseek"]
    for name, params in sorted(tools.items()):
        covering = [row for row in mine if row["tool"] == name]
        if not covering:
            problems.append("tool %s has no row" % name)
        elif not any(row.get("excluded") for row in covering):
            unused = set(params) - {key for row in covering
                                    for key in row["args"]}
            if unused:
                problems.append("tool %s: no row passes %s"
                                % (name, sorted(unused)))
    problems += ["row %s names the unknown tool %s" % (row["id"], row["tool"])
                 for row in mine if row["tool"] not in tools]
    return problems


def _row(row_id):
    return copy.deepcopy(next(row for row in ROWS if row["id"] == row_id))


def _failure(row, tamper=None):
    try:
        run_row(row, tamper)
    except AssertionError as exc:
        return str(exc)
    raise AssertionError("the runner accepted row %s" % row["id"])


# --- tests ------------------------------------------------------------------

def test_every_row():
    assert {row["adapter"] for row in ROWS} == {"deepseek", "correction-hook"}
    failures, skipped = [], []
    for row in ROWS:
        if row.get("excluded"):
            continue
        try:
            run_row(row)
        except unittest.SkipTest as exc:
            skipped.append("%s (%s)" % (row["id"], exc))
        except Exception as exc:  # one report that names every bad row
            failures.append("%s: %s" % (row["id"], exc))
    assert not failures, "\n".join(failures)
    if skipped:
        raise unittest.SkipTest("rows not run: " + "; ".join(skipped))


def test_table_is_complete():
    tools = _adapter_tools()
    assert tools, "the adapter registered no tool"
    assert len({row["id"] for row in ROWS}) == len(ROWS), "row ids repeat"
    for row in ROWS:
        if "excluded" in row:
            assert str(row["excluded"]).strip(), "%s: no reason" % row["id"]
    problems = table_problems(tools, ROWS)
    assert not problems, "; ".join(problems)


def test_completeness_check_names_the_gap():
    tools = _adapter_tools()
    assert table_problems(dict(tools, zmem_new_tool=[]), ROWS) == [
        "tool zmem_new_tool has no row"]
    without_get = [row for row in ROWS if row.get("tool") != "zmem_get"]
    assert table_problems(tools, without_get) == ["tool zmem_get has no row"]
    grown = dict(tools, zmem_get=["id", "as_of"])
    assert table_problems(grown, ROWS) == [
        "tool zmem_get: no row passes ['as_of']"]


def test_runner_detects_a_bad_flag():
    def add_flag(payload):
        payload["argv"][0].append("--no-such-flag")

    message = _failure(_row("search"), add_flag)
    assert "exit 2" in message, message
    assert "unrecognized arguments: --no-such-flag" in message, message


def test_runner_detects_a_flag_refused_in_remote_mode():
    with _sandbox() as box:
        try:
            send_remote_read(
                {"argv": [["search", "--text", "x", "--exact", "--json"]]}, box)
        except AssertionError as exc:
            assert "--exact is not supported in remote mode" in str(exc), exc
        else:
            raise AssertionError("the remote leg accepted a refused flag")


def test_runner_detects_a_refused_op():
    def bad_type(payload):
        payload["ops"][0]["args"]["type"] = "explicit"  # issue #698

    message = _failure(_row("correction-explicit"), bad_type)
    assert "refused receipt" in message and "invalid_type" in message, message


def test_runner_detects_a_refused_tool_call():
    row = _row("invalidate")
    del row["args"]["reason"]
    message = _failure(row)
    assert "store_refused" in message, message


if __name__ == "__main__":
    _tests = [(name, test) for name, test in list(globals().items())
              if name.startswith("test_") and callable(test)]
    _failed = _skipped = 0
    for _name, _test in _tests:
        try:
            _test()
            print("ok", _name, flush=True)
        except unittest.SkipTest as exc:
            _skipped += 1
            print("SKIP", _name, exc, flush=True)
        except Exception:
            _failed += 1
            print("FAIL", _name, flush=True)
            traceback.print_exc()
    print("Ran %d tests" % (len(_tests) - _skipped))
    print("failed=%d skipped=%d" % (_failed, _skipped))
    # A CI runner has node and bash, so a skip there is a hole, not a pass.
    _hole = _skipped and os.environ.get("GITHUB_ACTIONS") == "true"
    sys.exit(1 if _failed or _hole else 0)
