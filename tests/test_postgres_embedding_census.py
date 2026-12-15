"""Guard the PostgreSQL census public contract and independent admission."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from threading import BoundedSemaphore, Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hermes-plugin/server"))
sys.path.insert(0, str(ROOT / "skills/memory/scripts"))
from postgres_passive import AuthorityBusy, AuthorityUnavailable, PostgresPassiveAuthority, _DaemonWorkQueue

NAMESPACE = "project:census-test"
INSTANCE = UUID(int=1)
GRANT = UUID(int=2)


def report(**changes):
    return {
        "status": "ready", "namespace": NAMESPACE, "instance": str(INSTANCE),
        "generation": 3, "grant_id": str(GRANT), "grant_epoch": 4,
        "active_rows": 2, "with_stored_embedding": 1, "without_stored_embedding": 1,
        **changes,
    }


def fake_authority(results):
    authority = object.__new__(PostgresPassiveAuthority)
    authority._embedding_census_available = True
    authority._bound_instance = INSTANCE
    authority._fetch_json = Mock(side_effect=results)
    connection = Mock()

    async def request(operation, budget_s, *, census):
        assert census
        return operation(connection, perf_counter() + 1)

    authority._request = request
    return authority, connection


def test_report_revalidated_before_release():
    authority, connection = fake_authority([report(), {"status": "ready"}])
    result = asyncio.run(authority.embedding_census("alice", NAMESPACE, budget_s=None))
    assert result["active_rows"] == 2
    assert "grant_id" not in result and "grant_epoch" not in result
    connection.execute.assert_called_once_with("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    connection.rollback.assert_called_once_with()
    assert authority._fetch_json.call_args.args[-1] == ("alice", NAMESPACE, INSTANCE, 3, GRANT, 4)


@pytest.mark.parametrize("changes", [
    {"status": "refused"}, {"namespace": "project:other"}, {"instance": str(UUID(int=99))},
    {"active_rows": 3}, {"with_stored_embedding": True},
    {"with_stored_embedding": -1, "without_stored_embedding": 3},
])
def test_invalid_report_never_released(changes):
    authority, _ = fake_authority([report(**changes)])
    with pytest.raises(AuthorityUnavailable, match="census was refused"):
        asyncio.run(authority.embedding_census("alice", NAMESPACE, budget_s=None))
    assert authority._fetch_json.call_count == 1


def test_revalidation_refusal_never_releases_counts():
    authority, connection = fake_authority([report(), {"status": "refused"}])
    with pytest.raises(AuthorityUnavailable, match="authority changed"):
        asyncio.run(authority.embedding_census("alice", NAMESPACE, budget_s=None))
    connection.rollback.assert_called_once_with()


def test_capability_and_safe_retry_metadata(tmp_path, monkeypatch):
    import mcp_server

    token_file = tmp_path / "principals.json"
    token_file.write_text(json.dumps({
        "fixture-token": {"principal": "alice", "host": "test-host", "harness": "codex",
                          "namespaces": [NAMESPACE]},
    }), encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("ZMEM_HOME", str(ROOT))
    monkeypatch.setenv("ZMEM_DATA", str(tmp_path))
    monkeypatch.setenv("ZMEM_STORE", str(tmp_path / "store.sqlite"))
    monkeypatch.setenv("ZMEM_MCP_TOKENS_FILE", str(token_file))
    for available in (False, True):
        census = AsyncMock(return_value={"status": "ready"})
        reader = SimpleNamespace(embedding_census_available=available, embedding_census=census)
        server = mcp_server.build_server(host="127.0.0.1", port=0, postgres=reader)
        tools = {tool.name for tool in server._tool_manager.list_tools()}
        with patch("mcp.server.auth.middleware.auth_context.get_access_token",
                   return_value=SimpleNamespace(client_id="alice")):
            hello = asyncio.run(server._tool_manager.call_tool("hello", {}, context=None))
            assert ("embedding_census" in tools) is available
            assert ("embedding_census_v1" in hello["capabilities"]) is available
            assert ("embedding_census" in hello["operations"]) is available
            if available:
                assert hello["operations"]["embedding_census"]["retry"] == "safe"
                refused = asyncio.run(server._tool_manager.call_tool(
                    "embedding_census", {"namespace": "project:other"}, context=None,
                ))
                assert refused == {"status": "unavailable", "reason": "scope-denied"}
                census.assert_not_awaited()


def test_saturated_or_cancelled_census_cannot_block_ack():
    authority = object.__new__(PostgresPassiveAuthority)
    authority._slots = BoundedSemaphore(1)
    authority._census_slots = BoundedSemaphore(1)
    authority._executor = _DaemonWorkQueue(1, 1)
    authority._census_executor = _DaemonWorkQueue(1, 1)
    authority._database_errors = ()
    authority._timeouts = ()
    entered, release = Event(), Event()

    class Pool:
        @contextmanager
        def connection(self, *, timeout):
            yield self

    authority._pool = Pool()
    authority._census_pool = Pool()

    def blocked_census(connection, expiry):
        assert connection is authority._census_pool
        entered.set()
        assert release.wait(3)

    def fetch_ack(connection, expiry, statement, params):
        assert connection is authority._pool
        assert "ack_v1" in statement
        return {"status": "committed"}

    authority._fetch_json = fetch_ack

    async def exercise():
        census = asyncio.create_task(authority._request(blocked_census, None, census=True))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            census.cancel()
            with pytest.raises(asyncio.CancelledError):
                await census
            with pytest.raises(AuthorityBusy):
                await authority._request(blocked_census, None, census=True)
            assert await authority.ack("alice", str(UUID(int=3)), frozenset({NAMESPACE}), budget_s=None) == {
                "status": "committed",
            }
        finally:
            release.set()
            if not census.done():
                census.cancel()
                await asyncio.gather(census, return_exceptions=True)

    try:
        asyncio.run(exercise())
    finally:
        authority._census_executor.shutdown(wait=True, cancel_futures=True)
        authority._executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("failure", ["construct", "worker", "open"])
def test_census_initialization_failure_preserves_shared_authority(failure, caplog):
    class Pool:
        def __init__(self, *, fail_open=False):
            self.fail_open = fail_open
            self.closed = False

        def open(self):
            if self.fail_open:
                raise OSError("fixture private detail")

        def close(self, *, timeout):
            self.closed = True

        @contextmanager
        def connection(self, *, timeout):
            assert not self.closed
            yield self

    shared_pool = Pool()
    census_pool = Pool(fail_open=failure == "open")

    def pool_factory(conninfo, *, name, **kwargs):
        if name == "zmem-census":
            if failure == "construct":
                raise ValueError("fixture private detail")
            return census_pool
        assert name == "zmem-passive"
        return shared_pool

    def queue_factory(workers, capacity):
        if failure == "worker" and workers == 1:
            raise RuntimeError("fixture private detail")
        return _DaemonWorkQueue(workers, capacity)

    def fetch(connection, expiry, statement, params):
        assert connection is shared_pool
        if statement.startswith("SELECT zmem_passive.ack_v1"):
            return {"status": "committed"}
        return {
            "authority": {"abi": 1, "instance": str(INSTANCE)},
            "bound_role": True, "allowed": True, "restricted": True,
            "embedding_census": True,
        }

    modules = {
        "psycopg": SimpleNamespace(Error=OSError),
        "psycopg.errors": SimpleNamespace(QueryCanceled=TimeoutError),
        "psycopg_pool": SimpleNamespace(
            ConnectionPool=pool_factory, PoolTimeout=TimeoutError, TooManyRequests=RuntimeError,
        ),
    }
    with patch.dict(sys.modules, modules), patch("postgres_passive._DaemonWorkQueue", queue_factory):
        authority = PostgresPassiveAuthority("fixture-connection")
        authority._fetch_json = fetch
        try:
            assert asyncio.run(authority.bind_authority()) == INSTANCE
            assert not authority.embedding_census_available
            assert authority._census_pool is None and authority._census_executor is None
            assert census_pool.closed is (failure != "construct")
            assert "PostgreSQL census initialization failed" in caplog.text
            assert "fixture private detail" not in caplog.text
            assert not shared_pool.closed
            ack = asyncio.run(authority.ack("alice", str(UUID(int=3)), frozenset({NAMESPACE}), budget_s=None))
            assert ack == {"status": "committed"}
        finally:
            authority.close()


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
