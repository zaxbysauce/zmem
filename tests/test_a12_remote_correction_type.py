"""Issue #698: a correction typed in remote mode is stored on the hub.

The real capture hook runs under bash. The real queue, flush, ``apply_ops``
tool, engine and store then handle what it queued. Only the MCP SDK is a
stand-in (tests/support/fake_mcp_hub.py).

Run: python tests/test_a12_remote_correction_type.py
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
HOOK = REPO_ROOT / "hooks" / "zmem-capture-correction.sh"
LAUNCHER = REPO_ROOT / "hooks" / "zmem-launch.js"
DEEPSEEK_ENTRY = REPO_ROOT / "hooks" / "lib" / "zmem-capture-entry.py"
RETAIN_DRIVER = REPO_ROOT / "hooks" / "lib" / "zmem-retain-process.py"
HERMES_HOOK = REPO_ROOT / "hermes-plugin" / "hooks" / "zmem-hermes-reflect.py"
TRAINING_ENTRY = REPO_ROOT / "hooks" / "lib" / "zmem-training-capture.py"
OLD_STORE = REPO_ROOT / "tests" / "fixtures" / "hermes" / "old_store.py"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-698-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
from fleet import opqueue  # noqa: E402

NS = "project:correction698"
SESSION = "session-698"
PLAIN = "no, use bun not npm for installs in this project from now on"
REMEMBER = "remember: always run the linter before you push a branch"
# The queue file name writes "ghp_" as "ghp__", so look for the body alone.
TOKEN_BODY = "a1B2c3D4e5" * 4
TOKEN_NS = "project:ghp_" + TOKEN_BODY
# The answer of a retain run that read one turn and queued one message.
RETAINED = {"count": 1, "ok": True, "files_seen": 1, "turns_parsed": 1,
            "lines_skipped": 0}
# These have capital letters, which a resolved namespace does not.
AKIA = "AKIA" + "A1B2C3D4" * 2
JWT = "eyJ" + "a1B2c3D4e5" * 4 + "." + "Z9y8X7w6V5"
GOVERNANCE = {"ZMEM_CAPTURE_CONSENT_SCOPE": "local",
              "ZMEM_CAPTURE_CONTENT_LICENSE": "internal",
              "ZMEM_CAPTURE_REDACTION_POLICY_VERSION": "1"}


def _bash():
    from test_recall_hook_behavior import _resolve_bash
    bash = _resolve_bash()
    assert bash, "no bash available to run the capture hook"
    return bash


# No git child may ask for a password, read a credential helper or hang. Nothing
# here contacts a remote: the resolver only reads the URL of "origin".
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "echo",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


def _client_env(data_dir, **extra):
    data_dir.mkdir(parents=True, exist_ok=True)
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    env.update({
        "ZMEM_DATA": str(data_dir),
        "ZMEM_REMOTE_URL": "http://hub.invalid/mcp",
        "ZMEM_NAMESPACE": NS,
        "ZMEM_SESSION": SESSION,
        "ZMEM_HOST": "claude",
        "PYTHONUTF8": "1",
        **GIT_ENV,
    })
    env.update(extra)
    return env


def _run_hook(env, prompt):
    done = subprocess.run(
        [_bash(), str(HOOK)], input=json.dumps({"prompt": prompt}),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout + done.stderr


def _run_launcher(env, prompt, cwd, hook="capture-correction", **payload):
    """The registered hook command, as a host runs it."""
    node = shutil.which("node")
    assert node, "no node available to run the launcher"
    done = subprocess.run(
        [node, str(LAUNCHER), hook],
        input=json.dumps({"prompt": prompt, "session_id": SESSION,
                          "cwd": str(cwd), **payload}),
        capture_output=True, text=True, encoding="utf-8",
        env=dict(env, ZMEM_BASH_PATH=_bash()), cwd=str(cwd), timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


def _run_python(env, args, text=""):
    return subprocess.run(
        [sys.executable, *map(str, args)], input=text, capture_output=True,
        text=True, encoding="utf-8", env=env, timeout=120)


def _project(root):
    """A git checkout without a remote, so its namespace is its path."""
    project = root / "checkout"
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(project)], check=True, timeout=60,
                   env={**os.environ, **GIT_ENV, "GIT_TERMINAL_PROMPT": "0"})
    return project


def _files_with(root, value):
    return [path.name for path in root.rglob("*") if path.is_file()
            and value.encode("utf-8") in path.read_bytes()]


def _traces(root, value):
    """Files that hold ``value`` in their name or in their content."""
    return sorted({path.name for path in root.rglob("*")
                   if value in path.name} | set(_files_with(root, value)))


def _traces_any_case(root, value):
    """``_traces`` for a value that host.py can write in lower case."""
    value, found = value.lower(), []
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        try:
            data = path.read_bytes() if path.is_file() else b""
        except FileNotFoundError:  # a temporary file of a detached child
            continue
        if value in name.lower() or value.encode() in data.lower():
            found.append(name)
    return found


def _retained(client):
    """The messages in every local review queue."""
    return [item["message"] for path in client.glob("queue/*.json")
            if path.name != "hub-tools.json"  # the kept answer of the hub
            for item in json.loads(path.read_text(encoding="utf-8"))]


def _local(env):
    return {k: v for k, v in env.items() if k != "ZMEM_REMOTE_URL"}


# Runs store.py without the function that checks a namespace.
_NO_CHECK = (
    "import runpy, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import redaction\n"
    "del redaction.namespace_has_credential\n"
    "sys.argv = sys.argv[2:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n")


def _run_driver(env, namespace):
    done = _run_python(dict(env, ZMEM_AUTO_RETAIN="1"), [
        RETAIN_DRIVER, "--host", "claude", "--session", SESSION,
        "--namespace", namespace, "--transcript", "-"], json.dumps({
            "type": "user", "uuid": "u-1", "timestamp": "2026-10-01T00:00:00Z",
            "message": {"content": REMEMBER}}))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout), done.stderr


def _queued(env):
    path = opqueue.queue_path("local", env)
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines()]


def _rows(store):
    if not Path(store).exists():
        return []
    conn = sqlite3.connect(store)
    try:
        return conn.execute(
            "SELECT type, content, tags, namespace, signal, taint "
            "FROM memory ORDER BY rowid").fetchall()
    finally:
        conn.close()


def _case(name):
    root = Path(tempfile.mkdtemp(prefix=name + "-", dir=_SCRATCH))
    return root / "client", root / "hub"


def test_hook_payload_commits():
    client, hub_dir = _case("commit")
    env = _client_env(client)
    _run_hook(env, PLAIN)
    _run_hook(env, REMEMBER)
    assert len(_queued(env)) == 2, _queued(env)

    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        result = opqueue.flush("local", hub.http(), env)
        outcomes = [(entry["status"], entry.get("receipt", {}).get("error"))
                    for entry in _queued(env)]
        assert outcomes == [("committed", None)] * 2, (outcomes, result)
        rows = _rows(hub.store)
    assert [row[1] for row in rows] == [PLAIN, REMEMBER], rows
    for row in rows:
        assert row[0] == "lesson", row
        assert row[3:] == (NS, "user", "untrusted_tool"), row


def test_detector_class_is_kept():
    client, hub_dir = _case("class")
    env = _client_env(client)
    _run_hook(env, PLAIN)
    _run_hook(env, REMEMBER)
    tags = [entry["args"].get("tags") for entry in _queued(env)]
    assert tags == ["correction-auto", "correction-explicit"], tags

    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        stored = [row[2] for row in _rows(hub.store)]
    assert len(stored) == 2, stored
    assert "correction-auto" in stored[0], stored
    assert "correction-explicit" in stored[1], stored


def test_refused_entry_does_not_block_a_repeat():
    client, hub_dir = _case("repeat")
    env = _client_env(client)
    _run_hook(env, PLAIN)
    first = _queued(env)[0]
    # The state that an older client left behind.
    opqueue.mark_receipts("local", [{
        "op_id": first["op_id"], "status": "rejected",
        "error": "invalid_type"}], env)

    _run_hook(env, PLAIN)
    entries = _queued(env)
    assert [entry["status"] for entry in entries] == ["rejected", "pending"], (
        entries)
    assert entries[1]["op_id"] != first["op_id"]

    # A pending entry still absorbs a repeat, and so does an applied one.
    _run_hook(env, PLAIN)
    assert len(_queued(env)) == 2
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        assert [entry["status"] for entry in _queued(env)] == [
            "rejected", "committed"], _queued(env)
        _run_hook(env, PLAIN)
        assert len(_queued(env)) == 2
        assert len(_rows(hub.store)) == 1


def _make_older(env):
    """The shape that the older hook queued: the class as the type, no tag."""
    entries = _queued(env)
    for entry in entries:
        entry["args"]["type"] = entry["args"].pop("tags").split("-", 1)[1]
    opqueue.queue_path("local", env).write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8")


def test_opt_out_keeps_an_older_entry_refused():
    for extra in ({"ZMEM_CAPTURE": "0"}, {"ZMEM_CAPTURE": " 0 "},
                  {"ZMEM_CAPTURE_MODE": "off"},
                  {"ZMEM_CAPTURE_MODE": " OFF "}):
        client, hub_dir = _case("older-off")
        env = _client_env(client)
        _run_hook(env, PLAIN)
        _make_older(env)
        with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
            # The second flush has no opt-out: a refused entry is not sent again.
            for flush_env in (dict(env, **extra), env):
                opqueue.flush("local", hub.http(), flush_env)
                outcomes = [(entry["status"], entry["receipt"].get("error"))
                            for entry in _queued(env)]
                assert outcomes == [("rejected", "invalid_type")], (
                    extra, outcomes)
                assert _rows(hub.store) == [], extra


def test_entry_from_an_older_client_is_stored():
    client, hub_dir = _case("older")
    env = _client_env(client)
    _run_hook(env, PLAIN)
    _run_hook(env, REMEMBER)
    _make_older(env)
    _run_hook(env, PLAIN)
    assert len(_queued(env)) == 2, _queued(env)

    # Not from the hook, or with a masked name: the hub still refuses these.
    masked = "project:[REDACTED_PATH]"
    for namespace, signal in ((NS, "none"), (masked, "user")):
        opqueue.enqueue("local", "capture", {
            "content": "refused text " + signal, "namespace": namespace,
            "type": "auto", "signal": signal}, env=env)
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        outcomes = [(entry["status"], entry.get("receipt", {}).get("error"))
                    for entry in _queued(env)]
        rows = _rows(hub.store)
    assert outcomes == [("committed", None)] * 2 + [
        ("rejected", "invalid_type")] * 2, outcomes
    assert [row[:2] for row in rows] == [
        ("lesson", PLAIN), ("lesson", REMEMBER)], rows
    assert "correction-auto" in rows[0][2], rows
    assert "correction-explicit" in rows[1][2], rows


def test_text_with_terminal_codes_is_kept():
    texts = (r"remember: use \033[0m to reset the color",
             "remember: keep the speed limit at [10m/s] here")
    client, hub_dir = _case("bytes")
    env = _client_env(client)
    for text in texts:
        _run_hook(env, text)
        opqueue.enqueue("local", "add", {
            "content": "written " + text, "namespace": NS + "-add",
            "type": "fact"}, env=env)
    expected = [start + text for text in texts for start in ("", "written ")]
    assert [entry["args"]["content"] for entry in _queued(env)] == expected
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        assert [row[1] for row in _rows(hub.store)] == expected


def test_only_refused_states_reopen_a_dedup_key():
    client, _hub_dir = _case("states")
    env = _client_env(client)
    expected = {"pending": False, "committed": False, "duplicate": False,
                "rejected": True, "blocked": True}
    for status, reopened in expected.items():
        for key_name in ("dedup_key", "legacy_dedup_key"):
            key = status + "-" + key_name
            args = {"content": key, "namespace": NS, "type": "lesson"}
            first = opqueue.enqueue("local", "capture", args, env=env,
                                    dedup_key=key)
            if status != "pending":
                opqueue.mark_receipts("local", [{
                    "op_id": first["op_id"], "status": status}], env)
            again = opqueue.enqueue("local", "capture", args, env=env,
                                    **{key_name: key})
            assert (again["op_id"] != first["op_id"]) is reopened, (
                status, key_name)


def test_secret_never_reaches_disk_or_hub():
    secret = "ghp_" + "a1B2c3D4e5" * 4
    prompt = "remember: the deploy token for this project is " + secret
    for mode in ("", "auto", "reviewed", "manual"):
        client, hub_dir = _case("secret")
        extra = {"ZMEM_CAPTURE_MODE": mode} if mode else {}
        env = _client_env(client, ZMEM_CAPTURE_FEEDBACK="1", **extra)
        output = _run_hook(env, prompt)
        entries = _queued(env)
        assert len(entries) == 1, (mode, entries)
        # Control: the text was captured, and the marker replaced the value.
        assert "[REDACTED_SECRET]" in entries[0]["args"]["content"], entries

        sent = []
        with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
            http = hub.http()
            real_apply = http.apply_ops

            def apply_ops(ops, **kwargs):
                sent.append(json.dumps(ops))
                return real_apply(ops, **kwargs)

            http.apply_ops = apply_ops
            opqueue.flush("local", http, env)
            assert _queued(env)[0]["status"] == "committed", _queued(env)
            assert "[REDACTED_SECRET]" in _rows(hub.store)[0][1], mode
        assert "queued for the hub" in output, output
        assert sent and secret not in "".join(sent), mode
        assert secret not in output, mode
        for root in (client, hub_dir):
            for path in root.rglob("*"):
                if path.is_file():
                    assert secret.encode("ascii") not in path.read_bytes(), (
                        mode, path.name)


def test_namespace_is_stored_as_the_client_named_it():
    names = (
        "project:c:/work/alpha", "project:d:/clients/beta",
        "project:/opt/work/alpha", "project:/var/lib/beta",
        "project:github.com/northwindtraders/inventoryreconciliation",
        "project:git.example.test/" + "a1b2c3d4" * 5 + "/" + "0f" * 16,
        "user:global", NS,
    )
    client, hub_dir = _case("namespace")
    env = _client_env(client)
    for name in names:
        opqueue.enqueue("local", "capture", {
            "content": PLAIN, "namespace": name, "type": "lesson"}, env=env)
    assert [entry["args"]["namespace"] for entry in _queued(env)] == list(names)
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        assert [entry["status"] for entry in _queued(env)] == [
            "committed"] * len(names), _queued(env)
        assert [row[3] for row in _rows(hub.store)] == list(names)


def test_launcher_project_path_reaches_the_hub():
    import host
    client, hub_dir = _case("launcher")
    env = _client_env(client)
    project = _project(client.parent)
    expected = host.resolve_namespace(project, write_cache=False)
    assert expected.startswith("project:") and "/" in expected, expected
    _run_launcher(env, PLAIN, project)
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        assert [row[3] for row in _rows(hub.store)] == [expected], _queued(env)


def test_deepseek_capture_keeps_the_namespace():
    client, _hub_dir = _case("deepseek")
    env = _client_env(client)
    done = _run_python(env, [DEEPSEEK_ENTRY], json.dumps({
        "kind": "correction", "text": REMEMBER, "session": SESSION,
        "namespace": "project:c:/work/alpha"}))
    assert json.loads(done.stdout)["ok"] is True, done.stdout + done.stderr
    assert [entry["args"]["namespace"] for entry in _queued(env)] == [
        "project:c:/work/alpha"]


def test_credential_in_a_namespace_is_refused_and_not_written():
    secret = "ghp_" + "a1B2c3D4e5" * 4
    for name in ("project:" + secret,
                 "project:https://deploy:" + secret + "@git.example.test/x"):
        client, _hub_dir = _case("refused")
        env = _client_env(client)
        entry = opqueue.enqueue("local", "capture", {
            "content": PLAIN, "namespace": name, "type": "lesson"}, env=env)
        assert entry["status"] == "rejected", entry
        assert entry["error"] == "namespace_secret_like", entry
        assert secret not in json.dumps(entry)

        # Every producer says so, and none falls back to a raw local copy.
        output = _run_hook(dict(env, ZMEM_NAMESPACE=name), PLAIN)
        assert "correction was not captured" in output, output
        assert "add --namespace" in output and secret not in output, output
        done = _run_python(env, [DEEPSEEK_ENTRY], json.dumps({
            "kind": "correction", "text": REMEMBER, "session": SESSION,
            "namespace": name}))
        answer = json.loads(done.stdout)
        assert "ZMEM_NAMESPACE" in answer.pop("hint", ""), done.stdout
        assert answer == {"ok": False, "retryable": False,
                          "reason": "namespace_secret_like"}, answer
        for command in (
                ["add", "--namespace", name, "--content", PLAIN,
                 "--type", "lesson"],
                ["ops-enqueue", "--op", "capture", "--args", json.dumps(
                    {"content": PLAIN, "namespace": name})]):
            done = _run_python(env, [SCRIPTS_DIR / "store.py", *command])
            assert done.returncode == 2, (command[0], done.stdout, done.stderr)
            assert "credential" in done.stderr, done.stderr
            assert "another namespace" in done.stderr, done.stderr
            assert '"ok": true' not in done.stdout, done.stdout
            assert secret not in done.stdout + done.stderr
        answer, error = _run_driver(env, name)
        assert answer == {"count": 0, "ok": False,
                          "reason": "namespace_secret_like"}, answer
        assert "namespace_secret_like" in error, error
        assert TOKEN_BODY not in error, error
        log = (client / "zmem-retain.log").read_text(encoding="utf-8")
        assert "namespace_secret_like" in log, log
        assert _queued(env) == [] and _retained(client) == []
        assert _files_with(client, secret) == []
        assert _traces(client, TOKEN_BODY) == []


# Above 4 MiB. Three bytes for each character, because masking takes longer for
# more characters. It still fits in the queue file (10 MiB).
LARGE = REMEMBER + (" " + "\u4e2d" * 20) * 69_000 + " end of the note"


def test_a_large_correction_that_evicts_an_item_names_both():
    """Issue #772 item 66: the local queue was full."""
    client, _hub_dir = _case("too-large-full")
    env = _client_env(client)
    _run_hook(_local(env), PLAIN)
    [path] = client.glob("queue/*.json")
    [item] = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps([
        {**item, "id": f"old-{i}", "dedup_key": f"key-{i}", "type": "auto",
         "explicit_correction": False,
         "timestamp": f"2026-10-01T00:{i // 60:02}:{i % 60:02}Z"}
        for i in range(100)]), encoding="utf-8")
    output = _run_hook(env, LARGE)
    assert "too large to send to the hub" in output, output[:400]
    assert "kept in the local correction queue" in output, output[:400]
    assert "evicted queue item old-0" in output, output[:400]
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert len(kept) == 100, len(kept)
    assert [i["id"] for i in kept[:-1]] == [f"old-{i}" for i in range(1, 100)]
    assert kept[-1]["message"].endswith(" end of the note")


def test_a_correction_that_is_too_large_is_not_lost_silently():
    """Issue #772 item 66: the hub would refuse it, so it is not queued."""
    large = LARGE
    client, _hub_dir = _case("too-large")
    env = _client_env(client)
    # This hook keeps the text in the local queue, and says so.
    output = _run_hook(env, large)
    assert "too large" in output, output[:400]
    assert "local correction queue" in output, output[:400]
    assert _queued(env) == [], len(_queued(env))
    kept = _files_with(client, " end of the note")
    assert len(kept) == 1, kept

    client, _hub_dir = _case("too-large-entry")
    env = _client_env(client)
    done = _run_python(env, [DEEPSEEK_ENTRY], json.dumps({
        "kind": "correction", "text": large, "session": SESSION,
        "namespace": NS}))
    answer = json.loads(done.stdout)
    hint = answer.pop("hint", "")
    assert answer == {"ok": False, "retryable": False,
                      "reason": "operation_too_large"}, answer
    assert "too large" in hint and "ZMEM_NAMESPACE" not in hint, hint
    assert _queued(env) == [], len(_queued(env))
    # Another correction still goes through.
    _run_hook(env, PLAIN)
    assert len(_queued(env)) == 1, _queued(env)


def test_retention_refusal_is_for_a_credential_in_remote_mode_only():
    client, _hub_dir = _case("retain-normal")
    answer, _error = _run_driver(_client_env(client), NS)
    assert answer == RETAINED, answer
    assert _retained(client) == [REMEMBER]
    # Local mode keeps its behavior: the local queue holds the name.
    client, _hub_dir = _case("retain-local")
    answer, _error = _run_driver(_local(_client_env(client)), TOKEN_NS)
    assert answer == RETAINED, answer
    assert _retained(client) == [REMEMBER]
    assert len(_traces(client, TOKEN_BODY)) == 1, _traces(client, TOKEN_BODY)


def test_retention_queues_nothing_when_the_check_cannot_run():
    row = json.dumps({
        "evidence_id": "e-1", "text": REMEMBER, "session": SESSION,
        "timestamp": "2026-10-01T00:00:00Z", "namespace": NS,
        "host": "claude"})
    for remote, expected in ((True, {"count": 0, "ok": False}),
                             (False, RETAINED)):
        client, _hub_dir = _case("retain-closed")
        env = _client_env(client, ZMEM_AUTO_RETAIN="1")
        done = _run_python(env if remote else _local(env), [
            "-c", _NO_CHECK, SCRIPTS_DIR, SCRIPTS_DIR / "store.py", "retain",
            "--input", "-", "--namespace", NS, "--session", SESSION,
            "--host", "claude"], row)
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout) == expected, (remote, done.stdout)
        assert _retained(client) == ([] if remote else [REMEMBER]), remote


def test_hermes_hook_retention_refuses_the_credential():
    url = "http://127.0.0.1:9/mcp"
    for extra, namespace, count in (
            ({"ZMEM_REMOTE_URL": url}, TOKEN_NS, 0),
            ({"ZMEM_MCP_URL": url}, TOKEN_NS, 0),
            ({"ZMEM_REMOTE_URL": url}, NS, 1),
            ({"ZMEM_MCP_URL": url}, NS, 1),
            ({}, TOKEN_NS, 1)):
        client, _hub_dir = _case("retain-hermes")
        # The live correction capture of this hook is another lane.
        env = dict(_local(_client_env(client)), ZMEM_AUTO_RETAIN="1",
                   ZMEM_NAMESPACE=namespace, ZMEM_HERMES_CORRECTIONS="0",
                   ZMEM_INJECT="0", ZMEM_MCP_TIMEOUT="30", **extra)
        done = _run_python(env, [HERMES_HOOK], json.dumps(
            {"session_id": SESSION, "user_message": REMEMBER}))
        assert done.returncode == 0, done.stderr
        assert _retained(client) == [REMEMBER] * count, (extra, done.stderr)
        if not count:
            assert "namespace_secret_like" in done.stderr, done.stderr
            assert TOKEN_BODY not in done.stdout + done.stderr
            assert _traces(client, TOKEN_BODY) == [], (
                extra, _traces(client, TOKEN_BODY))


def test_hermes_live_capture_refuses_the_credential():
    remote = {"ZMEM_REMOTE_URL": "http://127.0.0.1:9/mcp"}
    mcp = {"ZMEM_MCP_URL": "http://127.0.0.1:9/mcp"}
    for extra, namespace, count in (
            (remote, TOKEN_NS, 0), (mcp, TOKEN_NS, 0),
            ({"ZMEM_HERMES_MODE": "mcp"}, TOKEN_NS, 0),
            # Both capture lanes and the delivery after them.
            (dict(remote, ZMEM_AUTO_RETAIN="1", ZMEM_INJECT="1"), TOKEN_NS, 0),
            (dict(mcp, ZMEM_AUTO_RETAIN="1", ZMEM_INJECT="1"), TOKEN_NS, 0),
            (remote, NS, 1), (mcp, NS, 1), ({}, TOKEN_NS, 1)):
        client, _hub_dir = _case("live-hermes")
        env = dict(_local(_client_env(client)), ZMEM_AUTO_RETAIN="0",
                   ZMEM_NAMESPACE=namespace, ZMEM_INJECT="0",
                   ZMEM_MCP_TIMEOUT="30")
        env.update(extra)
        done = _run_python(env, [HERMES_HOOK], json.dumps(
            {"session_id": SESSION, "user_message": PLAIN}))
        assert done.returncode == 0, done.stderr
        assert _retained(client) == [PLAIN] * count, (extra, done.stderr)
        # The marker says "queued", so a refusal must not leave one.
        assert len(list(client.rglob("*.corr"))) == count, extra
        assert ("hermes: namespace_secret_like" in done.stderr) == (
            not count), (extra, done.stderr)
        if not count:
            assert TOKEN_BODY not in done.stdout + done.stderr
            assert _traces(client, TOKEN_BODY) == [], (
                extra, _traces(client, TOKEN_BODY))


def test_hermes_live_capture_queues_nothing_when_the_check_cannot_run():
    for remote in (True, False):
        client, _hub_dir = _case("live-closed")
        env = _client_env(client)
        done = _run_python(env if remote else _local(env), [
            "-c", _NO_CHECK, SCRIPTS_DIR, SCRIPTS_DIR / "store.py",
            "hermes-reflect", "--json"], json.dumps(
                {"namespace": NS, "session_id": SESSION,
                 "user_message": PLAIN}))
        assert done.returncode == 0, done.stderr
        assert json.loads(done.stdout)["correction_captured"] is not remote
        assert _retained(client) == ([] if remote else [PLAIN]), remote


def test_correction_hook_fallback_does_not_store_a_credential():
    """The op queue can fail before it checks the namespace."""
    plugin = _SCRATCH / "broken-plugin"
    scripts = plugin / "skills" / "memory" / "scripts"
    shutil.copytree(SCRIPTS_DIR, scripts,
                    ignore=shutil.ignore_patterns("__pycache__"))
    (scripts / "fleet" / "opqueue.py").write_text(
        "raise ImportError('broken')\n", encoding="utf-8")

    def run(namespace):
        client, _hub_dir = _case("fallback")
        output = _run_hook(_client_env(
            client, ZMEM_ROOT=str(plugin), ZMEM_NAMESPACE=namespace), PLAIN)
        return client, output

    client, output = run(NS)
    assert _retained(client) == [PLAIN], output
    client, output = run(TOKEN_NS)
    assert "looks like a credential" in output, output
    assert TOKEN_BODY not in output, output
    assert _retained(client) == [] and _traces(client, TOKEN_BODY) == []
    # Without the check no name is safe to store.
    with (scripts / "redaction.py").open("a", encoding="utf-8") as handle:
        handle.write("\n\ndel namespace_has_credential\n")
    client, output = run(NS)
    assert "correction was not captured" in output, output
    assert _retained(client) == [], output


def _run_plugin(root, env, script):
    """Load the real DeepSeek plugin in Node and run ``script`` on it."""
    stub, loader = root / "dsh-stub.mjs", root / "loader.mjs"
    stub.write_text("export function createUserMessage(init) { return init; }\n",
                    encoding="utf-8")
    loader.write_text(
        "export async function resolve(s, c, n) {\n"
        "  return s === '@deepseek-ai/dsh-llm'\n"
        "    ? {url: process.env.DSH_STUB, shortCircuit: true} : n(s, c); }\n",
        encoding="utf-8")
    node = shutil.which("node")
    assert node, "no node available to run the plugin"
    done = subprocess.run(
        [node, "--experimental-loader", loader.as_uri(), "--input-type=module",
         "-e", script, (REPO_ROOT / "deepseek-plugin/index.mjs").as_uri()],
        capture_output=True, text=True, encoding="utf-8",
        env=dict(env, DSH_STUB=stub.as_uri(),
                 ZMEM_DEEPSEEK_STATE=str(root / "state.json")),
        cwd=str(root), timeout=180)
    assert done.returncode == 0, done.stderr
    return done


def test_deepseek_plugin_reports_the_refusal():
    secret = "ghp_" + "a1B2c3D4e5" * 4
    client, _hub_dir = _case("plugin")
    root = client.parent
    script = """
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); },
             tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const state = globalThis.__zmemDsPluginState;
const seen = [];
const settle = async () => {
  const until = Date.now() + 15000;
  while (!state.lastCaptureResult && Date.now() < until)
    await new Promise(r => setTimeout(r, 50));
  seen.push(state.lastCaptureResult);
  state.lastCaptureResult = null;
};
for (const id of ['one', 'one', 'two']) {
  const agent = {id};
  await handlers['agent/pre-step'][0]({agent, messages: []}, async () => ({
    kind: 'enter', messages: [{source: {kind: 'user'}, content: [
      {type: 'text', text: 'No, always use the project setting.'}]}]}));
  await settle();
  handlers['tools/result'][0]({agent}, {
    isError: true, error: {message: 'connection refused'}});
  await settle();
}
console.log(JSON.stringify(seen));
"""
    env = _client_env(client, ZMEM_NAMESPACE="project:" + secret)
    done = _run_plugin(root, env, script)
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert len(seen) == 6, seen
    for result in seen:
        assert result and result["ok"] is False, seen
        assert result["retryable"] is False, seen
        assert result["reason"] == "namespace_secret_like", seen
        assert "ZMEM_NAMESPACE" in result["hint"], seen
    lines = [line for line in done.stderr.splitlines()
             if "namespace_secret_like" in line]
    assert len(lines) == 2, done.stderr
    assert "session=one" in lines[0] and "session=two" in lines[1], lines
    assert secret not in done.stdout + done.stderr
    leaked = _files_with(root, secret)
    assert leaked == [], leaked


def test_deepseek_plugin_reports_a_correction_that_is_too_large():
    """Issue #772 item 66."""
    client, _hub_dir = _case("plugin-too-large")
    done = _run_plugin(client.parent, _client_env(client), r"""
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); },
             tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const state = globalThis.__zmemDsPluginState;
const text = 'No, always use the project setting.'
  + (' ' + '\u4e2d'.repeat(20)).repeat(69000);
for (const turn of [1, 2]) {
  state.lastCaptureResult = null;
  await handlers['agent/pre-step'][0]({agent: {id: 'one'}, messages: []},
    async () => ({kind: 'enter', messages: [{source: {kind: 'user'},
      content: [{type: 'text', text}]}]}));
  const until = Date.now() + 30000;
  while (!state.lastCaptureResult && Date.now() < until)
    await new Promise(r => setTimeout(r, 50));
}
console.log(JSON.stringify(state.lastCaptureResult));
""")
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result and result["reason"] == "operation_too_large", result
    assert result["retryable"] is False, result
    lines = [line for line in done.stderr.splitlines()
             if "capture refused" in line]
    assert len(lines) == 1 and "too large" in lines[0], done.stderr[-400:]
    assert "ZMEM_NAMESPACE" not in lines[0], lines


_TWO_STOPS = """
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); },
             tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
const events = [{type: 'user/message', seq: 1, time: 1792852455208,
  data: {source: {kind: 'user'}, content: [
    {type: 'text', text: 'remember: use staged deploys'}]}}];
const agent = {id: 'one', session: {header: {}, ownEvents: () => events}};
for (const turn of [1, 2])
  await handlers['agent/turn-stopping'][0]({agent, turn});
"""


def test_deepseek_turn_stop_retention_refuses_the_credential():
    refused = {"ok": False, "count": 0, "reason": "namespace_secret_like"}
    for remote, namespace, expected in (
            (True, TOKEN_NS, refused), (True, NS, RETAINED),
            (False, TOKEN_NS, RETAINED)):
        client, _hub_dir = _case("retain-plugin")
        root = client.parent
        env = _client_env(client, ZMEM_NAMESPACE=namespace,
                          ZMEM_AUTO_RETAIN="1", ZMEM_HOST="deepseek")
        done = _run_plugin(root, env if remote else _local(env), _TWO_STOPS)
        state_text = (root / "state.json").read_text(encoding="utf-8")
        assert json.loads(state_text)["lastRetainResult"] == expected, (
            state_text)
        assert TOKEN_BODY not in state_text + done.stdout + done.stderr
        lines = [line for line in done.stderr.splitlines()
                 if "namespace_secret_like" in line]
        if expected is refused:
            assert len(lines) == 1 and "session=one" in lines[0], done.stderr
            assert _retained(client) == []
            assert _traces(root, TOKEN_BODY) == [], _traces(root, TOKEN_BODY)
        else:
            assert lines == [], done.stderr
            assert _retained(client) == ["remember: use staged deploys"]


_ONE_STEP = """
const handlers = {};
const ctx = {on: (n, f) => { (handlers[n] ??= []).push(f); },
             tools: {register: () => {}}};
const m = await import(process.argv[1]);
await m.plugin(ctx);
await handlers['agent/pre-step'][0]({agent: {id: 'one'}, messages: []},
  async () => ({kind: 'enter', messages: []}));
"""


def test_deepseek_state_file_hides_a_credential_without_a_refusal():
    # Capture is off, so no refusal comes back that could trigger the mask.
    token, password = "ghp_" + "a1B2c3D4e5" * 4, "Zq8" + "Lw2Rt9"
    url = "project:https://deploy:%s@git.example.test/x"
    for name, secret, shown in (
            ("project:" + token, token, "project:[REDACTED_SECRET]"),
            (url % password, password, url % "[REDACTED_SECRET]"),
            ("project:c:/work/alpha", None, "project:c:/work/alpha")):
        client, _hub_dir = _case("state")
        root = client.parent
        _run_plugin(root, _client_env(
            client, ZMEM_NAMESPACE=name, ZMEM_CAPTURE="0"), _ONE_STEP)
        state = json.loads((root / "state.json").read_text(encoding="utf-8"))
        assert state["sessions"]["one"]["namespace"] == shown, state["sessions"]
        leaked = _files_with(root, secret) if secret else []
        assert leaked == [], (shown, leaked)


def test_deepseek_state_file_hides_a_token_cut_by_the_reason_limit():
    client, _hub_dir = _case("reason")
    root = client.parent
    scripts = root / "backend" / "skills" / "memory" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "store.py").write_text(
        "import os, sys\n"
        "sys.stderr.write('x' * 280 + os.environ['ZMEM_NAMESPACE'])\n"
        "sys.exit(3)\n", encoding="utf-8")
    _run_plugin(root, _client_env(
        client, ZMEM_NAMESPACE="project:ghp_" + "a1B2c3D4e5" * 4,
        ZMEM_CAPTURE="0", ZMEM_ROOT=str(root / "backend")), _ONE_STEP)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert "x" * 280 in state["reason"], state["reason"]
    leaked = _files_with(root, "ghp_a1B2")
    assert leaked == [], leaked


def test_deepseek_mask_covers_the_shapes_that_the_queue_refuses():
    from redaction import has_credential_shape
    run = "a1B2c3D4e5"
    secrets = [
        ("api_key=", run), ("db_pass: ", run), ("pass=", run),
        ("Bearer ", run * 2), ("", "ghs_" + run * 4),
        ("", "github_pat_" + run * 3), ("", "xoxb-" + run * 2),
        ("", "sk-ant-" + run * 3), ("", "sk-proj-" + run * 3),
        ("", "sk-" + run * 3), ("", "AKIA" + "A1B2C3D4" * 2),
        ("", "AIza" + run * 3 + "a1B2c"),
        ("", "eyJ" + run * 4 + "." + run * 2),
        ("", "-----BEGIN RSA PRIVATE " + "KEY-----\n" + run),
        ("sshpass -p ", run), ("--password=", "a1B2"), ("mysql -p", run),
        ("https://deploy:", run + "@git.example.test"),
    ]
    # A bare "pass=" counts only at the start of a line.
    names = [(label if label == "pass=" else "project:" + label) + value
             for label, value in secrets]
    plain = ["user:global", NS, "project:c:/work/alpha",
             "project:github.com/northwindtraders/inventoryreconciliation",
             "project:git.example.test/" + "a1b2c3d4" * 5 + "/" + "0f" * 16]
    node = shutil.which("node")
    assert node, "no node available to run the mask"
    done = subprocess.run(
        [node, "--input-type=module", "-e",
         "const m = await import(process.argv[1]);"
         "console.log(JSON.stringify("
         "JSON.parse(process.argv[2]).map((name) => m.maskSecrets(name))));",
         (REPO_ROOT / "deepseek-plugin/state.mjs").as_uri(),
         json.dumps(names + plain)],
        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    masked = json.loads(done.stdout)
    for name, (label, value), result in zip(names, secrets, masked):
        assert has_credential_shape(name), label
        head = value.split("\n")[0].split("@")[0]
        assert head not in result and "[REDACTED_SECRET]" in result, (
            label, result)
    assert masked[len(names):] == plain, masked[len(names):]
    assert not any(has_credential_shape(name) for name in plain)


def _mask(texts, function="maskSecrets"):
    node = shutil.which("node")
    assert node, "no node available to run the mask"
    done = subprocess.run(
        [node, "--input-type=module", "-e",
         "const m = await import(process.argv[1]);"
         "const {readFileSync} = await import('node:fs');"
         "console.log(JSON.stringify("
         "JSON.parse(readFileSync(0, 'utf8')).map((t) => m.%s(t))));" % function,
         (REPO_ROOT / "deepseek-plugin/state.mjs").as_uri()],
        input=json.dumps(texts), capture_output=True, text=True,
        encoding="utf-8", timeout=20)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_namespace_is_checked_in_any_case():
    from redaction import (
        has_credential_shape, namespace_has_credential, redact_training_text)
    run = "a1B2c3D4e5"
    tokens = ["ghp_" + run * 4, "github_pat_" + run * 3, "xoxb-" + run * 2,
              "sk-ant-" + run * 3, "sk-" + run * 3, AKIA,
              "AIza" + run * 3 + "a1B2c", JWT]
    names = []
    for token in tokens:
        for form in (token, token.lower(), token.upper(),
                     token.replace("_", "%5F"), token.lower().replace("_", "%5f")):
            names += ["project:github.com/acme/" + form, "project:c:/work/" + form]
    assert [name for name in names if not namespace_has_credential(name)] == []
    for name, masked in zip(names, _mask(names, "maskNamespace")):
        assert "[REDACTED_SECRET]" in masked, (name, masked)
        assert run.lower() not in masked.lower(), (name, masked)
        assert AKIA[4:].lower() not in masked.lower(), (name, masked)
    # Ordinary names, some with the start of a token.
    plain = ["", "user:global", NS, "project:c:/work/alpha",
             "project:github.com/akiabara/akia-booking-platform",
             "project:github.com/acme/akia" + "a" * 15,
             "project:github.com/acme/akia" + "a" * 17,
             "project:github.com/acme/aiza-customer-dashboard",
             "project:github.com/eyjafjallajokull/eyjolfur.github.io",
             "project:github.com/acme/ghp_import",
             "project:github.com/acme/100%25-coverage",
             "project:git.example.test/" + "a1b2c3d4" * 5]
    assert [name for name in plain if namespace_has_credential(name)] == []
    assert _mask(plain, "maskNamespace") == plain
    # In a text the real case still decides.
    for token in (AKIA.lower(), JWT.lower()):
        assert not has_credential_shape("see " + token), token
    assert redact_training_text("see " + AKIA.lower()) == (
        "see " + AKIA.lower(), 0)


def test_launcher_refuses_a_token_in_the_git_remote():
    """The namespace comes from the resolver, not from ZMEM_NAMESPACE."""
    def session(name, repository):
        client, _hub_dir = _case(name)
        env = _client_env(client, ZMEM_AUTO_RETAIN="1", **GOVERNANCE)
        del env["ZMEM_NAMESPACE"]
        project = _project(client.parent)
        subprocess.run(
            ["git", "-C", str(project), "remote", "add", "origin",
             "https://github.com/acme/%s.git" % repository],
            check=True, timeout=60,
            env={**os.environ, **GIT_ENV, "GIT_TERMINAL_PROMPT": "0"})
        transcript = client.parent / "transcript.jsonl"
        transcript.write_text(json.dumps({
            "type": "user", "uuid": "u-1", "timestamp": "2026-10-01T00:00:00Z",
            "message": {"role": "user", "content": REMEMBER}}) + "\n"
            + json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
                 "content": "no rule for the target"}]}}) + "\n",
            encoding="utf-8")
        output = ""
        for hook in ("session-start", "recall", "capture-correction",
                     "reflect", "subagent-reflect", "session-end"):
            extra = {"agent_id": "a1", "agent_transcript_path": str(
                transcript)} if hook == "subagent-reflect" else {}
            answer = _run_launcher(env, PLAIN, project, hook,
                                   transcript_path=str(transcript), **extra)
            output += answer if hook == "capture-correction" else ""
        return client, env, output

    def refused_reports(client):
        log = client / "broker-log.jsonl"
        rows = [json.loads(line) for line in log.read_text(
            encoding="utf-8").splitlines()] if log.exists() else []
        return [row["event"] for row in rows
                if row["reason"] == "namespace_secret_like"]

    for token in ("ghp_" + TOKEN_BODY, AKIA, JWT):
        client, env, output = session("remote-token", token)
        assert refused_reports(client) == ["Stop", "SubagentStop"], token[:4]
        body = re.split("ghp_|AKIA|eyJ", token)[1].split(".")[0]
        assert "looks like a credential" in output, (token[:4], output)
        assert body.lower() not in output.lower(), output
        assert _queued(env) == [] and _retained(client) == [], token[:4]
        # The driver of the session end, without the limit of that hook.
        answer, _error = _run_driver(
            env, "project:github.com/acme/" + token.lower())
        assert answer["reason"] == "namespace_secret_like", answer
        time.sleep(2)  # the launcher starts some children detached
        found = _traces_any_case(client, body)
        assert found == [], (token[:4], found)
    # Control: the same session with an ordinary name does write.
    client, env, _output = session("remote-plain", "Plain-Name")
    assert refused_reports(client) == []
    expected = "project:github.com/acme/plain-name"
    assert [entry["args"]["namespace"] for entry in _queued(env)] == [expected]
    assert any(name.startswith("namespace-cache/")
               for name in _traces_any_case(client, "acme/plain-name"))


def _training(env, action, namespace, **extra):
    return _run_python(env, [TRAINING_ENTRY, "--action", action], json.dumps({
        "host": "claude", "session_id": SESSION, "namespace": namespace,
        "task_id": "task-1", "turn_id": "turn-1", "prompt": PLAIN, **extra}))


def test_training_capture_refuses_a_credential_of_a_hub_client():
    for remote, extra, namespace, stored in (
            (True, {}, TOKEN_NS.lower(), False),
            (True, {}, "project:" + AKIA.lower(), False),
            (False, {"remote": True}, TOKEN_NS, False),
            (True, {}, NS, True),
            (False, {}, TOKEN_NS, True)):  # local mode keeps its behavior
        client, _hub_dir = _case("training")
        env = _client_env(client, **GOVERNANCE)
        env = env if remote else _local(env)
        case = (remote, extra, namespace[:12])
        for action in ("start", "start_standalone", "observe", "snapshot"):
            done = _training(env, action, namespace, rendered="x", **extra)
            answer = json.loads(done.stdout)
            if not stored:
                assert answer == {"error": "namespace_secret_like"}, (
                    case, action, answer)
                assert "namespace_secret_like" in done.stderr, done.stderr
            elif action == "start":
                assert answer.get("capture_id"), (case, answer, done.stderr)
        body = namespace.rpartition("_")[2].replace("project:akia", "")
        assert bool(_traces_any_case(client, body)) is stored, case
        # The end of a session still clears the captures of an older version.
        done = _training(env, "clear", namespace, **extra)
        assert json.loads(done.stdout) == {}, (case, done.stdout)


def test_new_hermes_hook_captures_with_an_old_store():
    """An older store.py exits 2 for an unknown flag, so there is none."""
    client, _hub_dir = _case("old-store")
    root = client.parent / "old"
    scripts = root / "skills" / "memory" / "scripts"
    hooks = root / "hermes-plugin" / "hooks"
    scripts.mkdir(parents=True)
    hooks.mkdir(parents=True)
    shutil.copy(OLD_STORE, scripts / "store.py")
    shutil.copy(HERMES_HOOK, hooks)
    env = dict(_local(_client_env(client)), ZMEM_AUTO_RETAIN="1",
               ZMEM_MCP_URL="http://127.0.0.1:9/mcp", ZMEM_INJECT="0",
               ZMEM_MCP_TIMEOUT="30")
    done = _run_python(env, [hooks / HERMES_HOOK.name], json.dumps(
        {"session_id": SESSION, "user_message": PLAIN}))
    assert done.returncode == 0, done.stderr
    assert "retain:" not in done.stderr, done.stderr
    log = (client / "old-store.log").read_text(encoding="utf-8")
    assert log.split() == ["retain-adapt", "retain", "hermes-reflect"], log


def test_deepseek_mask_removes_the_whole_value():
    body = "MIIEpAIBAAKCAQEA" + "a1B2c3D4e5" * 4
    begin = "-----BEGIN RSA PRIVATE " + "KEY-----"
    end = "-----END RSA PRIVATE " + "KEY-----"
    run = "a1B2c3D4e5" * 2
    basic = "ZGVwbG95OmExQjJj" + "M0Q0ZTU="
    for text, secret in (
            ("private_key: %s\n%s\n%s after" % (begin, body, end), body),
            ("private_key: %s\nab%s" % (begin, body[:12]), body[:12]),
            ('token: \\"Bearer %s\\"' % run, run),
            ("project:Basic " + basic, basic),
            ("a\x0bpass=" + run, run), ("a\x85pass=" + run, run)):
        masked = _mask([text])[0]
        assert secret not in masked and "[REDACTED_SECRET]" in masked, masked
    plain = ["a basic idea", "the text after the key stays"]
    assert _mask(plain) == plain
    assert _mask(["%s\n%s\n%s after" % (begin, body, end)]) == [
        "[REDACTED_SECRET] after"]


def test_deepseek_mask_is_linear_on_hostile_text():
    # A pattern that scans the rest again at each unit needs far more than the
    # 20 seconds that _mask allows.
    size = 1000000
    begin = "-----BEGIN PRIVATE " + "KEY-----"
    for unit in ("://a:", "-eyJ", begin, "token ", "Basic ", "pass\t"):
        text = unit * (size // len(unit))
        assert len(_mask([text])[0]) > 0, unit
    # Control: the password at the end of a long run is still found.
    assert _mask(["://a:" * 1000 + "x@h"]) == ["://a:[REDACTED_SECRET]@h"]


def _timeout_line(launcher, client, namespace):
    """The timeout record of a launcher file, and the line that it logs."""
    node = shutil.which("node")
    assert node, "no node available to run the launcher"
    done = subprocess.run(
        [node, "-e",
         "const l = require(process.argv[1]);"
         "const r = l.appendOuterTimeoutDecision(process.env,"
         " 'capture-correction', 'launcher', {timeout_ms: 3000});"
         "console.log(JSON.stringify(r));", str(launcher)],
        capture_output=True, text=True, encoding="utf-8",
        env=_client_env(client, ZMEM_NAMESPACE=namespace), timeout=60)
    assert done.returncode == 0, done.stderr
    log = (client / "zmem-decisions.log").read_text(encoding="utf-8")
    return json.loads(done.stdout), log


def test_launcher_timeout_log_hides_a_credential_in_the_namespace():
    token = "ghp_" + "a1B2c3D4e5" * 4
    for name, shown in (("project:" + token, "project:[REDACTED_SECRET]"),
                        ("project:c:/work/alpha", "project:c:/work/alpha")):
        client, _hub_dir = _case("timeout")
        record, log = _timeout_line(LAUNCHER, client, name)
        assert " hook=capture-correction ns=%s sid=" % shown in log, log
        assert record["namespace"] == shown, record
        assert token not in log + json.dumps(record)


def test_launcher_timeout_log_hides_every_name_without_the_mask_file():
    for name, shown in (("project:c:/work/alpha", "[REDACTED_SECRET]"),
                        ("", "")):
        client, _hub_dir = _case("nomask")
        hooks = client.parent / "hooks"
        hooks.mkdir()
        shutil.copy(LAUNCHER, hooks)
        record, log = _timeout_line(hooks / LAUNCHER.name, client, name)
        assert " hook=capture-correction ns=%s sid=" % shown in log, log
        assert record["namespace"] == shown, record


def test_deepseek_state_file_masks_before_each_cut():
    # The delivered text is cut at 6000 characters and a tool error at 300.
    client, _hub_dir = _case("cut")
    root = client.parent
    scripts = root / "backend" / "skills" / "memory" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "store.py").write_text(
        "import json, os\n"
        "print(json.dumps({'rendered': 'x' * 5980 + ' '"
        " + os.environ['ZMEM_NAMESPACE']}))\n", encoding="utf-8")
    script = _ONE_STEP.replace(
        "register: () => {}", "register: () => { throw new Error("
        "'y'.repeat(280) + ' ' + process.env.ZMEM_NAMESPACE); }")
    _run_plugin(root, _client_env(
        client, ZMEM_NAMESPACE="project:ghp_" + "a1B2c3D4e5" * 4,
        ZMEM_CAPTURE="0", ZMEM_ROOT=str(root / "backend")), script)
    state = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert state["deliveredText"].startswith("x" * 5980), state["reason"]
    assert state["toolsError"].startswith("y" * 280), state["toolsError"]
    leaked = _files_with(root, "ghp_a1B")
    assert leaked == [], leaked


def test_session_id_is_kept():
    session = "0123456789abcdef" * 2
    client, hub_dir = _case("session")
    env = _client_env(client, ZMEM_SESSION=session)
    _run_hook(env, PLAIN)
    # Control: the same run of characters is still a secret elsewhere.
    opqueue.enqueue("local", "capture", {
        "content": REMEMBER, "namespace": NS, "type": "lesson",
        "source_ref": "note:" + session}, env=env)
    with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
        opqueue.flush("local", hub.http(), env)
        conn = sqlite3.connect(hub.store)
        try:
            refs = [row[0] for row in conn.execute(
                "SELECT source_ref FROM memory ORDER BY rowid")]
        finally:
            conn.close()
    assert refs == ["session:" + session, "note:[REDACTED_SECRET]"], refs


def test_opt_out_stores_nothing():
    def run(**extra):
        client, hub_dir = _case("consent")
        env = _client_env(client, **extra)
        output = _run_launcher(env, PLAIN, _project(client.parent))
        hook_entries = _queued(env)
        for kind, text in (("correction", REMEMBER),
                           ("failure", "Error: EACCES: permission denied")):
            done = _run_python(env, [DEEPSEEK_ENTRY], json.dumps({
                "kind": kind, "text": text, "session": SESSION,
                "namespace": NS}))
            assert done.returncode == 0, done.stderr
            output += done.stdout
        entries = _queued(env)
        assert not hook_entries or len(entries) == 3, entries
        with fake_mcp_hub.fake_hub(hub_dir, "test-698") as hub:
            opqueue.flush("local", hub.http(), env)
            rows = _rows(hub.store)
        return output, entries, rows, _files_with(client, "use bun not npm")

    for extra in ({"ZMEM_CAPTURE": "0"}, {"ZMEM_CAPTURE": " 0 "},
                  {"ZMEM_CAPTURE_MODE": "off"},
                  {"ZMEM_CAPTURE_MODE": " OFF "}):
        output, entries, rows, copies = run(ZMEM_CAPTURE_FEEDBACK="1", **extra)
        assert (entries, rows, copies) == ([], [], []), (extra, entries, rows)
        assert "captured" not in output and "op_id" not in output, output
    # Only a trimmed 0 is an opt-out (README, "Capture switch").
    for extra in ({}, {"ZMEM_CAPTURE": ""}, {"ZMEM_CAPTURE": "false"},
                  {"ZMEM_CAPTURE": "00"}, {"ZMEM_CAPTURE_MODE": "auto"},
                  {"ZMEM_CAPTURE_MODE": "reviewed"},
                  {"ZMEM_CAPTURE_MODE": "manual"}):
        _output, entries, rows, _copies = run(**extra)
        assert (len(entries), len(rows)) == (3, 3), (extra, entries, rows)


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
