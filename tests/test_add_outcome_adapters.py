"""Adapter and PostgreSQL request contract checks for opt-in add details."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "skills" / "memory" / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT / "hermes-plugin" / "server"))
    from storelib import add_outcome
    return add_outcome


def test_missing_and_malformed_outcomes(runtime):
    legacy = {"id": "keeper", "result": "deduped"}
    for payload in (
        legacy,
        {**legacy, "add_outcome_version": True, "fold_relation": "normalized_equal"},
        {**legacy, **runtime.describe_add(deduped=True, exact=False), "next_actions": []},
    ):
        result = runtime.with_add_outcome(legacy, payload)
        assert result == {**legacy, "add_outcome_status": "unavailable"}
    unknown_relation = {
        **legacy, "add_outcome_version": 1, "write_outcome": "folded",
        "fold_relation": None, "incoming_content": "unavailable", "next_actions": [],
    }
    assert {**legacy, **runtime.describe_add(deduped=True)} == unknown_relation
    assert runtime.with_add_outcome(legacy, unknown_relation) == unknown_relation
    inconsistent = {**unknown_relation, "incoming_content": "not_stored"}
    assert runtime.with_add_outcome(legacy, inconsistent) == {
        **legacy, "add_outcome_status": "unavailable",
    }
    for payload in (None, {"result": "stored"}, {"id": " ", "result": "deduped"},
                    {**legacy, "ok": False}):
        assert runtime.with_add_outcome(legacy, payload) == {
            "error": "add_outcome_unconfirmed", "outcome": "unknown",
        }


def test_hermes_preserves_requested_detail_or_strict_rejection(runtime, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tests" / "fixtures" / "hermes" / "vendor" / "cdf4c76"))
    monkeypatch.setenv("ZMEM_HOME", str(ROOT))
    spec = importlib.util.spec_from_file_location(
        "zmem_hermes_receipt_fixture", ROOT / "hermes-plugin" / "__init__.py",
    )
    assert spec and spec.loader
    hermes = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, hermes)
    spec.loader.exec_module(hermes)
    from fleet.transport import McpHttp

    client = object.__new__(McpHttp)
    calls = []

    def respond(name, args, reason):
        calls.append((name, args))
        return {"error": "unexpected parameter include_outcome"}

    monkeypatch.setattr(client, "_explicit_call", respond)
    response = client.add("A synthetic fact", include_outcome=True)
    projected = json.loads(hermes._transport_write_response(
        response, ok_result="stored", action="Add", include_outcome=True,
    ))
    assert len(calls) == 1 and calls[0][0] == "add"
    assert calls[0][1]["include_outcome"] is True
    assert "unexpected parameter" in projected["error"]
    assert "outcome" not in projected
    assert "result" not in projected

    legacy = {"result": "stored", "id": "fixture-id"}
    assert json.loads(hermes._transport_write_response(
        legacy, ok_result="stored", action="Add", include_outcome=True,
    )) == {**legacy, "add_outcome_status": "unavailable"}
    fresh = {**legacy, **runtime.describe_add(deduped=False)}
    assert json.loads(hermes._structured_write_response(
        {"ok": True, "stdout": json.dumps(fresh)}, ok_result="stored", include_outcome=True,
    )) == fresh
    non_exact = {
        "result": "deduped", "id": "fixture-id",
        "add_outcome_version": 1, "write_outcome": "folded",
        "fold_relation": "non_exact", "incoming_content": "not_stored",
        "next_actions": ["inspect_keeper"],
    }
    assert json.loads(hermes._transport_write_response(
        non_exact, ok_result="stored", action="Add", include_outcome=True,
    )) == non_exact
    uncertain = {"error": "deadline_exceeded", "outcome": "unknown"}
    assert json.loads(hermes._transport_write_response(
        uncertain, ok_result="stored", action="Add", include_outcome=True,
    )) == {"error": "Add failed: deadline_exceeded", "outcome": "unknown"}
    def expire(argv, **kwargs):
        assert "--include-outcome" in argv
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(hermes.subprocess, "run", expire)
    timeout = hermes._run_store(["add", "--json", "--include-outcome"])
    failure = json.loads(hermes._structured_write_response(timeout, ok_result="stored"))
    assert "timed out" in failure["error"]
    assert json.loads(hermes._structured_write_response(
        timeout, ok_result="stored", include_outcome=True,
    )) == {**failure, "outcome": "unknown"}

    queued = {"result": "queued", "op_id": "capture", "ok": True}
    assert json.loads(hermes._structured_write_response(
        {"ok": True, "stdout": json.dumps(queued)}, ok_result="stored",
        capture_op_id="capture", include_outcome=True,
    )) == {"result": "queued", "op_id": "capture"}


def test_pg_writer_payload_identity_and_legacy_projection(runtime, monkeypatch):
    import postgres_add
    from storelib import prepared_embedding

    monkeypatch.setattr(prepared_embedding, "prepare_embedding",
                        lambda _, content: SimpleNamespace(content=content,
                                                          vector_for=lambda _: None, availability=None))
    monkeypatch.setattr(postgres_add, "_entity_set", lambda *a: {"entities": []})

    receipts = {}
    mutations = []

    class Authority:
        def _fetch_json(self, conn, deadline, query, args):
            if ".begin_add_v1(" in query:
                operation, fingerprint = args[3:5]
                if operation in receipts:
                    old_fingerprint, result = receipts[operation]
                    return result if fingerprint == old_fingerprint else {"status": "refused"}
                return {"status": "ready"}
            if ".add_candidates_v1(" in query:
                return {"status": "ready", "rows": []}
            assert ".finish_add_v1(" in query
            operation, fingerprint = args[3:5]
            result = {"status": "committed", "response": json.loads(args[-1])}
            receipts[operation] = fingerprint, result
            mutations.append(operation)
            return result

    request = {"type": "fact", "content": "A synthetic receipt test",
               "tags": "", "source_ref": "", "signal": "test",
               "taint": "trusted_internal", "expiry_class": None, "inject_until": None}

    def put(operation, opted=False):
        payload = {**request, "include_outcome": True} if opted else request
        return postgres_add.write_add(
            Authority(), SimpleNamespace(rollback=lambda: None), None,
            "fixture", "fleet:sandbox.example", UUID(int=9), UUID(int=operation), payload,
        )

    legacy = put(12)
    assert set(legacy["response"]) == {"id", "result"}
    assert put(12) == legacy
    assert put(12, opted=True) == {"status": "refused"}
    fresh = put(13, opted=True)
    replay = put(13, opted=True)
    assert fresh["response"] == {
        "id": fresh["response"]["id"], "result": "stored", "add_outcome_version": 1,
        "write_outcome": "stored", "fold_relation": None,
        "incoming_content": "stored", "next_actions": [],
    }
    assert replay["response"] == {**fresh["response"], "write_outcome": "replayed"}
    assert put(13) == {"status": "refused"}
    assert mutations == [UUID(int=12), UUID(int=13)]
