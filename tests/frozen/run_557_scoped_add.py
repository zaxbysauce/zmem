"""Deterministic scope-first fleet add decisions on equal and unique vectors."""
from __future__ import annotations

from pathlib import Path
import os
import sqlite3
import struct
import sys
from contextlib import closing
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "memory" / "scripts"))

def vector(x, y):
    return struct.pack("<2f", x, y)


def row(memory_id, content, order, embedding):
    return {"id": memory_id, "content": content, "order": order, "embedding": embedding,
            "projection": {"tags": "", "type": "fact", "taint": "trusted_internal"}}


def plan(rows, content="Incoming observation.", *, embedding=struct.pack("<2f", 1, 0)):
    from storelib.scoped_add import plan_add

    return plan_add(rows, content=content, tags="test", type_="fact",
                    taint="trusted_internal", confidence=0.75, signal="test", embedding=embedding)


def main():
    with patch.dict(os.environ, {"ZMEM_DEDUP_THRESHOLD": "0.85",
                                 "ZMEM_INJECT_FLOOR_RECENT": "0.5",
                                 "ZMEM_LINK_THRESHOLD": "0.75"}):
        _check_contract()


def _check_contract():
    from storelib.passive_projection import PassiveProjection
    from storelib.scoped_add import sqlite_candidates

    left = row("left", "Previously stored left observation.", 1, vector(1, 0))
    right = row("right", "Previously stored right observation.", 2, vector(1, 0))
    for forward in (True, False):
        ordered = [left, right] if forward else [dict(right, order=1), dict(left, order=2)]
        decision = plan(ordered)
        assert decision["keeper_id"] is None, decision
        assert decision["warnings"][0]["type"] == "semantic_tie", decision
        assert {neighbor["id"] for neighbor in decision["neighbors"]} == {"left", "right"}
    exact = row("exact", "incoming   observation.", 3, vector(0, 1))
    accepted = plan([left, right, exact])
    assert accepted["keeper_id"] == "exact" and accepted["exact"], accepted
    best = plan([left, dict(right, embedding=vector(0, 1))])
    assert best["keeper_id"] == "left" and not best["exact"], best
    with patch("storelib.write._subject_admit", return_value=[]) as veto:
        assert plan([left, right])["keeper_id"] is None
    assert [call.kwargs["emit"] for call in veto.call_args_list] == [False, True, False]
    for invalid in (b"short", vector(0, 0), vector(float("nan"), 0), struct.pack("<f", 1)):
        broken = dict(left, embedding=invalid)
        assert plan([broken])["keeper_id"] is None
        assert plan([broken], broken["content"])["keeper_id"] == "left"
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE memory(id, namespace, content, embedding, source_ref, tags, type, "
                     "confidence, signal, taint, trust_score, ingestion_ts, superseded_at)")
        for mid, ns, body, emb, ref in (
            ("outside", "project:other", "Outside candidate.", vector(1, 0), ""),
            ("pointer", "project:allowed", "Protected pointer.", vector(1, 0), "knowledge:untouchable"),
            ("inside", "project:allowed", "Inside candidate.", vector(0.96, 0.28), ""),
        ):
            conn.execute("INSERT INTO memory VALUES (?, ?, ?, ?, ?, '', 'fact', 0.5, "
                         "'none', 'trusted_internal', 1.0, '2026-01-01', NULL)", (mid, ns, body, emb, ref))
        eligible = plan(sqlite_candidates(conn, "project:allowed"))
        assert eligible["keeper_id"] == "inside", eligible
    large = (row(str(index), f"Existing stored record {index}.", index, None)
             for index in range(1, 4201))
    assert plan(large, "Existing stored record 4200.")["keeper_id"] == "4200"
    shared = "existing local fleet storage registry detailed diagnostic records"
    large = (row(str(index), f"{shared} {index}.", index, None)
             for index in range(1, 5003))
    lexical = plan(large, f"{shared} test.", embedding=None)
    assert lexical["keeper_id"] is None
    neighbors = {edge["id"] for edge in lexical["neighbors"]}
    assert neighbors == {str(i) for i in range(3, 5003)}, len(neighbors)
    print("PASS_SCOPED_ADD_UNIQUE_EXACT_TIE_ISOLATION_AND_STREAMING", flush=True)

    metadata = {"type": "fact", "tags": "", "confidence": 0.9, "signal": "test",
                "valid_from": "2026-01-01T00:00:00Z", "ingestion_ts": "2026-01-01T00:00:00Z",
                "taint": "trusted_internal"}
    namespace = "project:recent-order"
    older = "00000000-0000-0000-0000-000000000099"
    newer = "00000000-0000-0000-0000-000000000001"
    with TemporaryDirectory(prefix="zmem557-ordinary-recent-") as scratch:
        with closing(PassiveProjection(scratch, frozenset({namespace}))) as projection:
            projection.stage([
                {"id": memory_id, "add_order": ordinal, "namespace": namespace, "content": content,
                 "revision": 1, "surfaced_count": 0, "last_surfaced": None, "projection": metadata}
                for memory_id, ordinal, content in (
                    (newer, 2, "Newly ingested record"), (older, 1, "Previously ingested record"))
            ])
            recent, selected = projection.select_recent(namespace=namespace, limit=2, include_global=False)
            assert [row["id"] for row in recent["results"]] == [newer, older], recent
            assert [row["id"] for row in selected] == [newer, older], selected
    print("PASS_ORDINARY_RECENT_USES_AUTHORITY_INGESTION_ORDER", flush=True)


if __name__ == "__main__":
    main()
