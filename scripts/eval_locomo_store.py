"""Run one LoCoMo lexical retrieval arm in a private, throwaway zmem store."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path


_STORE_SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
_FIXTURE_TIME = "2026-01-01T00:00:00Z"


def _turn_content(turn: dict) -> str:
    parts = [f"{turn['speaker']}: {turn['text']}"]
    if turn.get("session_date_time"):
        parts.insert(0, f"Session date: {turn['session_date_time']}")
    if turn.get("image_caption"):
        parts.append(f"Image caption: {turn['image_caption']}")
    return "\n".join(parts).strip()


def retrieve(history: list[dict], queries: list[dict], top_k: int) -> list[dict]:
    """Index dialogue turns and return ranked stable IDs for scoped questions.

    The evaluator calls this once in a fresh process. zmem freezes the store
    path and other configuration at import time, so reject a preloaded store.
    """
    if any(name in sys.modules for name in ("storelib", "embeddings")):
        raise RuntimeError("LoCoMo retrieval requires a fresh zmem process")
    if type(top_k) is not int or not 1 <= top_k <= 50:
        raise ValueError("top_k must be an integer between 1 and 50")

    with tempfile.TemporaryDirectory(prefix="zmem-locomo-store-") as directory:
        scratch = Path(directory)
        store = scratch / "store.sqlite"
        original_env = {key: value for key, value in os.environ.items() if key.startswith("ZMEM_")}
        for key in original_env:
            del os.environ[key]
        os.environ.update(
            ZMEM_STORE=str(store),
            ZMEM_DATA=str(scratch),
            ZMEM_MODEL_AUTODOWNLOAD="0",
            ZMEM_MODELS_DIR=str(scratch / "no-models"),
            # The library treats an unregistered profile as unavailable,
            # before probing native model dependencies.
            ZMEM_EMBED_PROFILE="locomo-lexical-only",
            ZMEM_TRANSPORT_MODE="local",
        )
        sys.path.insert(0, str(_STORE_SCRIPTS))
        try:
            # Imports below must see the effective scratch configuration.
            from storelib import recall, schema, sync

            if schema.STORE_PATH.resolve() != store.resolve():
                raise RuntimeError("LoCoMo store configuration escaped the scratch directory")
            # Normal writes print a line per turn. The report owns stdout.
            with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink):
                with closing(schema.connect()) as conn:
                    schema.init_db(conn)
                    schema.migrate(conn)
                    expected: dict[str, tuple[str, str]] = {}
                    source = scratch / "turns.jsonl"
                    with source.open("w", encoding="utf-8", newline="\n") as fh:
                        for turn in history:
                            turn_id = turn["id"]
                            namespace = turn["namespace"]
                            content = _turn_content(turn)
                            if turn_id in expected:
                                raise ValueError(f"duplicate LoCoMo turn ID: {turn_id}")
                            expected[turn_id] = (namespace, content)
                            record = {
                                "id": turn_id, "namespace": namespace, "type": "fact",
                                "content": content, "confidence": 0.9, "signal": "test",
                                "valid_from": _FIXTURE_TIME, "ingestion_ts": _FIXTURE_TIME,
                            }
                            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                    # Strict import preserves source IDs and avoids add-time link generation.
                    rc = sync.cmd_ingest_jsonl_strict(
                        conn, in_path=str(source), source_ref=None, capture_mode="manual",
                    )
                    if rc:
                        raise RuntimeError(f"LoCoMo strict import failed with exit {rc}")
                    stored = {row["id"]: (row["namespace"], row["content"]) for row in conn.execute(
                        "SELECT id, namespace, content FROM memory WHERE superseded_at IS NULL"
                    )}
                    if stored != expected:
                        raise RuntimeError("LoCoMo strict import did not preserve all turn IDs and content")

                    observations = []
                    for query in queries:
                        namespace = query["namespace"]
                        envelope_output = StringIO()
                        with redirect_stdout(envelope_output):
                            rows = recall.recall_memory(
                                conn, query=query["question"], namespace=namespace, limit=top_k,
                                hybrid=False, no_mmr=True, link_hops=0, include_global=False,
                                no_bump=True, no_telemetry=True, no_unfold=True, as_json=True,
                            )
                        envelope = json.loads(envelope_output.getvalue())
                        retrieved = []
                        for row in rows:
                            mapped = stored.get(row["id"])
                            if mapped is None or mapped[0] != namespace or row["namespace"] != namespace:
                                raise RuntimeError(f"LoCoMo retrieval escaped sample scope for {query['id']}")
                            retrieved.append(row["id"])
                        observations.append({
                            "id": query["id"], "retrieved_ids": retrieved,
                            "injection_filtered": envelope["omitted"],
                        })
                    return observations
        finally:
            sys.path.remove(str(_STORE_SCRIPTS))
            for key in tuple(os.environ):
                if key.startswith("ZMEM_"):
                    del os.environ[key]
            os.environ.update(original_env)
