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
        for name in ("postgres_passive_v1.sql", "postgres_passive_projection_v1.sql",
                     "postgres_passive_recent_v1.sql"):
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

    def manifest(runtime, scope, after=None, limit=2):
        return runtime.execute("SELECT zmem_passive.manifest_page_v1(%s, %s, %s, %s, %s)",
                               (PRINCIPAL, PROJECT, scope, after, limit)).fetchone()[0]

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
        assert manifest(runtime, [PROJECT]) == REFUSED
        with runtime.transaction():
            runtime.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            assert page(runtime, HIDDEN) == REFUSED
            first = page(runtime, PROJECT)
            assert manifest(runtime, [PROJECT, HIDDEN]) == REFUSED
            assert manifest(runtime, [GLOBAL]) == REFUSED
            assert manifest(runtime, [PROJECT, PROJECT]) == REFUSED
            assert manifest(runtime, [PROJECT], limit=1025) == REFUSED
            metadata = manifest(runtime, [PROJECT])
            assert metadata["scope"] == [PROJECT]
            assert metadata["principal"] == PRINCIPAL and metadata["namespace"] == PROJECT
            assert all(set(row) == {"id", "namespace", "revision", "expires_at",
                                    "surfaced_count", "last_surfaced"} for row in metadata["rows"])
            assert [row["id"] for row in metadata["rows"]] == [str(identifiers[0]), str(identifiers[2])]
            overlapping = manifest(runtime, [PROJECT, GLOBAL])
            assert overlapping["scope"] != metadata["scope"]
            assert [row["id"] for row in overlapping["rows"]] == [str(identifiers[0]), str(identifiers[1])]
            assert first["status"] == "ready"
            assert len(first["rows"]) == 32 and first["next"] == str(identifiers[31])
            stale_row, global_row = first["rows"][:2]
            assert global_row["namespace"] == GLOBAL
            owner.execute("UPDATE zmem_passive.memory SET content = 'different now' WHERE id = %s",
                          (identifiers[0],))
            owner.execute("UPDATE zmem_passive.memory SET surfaced_count = surfaced_count + 1 WHERE id = %s",
                          (identifiers[2],))
            assert manifest(runtime, [PROJECT]) == metadata
            next_metadata = manifest(runtime, [PROJECT], UUID(metadata["next"]))
            assert next_metadata["rows"][0]["id"] == str(identifiers[3])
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
    with connect(RUNTIME, token) as runtime:
        with runtime.transaction():
            runtime.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            changed = manifest(runtime, [PROJECT, GLOBAL])
            assert changed["rows"][0]["revision"] > overlapping["rows"][0]["revision"]
            assert all(row["id"] != str(identifiers[1]) for row in changed["rows"])
            assert changed["rows"][1]["surfaced_count"] == metadata["rows"][1]["surfaced_count"] + 1
    assert owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                         (PRINCIPAL, [PROJECT])).fetchone() == (2,)
    assert revalidate(first) == REFUSED
    with connect(RUNTIME, token) as runtime:
        with runtime.transaction():
            runtime.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            assert manifest(runtime, [PROJECT, GLOBAL]) == REFUSED
            assert manifest(runtime, [PROJECT])["grant_epoch"] != metadata["grant_epoch"]
            fresh = page(runtime, PROJECT)

        visible, withheld = fresh["rows"][:2]
        visible_id, withheld_id = UUID(visible["id"]), UUID(withheld["id"])
        owner.execute("INSERT INTO zmem_passive.memory_evidence VALUES (%s, 'visible-b'), "
                      "(%s, 'visible-a'), (%s, 'withheld')", (visible_id, visible_id, withheld_id))
        selected = [{key: row[key] for key in ("id", "namespace", "revision")}
                    for row in (visible, withheld)]

        def recent(snapshot, rows):
            return runtime.execute("SELECT zmem_passive.recent_v1(%s, %s, %s, %s, %s, %s, %s, "
                                   "%s::jsonb, %s::uuid[])", (
                PRINCIPAL, PROJECT, [PROJECT], UUID(snapshot["instance"]), snapshot["generation"],
                UUID(snapshot["grant_id"]), snapshot["grant_epoch"], json.dumps(rows), [visible_id],
            )).fetchone()[0]

        def retrievals():
            return owner.execute("SELECT id, projection->>'retrieval_count' FROM zmem_passive.memory "
                                 "WHERE id = ANY(%s) ORDER BY id", ([visible_id, withheld_id],)).fetchall()

        assert recent(first, selected) == REFUSED
        stale = {"status": "refused", "reason": "stale_selection"}
        assert recent(fresh, [selected[0], dict(selected[1], revision=0)]) == stale
        assert retrievals() == [(visible_id, None), (withheld_id, None)]
        assert recent(fresh, selected) == {
            "status": "verified", "evidence": {str(visible_id): ["visible-a", "visible-b"]},
        }
        assert recent(fresh, selected) == stale
        assert retrievals() == [(visible_id, "1"), (withheld_id, "1")]
    print("PASS_POSTGRES_PASSIVE_PROJECTION_REVALIDATION", flush=True)
