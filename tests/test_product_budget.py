"""Public-path acceptance checks for bounded list and recall responses.

Each test uses a disposable SQLite store and deterministic fixture data.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Thread

import pytest
import _store_guard  # noqa: F401  (issue #244 isolation guard)


ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
NAMESPACE = "project:product-budget"
TIMEOUT_SECONDS = 8
OUTPUT_CEILING = 64 * 1024
TEST_NOW = "2026-06-01T00:00:00Z"


@pytest.fixture
def store_env(tmp_path: Path) -> dict[str, str]:
    """Pin all store paths before the first store.py process imports storelib."""
    store_path = tmp_path / "store.sqlite"
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")},
        "ZMEM_STORE": str(store_path),
        "ZMEM_DATA": str(tmp_path),
        "ZMEM_MODELS_DIR": str(tmp_path / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_EMBED_PROFILE": "fake",
        "ZMEM_TEST_NOW": TEST_NOW,
    }
    initialized = _run(env, "init")
    assert initialized.returncode == 0, initialized.stderr.decode("utf-8", errors="replace")
    return env


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[bytes]:
    argv = [sys.executable, "-X", "utf8", str(STORE), *args]
    buffers = (bytearray(), bytearray())
    overflowed = []
    with subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as child:
        assert child.stdout is not None and child.stderr is not None

        def drain(pipe, buffer):
            while chunk := pipe.read1(4096):
                if len(buffer) + len(chunk) > OUTPUT_CEILING:
                    overflowed.append(True)
                    child.kill()
                    return
                buffer.extend(chunk)

        readers = [
            Thread(target=drain, args=pair, daemon=True)
            for pair in zip((child.stdout, child.stderr), buffers, strict=True)
        ]
        for reader in readers:
            reader.start()
        try:
            child.wait(timeout=TIMEOUT_SECONDS)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)
            for reader in readers:
                reader.join(timeout=2)
                assert not reader.is_alive(), "store output pipe did not close"
        assert not overflowed, "store exceeded the fixture output ceiling"
    return subprocess.CompletedProcess(argv, child.returncode, *map(bytes, buffers))


def _add(env: dict[str, str], content: str, *, namespace: str = NAMESPACE) -> str:
    result = _run(
        env, "add", "--namespace", namespace, "--type", "fact",
        "--content", content, "--signal", "test", "--confidence", "0.9",
        "--no-dedup",
        "--json",
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    doc = json.loads(result.stdout.decode("utf-8"))
    memory_id = doc["id"]
    with closing(sqlite3.connect(env["ZMEM_STORE"])) as conn:
        conn.execute(
            "UPDATE memory SET valid_from=?, ingestion_ts=? WHERE id=?",
            (TEST_NOW, TEST_NOW, memory_id),
        )
        conn.commit()
    return memory_id


def _decode_json(result: subprocess.CompletedProcess[bytes]) -> dict:
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    return json.loads(result.stdout.decode("utf-8"))


def _list_args(*, limit: int, max_rows: int = 20) -> tuple[str, ...]:
    return (
        "list", "--namespace", NAMESPACE, "--limit", str(limit), "--json",
        "--max-total-rows", str(max_rows),
    )


def _mcp_environment(store_env: dict[str, str]) -> dict[str, str | None]:
    env = {key: None for key in os.environ if key.startswith("ZMEM_")}
    env.update({key: value for key, value in store_env.items() if key.startswith("ZMEM_")})
    env["ZMEM_HOME"] = str(ROOT)
    return env


async def _mcp_limits(store_env: dict[str, str]) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture
    from product_budget_wire_cases import assert_mcp_wire_budget_matrix

    async with product_budget_mcp_fixture(
        repo_root=ROOT, environment=_mcp_environment(store_env), namespace=NAMESPACE,
    ) as fixture:
        common = {"namespace": NAMESPACE, "query": "mcpbudgetfixture", "limit": 10}
        before_legacy = {row[0]: row[1:] for row in _telemetry(store_env)}
        legacy = (await fixture.call("recall", common))["payload"]
        assert len(legacy["results"]) >= 5
        legacy_ids = {row["id"] for row in legacy["results"]}
        after_legacy = {row[0]: row[1:] for row in _telemetry(store_env)}
        assert legacy_ids and any(
            after_legacy[memory_id][0] > before_legacy[memory_id][0]
            for memory_id in legacy_ids
        ), "the explicit legacy recall control must bump retrieval_count"
        # Take the preview-only baseline after the intentional legacy bump.
        # Every subsequent bounded page, including the rerender matrix, must
        # leave retrieval telemetry unchanged.
        bounded_baseline = _telemetry(store_env)

        async def request(**budget):
            result = await fixture.call("recall", {**common, "max_total_rows": 10, **budget})
            payload = result["payload"]
            return {
                "application_result_bytes": result["result_bytes"],
                "payload": payload,
            }

        first = await request(max_response_bytes=48 * 1024, max_render_tokens=512)
        widest = await request(max_response_bytes=48 * 1024, max_render_tokens=2048)
        assert len(widest["payload"]["results"]) > len(first["payload"]["results"])
        await assert_mcp_wire_budget_matrix(request, byte_ceiling=48 * 1024)
        cap = len(first["application_result_bytes"]) + 512
        assert cap < len(widest["application_result_bytes"])
        tight = await request(max_response_bytes=cap, max_render_tokens=2048)
        assert len(tight["application_result_bytes"]) <= cap
        assert len(tight["payload"]["results"]) < len(widest["payload"]["results"])

    async with product_budget_mcp_fixture(
        repo_root=ROOT, environment=_mcp_environment(store_env),
        namespace=NAMESPACE, postgres_inventory=True,
    ) as postgres:
        names = await postgres.tool_names()
        assert {"hello", "recent", "prefetch"}.issubset(names)
        assert names.isdisjoint({"recall", "list_memories"})
    assert _telemetry(store_env) == bounded_baseline



async def _mcp_project(store_env: dict[str, str], expected: set[str], denied_id: str) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture
    from product_budget_wire_cases import assert_mcp_ids_first_details

    async with product_budget_mcp_fixture(
        repo_root=ROOT, environment=_mcp_environment(store_env), namespace=NAMESPACE,
    ) as fixture:
        projected = (await fixture.call("list_memories", {
            "namespace": NAMESPACE, "limit": 10, "ids_only": True,
            "max_total_rows": 10, "max_response_bytes": 4096, "max_render_tokens": 1024,
        }))["payload"]
        detail = {
            mid: (await fixture.call("get_memory", {"id": mid}))["payload"]
            for mid in sorted(expected | {denied_id})
        }
        assert_mcp_ids_first_details(
            projected, expected_ids=expected, get_detail=detail.__getitem__, denied_id=denied_id,
        )


async def _mcp_grant_change(store_env: dict[str, str]) -> None:
    from product_budget_mcp_fixture import product_budget_mcp_fixture
    from product_budget_wire_cases import assert_mcp_grant_cursor

    async with product_budget_mcp_fixture(
        repo_root=ROOT, environment=_mcp_environment(store_env),
        namespace=NAMESPACE, include_global=True,
    ) as fixture:
        params = {
            "namespace": NAMESPACE, "query": "Stable page fixture", "limit": 2,
            "max_total_rows": 10, "max_response_bytes": 8192, "max_render_tokens": 2048,
        }
        first = (await fixture.call("recall", params))["payload"]
        assert first["next_cursor"]
        next_params = {**params, "cursor": first["next_cursor"]}
        allowed = (await fixture.call("recall", next_params))["payload"]
        assert allowed["results"] and allowed["revision"] == first["revision"]
        await assert_mcp_grant_cursor(
            server=fixture.server, verifier=fixture.verifier,
            access_token=fixture.verified_token, token_key=fixture.key,
            map_path=fixture.map_path, namespace=NAMESPACE,
            tool="recall", continuation_args=next_params,
        )


def test_envelope(store_env: dict[str, str]) -> None:
    """The complete UTF-8 stdout, including JSON wrapper and final newline, fits."""
    _add(store_env, "Café memory: " + "naïve résumé 東京 " * 48)
    _add(store_env, "Second memory: " + "übermäßig " * 40)
    _add(store_env, "Third memory: " + "jalapeño " * 36)

    # Legacy callers keep the existing unbounded shape and parse contract.
    legacy = _run(
        store_env, "list", "--namespace", NAMESPACE, "--limit", "20", "--json",
    )
    assert legacy.returncode == 0, legacy.stderr.decode("utf-8", errors="replace")
    legacy_doc = json.loads(legacy.stdout.decode("utf-8"))
    assert {"namespace", "count", "memories"}.issubset(legacy_doc)
    assert legacy_doc["count"] == 3
    legacy_rows = legacy_doc["memories"]
    assert len(legacy_rows) == 3
    assert all("preview" in row for row in legacy_rows)

    capped = _run(
        store_env, *_list_args(limit=20, max_rows=2),
        "--max-response-bytes", "1200", "--max-render-tokens", "512",
    )
    doc = _decode_json(capped)
    assert len(capped.stdout) <= 1200
    assert capped.stdout.endswith(b"\n")
    assert doc["results"]
    assert all("preview" in row and "content" not in row for row in doc["results"])
    assert isinstance(doc["revision"], str) and doc["revision"]
    assert isinstance(doc["omitted_count"], int) and doc["omitted_count"] > 0
    assert any(text.encode("utf-8") in capped.stdout for text in (
        "Café", "naïve", "übermäßig", "jalapeño", "東京",
    )), "the bounded payload must exercise multibyte UTF-8"

    seed_id = _add(store_env, "sentinelfocusquery detaches a source constraint")
    neighbor_id = _add(store_env, "Context adjacent to the source: " + "résumé 東京 " * 180)
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        conn.execute(
            "INSERT INTO memory_link(src_id,dst_id,relation,score,created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (seed_id, neighbor_id, "contradicts", 0.99, TEST_NOW),
        )
        conn.commit()

    recall = (
        "recall", "--query", "sentinelfocusquery", "--namespace", NAMESPACE,
        "--limit", "1", "--json", "--no-hybrid", "--no-mmr",
        "--link-hops", "1", "--link-budget", "10",
    )
    legacy_output = _run(store_env, *recall, "--no-bump")
    legacy_recall = _decode_json(legacy_output)
    assert len(legacy_output.stdout) > 1024
    assert any(
        row["id"] == neighbor_id and "link_relation" in row
        for row in legacy_recall["results"]
    )
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        before = conn.execute(
            "SELECT id, retrieval_count, surfaced_count FROM memory ORDER BY id"
        ).fetchall()
    capped_bytes = _run(
        store_env, *recall, "--max-total-rows", "20",
        "--max-response-bytes", "1024", "--max-render-tokens", "2048",
    )
    assert len(capped_bytes.stdout) <= 1024
    assert [row["id"] for row in _decode_json(capped_bytes)["results"]] == [seed_id]

    capped_recall = _run(
        store_env, *recall, "--max-total-rows", "1",
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
    )
    assert len(capped_recall.stdout) <= 4096
    limited = _decode_json(capped_recall)
    assert [row["id"] for row in limited["results"]] == [seed_id]
    assert limited["omitted_count"] >= 1
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        assert conn.execute(
            "SELECT id, retrieval_count, surfaced_count FROM memory ORDER BY id"
        ).fetchall() == before

    roomy = _decode_json(_run(
        store_env, *recall, "--max-total-rows", "20",
        "--max-response-bytes", "8192", "--max-render-tokens", "2048",
    ))
    linked = next(row for row in roomy["results"] if row["id"] == neighbor_id)
    assert linked["link_relation"] == "contradicts"
    assert linked["contested_link"] is True

    # If even the irreducible wrapper cannot fit, the error is itself bounded.
    too_small = _run(
        store_env, *_list_args(limit=20),
        "--max-response-bytes", "1", "--max-render-tokens", "512",
    )
    assert too_small.returncode != 0
    assert len(too_small.stdout) + len(too_small.stderr) <= 512
    _error_code(too_small, "invalid_budget")
    irreducible = _run(
        store_env, *recall, "--max-total-rows", "20",
        "--max-response-bytes", "512", "--max-render-tokens", "1",
    )
    minimum = _error_code(irreducible, "minimum_budget")
    assert len(irreducible.stdout) <= 512
    assert minimum["minimum_required_tokens"] > 1
    for index in range(6):
        _add(store_env, f"mcpbudgetfixture item {index}: 東京 " + "traceable source text " * 62)
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        conn.execute(
            "UPDATE memory SET source_ref=? WHERE content LIKE ?",
            ("fixture/provenance/" + "東京 reference " * 12, "mcpbudgetfixture%"),
        )
        conn.commit()
    asyncio.run(_mcp_limits(store_env))


def test_bounded_recall_caps_and_binds_the_effective_global_limit(store_env: dict[str, str]) -> None:
    project_id = _add(store_env, "globalbudgetfixture project anchor")
    global_id = _add(
        store_env, "globalbudgetfixture user anchor", namespace="user:global",
    )
    args = (
        "recall", "--query", "globalbudgetfixture", "--namespace", NAMESPACE,
        "--include-global", "--no-hybrid", "--no-mmr", "--ids-only",
        "--max-total-rows", "1", "--json",
    )
    first = _decode_json(_run(store_env, *args, "--global-limit", str(10**20)))
    assert [row["id"] for row in first["results"]] == [project_id]
    assert first["next_cursor"]
    second = _decode_json(_run(
        store_env, *args, "--global-limit", "128", "--cursor", first["next_cursor"],
    ))
    assert [row["id"] for row in second["results"]] == [global_id]
    assert second["revision"] == first["revision"]
    assert second["next_cursor"] is None


def test_bounded_recall_retains_cross_project_tier(store_env: dict[str, str]) -> None:
    current = _add(store_env, "crossbudgetfixture primary memory")
    foreign = _add(
        store_env, "crossbudgetfixture foreign test result", namespace="project:another",
    )
    args = (
        "recall", "--query", "crossbudgetfixture", "--namespace", NAMESPACE,
        "--include-cross-project", "--ops-token", "merge", "--no-hybrid",
        "--no-mmr", "--json",
    )
    legacy = _decode_json(_run(store_env, *args, "--no-bump"))
    assert {(row["id"], row.get("tier")) for row in legacy["results"]} == {
        (current, None), (foreign, "cross"),
    }
    preview = _decode_json(_run(store_env, *args, "--max-total-rows", "10"))
    assert {(row["id"], row.get("tier")) for row in preview["results"]} == {
        (current, None), (foreign, "cross"),
    }


def test_project(store_env: dict[str, str]) -> None:
    """IDs-first omits bodies; selected IDs can be resolved by the public get path."""
    with_evidence = _add(store_env, "Project evidence alpha with provenance.")
    without_evidence = _add(store_env, "Project evidence beta with no association.")
    expected = {with_evidence, without_evidence}
    with closing(sqlite3.connect(store_env["ZMEM_STORE"])) as conn:
        conn.execute(
            "INSERT INTO evidence(id,session_id,lane,moment,kind,ts,hash,excerpt,ref_path,ref_offset) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("fixture-evidence", "session", "codex", "pretool", "tool_call",
             TEST_NOW, "hash", "Fixture evidence excerpt", "fixture", 0),
        )
        conn.execute(
            "INSERT INTO memory_evidence(memory_id,evidence_id) VALUES(?,?)",
            (with_evidence, "fixture-evidence"),
        )
        conn.commit()
    result = _run(
        store_env, *_list_args(limit=10),
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
        "--ids-only",
    )
    doc = _decode_json(result)
    assert len(doc["results"]) == len(expected)
    assert {row["id"] for row in doc["results"]} == expected
    assert {row["id"]: row["evidence_available"] for row in doc["results"]} == {
        with_evidence: True, without_evidence: False,
    }
    assert all("content" not in row and "preview" not in row for row in doc["results"])
    assert isinstance(doc["revision"], str) and doc["revision"]
    assert doc["omitted_count"] == 0

    for memory_id in expected:
        detail = _decode_json(_run(store_env, "get", "--id", memory_id))
        assert detail["id"] == memory_id
        assert "content" in detail and detail["content"]
    evidence = _decode_json(_run(
        store_env, "evidence", "for", with_evidence, "--json",
    ))
    assert [row["id"] for row in evidence["evidence"]] == ["fixture-evidence"]
    denied = _add(store_env, "Synthetic content in a different project.", namespace="project:outside-budget")
    asyncio.run(_mcp_project(store_env, expected, denied))
    from product_budget_remote_fixture import assert_remote_cli_emitter_cases
    assert_remote_cli_emitter_cases()


def _telemetry(env: dict[str, str]) -> list[tuple]:
    with closing(sqlite3.connect(env["ZMEM_STORE"])) as conn:
        return conn.execute(
            "SELECT id, retrieval_count, surfaced_count, last_retrieved, last_surfaced "
            "FROM memory ORDER BY id"
        ).fetchall()


def _error_code(result: subprocess.CompletedProcess[bytes], code: str) -> dict:
    assert result.returncode != 0
    body = json.loads((result.stdout or result.stderr).decode("utf-8"))
    assert body["code"] == code
    assert not body.get("results")
    return body


def test_resume(store_env: dict[str, str]) -> None:
    """Unchanged pages compose without duplicates; a write invalidates the cursor."""
    for i in range(5):
        _add(store_env, f"Stable page fixture row {i}: deterministic payload.")

    full = _decode_json(_run(
        store_env, *_list_args(limit=20),
        "--max-response-bytes", "8192", "--max-render-tokens", "2048",
    ))
    expected_ids = [row["id"] for row in full["results"]]
    assert len(expected_ids) == 5

    first = _decode_json(_run(
        store_env, *_list_args(limit=2),
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
    ))
    pages = list(first["results"])
    cursor = first.get("next_cursor")
    assert cursor
    assert first["revision"] == full["revision"]
    for _ in range(4):
        if not cursor:
            break
        page = _decode_json(_run(
            store_env, *_list_args(limit=2),
            "--max-response-bytes", "4096", "--max-render-tokens", "1024",
            "--cursor", cursor,
        ))
        assert page["revision"] == full["revision"]
        pages.extend(page["results"])
        cursor = page.get("next_cursor")
    observed_ids = [row["id"] for row in pages]
    assert observed_ids == expected_ids
    assert len(observed_ids) == len(set(observed_ids))

    recall_page = (
        "recall", "--query", "Stable page fixture", "--namespace", NAMESPACE,
        "--limit", "2", "--json", "--no-hybrid", "--no-mmr", "--link-hops", "0",
        "--max-total-rows", "20", "--max-response-bytes", "4096",
        "--max-render-tokens", "1024",
    )
    recalled = _decode_json(_run(store_env, *recall_page))
    assert recalled["next_cursor"]
    later = {**store_env, "ZMEM_TEST_NOW": "2026-06-01T00:01:00Z"}
    continued = _decode_json(_run(
        later, *recall_page, "--cursor", recalled["next_cursor"],
    ))
    assert continued["revision"] == recalled["revision"]
    assert {row["id"] for row in recalled["results"]}.isdisjoint(
        row["id"] for row in continued["results"]
    )

    before_errors = _telemetry(store_env)
    malformed = _run(store_env, *recall_page, "--cursor", "invalid:cursor")
    _error_code(malformed, "invalid_cursor")
    expired = _run(
        {**store_env, "ZMEM_TEST_NOW": "2026-06-01T01:00:00Z"},
        *recall_page, "--cursor", recalled["next_cursor"],
    )
    assert _error_code(expired, "stale_cursor")["action"] == "restart"
    assert _telemetry(store_env) == before_errors

    changed_scope = _run(
        store_env, "list", "--namespace", "project:another-scope", "--limit", "2",
        "--json", "--max-total-rows", "20", "--max-response-bytes", "4096",
        "--max-render-tokens", "1024", "--cursor", first["next_cursor"],
    )
    assert _error_code(changed_scope, "stale_cursor")["action"] == "restart"
    assert _telemetry(store_env) == before_errors

    snapshot_dir = Path(store_env["ZMEM_STORE"]).parent / "cursor-snapshots"
    backup = _run(store_env, "backup", "--out-dir", str(snapshot_dir))
    assert backup.returncode == 0, backup.stderr.decode("utf-8", errors="replace")
    snapshots = list(snapshot_dir.glob("store-*.sqlite"))
    assert len(snapshots) == 1
    restore = _run(
        store_env, "restore", "--from", str(snapshots[0]), "--force",
        "--out-dir", str(snapshot_dir),
    )
    assert restore.returncode == 0, restore.stderr.decode("utf-8", errors="replace")
    replaced = _run(
        store_env, *_list_args(limit=2),
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
        "--cursor", first["next_cursor"],
    )
    assert _error_code(replaced, "stale_cursor")["action"] == "restart"
    assert _telemetry(store_env) == before_errors
    fresh = _decode_json(_run(
        store_env, *_list_args(limit=20),
        "--max-response-bytes", "8192", "--max-render-tokens", "2048",
    ))
    assert [row["id"] for row in fresh["results"]] == expected_ids
    assert fresh["revision"] != full["revision"]

    stale = _decode_json(_run(
        store_env, *_list_args(limit=2),
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
    ))
    stale_cursor = stale.get("next_cursor")
    assert stale_cursor
    _add(store_env, "Mutation after cursor creation invalidates its revision.")
    after_mutation = _telemetry(store_env)
    response = _run(
        store_env, *_list_args(limit=2),
        "--max-response-bytes", "4096", "--max-render-tokens", "1024",
        "--cursor", stale_cursor,
    )
    assert _error_code(response, "stale_cursor")["action"] == "restart"
    assert _telemetry(store_env) == after_mutation
    _add(store_env, "Stable page fixture, scoped global contrast.", namespace="user:global")
    before_mcp = _telemetry(store_env)
    asyncio.run(_mcp_grant_change(store_env))
    assert _telemetry(store_env) == before_mcp

def test_mcp_client_preview_unknown_tool_classifier_uses_sdk_results(
    store_env: dict[str, str], monkeypatch,
) -> None:
    """Distinguish MCP unknown-tool errors from preview and legacy envelopes."""
    import contextlib
    import importlib.util
    import mcp
    import mcp.client.streamable_http
    from mcp.types import CallToolResult
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    client_path = ROOT / "hermes-plugin" / "server" / "mcp_client.py"
    spec = importlib.util.spec_from_file_location(
        "product_budget_mcp_client_classifier_test", client_path,
    )
    assert spec is not None and spec.loader is not None
    mcp_client = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mcp_client)

    async def call_client(sdk_result, tool: str, arguments: dict):
        class StubSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return False

            async def initialize(self):
                return None

            async def call_tool(self, requested_tool, requested_arguments):
                assert requested_tool == tool
                assert requested_arguments == arguments
                return sdk_result

        class StubStream:
            async def __aenter__(self):
                return object(), object(), None

            async def __aexit__(self, exc_type, exc, traceback):
                return False

        @contextlib.asynccontextmanager
        async def streamablehttp_client(url, *, headers):
            assert url == "http://sdk-boundary.invalid/mcp"
            assert headers == {"Authorization": "Bearer synthetic-client-token"}
            async with StubStream() as streams:
                yield streams

        monkeypatch.setattr(mcp, "ClientSession", lambda read, write: StubSession())
        monkeypatch.setattr(
            mcp.client.streamable_http, "streamablehttp_client", streamablehttp_client,
        )
        return await mcp_client._call(
            "http://sdk-boundary.invalid/mcp", "synthetic-client-token",
            tool, arguments,
        )

    async def exercise() -> None:
        async with product_budget_mcp_fixture(
            repo_root=ROOT,
            environment=_mcp_environment(store_env),
            namespace=NAMESPACE,
            postgres_inventory=True,
        ) as old_hub:
            assert "list_memories_preview" not in await old_hub.tool_names()
            unknown_wire = await old_hub.call(
                "list_memories_preview", {"max_response_bytes": 512},
            )
            assert unknown_wire["result"]["isError"] is True
            assert any(
                block.get("text") == "Unknown tool: list_memories_preview"
                for block in unknown_wire["result"]["content"]
            )
            unknown_sdk = CallToolResult.model_validate(unknown_wire["result"])
            assert await call_client(
                unknown_sdk, "list_memories_preview", {"max_response_bytes": 512},
            ) == {"ok": False, "reason": "bounded-page-unsupported"}

            arbitrary_error = CallToolResult.model_validate({
                "content": [{"type": "text", "text": "synthetic unrelated tool failure"}],
                "isError": True,
            })
            with pytest.raises(RuntimeError, match="synthetic unrelated tool failure"):
                await call_client(
                    arbitrary_error, "list_memories_preview",
                    {"max_response_bytes": 512},
                )

        async with product_budget_mcp_fixture(
            repo_root=ROOT, environment=_mcp_environment(store_env),
            namespace=NAMESPACE,
        ) as hub:
            preview_args = {
                "namespace": "project:unauthorized",
                "max_response_bytes": 512,
            }
            preview_wire = await hub.call("list_memories_preview", preview_args)
            assert preview_wire["result"].get("isError") is not True
            assert preview_wire["payload"]["error"] == "namespace_not_allowed"
            preview_sdk = CallToolResult.model_validate(preview_wire["result"])
            assert preview_sdk.structuredContent["error"] == "namespace_not_allowed"
            preview_client = await call_client(
                preview_sdk, "list_memories_preview", preview_args,
            )
            assert preview_client["error"] == "namespace_not_allowed"

            protocol_args = {
                "namespace": NAMESPACE,
                "client_protocol": "unsupported-" + "x" * 1200,
                "max_response_bytes": 512,
            }
            protocol_wire = await hub.call("list_memories_preview", protocol_args)
            assert protocol_wire["payload"]["error"] == "protocol_incompatible"
            assert protocol_wire["payload"]["code"] == "protocol_incompatible"
            protocol_sdk = CallToolResult.model_validate(protocol_wire["result"])
            protocol_client = await call_client(
                protocol_sdk, "list_memories_preview", protocol_args,
            )
            assert protocol_client["error"] == protocol_client["code"] == "protocol_incompatible"

            for marker in (
                {"deadline_exceeded": True, "deadline_ms": 17},
                {"code": "deadline_exceeded", "deadline_ms": 23},
            ):
                async def stdout_deadline(*_args, **_kwargs):
                    return {
                        "ok": False, "stdout": json.dumps(marker), "stderr": "",
                    }

                monkeypatch.setattr(
                    hub.implementation, "_run_store_async", stdout_deadline,
                )
                deadline_args = {"namespace": NAMESPACE, "max_response_bytes": 512}
                deadline_wire = await hub.call("list_memories_preview", deadline_args)
                assert deadline_wire["result"].get("isError") is not True
                deadline_payload = deadline_wire["payload"]
                assert deadline_payload["error"] == "deadline_exceeded"
                assert deadline_payload["code"] == "deadline_exceeded"
                assert deadline_payload["action"] == "retry"
                assert deadline_payload["deadline_ms"] == marker["deadline_ms"]
                deadline_sdk = CallToolResult.model_validate(deadline_wire["result"])
                deadline_client = await call_client(
                    deadline_sdk, "list_memories_preview", deadline_args,
                )
                assert deadline_client["error"] == "deadline_exceeded"
                assert deadline_client["action"] == "retry"
                assert deadline_client["deadline_ms"] == marker["deadline_ms"]

            legacy_args = {"namespace": "project:unauthorized"}
            legacy_wire = await hub.call("list_memories", legacy_args)
            assert legacy_wire["result"].get("isError") is not True
            legacy_sdk = CallToolResult.model_validate(legacy_wire["result"])
            with pytest.raises(mcp_client.ToolRefusalError) as refusal:
                await call_client(legacy_sdk, "list_memories", legacy_args)
            assert str(refusal.value) == "namespace_not_allowed"

    asyncio.run(exercise())
