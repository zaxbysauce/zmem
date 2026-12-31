"""Scope-first keeper and link planning for ordinary fleet adds."""

from __future__ import annotations

import heapq
import math
import struct

from schema_meta import worse_taint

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


def _normalize_row(candidate, previous_order):
    order = candidate["order"]
    if type(order) is not int or order <= previous_order:
        raise ValueError("invalid candidate order")
    p = candidate["projection"]
    return {"id": candidate["id"], "content": candidate["content"], "order": order,
            "embedding": candidate["embedding"],
            "protected": (p.get("source_ref") or "")[:10].lower() == "knowledge:",
            "tags": p.get("tags") or "", "type": p.get("type", "fact"),
            "confidence": p.get("confidence", 0.5), "signal": p.get("signal", "none"),
            "taint": p.get("taint") or "trusted_internal", "trust_score": p.get("trust_score", 1.0),
            "ingestion_ts": p.get("ingestion_ts") or ""}


def _polarity(content):
    from storelib.consolidate import _polarity_signature

    return _polarity_signature(content)


def _neighbor(row, score):
    return {"id": row["id"], "order": row["order"], "score": score, "polarity": _polarity(row["content"])}


def neighbor_tags(tags, type_, row):
    """Return the tags of a linked row and how many new ones did not fit."""
    from storelib import subject, write

    propagated = subject.without_derived_capture_tags(tags).strip()
    if propagated and not subject.incompatible(tags, type_, row["tags"], row["type"]):
        return write.join_tags(row["tags"], propagated)
    return row["tags"], 0


def sqlite_candidates(conn, namespace, *, include_expiry: bool = False,
                      live_at: str | None = None):
    """Read the transaction-local candidate shape on the standalone hub.

    With ``live_at``, a state row whose deadline has passed is marked expired.
    """
    from storelib.write import deadline_passed

    expiry_projection = (
        ", EXISTS (SELECT 1 FROM memory_expiry WHERE memory_id=memory.id) AS expiring"
        if include_expiry else ""
    )
    if live_at is not None:
        expiry_projection += (
            ", (SELECT inject_until FROM memory_expiry WHERE memory_id=memory.id) AS inject_until")
    for row in conn.execute(
        "SELECT rowid AS ordinal, id, content, embedding, source_ref, tags, type, "
        f"confidence, signal, taint, trust_score, ingestion_ts{expiry_projection} FROM memory "
        "WHERE namespace=? AND superseded_at IS NULL ORDER BY rowid", (namespace,),
    ):
        record = dict(row)
        if live_at is not None:
            inject_until = record.pop("inject_until")
            if record["type"] == "state":
                record["expired"] = deadline_passed(inject_until, live_at)
        yield {"order": record.pop("ordinal"), "id": record.pop("id"),
               "content": record.pop("content"), "embedding": record.pop("embedding"),
               "projection": record}


def plan_add(candidates, *, content, tags, type_, confidence, taint, signal, embedding=None,
             durable_keeper_only=False):
    """Plan against a stream of live rows from one authorized namespace."""
    from storelib import write
    from storelib.consolidate import (
        CONSOLIDATE_MAX_ROWS_PER_NAMESPACE, _lexical_similarity, _lexical_tokens,
        dedup_content_polarity_conflict,
    )
    from storelib.links import LINK_THRESHOLD, TRUST_DELTA_SUPPORTS

    normalized = write._normalize_content(content)
    exact_count, previous_order = 0, 0
    keeper = None
    best = []
    linked = []
    lexical = []
    vector = _vector(embedding) if embedding is not None else None
    seed = _lexical_tokens(f"{content}\n{tags}") if vector is None else None
    veto_reported = False

    def admit_candidate(row, score):
        nonlocal veto_reported
        ranked = [(row, score)]
        admitted = write._subject_admit(ranked, tags, type_, content=content, emit=False)
        if not admitted and not veto_reported:
            # Streaming scopes can be large. Emit one privacy-safe veto.
            write._subject_admit(ranked, tags, type_, content=content, emit=True)
            veto_reported = True
        return bool(admitted)

    for candidate in candidates:
        row = _normalize_row(candidate, previous_order)
        previous_order = row["order"]
        if row["protected"]:
            continue
        eligible_keeper = not durable_keeper_only or not candidate["projection"].get("expiring")
        if eligible_keeper and keeper is None and exact_count < write.SUBJECT_MAX_EXACT_CANDIDATES:
            if write._normalize_content(row["content"]) == normalized:
                exact_count += 1
                if admit_candidate(row, 1.0):
                    keeper = row
                    if not dedup_content_polarity_conflict(row["content"], content):
                        # The first admitted exact candidate cannot be displaced.
                        break
        if vector is not None and row["embedding"] is not None:
            try:
                score = _cosine(vector, _vector(row["embedding"]))
            except ValueError:
                # A malformed or stale stored vector is unusable for similarity.
                # Exact matching above still applies to that row.
                continue
            if score >= LINK_THRESHOLD:
                linked.append(_neighbor(row, score))
                linked.sort(key=lambda edge: (-edge["score"], edge["order"]))
                del linked[_VECTOR_LINK_LIMIT:]
            # An expired row that is only similar must not hide a live one (#720).
            if (eligible_keeper and not candidate["projection"].get("expired")
                    and score >= write.DEDUP_SIMILARITY_THRESHOLD and admit_candidate(row, score)):
                best.append((row, score))
                best.sort(key=lambda pair: (-pair[1], pair[0]["order"]))
                del best[2:]
        elif seed:
            key = (row["ingestion_ts"], row["order"])
            if len(lexical) >= CONSOLIDATE_MAX_ROWS_PER_NAMESPACE and key <= lexical[0][:2]:
                continue
            score = _lexical_similarity(seed, _lexical_tokens(f"{row['content']}\n{row['tags']}"))
            entry = (*key, _neighbor(row, score) if score >= LINK_THRESHOLD else None)
            if len(lexical) == CONSOLIDATE_MAX_ROWS_PER_NAMESPACE:
                heapq.heapreplace(lexical, entry)
            else:
                heapq.heappush(lexical, entry)

    exact = keeper is not None
    if exact:
        similarity = 1.0
        tied = False
    elif best:
        keeper, similarity = best[0]
        tied = len(best) > 1 and math.isclose(best[1][1], similarity, rel_tol=0.0, abs_tol=1e-7)
    else:
        similarity = 0.0
        tied = False
    if keeper is not None and not tied and not dedup_content_polarity_conflict(keeper["content"], content):
        return {"keeper_id": keeper["id"], "keeper": keeper, "similarity": similarity, "exact": exact,
                "keeper_changes": write.dedup_metadata_changes(
                    keeper, confidence, signal, tags, trust_delta=TRUST_DELTA_SUPPORTS),
                "keeper_taint": worse_taint(keeper["taint"], taint), "neighbors": [], "warnings": []}

    if vector is None:
        linked = [entry[2] for entry in sorted(lexical, reverse=True) if entry[2] is not None]
    polarity = _polarity(content)
    for edge in linked:
        edge["relation"] = "contradicts" if edge.pop("polarity") != polarity else "related"
    warnings = ([{"type": "semantic_tie", "message": "Multiple semantic matches tied. The incoming memory was stored separately."}]
                if tied else [])
    return {"keeper_id": None, "keeper": None, "similarity": 0.0, "exact": False, "keeper_changes": {},
            "keeper_taint": None, "neighbors": linked, "warnings": warnings}
