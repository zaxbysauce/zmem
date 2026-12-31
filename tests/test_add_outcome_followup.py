"""Spelling inspection for folded adds, and one confirmed-add rule (issue #644).

The registered MCP tools run on the real SDK when it is installed, and on a
minimal registration stand-in when it is not. PostgreSQL uses a stand-in
authority; tests/frozen/run_557_pg_gateway.py is the real database run.
"""
import asyncio
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
import types
import uuid

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)

from _product_write_support import NS, add, cli  # noqa: F401


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
SERVER = ROOT / "hermes-plugin" / "server"
HELPER = SCRIPTS / "storelib" / "add_outcome.py"
ASK = ("--inspect-spelling",)
FOLDED = {
    "result": "deduped", "write_outcome": "folded",
    "fold_relation": "normalized_equal", "incoming_content": "already_present",
}


def _assert_fold(receipt, keeper, actions, version=2):
    assert receipt["id"] == keeper, receipt
    assert {key: receipt[key] for key in FOLDED} == FOLDED, receipt
    assert receipt["add_outcome_version"] == version, receipt
    assert receipt["next_actions"] == actions, receipt


def _assert_no_text(receipt, *texts):
    wire = json.dumps(receipt)
    for text in texts:
        assert text.strip() not in wire, wire


def _stored_text(tmp_path, memory_id):
    with closing(sqlite3.connect(tmp_path / "store.sqlite")) as conn:
        return conn.execute("SELECT content FROM memory WHERE id=?", (memory_id,)).fetchone()[0]


def _stub_mcp(monkeypatch):
    class FastMCP:
        def __init__(self, *args, **kwargs):
            self.tools = {}
            self._tool_manager = self

        def tool(self, name=None):
            def register(function):
                self.tools[name or function.__name__] = function
                return function
            return register

        def custom_route(self, *args, **kwargs):
            return lambda function: function

        async def call_tool(self, name, arguments, context=None):
            return await self.tools[name](**arguments)

    def module(name, **attributes):
        value = types.ModuleType(name)
        value.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, value)

    class Token:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    module("mcp")
    module("mcp.server")
    module("mcp.server.auth")
    module("mcp.server.auth.provider", AccessToken=Token, TokenVerifier=object)
    module("mcp.server.auth.settings", AuthSettings=lambda **kwargs: None)
    module("mcp.server.auth.middleware")
    module("mcp.server.fastmcp", FastMCP=FastMCP)


@pytest.fixture
def server_module(tmp_path, monkeypatch):
    for name in ("ZMEM_REMOTE_URL", "ZMEM_MCP_URL", "ZMEM_MCP_TOKENS_FILE",
                 "ZMEM_MCP_SCOPED_ADD", "ZMEM_PG_PASSIVE_DSN",
                 "ZMEM_PG_PASSIVE_PRINCIPAL_MAP", "CLAUDE_PLUGIN_DATA",
                 "ZCODE_PLUGIN_DATA"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "ZMEM_HOME": str(ROOT), "ZMEM_STORE": str(tmp_path / "store.sqlite"),
        "ZMEM_DATA": str(tmp_path), "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path), "ZMEM_MCP_TOKEN": "disposable-followup-test",
        "ZMEM_EMBED_PROFILE": "fake", "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_WRITE_EMBEDDING_WORKER": "0", "ZMEM_AUTO_REKEY": "0",
        # The 16-d fake vectors rate the per-surface sentences up to 0.90 alike.
        # Only a respelling may fold here, with or without sqlite-vec.
        "ZMEM_DEDUP_THRESHOLD": "0.99",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.syspath_prepend(str(SERVER))
    if importlib.util.find_spec("mcp") is None:
        _stub_mcp(monkeypatch)
    # setitem first, so that teardown removes what this test imports.
    for name in ("mcp_server", "auth"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    return importlib.import_module("mcp_server")


@pytest.fixture
def hermes(server_module, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tests" / "fixtures" / "hermes" / "vendor" / "cdf4c76"))
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_followup_fixture", ROOT / "hermes-plugin" / "__init__.py",
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _provider(hermes, transport=None):
    provider = object.__new__(hermes.ZmemMemoryProvider)
    provider._namespace = NS
    provider._session_id = ""
    provider._transport = transport
    provider._remote_active = lambda: transport is not None
    return provider


def _caller(server):
    def put(content, **extra):
        arguments = {"namespace": NS, "type": "fact", "content": content,
                     "signal": "test", **extra}
        return asyncio.run(server._tool_manager.call_tool("add", arguments, context=None))
    return put


def _sqlite_server(server_module):
    return _caller(server_module.build_server(host="127.0.0.1", port=0, use_tls=False))


def _hub_transport(monkeypatch, put):
    """The real Hermes transport client, delivering to the registered hub tool."""
    from fleet.transport import McpHttp

    client = object.__new__(McpHttp)
    sent = []

    def deliver(name, arguments, reason):
        assert name == "add"
        sent.append(arguments)
        return put(**{k: v for k, v in arguments.items() if v is not None
                      and k not in ("content", "namespace", "type", "signal")},
                   content=arguments["content"])

    monkeypatch.setattr(client, "_explicit_call", deliver)
    return client, sent


class _Authority:
    """Stand-in for the PostgreSQL add functions, with the SQL replay rule."""

    def __init__(self):
        self.rows, self.receipts = [], {}

    def _fetch_json(self, conn, deadline, query, args):
        if ".begin_add_v1(" in query:
            operation, fingerprint = args[3:5]
            if operation in self.receipts:
                previous, result = self.receipts[operation]
                return result if fingerprint == previous else {"status": "refused"}
            return {"status": "ready"}
        if ".add_candidates_v1(" in query:
            return {"status": "ready",
                    "rows": [row for row in self.rows if row["order"] > args[3]][:16]}
        assert ".finish_add_v1(" in query
        operation, fingerprint = args[3:5]
        memory_id, stored = str(args[5]), args[6]
        result = {"status": "committed", "response": json.loads(args[-1])}
        self.receipts[operation] = fingerprint, result
        if stored is not None:
            self.rows.append({
                "id": memory_id, "order": len(self.rows) + 1, "content": stored,
                "embedding": None, "embedding_space": None,
                "projection": json.loads(args[7]), "expiring": False,
            })
        return result


@pytest.fixture
def postgres(server_module, monkeypatch):
    """A registered PostgreSQL MCP add tool over the real writer code."""
    import postgres_add
    from auth import Principal
    from storelib import prepared_embedding

    monkeypatch.setattr(prepared_embedding, "prepare_embedding",
                        lambda _, content: types.SimpleNamespace(
                            content=content, vector_for=lambda _: None, availability=None))
    monkeypatch.setattr(postgres_add, "_entity_set", lambda *args: {"entities": []})
    authority = _Authority()

    async def add_memory(principal, operation, namespace, request, *, budget_s):
        return postgres_add.write_add(
            authority, types.SimpleNamespace(rollback=lambda: None), None,
            principal, namespace, uuid.UUID(int=9), operation, request,
        )

    caller = Principal(principal_id="fixture", host="fixture-host", harness="fixture",
                       namespaces=frozenset([NS]))
    principals = types.SimpleNamespace(by_principal_id=lambda _: caller,
                                       force_reload=lambda: None)
    # The request identity, as the SDK auth middleware would supply it. Patch
    # the real module when there is one: FastMCP imports other names from it.
    name = "mcp.server.auth.middleware.auth_context"
    if getattr(sys.modules["mcp"], "__spec__", None) is None:
        context = types.ModuleType(name)
        monkeypatch.setitem(sys.modules, name, context)
    else:
        context = importlib.import_module(name)
    monkeypatch.setattr(context, "get_access_token",
                        lambda: types.SimpleNamespace(client_id="fixture"), raising=False)
    # Map mode only for this server; a later SQLite server stays in legacy mode.
    with monkeypatch.context() as at_build:
        at_build.setattr(server_module, "resolve_token_auth",
                         lambda: (object(), principals, None))
        server = server_module.build_server(
            host="127.0.0.1", port=0, use_tls=False, postgres=types.SimpleNamespace(),
            postgres_writer=types.SimpleNamespace(add_memory=add_memory,
                                                  capture_outcome_available=False),
        )
    return types.SimpleNamespace(put=_caller(server), authority=authority,
                                 writer=add_memory)


def _check_surface(tmp_path, put, label):
    """A `/Data` keeper and a `/data` caller, then outer whitespace alone."""
    keeper_text = f"Backups for {label} live under /Data"
    first = put(keeper_text, include_outcome=True, inspect_spelling=True)
    assert first["result"] == first["write_outcome"] == "stored", first
    assert first["add_outcome_version"] == 2 and first["next_actions"] == [], first

    old = put(keeper_text.lower(), include_outcome=True)
    _assert_fold(old, first["id"], [], version=1)

    asked = put(keeper_text.lower(), include_outcome=True, inspect_spelling=True)
    _assert_fold(asked, first["id"], ["inspect_keeper"])
    _assert_no_text(asked, keeper_text, keeper_text.lower())

    padded = put(f"  {keeper_text} \n", include_outcome=True, inspect_spelling=True)
    _assert_fold(padded, first["id"], ["inspect_keeper"])
    return first["id"], keeper_text


def test_normalized_fold_spelling_inspection(cli, tmp_path, monkeypatch, server_module,
                                             hermes, postgres):
    # Public CLI.
    keeper = add(cli, "Logs are written to /Data")
    asked = add(cli, "Logs are written to /data", *ASK)
    _assert_fold(asked, keeper["id"], ["inspect_keeper"])
    _assert_no_text(asked, "Logs are written to /Data", "Logs are written to /data")
    assert _stored_text(tmp_path, keeper["id"]) == "Logs are written to /Data"

    # What the caller sent differs from what is stored, also after redaction.
    secret = "The fixture login is password=fixturevalue123 today"
    redacted = add(cli, secret, "--capture-mode", "auto")
    assert "fixturevalue123" not in _stored_text(tmp_path, redacted["id"])
    again = add(cli, secret, "--capture-mode", "auto", *ASK)
    _assert_fold(again, redacted["id"], ["inspect_keeper"])
    _assert_no_text(again, "fixturevalue123")

    # SQLite MCP, on the standalone and the scoped add paths.
    put = _sqlite_server(server_module)
    for scoped in ("0", "1"):
        monkeypatch.setenv("ZMEM_MCP_SCOPED_ADD", scoped)
        memory_id, text = _check_surface(tmp_path, put, f"sqlite {scoped}")
        assert _stored_text(tmp_path, memory_id) == text
    monkeypatch.delenv("ZMEM_MCP_SCOPED_ADD")

    # Hermes local, plain and as a keyed automatic capture.
    local = _provider(hermes)

    def hermes_put(provider, capture=False):
        def call(content, **extra):
            options = {"capture_op_id": str(uuid.uuid4())} if capture else {}
            return json.loads(provider._tool_add(
                {"type": "fact", "content": content, "signal": "test", **extra}, **options))
        return call

    for label, capture in (("hermes", False), ("hermes capture", True)):
        memory_id, text = _check_surface(tmp_path, hermes_put(local, capture), label)
        assert _stored_text(tmp_path, memory_id) == text

    # Hermes transport to the hub: the raw text must reach the comparison.
    client, sent = _hub_transport(monkeypatch, put)
    memory_id, text = _check_surface(
        tmp_path, hermes_put(_provider(hermes, client)), "hermes hub")
    assert _stored_text(tmp_path, memory_id) == text
    assert sent[-1]["inspect_spelling"] is True
    assert "inspect_spelling" not in sent[1]
    assert sent[1]["content"] == sent[1]["content"].strip()

    # PostgreSQL MCP.
    memory_id, text = _check_surface(tmp_path, postgres.put, "postgres")
    assert [row["content"] for row in postgres.authority.rows] == [text]

    # A committed PostgreSQL replay keeps the comparison that was really made.
    request = {"type": "fact", "content": text.lower(), "tags": "", "source_ref": "",
               "signal": "test", "taint": "trusted_internal", "expiry_class": None,
               "inject_until": None, "include_outcome": True,
               "inspect_spelling": "0" * 64}
    operation = uuid.UUID(int=644)

    def send(payload):
        return asyncio.run(postgres.writer("fixture", operation, NS, payload, budget_s=10))

    fresh, replay = send(request), send(request)
    _assert_fold(fresh["response"], memory_id, ["inspect_keeper"])
    assert replay["response"] == {**fresh["response"], "write_outcome": "replayed"}
    assert send(dict(request, inspect_spelling="1" * 64)) == {"status": "refused"}


def test_no_spelling_action_without_difference_evidence(cli, tmp_path, server_module,
                                                        hermes, postgres):
    padded = "  Caches are kept under /Data  "
    keeper = add(cli, padded)
    assert _stored_text(tmp_path, keeper["id"]) == padded
    same = add(cli, padded, *ASK)
    _assert_fold(same, keeper["id"], [])

    # A value that is not a digest would report a difference that is not there.
    _, error = cli("add", "--namespace", NS, "--type", "fact", "--content", padded,
                   "--json", "--inspect-spelling", "A" * 64, expected=2, parse=False)
    assert "lowercase SHA-256" in error
    _, error = cli("add", "--namespace", NS, "--type", "fact", "--content", padded,
                   "--inspect-spelling", expected=2, parse=False)
    assert "--inspect-spelling requires --json" in error

    # The adapters trim their input. The caller sent the stored bytes.
    put = _sqlite_server(server_module)
    _assert_fold(put(padded, include_outcome=True, inspect_spelling=True), keeper["id"], [])
    _assert_fold(json.loads(_provider(hermes)._tool_add(
        {"type": "fact", "content": padded, "signal": "test", "inspect_spelling": True})),
        keeper["id"], [])

    # A replay has no historical comparison.
    operation = ("--capture-mode", "auto", "--capture-op-id", str(uuid.uuid4()))
    fold = add(cli, "caches are kept under /data", *operation, *ASK)
    _assert_fold(fold, keeper["id"], ["inspect_keeper"])
    replay = add(cli, "caches are kept under /data", *operation, *ASK)
    assert replay["id"] == keeper["id"] and replay["write_outcome"] == "replayed"
    assert replay["add_outcome_version"] == 2, replay
    assert replay["fold_relation"] is None and replay["next_actions"] == [], replay

    # The old opt-in keeps the version 1 contract on a differing fold.
    old = add(cli, "CACHES are kept under /data")
    assert old == {
        "ok": True, "id": keeper["id"], "warnings": old["warnings"],
        "add_outcome_version": 1, "next_actions": [], **FOLDED,
    }

    # A non-exact fold keeps its own action under both opt-ins.
    papa = add(cli, "papa")
    non_exact = add(cli, "romeo", *ASK, candidate=papa["id"])
    assert non_exact["fold_relation"] == "non_exact", non_exact
    assert non_exact["next_actions"] == ["inspect_keeper"]
    assert non_exact["add_outcome_version"] == 2

    first = postgres.put("Queues drain into /Data", include_outcome=True)
    assert first["add_outcome_version"] == 1, first
    identical = postgres.put("Queues drain into /Data", include_outcome=True,
                             inspect_spelling=True)
    _assert_fold(identical, first["id"], [])


def _write_helper(home, text):
    path = home / "skills" / "memory" / "scripts" / "storelib" / "add_outcome.py"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")


# The validator of an installation that predates version 2.
_VERSION_1_HELPER = """
def with_add_outcome(response, payload):
    fields = ("add_outcome_version", "write_outcome", "fold_relation",
              "incoming_content", "next_actions")
    if payload.get("add_outcome_version") == 1 and payload.get("next_actions") == []:
        return {**response, **{key: payload[key] for key in fields}}
    return {**response, "add_outcome_status": "unavailable"}
"""


def test_adapter_classifier_single_source_and_fallback_parity(tmp_path, monkeypatch,
                                                              server_module, hermes):
    # One maintained rule: the adapter copies are generated from the helper.
    spec = importlib.util.spec_from_file_location(
        "zmem_sync_add_receipt", ROOT / "scripts" / "sync_add_receipt.py")
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    assert sync.drifted() == []
    for target in sync.TARGETS:
        text = target.read_text(encoding="utf-8")
        assert text.count('payload.get("result") in ("stored", "deduped")') == 1, target
        edited = text.replace('payload.get("ok") is not False', "True", 1)
        assert edited != text and sync.render(edited) == text, target

    from storelib.add_outcome import describe_add

    good = {"id": "keeper", "result": "deduped"}
    version_2 = {**good, **describe_add(deduped=True, exact=True, spelling_differs=True)}
    version_1 = {**good, **describe_add(deduped=True, exact=True)}
    confirmed = [good, {"id": "keeper", "result": "stored", "ok": True}, version_1, version_2]
    unconfirmed = [
        None, [], {}, {"result": "stored"}, {"id": "", "result": "stored"},
        {"id": "  ", "result": "deduped"}, {"id": 7, "result": "stored"},
        {**good, "ok": False}, {**good, "error": "refused"},
        {**good, "result": "quarantined"}, {**good, "result": None},
        {"ok": True, "result": "queued", "op_id": str(uuid.UUID(int=1))},
    ]
    helpers = {
        "present": HELPER.read_text(encoding="utf-8"),
        "absent": None,
        "not_callable": "with_add_outcome = 1\n",
        "no_attribute": "",
        "syntax_error": "def with_add_outcome(:\n",
        "truncated": "def with_add_outcome(response, payload):\n    return undefined_name\n",
        "version_1": _VERSION_1_HELPER,
    }
    legacy = {"id": "keeper", "result": "deduped"}
    refused = {"error": "add_outcome_unconfirmed", "outcome": "unknown"}
    for label, text in helpers.items():
        home = tmp_path / label
        home.mkdir()
        if text is not None:
            _write_helper(home, text)
        monkeypatch.setenv("ZMEM_HOME", str(home))
        monkeypatch.setattr(hermes, "_resolve_zmem_home", lambda: home)
        for payload in confirmed + unconfirmed:
            mcp = server_module._project_add_response(dict(legacy), payload)
            local = hermes._relay_add_outcome(dict(legacy), payload)
            assert mcp == local, (label, payload, mcp, local)
            if label == "version_1" and isinstance(payload, dict):
                continue  # The old validator owns the shape; parity still holds.
            if payload in unconfirmed:
                assert mcp == refused, (label, payload, mcp)
            elif label == "present" and "add_outcome_version" in payload:
                assert mcp["next_actions"] == payload["next_actions"], (label, mcp)
                assert mcp["add_outcome_version"] == payload["add_outcome_version"]
            else:
                assert mcp == {**legacy, "add_outcome_status": "unavailable"}, (label, mcp)
        if label == "version_1":
            assert server_module._project_add_response(dict(legacy), version_2) == {
                **legacy, "add_outcome_status": "unavailable",
            }

    # Explicit errors and durable queue acknowledgements stay as they are.
    failure = {"ok": False, "error": "store_failed", "returncode": 1, "stderr": "refused"}
    assert "error" in server_module._write_response(
        failure, ok_result="stored", include_outcome=True)
    assert "refused" in json.loads(hermes._structured_write_response(
        failure, ok_result="stored", include_outcome=True))["error"]
    assert "scope" in json.loads(hermes._transport_write_response(
        {"error": "scope"}, ok_result="stored", action="Add", include_outcome=True))["error"]
    queued = {"ok": True, "result": "queued", "op_id": "capture"}
    assert json.loads(hermes._structured_write_response(
        {"ok": True, "stdout": json.dumps(queued)}, ok_result="stored",
        capture_op_id="capture", include_outcome=True,
    )) == {"result": "queued", "op_id": "capture"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
