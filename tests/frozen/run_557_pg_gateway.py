"""Exercise MCP over loopback HTTP and the real pooled TLS PostgreSQL authority."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import secrets
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from unittest.mock import AsyncMock, patch
from uuid import UUID

from psycopg import connect as connect_postgres, sql
from psycopg.conninfo import make_conninfo


ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "project:gateway-fixture"
PRINCIPAL = "gateway-reader"
OTHER = "gateway-other"
WRITER_COUNT = 64


@asynccontextmanager
async def serve_gateway(build):
    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        gateway = build(port)
        config = uvicorn.Config(gateway.streamable_http_app(), log_level="warning", access_log=False)
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        raise AssertionError("MCP listener exited during startup")
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)


def report_latency(samples):
    def summarize(values):
        ordered = sorted(values)
        return {f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1] * 1000, 2)
                for p in (50, 95, 99)} | {"n": len(ordered)}

    print(json.dumps({"scope": "scratch-loopback-http", "latency_ms": {
        label: summarize(values) for label, values in samples.items()
    }}), flush=True)


async def sample_concurrent_writers(connection, instance, metadata, collect_sample):
    """Keep 64 authenticated connections writing while the gateway samples run."""
    ready = threading.Barrier(WRITER_COUNT + 1, timeout=25)
    stop = threading.Event()
    payload = json.dumps(metadata)
    statement = "SELECT zmem_passive.create_memory_v1(%s, %s, %s, %s, %s::jsonb, NULL, %s)"

    def write(index):
        completed = []
        with connect_postgres(connection, autocommit=True, connect_timeout=8,
                              sslmode="verify-full", options="-c statement_timeout=5000") as db:
            assert db.execute("SELECT system_user").fetchone() == ("scram-sha-256:zmem_passive_writer",)
            ready.wait()
            for sequence in range(32):
                if sequence and stop.is_set():
                    break
                operation = UUID(int=1000 + index * 32 + sequence)
                started = perf_counter()
                result = db.execute(statement, (
                    PRINCIPAL, operation, NAMESPACE, f"parallel fixture memo {index} {sequence}", payload, instance,
                )).fetchone()[0]
                finished = perf_counter()
                assert result.get("status") == "committed", result
                completed.append((result["id"], started, finished))
                # Pace each client so successive MCP requests still see write load.
                if stop.wait(0.08):
                    break
        return completed

    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=WRITER_COUNT) as workers:
        pending = [loop.run_in_executor(workers, write, index) for index in range(WRITER_COUNT)]
        intervals = []
        try:
            await asyncio.to_thread(ready.wait)
            for index in range(8):
                started = perf_counter()
                await collect_sample(index)
                intervals.append((started, perf_counter()))
        finally:
            stop.set()
            results = await asyncio.gather(*pending, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        assert all(results)

    receipts = [item for result in results for item in result]
    overlapping = sum(any(write_start < finish and start < write_end
                          for _, write_start, write_end in receipts) for start, finish in intervals)
    assert overlapping > 0, "no passive request overlapped an active writer statement"
    print(json.dumps({"passive_samples_overlapping_writes": overlapping, "writers": len(results),
                      "committed_writes": len(receipts)}), flush=True)
    return receipts


def run(owner, fixture):
    assert owner.execute("SELECT to_regnamespace('zmem_passive')").fetchone() == (None,)
    roles = ("zmem_passive_runtime", "zmem_passive_writer")
    passwords = {role: secrets.token_urlsafe(32) for role in roles}
    for role, secret in passwords.items():
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEROLE PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(secret),
        ))
    owner.execute("CREATE ROLE zmem_passive_grant_admin NOLOGIN NOSUPERUSER")
    owner.execute("CREATE ROLE zmem_passive_owner NOLOGIN NOSUPERUSER")
    database = owner.execute("SELECT current_database()").fetchone()[0]
    owner.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO zmem_passive_owner").format(
        sql.Identifier(database)
    ))
    scripts = ROOT / "skills" / "memory" / "scripts"
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        for name in (
            "postgres_passive_v1.sql", "postgres_passive_projection_v1.sql",
            "postgres_passive_session_v1.sql", "postgres_passive_write_v1.sql",
        ):
            owner.execute((scripts / "storelib" / name).read_text(encoding="utf-8"))
    except Exception:
        owner.execute("ROLLBACK")
        raise
    finally:
        owner.execute("RESET ROLE")
    for principal in (PRINCIPAL, OTHER):
        owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (principal, [NAMESPACE]))

    scratch = Path(fixture["scratch"])
    store = scratch / "sqlite-must-stay-absent.sqlite"
    map_file = scratch / "fixture-principals.json"
    tokens = {principal: secrets.token_urlsafe(32) for principal in (PRINCIPAL, OTHER)}
    map_file.write_text(json.dumps({
        token: {"principal": principal, "host": "gateway-fixture", "harness": "codex",
                "namespaces": [NAMESPACE]}
        for principal, token in tokens.items()
    }), encoding="utf-8")
    map_file.chmod(0o600)
    os.environ.update({
        "ZMEM_HOME": str(ROOT), "ZMEM_STORE": str(store), "ZMEM_DATA": str(scratch),
        "ZMEM_MCP_TOKENS_FILE": str(map_file), "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_MODELS_DIR": str(scratch / "no-models"), "ZMEM_INJECT": "1",
    })
    sys.path[:0] = [str(ROOT / "hermes-plugin" / "server"), str(scripts)]
    from httpx import AsyncClient
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    import mcp_server
    from postgres_passive import PostgresPassiveAuthority

    def conninfo(role):
        return make_conninfo(
            host="127.0.0.1", port=fixture["port"], dbname=database,
            password=passwords[role], sslrootcert=fixture["ca"],
        )

    async def exercise(reader, writer):
        left, right = await asyncio.gather(reader.bind_authority(), writer.bind_authority())
        assert left == right
        now = datetime.now(timezone.utc).isoformat()
        metadata = {
            "type": "fact", "confidence": 0.9, "signal": "test", "tags": "",
            "valid_from": now, "ingestion_ts": now,
            "taint": "trusted_internal",
        }
        content = "stash pop recovery gateway durable memo"
        written = await writer.create_memory(
            PRINCIPAL, UUID(int=1), NAMESPACE, content, metadata, None, budget_s=1.0,
        )
        assert written.get("status") == "committed", written
        memory_id = written["id"]

        samples = {key: [] for key in ("connect", "reconnect", "cold_prefetch", "warm_prefetch", "ack",
                                       "prefetch_and_ack", "active_writer_prefetch_and_ack")}

        async def connect(stack, url, principal, label):
            start = perf_counter()
            client = await stack.enter_async_context(AsyncClient(
                headers={"Authorization": f"Bearer {tokens[principal]}"}, timeout=5, trust_env=False,
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(url, http_client=client))
            session = await stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), timeout=5)
            samples[label].append(perf_counter() - start)
            return session

        async def call(session, name, **arguments):
            result = await asyncio.wait_for(session.call_tool(name, arguments), timeout=5)
            assert not result.isError and isinstance(result.structuredContent, dict), result
            return result.structuredContent

        def build(port):
            return mcp_server.build_server(host="127.0.0.1", port=port, use_tls=False, postgres=reader)

        async with serve_gateway(build) as url, AsyncExitStack() as stack:
            stack.enter_context(patch.object(mcp_server, "_run_store_async", AsyncMock(
                side_effect=AssertionError("PostgreSQL MCP used the SQLite subprocess")
            )))
            async with AsyncClient(timeout=5, trust_env=False) as unauthenticated:
                assert (await unauthenticated.post(url)).status_code == 401
            primary = await connect(stack, url, PRINCIPAL, "connect")
            other = await connect(stack, url, OTHER, "connect")
            started = perf_counter()
            envelope = await call(primary, "prefetch", query="stash pop recovery",
                                  namespace=NAMESPACE, moment="user_prompt",
                                  session_id="real-mcp-gateway", reserve=True)
            samples["cold_prefetch"].append(perf_counter() - started)
            assert envelope.get("context") == envelope.get("rendered"), envelope
            assert content in envelope.get("rendered", ""), envelope
            reservation = envelope.get("reservation")
            assert isinstance(reservation, str) and re.fullmatch("[0-9a-f]{32}", reservation), envelope
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (0,)
            foreign = await call(other, "prefetch_ack", reservation=reservation)
            assert "error" in foreign and "committed" not in foreign, foreign
            result = await call(primary, "prefetch_ack", reservation=reservation)
            assert result == {"reservation": reservation, "committed": [memory_id],
                              "duplicate": False, "expired": False}
            replay = await call(primary, "prefetch_ack", reservation=reservation)
            assert replay == {"reservation": reservation, "committed": [],
                              "duplicate": True, "expired": False}
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (1,)

            session = await call(primary, "session_start", namespace=NAMESPACE,
                                 session_id="native-hermes-session-start", lane="hermes-provider")
            assert session.get("result") == "session_started" and session.get("ids") == [memory_id], session
            assert content in session.get("context", ""), session
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (1,)
            startup = await call(primary, "prefetch_ack", reservation=session["reservation"])
            assert startup.get("committed") == [memory_id], startup
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (2,)
            ended = await call(primary, "session_end", namespace=NAMESPACE,
                               session_id="native-hermes-session-start")
            assert ended == {"result": "session_ended", "written": False}
            closed = await call(primary, "session_start", namespace=NAMESPACE,
                                session_id="native-hermes-session-start", lane="hermes-provider")
            assert not closed.get("context") and "reservation" not in closed, closed
            stale = await call(primary, "prefetch_ack", reservation=session["reservation"])
            assert "error" in stale and "committed" not in stale, stale
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (2,)

            for index in range(24):
                async with AsyncExitStack() as per_sample:
                    active = (await connect(per_sample, url, PRINCIPAL, "reconnect")
                              if index % 6 == 0 else primary)
                    started = perf_counter()
                    response = await call(active, "prefetch", query="stash pop recovery",
                                          namespace=NAMESPACE, moment="user_prompt",
                                          session_id=f"sample-{index}", reserve=True)
                    selected = perf_counter()
                    assert [row["id"] for row in response.get("results", [])] == [memory_id], response
                    ack = await call(active, "prefetch_ack", reservation=response["reservation"])
                    finished = perf_counter()
                    assert ack.get("committed") == [memory_id], ack
                    samples["warm_prefetch"].append(selected - started)
                    samples["ack"].append(finished - selected)
                    samples["prefetch_and_ack"].append(finished - started)
            assert owner.execute("SELECT surfaced_count FROM zmem_passive.memory").fetchone() == (26,)

            async def collect_sample(index):
                started = perf_counter()
                offered = await call(primary, "prefetch", query="stash pop recovery",
                                     namespace=NAMESPACE, moment="user_prompt",
                                     session_id=f"under-load-{index}", reserve=True)
                assert memory_id in [row["id"] for row in offered.get("results", [])], offered
                receipt = await call(primary, "prefetch_ack", reservation=offered["reservation"])
                samples["active_writer_prefetch_and_ack"].append(perf_counter() - started)
                assert memory_id in receipt.get("committed", []), receipt

            connection = make_conninfo(conninfo(roles[1]), user=roles[1])
            remaining_slots = owner.execute("""
                SELECT current_setting('max_connections')::int
                    - current_setting('superuser_reserved_connections')::int
                    - current_setting('reserved_connections')::int
                    - (SELECT numbackends FROM pg_stat_database WHERE datname=current_database())
            """).fetchone()[0]
            assert remaining_slots >= WRITER_COUNT, f"writer fixture has only {remaining_slots} connection slots"
            receipts = await sample_concurrent_writers(connection, left, metadata, collect_sample)
            counts = {str(mid): count for mid, count in owner.execute(
                "SELECT id, surfaced_count FROM zmem_passive.memory",
            )}
            assert counts == {mid: 0 for mid, _, _ in receipts} | {memory_id: 34}, counts
            assert owner.execute("SELECT count(*) FROM zmem_passive.write_receipt").fetchone() == (len(receipts) + 1,)
        assert not store.exists()
        report_latency(samples)

    reader = PostgresPassiveAuthority(conninfo(roles[0]))
    try:
        writer = PostgresPassiveAuthority(conninfo(roles[1]), writer=True)
        try:
            asyncio.run(exercise(reader, writer))
        finally:
            writer.close()
    finally:
        reader.close()
    print("PASS_POSTGRES_MCP_HTTP_GATEWAY", flush=True)
