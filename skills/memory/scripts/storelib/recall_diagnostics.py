"""Advisory diagnostics derived from the retrieval work already performed."""

from __future__ import annotations


_LANES = ("lexical", "vector", "graph")
_PRECEDENCE = (
    "failed",
    "unavailable",
    "searched_with_results",
    "searched_without_hits",
    "deferred",
    "disabled",
)


class RecallDiagnostics:
    def __init__(self, *, vector_disabled: bool, disclose_source_status: bool = True) -> None:
        self.vector_disabled = vector_disabled
        self.disclose_source_status = disclose_source_status
        self.states: dict[str, set[str]] = {lane: set() for lane in _LANES}
        self.lexical_measurement_failed: set[str] = set()
        self.source_checks: dict[str, str] = {}
        self.expansion: dict | None = None  # issue #635, only when opted in

    def observe(self, lane: str, state: str) -> None:
        self.states[lane].add(state)

    def searched(self, lane: str, has_results: bool) -> None:
        self.observe(lane, "searched_with_results" if has_results else "searched_without_hits")

    def envelope(self, rows: list[dict]) -> dict:
        for row in rows:
            if row.get("withheld_for_secret"):
                continue
            row["support"] = self._support(row)
            row["provenance"] = self._provenance(row)
        envelope = {
            "lanes": {
                lane: next((state for state in _PRECEDENCE if state in seen), "deferred")
                for lane, seen in self.states.items()
            },
        }
        if self.expansion is not None:
            from storelib.query_expansion import settle
            # A caller that shows pages settles the report itself, page by page.
            envelope["expansion"] = (self.expansion if "page_rows" in self.expansion
                                     else settle(self.expansion, rows))
        return envelope

    def _support(self, row: dict) -> dict:
        if (row.get("_graph_arrival_only") or row.get("link_of")
                or row.get("unfold_of")):
            return {"kind": "linked_context"}
        ranks = (self.expansion or {}).get("original_ranks", {})
        if row["id"] in ranks and ranks[row["id"]] is None:
            return {"kind": "reviewed_term"}
        if (row.get("_temporal_arrival_only")
                or any((row.get(key) or 0) > 0 for key in ("_rel_lex", "_rel_cos", "_rel_ent"))):
            return {"kind": "direct"}
        if (row.get("_rel_graph") or 0) > 0:
            return {"kind": "linked_context"}
        if row["id"] in self.lexical_measurement_failed:
            return {"kind": "unmeasured", "reason": "lexical_measurement_failed"}
        if row.get("type") == "belief_head":
            return {"kind": "unmeasured", "reason": "virtual_belief_head"}
        return {"kind": "prior_only"}

    def _provenance(self, row: dict) -> dict:
        source = row.get("source_ref")
        check = self.source_checks.get(row["id"], "unchecked")
        reasons = []
        if not source:
            reasons.append("missing_source")
        elif check == "unavailable":
            reasons.append("source_unavailable")
        elif check == "changed":
            reasons.append("source_changed")
        elif check != "matched":
            reasons.append("source_unverified")
        if row.get("evidence_ids_truncated"):
            reasons.append("evidence_truncated")
        elif not row.get("evidence_ids"):
            reasons.append("evidence_unlinked")
        if row.get("evidence_ids") or row.get("evidence_ids_truncated"):
            next_step = "Inspect linked evidence with evidence_for or evidence for."
        elif source and check not in ("unavailable", "changed"):
            next_step = "Verify the recorded source before relying on this row."
        else:
            next_step = "Check an independent source before relying on this row."
        if not source or check == "unavailable":
            availability = "unavailable"
        elif check in ("matched", "changed"):
            availability = "available"
        else:
            availability = "unknown"
        return {
            "source_reference_present": bool(source),
            "source_availability": availability,
            "source_integrity": check,
            "reasons": reasons,
            "next_step": next_step,
        }
