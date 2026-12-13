"""Rolling-upgrade routing for bounded fleet preview reads.

New CLI flags must reach a preview-only hub tool. Older hubs must not silently
answer the request through ordinary recall, which records retrieval telemetry.
"""
from __future__ import annotations

import importlib.util
import asyncio
from pathlib import Path
import sys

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
            assert error["minimum_required_bytes"] > 512
            assert len(too_small["result_bytes"]) <= 512

    asyncio.run(exercise())
    assert _telemetry(store_env) == before
