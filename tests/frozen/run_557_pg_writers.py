"""Exercise 64 real PostgreSQL writer sessions and reconcile passive ACKs."""

from __future__ import annotations

import json
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

from psycopg import sql
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue


SQL = Path(__file__).resolve().parents[2] / "skills/memory/scripts/storelib"
WRITER = "zmem_passive_writer"
RUNTIME = "zmem_passive_runtime"
SCOPE = "project:writer-fixture"
GLOBAL = "user:global"
PRINCIPAL = "writer-fixture"
COUNT = 64
REFUSED = {"status": "refused"}


def run(owner, connect):
    assert owner.execute("SELECT to_regnamespace('zmem_passive')").fetchone() == (None,)
    passwords = {role: secrets.token_urlsafe(32) for role in (WRITER, RUNTIME)}
    for role, secret in passwords.items():
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEROLE PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(secret)
        ))
    owner.execute("CREATE ROLE zmem_passive_grant_admin NOLOGIN NOSUPERUSER")
    owner.execute("CREATE ROLE zmem_passive_owner NOLOGIN NOSUPERUSER")
    db = owner.execute("SELECT current_database()").fetchone()[0]
    owner.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO zmem_passive_owner").format(sql.Identifier(db)))
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        for name in ("postgres_passive_v1.sql", "postgres_passive_projection_v1.sql",
                     "postgres_passive_session_v1.sql", "postgres_passive_write_v1.sql",
                     "postgres_passive_add_v1.sql", "postgres_passive_add_expiry_v1.sql"):
            owner.execute((SQL / name).read_text(encoding="utf-8"))
    except Exception:
        owner.execute("ROLLBACK")
        raise
    finally:
        owner.execute("RESET ROLE")
    assert owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                         (PRINCIPAL, [SCOPE, GLOBAL])).fetchone() == (1,)

    metadata = json.dumps({
        "type": "fact", "confidence": 0.9, "signal": "test", "tags": "",
        "valid_from": "2026-01-02T03:04:05Z", "ingestion_ts": "2026-01-02T03:04:05Z",
        "taint": "trusted_internal",
    })
    insert = "SELECT zmem_passive.create_memory_v1(%s, %s, %s, %s, %s::jsonb, NULL)"
    all_connected = threading.Barrier(COUNT, timeout=20)

    def write(index):
        scope = GLOBAL if index % 2 else SCOPE
        args = (PRINCIPAL, UUID(int=index + 1), scope, f"independent writer {index}", metadata)
        with connect(WRITER, passwords[WRITER]) as client:
            assert client.execute("SELECT session_user, system_user").fetchone() == (
                WRITER, f"scram-sha-256:{WRITER}",
            )
            all_connected.wait()
            start = time.perf_counter()
            result = client.execute(insert, args).fetchone()[0]
            elapsed = time.perf_counter() - start
            assert result["status"] == "committed"
            assert client.execute(insert, args).fetchone()[0] == result
            mismatch = (*args[:3], "changed payload", metadata)
            assert client.execute(insert, mismatch).fetchone()[0] == REFUSED
            return UUID(result["id"]), elapsed

    with ThreadPoolExecutor(max_workers=COUNT) as pool:
        futures = [pool.submit(write, index) for index in range(COUNT)]
        results = [future.result(timeout=35) for future in futures]
    ids = {memory_id for memory_id, _ in results}
    assert len(ids) == COUNT
    stored = owner.execute("SELECT id, surfaced_count FROM zmem_passive.memory").fetchall()
    assert dict(stored) == dict.fromkeys(ids, 0)
    assert owner.execute("SELECT count(*) FROM zmem_passive.write_receipt").fetchone() == (COUNT,)

    with connect(RUNTIME, passwords[RUNTIME]) as passive:
        try:
            passive.execute(insert, (PRINCIPAL, UUID(int=777), SCOPE, "forbidden", metadata))
        except InsufficientPrivilege:
            pass
        else:
            raise AssertionError("passive role was allowed to write memory")
        for offset in range(0, COUNT, 32):
            batch = [
                {"id": str(mid), "revision": 1, "bump": offset == 0}
                for mid, _ in results[offset:offset + 32]
            ]
            result = passive.execute(
                "SELECT zmem_passive.reserve_v1(%s, %s, %s, %s, %s::jsonb, %s)",
                (PRINCIPAL, "codex", "writer-fixture", SCOPE, json.dumps(batch), 120000),
            ).fetchone()[0]
            reservation = UUID(result["reservation"])
            args = (PRINCIPAL, reservation)
            committed = passive.execute("SELECT zmem_passive.ack_v1(%s, %s)", args).fetchone()[0]
            assert committed == {"status": "committed", "committed": [item["id"] for item in batch]}
            assert passive.execute("SELECT zmem_passive.ack_v1(%s, %s)", args).fetchone()[0] == committed
            assert passive.execute(
                "SELECT zmem_passive.ack_v1(%s, %s, true)", args,
            ).fetchone()[0] == dict(committed, replayed=True)

        binding = passive.execute("SELECT zmem_passive.authority_identity_v1()").fetchone()[0]
        with connect(WRITER, passwords[WRITER]) as writer:
            assert writer.execute("SELECT zmem_passive.authority_identity_v1()").fetchone()[0] == binding
        state_sql = "SELECT zmem_passive.session_snapshot_v1(%s, %s, %s, %s)"
        clear_sql = "SELECT zmem_passive.clear_session_v1(%s, %s, %s, %s, %s)"
        bind_sql = "SELECT zmem_passive.bind_session_v1(%s, %s, %s, %s, %s, %s, %s::uuid[])"
        reserve_sql = "SELECT zmem_passive.reserve_v1(%s, %s, %s, %s, %s::jsonb, %s)"
        scope = (PRINCIPAL, "codex", "writer-fixture", SCOPE)
        state = passive.execute(state_sql, scope).fetchone()[0]
        assert state["status"] == "ready" and len(state["delivered"]) == COUNT
        new_scope = (PRINCIPAL, "codex", "epoch-zero-fixture", SCOPE)
        first_clip, second_clip = results[0][0], results[-1][0]
        assert passive.execute(bind_sql, (*new_scope, binding["instance"], 0, [first_clip])).fetchone()[0] == {
            "status": "bound",
        }
        assert passive.execute(bind_sql, (*new_scope, binding["instance"], 0, [second_clip])).fetchone()[0] == REFUSED
        assert passive.execute(state_sql, new_scope).fetchone()[0]["clipped"] == [str(first_clip)]
        assert passive.execute(clear_sql, (*scope, False)).fetchone()[0] == {"status": "cleared"}
        assert passive.execute("SELECT zmem_passive.ack_v1(%s, %s)", args).fetchone()[0] == REFUSED
        assert passive.execute(bind_sql, (*scope, binding["instance"], state["epoch"], [])).fetchone()[0] == REFUSED
        fresh = passive.execute(state_sql, scope).fetchone()[0]
        assert fresh["epoch"] == state["epoch"] + 1 and fresh["delivered"] == []
        clip_id = results[-1][0]
        assert passive.execute(
            bind_sql, (*scope, binding["instance"], fresh["epoch"], [clip_id]),
        ).fetchone()[0] == {"status": "bound"}
        assert passive.execute(state_sql, scope).fetchone()[0]["clipped"] == [str(clip_id)]
        batch[0]["text"] = "sensitive pending delivery"
        pending = passive.execute(reserve_sql, (*scope, json.dumps(batch), 120000)).fetchone()[0]
        assert "reservation" in pending
        pending_id = UUID(pending["reservation"])
        assert owner.execute(
            "SELECT entry_text FROM zmem_passive.reservation_row WHERE reservation_id=%s AND ordinal=1",
            (pending_id,),
        ).fetchone() == ("sensitive pending delivery",)
        assert passive.execute(clear_sql, (*scope, True)).fetchone()[0] == {"status": "cleared"}
        assert owner.execute(
            "SELECT entry_text FROM zmem_passive.reservation_row WHERE reservation_id=%s AND ordinal=1",
            (pending_id,),
        ).fetchone() == ("",)
        assert passive.execute(state_sql, scope).fetchone()[0] == REFUSED
        assert passive.execute(
            "SELECT zmem_passive.ack_v1(%s, %s)", (PRINCIPAL, UUID(pending["reservation"])),
        ).fetchone()[0] == REFUSED
        assert passive.execute(reserve_sql, (*scope, json.dumps(batch), 120000)).fetchone()[0] == REFUSED

    expected = {mid: int(i < 32) for i, (mid, _) in enumerate(results)}
    assert dict(owner.execute("SELECT id, surfaced_count FROM zmem_passive.memory").fetchall()) == expected
    elapsed = sorted(seconds for _, seconds in results)
    print(json.dumps({"writers": COUNT, "durable_rows": len(ids), "credited_rows": sum(expected.values()),
                      "write_statement_p95_ms": round(elapsed[60] * 1000, 2)}), flush=True)
    # Exercise the installed ordinary-add routines from the restricted writer
    # role. The first graph error occurs after the receipt/memory inserts.
    with connect(WRITER, passwords[WRITER]) as client:
        instance = UUID(client.execute(
            "SELECT zmem_passive.authority_identity_v1()",
        ).fetchone()[0]["instance"])
        operation, memory_id = UUID(int=10010), UUID(int=10011)
        fingerprint = b"r" * 32
        params = (PRINCIPAL, SCOPE, instance, operation, fingerprint)
        response = {"result": "stored", "id": str(memory_id)}
        finish = (
            "SELECT zmem_passive.finish_add_v1(%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,"
            "%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)"
        )
        def arguments(sets):
            return (*params, memory_id, "ordinary add fixture", metadata, None, None, None,
                    "[]", json.dumps(sets), "[]", json.dumps(response))

        try:
            client.execute(finish, arguments([]))
        except InvalidParameterValue:
            pass
        else:
            raise AssertionError("invalid graph unexpectedly committed ordinary add")
        assert owner.execute("SELECT 1 FROM zmem_passive.memory WHERE id=%s", (memory_id,)).fetchone() is None
        assert owner.execute("SELECT 1 FROM zmem_passive.write_receipt WHERE operation_id=%s",
                             (operation,)).fetchone() is None
        neighbor = next(mid for mid, _ in results if owner.execute(
            "SELECT namespace FROM zmem_passive.memory WHERE id=%s", (mid,),
        ).fetchone()[0] == SCOPE)
        before_tags = owner.execute(
            "SELECT projection->>'tags' FROM zmem_passive.memory WHERE id=%s", (neighbor,),
        ).fetchone()[0]
        missing_set = list(arguments([{"memory_id": str(memory_id), "entities": []}]))
        missing_set[11] = json.dumps([{"id": str(neighbor), "tags": "orphan-tag"}])
        assert client.execute(finish, missing_set).fetchone()[0] == REFUSED
        assert owner.execute("SELECT projection->>'tags' FROM zmem_passive.memory WHERE id=%s",
                             (neighbor,)).fetchone()[0] == before_tags
        assert owner.execute("SELECT 1 FROM zmem_passive.write_receipt WHERE operation_id=%s",
                             (operation,)).fetchone() is None
        entity_id = UUID(int=10013)
        owner.execute(
            "INSERT INTO zmem_passive.entity(id, kind, canonical_name, created_at, updated_at) "
            "VALUES (%s, 'fixture', 'existing entity', now(), now())", (entity_id,),
        )
        owner.execute(
            "INSERT INTO zmem_passive.memory_entity(memory_id, entity_id) VALUES (%s, %s)",
            (neighbor, entity_id),
        )
        sets = [{"memory_id": str(memory_id), "entities": []},
                {"memory_id": str(neighbor), "entities": []}]
        assert client.execute(finish, arguments(sets)).fetchone()[0] == REFUSED
        assert owner.execute(
            "SELECT entity_id FROM zmem_passive.memory_entity WHERE memory_id=%s", (neighbor,),
        ).fetchall() == [(entity_id,)]
        assert owner.execute("SELECT 1 FROM zmem_passive.memory WHERE id=%s", (memory_id,)).fetchone() is None
        assert owner.execute("SELECT 1 FROM zmem_passive.write_receipt WHERE operation_id=%s",
                             (operation,)).fetchone() is None
        expected = {"status": "committed", "response": response}
        valid = list(arguments(sets))
        valid[11] = json.dumps([{"id": str(neighbor), "tags": "allowed-tag"}])
        assert client.execute(finish, valid).fetchone()[0] == expected
        assert client.execute(finish, valid).fetchone()[0] == expected
        assert owner.execute(
            "SELECT entity_id FROM zmem_passive.memory_entity WHERE memory_id=%s", (neighbor,),
        ).fetchall() == []
        wrong_scope = (PRINCIPAL, GLOBAL, instance, operation, fingerprint)
        assert client.execute("SELECT zmem_passive.begin_add_v1(%s,%s,%s,%s,%s)",
                              wrong_scope).fetchone()[0] == REFUSED

        rejected_operation = UUID(int=10012)
        rejected = {"namespace": SCOPE, "content": "secret fixture payload",
                    "source_ref": "secret fixture source"}
        quarantine = "SELECT zmem_passive.quarantine_memory_v1(%s,%s,%s,%s,%s::jsonb,%s)"
        rejected_args = (PRINCIPAL, rejected_operation, SCOPE, "source_ref_secret_like",
                         json.dumps(rejected), instance)
        quarantined = {"status": "quarantined", "reason": "source_ref_secret_like"}
        assert client.execute(quarantine, rejected_args).fetchone()[0] == quarantined
        assert client.execute(quarantine, rejected_args).fetchone()[0] == quarantined
        changed = (*rejected_args[:4], json.dumps(dict(rejected, content="different")), instance)
        assert client.execute(quarantine, changed).fetchone()[0] == REFUSED
        stored_payload = owner.execute(
            "SELECT payload FROM zmem_passive.write_quarantine WHERE operation_id=%s",
            (rejected_operation,),
        ).fetchone()[0]
        assert set(stored_payload) == {"namespace", "payload_hash"}
        assert stored_payload["namespace"] == SCOPE
        assert "secret fixture" not in json.dumps(stored_payload)
        assert client.execute(
            "SELECT has_function_privilege(current_user, "
            "'zmem_passive.maintenance_quarantine_v1(integer)', 'EXECUTE')"
        ).fetchone() == (False,)
        owner.execute(
            "UPDATE zmem_passive.write_quarantine SET created_at=clock_timestamp() - interval '8 days' "
            "WHERE operation_id=%s", (rejected_operation,),
        )
        owner.execute("SELECT zmem_passive.maintenance_quarantine_v1(1)")
        assert client.execute(quarantine, rejected_args).fetchone()[0] == quarantined
        assert client.execute(quarantine, changed).fetchone()[0] == REFUSED
        assert not owner.execute(
            "SELECT 1 FROM zmem_passive.write_quarantine WHERE operation_id=%s", (rejected_operation,),
        ).fetchone()

    print("PASS_POSTGRES_PASSIVE_SHARED_WRITERS", flush=True)
