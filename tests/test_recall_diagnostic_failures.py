"""Supplemental fault-path checks for issue #619 recall diagnostics."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import _store_guard  # noqa: E402,F401
from storelib.schema import _prepare_store, connect  # noqa: E402
from storelib import recall as recall_mod  # noqa: E402
from storelib import beliefs, schema  # noqa: E402


class _FaultingConnection:
    """Delegate to SQLite while injecting one deterministic retrieval fault."""

    def __init__(self, connection: sqlite3.Connection, fault: str):
        self._connection = connection
        self._fault = fault

    def execute(self, sql: str, parameters=()):
        normalized = " ".join(sql.lower().split())
        if self._fault == "fts" and "from memory_fts" in normalized:
            raise sqlite3.OperationalError("injected FTS failure")
        if self._fault == "term_probe" and "memory_fts match ? and m.id in" in normalized:
            raise sqlite3.OperationalError("injected term probe failure")
        if self._fault == "graph_seed" and "from entity_alias" in normalized:
            raise sqlite3.OperationalError("injected graph seed lookup failure")
        return self._connection.execute(sql, parameters)

    def __getattr__(self, name: str):
        return getattr(self._connection, name)


class RecallDiagnosticFailureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory(prefix="zmem-recall-diagnostics-")
        cls.addClassCleanup(scratch.cleanup)
        root = Path(scratch.name)
        store_path = root / "store.sqlite"
        env = patch.dict(os.environ, {
            **{key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")},
            "ZMEM_STORE": str(store_path),
            "ZMEM_DATA": str(root / "data"),
            "ZMEM_BACKUP_DIR": str(root / "backups"),
            "ZMEM_MODELS_DIR": str(root / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_EMBED_PROFILE": "fake",
            "ZMEM_TEST_NOW": "2026-06-01T00:00:00Z",
        }, clear=True)
        env.start()
        cls.addClassCleanup(env.stop)
        with patch.object(schema, "STORE_PATH", store_path):
            cls.connection = connect()
            cls.addClassCleanup(cls.connection.close)
            _prepare_store(cls.connection)
        cls.connection.execute(
            """INSERT INTO memory
               (id, namespace, type, content, tags, source_ref, source_hash,
                confidence, signal, valid_from, valid_until, update_of, taint,
                superseded_at, ingestion_ts)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("a0000000-0000-4000-8000-000000000001", "project:diag-test",
             "fact", "alpha deployment pipeline runbook", "fixture",
             "session:fixture", "", 0.9, "test", "2026-01-01T00:00:00Z",
             "", "", "trusted_internal", None, "2026-01-01T00:00:00Z"),
        )
        cls.connection.commit()

    def _recall(self, connection, query: str, diagnostics: bool):
        captured = {}
        recall_mod.recall_memory(
            connection, query=query, namespace="project:diag-test",
            limit=5, as_json=True, hybrid=False, no_telemetry=True,
            diagnostics=diagnostics, _capture=captured,
        )
        return captured

    def test_successful_empty_search_differs_from_failed_fts(self):
        no_hits = self._recall(self.connection, "absentunicorn", True)
        broken = self._recall(_FaultingConnection(self.connection, "fts"),
                              "alpha deployment", True)

        self.assertEqual(no_hits["diagnostics"]["lanes"]["lexical"],
                         "searched_without_hits")
        self.assertEqual(broken["diagnostics"]["lanes"]["lexical"], "failed")

    def test_term_probe_failure_is_reported_and_not_prior_only(self):
        broken = self._recall(_FaultingConnection(self.connection, "term_probe"),
                              "alpha deployment", True)
        row = next(row for row in broken["results"]
                   if row["content"] == "alpha deployment pipeline runbook")

        self.assertEqual(row["support"], {
            "kind": "unmeasured", "reason": "lexical_measurement_failed",
        })

    def test_positive_graph_score_reports_linked_support(self):
        diagnostic = recall_mod.RecallDiagnostics(vector_disabled=True)
        rows = [
            {"id": "graph", "_rel_graph": 0.5, "_rel_lex": 0.0},
            {"id": "direct", "_rel_graph": 0.5, "_rel_lex": 0.5},
            {"id": "prior", "_rel_graph": 0.0},
        ]
        diagnostic.envelope(rows)
        self.assertEqual([row["support"]["kind"] for row in rows],
                         ["linked_context", "direct", "prior_only"])

    def test_graph_without_seeds_differs_from_failed_seed_lookup(self):
        no_seed = self._recall(self.connection, "alpha deployment", True)
        broken = self._recall(_FaultingConnection(self.connection, "graph_seed"),
                              "alpha deployment", True)
        self.assertEqual(no_seed["diagnostics"]["lanes"]["graph"], "deferred")
        self.assertEqual(broken["diagnostics"]["lanes"]["graph"], "failed")

    def test_virtual_belief_is_appended_without_measured_support(self):
        head = beliefs._virtual_row(
            {"id": "fixture-head", "namespace": "project:diag-test",
             "content": "alpha deployment belief", "generator_revision": "fixture",
             "head_state": "active", "support_count": 1, "refresh_watermark": ""},
            [{"source_id": "a0000000-0000-4000-8000-000000000001",
              "signal": "test", "taint": "trusted_internal", "confidence": 0.9,
              "trust_score": 0.9}],
            [],
        )
        with patch.object(beliefs, "belief_head_rows", return_value=[head]):
            result = self._recall(self.connection, "alpha deployment", True)
        row = next(row for row in result["results"] if row["id"] == head["id"])
        self.assertEqual(row["support"], {
            "kind": "unmeasured", "reason": "virtual_belief_head",
        })

    def test_diagnostics_do_not_change_order_scores_or_existing_fields(self):
        plain = self._recall(self.connection, "alpha deployment", False)
        detailed = self._recall(self.connection, "alpha deployment", True)

        projection = lambda payload: [
            (row["id"], row.get("_score"), row.get("confidence"),
             row.get("content")) for row in payload["results"]
        ]
        self.assertEqual(projection(plain), projection(detailed))
        for row in detailed["results"]:
            self.assertIn("support", row)
            self.assertIn("provenance", row)

    def test_diagnostics_does_not_request_an_extra_embedding(self):
        calls = []

        def embed(query):
            calls.append(query)
            return bytes(384 * 4)

        provider = SimpleNamespace(is_available=lambda: True, embed_text=embed)
        with patch.object(recall_mod, "_embeddings", provider), \
             patch.object(recall_mod, "_worker_embedding_opt_in", return_value=False), \
             patch.object(schema, "require_embedding_space", return_value=None), \
             patch.object(recall_mod, "_vec_knn_in_namespace", return_value=[]) as knn:
            for enabled in (False, True):
                captured = {}
                recall_mod.recall_memory(
                    self.connection, query="alpha deployment", namespace="project:diag-test",
                    as_json=True, hybrid=True, no_telemetry=True, diagnostics=enabled,
                    _capture=captured,
                )
            self.assertEqual(calls, ["alpha deployment", "alpha deployment"])
            self.assertEqual(knn.call_count, 2)
            self.assertEqual(captured["diagnostics"]["lanes"]["vector"], "searched_without_hits")


if __name__ == "__main__":
    unittest.main()
