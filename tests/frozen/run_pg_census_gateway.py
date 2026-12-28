"""Exercise the census over one authenticated MCP listener through real PostgreSQL failover."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import sys
from unittest.mock import AsyncMock, patch
from uuid import UUID

from httpx import AsyncClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from psycopg import connect, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from run_557_pg_gateway import serve_gateway


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills/memory/scripts"
NAMESPACE = "project:census-fixture"
NEIGHBOR = "project:census-neighbor"
PRINCIPAL = "census-fixture"
RUNTIME = "zmem_passive_runtime"
WRITER = "zmem_passive_writer"
CENSUS_LOCK_ACQUIRE_OBSERVATION_SECONDS = 0.7


def install(owner):
    assert owner.execute("SHOW server_version_num").fetchone() == ("180004",)
    assert owner.execute("SELECT to_regnamespace('zmem_passive')").fetchone() == (None,)
    passwords = {role: secrets.token_urlsafe(32) for role in (RUNTIME, WRITER)}
    for role, password in passwords.items():
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(password),
        ))
    owner.execute("""
        CREATE ROLE zmem_passive_grant_admin NOLOGIN NOSUPERUSER;
        CREATE ROLE zmem_passive_owner NOLOGIN NOSUPERUSER;
        GRANT CREATE ON DATABASE postgres TO zmem_passive_owner;
    """)
    for name in ("v1", "projection_v1", "session_v1", "write_v1", "recent_v1", "add_v1", "add_expiry_v1"):
        apply_migration(owner, f"postgres_passive_{name}.sql")
    owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (PRINCIPAL, [NAMESPACE]))
    for number, namespace, embedded, superseded, expired in (
        (1, NAMESPACE, True, False, False),
        (2, NAMESPACE, False, False, False),
        (3, NAMESPACE, True, True, False),
        (4, NAMESPACE, True, False, True),
        (5, NEIGHBOR, True, False, False),
    ):
        seed(owner, number, namespace, embedded, superseded, expired)
    return passwords


def apply_migration(owner, filename):
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        path = SCRIPTS / "storelib" / filename
        assert 0 < path.stat().st_size <= 150000
        owner.execute(path.read_text(encoding="utf-8"))
    except Exception:
        owner.execute("ROLLBACK")
        raise
    finally:
        owner.execute("RESET ROLE")


def seed(owner, number, namespace=NAMESPACE, embedded=True, superseded=False, expired=False):
    owner.execute("""
        INSERT INTO zmem_passive.memory
        (id, namespace, content, add_embedding, add_embedding_space, superseded, expires_at)
        VALUES (%s, %s, 'fixture-only', %s, %s, %s,
                CASE WHEN %s THEN now() - interval '1 day' END)
    """, (UUID(int=number), namespace, bytes(4) if embedded else None,
          "fixture" if embedded else None, superseded, expired))


def runtime_dsn(password, ca, *endpoints):
    hosts = [conninfo_to_dict(dsn) for dsn in endpoints]
    assert all(host["host"] == "127.0.0.1" and host["dbname"] == "postgres" for host in hosts)
    return make_conninfo(host=",".join(host["host"] for host in hosts),
                         port=",".join(host["port"] for host in hosts),
                         dbname="postgres", password=password, sslrootcert=ca)


@asynccontextmanager
async def mcp_client(url, token):
    async with AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=5,
                           trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as streams:
            async with ClientSession(*streams[:2]) as session:
                await asyncio.wait_for(session.initialize(), timeout=5)
                yield session


async def call(session, name, **arguments):
    result = await asyncio.wait_for(session.call_tool(name, arguments), timeout=5)
    assert not result.isError and isinstance(result.structuredContent, dict)
    return result.structuredContent


def assert_counts(report, instance, *, active, embedded):
    assert report["status"] == "ready", report
    assert report["namespace"] == NAMESPACE and report["instance"] == str(instance), report
    assert type(report["generation"]) is int and report["generation"] > 0, report
    assert report["active_rows"] == active and report["with_stored_embedding"] == embedded, report
    assert report["without_stored_embedding"] == active - embedded, report
    assert report["vector_index_coverage"] == "unsupported", report
    assert report["embedding_payload_integrity"] == "unchecked", report
    assert isinstance(report["expiry_cutoff"], str), report
    assert set(report) == {
        "status", "namespace", "instance", "generation", "expiry_cutoff", "active_rows",
        "with_stored_embedding", "without_stored_embedding", "vector_index_coverage",
        "embedding_payload_integrity",
    }, report


def assert_fenced_unavailable(report):
    assert report in (
        {"status": "unavailable", "reason": "authority-unavailable"},
        {"status": "unavailable", "reason": "deadline-exceeded"},
    ), report


async def handoff(control, request, response):
    with (control / request).open("x"):
        pass
    async with asyncio.timeout(35):
        while not (control / response).is_file():
            await asyncio.sleep(0.05)


async def check_concurrent_revoke(session, dsn):
    with connect(dsn, autocommit=True, connect_timeout=3) as owner:
        with owner.transaction():
            owner.execute("LOCK TABLE zmem_passive.memory IN ACCESS EXCLUSIVE MODE")
            pending = asyncio.create_task(call(session, "embedding_census", namespace=NAMESPACE))
            try:
                async with asyncio.timeout(CENSUS_LOCK_ACQUIRE_OBSERVATION_SECONDS):
                    while True:
                        owner.execute("SELECT pg_stat_clear_snapshot()")
                        blocked = owner.execute("""
                            SELECT EXISTS (
                                SELECT FROM pg_locks l JOIN pg_stat_activity a USING (pid)
                                WHERE l.relation = 'zmem_passive.memory'::regclass
                                  AND NOT l.granted AND a.usename = %s
                                  AND pg_backend_pid() = ANY(pg_blocking_pids(a.pid))
                            )
                        """, (RUNTIME,)).fetchone()[0]
                        if blocked:
                            break
                        await asyncio.sleep(0.015)
                owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, true)", (PRINCIPAL, [NAMESPACE]))
            except BaseException:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                raise
        try:
            assert await pending == {"status": "unavailable", "reason": "authority-unavailable"}
        finally:
            owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (PRINCIPAL, [NAMESPACE]))


async def wait_for_replay(primary_dsn, standby_dsn):
    with connect(primary_dsn, autocommit=True, connect_timeout=3) as primary:
        marker = primary.execute("SELECT pg_current_wal_flush_lsn()::text").fetchone()[0]
    with connect(standby_dsn, autocommit=True, connect_timeout=3) as standby:
        async with asyncio.timeout(25):
            while standby.execute(
                "SELECT coalesce(pg_last_wal_replay_lsn() >= %s::pg_lsn, false)", (marker,),
            ).fetchone() != (True,):
                await asyncio.sleep(0.05)
        assert standby.execute("SELECT pg_is_in_recovery()").fetchone() == (True,)


async def exercise(primary_dsn, standby_dsn, ca, control):
    token = secrets.token_urlsafe(32)
    principal_map = control / "census-principal-map.json"
    principal_map.touch(mode=0o600, exist_ok=False)
    principal_map.write_text(json.dumps({
        token: {"principal": PRINCIPAL, "host": "census-host", "harness": "codex",
                "namespaces": [NAMESPACE, NEIGHBOR]},
    }), encoding="utf-8")
    store = control / "sqlite-must-stay-absent.sqlite"
    os.environ.update({
        "ZMEM_HOME": str(ROOT), "ZMEM_STORE": str(store), "ZMEM_DATA": str(control),
        "ZMEM_MCP_TOKENS_FILE": str(principal_map), "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_MODELS_DIR": str(control / "no-models"),
    })
    sys.path[:0] = [str(ROOT / "hermes-plugin/server"), str(SCRIPTS)]
    import mcp_server
    from postgres_passive import PostgresPassiveAuthority

    @asynccontextmanager
    async def hub(*endpoints):
        reader = PostgresPassiveAuthority(runtime_dsn(passwords[RUNTIME], ca, *endpoints))
        try:
            writer = PostgresPassiveAuthority(runtime_dsn(passwords[WRITER], ca, *endpoints), writer=True)
            try:
                instance, write_instance = await asyncio.gather(reader.bind_authority(), writer.bind_authority())
                assert instance == write_instance

                def build(port):
                    return mcp_server.build_server(host="127.0.0.1", port=port,
                                                   postgres=reader, postgres_writer=writer)

                async with serve_gateway(build) as url, mcp_client(url, token) as session:
                    yield instance, session
            finally:
                writer.close()
        finally:
            reader.close()

    with connect(primary_dsn, autocommit=True, connect_timeout=3) as owner:
        passwords = install(owner)
        async with hub(primary_dsn) as (instance, session):
            assert "embedding_census" not in {tool.name for tool in (await session.list_tools()).tools}
            assert "embedding_census_v1" not in (await call(session, "hello"))["capabilities"]
        apply_migration(owner, "postgres_embedding_census_v1.sql")

        # A new hub instance must omit the operation when its database role
        # loses EXECUTE, and restore the grant before the promotion scenario.
        owner.execute("""
            REVOKE EXECUTE ON FUNCTION
                zmem_passive.embedding_census_v1(text, text, uuid, bigint, uuid, bigint)
            FROM zmem_passive_runtime
        """)
        async with hub(primary_dsn) as (_, session):
            assert "embedding_census" not in {tool.name for tool in (await session.list_tools()).tools}
            assert "embedding_census_v1" not in (await call(session, "hello"))["capabilities"]
        owner.execute("""
            GRANT EXECUTE ON FUNCTION
                zmem_passive.embedding_census_v1(text, text, uuid, bigint, uuid, bigint)
            TO zmem_passive_runtime
        """)
    await wait_for_replay(primary_dsn, standby_dsn)

    async with hub(standby_dsn) as (standby_instance, session):
        assert standby_instance == instance
        assert await call(session, "embedding_census", namespace=NAMESPACE) == {
            "status": "unavailable", "reason": "authority-unavailable",
        }

    try:
        async with hub(primary_dsn, standby_dsn) as (online_instance, session):
            assert online_instance == instance
            assert "embedding_census" in {tool.name for tool in (await session.list_tools()).tools}
            assert "embedding_census_v1" in (await call(session, "hello"))["capabilities"]
            with patch.object(mcp_server, "_run_store_async", AsyncMock(
                side_effect=AssertionError("PostgreSQL census used the SQLite subprocess"),
            )):
                assert_counts(await call(session, "embedding_census", namespace=NAMESPACE),
                              instance, active=2, embedded=1)
                assert await call(session, "embedding_census", namespace="user:global") == {
                    "status": "unavailable", "reason": "scope-denied",
                }
                assert await call(session, "embedding_census", namespace=NEIGHBOR) == {
                    "status": "unavailable", "reason": "authority-unavailable",
                }
                await check_concurrent_revoke(session, primary_dsn)
                assert_counts(await call(session, "embedding_census", namespace=NAMESPACE),
                              instance, active=2, embedded=1)
                await wait_for_replay(primary_dsn, standby_dsn)
                await handoff(control, "ready-to-fence", "primary-fenced")
                report = await call(session, "embedding_census", namespace=NAMESPACE)
                assert_fenced_unavailable(report)
                await handoff(control, "ready-to-promote", "standby-promoted")
                with connect(standby_dsn, autocommit=True, connect_timeout=3) as promoted:
                    assert promoted.execute("SELECT pg_is_in_recovery()").fetchone() == (False,)
                    assert promoted.execute("SELECT instance_id FROM zmem_passive.authority").fetchone() == (instance,)
                    seed(promoted, 6)
                async with asyncio.timeout(20):
                    # Start recovery from the observed outage response, so
                    # even immediate reconnection exercises the retry guard.
                    while report.get("status") != "ready":
                        assert_fenced_unavailable(report)
                        report = await call(session, "embedding_census", namespace=NAMESPACE)
                        if report.get("status") != "ready":
                            await asyncio.sleep(0.15)
                    assert_counts(report, instance, active=3, embedded=2)
    finally:
        principal_map.unlink()
    assert not store.exists()
    print("PASS: legacy inventory, scoped census, concurrent revocation, standby refusal, fenced outage, same-hub "
          "promotion, fresh counts after promotion, and no SQLite fallback", flush=True)


if __name__ == "__main__":
    asyncio.run(exercise(os.environ["PG_CENSUS_PRIMARY_DSN"], os.environ["PG_CENSUS_STANDBY_DSN"],
                         os.environ["PG_CENSUS_CA"], Path(os.environ["PG_CENSUS_CONTROL"])))
