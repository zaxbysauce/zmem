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
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
HOOK = REPO_ROOT / "hooks" / "zmem-capture-correction.sh"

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


def _bash():
    from test_recall_hook_behavior import _resolve_bash
    bash = _resolve_bash()
    assert bash, "no bash available to run the capture hook"
    return bash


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
    })
    env.update(extra)
    return env


def _run_hook(env, prompt):
    done = subprocess.run(
        [_bash(), str(HOOK)], input=json.dumps({"prompt": prompt}),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout + done.stderr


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


def _main():
    for name, check in list(globals().items()):
        if name.startswith("test_") and callable(check):
            check()
            print("PASS", name)


if __name__ == "__main__":
    _main()
