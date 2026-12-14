"""Machine-readable add receipts through the public CLI."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import uuid

from _product_write_support import NS, add, cli  # noqa: F401


def test_exact(cli, tmp_path):
    original = add(cli, "Always   check   the types")
    retry = add(cli, "always check the TYPES")
    assert retry["id"] == original["id"]
    assert retry["result"] == "deduped"
    assert retry["fold_relation"] == "normalized_equal"
    assert retry["incoming_content"] == "already_present"
    keeper, _ = cli("get", "--id", original["id"])
    assert keeper["content"] == "Always   check   the types"
    with closing(sqlite3.connect(tmp_path / "store.sqlite")) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM memory WHERE namespace=? AND superseded_at IS NULL",
            (NS,),
        ).fetchone()[0] == 1


def test_different(cli):
    # Existing #472 regression pair. Supply the equivalent ranked candidate
    # without relying on sqlite-vec being installed on the remote runner.
    original = add(cli, "papa")
    rejected = add(cli, "romeo", candidate=original["id"])
    assert rejected["id"] == original["id"]
    assert rejected["result"] == "deduped"
    assert rejected["fold_relation"] == "non_exact"
    assert rejected["incoming_content"] == "not_stored"
    assert "inspect_keeper" in rejected["next_actions"]
    keeper, _ = cli("get", "--id", original["id"])
    assert keeper["content"] == "papa"


def test_clients(cli):
    key = str(uuid.uuid4())
    args = ("--capture-mode", "auto", "--capture-op-id", key)
    fresh = add(cli, "Always check the types", *args)
    replayed = add(cli, "Always check the types", *args)
    assert fresh["result"] == replayed["result"] == "stored"
    assert fresh["id"] == replayed["id"]
    assert fresh["add_outcome_version"] == replayed["add_outcome_version"] == 1
    assert fresh["write_outcome"] == "stored"
    assert replayed["write_outcome"] == "replayed"
    folded = add(cli, "Always   check the TYPES")
    assert folded["write_outcome"] == "folded"


def test_fold_replay_is_truthful(cli):
    key = str(uuid.uuid4())
    original = add(cli, "Always check the types")
    args = ("--capture-mode", "auto", "--capture-op-id", key)
    first = add(cli, "always   CHECK the types", *args)
    second = add(cli, "always   CHECK the types", *args)
    assert first["id"] == second["id"] == original["id"]
    assert first["result"] == second["result"] == "deduped"
    assert first["fold_relation"] == "normalized_equal"
    assert second["write_outcome"] == "replayed"
    assert second["fold_relation"] is None
    assert second["incoming_content"] == "unavailable"


def test_registered_mcp_add(cli, tmp_path, monkeypatch):
    # The public tool dispatcher from the supported MCP SDK, without a listener.
    # The add tool invokes the real public CLI on the same disposable store.
    root = Path(__file__).resolve().parents[1]
    for name in ("ZMEM_REMOTE_URL", "ZMEM_MCP_URL", "ZMEM_MCP_TOKENS_FILE",
                 "ZMEM_PG_PASSIVE_DSN", "ZMEM_PG_PASSIVE_PRINCIPAL_MAP"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "ZMEM_HOME": str(root),
        "ZMEM_STORE": str(tmp_path / "store.sqlite"),
        "ZMEM_DATA": str(tmp_path),
        "ZMEM_MCP_TOKEN": "disposable-product-test",
        "ZMEM_EMBED_PROFILE": "fake",
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_WRITE_EMBEDDING_WORKER": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.syspath_prepend(str(root / "hermes-plugin" / "server"))
    import mcp_server

    server = mcp_server.build_server(host="127.0.0.1", port=0, use_tls=False)

    def put(content, include_outcome=True):
        return asyncio.run(server._tool_manager.call_tool(
            "add", {"namespace": NS, "type": "fact", "content": content,
                    "signal": "test", **({"include_outcome": True} if include_outcome else {})},
            context=None,
        ))

    legacy = put("A previous unrelated fact", include_outcome=False)
    assert legacy["result"] == "stored"
    assert "add_outcome_version" not in legacy
    stored = put("Always check the types")
    folded = put("always CHECK   the types")
    assert stored["result"] == "stored"
    assert folded["result"] == "deduped"
    assert folded["id"] == stored["id"]
    assert folded["write_outcome"] == "folded"
    assert folded["fold_relation"] == "normalized_equal"
    assert folded["incoming_content"] == "already_present"


def test_legacy_cli_is_unchanged(cli):
    stored = add(cli, "Always check the types", include_outcome=False)
    repeated = add(cli, "Always CHECK the types", include_outcome=False)
    assert stored["result"] == "stored"
    assert repeated["result"] == "deduped"
    assert repeated["id"] == stored["id"]
    assert set(repeated) == {"ok", "id", "result", "warnings"}
