"""Scope-first keeper and link planning for ordinary fleet adds."""

from __future__ import annotations

import math
import struct

from schema_meta import worse_taint

MAX_CANDIDATES = 4096
MAX_CANDIDATE_BYTES = 32 * 1024 * 1024
_VECTOR_LINK_LIMIT = 4  # The new memory occupies one slot of the five-row window.


def _vector(data):
    if isinstance(data, str):
        data = bytes.fromhex(data)
    if not isinstance(data, bytes) or not data or len(data) % 4:
        raise ValueError("invalid float32 embedding")
    values = struct.unpack(f"<{len(data) // 4}f", data)
    if not all(math.isfinite(value) for value in values) or not any(values):
        raise ValueError("invalid embedding direction")
    return values


def _cosine(a, b):
    if len(a) != len(b):
        raise ValueError("embedding dimensions differ")
    norm = math.sqrt(math.fsum(x * x for x in a) * math.fsum(y * y for y in b))
    return max(-1.0, min(1.0, math.fsum(x * y for x, y in zip(a, b)) / norm))


def candidate_bytes(candidate):
    embedding = candidate["embedding"]
    return len(candidate["content"].encode()) + (
        len(embedding) // 2 if isinstance(embedding, str) else len(embedding or b"")
    ) + sum(len(value.encode()) for value in candidate["projection"].values() if isinstance(value, str))


def _rows(candidates):
    rows, ids = [], set()
    previous, total = 0, 0
    for candidate in candidates:
        order = candidate["order"]
        memory_id = candidate["id"]
        if type(order) is not int or order <= previous or memory_id in ids:
            raise ValueError("invalid candidate order")
        previous = order
        ids.add(memory_id)
        p = candidate["projection"]
        content, embedding = candidate["content"], candidate["embedding"]
        total += candidate_bytes(candidate)
        if len(ids) > MAX_CANDIDATES or total > MAX_CANDIDATE_BYTES:
            raise ValueError("scoped write candidate limit exceeded")
        if (p.get("source_ref") or "")[:10].lower() == "knowledge:":
            continue
        rows.append({"id": memory_id, "content": content, "order": order, "embedding": embedding,
                     "tags": p.get("tags") or "", "type": p.get("type", "fact"),
                     "confidence": p.get("confidence", 0.5), "signal": p.get("signal", "none"),
                     "taint": p.get("taint") or "trusted_internal", "trust_score": p.get("trust_score", 1.0),
                     "ingestion_ts": p.get("ingestion_ts") or ""})
    return rows


def sqlite_candidates(conn, namespace):
    """Read the same transaction-local candidate shape on the standalone hub."""
    for row in conn.execute(
        "SELECT rowid AS ordinal, id, content, embedding, source_ref, tags, type, "
        "confidence, signal, taint, trust_score, ingestion_ts FROM memory "
        "WHERE namespace=? AND superseded_at IS NULL ORDER BY rowid", (namespace,),
    ):
        record = dict(row)
        yield {"order": record.pop("ordinal"), "id": record.pop("id"),
               "content": record.pop("content"), "embedding": record.pop("embedding"),
               "projection": record}


def plan_add(candidates, *, content, tags, type_, confidence, taint, signal, embedding=None):
    """Compute effects from eligible rows in one authorized namespace.

    Normalized duplicates retain the earliest subject-compatible live keeper.
    Semantic ties retain the incoming content. No UUID or backend vector-index
    order decides which existing memory absorbs an ambiguous observation.
    """
    from storelib import subject, write
    from storelib.consolidate import (
        CONSOLIDATE_MAX_ROWS_PER_NAMESPACE, _lexical_similarity, _lexical_tokens,
        dedup_content_polarity_conflict,
    )
    from storelib.links import LINK_THRESHOLD, TRUST_DELTA_SUPPORTS

    rows = _rows(candidates)
    normalized = write._normalize_content(content)
    exact_rows = [(row, 1.0) for row in rows if write._normalize_content(row["content"]) == normalized]
    exact_matches = write._subject_admit(
        exact_rows[:write.SUBJECT_MAX_EXACT_CANDIDATES], tags, type_, content=content, emit=False,
    )
    scored = []
    if embedding is not None and not exact_matches:
        query = _vector(embedding)
        scored = [(row, _cosine(query, _vector(row["embedding"])))
                  for row in rows if row["embedding"] is not None]
        scored.sort(key=lambda pair: (-pair[1], pair[0]["order"]))

    tied = False
    keeper, similarity = None, 0.0
    if exact_matches:
        keeper, similarity = exact_matches[0]
    elif scored:
        semantic = write._subject_admit(
            [(row, score) for row, score in scored if score >= write.DEDUP_SIMILARITY_THRESHOLD],
            tags, type_, content=content, emit=False,
        )
        if semantic:
            keeper, similarity = semantic[0]
            tied = len(semantic) > 1 and math.isclose(semantic[1][1], similarity, rel_tol=0.0, abs_tol=1e-7)
    if keeper is not None and not tied and not dedup_content_polarity_conflict(keeper["content"], content):
        return {"keeper_id": keeper["id"], "similarity": similarity, "exact": bool(exact_matches),
                "keeper_changes": write.dedup_metadata_changes(
                    keeper, confidence, signal, tags, trust_delta=TRUST_DELTA_SUPPORTS),
                "keeper_taint": worse_taint(keeper["taint"], taint), "neighbors": [], "warnings": []}

    if embedding is None:
        seed = _lexical_tokens(f"{content}\n{tags}")
        ordered = sorted(rows, key=lambda row: (row["ingestion_ts"], row["order"]), reverse=True)
        candidates = [(row, _lexical_similarity(seed, _lexical_tokens(
            f"{row['content']}\n{row['tags']}"))) for row in ordered[:CONSOLIDATE_MAX_ROWS_PER_NAMESPACE]] if seed else []
    else:
        if exact_matches:  # An exact keeper may have been vetoed by polarity.
            query = _vector(embedding)
            scored = [(row, _cosine(query, _vector(row["embedding"])))
                      for row in rows if row["embedding"] is not None]
            scored.sort(key=lambda pair: (-pair[1], pair[0]["order"]))
        candidates = scored[:_VECTOR_LINK_LIMIT]

    propagated = subject.without_derived_capture_tags(tags).strip()
    neighbors = []
    for row, similarity in candidates:
        if similarity < LINK_THRESHOLD:
            continue
        incompatible = subject.incompatible(tags, type_, row["tags"], row["type"])
        merged = write._merge_tag_strings(row["tags"], propagated) if propagated and not incompatible else row["tags"]
        neighbors.append({"id": row["id"], "row": row, "score": similarity,
                          "relation": "contradicts" if dedup_content_polarity_conflict(row["content"], content) else "related",
                          "tags": merged, "relink": merged != row["tags"]})
    warnings = ([{"type": "semantic_tie", "message": "Multiple semantic matches tied. The incoming memory was stored separately."}]
                if tied else [])
    return {"keeper_id": None, "similarity": 0.0, "exact": False, "keeper_changes": {},
            "keeper_taint": None, "neighbors": neighbors, "warnings": warnings}
