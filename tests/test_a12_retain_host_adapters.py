"""Issue #718: Codex and DeepSeek sessions give auto-retain candidates.

Codex records come from the captured rollout in docs/host-gate-evidence.
DeepSeek records use the dsh-session 0.2.1-rc.2 event shape
({type, seq, time, data}; a user/message's data IS the message).
"""
from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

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
    common = ["--namespace", NS, "--session", "s", "--host", host]
    rows = _cli(scratch, ["retain-adapt", "--input", "-"] + common, payload)
    out = _cli(scratch, ["retain", "--input", "-"] + common, rows)
    queue = json.loads(_cli(scratch, [
        "queue-list", "--namespace", NS, "--json"], ""))["items"]
    return json.loads(out), queue


def _jsonl(records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)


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
    assert result == {"count": 1, "ok": True}, result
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
    assert result == {"count": 1, "ok": True}, result
    assert [i["message"] for i in queue] == [CORRECTION], queue


def test_deepseek_tool_errors_aggregate():
    records = [_error_event(n, "connection refused by the api") for n in (1, 2)]
    result, queue = _pipeline("deepseek", _jsonl(records))
    assert result == {"count": 1, "ok": True}, result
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
    assert result == {"count": 2, "ok": True}, result
    assert CORRECTION in [i["message"] for i in queue], queue
    assert "outcome" in [i["class"] for i in queue], queue


def test_unreadable_input_is_reported():
    unreadable = {"count": 0, "ok": True, "reason": "no_readable_records"}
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
    assert result == {"count": 0, "ok": True}, result


if __name__ == "__main__":
    for _name, _test in list(globals().items()):
        if _name.startswith("test_") and callable(_test):
            _test()
            print("ok", _name)
