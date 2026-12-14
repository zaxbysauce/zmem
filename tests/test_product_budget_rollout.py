"""Rolling-upgrade routing for bounded fleet preview reads.

New CLI flags must reach a preview-only hub tool. Older hubs must not silently
answer the request through ordinary recall, which records retrieval telemetry.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)

from test_product_budget import (
    NAMESPACE, _add, _mcp_environment, _telemetry, store_env,
)

ROOT = Path(__file__).resolve().parents[1]
TRANSPORT_PATH = (
    ROOT / "skills" / "memory" / "scripts" / "fleet" / "transport.py"
)


def _load_transport():
    spec = importlib.util.spec_from_file_location(
        "zmem_product_budget_rollout_transport", TRANSPORT_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_legacy_reads_and_opt_in_previews_use_distinct_hub_tools():
    transport = _load_transport()
    calls = []

    async def recording_call(url, token, tool, arguments):
        calls.append((tool, dict(arguments)))
        return {"results": [], "count": 0, "omitted": 0}

    client = transport.McpHttp(
        url="http://127.0.0.1:9/mcp",
        executor=transport.DeadlineExecutor(),
        call_fn=recording_call,
    )

    client.recall("query", namespace="project:test", limit=4)
    client.list_memories(namespace="project:test", limit=5)
    assert [tool for tool, _ in calls] == ["recall", "list_memories"]

    preview_options = {
        "max_response_bytes": 8192,
        "max_total_rows": 2,
        "max_render_tokens": 512,
        "ids_only": True,
    }
    client.recall(
        "query", namespace="project:test", limit=4, **preview_options
    )
    client.list_memories(
        namespace="project:test", limit=5, **preview_options
    )

    assert [tool for tool, _ in calls] == [
        "recall",
        "list_memories",
        "recall_preview",
        "list_memories_preview",
    ]
    for _, arguments in calls[2:]:
        assert arguments["max_response_bytes"] == 8192
        assert arguments["max_total_rows"] == 2
        assert arguments["max_render_tokens"] == 512
        assert arguments["ids_only"] is True


def test_missing_preview_tool_fails_without_legacy_retry():
    transport = _load_transport()
    calls = []

    async def older_hub(url, token, tool, arguments):
        calls.append(tool)
        if tool in {"recall_preview", "list_memories_preview"}:
            raise RuntimeError("unknown tool")
        return {"results": [{"id": "would-record-telemetry"}]}

    client = transport.McpHttp(
        url="http://127.0.0.1:9/mcp",
        executor=transport.DeadlineExecutor(),
        call_fn=older_hub,
    )
    for operation in ("recall", "list_memories"):
        calls.clear()
        if operation == "recall":
            result = client.recall("query", max_response_bytes=8192)
        else:
            result = client.list_memories(max_response_bytes=8192)
        assert result.get("ok") is False
        assert calls == [operation + "_preview"]


@pytest.mark.parametrize("operation", ("list", "recall"))
def test_bounded_evidence_reads_are_batched(operation, store_env, monkeypatch):
    ids = [
        _add(store_env, f"batchproof unique recall row {index}")
        for index in range(3)
    ]
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as setup:
        setup.execute(
            "INSERT INTO evidence(id,session_id,lane,moment,kind,ts,hash,excerpt,ref_path,ref_offset) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("batchproof-evidence", "session", "codex", "pretool", "tool_call",
             "2026-06-01T00:00:00Z", "hash", "bounded evidence fixture", "fixture", 0),
        )
        setup.execute(
            "INSERT INTO memory_evidence(memory_id,evidence_id) VALUES(?,?)",
            (ids[0], "batchproof-evidence"),
        )
        setup.commit()

    for key in tuple(os.environ):
        if key.startswith("ZMEM_") and key not in store_env:
            monkeypatch.delenv(key, raising=False)
    for key, value in store_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ZMEM_HOME", str(ROOT))
    monkeypatch.syspath_prepend(str(ROOT / "skills" / "memory" / "scripts"))
    from storelib import cli

    common = dict(
        limit=10, max_total_rows=10, max_response_bytes=65536,
        max_render_tokens=2048, ids_only=True, cursor=None, json=True,
        for_injection=False, explain=False, namespace=NAMESPACE,
        include_superseded=False, query="batchproof unique",
        include_global=False, global_limit=3, as_of=None,
        prompt_timestamp=None, min_confidence=None, no_mmr=True,
        link_hops=1, link_budget=8, no_unfold=True, no_bump=True,
        no_hybrid=True, hybrid=False, exclude=[], include_cross_project=False,
        moment="pretool", ops_token=[], authorized_namespace=[],
        legacy_unscoped=False,
    )
    statement_log = []
    overflow = {"seen": False}
    max_statements = 128

    def record_statement(sql):
        if len(statement_log) < max_statements:
            statement_log.append(sql)
        else:
            overflow["seen"] = True

    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        conn.row_factory = sqlite3.Row
        conn.set_trace_callback(record_statement)
        before = _telemetry(store_env)
        args = SimpleNamespace(cmd=operation, **common)
        if operation == "recall":
            page = cli._bounded_preview_page(conn, args, hybrid=False)
        else:
            page = cli._bounded_preview_page(conn, args)
        rows = page["results"]
        assert {row["id"] for row in rows} == set(ids)
        assert {row["id"]: row["evidence_available"] for row in rows} == {
            ids[0]: True, ids[1]: False, ids[2]: False,
        }
        evidence_statements = [
            sql for sql in statement_log if "memory_evidence" in sql.lower()
        ]
        normalized = [" ".join(sql.lower().split()) for sql in evidence_statements]
        direct_probes = [
            sql for sql in normalized
            if "select exists(select 1 from memory_evidence where memory_id=" in sql
        ]
        assert not overflow["seen"], "SQLite trace exceeded its 128-statement cap"
        assert not direct_probes, direct_probes

        if operation == "list":
            # The keyset pager performs a bounded revision pass and a bounded
            # render pass. Each pass projects evidence with its page SELECT.
            assert 1 <= len(evidence_statements) <= 4, evidence_statements
            page_probe = (
                "exists(select 1 from memory_evidence where " +
                "memory_evidence.memory_id=memory.id)"
            )
            projected = [sql for sql in normalized if page_probe in sql]
            assert 1 <= len(projected) <= 4, evidence_statements
        else:
            batched_reads = [
                sql for sql in normalized
                if "union all" in sql and "select memory_id, evidence_id" in sql
            ]
            assert len(batched_reads) == 1, evidence_statements

        assert _telemetry(store_env) == before
        conn.set_trace_callback(None)


def _load_response_budget():
    path = (
        ROOT / "skills" / "memory" / "scripts" / "storelib"
        / "response_budget.py"
    )
    spec = importlib.util.spec_from_file_location(
        "zmem_product_budget_response_budget", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _budget_options(budget, *, max_rows=3, max_bytes=65536, cursor=None):
    return budget.BudgetOptions(
        limit=3,
        max_total_rows=max_rows,
        max_response_bytes=max_bytes,
        max_render_tokens=4096,
        cursor=cursor,
    )


def test_continuation_restarts_when_content_changes_after_boundary():
    budget = _load_response_budget()
    rows = [
        {"id": "a", "content": "stable boundary"},
        {"id": "b", "content": "version one"},
    ]
    fixed = {
        "operation": "list",
        "scope": {"namespace": "project:test"},
        "identity": {"incarnation": "fixture-1"},
        "now": 1_800_000_000.0,
    }
    first = budget.render_page(
        rows, _budget_options(budget, max_rows=1), **fixed
    )
    assert [row["id"] for row in first["results"]] == ["a"]
    assert first["next_cursor"]

    rows[1]["content"] = "version two"
    try:
        budget.render_page(
            rows,
            _budget_options(
                budget, max_rows=1, cursor=first["next_cursor"]
            ),
            **fixed,
        )
    except budget.BudgetError as exc:
        assert exc.code == "stale_cursor"
        assert exc.action == "restart"
    else:
        raise AssertionError("changed projection must invalidate continuation")


def test_row_ceiling_is_exact_with_other_budgets_slack():
    budget = _load_response_budget()
    rows = [
        {"id": f"row-{index}", "content": "short evidence"}
        for index in range(3)
    ]
    page = budget.render_page(
        rows,
        _budget_options(budget, max_rows=2),
        operation="list",
        scope={"namespace": "project:test"},
        identity={"incarnation": "fixture-1"},
        now=1_800_000_000.0,
    )
    assert [row["id"] for row in page["results"]] == ["row-0", "row-1"]
    assert page["omitted_count"] == 1
    assert page["next_cursor"]


def test_byte_ceiling_is_exact_with_row_and_token_budgets_slack():
    budget = _load_response_budget()
    rows = [
        {"id": f"row-{index}", "content": "short evidence"}
        for index in range(3)
    ]
    fixed = {
        "operation": "list",
        "scope": {"namespace": "project:test"},
        "identity": {"incarnation": "fixture-1"},
        "now": 1_800_000_000.0,
    }
    measured = []

    def record_measure(payload):
        size = budget._cli_bytes(payload)
        if len(payload["results"]) == 1:
            measured.append(size)
        return size

    roomy = budget.render_page(
        rows, _budget_options(budget), measure=record_measure, **fixed
    )
    assert len(roomy["results"]) == 3
    one_row_cap = min(measured)

    exact = budget.render_page(
        rows,
        _budget_options(budget, max_bytes=one_row_cap),
        **fixed,
    )
    assert len(exact["results"]) == 1
    assert budget._cli_bytes(exact) == one_row_cap


def test_preview_tools_default_to_bounded_pages_and_keep_telemetry(
    store_env: dict[str, str],
) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    memory_id = _add(
        store_env,
        "previewroutefixture uniquephrase " + ("long evidence body " * 180),
    )
    before = _telemetry(store_env)

    async def exercise() -> None:
        async with product_budget_mcp_fixture(
            repo_root=ROOT,
            environment=_mcp_environment(store_env),
            namespace=NAMESPACE,
        ) as fixture:
            names = await fixture.tool_names()
            assert {"recall_preview", "list_memories_preview"}.issubset(names)

            recalled = await fixture.call(
                "recall_preview",
                {
                    "namespace": NAMESPACE,
                    "query": "previewroutefixture uniquephrase",
                    "limit": 5,
                },
            )
            listed = await fixture.call(
                "list_memories_preview",
                {"namespace": NAMESPACE, "limit": 5},
            )
            assert memory_id in {
                row["id"] for row in recalled["payload"]["results"]
            }
            assert memory_id in {
                row["id"] for row in listed["payload"]["results"]
            }

            too_small = await fixture.call(
                "list_memories_preview",
                {
                    "namespace": NAMESPACE,
                    "limit": 5,
                    "max_response_bytes": 512,
                },
            )
            error = too_small["payload"]
            assert error["code"] == "minimum_budget"
            from product_budget_wire_cases import assert_bounded_minimum_budget_error
            assert_bounded_minimum_budget_error(
                too_small["result_bytes"], error, byte_ceiling=512,
                minimum_required_bytes=error["minimum_required_bytes"],
            )

    asyncio.run(exercise())
    assert _telemetry(store_env) == before



def test_mcp_preview_refusals_fit_the_application_wire_cap(store_env) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    async def exercise() -> None:
        async with product_budget_mcp_fixture(
            repo_root=ROOT, environment=_mcp_environment(store_env), namespace=NAMESPACE,
        ) as fixture:
            for tool in ("recall", "recall_preview", "list_memories", "list_memories_preview"):
                args = {"namespace": "project:" + "界" * 1200, "max_response_bytes": 512}
                if tool.startswith("recall"):
                    args["query"] = "synthetic evidence"
                reply = await fixture.call(tool, args)
                assert reply["payload"]["error"] == "namespace_not_allowed"
                assert len(reply["result_bytes"]) <= 512
            incompatible = await fixture.call("list_memories_preview", {
                "namespace": NAMESPACE, "client_protocol": "界" * 1200,
                "max_response_bytes": 512,
            })
            assert incompatible["payload"]["error"] == "protocol_incompatible"
            assert len(incompatible["result_bytes"]) <= 512

    asyncio.run(exercise())


def test_mcp_preview_preserves_post_admission_deadline_and_error_codes(
    store_env, monkeypatch,
) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    async def exercise() -> None:
        async with product_budget_mcp_fixture(
            repo_root=ROOT, environment=_mcp_environment(store_env), namespace=NAMESPACE,
        ) as fixture:
            for child_output, code in (
                ({"ok": False, "stdout": "", "deadline_exceeded": True}, "deadline_exceeded"),
                ({"ok": False, "stdout": '{"code":"stale_cursor","action":"restart"}'}, "stale_cursor"),
            ):
                calls = []

                async def child(*args, **kwargs):
                    calls.append(kwargs)
                    return child_output

                monkeypatch.setattr(fixture.implementation, "_run_store_async", child)
                result = await fixture.call("list_memories_preview", {
                    "namespace": NAMESPACE, "max_response_bytes": 512, "deadline_ms": 5000,
                })
                assert len(calls) == 1, "the fixture must reach post-admission handling"
                assert result["payload"]["error"] == code
                assert len(result["result_bytes"]) <= 512

    asyncio.run(exercise())



def test_pager_fast_measurement_matches_exact_for_partial_and_final_pages():
    from dataclasses import replace

    budget = _load_response_budget()
    fixed = {"operation": "recall", "scope": {"namespace": "project:test"},
             "identity": {"incarnation": "fixed"}, "now": 1_800_000_000.0}
    rows = [
        {"id": "primary", "content": "quoted \"日本語\n" * 100},
        {"id": "past", "content": "an unfolded version", "unfold_of": "primary"},
        {"id": "neighbor", "content": "linked evidence",
         "link_of": "primary", "link_relation": "contradicts", "contested_link": True},
        {"id": "second", "content": "next result", "source_ref": "東京/provenance"},
    ]
    for measure in (budget._cli_bytes, budget.mcp_response_bytes):
        def reference(payload):
            return measure(payload)

        options = replace(_budget_options(budget, max_rows=4), limit=1)
        first = budget.render_page(rows, options, measure=reference, **fixed)
        assert [row["id"] for row in first["results"]] == ["primary", "past", "neighbor"]
        second = budget.render_page(
            rows, replace(options, cursor=first["next_cursor"]), measure=reference, **fixed,
        )
        assert [row["id"] for row in second["results"]] == ["second"]
        assert second["next_cursor"] is None
        for cursor, expected in ((None, first), (first["next_cursor"], second)):
            wire = measure(expected)
            exact_bytes = len(wire) if isinstance(wire, bytes) else wire
            tightly_capped = replace(options, cursor=cursor, max_response_bytes=exact_bytes)
            assert budget.render_page(rows, tightly_capped, measure=measure, **fixed) == expected


def test_ids_page_sizing_touches_only_small_probes_and_one_final_envelope(monkeypatch):
    from dataclasses import replace

    budget = _load_response_budget()
    exact = budget._cli_bytes
    measured_lengths = []

    def measured(payload):
        measured_lengths.append(len(payload["results"]))
        return exact(payload)

    monkeypatch.setattr(budget, "_cli_bytes", measured)
    opts = replace(_budget_options(budget, max_rows=256), limit=256, ids_only=True)
    page = budget.render_page(
        [{"id": f"preview-row-{index:04}"} for index in range(256)], opts,
        operation="list", scope={}, identity={"fixture": 1}, now=1_800_000_000.0,
    )
    assert len(page["results"]) == 256
    assert [length for length in measured_lengths if length > 2] == [256]
