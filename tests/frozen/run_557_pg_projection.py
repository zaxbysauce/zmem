"""Verify PostgreSQL projection paging and final current-row checks in a scratch database."""

from __future__ import annotations

import asyncio
import json
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from psycopg import sql


SQL = Path(__file__).resolve().parents[2] / "skills/memory/scripts/storelib"
RUNTIME = "zmem_passive_runtime"
PRINCIPAL = "projection-fixture"
PROJECT = "project:projection-fixture"
GLOBAL = "user:global"
HIDDEN = "project:hidden-fixture"
REFUSED = {"status": "refused"}


def check_settlement_deadline():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "hermes-plugin" / "server"))
    from postgres_passive import AuthorityOutcomeUnknown, PostgresPassiveAuthority, _DaemonWorkQueue

    workers = _DaemonWorkQueue(workers=1, capacity=2)
    try:
        assert workers.submit(lambda: 42).result(timeout=2) == 42

        def fail():
            raise ValueError("worker error")

        try:
            workers.submit(fail).result(timeout=2)
        except ValueError as exc:
            assert str(exc) == "worker error"
        else:
            raise AssertionError("worker exception was not propagated")
    finally:
        workers.shutdown(wait=True, cancel_futures=True)

    entered = threading.Event()
    release = threading.Event()

    def slow_operation(operation, expiry, *, settle_commit=False):
        entered.set()
        if not release.wait(timeout=5):
            raise RuntimeError("settlement test worker timed out")
        return {"status": "committed"}

    class Pool:
        def __init__(self):
            self.opened = False
            self.closed_with_timeout = None

        def open(self):
            self.opened = True

        def close(self, timeout):
            self.closed_with_timeout = timeout

    pool = Pool()
    executor = _DaemonWorkQueue(workers=1, capacity=2)
    with patch("psycopg_pool.ConnectionPool", return_value=pool), patch(
        "postgres_passive._DaemonWorkQueue", return_value=executor,
    ):
        authority = PostgresPassiveAuthority("dbname=fixture", writer=True)
    assert pool.opened
    authority._slots = threading.BoundedSemaphore(1)
    authority._execute = slow_operation

    async def verify_durable_routing():
        calls = []

        async def request_spy(operation, budget_s, **kwargs):
            calls.append(kwargs.get("settle_commit", False))
            return {}

        routed = PostgresPassiveAuthority.__new__(PostgresPassiveAuthority)
        routed._bound_instance = UUID(int=1)
        routed._request = request_spy
        await routed.create_memory("p", UUID(int=2), PROJECT, "x", {}, None, budget_s=1)
        await routed.quarantine_memory("p", UUID(int=2), PROJECT, "reason", {}, budget_s=1)
        await routed.ack("p", str(UUID(int=3)), frozenset({PROJECT}), budget_s=1)
        await routed.admit_selection("p", "h", "s", PROJECT, (UUID(int=1), 1, UUID(int=4), 1),
                                     0, [], [], [], ttl_ms=1000, budget_s=1)
        await routed.clear_session("p", "h", "s", PROJECT, terminal=False, budget_s=1)
        assert calls == [True] * 5, calls

    asyncio.run(verify_durable_routing())

    async def verify():
        try:
            await authority._request(None, 0.1, settle_commit=True)
        except AuthorityOutcomeUnknown:
            pass
        else:
            raise AssertionError("settlement exceeded the deadline without an unknown outcome")
        assert entered.is_set()
        assert not authority._slots.acquire(blocking=False)
        queued = authority._executor.submit(lambda: "should not execute")
        started = time.monotonic()
        authority.close()
        assert time.monotonic() - started < 1.0
        assert authority._pool.closed_with_timeout == 1.0
        assert not authority._slots.acquire(blocking=False)
        try:
            queued.result(timeout=1)
        except CancelledError:
            pass
        else:
            raise AssertionError("close did not cancel the queued task")
        try:
            authority._executor.submit(lambda: None)
        except RuntimeError:
            pass
        else:
            raise AssertionError("closed authority accepted a new task")
        release.set()

    try:
        asyncio.run(verify())
    finally:
        release.set()
        authority._executor.shutdown(wait=True)
    assert authority._slots.acquire(blocking=False)
    authority._slots.release()


def check_process_exit():
    server_dir = Path(__file__).resolve().parents[2] / "hermes-plugin" / "server"
    probe = """
import sys
import threading
sys.path.insert(0, sys.argv[1])
from postgres_passive import _DaemonWorkQueue
started = threading.Event()
block = threading.Event()
def wait_forever():
    started.set()
    block.wait()
workers = _DaemonWorkQueue(workers=1, capacity=1)
workers.submit(wait_forever)
assert started.wait(2), "worker did not start"
workers.shutdown(wait=False, cancel_futures=True)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe, str(server_dir)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=5, check=False,
    )
    assert result.returncode == 0, f"daemon worker process failed with {result.returncode}"


def run(owner, connect):
    check_settlement_deadline()
    check_process_exit()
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
            assert all(set(row) == {"id", "namespace", "revision", "projection_revision",
                                    "expires_at", "surfaced_count", "last_surfaced"}
                       for row in metadata["rows"])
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
        revisions_before = owner.execute(
            "SELECT revision, projection_revision FROM zmem_passive.memory WHERE id=%s", (visible_id,),
        ).fetchone()
        assert recent(fresh, selected) == {
            "status": "verified", "evidence": {str(visible_id): ["visible-a", "visible-b"]},
        }
        revisions_after = owner.execute(
            "SELECT revision, projection_revision FROM zmem_passive.memory WHERE id=%s", (visible_id,),
        ).fetchone()
        assert revisions_after == (revisions_before[0], revisions_before[1] + 1)
        reservation = runtime.execute(
            "SELECT zmem_passive.reserve_v1(%s, %s, %s, %s, %s::jsonb, %s)",
            (PRINCIPAL, "codex", "recent-overlap", PROJECT, json.dumps([
                {"id": str(visible_id), "revision": selected[0]["revision"],
                 "bump": True, "text": "reserved context"}
            ]), 120000),
        ).fetchone()[0]
        assert "reservation" in reservation
        assert recent(fresh, selected) == {
            "status": "verified", "evidence": {str(visible_id): ["visible-a", "visible-b"]},
        }
        assert runtime.execute(
            "SELECT zmem_passive.ack_v1(%s, %s)", (PRINCIPAL, UUID(reservation["reservation"])),
        ).fetchone()[0] == {"status": "committed", "committed": [str(visible_id)]}
        assert retrievals() == [(visible_id, "2"), (withheld_id, "2")]
        owner.execute("UPDATE zmem_passive.memory SET projection = projection || %s::jsonb "
                      "WHERE id = %s", (json.dumps({"taint": "untrusted_web"}), visible_id))
        assert recent(fresh, selected) == stale
    print("PASS_POSTGRES_PASSIVE_PROJECTION_REVALIDATION", flush=True)
