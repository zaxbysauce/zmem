"""PostgreSQL gateway checks for operation-identity capture receipt lookup."""
import asyncio
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4


async def enable(owner, writer, authority, unavailable_error):
    assert not writer.capture_outcome_available
    owner.execute("SET ROLE zmem_passive_owner")
    try:
        owner.execute("CREATE FUNCTION zmem_passive.unexpected_616_v1() RETURNS integer "
                      "LANGUAGE sql AS 'SELECT 1'")
        owner.execute("GRANT EXECUTE ON FUNCTION zmem_passive.unexpected_616_v1() "
                      "TO zmem_passive_writer")
        try:
            await writer.bind_authority()
        except unavailable_error:
            pass
        else:
            raise AssertionError("old schema stopped rejecting unexpected writer functions")
        finally:
            owner.execute("DROP FUNCTION zmem_passive.unexpected_616_v1()")
        migration = Path(__file__).resolve().parents[2] / (
            "skills/memory/scripts/storelib/postgres_passive_capture_outcome_v1.sql")
        owner.execute(migration.read_text(encoding="utf-8"))
    finally:
        owner.execute("RESET ROLE")
    assert await writer.bind_authority() == authority
    assert writer.capture_outcome_available
    assert owner.execute("""
        SELECT has_function_privilege('zmem_passive_runtime',
            'zmem_passive.resolve_add_v1(text,text,uuid,uuid)', 'EXECUTE')
    """).fetchone() == (False,)


def _counts(owner):
    return owner.execute("""
        SELECT (SELECT count(*) FROM zmem_passive.memory),
               (SELECT count(*) FROM zmem_passive.write_receipt),
               (SELECT count(*) FROM zmem_passive.memory_entity),
               (SELECT count(*) FROM zmem_passive.memory_link)
    """).fetchone()


async def exercise(owner, writer, call, other_call, reconnect, principal, other,
                   namespace, sibling, old_other_namespaces, own_namespaces, unknown_error):
    hello = await call("hello")
    assert "capture_outcome_v1" in hello["capabilities"]
    assert hello["operations"]["add"]["resolution_available"] is True
    assert hello["operations"]["add"]["retry"] == "reconcile"
    assert hello["operations"]["resolve_add"]["retry"] == "safe"
    handle = {
        "authority_instance": hello["capture_authority_instance"],
        "operation_id": str(uuid4()),
        "namespace": namespace,
    }
    request = {
        "type": "fact",
        "signal": "test",
        "content": "Pine lantern fixture 616 settles a committed capture exactly once.",
        **handle,
    }
    entered = asyncio.Event()
    release = asyncio.Event()
    real_add = writer.add_memory
    committed = None

    async def discard_reply(*args, **kwargs):
        nonlocal committed
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        committed = await real_add(*args, **kwargs)
        assert committed.get("status") == "committed", committed
        raise unknown_error("fixture lost reply after durable commit")

    unknown = {"outcome": "unknown", "retry": "resolve_add"}
    before = _counts(owner)
    with patch.object(writer, "add_memory", side_effect=discard_reply):
        task = asyncio.create_task(call("add", **request))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert await call("resolve_add", **handle) == unknown
        finally:
            release.set()
            incomplete = await asyncio.wait_for(task, timeout=15)
        assert incomplete.get("outcome") == "unknown", incomplete
        assert incomplete["operation_id"] == handle["operation_id"]
    assert committed is not None
    mid = committed["response"]["id"]
    durable = _counts(owner)
    assert durable[0] == before[0] + 1 and durable[1] == before[1] + 1
    receipt = {"outcome": "committed", "result": "stored", "id": mid}
    owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                  (other, [*old_other_namespaces, namespace]))
    try:
        fresh_call = await reconnect()
        with patch("storelib.prepared_embedding.prepare_embedding",
                   side_effect=AssertionError("receipt lookup or exact replay invoked the model")):
            assert await fresh_call("resolve_add", **handle) == receipt
            assert await call("resolve_add", **handle) == receipt
            assert await call("resolve_add", **{**handle, "operation_id": str(uuid4())}) == unknown
            assert await call("resolve_add", **{**handle, "authority_instance": str(uuid4())}) == unknown
            assert await call("resolve_add", **{**handle, "namespace": sibling}) == unknown
            assert await other_call("resolve_add", **handle) == unknown
            replay = await call("add", **request)
            assert replay.get("id") == mid
            changed = await call("add", **{**request, "content": "Changed fixture content."})
            assert "error" in changed and "id" not in changed
        owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)",
                      (principal, [n for n in own_namespaces if n != namespace]))
        try:
            assert await call("resolve_add", **handle) == unknown
        finally:
            owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (principal, own_namespaces))
    finally:
        owner.execute("SELECT zmem_passive.set_grant_v1(%s, %s, false)", (other, old_other_namespaces))
    assert _counts(owner) == durable
    print("PASS_POSTGRES_CAPTURE_OUTCOME_READ_ONLY_RECONCILIATION", flush=True)
