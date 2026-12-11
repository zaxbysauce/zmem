"""Run the PostgreSQL staging selector against the canonical prefetch golden."""
from __future__ import annotations

import base64
import json
import os
import runpy
import sqlite3
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "prefetch"
AUTHORITY_FIELDS = ("id", "namespace", "content", "surfaced_count", "last_surfaced")


def main():
    fixture = runpy.run_path(str(FIXTURE / "generate.py"))
    with tempfile.TemporaryDirectory(prefix="zmem557-staging-") as root:
        scratch = Path(root)
        store = scratch / "source.sqlite"
        env = fixture["isolation_env"](str(store))
        fixture["build_parity_store"](str(store), env)
        sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))
        os.environ.clear()
        os.environ.update(env)
        from storelib.passive_projection import PassiveProjection

        source = sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)
        source.row_factory = sqlite3.Row
        try:
            rows = []
            for sqlite_row in source.execute("SELECT * FROM memory ORDER BY id"):
                metadata = dict(sqlite_row)
                authority = {name: metadata.pop(name) for name in AUTHORITY_FIELDS}
                if metadata.get("embedding"):
                    metadata["embedding"] = base64.b64encode(metadata["embedding"]).decode("ascii")
                rows.append(dict(authority, projection=metadata, revision=1))
        finally:
            source.close()

        private = scratch / "selector"
        private.mkdir()
        namespace = fixture["NAMESPACE"]
        projection = PassiveProjection(str(private), frozenset({namespace, "user:global"}))
        try:
            projection.stage(rows)
            result = projection.select(
                query=fixture["QUERY"], namespace=namespace, session_id=fixture["SESSION_ID"],
                moment="user_prompt", delivery_snapshot=([], []),
            )
        finally:
            projection.close()

        golden = json.loads((FIXTURE / "expected-envelope.json").read_text(encoding="utf-8"))
        different_keys = sorted(
            key for key in golden.keys() | result.envelope.keys()
            if golden.get(key) != result.envelope.get(key)
        )
        assert not different_keys, different_keys
        ids = [row["id"] for row in golden["results"]]
        assert ids and [row["id"] for row in result.selected] == ids
        delivery = [{key: row[key] for key in ("id", "revision", "bump")} for row in result.delivery]
        assert delivery == [{"id": row_id, "revision": 1, "bump": True} for row_id in ids]
        assert all(row["text"] and row["moment"] == "user_prompt" for row in result.delivery)
        assert not list(private.iterdir()), "an external projection wrote local sidecar state"
        print("PASS_POSTGRES_SELECTOR_STAGING_PARITY")


if __name__ == "__main__":
    main()
