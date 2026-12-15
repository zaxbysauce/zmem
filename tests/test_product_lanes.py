"""Public CLI acceptance checks for recall diagnostics (issue #619)."""

import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading

import _store_guard  # noqa: F401
import pytest


STORE = Path(__file__).resolve().parents[1] / "skills/memory/scripts/store.py"
NAMESPACE = "project:product-lanes"


@pytest.fixture
def fixture(tmp_path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")}
    env.update({
        "ZMEM_STORE": str(tmp_path / "store.sqlite"),
        "ZMEM_DATA": str(tmp_path / "data"),
        "ZMEM_BACKUP_DIR": str(tmp_path / "backups"),
        "ZMEM_MODELS_DIR": str(tmp_path / "missing-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_EMBED_PROFILE": "fake",
        "ZMEM_TEST_NOW": "2026-06-01T00:00:00Z",
    })

    def run(*args, parse_json=True, exit_code=0):
        proc = subprocess.Popen([sys.executable, str(STORE), *args], env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        outputs = [bytearray(), bytearray()]
        exceeded = threading.Event()

        def drain(stream, output, cap):
            try:
                while True:
                    chunk = stream.read(8192)
                    if not chunk:
                        break
                    remaining = cap - len(output)
                    output.extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        exceeded.set()
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
                        break
            finally:
                stream.close()

        threads = [threading.Thread(target=drain, args=(proc.stdout, outputs[0], 1_000_000)),
                   threading.Thread(target=drain, args=(proc.stderr, outputs[1], 100_000))]
        for thread in threads:
            thread.start()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
            raise
        finally:
            for thread in threads:
                thread.join(timeout=10)
        assert all(not thread.is_alive() for thread in threads), "output drain did not stop"
        assert not exceeded.is_set(), "child output exceeded the bounded capture"
        stdout, stderr = (bytes(output) for output in outputs)
        assert proc.returncode == exit_code, stderr.decode("utf-8", errors="replace")
        return json.loads(stdout) if parse_json and stdout.strip() else None

    run("init", parse_json=False)
    conn = sqlite3.connect(env["ZMEM_STORE"])
    for mid, content, source in [
        ("a0000000-0000-4000-8000-000000000001", "alpha deployment pipeline runbook", ""),
        ("a0000000-0000-4000-8000-000000000002", "orchid maintenance notes", "session:unverified"),
        ("a0000000-0000-4000-8000-000000000003", "violet evidence collection", "session:fixture"),
        ("a0000000-0000-4000-8000-000000000004", "rollback runbook steps", "session:fixture"),
        ("a0000000-0000-4000-8000-000000000005", "cobalt archival memo",
         f"file:{tmp_path / 'missing.md'}"),
    ]:
        conn.execute("""INSERT INTO memory
            (id,namespace,type,content,tags,source_ref,source_hash,confidence,signal,
             valid_from,valid_until,update_of,taint,superseded_at,ingestion_ts,content_norm)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (mid, NAMESPACE, "fact", content, "fixture", source, "", 0.9, "test",
             "2026-01-01T00:00:00Z", "", "", "trusted_internal", None,
             "2026-01-01T00:00:00Z", content))
    evidence_ids = [f"fixture-evidence-{n:03d}" for n in range(257)]
    conn.executemany(
        "INSERT INTO evidence(id,session_id,lane,moment,kind,ts,hash,excerpt,ref_path,ref_offset) VALUES(?,?,?,?,?,?,?,?,?,?)",
        [(eid, "fixture", "codex", "pretool", "tool_call", "2026-01-01T00:00:00Z",
          "hash", "fixture", "tests/fixture", n) for n, eid in enumerate(evidence_ids)],
    )
    conn.executemany("INSERT INTO memory_evidence(memory_id,evidence_id) VALUES(?,?)",
                     [("a0000000-0000-4000-8000-000000000003", eid) for eid in evidence_ids])
    conn.execute("INSERT INTO memory_link(src_id,dst_id,relation,score,created_at) VALUES(?,?,?,?,?)",
                 ("a0000000-0000-4000-8000-000000000002",
                  "a0000000-0000-4000-8000-000000000004", "related", 0.9,
                  "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO memory_link(src_id,dst_id,relation,score,created_at) VALUES(?,?,?,?,?)",
                 ("a0000000-0000-4000-8000-000000000001",
                  "a0000000-0000-4000-8000-000000000003", "related", 0.9,
                  "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO entity(id,kind,canonical_name,created_at,updated_at) VALUES(?,?,?,?,?)",
                 ("b0000000-0000-4000-8000-000000000001", "tool", "alpha",
                  "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    conn.execute("INSERT INTO entity_alias(entity_id,alias_norm) VALUES(?,?)",
                 ("b0000000-0000-4000-8000-000000000001", "alpha"))
    conn.execute("INSERT INTO memory_entity(memory_id,entity_id,role) VALUES(?,?,'mentions')",
                 ("a0000000-0000-4000-8000-000000000001",
                  "b0000000-0000-4000-8000-000000000001"))
    conn.commit()
    conn.close()

    def recall(query, *args):
        preview = () if "--explain" in args else ("--max-response-bytes", "100000")
        return run("recall", "--query", query, "--namespace", NAMESPACE,
                   "--no-bump", "--no-auto-rekey", *preview, "--json", *args)
    recall.env = env
    recall.run = run
    return recall


def test_lanes(fixture):
    hit = fixture("alpha deployment", "--no-hybrid", "--diagnostics")
    empty = fixture("zzqvnonexistent", "--no-hybrid", "--diagnostics")
    assert hit["diagnostics"]["lanes"]["lexical"] == "searched_with_results"
    assert empty["diagnostics"]["lanes"]["lexical"] == "searched_without_hits"
    assert hit["diagnostics"]["lanes"]["vector"] == "disabled"
    explained = fixture("alpha deployment", "--no-hybrid", "--explain")
    assert explained["diagnostics"]["lanes"]["lexical"] == "searched_with_results"
    deferred = fixture("...", "--no-hybrid", "--diagnostics")
    assert deferred["diagnostics"]["lanes"]["lexical"] == "deferred"
    assert empty["diagnostics"]["lanes"]["graph"] == "deferred"
    assert hit["diagnostics"]["lanes"]["graph"] == "searched_with_results"
    original_store = fixture.env["ZMEM_STORE"]
    original_profile = fixture.env["ZMEM_EMBED_PROFILE"]
    try:
        fixture.env["ZMEM_STORE"] = str(Path(original_store).with_name("missing-model.sqlite"))
        fixture.env["ZMEM_EMBED_PROFILE"] = "minilm"
        fixture.run("init", parse_json=False)
        unavailable = fixture("alpha deployment", "--hybrid", "--diagnostics")
    finally:
        fixture.env["ZMEM_STORE"] = original_store
        fixture.env["ZMEM_EMBED_PROFILE"] = original_profile
    assert unavailable["diagnostics"]["lanes"]["vector"] == "unavailable"


def test_strength(fixture):
    direct = fixture("alpha deployment", "--no-hybrid", "--diagnostics")
    by_content = {row["content"]: row for row in direct["results"]}
    assert by_content["alpha deployment pipeline runbook"]["support"]["kind"] == "direct"
    weak = fixture("orchid unrelatedquery", "--no-hybrid", "--diagnostics")
    by_content = {row["content"]: row for row in weak["results"]}
    assert by_content["orchid maintenance notes"]["support"]["kind"] == "prior_only"
    linked = fixture("orchid maintenance", "--no-hybrid", "--diagnostics",
                     "--limit", "1", "--link-hops", "1", "--link-budget", "2")
    by_content = {row["content"]: row for row in linked["results"]}
    assert by_content["rollback runbook steps"]["support"]["kind"] == "linked_context"


def test_provenance(fixture):
    result = fixture("alpha deployment", "--no-hybrid", "--diagnostics")
    row = next(row for row in result["results"] if row["content"] == "alpha deployment pipeline runbook")
    provenance = row["provenance"]
    assert "missing_source" in provenance["reasons"]
    assert "evidence_unlinked" in provenance["reasons"]
    assert provenance["source_reference_present"] is False
    assert provenance["source_availability"] == "unavailable"
    assert isinstance(provenance["next_step"], str) and provenance["next_step"]
    assert len(provenance["next_step"]) <= 256
    result = fixture("orchid maintenance", "--no-hybrid", "--diagnostics")
    row = next(row for row in result["results"] if row["content"] == "orchid maintenance notes")
    provenance = row["provenance"]
    assert provenance["source_reference_present"] is True
    assert provenance["source_availability"] == "unknown"
    assert "source_unverified" in provenance["reasons"]
    assert "evidence_unlinked" in provenance["reasons"]
    result = fixture("cobalt archival", "--no-hybrid", "--diagnostics")
    row = next(row for row in result["results"] if row["content"] == "cobalt archival memo")
    provenance = row["provenance"]
    assert provenance["source_reference_present"] is True
    assert provenance["source_availability"] == "unknown"
    assert "source_unverified" in provenance["reasons"]
    result = fixture("violet evidence", "--no-hybrid", "--diagnostics")
    row = next(row for row in result["results"] if row["content"] == "violet evidence collection")
    assert row["evidence_ids_truncated"] is True
    assert "evidence_truncated" in row["provenance"]["reasons"]
    assert "evidence_unlinked" not in row["provenance"]["reasons"]


def test_empty_diagnostic_response_counts_toward_render_budget(fixture):
    args = ("recall", "--query", "absentunicorn", "--namespace", NAMESPACE,
            "--json", "--no-hybrid", "--ids-only", "--max-render-tokens", "1")
    assert fixture.run(*args)["results"] == []
    error = fixture.run(*args, "--diagnostics", exit_code=2)
    assert error["code"] == "minimum_budget"
    assert error["minimum_required_tokens"] > 1


def _pin_file_source(fixture, *, namespace=NAMESPACE):
    store = Path(fixture.env["ZMEM_STORE"])
    source = store.with_name("source.md")
    source.write_bytes(b"fixture source")
    digest = sha256(source.read_bytes()).hexdigest()[:16]
    with closing(sqlite3.connect(store)) as conn, conn:
        conn.execute(
            "UPDATE memory SET source_ref=?, source_hash=?, namespace=? WHERE content=?",
            (f"file:{source}", digest, namespace, "cobalt archival memo"),
        )
    return source


def test_foreign_only_recall_observes_cross_project_lane(fixture):
    foreign = "project:foreign-lanes"
    _pin_file_source(fixture, namespace=foreign)
    common = ("--no-hybrid", "--include-cross-project", "--ops-token", "reset")
    plain = fixture("cobalt archival memo", *common)
    detailed = fixture("cobalt archival memo", *common, "--diagnostics")
    assert [row["id"] for row in plain["results"]] == [row["id"] for row in detailed["results"]]
    row = next(row for row in detailed["results"] if row["content"] == "cobalt archival memo")
    assert detailed["diagnostics"]["lanes"]["lexical"] == "searched_with_results"
    assert row["provenance"]["source_availability"] == "available"

    fixture.env["ZMEM_MCP_RESTRICT_RECALL_DIAGNOSTICS"] = "1"
    restricted = fixture("cobalt archival memo", *common, "--diagnostics")
    assert [row["id"] for row in restricted["results"]] == [row["id"] for row in plain["results"]]
    assert restricted["diagnostics"]["lanes"]["lexical"] == "searched_without_hits"


def test_mcp_parity(fixture):
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    async def exercise():
        environment = {key: None for key in os.environ if key.startswith("ZMEM_")}
        environment.update({key: value for key, value in fixture.env.items()
                            if key.startswith("ZMEM_")})
        environment["ZMEM_HOME"] = str(STORE.parents[3])
        async with product_budget_mcp_fixture(repo_root=STORE.parents[3],
                                              environment=environment,
                                              namespace=NAMESPACE) as client:
            common = {"query": "alpha deployment", "namespace": NAMESPACE,
                      "diagnostics": True}
            normal = (await client.call("recall", common))["payload"]
            bounded = (await client.call("recall", {**common, "ids_only": True,
                                                     "max_total_rows": 2,
                                                     "max_response_bytes": 8192}))["payload"]
            return normal, bounded

    cli = fixture("alpha deployment", "--diagnostics")
    mcp, bounded = asyncio.run(exercise())
    assert mcp["diagnostics"]["lanes"] == cli["diagnostics"]["lanes"]
    cli_row = next(row for row in cli["results"] if row["content"] == "alpha deployment pipeline runbook")
    mcp_row = next(row for row in mcp["results"] if row["content"] == "alpha deployment pipeline runbook")
    assert mcp_row["support"] == cli_row["support"]
    assert mcp_row["provenance"] == cli_row["provenance"]
    assert "diagnostics" in bounded, {
        key: bounded.get(key) for key in ("error", "code", "action", "minimum_required_bytes")
        if key in bounded
    }
    assert bounded["diagnostics"]["lanes"] == mcp["diagnostics"]["lanes"]
    assert len(bounded["results"]) <= 2


def test_scoped_mcp_does_not_report_live_source_status(fixture):
    from product_budget_mcp_fixture import product_budget_mcp_fixture

    source = _pin_file_source(fixture)
    environment = {key: None for key in os.environ if key.startswith("ZMEM_")}
    environment.update({key: value for key, value in fixture.env.items() if key.startswith("ZMEM_")})
    environment["ZMEM_HOME"] = str(STORE.parents[3])
    environment["ZMEM_MCP_RESTRICT_RECALL_DIAGNOSTICS"] = "0"

    def provenance(payload):
        return next(row["provenance"] for row in payload["results"]
                    if row["id"] == "a0000000-0000-4000-8000-000000000005")

    async def exercise():
        common = {"query": "cobalt archival memo", "namespace": NAMESPACE, "diagnostics": True}
        async with product_budget_mcp_fixture(repo_root=STORE.parents[3],
                                              environment=environment,
                                              namespace=NAMESPACE) as client:
            for availability in ("available", "unavailable"):
                local = fixture("cobalt archival memo", "--no-hybrid", "--diagnostics")
                assert provenance(local)["source_availability"] == availability
                for tool, budget in (
                    ("recall", {}),
                    ("recall", {"max_total_rows": 4, "max_response_bytes": 8192}),
                    ("recall_preview", {"max_total_rows": 4, "max_response_bytes": 8192}),
                ):
                    payload = (await client.call(tool, {**common, **budget}))["payload"]
                    actual = provenance(payload)
                    assert actual["source_reference_present"] is True
                    assert actual["source_availability"] == "unknown"
                    assert "source_unverified" in actual["reasons"]
                if availability == "available":
                    source.unlink()

    asyncio.run(exercise())
