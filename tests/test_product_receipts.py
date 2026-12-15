"""Public MCP contract checks for capture outcome lookup (#616).

The writer is a deterministic spy, not a PostgreSQL substitute: these checks
exercise registration, identity routing and read-only resolution.  Atomicity
and database permissions require the separate real-PostgreSQL gate.
"""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import _store_guard  # noqa: F401
sys.path.insert(0, str(ROOT / "hermes-plugin" / "server"))

NS = "project:receipt-test"
OTHER_NS = "project:other"
INSTANCE = "e7311c2a-11c9-41ea-ae85-5ab566e42810"
OTHER_INSTANCE = "f7311c2a-11c9-41ea-ae85-5ab566e42810"
OP = "6c4759e5-3898-4d0d-bc17-5f65e52ac18f"
MISSING = "6c4759e5-3898-4d0d-bc17-5f65e52ac190"
MID = "3bf5c50f-93bc-4652-9139-8b832f7c7073"
CONTENT = "private receipt test content should never appear in status"


class Reader:
    schema_version = 20


class Writer:
    """A deliberately small authority spy with an atomic receipt/effect."""
    capture_outcome_available = True
    def __init__(self):
        self._bound_instance = UUID(INSTANCE)
        self.authority_instance = UUID(INSTANCE)
        self.receipts = {}
        self.requests = {}
        self.return_committed = False
        self.effects = []
        self.add_calls = []
        self.lookup_calls = []
        self.model_calls = 0
        self.delay = False
        self.unavailable = False

    async def add_memory(self, principal, operation, namespace, request, *, budget_s):
        from postgres_passive import AuthorityOutcomeUnknown
        self.add_calls.append((principal, str(operation), namespace, dict(request)))
        key = (principal, str(operation), namespace)
        response = {"id": MID, "result": "stored"}
        if key in self.receipts:
            # Model the durable fingerprint check: a changed request cannot
            # inherit the original receipt, and an exact replay has no effect.
            if self.requests[key] != request:
                return {"status": "refused"}
            return {"status": "committed", "response": response}
        self.model_calls += 1
        self.requests[key] = dict(request)
        self.receipts[key] = {"outcome": "committed", **response}
        self.effects.append((MID, namespace, request["content"]))
        if self.return_committed:
            return {"status": "committed", "response": response}
        # Model a lost reply after commit, or an as-yet invisible receipt.
        if self.delay:
            self.receipts.pop(key)
            self.effects.clear()
        raise AuthorityOutcomeUnknown()

    async def resolve_add(self, principal, operation, namespace, *, budget_s):
        from postgres_passive import AuthorityUnavailable
        self.lookup_calls.append((principal, str(operation), namespace))
        if self.unavailable:
            raise AuthorityUnavailable("authority unavailable")
        return self.receipts.get((principal, str(operation), namespace), {"outcome": "unknown"})


@pytest.fixture
def setup_server(tmp_path, monkeypatch):
    import mcp_server
    for name in ("ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_POSTGRES_DSN",
                 "ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO", "ZMEM_MCP_POSTGRES_WRITER_CONNINFO",
                 "ZMEM_REMOTE_URL", "ZMEM_MCP_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZMEM_HOME", str(ROOT))
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.setenv("ZMEM_MCP_TOKEN", "receipt-test-token")
    tokens = tmp_path / "principals.json"
    tokens.write_text(json.dumps({
        "receipt-test-token": {"principal": "alice", "host": "test-host",
                               "harness": "claude", "namespaces": [NS]},
        "receipt-other-token": {"principal": "bob", "host": "test-host",
                                "harness": "claude", "namespaces": [NS]},
    }), encoding="utf8")
    tokens.chmod(0o600)
    monkeypatch.setenv("ZMEM_MCP_TOKENS_FILE", str(tokens))
    writer = Writer()
    server = mcp_server.build_server(host="127.0.0.1", port=0,
                                     postgres=Reader(), postgres_writer=writer)
    return mcp_server, server, writer


def call(server, name, principal="alice", **arguments):
    token = SimpleNamespace(client_id=principal) if principal else None
    with mock.patch("mcp.server.auth.middleware.auth_context.get_access_token", return_value=token):
        return asyncio.run(server._tool_manager.call_tool(name, arguments, context=None))


def lookup(server, operation=OP, authority=INSTANCE, namespace=NS, principal="alice"):
    return call(server, "resolve_add", principal=principal, operation_id=operation,
                authority_instance=authority, namespace=namespace)


def add(server):
    return call(server, "add", type="fact", content=CONTENT, namespace=NS,
                operation_id=OP, authority_instance=INSTANCE)


def assert_unknown(result):
    assert result.get("outcome") == "unknown", result
    assert "id" not in result
    advice = json.dumps(result).lower()
    assert "resolve" in advice, result
    assert CONTENT not in json.dumps(result)


def test_resolve(setup_server):
    _, server, writer = setup_server
    hello = call(server, "hello")
    assert "capture_outcome_v1" in hello["capabilities"]
    assert hello["capture_authority_instance"] == INSTANCE
    assert "resolve_add" in {tool.name for tool in server._tool_manager.list_tools()}
    assert hello["operations"]["resolve_add"]["retry"] == "safe"
    initial = add(server)
    assert initial.get("outcome") == "unknown", initial
    assert writer.add_calls[0][0:3] == ("alice", OP, NS)
    before = list(writer.effects), writer.model_calls, len(writer.add_calls)
    for _ in range(2):
        result = lookup(server)
        assert result["outcome"] == "committed", result
        assert result["id"] == MID and result["result"] == "stored"
        assert CONTENT not in json.dumps(result)
        assert (writer.effects, writer.model_calls, len(writer.add_calls)) == before
    assert writer.lookup_calls == [("alice", OP, NS)] * 2
    assert hello["operations"]["add"]["retry"] == "reconcile"
    # Explicit exact replay is a compatibility property, not retry advice.
    replay = add(server)
    assert replay == {"id": MID, "result": "stored"}
    assert len(writer.add_calls) == 2 and writer.model_calls == 1
    assert writer.effects == before[0]
    changed = call(server, "add", type="fact", content=CONTENT + " changed",
                   namespace=NS, operation_id=OP, authority_instance=INSTANCE)
    assert MID not in json.dumps(changed), changed
    assert writer.model_calls == 1 and writer.effects == before[0]


def test_unknown(setup_server):
    _, server, writer = setup_server
    assert_unknown(lookup(server, operation=MISSING))
    writer.delay = True
    assert add(server).get("outcome") == "unknown"
    assert_unknown(lookup(server))
    # A later committed receipt can be observed without another add.
    writer.receipts[("alice", OP, NS)] = {
        "outcome": "committed", "id": MID, "result": "stored"}
    assert lookup(server)["outcome"] == "committed"
    writer.unavailable = True
    assert_unknown(lookup(server))
    assert len(writer.add_calls) == 1 and writer.model_calls == 1


def test_bound(setup_server):
    mcp_server, server, writer = setup_server
    add(server)
    for arguments in ({"principal": "bob"}, {"namespace": OTHER_NS},
                      {"authority": OTHER_INSTANCE}, {"principal": ""}):
        result = lookup(server, **arguments)
        assert MID not in json.dumps(result), result
        assert CONTENT not in json.dumps(result), result
    assert len(writer.add_calls) == 1 and writer.model_calls == 1
    # Invalid or unpaired identities and a different authority must never
    # reach the writer, even when a receipt with this operation already exists.
    invalid_pairs = [
        {"operation_id": OP.upper(), "authority_instance": INSTANCE.upper()},
        {"operation_id": "00000000-0000-0000-0000-000000000000",
         "authority_instance": INSTANCE},
        {"operation_id": OP, "authority_instance": "00000000-0000-0000-0000-000000000000"},
        {"operation_id": OP},
        {"authority_instance": INSTANCE},
        {"operation_id": OP, "authority_instance": OTHER_INSTANCE},
    ]
    for identity in invalid_pairs:
        calls_before = len(writer.add_calls), len(writer.lookup_calls)
        result = call(server, "add", type="fact", content=CONTENT,
                      namespace=NS, **identity)
        assert MID not in json.dumps(result), result
        assert (len(writer.add_calls), len(writer.lookup_calls)) == calls_before
    for identity in (invalid_pairs[0], invalid_pairs[1], invalid_pairs[2], invalid_pairs[5]):
        calls_before = len(writer.add_calls), len(writer.lookup_calls)
        result = call(server, "resolve_add", namespace=NS, **identity)
        assert MID not in json.dumps(result), result
        assert (len(writer.add_calls), len(writer.lookup_calls)) == calls_before

    # A legacy add on this same capable writer still gets a new server UUID
    # and the historical response without any outcome envelope.
    writer.return_committed = True
    legacy_result = call(server, "add", type="fact", content="legacy capture",
                         namespace=NS)
    assert legacy_result == {"id": MID, "result": "stored"}
    generated = writer.add_calls[-1][1]
    assert str(UUID(generated)) == generated and UUID(generated).int != 0
    assert generated != OP
    read_only = mcp_server.build_server(host="127.0.0.1", port=0,
                                        postgres=Reader(), postgres_writer=None)
    sqlite = mcp_server.build_server(host="127.0.0.1", port=0)
    disabled_writer = Writer()
    disabled_writer.capture_outcome_available = False
    disabled = mcp_server.build_server(host="127.0.0.1", port=0,
                                      postgres=Reader(), postgres_writer=disabled_writer)
    for legacy in (read_only, sqlite, disabled):
        hello = call(legacy, "hello")
        assert "capture_outcome_v1" not in hello["capabilities"]
        assert "resolve_add" not in {tool.name for tool in legacy._tool_manager.list_tools()}
