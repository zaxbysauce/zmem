"""Issue #718: Codex and DeepSeek sessions give auto-retain candidates.

Codex records come from the captured rollout in docs/host-gate-evidence.
DeepSeek records use the dsh-session 0.2.1-rc.2 event shape
({type, seq, time, data}; a user/message's data IS the message).
"""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import atexit
import contextlib
import importlib.util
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

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
ROLLOUT = (REPO_ROOT / "docs" / "host-gate-evidence" / "287-ac7"
           / "codex-exec-transcript.jsonl")
NS = "project:a12-adapters"
CORRECTION = "Remember: use staged deploys \u2014 always"


def _cli(scratch, args, stdin):
    env = dict(os.environ)
    env.pop("ZMEM_CAPTURE", None)
    env.update(ZMEM_DATA=str(scratch), ZMEM_STORE=str(scratch / "store.sqlite"),
               ZMEM_MODELS_DIR=str(scratch / "no-models"),
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_RETAIN="1")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py")] + args,
        input=stdin, capture_output=True, text=True, encoding="utf-8",
        env=env, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _pipeline(host, payload):
    """retain-adapt | retain, as hooks/lib/zmem-retain-process.py runs it."""
    scratch = Path(tempfile.mkdtemp(prefix="zmem-a12-adapter-"))
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    common = ["--namespace", NS, "--session", "s", "--host", host]
    rows = _cli(scratch, ["retain-adapt", "--input", "-"] + common, payload)
    out = _cli(scratch, ["retain", "--input", "-"] + common, rows)
    queue = json.loads(_cli(scratch, [
        "queue-list", "--namespace", NS, "--json"], ""))["items"]
    return json.loads(out), queue


def _jsonl(records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


def _yield(turns):
    """The read counts `retain` adds when every line is a readable turn."""
    return {"files_seen": int(turns > 0), "turns_parsed": turns,
            "lines_skipped": 0}


def _rollout():
    return [json.loads(line) for line in
            ROLLOUT.read_text(encoding="utf-8").splitlines() if line.strip()]


def _user_records(records):
    return [r for r in records
            if r.get("type") == "response_item"
            and r["payload"].get("role") == "user"]


def _codex_case(drop_block_kinds):
    records = _rollout()
    injected, typed = _user_records(records)
    if drop_block_kinds:
        # The older shape: no block labels and no message id.
        for rec in (injected, typed):
            del rec["payload"]["internal_chat_message_metadata_passthrough"]
            del rec["payload"]["id"]
    typed["payload"]["content"][0]["text"] = CORRECTION
    # Injected AGENTS.md text is a user-role message too; it is not the user.
    injected["payload"]["content"][0]["text"] = (
        "# AGENTS.md instructions\n\nRemember: injected rule")
    result, queue = _pipeline("codex", _jsonl(records))
    assert result == {"count": 1, "ok": True, **_yield(1)}, result
    assert [i["message"] for i in queue] == [CORRECTION], queue


def test_codex_rollout():
    _codex_case(drop_block_kinds=False)


def test_codex_rollout_without_block_kinds():
    _codex_case(drop_block_kinds=True)


def _user_event(seq, text, kind="user"):
    return {"type": "user/message", "seq": seq, "time": 1792852455208 + seq,
            "data": {"role": "user", "id": "m-%d" % seq,
                     "source": {"kind": kind},
                     "content": [{"type": "text", "text": text}]}}


def _error_event(seq, reason):
    return {"type": "tool/result", "seq": seq, "time": 1792852455208 + seq,
            "data": {"turn": 1, "step": seq,
                     "message": {"role": "tool", "isError": True, "content": [
                         {"type": "text", "text": reason}]},
                     "error": {"name": "Error", "code": "tool_failed",
                               "reason": reason}}}


def test_deepseek_record():
    records = [_user_event(1, CORRECTION),
               _user_event(2, "Remember: from a plugin", kind="zmem")]
    result, queue = _pipeline("deepseek", _jsonl(records))
    assert result == {"count": 1, "ok": True, **_yield(1)}, result
    assert [i["message"] for i in queue] == [CORRECTION], queue


def test_deepseek_tool_errors_aggregate():
    records = [_error_event(n, "connection refused by the api") for n in (1, 2)]
    result, queue = _pipeline("deepseek", _jsonl(records))
    assert result == {"count": 1, "ok": True, **_yield(2)}, result
    assert queue[0]["class"] == "outcome", queue


def test_deepseek_plugin_payload():
    """The records the plugin hands the reflect hook reach the adapter."""
    node = shutil.which("node")
    if node is None:
        print("SKIP test_deepseek_plugin_payload: node is absent")
        return
    events = [_user_event(1, CORRECTION),
              _user_event(2, "Remember: from a plugin", kind="zmem"),
              {"type": "assistant/message", "seq": 3, "time": 1, "data": {}},
              _error_event(4, "connection refused by the api"),
              _error_event(5, "connection refused by the api")]
    for event in events[-2:]:
        del event["data"]["error"]["reason"]  # text only in the message
    module = (REPO_ROOT / "deepseek-plugin" / "capture.mjs").as_uri()
    script = (
        "const m = await import(%s);"
        "let raw = ''; process.stdin.setEncoding('utf8');"
        "for await (const c of process.stdin) raw += c;"
        "process.stdout.write(m.retainPayload('s', JSON.parse(raw)));"
    ) % json.dumps(module)
    built = subprocess.run(
        [node, "--input-type=module", "-e", script],
        input=json.dumps(events), capture_output=True, text=True,
        encoding="utf-8", timeout=60, check=False)
    assert built.returncode == 0, built.stderr
    assert built.stdout.isascii()
    assert len(json.loads(built.stdout)["messages"]) == 3
    result, queue = _pipeline("deepseek", built.stdout)
    assert result == {"count": 2, "ok": True, **_yield(3)}, result
    assert CORRECTION in [i["message"] for i in queue], queue
    assert "outcome" in [i["class"] for i in queue], queue


def test_unreadable_input_is_reported():
    unreadable = {"count": 0, "ok": True, "reason": "no_readable_records",
                  **_yield(0)}
    for host, payload in (
            ("deepseek", json.dumps({"session_id": "s"})),
            ("codex", ""),
            ("claude", "not json\n")):
        result, queue = _pipeline(host, payload)
        assert result == unreadable, (host, result)
        assert queue == []
    # Readable records that hold nothing to keep stay a plain no-op.
    result, _queue = _pipeline("deepseek", _jsonl(
        [_user_event(1, "please list the files in this folder")]))
    assert result == {"count": 0, "ok": True, **_yield(1)}, result


def _unknown_project(base):
    """A checkout whose .git points nowhere, so its project is unknown."""
    project = base / "project"
    project.mkdir()
    (project / ".git").write_text("gitdir: missing\n", encoding="utf-8")
    (base / "data").mkdir()
    return project


def _host_env(base, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("ZMEM_", "CLAUDE_", "CODEX_", "ZCODE_", "OPENCODE_", "PLUGIN_"))}
    data = base / "data"
    env.update(ZMEM_DATA=str(data), ZMEM_STORE=str(data / "store.sqlite"),
               ZMEM_MODELS_DIR=str(base / "no-models"),
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_RETAIN="1",
               ZMEM_NAMESPACE_RESOLVE_MS="20000")
    env.update(extra)
    return env


@contextlib.contextmanager
def _temp_base(launcher=False):
    with tempfile.TemporaryDirectory(
            prefix="zmem-a12-ns-", ignore_cleanup_errors=True) as tmp:
        yield tmp
    # The launcher leaves detached capture writers that can still write here.
    end = time.monotonic() + (3 if launcher else 0)
    while time.monotonic() < end:
        time.sleep(0.25)
        shutil.rmtree(tmp, ignore_errors=True)


CODEX_RECORD = {"id": "c-1", "timestamp": "2026-09-10T11:00:00Z",
                "role": "user", "content": CORRECTION}


def test_unknown_project_is_not_filed_as_global():
    """Through the real launcher and hooks: Claude SessionEnd, Codex Stop."""
    node = shutil.which("node")
    if node is None:
        print("SKIP test_unknown_project_is_not_filed_as_global: no node")
        return
    claude = {"type": "user", "uuid": "u-1",
              "timestamp": "2026-09-10T11:00:00Z",
              "message": {"content": CORRECTION}}
    for hook, root_var, record in (
            ("session-end", "CLAUDE_PLUGIN_ROOT", claude),
            ("reflect", "PLUGIN_ROOT", CODEX_RECORD)):
        # The hooks stop this stage after 3 s. No queue and no diagnostic
        # means a slow machine stopped it early, so only that is run again.
        for _attempt in range(3):
            with _temp_base(launcher=True) as tmp:
                base = Path(tmp)
                project = _unknown_project(base)
                transcript = base / "transcript.jsonl"
                transcript.write_text(_jsonl([record]), encoding="utf-8")
                result = subprocess.run(
                    [node, str(REPO_ROOT / "hooks" / "zmem-launch.js"), hook],
                    input=json.dumps({"session_id": "s", "cwd": str(project),
                                      "transcript_path": str(transcript)}),
                    capture_output=True, text=True, encoding="utf-8",
                    env=_host_env(base, **{root_var: str(REPO_ROOT)}),
                    timeout=60, check=False)
                assert result.returncode == 0, result.stderr
                log = base / "data" / "zmem-retain.log"
                text = log.read_text(encoding="utf-8") if log.is_file() else ""
                queued = [p.name for p in base.glob("data/queue/*.json")]
            if queued or text:
                break
        assert (queued, "namespace unresolved" in text) == ([], True), (
            "unknown project was not refused", hook, queued, text,
            result.stderr)


def test_launcher_marks_only_its_own_global_fallback():
    node = shutil.which("node")
    if node is None:
        print("SKIP test_launcher_marks_only_its_own_global_fallback: no node")
        return
    script = (
        "const l = require(%s);"
        "const e = l.buildCanonicalEnv('claude', { cwd: process.argv[1] },"
        " 'session-end');"
        "process.stdout.write(JSON.stringify("
        "[e.ZMEM_NAMESPACE, e.ZMEM_NAMESPACE_FALLBACK]));"
    ) % json.dumps(str(REPO_ROOT / "hooks" / "zmem-launch.js"))
    with _temp_base() as tmp:
        base = Path(tmp)
        unknown = _unknown_project(base)
        known = base / "known"  # no checkout: its path is the project key
        known.mkdir()
        for cwd, extra, is_global, marker in (
                (unknown, {}, True, "1"),
                (unknown, {"ZMEM_NAMESPACE": "user:global"}, True, ""),
                # Both come from an outer launcher: still a fallback.
                (unknown, {"ZMEM_NAMESPACE": "user:global",
                           "ZMEM_NAMESPACE_FALLBACK": "1"}, True, "1"),
                (known, {"ZMEM_NAMESPACE_FALLBACK": "1"}, False, "")):
            result = subprocess.run(
                [node, "-e", script, str(cwd)], capture_output=True,
                text=True, encoding="utf-8", env=_host_env(base, **extra),
                timeout=60, check=False)
            assert result.returncode == 0, result.stderr
            namespace, got = json.loads(result.stdout)
            assert (namespace == "user:global", got) == (is_global, marker), (
                "launcher fallback marker", extra, namespace, got)


def test_driver_files_a_configured_global_namespace():
    driver = REPO_ROOT / "hooks" / "lib" / "zmem-retain-process.py"
    for extra, count in (({}, 1), ({"ZMEM_NAMESPACE_FALLBACK": "1"}, 0)):
        with _temp_base() as tmp:
            base = Path(tmp)
            _unknown_project(base)
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(driver), "--host", "codex",
                 "--session", "s", "--namespace", "user:global"],
                input=_jsonl([CODEX_RECORD]), capture_output=True, text=True,
                encoding="utf-8", env=_host_env(base, **extra), timeout=60,
                check=False)
            assert result.returncode == 0, result.stderr
            answer = json.loads(result.stdout)
            queues = len(list(base.glob("data/queue/*.json")))
            assert (answer["count"], queues) == (count, count), (
                "driver global namespace", extra, answer, queues)


HERMES_HOOK = REPO_ROOT / "hermes-plugin" / "hooks" / "zmem-hermes-reflect.py"


def test_hermes_hook_skips_only_auto_retain_for_an_unknown_project():
    """The whole hook. Its live correction capture is a separate, default-on
    lane and keeps the user:global fallback; the message says both."""
    configured = {"ZMEM_NAMESPACE": "user:global"}
    for extra, lanes, skipped in (
            ({"ZMEM_AUTO_RETAIN": "0"}, {"live"}, False),
            ({"ZMEM_AUTO_RETAIN": "1"}, {"live"}, True),
            # Inherited from a launcher that did not know the project either.
            (dict(configured, ZMEM_NAMESPACE_FALLBACK="1"), {"live"}, True),
            (configured, {"live", "retain"}, False),
            ({"ZMEM_MCP_NAMESPACE": "user:global"},
             {"live", "retain"}, False)):
        with _temp_base() as tmp:
            base = Path(tmp)
            project = _unknown_project(base)
            env = _host_env(base, **dict(
                {"ZMEM_INJECT": "0", "ZMEM_MCP_TIMEOUT": "30"}, **extra))
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(HERMES_HOOK)],
                input=json.dumps(
                    {"session_id": "s", "user_message": CORRECTION}),
                capture_output=True, text=True, encoding="utf-8", env=env,
                cwd=str(project), timeout=120, check=False)
            assert result.returncode == 0, result.stderr
            assert result.stdout.strip() == "{}", result.stdout
            queued = json.loads(_cli(base / "data", [
                "queue-list", "--namespace", "user:global", "--json"],
                ""))["items"]
            got = {"retain" if "retain_hash" in item else "live"
                   for item in queued}
            note = ("auto-retain skipped (live correction capture is separate "
                    "and files under user:global)" in result.stderr)
            assert (got, note, "nothing queued" in result.stderr) == (
                lanes, skipped, False), ("hermes hook unknown project", extra,
                                         got, result.stderr)


def test_hermes_hook_keeps_capture_and_delivery_for_an_unknown_project():
    spec = importlib.util.spec_from_file_location("zmem_compat_a12",
                                                  HERMES_HOOK)
    compat = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compat)
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZMEM_")}
    env["ZMEM_AUTO_RETAIN"] = "0"
    prepared, queries = [], []

    def prepare(payload):
        prepared.append(payload)
        return {"failure_nudge": "NUDGE"}

    def prefetch(query, *rest):
        queries.append(query)
        return {}

    out = io.StringIO()
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(compat, "_read_payload", lambda: {
                "session_id": "s", "user_message": CORRECTION}), \
            mock.patch.object(compat, "_resolve_hook_namespace",
                              lambda: "user:global"), \
            mock.patch.object(compat, "_run_hermes_reflect", prepare), \
            mock.patch.object(compat, "_run_hermes_context",
                              lambda args: {}), \
            mock.patch.object(compat, "_prefetch", prefetch), \
            contextlib.redirect_stdout(out):
        assert compat.main() == 0
    assert json.loads(out.getvalue()) == {"context": "NUDGE"}, out.getvalue()
    assert queries == [CORRECTION], queries
    assert [p["user_message"] for p in prepared] == [CORRECTION], (
        "hermes hook withholds the text from live capture", prepared)


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
