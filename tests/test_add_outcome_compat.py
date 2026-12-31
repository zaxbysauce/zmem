"""Compatibility checks for the opt-in add outcome projection."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)

from _product_write_support import CLI_TIMEOUT_S, NS, add, cli


def test_legacy_capture_replay_keeps_exact_json_contract_when_flag_off(cli):
    operation = ("--capture-mode", "auto", "--capture-op-id", str(uuid.uuid4()))
    content = "Keep the retry on the same capture operation"
    first = add(cli, content, *operation, include_outcome=False)
    replayed = add(cli, content, *operation, include_outcome=False)

    expected = {
        "ok": True,
        "id": first["id"],
        "result": "stored",
        "warnings": [],
    }
    assert first == replayed == expected


def test_fresh_opted_in_add_reports_stored_without_actions(cli):
    result = add(cli, "The first accepted fact is stored")

    assert result["add_outcome_version"] == 1
    assert result["write_outcome"] == "stored"
    assert result["fold_relation"] is None
    assert result["incoming_content"] == "stored"
    assert result["next_actions"] == []


def test_capture_projection_toggle_does_not_write_again(cli, tmp_path):
    operation = ("--capture-mode", "auto", "--capture-op-id", str(uuid.uuid4()))
    content = "One captured fact remains one row"
    legacy = add(cli, content, *operation, include_outcome=False)
    database = tmp_path / "store.sqlite"

    with sqlite3.connect(database) as connection:
        before = connection.execute(
            "SELECT id, content, ingestion_ts, state_rev FROM memory "
            "WHERE id=? AND superseded_at IS NULL",
            (legacy["id"],),
        ).fetchone()

    projected = add(cli, content, *operation, include_outcome=True)
    legacy_replay = add(cli, content, *operation, include_outcome=False)

    with sqlite3.connect(database) as connection:
        after = connection.execute(
            "SELECT id, content, ingestion_ts, state_rev FROM memory "
            "WHERE id=? AND superseded_at IS NULL",
            (legacy["id"],),
        ).fetchone()
        live_count = connection.execute(
            "SELECT COUNT(*) FROM memory "
            "WHERE namespace=? AND superseded_at IS NULL",
            (NS,),
        ).fetchone()[0]

    assert projected["id"] == legacy["id"]
    assert projected["write_outcome"] == "replayed"
    assert projected["fold_relation"] is None
    assert projected["incoming_content"] == "stored"
    assert projected["next_actions"] == []
    assert legacy_replay == legacy
    assert after == before
    assert live_count == 1


def _sqlite_vec_available():
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        return False
    return True


def _run_cli(store, tmp_path, env, *args, parse_json=True, expected=0):
    stdout = tmp_path / f"stdout-{uuid.uuid4().hex}"
    stderr = tmp_path / f"stderr-{uuid.uuid4().hex}"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(store), *args],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            env=env,
            timeout=CLI_TIMEOUT_S,
            check=False,
        )
    assert stdout.stat().st_size < 32768
    assert stderr.stat().st_size < 32768
    message = stderr.read_text(encoding="utf-8")
    assert result.returncode == expected, message
    if not parse_json:
        return message
    return json.loads(stdout.read_text(encoding="utf-8"))


@pytest.mark.skipif(
    not _sqlite_vec_available(),
    reason="sqlite-vec is required for the real semantic candidate path",
)
def test_real_non_exact_cli_fold_reports_inspect_action(tmp_path):
    repository = Path(__file__).resolve().parents[1]
    store = repository / "skills" / "memory" / "scripts" / "store.py"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("ZMEM_")
        and key not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")
    }
    env.update(
        ZMEM_STORE=str(tmp_path / "store.sqlite"),
        ZMEM_DATA=str(tmp_path),
        ZMEM_MODELS_DIR=str(tmp_path / "no-models"),
        ZMEM_EMBED_PROFILE="fake",
        ZMEM_DEDUP_THRESHOLD="0.90",
        ZMEM_MODEL_AUTODOWNLOAD="0",
        ZMEM_WRITE_EMBEDDING_WORKER="0",
        ZMEM_AUTO_REKEY="0",
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        PYTHONIOENCODING="utf-8",
    )
    _run_cli(store, tmp_path, env, "init", parse_json=False)

    keeper = _run_cli(
        store, tmp_path, env, "add", "--namespace", NS, "--type", "fact",
        "--content", "shared prefix tokens for the detector floor probe row one",
        "--signal", "test", "--json", "--include-outcome",
    )
    folded = _run_cli(
        store, tmp_path, env, "add", "--namespace", NS, "--type", "fact",
        "--content",
        "shared prefix tokens for the detector floor probe row one tail",
        "--signal", "test", "--json", "--include-outcome",
    )

    assert folded["id"] == keeper["id"]
    assert folded["result"] == "deduped"
    assert folded["write_outcome"] == "folded"
    assert folded["fold_relation"] == "non_exact"
    assert folded["incoming_content"] == "not_stored"
    assert folded["next_actions"] == ["inspect_keeper"]

    with sqlite3.connect(tmp_path / "store.sqlite") as connection:
        current = connection.execute(
            "SELECT content FROM memory WHERE id=? AND superseded_at IS NULL",
            (keeper["id"],),
        ).fetchone()
        live_count = connection.execute(
            "SELECT COUNT(*) FROM memory "
            "WHERE namespace=? AND superseded_at IS NULL",
            (NS,),
        ).fetchone()[0]
    assert current == ("shared prefix tokens for the detector floor probe row one",)
    assert live_count == 1

    # Validate actions on an actual paraphrase and a genuinely different
    # subject. The long common context makes the fake-vector comparison
    # deterministic while the changed connective keeps normalized text distinct.
    paraphrase_ns = NS + "-paraphrase"
    arguments = ("add", "--namespace", paraphrase_ns, "--type", "fact",
                 "--signal", "test", "--json", "--include-outcome")
    prefix = "As part of the scheduled backup workflow, the service writes the archive to the backup disk "
    original = _run_cli(store, tmp_path, env, *arguments,
                        "--content", prefix + "after validation succeeds")
    paraphrase = _run_cli(store, tmp_path, env, *arguments,
                          "--content", prefix + "once validation succeeds")
    unrelated = _run_cli(store, tmp_path, env, *arguments,
                          "--content", "Cedar trees produce cones containing seeds")
    assert paraphrase["id"] == original["id"]
    assert paraphrase["fold_relation"] == "non_exact"
    assert paraphrase["next_actions"] == ["inspect_keeper"]
    assert unrelated["id"] != original["id"]
    assert unrelated["write_outcome"] == "stored"
    assert unrelated["next_actions"] == []


def test_outcome_without_json_refuses_before_local_write(cli, tmp_path):
    _, error = cli("add", "--namespace", NS, "--type", "fact",
                   "--content", "The incompatible request must not write",
                   "--include-outcome", expected=2, parse=False)
    assert "--include-outcome requires --json" in error
    with sqlite3.connect(tmp_path / "store.sqlite") as connection:
        assert connection.execute("SELECT COUNT(*) FROM memory").fetchone()[0] == 0


def test_fleet_queue_refuses_write_outcome_before_enqueuing(tmp_path):
    store = Path(__file__).resolve().parents[1] / "skills/memory/scripts/store.py"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ZMEM_") and k not in ("CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
    env.update(ZMEM_REMOTE_URL="http://127.0.0.1:9",
               ZMEM_DATA=str(tmp_path), HOME=str(tmp_path), USERPROFILE=str(tmp_path),
               ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_REKEY="0")
    for flag in ("--include-outcome", "--inspect-spelling"):
        error = _run_cli(store, tmp_path, env, "add", "--namespace", NS, "--type", "fact",
                         "--content", "The refused fleet request must not queue", "--json",
                         flag, parse_json=False, expected=2)
        assert flag + " is not supported in remote mode" in error
    assert not list(tmp_path.rglob("ops-*.jsonl"))
    assert not (tmp_path / "store.sqlite").exists()

def test_sqlite_mcp_reply_needs_no_storelib_import(cli, monkeypatch):
    import builtins

    pytest.importorskip("mcp")
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("ZMEM_HOME", str(root))
    monkeypatch.syspath_prepend(str(root / "hermes-plugin/server"))
    import mcp_server

    parsed = add(cli, "Receipt populated by the real SQLite CLI")
    original_import = builtins.__import__

    def block_module_import(name, *args, **kwargs):
        if name == "storelib.add_outcome":
            raise ModuleNotFoundError(name)
        return original_import(name, *args, **kwargs)

    with monkeypatch.context() as isolated:
        isolated.setattr(builtins, "__import__", block_module_import)
        response = mcp_server._write_response(
            {"ok": True, "stdout": json.dumps(parsed)},
            ok_result="stored", include_outcome=True,
        )
    assert response["id"] == parsed["id"]
    assert response["write_outcome"] == "stored"
    assert response["incoming_content"] == "stored"


def test_sqlite_mcp_add_subprocess_deadline_has_unknown_outcome(monkeypatch):
    pytest.importorskip("mcp")
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("ZMEM_HOME", str(root))
    monkeypatch.syspath_prepend(str(root / "hermes-plugin/server"))
    import mcp_server

    calls = []

    def expire(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(
            argv, kwargs["timeout"], output=b"[zmem] added memory fixture-id",
        )

    monkeypatch.setattr(mcp_server.subprocess, "run", expire)
    command = ["add", "--json", "--include-outcome"]
    killed = mcp_server._run_store(command, timeout=0.2)
    normal = mcp_server._write_response(killed, ok_result="stored")
    opt_in = mcp_server._write_response(killed, ok_result="stored", include_outcome=True)
    assert normal["error"] == "deadline_exceeded"
    assert "fixture-id" in normal["detail"]
    assert opt_in == {**normal, "outcome": "unknown"}
    never_started = {
        "ok": False, "error": "deadline_exceeded", "returncode": 504, "stderr": "",
    }
    assert "outcome" not in mcp_server._write_response(
        never_started, ok_result="stored", include_outcome=True,
    )
    assert len(calls) == 1 and calls[0][-len(command):] == command
