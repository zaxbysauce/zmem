"""Exercise MCP over loopback HTTP and the real pooled TLS PostgreSQL authority."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import runpy
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, asynccontextmanager, closing
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter, sleep
from unittest.mock import AsyncMock, patch
from uuid import UUID

from psycopg import connect as connect_postgres, sql
from psycopg.conninfo import make_conninfo


ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "project:gateway-fixture"
RECENT_NAMESPACE = "project:gateway-recent"
ADD_NAMESPACE = "project:gateway-add-contract"
SEMANTIC_NAMESPACE = "project:gateway-semantic-add"
PRINCIPAL = "gateway-reader"
OTHER = "gateway-other"
WRITER_COUNT = 64
PROFILE_REFERENCE_TIME = "2026-01-02T03:04:05Z"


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


def report_latency(samples, *, scope="scratch-loopback-http"):
    def summarize(values):
        ordered = sorted(values)
        return {f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1] * 1000, 2)
                for p in (50, 95, 99)} | {"n": len(ordered)}

    print(json.dumps({"scope": scope, "latency_ms": {
        label: summarize(values) for label, values in samples.items()
    }}), flush=True)


async def exercise_writer_contract(call, *, namespace=NAMESPACE, postgres=False):
    """Exercise the public MCP write and readback contract for one authority."""
    args = dict(namespace=namespace, type="fact", signal="test", taint="trusted_internal")
    rejected = await call("add", content="This input has unsafe provenance.",
                          source_ref="file:///tmp/fixture/unsafe.txt", **args)
    reason = "source_ref_unsafe_path"
    if postgres:
        assert rejected == {"error": "capture refused", "reason": reason}, rejected
    else:
        assert rejected == {"result": "quarantined", "id": None, "warnings": [
            {"type": "quarantined", "reason": reason},
        ]}, rejected

    duplicate = dict(content="An exact duplicate keeps the original record.", **args)
    first = await call("add", tags="python", **duplicate)
    second = await call("add", tags="rust", **duplicate)
    assert first.get("id") and second.get("id") == first["id"], (first, second)
    assert (first.get("result"), second.get("result")) == ("stored", "deduped")

    racing = dict(content="Concurrent submissions converge on a single keeper.", tags="git", **args)
    left, right = await asyncio.gather(call("add", **racing), call("add", **racing))
    assert left.get("id") and right.get("id") == left["id"] != first["id"], (left, right)
    race_outcomes = sorted(result.get("result", "") for result in (left, right))
    assert race_outcomes == ["deduped", "stored"], (left, right)

    recent = await call("recent", namespace=namespace, limit=10)
    assert recent.get("count") == 2 and [row["id"] for row in recent["results"]] == [
        left["id"], first["id"],
    ], recent
    outcomes = {
        "quarantine_reason": reason,
        "serial_results": [first.get("result"), second.get("result")],
        "concurrent_results": race_outcomes,
        "recent_fields": sorted(recent),
        "recent_order": ["serial" if row["id"] == first["id"] else "concurrent" for row in recent["results"]],
    }
    return first["id"], outcomes


async def exercise_semantic_writer_contract(call, *, include_outcome=False):
    args = dict(namespace=SEMANTIC_NAMESPACE, type="fact", signal="test", taint="trusted_internal")
    if include_outcome:
        args["include_outcome"] = True
    # These distinct bodies collide in zmem's deterministic fake embedding profile.
    left, right = await asyncio.gather(
        call("add", content="papa", **args), call("add", content="romeo", **args),
    )
    assert left.get("id") and left["id"] == right.get("id"), (left, right)
    assert sorted((left.get("result"), right.get("result"))) == ["deduped", "stored"], (left, right)
    recent = await call("recent", namespace=SEMANTIC_NAMESPACE, limit=10)
    assert recent.get("count") == 1 and recent["results"][0]["id"] == left["id"], recent
    if include_outcome:
        stored, folded = (left, right) if left["result"] == "stored" else (right, left)
        assert stored["write_outcome"] == "stored", stored
        assert folded["add_outcome_version"] == 1, folded
        assert folded["write_outcome"] == "folded", folded
        assert folded["fold_relation"] == "non_exact", folded
        assert folded["incoming_content"] == "not_stored", folded
        assert folded["next_actions"] == ["inspect_keeper"], folded
    return left["id"], "papa" if left["result"] == "stored" else "romeo"


async def profile_projection(owner, reader, connection, scratch, rows_per_namespace):
    """Compare an immutable projection with a new snapshot of the same corpus."""
    from storelib.passive_projection import PassiveProjection, prepare_projection_schema

    project = "project:projection-profile"
    global_scope = "user:global"
    empty = "project:projection-empty"
    reference_time = PROFILE_REFERENCE_TIME
    metadata = json.dumps({
        "type": "fact", "confidence": 0.9, "signal": "test", "tags": "",
        "valid_from": reference_time, "ingestion_ts": reference_time, "taint": "trusted_internal",
    })
    for offset, namespace in enumerate((project, global_scope), start=1):
        owner.execute("""
            INSERT INTO zmem_passive.memory(id, namespace, content, projection)
            SELECT lpad(to_hex(%s::bigint * 1000000 + i), 32, '0')::uuid, %s,
                   CASE WHEN i %% 53 = 0 THEN 'stash pop recovery technique ' ELSE 'synthetic corpus detail ' END || i,
                   %s::jsonb
            FROM generate_series(1, %s) AS i
        """, (offset, namespace, metadata, rows_per_namespace))

    template = prepare_projection_schema()

    def signature(selected):
        envelope = selected.envelope
        return envelope.get("results"), envelope.get("candidate_ids"), envelope.get("candidate_lanes")

    cases = (
        ("expanded", PRINCIPAL, project, frozenset({project, global_scope}), 2 * rows_per_namespace),
        ("restricted", OTHER, project, frozenset({project}), rows_per_namespace),
        ("empty", "profile-empty", empty, frozenset({empty}), 0),
    )
    with connect_postgres(connection, sslmode="verify-full", connect_timeout=8) as db:
        for label, principal, namespace, grants, expected_rows in cases:
            owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (principal, sorted(grants)))
            samples = {key: [] for key in ("snapshot_transfer", "sqlite_stage", "fresh_selection_and_stage_commit",
                                           "fresh_total", "reused_selection", "scoped_manifest")}
            selection = dict(query="stash pop recovery", namespace=namespace, session_id="profile",
                             moment="user_prompt", delivery_snapshot=([], []), prompt_timestamp=reference_time)

            def populate(projection, *, collect_manifest=None):
                stage_elapsed = 0.0
                staged_rows = 0

                def stage(rows):
                    nonlocal stage_elapsed, staged_rows
                    started = perf_counter()
                    projection.stage(rows)
                    stage_elapsed += perf_counter() - started
                    staged_rows += len(rows)

                started = perf_counter()
                with db.transaction():
                    options = ({} if collect_manifest is None else {
                        "manifest_scope": grants, "consume_manifest": collect_manifest,
                    })
                    binding = reader._snapshot(db, started + 8.0, principal, namespace, stage, **options)
                assert staged_rows == expected_rows
                return perf_counter() - started - stage_elapsed, stage_elapsed, binding

            reused = PassiveProjection(scratch, grants, schema_template=template)
            try:
                snapshot_manifest = []
                _, _, binding = populate(reused, collect_manifest=snapshot_manifest.extend)
                assert len(snapshot_manifest) == expected_rows
                reference = reused.select(**selection)
                baseline = signature(reference)
                assert bool(baseline[0]) == bool(expected_rows)
                assert all(row["namespace"] in grants for row in baseline[0])
                for _ in range(12):
                    fresh_started = perf_counter()
                    fresh = PassiveProjection(scratch, grants, schema_template=template)
                    try:
                        construction = perf_counter() - fresh_started
                        transfer, stage, _ = populate(fresh)
                        started = perf_counter()
                        selected = fresh.select(**selection)
                        finished = perf_counter()
                        samples["fresh_selection_and_stage_commit"].append(finished - started)
                        samples["fresh_total"].append(finished - fresh_started)
                        samples["snapshot_transfer"].append(transfer)
                        samples["sqlite_stage"].append(construction + stage)
                        assert signature(selected) == baseline
                    finally:
                        fresh.close()
                    started = perf_counter()
                    selected = reused.select(**selection)
                    samples["reused_selection"].append(perf_counter() - started)
                    assert signature(selected) == baseline
                    manifest = []
                    started = perf_counter()
                    current = await reader.manifest(principal, namespace, grants, manifest.extend, budget_s=1.0)
                    samples["scoped_manifest"].append(perf_counter() - started)
                    assert current == binding and manifest == snapshot_manifest
            finally:
                reused.close()

            if reference.delivery:
                samples["ack"] = []
                for index in range(12):
                    offered = await reader.admit_selection(
                        principal, "codex", f"profile-{index}", namespace, binding, 0,
                        reference.selected, reference.delivery, reference.clipped,
                        ttl_ms=5000, budget_s=1.0,
                    )
                    started = perf_counter()
                    receipt = await reader.ack(principal, offered["reservation"], grants, budget_s=1.0)
                    samples["ack"].append(perf_counter() - started)
                    assert set(receipt["committed"]) == {row["id"] for row in reference.delivery}, receipt

            print(json.dumps({"profile": label, "scoped_rows": expected_rows,
                              "rank_and_scores_equal": True}), flush=True)
            report_latency(samples, scope=f"immutable-projection-{label}")


async def sample_concurrent_writers(connection, instance, metadata, collect_sample, writer_count):
    """Keep authenticated connections writing while the gateway samples run."""
    ready = threading.Barrier(writer_count + 1, timeout=25)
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
    with ThreadPoolExecutor(max_workers=writer_count) as workers:
        pending = [loop.run_in_executor(workers, write, index) for index in range(writer_count)]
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


def check_cutover(owner, fixture, database):
    """Issue #631: the real command reads this authority and a copy of it."""
    scratch = Path(fixture["scratch"])
    secret = secrets.token_urlsafe(32)
    owner.execute(sql.SQL("CREATE ROLE zmem_cutover_reader LOGIN NOSUPERUSER PASSWORD {}").format(
        sql.Literal(secret)))
    owner.execute("GRANT pg_read_all_data TO zmem_cutover_reader")
    owner.execute("UPDATE zmem_passive.reservation SET expires_at = now() WHERE expires_at > now()")
    owner.execute(
        "INSERT INTO zmem_passive.write_quarantine "
        "SELECT principal_id, operation_id, authority_instance, %s::text, "
        "'unredactable_secret', '{}'::jsonb "
        "FROM zmem_passive.write_receipt WHERE operation_id <> %s LIMIT 1 ON CONFLICT DO NOTHING",
        (NAMESPACE, UUID(int=1)))
    owner.execute(
        "INSERT INTO zmem_passive.session_scope "
        "(principal_id, harness, session_id, authority_instance, ended_at, last_seen_at) "
        "SELECT %s::text, 'codex', 'cutover-ended', instance_id, now(), now() "
        "FROM zmem_passive.authority", (PRINCIPAL,))
    # A policy, a column grant and a grant option must survive the dump and
    # restore below as equal, so that a later change of one is a difference.
    owner.execute("CREATE POLICY zmem_ci_policy ON zmem_passive.memory_link "
                  "TO zmem_passive_runtime USING (true)")
    owner.execute("GRANT SELECT (content) ON zmem_passive.memory "
                  "TO zmem_passive_runtime WITH GRANT OPTION")
    # A score that needs 17 digits shows a lower extra_float_digits; the
    # payload_hash of a write receipt shows another bytea_output.
    assert owner.execute(
        "INSERT INTO zmem_passive.memory_link (src_id, dst_id, relation, score, created_at) "
        "SELECT min(id::text)::uuid, max(id::text)::uuid, 'derives', 0.30000000000000004, now() "
        "FROM zmem_passive.memory ON CONFLICT (src_id, dst_id, relation) "
        "DO UPDATE SET score = excluded.score").rowcount == 1
    # The command reads the tables and columns from the catalog. Compare them
    # with the standard view, so that none is left out.
    from storelib import cutover as product

    listed = owner.execute(product._PG_SHAPE).fetchone()[0]["columns"]
    assert {(table, column[0]) for table, columns in listed.items() for column in columns} == set(
        owner.execute("SELECT table_name::text, column_name::text FROM information_schema.columns "
                      "WHERE table_schema = 'zmem_passive'").fetchall())
    services = scratch / "cutover-services.conf"
    services.write_text("".join(
        f"[{name}]\nhost=127.0.0.1\nport={fixture['port']}\ndbname={dbname}\n"
        f"user=zmem_cutover_reader\npassword={secret}\nsslrootcert={fixture['ca']}\n"
        for name, dbname in (("source", database), ("copy", "zmem_cutover_copy"))
    ), encoding="utf-8")
    services.chmod(0o600)
    manifest = scratch / "cutover-manifest.json"
    environment = {**os.environ, "PGSERVICEFILE": str(services),
                   "ZMEM_MCP_POSTGRES_PASSIVE_CONNINFO": "service=source",
                   "ZMEM_MCP_POSTGRES_WRITER_CONNINFO": "service=source"}

    def cutover(*argv):
        done = subprocess.run(
            [sys.executable, str(ROOT / "skills/memory/scripts/store.py"), "cutover", *argv],
            env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120)
        assert done.returncode in (0, 1), (done.returncode, done.stderr)
        assert secret not in done.stdout + done.stderr
        report = json.loads(done.stdout)
        return report, {item["condition"] for item in report["decision"]["blocking"]}

    records = owner.execute("SELECT count(*) FROM zmem_passive.memory").fetchone()[0]
    sleep(1.1)  # the cut has whole seconds and must be after the last write
    cut = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    plan, blocked = cutover("plan", "--source", "pg-service:source", "--manifest-out", str(manifest))
    assert blocked == set() and plan["manifest_written"] is True, plan
    assert plan["source"]["records"] == records > 1, plan
    assert all(step["state"] in ("found", "manual") for step in plan["steps"]
               if not step["optional"]), plan["steps"]

    def compare(name):
        return cutover("compare", "--manifest", str(manifest),
                       "--candidate", f"pg-service:{name}", "--cut", cut)

    assert compare("source")[1] == {"candidate_is_the_source"}
    container = os.environ.get("ZMEM557_PG_CI_CONTAINER")
    owner.execute(sql.SQL("CREATE DATABASE zmem_cutover_copy TEMPLATE {}").format(
        sql.Identifier("template1" if container else database)))
    try:
        if container:  # a real dump and restore, with the tools of the server
            subprocess.run(
                ["docker", "exec", container, "bash", "-o", "pipefail", "-c",
                 'pg_dump -U "$1" -Fc -n zmem_passive "$2" | '
                 'pg_restore -U "$1" --exit-on-error -d zmem_cutover_copy',
                 "restore", owner.info.user, database], check=True, timeout=120)
            print("PASS_POSTGRES_CUTOVER_DUMP_AND_RESTORE", flush=True)
        report, blocked = compare("copy")
        assert blocked == set() and report["candidate"]["records"] == records, report
        # Settings of the database must not change a digest.
        for setting in ("extra_float_digits = 0", "bytea_output = 'escape'",
                        "quote_all_identifiers = on"):
            owner.execute(f"ALTER DATABASE zmem_cutover_copy SET {setting}")
        report, blocked = compare("copy")
        assert blocked == set(), report
        owner.execute("ALTER DATABASE zmem_cutover_copy RESET ALL")
        # A contradiction after the cut is late work: its record has no time
        # of its own and takes the time of its links.
        with connect_postgres(
            host="127.0.0.1", port=fixture["port"], dbname="zmem_cutover_copy", user=owner.info.user,
            password=owner.info.password, sslmode="verify-full", sslrootcert=fixture["ca"],
            autocommit=True,
        ) as copy:
            first, second = copy.execute(
                "SELECT m.id, n.id FROM zmem_passive.memory m "
                "JOIN zmem_passive.memory n ON m.id < n.id "
                "WHERE NOT EXISTS (SELECT FROM zmem_passive.contradiction_authority c "
                "WHERE c.a = m.id AND c.b = n.id) "
                "AND NOT EXISTS (SELECT FROM zmem_passive.memory_link l "
                "WHERE l.relation = 'contradicts' AND (l.src_id = m.id AND l.dst_id = n.id "
                "OR l.src_id = n.id AND l.dst_id = m.id)) ORDER BY 1, 2 LIMIT 1").fetchone()
            copy.execute(
                "INSERT INTO zmem_passive.memory_link "
                "(src_id, dst_id, relation, score, created_at) VALUES "
                "(%s, %s, 'contradicts', 0.5, now()), (%s, %s, 'contradicts', 0.5, now())",
                (first, second, second, first))
            copy.execute("INSERT INTO zmem_passive.contradiction_authority (a, b, state) "
                         "VALUES (%s, %s, 'pending')", (first, second))
            report, blocked = compare("copy")
            assert blocked == {"uncertain_work"}, report
            assert report["unexpected"]["lineage"]["total"] == 0, report
            assert report["uncertain"]["lineage"]["ids"] == sorted(
                [str(first), str(second)]), report
            copy.execute("DELETE FROM zmem_passive.contradiction_authority "
                         "WHERE a = %s AND b = %s", (first, second))
            copy.execute("DELETE FROM zmem_passive.memory_link WHERE relation = 'contradicts' "
                         "AND src_id IN (%s, %s) AND dst_id IN (%s, %s)",
                         (first, second, first, second))
        with connect_postgres(
            host="127.0.0.1", port=fixture["port"], dbname="zmem_cutover_copy", user=owner.info.user,
            password=owner.info.password, sslmode="verify-full", sslrootcert=fixture["ca"],
            autocommit=True,
        ) as copy:
            pair = [row[0] for row in copy.execute(
                "SELECT min(id::text) FROM zmem_passive.memory GROUP BY content "
                "ORDER BY min(projection->>'ingestion_ts'), 1 LIMIT 2")]
            copy.execute("UPDATE zmem_passive.memory m SET content = o.content FROM zmem_passive.memory o "
                         "WHERE m.id = ANY(%s::uuid[]) AND o.id = ANY(%s::uuid[]) AND m.id <> o.id", (pair, pair))
            copy.execute("DELETE FROM zmem_passive.write_receipt WHERE principal_id = %s AND operation_id = %s",
                         (PRINCIPAL, UUID(int=1)))
            copy.execute("REVOKE EXECUTE ON FUNCTION zmem_passive.set_grant_v1(text, text[], boolean) "
                         "FROM zmem_passive_grant_admin")
            # What an incomplete pg_restore can lose without a change of a total.
            for lost in (
                "DELETE FROM zmem_passive.write_quarantine WHERE ctid IN "
                "(SELECT ctid FROM zmem_passive.write_quarantine LIMIT 1)",
                "UPDATE zmem_passive.write_receipt SET add_response = NULL, add_namespace = NULL "
                "WHERE ctid IN (SELECT ctid FROM zmem_passive.write_receipt "
                "WHERE add_response IS NOT NULL LIMIT 1)",
                # Without this fence an ended session ID could be used again.
                "DELETE FROM zmem_passive.session_scope WHERE session_id = 'cutover-ended'",
                "SELECT nextval('zmem_passive.memory_add_order_seq')",
            ):
                assert copy.execute(lost).rowcount == 1, lost
            # Rights and a policy that the hub does not check when it starts.
            copy.execute("GRANT SELECT (id) ON zmem_passive.memory TO zmem_passive_runtime")
            copy.execute("REVOKE GRANT OPTION FOR SELECT (content) ON zmem_passive.memory "
                         "FROM zmem_passive_runtime")
            copy.execute("ALTER POLICY zmem_ci_policy ON zmem_passive.memory_link USING (false)")
            copy.execute("ALTER TABLE zmem_passive.memory DROP CONSTRAINT add_embedding_pair")
            copy.execute("DROP INDEX zmem_passive.memory_add_scope")
            # The hub refuses to start when PUBLIC can use one more routine.
            copy.execute("GRANT EXECUTE ON FUNCTION zmem_passive.maintenance_quarantine_v1(integer) TO PUBLIC")
        report, blocked = compare("copy")
        assert blocked == {"unexpected_differences", "capabilities_differ"}, report
        unexpected = report["unexpected"]
        assert report["candidate"]["records"] == records
        assert unexpected["identity"]["ids"] == sorted(pair), unexpected
        # The content change also advances the revision of both records.
        assert unexpected["credits"]["ids"] == sorted(pair), unexpected
        assert unexpected["pending_work"]["tables"] == {"write_receipt": 2}, unexpected
        assert unexpected["other_records"]["tables"] == {
            "memory_add_order_seq": 1, "session_scope": 1, "write_quarantine": 1}, unexpected
        assert unexpected["capabilities"]["names"] == [
            "column:memory.content", "column:memory.id",
            "constraint:memory.add_embedding_pair", "index:memory_add_scope",
            "policy:memory_link.zmem_ci_policy",
            "routine:maintenance_quarantine_v1", "routine:set_grant_v1"], unexpected
        assert not any(unexpected[kind]["total"] for kind in ("missing", "extra", "lineage"))
        # A policy that hides rows from this login must not look like a complete read.
        with connect_postgres(
            host="127.0.0.1", port=fixture["port"], dbname="zmem_cutover_copy", user=owner.info.user,
            password=owner.info.password, sslmode="verify-full", sslrootcert=fixture["ca"],
            autocommit=True,
        ) as copy:
            copy.execute("ALTER TABLE zmem_passive.memory_link ENABLE ROW LEVEL SECURITY")
        report, blocked = compare("copy")
        assert blocked == {"candidate_incomplete"} and report["unexpected"] is None, report
    finally:
        owner.execute("DROP DATABASE IF EXISTS zmem_cutover_copy WITH (FORCE)")
    print("PASS_POSTGRES_CUTOVER_PREVIEW_AND_COMPARE", flush=True)


def run(owner, fixture):
    runpy.run_path(str(ROOT / "tests" / "frozen" / "run_557_scoped_add.py"))["main"]()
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
            "postgres_passive_session_v1.sql", "postgres_passive_write_v1.sql", "postgres_passive_recent_v1.sql",
            "postgres_passive_add_v1.sql", "postgres_passive_add_expiry_v1.sql",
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
    writer_count = fixture.get("writer_count", WRITER_COUNT)
    projection_rows = fixture.get("projection_rows", 2048)
    assert 2 <= writer_count <= WRITER_COUNT and 53 <= projection_rows <= 2048
    store = scratch / "sqlite-must-stay-absent.sqlite"
    map_file = scratch / "fixture-principals.json"
    tokens = {principal: secrets.token_urlsafe(32) for principal in (PRINCIPAL, OTHER)}
    map_file.write_text(json.dumps({
        token: {"principal": principal, "host": "gateway-fixture", "harness": "codex",
                "namespaces": [NAMESPACE, RECENT_NAMESPACE, ADD_NAMESPACE, SEMANTIC_NAMESPACE]}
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
    from postgres_passive import AuthorityOutcomeUnknown, AuthorityUnavailable, PostgresPassiveAuthority

    receipt_contract = runpy.run_path(str(ROOT / "tests/frozen/run_616_capture_outcome.py"))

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

        async def connect(stack, url, principal, label, *, http_timeout=5):
            start = perf_counter()
            client = await stack.enter_async_context(AsyncClient(
                headers={"Authorization": f"Bearer {tokens[principal]}"}, timeout=http_timeout, trust_env=False,
            ))
            read, write, _ = await stack.enter_async_context(streamable_http_client(url, http_client=client))
            session = await stack.enter_async_context(ClientSession(read, write))
            await asyncio.wait_for(session.initialize(), timeout=5)
            samples[label].append(perf_counter() - start)
            return session

        async def call(session, name, *, timeout_s=5, **arguments):
            result = await asyncio.wait_for(session.call_tool(name, arguments), timeout=timeout_s)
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
            postgres_tools = {tool.name for tool in (await primary.list_tools()).tools}
            assert "recent" in postgres_tools and "add" not in postgres_tools, postgres_tools
            with patch.object(reader, "admit_selection", AsyncMock(side_effect=AuthorityOutcomeUnknown)):
                unknown = await call(primary, "prefetch", query="stash pop recovery",
                                     namespace=NAMESPACE, moment="user_prompt",
                                     session_id="unknown-reservation", reserve=True)
            assert unknown.get("reason") == "commit-outcome-unknown" and not unknown.get("reservation"), unknown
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
            with patch.object(reader, "ack", AsyncMock(side_effect=AuthorityOutcomeUnknown)):
                unknown = await call(primary, "prefetch_ack", reservation=reservation)
            assert unknown.get("outcome") == "unknown" and "committed" not in unknown, unknown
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
            with patch.object(reader, "clear_session", AsyncMock(side_effect=AuthorityOutcomeUnknown)):
                unknown = await call(primary, "session_end", namespace=NAMESPACE,
                                     session_id="native-hermes-session-start")
            assert unknown.get("outcome") == "unknown" and "result" not in unknown, unknown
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
            assert remaining_slots >= writer_count, f"writer fixture has only {remaining_slots} connection slots"
            receipts = await sample_concurrent_writers(connection, left, metadata, collect_sample, writer_count)
            counts = {str(mid): count for mid, count in owner.execute(
                "SELECT id, surfaced_count FROM zmem_passive.memory",
            )}
            assert counts == {mid: 0 for mid, _, _ in receipts} | {memory_id: 34}, counts
            assert owner.execute("SELECT count(*) FROM zmem_passive.write_receipt").fetchone() == (len(receipts) + 1,)
        assert not store.exists()
        report_latency(samples)
        with patch.dict(os.environ, {"ZMEM_TEST_NOW": PROFILE_REFERENCE_TIME}):
            await profile_projection(
                owner, reader, make_conninfo(conninfo(roles[0]), user=roles[0]), str(scratch), projection_rows,
            )

        local_store = scratch / "sqlite-writer-contract.sqlite"
        with patch.dict(os.environ, {"ZMEM_STORE": str(local_store), "ZMEM_MCP_SCOPED_ADD": "1"}):
            async with serve_gateway(lambda port: mcp_server.build_server(
                host="127.0.0.1", port=port, use_tls=False,
            )) as url, AsyncExitStack() as stack:
                sql_client = await connect(stack, url, PRINCIPAL, "connect", http_timeout=30)

                async def sqlite_call(name, **arguments):
                    return await call(sql_client, name, timeout_s=30, **arguments)

                keeper, outcome = await exercise_writer_contract(sqlite_call)
                other_scope = await sqlite_call(
                    "add", type="fact", content="An exact duplicate keeps the original record.",
                    namespace=RECENT_NAMESPACE, signal="test", tags="python", taint="trusted_internal",
                )
                assert other_scope.get("result") == "stored" and other_scope.get("id") != keeper, other_scope
                expired_at = "2026-01-02T03:04:05Z"
                renewed_until = "2099-01-02T03:04:05Z"
                state_args = dict(
                    type="state", content="The test gateway currently serves requests on its loopback port.",
                    namespace=RECENT_NAMESPACE, expiry_class="endpoint", signal="test",
                )
                state = await sqlite_call("add", inject_until=expired_at, **state_args)
                assert state.get("result") == "stored" and state.get("id"), state
                observed = await sqlite_call("add", inject_until=renewed_until, **state_args)
                assert observed.get("result") == "deduped" and observed.get("id") == state["id"], observed
                scoped_recent = await sqlite_call("recent", namespace=RECENT_NAMESPACE, limit=10)
                assert {row["id"] for row in scoped_recent["results"]} == {other_scope["id"], state["id"]}
            records = []
            for ledger in (local_store.parent / "quarantine").glob("*.jsonl"):
                assert ledger.stat().st_size < 16384
                records.extend(json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines())
            assert len(records) == 1 and records[0]["reason"] == outcome["quarantine_reason"]
            assert records[0]["row"]["namespace"] == NAMESPACE
            with closing(sqlite3.connect(local_store.as_uri() + "?mode=ro", uri=True)) as control:
                assert control.execute("SELECT count(*) FROM memory WHERE namespace=?", (NAMESPACE,)).fetchone() == (2,)
                tags = control.execute("SELECT tags FROM memory WHERE id=?", (keeper,)).fetchone()[0]
                assert {"python", "rust"} <= set(tags.split(",")), tags
                links = control.execute("""
                    SELECT e.canonical_name FROM memory_entity AS me
                    JOIN entity AS e ON e.id = me.entity_id WHERE me.memory_id = ?
                """, (keeper,)).fetchall()
                assert {"python", "rust"} <= {name for name, in links}
                assert control.execute("SELECT expiry_class, inject_until FROM memory_expiry WHERE memory_id=?",
                                       (state["id"],)).fetchone() == ("endpoint", renewed_until)
        # Keep the fake-vector profile on its own store. The normal fixture
        # can initialize the store for 384-dimensional embeddings in CI.
        semantic_store = scratch / "sqlite-semantic-contract.sqlite"
        with patch.dict(os.environ, {"ZMEM_STORE": str(semantic_store),
                                     "ZMEM_MCP_SCOPED_ADD": "1", "ZMEM_EMBED_PROFILE": "fake"}):
            async with serve_gateway(lambda port: mcp_server.build_server(
                host="127.0.0.1", port=port, use_tls=False,
            )) as url, AsyncExitStack() as stack:
                semantic_client = await connect(stack, url, PRINCIPAL, "connect", http_timeout=30)

                async def sqlite_semantic_call(name, **arguments):
                    return await call(semantic_client, name, timeout_s=30, **arguments)

                await exercise_semantic_writer_contract(sqlite_semantic_call)

        print(json.dumps({"sqlite_writer_contract": outcome}), flush=True)

        rejected_payload = records[0]["row"]
        reason = outcome["quarantine_reason"]
        from storelib.write import CapturePolicyRefusal, prepare_add_content

        try:
            prepare_add_content(content=rejected_payload["content"], source_ref=rejected_payload["source_ref"],
                                tags=rejected_payload["tags"], capture_mode="auto")
        except CapturePolicyRefusal as error:
            assert error.reason == reason
        else:
            raise AssertionError("canonical capture preparation no longer refuses the fixture")
        operation = UUID(int=100000)
        refused = {"status": "refused"}
        # The profiling fixture replaced the original grants. A stale token
        # alone cannot admit a quarantine to the previous namespace.
        assert await writer.quarantine_memory(
            PRINCIPAL, operation, NAMESPACE, reason, rejected_payload, budget_s=1.0,
        ) == refused
        owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (PRINCIPAL, [NAMESPACE]))
        expected = {"status": "quarantined", "reason": reason}
        assert await writer.quarantine_memory(
            PRINCIPAL, operation, NAMESPACE, reason, rejected_payload, budget_s=1.0,
        ) == expected
        assert await writer.quarantine_memory(
            PRINCIPAL, operation, NAMESPACE, reason, rejected_payload, budget_s=1.0,
        ) == expected
        assert await writer.quarantine_memory(
            PRINCIPAL, operation, NAMESPACE, reason, dict(rejected_payload, tags="changed"), budget_s=1.0,
        ) == refused
        assert await writer.create_memory(
            PRINCIPAL, operation, NAMESPACE, "different outcome", metadata, None, budget_s=1.0,
        ) == refused
        assert await writer.quarantine_memory(
            PRINCIPAL, UUID(int=1), NAMESPACE, reason, rejected_payload, budget_s=1.0,
        ) == refused
        quarantine = owner.execute("""
            SELECT q.reason, q.payload, w.outcome, w.memory_id, encode(w.payload_hash, 'hex')
            FROM zmem_passive.write_quarantine AS q JOIN zmem_passive.write_receipt AS w
            USING (principal_id, operation_id, authority_instance)
        """).fetchone()
        stored_reason, stored_payload, outcome_name, memory_id, fingerprint = quarantine
        assert (stored_reason, outcome_name, memory_id) == (reason, "quarantined", None)
        assert stored_payload == {"namespace": NAMESPACE, "payload_hash": fingerprint}, stored_payload
        assert owner.execute("SELECT count(*) FROM zmem_passive.memory WHERE content=%s",
                             (rejected_payload["content"],)).fetchone() == (0,)

        writer_connection = make_conninfo(conninfo(roles[1]), user=roles[1])
        rollback_operation = UUID(int=100001)
        with connect_postgres(writer_connection, sslmode="verify-full", connect_timeout=8) as restricted:
            with restricted.transaction(force_rollback=True):
                result = restricted.execute(
                    "SELECT zmem_passive.quarantine_memory_v1(%s, %s, %s, %s, %s::jsonb, %s)",
                    (PRINCIPAL, rollback_operation, NAMESPACE, reason, json.dumps(rejected_payload), left),
                ).fetchone()[0]
                assert result == expected
        assert owner.execute("SELECT count(*) FROM zmem_passive.write_receipt WHERE operation_id=%s",
                             (rollback_operation,)).fetchone() == (0,)
        assert owner.execute("SELECT count(*) FROM zmem_passive.write_quarantine").fetchone() == (1,)
        print("PASS_POSTGRES_ATOMIC_QUARANTINE_RECEIPT", flush=True)

        owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (PRINCIPAL, [NAMESPACE, RECENT_NAMESPACE, ADD_NAMESPACE, SEMANTIC_NAMESPACE]))
        recent_seed = await writer.create_memory(
            PRINCIPAL, UUID(int=100002), RECENT_NAMESPACE, "MCP recent readback fixture", metadata,
            datetime(2026, 1, 2, tzinfo=timezone.utc),
            budget_s=1.0,
        )
        assert recent_seed["status"] == "committed"
        recent_id = recent_seed["id"]
        owner.execute("INSERT INTO zmem_passive.memory_evidence VALUES (%s, 'b'), (%s, 'a')", (recent_id, recent_id))

        def retrievals():
            return owner.execute("SELECT coalesce((projection->>'retrieval_count')::int, 0) "
                                 "FROM zmem_passive.memory WHERE id=%s", (recent_id,)).fetchone()[0]

        admit = reader.admit_recent
        attempts = []

        async def change_revision_once(*args, **kwargs):
            if not attempts:
                owner.execute("UPDATE zmem_passive.memory SET projection = projection || "
                              "'{\"tags\":\"changed\"}'::jsonb WHERE id=%s", (recent_id,))
            result = await admit(*args, **kwargs)
            attempts.append(result.get("reason"))
            if result.get("reason") == "stale_selection":
                assert retrievals() == 0
            return result

        async with serve_gateway(build) as url, AsyncExitStack() as stack:
            stack.enter_context(patch.object(mcp_server, "_run_store_async", AsyncMock(
                side_effect=AssertionError("PostgreSQL recent used the SQLite subprocess")
            )))
            stack.enter_context(patch.object(reader, "admit_recent", change_revision_once))
            current = await connect(stack, url, PRINCIPAL, "connect")
            foreign = await connect(stack, url, OTHER, "connect")
            denied = await call(foreign, "recent", namespace=RECENT_NAMESPACE, limit=1)
            assert "error" in denied and retrievals() == 0, denied
            latest = await call(current, "recent", namespace=RECENT_NAMESPACE, limit=1)
            assert latest.get("count") == 1, latest
            visible, = latest["results"]
            assert visible["id"] == recent_id and visible["evidence_ids"] == ["a", "b"], visible
            assert visible["evidence_ids_truncated"] is False and retrievals() == 1, visible
            assert attempts == ["stale_selection", None], attempts
        print("PASS_POSTGRES_RECENT_EVIDENCE_AND_CREDIT", flush=True)

        await receipt_contract["enable"](owner, writer, right, AuthorityUnavailable)

        def build_add(port):
            return mcp_server.build_server(
                host="127.0.0.1", port=port, use_tls=False, postgres=reader, postgres_writer=writer,
            )

        async with serve_gateway(build_add) as url, AsyncExitStack() as stack:
            stack.enter_context(patch.object(mcp_server, "_run_store_async", AsyncMock(
                side_effect=AssertionError("PostgreSQL add/recent used the SQLite subprocess")
            )))
            current = await connect(stack, url, PRINCIPAL, "connect")
            other = await connect(stack, url, OTHER, "connect")

            async def postgres_call(name, **arguments):
                return await call(current, name, timeout_s=30, **arguments)

            keeper, postgres_outcome = await exercise_writer_contract(
                postgres_call, namespace=ADD_NAMESPACE, postgres=True,
            )
            assert owner.execute("SELECT count(*) FROM zmem_passive.write_quarantine").fetchone() == (1,)
            assert postgres_outcome == outcome, (postgres_outcome, outcome)
            denied = await call(other, "add", type="fact", content="out of scope request",
                                namespace=ADD_NAMESPACE, signal="test")
            assert "error" in denied, denied
            with patch("storelib.prepared_embedding.prepare_embedding",
                       side_effect=AssertionError("invalid expiry reached embedding preparation")):
                invalid = await postgres_call("add", type="fact", namespace=ADD_NAMESPACE,
                                              content="Invalid expiry fixture.", expiry_class="endpoint")
            assert invalid.get("error") == "non-state memories cannot set expiry_class or inject_until", invalid

            from types import SimpleNamespace

            sample_content = "This fixture proves unembedded PostgreSQL capture warning parity."
            unavailable = SimpleNamespace(content=sample_content, availability={"reason": "model_file_missing"},
                                          profile="default", vector_for=lambda _content: None)
            with patch("storelib.prepared_embedding.prepare_embedding", return_value=unavailable):
                written = await postgres_call("add", type="fact", namespace=RECENT_NAMESPACE, content=sample_content)
            assert written["result"] == "stored" and any(
                warning["type"] == "embedding_unavailable" and warning["reason"] == "model_file_missing"
                for warning in written.get("warnings", [])
            ), written
            aliases = owner.execute(
                "SELECT entity.canonical_name FROM zmem_passive.memory_entity AS me "
                "JOIN zmem_passive.entity AS entity ON entity.id=me.entity_id WHERE me.memory_id=%s",
                (UUID(keeper),),
            ).fetchall()
            assert {"python", "rust"} <= {name for name, in aliases}, aliases

            def credits():
                return owner.execute(
                    "SELECT (projection->>'retrieval_count')::integer FROM zmem_passive.memory WHERE id=%s",
                    (UUID(keeper),),
                ).fetchone()[0]

            baseline_credit = credits()
            selected = asyncio.Event()
            committed = asyncio.Event()
            select_recent = reader.select_recent

            async def pause_after_selection(*args, **kwargs):
                result = await select_recent(*args, **kwargs)
                if not selected.is_set():
                    selected.set()
                    await asyncio.wait_for(committed.wait(), timeout=15)
                return result

            with patch.object(reader, "select_recent", pause_after_selection):
                async def concurrent_add():
                    await asyncio.wait_for(selected.wait(), timeout=15)
                    try:
                        return await postgres_call(
                            "add", type="fact", content="An exact duplicate keeps the original record.",
                            namespace=ADD_NAMESPACE, tags="typescript", signal="test", taint="trusted_internal",
                        )
                    finally:
                        committed.set()

                recent, duplicate = await asyncio.gather(
                    postgres_call("recent", namespace=ADD_NAMESPACE, limit=10), concurrent_add(),
                )
            assert duplicate.get("id") == keeper and duplicate.get("result") == "deduped", duplicate
            assert recent.get("count") == 2 and keeper in {row["id"] for row in recent["results"]}, recent
            assert credits() == baseline_credit + 2, (credits(), baseline_credit)

            with patch.dict(os.environ, {"ZMEM_EMBED_PROFILE": "fake"}):
                semantic_keeper, stored_text = await exercise_semantic_writer_contract(
                    postgres_call, include_outcome=True,
                )
                stored_rows = owner.execute(
                    "SELECT content FROM zmem_passive.memory WHERE id=%s",
                    (UUID(semantic_keeper),),
                ).fetchall()
                assert stored_rows == [(stored_text,)], stored_rows
                args = dict(type="fact", namespace=SEMANTIC_NAMESPACE, signal="test")
                discarded_text = "romeo" if stored_text == "papa" else "papa"
                legacy_fold = await postgres_call("add", content=discarded_text, **args)
                assert legacy_fold == {"result": "deduped", "id": semantic_keeper}, legacy_fold
                stored = await postgres_call("add", content="An exact fact in another model space.", **args)
                assert stored.get("result") == "stored", stored
                owner.execute(
                    "UPDATE zmem_passive.memory SET add_embedding_space=%s WHERE id=%s",
                    ("a" * 64, UUID(stored["id"])),
                )
                same = await postgres_call("add", content="An exact fact in another model space.", **args)
                assert same == {"result": "deduped", "id": stored["id"]}, same

            past = "2026-01-02T03:04:05Z"
            state_inputs = {"type": "state", "content": "Loopback proxy listens on the test port.",
                            "namespace": ADD_NAMESPACE, "expiry_class": "endpoint", "signal": "test"}
            state = await postgres_call("add", inject_until=past, **state_inputs)
            refreshed = await postgres_call("add", inject_until="2027-01-02T03:04:05Z", **state_inputs)
            assert state.get("result") == "stored" and refreshed == {"result": "deduped", "id": state["id"]}, state
            durable = await postgres_call("add", type="fact", content=state_inputs["content"],
                                          namespace=ADD_NAMESPACE, signal="test")
            assert durable.get("result") == "stored" and durable["id"] != state["id"], durable
            durable_row = owner.execute(
                "SELECT content, expires_at FROM zmem_passive.memory WHERE id=%s",
                (UUID(durable["id"]),),
            ).fetchone()
            assert durable_row == (state_inputs["content"], None), durable_row
            stored_expiry = owner.execute(
                "SELECT expires_at, projection->>'expiry_class' FROM zmem_passive.memory WHERE id=%s",
                (UUID(state["id"]),),
            ).fetchone()
            assert stored_expiry == (datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), "endpoint")
            recent_with_expired = await postgres_call("recent", namespace=ADD_NAMESPACE, limit=10)
            assert state["id"] in {row["id"] for row in recent_with_expired["results"]}

            # Issue #766: a linked row that is full reports the tags it left out.
            # The writer is called directly: the MCP tool adds host and agent tags.
            full = ",".join("-".join(["copper"] * count) for count in range(1, 34))
            full += f",{'copper-' * 24}x"
            assert len(full) == 4096, len(full)
            relay = []
            with patch("storelib.prepared_embedding.prepare_embedding", return_value=SimpleNamespace(
                content="", availability=None, profile="default", model_identity=None,
                vector_for=lambda _content: None,
            )):
                for number, (name, relay_tags) in enumerate((("one", full), ("two", "gallery,wire"))):
                    receipt = await writer.add_memory(PRINCIPAL, UUID(int=100020 + number), ADD_NAMESPACE, {
                        "type": "fact", "tags": relay_tags, "signal": "test", "source_ref": "",
                        "content": f"Harbour relay {name} uses copper wire beside the northern lantern gallery",
                        "taint": "trusted_internal", "expiry_class": None, "inject_until": None,
                    }, budget_s=10)
                    assert receipt["status"] == "committed", receipt
                    assert receipt["response"]["result"] == "stored", receipt
                    relay.append(receipt["response"])
            assert owner.execute(
                "SELECT count(*) FROM zmem_passive.memory_link WHERE src_id=%s AND dst_id=%s",
                (UUID(relay[1]["id"]), UUID(relay[0]["id"])),
            ).fetchone() == (1,), relay
            left_out = [warning for warning in relay[1].get("warnings", [])
                        if warning["type"] == "tags_truncated"]
            assert [warning["count"] for warning in left_out] == [2], relay
            assert relay[0]["id"] in left_out[0]["message"], relay
            assert owner.execute(
                "SELECT projection->>'tags' FROM zmem_passive.memory WHERE id=%s", (UUID(relay[0]["id"]),),
            ).fetchone() == (full,)
            print("PASS_POSTGRES_NEIGHBOR_TAG_LOSS_IS_REPORTED", flush=True)

            operation = UUID(int=100010)
            request = {"type": "fact", "content": "Authoritative ordinary-add receipt fixture.",
                       "tags": "", "signal": "test", "source_ref": "", "taint": "trusted_internal",
                       "expiry_class": None, "inject_until": None}
            first = await writer.add_memory(PRINCIPAL, operation, ADD_NAMESPACE, request, budget_s=10)
            replay = await writer.add_memory(PRINCIPAL, operation, ADD_NAMESPACE, request, budget_s=10)
            assert first == replay and first.get("status") == "committed", (first, replay)
            changed = await writer.add_memory(PRINCIPAL, operation, ADD_NAMESPACE,
                                              dict(request, tags="changed"), budget_s=10)
            assert changed == {"status": "refused"}, changed
            receipt_hash = owner.execute(
                "SELECT payload_hash FROM zmem_passive.write_receipt WHERE operation_id=%s", (operation,),
            ).fetchone()[0]
            with connect_postgres(writer_connection, sslmode="verify-full", connect_timeout=8) as restricted:
                wrong_scope = restricted.execute(
                    "SELECT zmem_passive.begin_add_v1(%s,%s,%s,%s,%s)",
                    (PRINCIPAL, RECENT_NAMESPACE, left, operation, receipt_hash),
                ).fetchone()[0]
            assert wrong_scope == {"status": "refused"}, wrong_scope

            # Issue #611: exercise the real scoped MCP add and SQL receipt
            # transaction. Keep the legacy equality checks above unchanged.
            detail_args = {"type": "fact", "namespace": ADD_NAMESPACE,
                           "signal": "test", "include_outcome": True}
            detail_text = "Fixture observation about an additive write response."
            detailed = await postgres_call("add", content=detail_text, **detail_args)
            assert detailed["result"] == detailed["write_outcome"] == "stored", detailed
            assert detailed["add_outcome_version"] == 1
            assert detailed["fold_relation"] is None
            assert detailed["incoming_content"] == "stored"
            equivalent = await postgres_call("add", content=detail_text.upper(), **detail_args)
            assert equivalent["id"] == detailed["id"] and equivalent["result"] == "deduped", equivalent
            assert equivalent["write_outcome"] == "folded"
            assert equivalent["fold_relation"] == "normalized_equal"
            assert equivalent["incoming_content"] == "already_present"

            detail_key = UUID(int=611)
            detail_request = dict(request, include_outcome=True)
            opted = await writer.add_memory(
                PRINCIPAL, detail_key, ADD_NAMESPACE, detail_request, budget_s=10,
            )
            opted_replay = await writer.add_memory(
                PRINCIPAL, detail_key, ADD_NAMESPACE, detail_request, budget_s=10,
            )
            assert opted["status"] == opted_replay["status"] == "committed"
            assert opted_replay["response"] == dict(opted["response"], write_outcome="replayed")
            opted_without_flag = await writer.add_memory(
                PRINCIPAL, detail_key, ADD_NAMESPACE, request, budget_s=10,
            )
            assert opted_without_flag == {"status": "refused"}, opted_without_flag

            # Issue #644: the comparison uses the text sent and the stored row.
            spelled = "Fixture exports are collected under /Data."
            spell_args = dict(detail_args, inspect_spelling=True)
            kept = await postgres_call("add", content=spelled, **spell_args)
            assert kept["result"] == "stored" and kept["next_actions"] == [], kept
            same_text = await postgres_call("add", content=spelled, **spell_args)
            assert same_text["id"] == kept["id"] and same_text["next_actions"] == [], same_text
            unasked = await postgres_call("add", content=spelled.lower(), **detail_args)
            assert unasked["add_outcome_version"] == 1 and unasked["next_actions"] == [], unasked
            other_text = await postgres_call("add", content=spelled.lower(), **spell_args)
            assert other_text["id"] == kept["id"], other_text
            assert other_text["add_outcome_version"] == 2, other_text
            assert other_text["fold_relation"] == "normalized_equal", other_text
            assert other_text["next_actions"] == ["inspect_keeper"], other_text
            assert owner.execute(
                "SELECT content FROM zmem_passive.memory WHERE id=%s", (UUID(kept["id"]),),
            ).fetchone() == (spelled,)
            print("PASS_POSTGRES_SPELLING_INSPECTION", flush=True)

            async def reconnect_capture():
                fresh = await connect(stack, url, PRINCIPAL, "reconnect")

                async def call_fresh(name, **arguments):
                    return await call(fresh, name, **arguments)

                return call_fresh

            await receipt_contract["exercise"](
                owner, writer, postgres_call, lambda name, **args: call(other, name, **args),
                reconnect_capture, PRINCIPAL, OTHER, ADD_NAMESPACE, RECENT_NAMESPACE,
                [NAMESPACE], [NAMESPACE, RECENT_NAMESPACE, ADD_NAMESPACE, SEMANTIC_NAMESPACE],
                AuthorityOutcomeUnknown,
            )
        print("PASS_POSTGRES_WRITER_CONTRACT_AND_READ_WRITE_PARITY", flush=True)

    reader = PostgresPassiveAuthority(conninfo(roles[0]))
    try:
        writer = PostgresPassiveAuthority(conninfo(roles[1]), writer=True)
        try:
            asyncio.run(exercise(reader, writer))
        finally:
            writer.close()
    finally:
        reader.close()
    check_cutover(owner, fixture, database)
    print("PASS_POSTGRES_MCP_HTTP_GATEWAY", flush=True)
