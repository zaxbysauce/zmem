"""Issue #700: a rejected hub token is visible, and hooks still fail open.

The failures have the shape that SDK 1.x gives them (an HTTP status error
inside a task group). Only the SDK is a stand-in
(tests/support/fake_mcp_hub.py).

Run: python tests/test_a12_auth_failure_reason.py
"""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-700-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard-pin.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)

sys.path[:0] = [str(REPO_ROOT / "tests"), str(REPO_ROOT / "tests" / "support"),
                str(SCRIPTS_DIR)]
import _store_guard  # noqa: F401,E402  (issue #244 isolation guard)
import fake_mcp_hub  # noqa: E402
from fleet import broker, opqueue, snapshot, transport  # noqa: E402

NS = "project:auth700"
DENIED = "authorization_denied"
# Built at run time, so no secret scanner sees a literal token.
TOKEN = "tok-" + "Z9y8X7w6" * 5
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse")


@contextlib.contextmanager
def _remote_env(answer):
    """A client machine whose hub answers every call with ``answer()``."""
    data = Path(tempfile.mkdtemp(prefix="client-", dir=_SCRATCH))
    env = fake_mcp_hub.strip_zmem_env(os.environ)
    env.update({
        "ZMEM_HOME": str(REPO_ROOT),
        "ZMEM_DATA": str(data),
        "ZMEM_MODELS_DIR": str(data / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_REMOTE_URL": "http://hub.invalid/mcp",
        "ZMEM_MCP_TOKEN": TOKEN,
        "ZMEM_NAMESPACE": NS,
    })

    async def handler(_token, tool, arguments):
        return answer(tool, arguments)

    with mock.patch.dict(os.environ, env, clear=True), \
            fake_mcp_hub.fake_client(handler):
        yield data


def _reject(status=401):
    """The rejection carries the token in its text and its headers."""
    def answer(_tool, _arguments):
        raise fake_mcp_hub.http_status_error(
            status, text="HTTP %d for Bearer %s" % (status, TOKEN),
            headers={"Authorization": "Bearer " + TOKEN})
    return answer


def _http():
    return transport.McpHttp(url="http://hub.invalid/mcp",
                             executor=transport.DeadlineExecutor(),
                             deadline_s=5.0)


def _reasons(http):
    return {
        "prefetch": http.prefetch(
            "query", namespace=NS, session_id="s1", moment="user_prompt",
            ops_tokens=[])["reason"],
        "session_start": http.session_start(NS, "s1")["reason"],
        "recent": http.recent(namespace=NS)["reason"],
        "hello": http.hello()["reason"],
        "snapshot": http.snapshot()["reason"],
        "stop_evidence": http.stop_evidence(NS, session_id="s1")["reason"],
        "apply_ops": http.apply_ops([])["reason"],
    }


def _payload():
    return {"session_id": "s1", "prompt": "how do we deploy this service",
            "tool_name": "Bash", "tool_input": {"command": "npm install"}}


def _broker_log(data):
    path = data / "broker-log.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines()]


def test_401_is_not_empty_pool():
    for status in (401, 403):
        with _remote_env(_reject(status)):
            reasons = _reasons(_http())
        assert set(reasons.values()) == {DENIED}, (status, reasons)

    # Control: an empty hub keeps the word for "nothing to do".
    with _remote_env(lambda *_call: {"results": [], "reason": "empty-pool"}):
        assert _http().session_start(NS, "s1")["reason"] == "empty-pool"


def test_401_wins_over_a_closed_stream():
    rejected = fake_mcp_hub.http_status_error(401)
    refused = fake_mcp_hub.ConnectError("stream closed")
    for parts in ((rejected, refused), (refused, rejected)):
        def answer(_tool, _arguments, parts=parts):
            raise fake_mcp_hub.TaskGroupError(*parts)
        with _remote_env(answer):
            reasons = _reasons(_http())
        assert set(reasons.values()) == {DENIED}, reasons

    def unreachable(_tool, _arguments):
        raise fake_mcp_hub.TaskGroupError(refused)
    with _remote_env(unreachable):
        reasons = _reasons(_http())
    assert set(reasons.values()) == {"hub-unreachable"}, reasons


def test_hook_stays_fail_open():
    for status in (401, 403):
        for event in EVENTS:
            with _remote_env(_reject(status)):
                assert broker.handle_event(event, _payload()) == {
                    "additionalContext": ""}, (status, event)


def test_broker_names_the_failure_and_serves_no_snapshot():
    def offline(*_args, **_kwargs):
        raise AssertionError("an offline copy was served to a denied client")

    for event in EVENTS:
        deferred = []
        with _remote_env(_reject()) as data, \
                mock.patch.object(snapshot, "_serve_offline_read", offline), \
                mock.patch.object(snapshot, "_start_refresh") as start:
            opqueue.enqueue("local", "capture", {
                "content": "queued while denied", "namespace": NS,
                "type": "lesson"})
            result = broker.handle_event(
                event, _payload(), defer_observation=deferred.append)
            # A refresh can start only here, and the broker would hide an
            # error from it. So the calls are counted.
            assert len(deferred) == 1, deferred
            deferred[0]()
            log = _broker_log(data)
        start.assert_not_called()
        # The user still sees what is queued.
        assert "queued while denied" in result["additionalContext"], result
        assert [row["reason"] for row in log
                if row["event"] == event] == [DENIED], log


def test_denied_stop_report_has_the_same_reason():
    evidence = ([{"tool": "Bash", "error": "boom"}], 1)
    for event in ("Stop", "SubagentStop"):
        for status in (401, 403):
            with _remote_env(_reject(status)) as data, mock.patch.object(
                    broker, "_extract_evidence", lambda *_a, **_k: evidence):
                result = broker.handle_event(event, dict(
                    _payload(), agent_transcript_path="agent.jsonl",
                    agent_id="a1") if event == "SubagentStop" else _payload())
                log = _broker_log(data)
            assert result == {"additionalContext": ""}, result
            assert [row["reason"] for row in log] == [DENIED], (event, log)


def test_denied_refresh_is_a_refusal_and_keeps_the_copy():
    def run(answer):
        err = io.StringIO()
        with _remote_env(answer) as data, contextlib.redirect_stderr(err):
            env = dict(os.environ)
            snapshot_path, stamp = snapshot._snapshot_paths(env)[:2]
            stamp.parent.mkdir(parents=True, exist_ok=True)
            Path(snapshot_path).write_bytes(b"previous copy")
            refreshed = snapshot._refresh(_http(), env, 500)
            marker = json.loads((stamp.parent / "refresh-backoff.json")
                                .read_text(encoding="utf-8"))
            assert Path(snapshot_path).read_bytes() == b"previous copy"
        return refreshed, marker["kind"], err.getvalue()

    refreshed, kind, text = run(_reject())
    assert (refreshed, kind) == (False, "refused"), (refreshed, kind)
    assert DENIED in text and "hub-unreachable" not in text, text
    assert TOKEN not in text

    # Control: an outage keeps its own word and the eager retry.
    def unreachable(_tool, _arguments):
        raise fake_mcp_hub.TaskGroupError(fake_mcp_hub.ConnectError("down"))
    refreshed, kind, text = run(unreachable)
    assert (refreshed, kind) == (False, "transport"), (refreshed, kind)
    assert "hub-unreachable" in text and DENIED not in text, text


def test_denied_refresh_marker_names_the_reason():
    def reason_of(http=None, answer=None):
        with _remote_env(answer or _reject()) as data, \
                contextlib.redirect_stderr(io.StringIO()):
            env = dict(os.environ)
            stamp = snapshot._snapshot_paths(env)[1]
            stamp.parent.mkdir(parents=True, exist_ok=True)
            assert snapshot._refresh(http or _http(), env, 500) is False
            marker = json.loads((stamp.parent / "refresh-backoff.json")
                                .read_text(encoding="utf-8"))
        return marker["kind"], marker["reason"]

    for status in (401, 403):
        got = reason_of(answer=_reject(status))
        assert got == ("refused", DENIED), (status, got)

    # Control: the time limit keeps its own reason.
    slow = SimpleNamespace(snapshot=lambda deadline_ms=None: {
        "ok": False, "reason": "time-limit"})
    got = reason_of(http=slow)
    assert got[1] == "time-limit", got


def test_denied_flush_keeps_the_queue():
    with _remote_env(_reject()):
        entry = opqueue.enqueue("local", "capture", {
            "content": "kept", "namespace": NS, "type": "lesson"})
        result = opqueue.flush("local", _http())
        assert result == {"ok": False, "reason": DENIED,
                          "expired_total": 0}, result
        assert [row["op_id"] for row in opqueue.pending("local")] == [
            entry["op_id"]]

        async def accept(_token, _tool, arguments):
            return {"ok": True, "receipts": [
                {"op_id": op["op_id"], "status": "committed"}
                for op in arguments["ops"]]}
        with fake_mcp_hub.fake_client(accept):
            opqueue.flush("local", _http())
        assert opqueue.pending("local") == []


def test_command_line_read_names_the_failure():
    from storelib import remote_gate
    out, err = io.StringIO(), io.StringIO()
    with _remote_env(_reject()), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            remote_gate._route_read(
                "recent", SimpleNamespace(namespace=NS, limit=3))
        except SystemExit as exc:
            code = exc.code
    assert code == 1
    assert json.loads(out.getvalue()) == {"ok": False, "reason": DENIED}
    assert TOKEN not in out.getvalue() + err.getvalue()


def test_doctor_names_the_token():
    import doctor
    for status in (401, 403):
        with _remote_env(_reject(status)):
            verdict, summary, details = doctor._fleet_hello_once()
        assert verdict == "fail", summary
        assert details["reason"] == DENIED, details
        assert "ZMEM_MCP_TOKEN" in summary and "\n" not in summary, summary
        assert TOKEN not in summary + repr(details)


def test_hermes_session_start_keeps_the_reason():
    agent = types.ModuleType("agent")
    memory_provider = types.ModuleType("agent.memory_provider")
    memory_provider.MemoryProvider = type("MemoryProvider", (), {})
    agent.memory_provider = memory_provider
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_700", REPO_ROOT / "hermes-plugin" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    with _remote_env(_reject()) as data, mock.patch.dict(sys.modules, {
            "agent": agent, "agent.memory_provider": memory_provider,
            "zmem_hermes_700": module}):
        spec.loader.exec_module(module)
        provider = module.ZmemMemoryProvider()
        provider.initialize("s1", hermes_home=str(data))
        decisions = []
        with mock.patch.object(
                module, "_append_session_decision",
                lambda **fields: decisions.append(fields["reason"])):
            answer = provider._tool_session_start({})
    assert decisions == [DENIED], decisions
    assert TOKEN not in answer


def test_token_is_never_shown():
    text = io.StringIO()
    root = logging.getLogger()
    level, handler = root.level, logging.StreamHandler(text)
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        with contextlib.redirect_stdout(text), \
                contextlib.redirect_stderr(text), \
                _remote_env(_reject()) as data:
            _reasons(_http())
            opqueue.enqueue("local", "capture", {
                "content": "kept", "namespace": NS, "type": "lesson"})
            for event in EVENTS:
                text.write(json.dumps(broker.handle_event(event, _payload())))
            text.write(json.dumps(_broker_log(data)))
            logged = text.getvalue()
            on_disk = b"".join(path.read_bytes() for path in data.rglob("*")
                               if path.is_file())
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
    assert "failed open" in logged, "the debug log was not captured"
    for part in (TOKEN, TOKEN[:12], TOKEN[-12:], "Bearer"):
        assert part not in logged, part
        assert part.encode("ascii") not in on_disk, part


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
