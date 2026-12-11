"""PostgreSQL #557 transaction contract on a disposable fixture only.

The R640 scratch launcher owns and destroys the database. The seed and
fault injection use its owner connection. All production reserve and ACK
calls run as the restricted application role on real connections.
"""
import json
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "skills" / "memory" / "scripts" / "storelib" / "postgres_passive_v1.sql"
PRINCIPAL = "fixture-principal"
HARNESS = "codex"
SCOPE = "project:ack-fixture"
IDS = [UUID(int=n) for n in (1, 2, 3)]
RUNTIME = "zmem_passive_runtime"


def run(owner, connect):
    if not MIGRATION.is_file():
        raise SystemExit("POSTGRES_PASSIVE_AUTHORITY_UNAVAILABLE")
    from psycopg import sql
    from psycopg.errors import InsufficientPrivilege, RaiseException

    assert owner.execute("SELECT current_setting('server_version_num')::integer").fetchone() == (180004,)
    assert owner.execute("SELECT to_regnamespace('zmem_passive')").fetchone() == (None,)
    passwords = {role: secrets.token_urlsafe(32) for role in (RUNTIME, "zmem_passive_grant_admin")}
    for role, secret in passwords.items():
        owner.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEROLE PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(secret),
        ))
    owner.execute("CREATE ROLE zmem_passive_owner NOLOGIN NOSUPERUSER NOCREATEROLE")
    owner.execute("GRANT CREATE ON DATABASE postgres TO zmem_passive_owner")
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        owner.execute(MIGRATION.read_text(encoding="utf-8"))
    except Exception:
        owner.execute("ROLLBACK")
        raise
    finally:
        owner.execute("RESET ROLE")

    assert owner.execute(
        "SELECT rolname, rolsuper FROM pg_namespace JOIN pg_roles ON pg_roles.oid = nspowner "
        "WHERE nspname = 'zmem_passive'"
    ).fetchone() == ("zmem_passive_owner", False)
    assert owner.execute(
        "SELECT bool_and(r.rolname = 'zmem_passive_owner' AND NOT r.rolsuper) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_roles r ON r.oid = c.relowner WHERE n.nspname = 'zmem_passive'"
    ).fetchone() == (True,)
    routines = owner.execute(
        """SELECT p.proname, r.rolname, p.prosecdef, p.proconfig,
                  has_function_privilege(%s, p.oid, 'EXECUTE'),
                  EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) a
                          WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE')
           FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
           JOIN pg_roles r ON r.oid = p.proowner WHERE n.nspname = 'zmem_passive'""",
        (RUNTIME,),
    ).fetchall()
    assert {name for name, _, _, _, allowed, _ in routines if allowed} == {"reserve_v1", "ack_v1"}
    for name, role, definer, config, _, public in routines:
        assert role == "zmem_passive_owner" and not public, name
        if definer:
            assert "search_path=pg_catalog, zmem_passive, pg_temp" in (config or ()), name
    owner.execute(
        "INSERT INTO zmem_passive.principal_grant(principal_id, namespaces) VALUES (%s, %s)",
        (PRINCIPAL, [SCOPE]),
    )
    for memory_id in IDS:
        owner.execute(
            "INSERT INTO zmem_passive.memory(id, namespace, content) VALUES (%s, %s, %s)",
            (memory_id, SCOPE, str(memory_id)),
        )

    def counts():
        return dict(owner.execute(
            "SELECT id, surfaced_count FROM zmem_passive.memory ORDER BY id"
        ).fetchall())

    def assert_authenticated(runtime, role):
        assert runtime.execute("SELECT session_user, current_user, system_user").fetchone() == (
            role, role, f"scram-sha-256:{role}",
        )

    def invoke(query, params=(), role=RUNTIME):
        with connect(role, passwords[role]) as runtime:
            assert_authenticated(runtime, role)
            cursor = runtime.execute(query, params)
            return cursor.fetchone()[0] if cursor.description else None

    def change_grant(principal, namespaces, revoked=False):
        return invoke("SELECT zmem_passive.set_grant_v1(%s, %s, %s)",
                      (principal, namespaces, revoked), role="zmem_passive_grant_admin")

    def expect_denied(query, params=()):
        try:
            invoke(query, params)
        except InsufficientPrivilege:
            return
        raise AssertionError(f"runtime unexpectedly executed {query}")

    def reserve_result(session, payload, ttl=120000, namespace=SCOPE):
        return invoke(
            "SELECT zmem_passive.reserve_v1(%s, %s, %s, %s, %s::jsonb, %s)",
            (PRINCIPAL, HARNESS, session, namespace, json.dumps(payload), ttl),
        )

    def reserve(session, rows, ttl=120000):
        payload = [{"id": str(memory_id), "revision": 1, "bump": bump} for memory_id, bump in rows]
        return UUID(reserve_result(session, payload, ttl)["reservation"])

    def ack(reservation, principal=PRINCIPAL):
        return invoke("SELECT zmem_passive.ack_v1(%s, %s)", (principal, reservation))

    def generation():
        return owner.execute("SELECT generation FROM zmem_passive.authority").fetchone()[0]

    for table in ("authority", "principal_grant", "memory", "reservation",
                  "reservation_row", "delivery", "ack_receipt", "session_scope"):
        for query in ("SELECT * FROM {}", "DELETE FROM {}", "TRUNCATE TABLE {}"):
            expect_denied(query.format("zmem_passive." + table))
    expect_denied("CREATE TABLE zmem_passive.escape(id int)")
    expect_denied("SET ROLE zmem_passive_grant_admin")
    expect_denied("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (PRINCIPAL, [SCOPE]))
    expect_denied("UPDATE zmem_passive.memory SET surfaced_count = 999")
    expect_denied("INSERT INTO zmem_passive.memory(id, namespace, content) VALUES (%s, %s, '')",
                  (IDS[0], SCOPE))

    initial = counts()
    initial_generation = generation()
    first, second, unrelated = IDS
    refused = {"status": "refused"}
    assert change_grant("other-principal", [SCOPE]) == 1
    candidate = {"id": str(first), "revision": 1, "bump": True}
    assert reserve_result("bounds", [candidate], 0) == refused
    assert reserve_result("bounds", [candidate], 120001) == refused
    assert reserve_result("bounds", [candidate, candidate]) == refused
    overflow = [UUID(int=n) for n in range(100, 133)]
    with owner.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO zmem_passive.memory(id, namespace, content) VALUES (%s, %s, 'bound fixture')",
            [(memory_id, SCOPE) for memory_id in overflow],
        )
    try:
        oversize = [dict(candidate, id=str(memory_id)) for memory_id in overflow]
        assert "reservation" in reserve_result("bounds-allowed", oversize[:32])
        assert reserve_result("bounds-refused", oversize) == refused
    finally:
        owner.execute("DELETE FROM zmem_passive.memory WHERE id = ANY(%s)", (overflow,))
    assert reserve_result("bounds", [dict(candidate, revision=2)]) == refused
    assert reserve_result("bounds", [dict(candidate, id=str(UUID(int=9)))]) == refused
    assert reserve_result("bounds", [candidate], namespace="project:outside") == refused
    reserved = UUID(reserve_result("basic", [
        {"id": str(first), "revision": 1, "bump": True, "text": "delivered sensitive text"},
        {"id": str(second), "revision": 1, "bump": False},
    ])["reservation"])
    assert owner.execute(
        "SELECT entry_text FROM zmem_passive.reservation_row WHERE reservation_id=%s AND ordinal=1",
        (reserved,),
    ).fetchone() == ("delivered sensitive text",)
    receipt = ack(reserved)
    assert receipt == {"status": "committed", "committed": [str(first), str(second)]}
    assert owner.execute(
        "SELECT bool_and(entry_text = '') FROM zmem_passive.reservation_row WHERE reservation_id=%s",
        (reserved,),
    ).fetchone() == (True,)
    assert ack(reserved, "other-principal") == refused
    assert counts() == {first: initial[first] + 1, second: initial[second], unrelated: initial[unrelated]}
    assert ack(reserved) == receipt
    sequential = reserve("basic", ((first, True), (second, True)))
    assert ack(sequential) == {"status": "duplicate", "committed": []}
    assert counts()[first] == initial[first] + 1
    assert counts()[second] == initial[second]
    assert generation() == initial_generation

    left = reserve("concurrent", ((first, True),))
    right = reserve("concurrent", ((first, True),))
    assert left != right
    barrier = threading.Barrier(2, timeout=10)

    def competing(reservation):
        with connect(RUNTIME, passwords[RUNTIME]) as runtime:
            assert_authenticated(runtime, RUNTIME)
            barrier.wait()
            return runtime.execute("SELECT zmem_passive.ack_v1(%s, %s)",
                                   (PRINCIPAL, reservation)).fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(competing, value) for value in (left, right)]
        receipts = [future.result(timeout=20) for future in futures]
    assert sorted(result["status"] for result in receipts) == ["committed", "duplicate"]
    assert sum(result["committed"] == [str(first)] for result in receipts) == 1, receipts
    assert [ack(item) for item in (left, right)] == receipts
    assert counts()[first] == initial[first] + 2

    rolled_back = reserve("fault", ((second, True),))
    owner.execute(
        """
        CREATE FUNCTION zmem_passive.test_fault() RETURNS trigger LANGUAGE plpgsql
        AS $$
        BEGIN
            IF (SELECT surfaced_count FROM zmem_passive.memory
                WHERE id = '00000000-0000-0000-0000-000000000002') IS DISTINCT FROM 1
                OR NOT EXISTS (SELECT 1 FROM zmem_passive.delivery
                               WHERE session_id = 'fault'
                                 AND memory_id = '00000000-0000-0000-0000-000000000002') THEN
                RAISE EXCEPTION 'fixture accounting was not applied before receipt';
            END IF;
            RAISE EXCEPTION 'fixture rollback after accounting';
        END $$;
        CREATE TRIGGER test_abort_receipt BEFORE INSERT ON zmem_passive.ack_receipt
        FOR EACH ROW EXECUTE FUNCTION zmem_passive.test_fault()
        """
    )
    try:
        try:
            ack(rolled_back)
        except RaiseException as exc:
            assert "fixture rollback after accounting" in str(exc)
        else:
            raise AssertionError("acknowledgement skipped the receipt write")
        assert counts()[second] == initial[second]
        assert owner.execute(
            "SELECT count(*) FROM zmem_passive.delivery WHERE session_id = 'fault'"
        ).fetchone() == (0,)
        assert owner.execute(
            "SELECT count(*) FROM zmem_passive.ack_receipt WHERE reservation_id = %s",
            (rolled_back,),
        ).fetchone() == (0,)
    finally:
        owner.execute("DROP TRIGGER test_abort_receipt ON zmem_passive.ack_receipt")
        owner.execute("DROP FUNCTION zmem_passive.test_fault()")
    assert str(second) in ack(rolled_back)["committed"]
    assert counts()[second] == initial[second] + 1

    before = counts()
    pending = reserve("revocation", ((unrelated, True),))
    assert change_grant(PRINCIPAL, [SCOPE], revoked=True) == 2
    assert ack(reserved) == ack(pending) == {"status": "refused"}
    assert counts() == before
    assert change_grant(PRINCIPAL, [SCOPE]) == 3
    assert ack(pending) == refused

    narrowed = reserve("narrowed", ((unrelated, True),))
    assert change_grant(PRINCIPAL, ["project:elsewhere"]) == 4
    assert ack(narrowed) == refused
    assert change_grant(PRINCIPAL, [SCOPE]) == 5

    stale = reserve("stale", ((first, True),))
    owner.execute("UPDATE zmem_passive.memory SET revision = 2 WHERE id = %s", (first,))
    assert ack(stale) == refused
    wrong_store = reserve("wrong-store", ((unrelated, True),))
    owner.execute("UPDATE zmem_passive.authority SET instance_id = gen_random_uuid()")
    assert ack(wrong_store) == refused
    assert counts() == before
    assert generation() == initial_generation

    expired = reserve("expired", ((unrelated, True),))
    owner.execute(
        "UPDATE zmem_passive.reservation SET expires_at = clock_timestamp() - interval '1 millisecond' "
        "WHERE id = %s", (expired,),
    )
    assert ack(expired) == {"status": "expired", "committed": []}
    assert counts() == before

    payload = [dict(candidate, id=str(unrelated), text="expired sensitive text")]
    expired_text = UUID(reserve_result("expired-text", payload)["reservation"])
    owner.execute(
        "UPDATE zmem_passive.reservation SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = %s", (expired_text,),
    )
    assert "reservation" in reserve_result("expiry-sweep", [dict(candidate, id=str(unrelated))])
    owner.execute("SELECT zmem_passive.maintenance_v1(128)")
    assert owner.execute(
        "SELECT entry_text FROM zmem_passive.reservation_row WHERE reservation_id=%s", (expired_text,),
    ).fetchone() == ("",)
    assert ack(expired_text) == {"status": "expired", "committed": []}
    assert ack(expired_text) == {"status": "expired", "committed": []}

    # Owner-only maintenance retains replay for seven days, then removes
    # at most one old reservation and one stale delivery per batch.
    expect_denied("SELECT zmem_passive.maintenance_v1(1)")
    owner.execute(
        "UPDATE zmem_passive.reservation SET expires_at=clock_timestamp()-interval '9 days' WHERE id=%s",
        (expired_text,),
    )
    owner.execute(
        "UPDATE zmem_passive.reservation SET expires_at=clock_timestamp()-interval '8 days' WHERE id=%s",
        (expired,),
    )
    owner.execute(
        "UPDATE zmem_passive.delivery SET delivered_at=clock_timestamp()-interval '8 days' "
        "WHERE session_id='basic'"
    )
    old_deliveries = owner.execute(
        "SELECT count(*) FROM zmem_passive.delivery WHERE session_id='basic'"
    ).fetchone()[0]
    assert old_deliveries >= 1
    owner.execute("SELECT zmem_passive.maintenance_v1(1)")
    assert owner.execute("SELECT count(*) FROM zmem_passive.reservation WHERE id=%s",
                         (expired_text,)).fetchone() == (0,)
    assert owner.execute("SELECT count(*) FROM zmem_passive.ack_receipt WHERE reservation_id=%s",
                         (expired_text,)).fetchone() == (0,)
    assert ack(expired_text) == refused
    assert owner.execute("SELECT count(*) FROM zmem_passive.reservation WHERE id=%s",
                         (expired,)).fetchone() == (1,)
    assert owner.execute("SELECT count(*) FROM zmem_passive.delivery WHERE session_id='basic'",
                         ).fetchone() == (old_deliveries - 1,)
    assert owner.execute(
        "SELECT count(*) FROM zmem_passive.session_scope WHERE principal_id=%s AND session_id='basic'",
        (PRINCIPAL,),
    ).fetchone() == (1,)
    owner.execute("SELECT zmem_passive.maintenance_v1(1)")
    assert owner.execute("SELECT count(*) FROM zmem_passive.reservation WHERE id=%s",
                         (expired,)).fetchone() == (0,)

    assert generation() == initial_generation
    print("PASS_POSTGRES_PASSIVE_ACK_TRANSACTIONS", flush=True)
