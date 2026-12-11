"""Pin the tied FTS counterexample that requires a fresh projection."""

import json
import os
import sys
import tempfile
from pathlib import Path
from uuid import UUID


ROOT = Path(__file__).resolve().parents[2]
SCOPE = "project:projection-order"
FIXED_TIME = "2026-01-02T03:04:05Z"


def row(index):
    return {
        "id": str(UUID(int=index)), "namespace": SCOPE, "content": "stash pop recovery technique",
        "revision": 1, "surfaced_count": 0, "last_surfaced": None,
        "projection": {"type": "fact", "tags": "", "confidence": 0.9, "signal": "test",
                       "valid_from": FIXED_TIME, "ingestion_ts": FIXED_TIME, "taint": "trusted_internal"},
    }


def main():
    with tempfile.TemporaryDirectory(prefix="zmem557-projection-order-") as directory:
        scratch = Path(directory)
        store = scratch / "must-stay-absent.sqlite"
        os.environ.update({
            "ZMEM_HOME": str(ROOT), "ZMEM_DATA": directory, "ZMEM_STORE": str(store),
            "ZMEM_MODELS_DIR": str(scratch / "no-models"), "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_TEST_NOW": FIXED_TIME,
        })
        sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))
        from storelib.passive_projection import PassiveProjection, prepare_projection_schema

        template = prepare_projection_schema()
        previous_rows = [row(index) for index in range(2, 34)]
        inserted_row = row(1)

        def select(project):
            envelope = project.select(
                query="stash pop recovery", namespace=SCOPE, moment="user_prompt",
                session_id="tied-ranking", delivery_snapshot=([], []), prompt_timestamp=FIXED_TIME,
            ).envelope
            return envelope["results"], envelope["candidate_ids"], envelope["candidate_lanes"]

        def stable_lexical_window(project):
            # Isolate the candidate boundary before testing a production tie-break.
            return [row[0] for row in project._conn.execute("""
                SELECT m.id FROM memory_fts AS f JOIN memory AS m ON m.rowid = f.rowid
                WHERE memory_fts MATCH ? ORDER BY rank, m.id LIMIT 15
            """, ("stash pop recovery",))]

        fresh = PassiveProjection(directory, frozenset({SCOPE}), schema_template=template)
        try:
            fresh.stage([inserted_row, *previous_rows])
            sorted_snapshot = select(fresh)
            assert sorted_snapshot == select(fresh)
            sorted_lexical = stable_lexical_window(fresh)
        finally:
            fresh.close()

        delta = PassiveProjection(directory, frozenset({SCOPE}), schema_template=template)
        try:
            delta.stage(previous_rows)
            delta.stage([inserted_row])
            appended_snapshot = select(delta)
            assert appended_snapshot == select(delta)
            appended_lexical = stable_lexical_window(delta)
        finally:
            delta.close()

        telemetry_only = PassiveProjection(directory, frozenset({SCOPE}), schema_template=template)
        try:
            telemetry_only.stage([
                dict(item, surfaced_count=50, last_surfaced=FIXED_TIME) for item in [inserted_row, *previous_rows]
            ])
            counted_snapshot = select(telemetry_only)
        finally:
            telemetry_only.close()

        def ids(snapshot):
            return [item["id"] for item in snapshot[0]]

        assert not store.exists()
        assert sorted_snapshot[0] and appended_snapshot[0], "empty selection would make the check vacuous"
        assert sorted_lexical == appended_lexical and sorted_lexical[0] == inserted_row["id"]
        # An append-only refresh is unsafe with the production selector.
        # A fresh snapshot must remain insensitive to retrieval telemetry.
        assert ids(sorted_snapshot) != ids(appended_snapshot)
        assert sorted_snapshot[1:] != appended_snapshot[1:]
        assert sorted_snapshot == counted_snapshot
        print(json.dumps({
            "tied_rows": len(previous_rows) + 1,
            "append_preserves_selected_order": ids(sorted_snapshot) == ids(appended_snapshot),
            "append_preserves_candidate_order": sorted_snapshot[1] == appended_snapshot[1],
            "append_preserves_candidate_scores": sorted_snapshot[2] == appended_snapshot[2],
            "rank_then_id_preserves_lexical_window": True,
            "telemetry_preserves_selected_order": ids(sorted_snapshot) == ids(counted_snapshot),
            "telemetry_preserves_candidate_scores": sorted_snapshot[2] == counted_snapshot[2],
            "telemetry_preserves_returned_rows": sorted_snapshot[0] == counted_snapshot[0],
        }), flush=True)


if __name__ == "__main__":
    main()
