"""Verify PostgreSQL projection paging and final current-row checks in a scratch database."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from uuid import UUID

from psycopg import sql


SQL = Path(__file__).resolve().parents[2] / "skills/memory/scripts/storelib"
RUNTIME = "zmem_passive_runtime"
PRINCIPAL = "projection-fixture"
PROJECT = "project:projection-fixture"
GLOBAL = "user:global"
HIDDEN = "project:hidden-fixture"
REFUSED = {"status": "refused"}


def run(owner, connect):
    assert owner.execute("SELECT to_regnamespace('zmem_passive')").fetchone() == (None,)
    token = secrets.token_urlsafe(32)
    owner.execute(sql.SQL("CREATE ROLE zmem_passive_runtime LOGIN NOSUPERUSER PASSWORD {}").format(
        sql.Literal(token)
    ))
    owner.execute("CREATE ROLE zmem_passive_grant_admin NOLOGIN NOSUPERUSER")
    owner.execute("CREATE ROLE zmem_passive_owner NOLOGIN NOSUPERUSER")
    database = owner.execute("SELECT current_database()").fetchone()[0]
    owner.execute(sql.SQL("GRANT CREATE ON DATABASE {} TO zmem_passive_owner").format(
        sql.Identifier(database)
    ))
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        for name in ("postgres_passive_v1.sql", "postgres_passive_projection_v1.sql"):
            owner.execute((SQL / name).read_text(encoding="utf-8"))
    except Exception:
        owner.execute("ROLLBACK")
        raise
    finally:
        owner.execute("RESET ROLE")

    assert owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                         (PRINCIPAL, [PROJECT, GLOBAL])).fetchone() == (1,)
    identifiers = [UUID(int=i) for i in range(1, 36)]
    with owner.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO zmem_passive.memory(id, namespace, content) VALUES (%s, %s, %s)",
            [(mid, GLOBAL if index == 1 else HIDDEN if index == 34 else PROJECT, f"row {index}")
             for index, mid in enumerate(identifiers)],
        )

    def page(runtime, scope, after=None):
        return runtime.execute("SELECT zmem_passive.snapshot_page_v1(%s, %s, %s)",
                               (PRINCIPAL, scope, after)).fetchone()[0]

    def revalidate(snapshot, *rows):
        selected = [{key: row[key] for key in ("id", "namespace", "revision")} for row in rows]
        params = (PRINCIPAL, PROJECT, snapshot["instance"], snapshot["generation"],
                  snapshot["grant_id"], snapshot["grant_epoch"], json.dumps(selected))
        with connect(RUNTIME, token) as current:
            return current.execute(
                "SELECT zmem_passive.revalidate_v1(%s, %s, %s, %s, %s, %s, %s::jsonb)", params,
            ).fetchone()[0]

    with connect(RUNTIME, token) as runtime:
        assert runtime.execute("SELECT session_user, system_user").fetchone() == (
            RUNTIME, f"scram-sha-256:{RUNTIME}",
        )
        assert page(runtime, PROJECT) == REFUSED
        with runtime.transaction():
            runtime.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            assert page(runtime, HIDDEN) == REFUSED
            first = page(runtime, PROJECT)
            assert first["status"] == "ready"
            assert len(first["rows"]) == 32 and first["next"] == str(identifiers[31])
            stale_row, global_row = first["rows"][:2]
            assert global_row["namespace"] == GLOBAL
            owner.execute("UPDATE zmem_passive.memory SET content = 'different now' WHERE id = %s",
                          (identifiers[0],))
            assert page(runtime, PROJECT)["rows"][0] == stale_row
            last = page(runtime, PROJECT, UUID(first["next"]))
            assert last["next"] is None and [row["id"] for row in last["rows"]] == [
                str(mid) for mid in identifiers[32:34]
            ]

    assert revalidate(first, global_row) == {"status": "verified"}
    assert revalidate(first, stale_row, global_row) == REFUSED
    owner.execute("UPDATE zmem_passive.memory SET expires_at = clock_timestamp() WHERE id = %s",
                  (identifiers[1],))
    assert revalidate(first, global_row) == REFUSED
    assert owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                         (PRINCIPAL, [PROJECT])).fetchone() == (2,)
    assert revalidate(first) == REFUSED
    print("PASS_POSTGRES_PASSIVE_PROJECTION_REVALIDATION", flush=True)
