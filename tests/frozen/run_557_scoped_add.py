"""Deterministic scope-first fleet add decisions on equal and unique vectors."""
from __future__ import annotations

from pathlib import Path
import sqlite3
import struct
import sys
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "memory" / "scripts"))
from storelib.scoped_add import plan_add, sqlite_candidates


def vector(x, y):
    return struct.pack("<2f", x, y)


def row(memory_id, content, order, embedding):
    return {"id": memory_id, "content": content, "order": order, "embedding": embedding,
            "projection": {"tags": "", "type": "fact", "taint": "trusted_internal"}}


def plan(rows, content="Incoming observation."):
    return plan_add(rows, content=content, tags="test", type_="fact",
                    taint="trusted_internal", confidence=0.75, signal="test", embedding=vector(1, 0))


def main():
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
    large = (row(str(index), f"Existing stored record {index}.", index, None)
             for index in range(1, 4201))
    assert plan(large)["keeper_id"] is None
    print("PASS_SCOPED_ADD_UNIQUE_EXACT_TIE_ISOLATION_AND_STREAMING", flush=True)


if __name__ == "__main__":
    main()
