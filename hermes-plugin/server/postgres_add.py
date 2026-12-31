"""Persist ordinary scoped adds on the PostgreSQL authority."""
from __future__ import annotations

import json
from collections import deque
from hashlib import sha256
from uuid import UUID, uuid4

from storelib import subject, write
from storelib.scoped_add import neighbor_tags, plan_add

_GRAPH_PAYLOAD_BYTES = 8 * 1024 * 1024
# An add can link to 5,000 rows, and finish_add_v1 refuses a response of more
# than 65,536 bytes. So only the first rows that lose tags get their own warning.
_NAMED_TAG_LOSSES = 8


class CaptureValidationError(ValueError):
    """An ordinary add has invalid expiry arguments."""


def _entity_set(memory_id, content, tags, namespace):
    from storelib.entity import extract_entities

    return {
        "memory_id": memory_id,
        "entities": [
            {"alias_norm": write._normalize_content(name), "kind": kind,
             "name": name, "new_id": str(uuid4())}
            for kind, name in extract_entities(content, tags, namespace)
        ],
    }


def _add_replay(receipt, include_outcome):
    # Keep the default receipt identical to what the database stored.
    if include_outcome and receipt.get("status") == "committed":
        response = receipt.get("response")
        if isinstance(response, dict) and response.get("add_outcome_version") in (1, 2):
            return {**receipt, "response": {**response, "write_outcome": "replayed"}}
    return receipt


def write_add(authority, conn, deadline, principal, namespace, instance, operation, request):
    from storelib.prepared_embedding import VectorPreparationUnavailable, prepare_embedding
    from storelib.schema import now_iso

    content, type_, signal, taint = (request[key] for key in ("content", "type", "signal", "taint"))
    tags, source_ref = request["tags"], request["source_ref"]
    if (source_ref.startswith("card:") or write._has_knowledge_prefix(source_ref)
            or any(tag.strip().startswith(write.ENTITY_CARD_WATERMARK_PREFIX)
                   for tag in tags.split(","))):
        raise ValueError("reserved source reference or tag")

    include_outcome = request.get("include_outcome") is True
    encoded = json.dumps([namespace, request], sort_keys=True, allow_nan=False)
    fingerprint = sha256(encoded.encode()).digest()
    key = (principal, namespace, instance, operation, fingerprint)
    content, source_ref, tags, warnings = write.prepare_add_content(
        content=content, source_ref=source_ref, tags=tags, capture_mode="auto",
    )
    if len(content) > write.MAX_CONTENT_CHARS:
        raise write._capture_refusal(write.REASON_UNREDACTABLE_SECRET)

    # Validate before provider work, matching the standalone add contract.
    now = now_iso()
    try:
        expiry_class, expires = write._resolve_expiry(
            type_, request["expiry_class"], request["inject_until"], now,
        )
    except ValueError as exc:
        raise CaptureValidationError(str(exc)) from exc

    begin_statement = "SELECT zmem_passive.begin_add_v1(%s,%s,%s,%s,%s)"
    existing = authority._fetch_json(conn, deadline, begin_statement, key)
    if existing.get("status") != "ready":
        return _add_replay(existing, include_outcome)
    # Do not hold authority or scope locks while calling a model provider.
    # Admission below reacquires the locks and checks for an intervening replay.
    conn.rollback()

    write._hostless_project_warning(warnings, namespace)
    confidence = write.SIGNAL_CONFIDENCE[signal]
    try:
        prepared = prepare_embedding(None, content)
    except VectorPreparationUnavailable as exc:
        # The standalone write already has a distinct retry lane for transient
        # inference failures. Preserve that refusal instead of losing dedup.
        raise ValueError("embedding preparation unavailable") from exc
    embedding = prepared.vector_for(content)
    space = (sha256(repr(prepared.model_identity).encode()).hexdigest()
             if embedding is not None else None)
    begun = authority._fetch_json(conn, deadline, begin_statement, key)
    if begun.get("status") != "ready":
        return _add_replay(begun, include_outcome)

    notices = deque(maxlen=199)
    need_opposition_rows = write._TRIGGER_MARKER_RE.search(content) is not None

    def fetch_page(after):
        page = authority._fetch_json(conn, deadline,
            "SELECT zmem_passive.add_candidates_v1(%s,%s,%s,%s)", (principal, namespace, instance, after))
        if page.get("status") != "ready" or not isinstance(page.get("rows"), list) or len(page["rows"]) > 16:
            raise ValueError("PostgreSQL add candidate page unavailable")
        return page["rows"]

    def candidates():
        after = 0
        while True:
            rows = fetch_page(after)
            for row in rows:
                order = row["order"]
                if not isinstance(order, int) or order <= after:
                    raise ValueError("invalid PostgreSQL add candidate order")
                after = order
                if row["embedding"] is not None and row["embedding_space"] != space:
                    # A different model space can still supply an exact keeper.
                    row = {**row, "embedding": None}
                if need_opposition_rows:
                    notices.append({"id": row["id"], "content": row["content"]})
                if expires is None:
                    # A durable write can fold only into an explicitly durable
                    # keeper. Older databases omit the marker, so their rows
                    # are ineligible until the migration is applied.
                    row = {**row, "projection": {
                        **row["projection"], "expiring": row.get("expiring") is not False,
                    }}
                yield row
            if len(rows) < 16:
                break

    plan = plan_add(candidates(), content=content, tags=tags, type_=type_, confidence=confidence,
                    taint=taint, signal=signal, embedding=embedding, durable_keeper_only=expires is None)
    warnings.extend(plan["warnings"])
    changes, pairs = [], []
    mid = plan["keeper_id"]
    if mid is not None:
        stored = None
        projection = {**plan["keeper_changes"], "taint": plan["keeper_taint"], "last_retrieved": now}
        row = plan["keeper"]
        left_out = write.join_tags(row["tags"], tags)[1]
        if left_out:
            warnings.append(write.tags_truncated_warning(left_out, mid))
        sets = [_entity_set(mid, row["content"], projection.get("tags", row["tags"]),
                            namespace)]
        expires = embedding = space = None
        outcome = "deduped"
    else:
        mid = str(uuid4())
        stored = content
        projection = {"type": type_, "tags": tags, "source_ref": source_ref,
                      "source_hash": write._source_hash(source_ref), "confidence": confidence,
                      "signal": signal, "valid_from": now, "ingestion_ts": now,
                      "last_retrieved": now, "retrieval_count": 0, "trust_score": 1.0, "taint": taint}
        if expiry_class is not None:
            projection["expiry_class"] = expiry_class
        sets = [_entity_set(mid, content, tags, namespace)]
        graph_bytes = len(json.dumps(sets[0]).encode())
        propagated = subject.without_derived_capture_tags(tags).strip()
        tag_losses = []
        for neighbor in plan["neighbors"]:
            other = neighbor["id"]
            pairs.append({"other_id": other, "relation": neighbor["relation"], "score": neighbor["score"]})
            if propagated:
                page = fetch_page(neighbor["order"] - 1)
                if not page or page[0]["id"] != other:
                    raise ValueError("PostgreSQL add graph participant changed")
                candidate = page[0]
                fields = candidate["projection"]
                base = {"tags": fields.get("tags") or "", "type": fields.get("type", "fact")}
                merged, left_out = neighbor_tags(tags, type_, base)
                if left_out:
                    tag_losses.append((left_out, other))
                if merged != base["tags"]:
                    changed = {"id": other, "tags": merged}
                    entities = _entity_set(other, candidate["content"], merged, namespace)
                    graph_bytes += len(json.dumps(changed).encode()) + len(json.dumps(entities).encode())
                    if graph_bytes > _GRAPH_PAYLOAD_BYTES:
                        raise ValueError("PostgreSQL add graph payload is too large")
                    changes.append(changed)
                    sets.append(entities)
        warnings.extend(write.tags_truncated_warning(*loss)
                        for loss in tag_losses[:_NAMED_TAG_LOSSES])
        unnamed = tag_losses[_NAMED_TAG_LOSSES:]
        if unnamed:
            total = sum(left_out for left_out, _ in unnamed)
            warnings.append({
                **write.tags_truncated_warning(total),
                "message": f"{total} tag(s) of {len(unnamed)} more linked memories were left out"})
        write._conditional_opposition_notice(content, warnings, lambda: reversed(notices))
        write._phrasing_advisory(type_, content, warnings)
        if embedding is None:
            write._append_embedding_unavailable(warnings, prepared)
        outcome = "stored"

    response = {"result": outcome, "id": mid}
    if include_outcome:
        from storelib.add_outcome import describe_add

        spelling = {}
        sent = request.get("inspect_spelling")
        if sent is not None:  # an older storelib still serves plain outcomes
            from storelib.add_outcome import content_digest

            spelling["spelling_differs"] = (
                plan["keeper"] is not None
                and content_digest(plan["keeper"]["content"]) != sent)
        response.update(describe_add(deduped=outcome == "deduped", exact=plan["exact"],
                                     **spelling))
    if warnings:
        response["warnings"] = warnings
    return authority._fetch_json(conn, deadline,
        "SELECT zmem_passive.finish_add_v1(%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,"
        "%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb)",
        (*key, UUID(mid), stored, json.dumps(projection), expires, embedding, space,
         json.dumps(changes), json.dumps(sets), json.dumps(pairs), json.dumps(response)))
