"""Opt-in add outcome fields shared by the CLI and MCP writer adapters."""
import hashlib


def content_digest(text):
    """Identify the exact text that a caller sent, without carrying the text."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def describe_add(*, deduped, exact=None, replayed=False, spelling_differs=None):
    """``spelling_differs`` is None unless the caller asked for inspection.

    A request gets version 2. True means that the text sent is known to differ
    from the text of the keeper; False also covers "not compared".
    """
    if not deduped:
        relation, disposition, actions = None, "stored", []
    elif exact is None:
        relation, disposition, actions = None, "unavailable", []
    elif exact:
        relation, disposition, actions = "normalized_equal", "already_present", []
    else:
        relation, disposition, actions = "non_exact", "not_stored", ["inspect_keeper"]
    if spelling_differs and relation == "normalized_equal":
        actions = ["inspect_keeper"]
    return {
        "add_outcome_version": 1 if spelling_differs is None else 2,
        "write_outcome": "replayed" if replayed else ("folded" if deduped else "stored"),
        "fold_relation": relation,
        "incoming_content": disposition,
        "next_actions": actions,
    }


def confirmed_add(payload):
    return (isinstance(payload, dict)
            and isinstance(payload.get("id"), str)
            and bool(payload["id"].strip())
            and payload.get("ok") is not False
            and not payload.get("error")
            and payload.get("result") in ("stored", "deduped"))


def with_add_outcome(response, payload):
    """Relay versioned details only when the payload confirms the write."""
    if not confirmed_add(payload):
        return {"error": "add_outcome_unconfirmed", "outcome": "unknown"}
    outcome = payload.get("write_outcome")
    relation = payload.get("fold_relation")
    folded = payload["result"] == "deduped"
    spelling = None
    if payload.get("add_outcome_version") == 2:
        spelling = payload.get("next_actions") == ["inspect_keeper"]
    valid_relation = relation is None or relation in ("normalized_equal", "non_exact")
    expected = describe_add(
        deduped=folded, exact=None if relation is None else relation == "normalized_equal",
        replayed=outcome == "replayed", spelling_differs=spelling,
    )
    if (type(payload.get("add_outcome_version")) is int and valid_relation
            and all(key in payload and payload[key] == value for key, value in expected.items())):
        return {**response, **expected}
    return {**response, "add_outcome_status": "unavailable"}
