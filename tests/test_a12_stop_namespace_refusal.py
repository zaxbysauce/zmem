"""Issue #698: the broker sends no credential-shaped project name to the hub.

Covers the failure reports at Stop and SubagentStop, and queue entries that an
older client left behind. Only the MCP SDK is a stand-in
(tests/support/fake_mcp_hub.py), and it records every hub call.

Run: python tests/test_a12_stop_namespace_refusal.py
"""

from __future__ import annotations

import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-698-stop-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
from fleet import broker, opqueue  # noqa: E402

NS = "project:github.com/acme/plain-name"
REFUSED = "namespace_secret_like"
# Built at run time, so no secret scanner sees a literal token. The second item
# is the part to search for.
TOKENS = [("ghp_" + "a1B2c3D4e5" * 4, "a1B2c3D4e5" * 4),
          ("AKIA" + "A1B2C3D4" * 2, "A1B2C3D4" * 2),
          ("eyJ" + "a1B2c3D4e5" * 4 + "." + "Z9y8X7w6V5", "a1B2c3D4e5" * 4)]
# A token without a shape of its own: only the label before it tells.
HEX = "a1b2c3d4" * 5
# No git child may ask for a password, read a credential helper or hang. Nothing
# here contacts a remote: the resolver only reads the URL of "origin".
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "echo",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}


@contextlib.contextmanager
def _client(namespace=None):
    """A client machine. Yields its data folder, the hub calls and the output."""
    data = Path(tempfile.mkdtemp(prefix="client-", dir=_SCRATCH))
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    env.update({
        "ZMEM_HOME": str(REPO_ROOT),
        "ZMEM_DATA": str(data),
        "ZMEM_MODELS_DIR": str(data / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_REMOTE_URL": "http://hub.invalid/mcp",
        "ZMEM_MCP_TOKEN": "test-698",
        **GIT_ENV,
    })
    if namespace:
        env["ZMEM_NAMESPACE"] = namespace
    calls, output = [], io.StringIO()

    async def hub(_token, tool, arguments):
        calls.append((tool, arguments))
        if tool == "apply_ops":
            return {"ok": True, "receipts": [
                {"op_id": op["op_id"], "status": "committed"}
                for op in arguments["ops"]]}
        if tool == "stop_evidence":
            return {"ok": True, "recorded": True, "dedup": "new"}
        return {"results": [], "reason": "empty-pool"}

    with mock.patch.dict(os.environ, env, clear=True), \
            fake_mcp_hub.fake_client(hub), \
            contextlib.redirect_stdout(output), \
            contextlib.redirect_stderr(output):
        yield data, calls, output


def _payload(event, project):
    """A finished turn whose transcript holds one real tool failure."""
    transcript = Path(tempfile.mkdtemp(prefix="turn-", dir=_SCRATCH)) / "t.jsonl"
    transcript.write_text("".join(json.dumps(record) + "\n" for record in (
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "make"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True,
             "content": "make: no rule for the target"}]}})), encoding="utf-8")
    payload = {"session_id": "s1", "cwd": str(project)}
    if event == "SubagentStop":
        return {**payload, "agent_id": "a1",
                "agent_transcript_path": str(transcript)}
    return {**payload, "transcript_path": str(transcript)}


def _checkout(repository, parent="https://github.com/acme/"):
    """A git checkout with an ordinary folder name and this remote."""
    project = Path(tempfile.mkdtemp(prefix="work-", dir=_SCRATCH))
    subprocess.run(["git", "init", "-q", str(project)], check=True, timeout=60,
                   env={**os.environ, **GIT_ENV, "GIT_TERMINAL_PROMPT": "0"})
    subprocess.run(
        ["git", "-C", str(project), "remote", "add", "origin",
         "%s%s.git" % (parent, repository)], check=True, timeout=60,
        env={**os.environ, **GIT_ENV, "GIT_TERMINAL_PROMPT": "0"})
    return project


def _log(data):
    path = data / "broker-log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines()]


def _shown(data, output, result):
    """Every client file with its name, and all the output, in lower case."""
    files = [str(path.relative_to(data)) + path.read_text(
        encoding="utf-8", errors="replace")
        for path in data.rglob("*") if path.is_file()]
    return (output.getvalue() + json.dumps(result) + "".join(files)).lower()


def test_failure_report_refuses_a_credential_name():
    folder = Path(tempfile.mkdtemp(prefix="plain-", dir=_SCRATCH))
    for token, body in TOKENS:
        # The resolver gives the name in lower case. The launcher can also hand
        # over a name in ZMEM_NAMESPACE.
        sources = ((None, _checkout(token)),
                   ("project:github.com/acme/" + token.lower(), folder),
                   ("project:" + token, folder))
        for namespace, project in sources:
            for event in ("Stop", "SubagentStop"):
                case = (token[:4], event, bool(namespace))
                with _client(namespace) as (data, calls, output):
                    result = broker.handle_event(event, _payload(event, project))
                    log = _log(data)
                    shown = _shown(data, output, result)
                assert calls == [], (case, [tool for tool, _args in calls])
                assert result == {"additionalContext": ""}, (case, result)
                assert [(row["event"], row["reason"]) for row in log] == [
                    (event, REFUSED)], (case, log)
                assert body.lower() not in shown, case


def test_failure_report_with_an_ordinary_name_reaches_the_hub():
    folder = Path(tempfile.mkdtemp(prefix="plain-", dir=_SCRATCH))
    for namespace, project in ((None, _checkout("Plain-Name")), (NS, folder)):
        for event in ("Stop", "SubagentStop"):
            with _client(namespace) as (data, calls, _output):
                result = broker.handle_event(event, _payload(event, project))
                log = _log(data)
            assert [(tool, arguments["namespace"], arguments["count"])
                    for tool, arguments in calls] == [
                        ("stop_evidence", NS, 1)], (event, calls)
            assert bool(result["additionalContext"]) is (event == "Stop"), result
            assert log == [], (event, log)


def test_labelled_run_in_a_remote_is_refused():
    """main masked this run in the queue, so the raw name must not pass."""
    project = _checkout("repo", "https://git.example.test/token/" + HEX + "/")
    name = "project:git.example.test/token/" + HEX + "/repo"
    for event in ("Stop", "SubagentStop"):
        with _client() as (data, calls, output):
            result = broker.handle_event(event, _payload(event, project))
            log, shown = _log(data), _shown(data, output, result)
        assert calls == [], (event, [tool for tool, _args in calls])
        assert [(row["event"], row["reason"]) for row in log] == [
            (event, REFUSED)], (event, log)
        assert HEX not in shown, event
    with _client() as (data, _calls, output):
        entry = opqueue.enqueue("local", "capture", {
            "content": "use bun in this project", "namespace": name,
            "type": "lesson"})
        assert (entry["status"], entry["error"]) == ("rejected", REFUSED), entry
        assert HEX not in _shown(data, output, entry)


def test_only_a_label_makes_a_generic_run_a_credential():
    from redaction import namespace_has_credential
    base = "project:git.example.test/"
    refused = [base + label + HEX + "/repo" for label in (
        "token/", "Token/", "access_token=", "access_token/", "key:", "key/",
        "api_key/", "apikey/", "secret/", "secret%2F", "secret%2f", "key%3A",
        "auth%3D", "password/", "passwd/", "pwd/", "auth/", "bearer/",
        "credential/")]
    refused += [
        "project:token/" + HEX, "token/" + HEX.upper(),
        base + "token/" + HEX[:32],   # the hex floor
        base + "token/" + "k7Qz" * 10]  # the base64 floor, 40 characters
    assert [name for name in refused
            if not namespace_has_credential(name)] == []
    allowed = [base + part for part in (
        HEX, HEX + "/repo", "org/repo-" + HEX, "org/sha256/" + "0f" * 32,
        "tokenizer/" + HEX, "monkey/" + HEX, "author/" + HEX,
        "token/repo", "token/" + HEX[:31], "token/" + "k7qz" * 9 + "k7q",
        # The base64 run may hold "/", but only one path part is the value.
        "auth/frontend/components/buttons/primary/navigation/index",
        "sk-learn", "sk-learn-contrib/" + HEX,
        # Hosts name folders after a session ID (is_hex_session_ref).
        "session/" + HEX[:32])]
    assert [name for name in allowed if namespace_has_credential(name)] == []


def _entry(number, namespace, **extra):
    return {"op_id": "%032x" % number, "op": "capture", "args": {
        "content": "use bun in this project", "namespace": namespace,
        "type": "auto", "signal": "user"}, "depends_on": None,
        "client_seq": number, "status": "pending", "enqueued_at": time.time(),
        **extra}


def test_older_queue_entry_with_a_credential_name_is_not_sent():
    """An older client masked only the shapes that it knew in their real case."""
    blocked = {"status": "blocked", "error": "dependency_not_committed"}
    prompt = {"session_id": "s1", "prompt": "how do we install this"}
    for token, body in TOKENS:
        name = "project:github.com/acme/" + token.lower()
        with _client(NS) as (data, calls, output):
            path = opqueue.queue_path("local")
            path.parent.mkdir(parents=True)

            def queue(*entries):
                path.write_text("".join(json.dumps(entry) + "\n"
                                        for entry in entries), encoding="utf-8")

            def outcomes():
                return [(entry["status"], entry.get("receipt", {}).get("error"))
                        for entry in opqueue._read_entries(path)]

            def sent():
                return [op["op_id"] for tool, arguments in calls
                        if tool == "apply_ops" for op in arguments["ops"]]

            # The children already wait for the refused entry, so the client
            # would look for it again at each flush.
            queue(_entry(1, name),
                  _entry(2, NS, depends_on="%032x" % 1, receipt=blocked),
                  _entry(3, NS, depends_on="%032x" % 2, receipt=blocked),
                  _entry(4, NS))
            broker.handle_event("UserPromptSubmit", prompt)
            assert sent() == ["%032x" % 4], (token[:4], sent())
            assert outcomes() == [
                ("rejected", REFUSED), ("blocked", "dependency_not_committed"),
                ("blocked", "dependency_not_committed"),
                ("committed", None)], (token[:4], outcomes())
            assert body.lower() not in json.dumps(calls).lower(), token[:4]

            # Nothing is left to send when the queue holds only such an entry.
            calls.clear()
            queue(_entry(1, name))
            broker.handle_event("UserPromptSubmit", prompt)
            assert outcomes() == [("rejected", REFUSED)], outcomes()
            assert sent() == [], sent()
            log = json.dumps(_log(data)).lower()
            # Issue #758 AC17: the refused entry keeps no name in clear text.
            stored = opqueue._read_entries(path)[0]
            assert stored["args"]["namespace"] == (
                "project:github.com/acme/[REDACTED_SECRET]"), stored
            assert stored["args"]["content"] == "use bun in this project", stored
            assert body.lower() not in path.read_text(encoding="utf-8").lower()
        assert body.lower() not in log + output.getvalue().lower(), token[:4]


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
