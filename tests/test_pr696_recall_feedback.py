"""Focused regressions for recall projection and reuse feedback."""

import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import _store_guard  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
from storelib import recall, recall_reuse


class RecallFeedbackTests(unittest.TestCase):
    def test_hydration_is_opt_in_and_propagates_database_failure(self):
        class BrokenConnection:
            def execute(self, *_args):
                raise sqlite3.OperationalError("generic read failure")

        rows = [(1.0, {"id": "a", "content": None})]
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZMEM_RECALL_NARROW", None)
            recall._hydrate_scored_content(BrokenConnection(), rows)
            self.assertIsNone(rows[0][1]["content"])
            os.environ["ZMEM_RECALL_NARROW"] = "1"
            with self.assertRaises(sqlite3.OperationalError):
                recall._hydrate_scored_content(BrokenConnection(), rows)
            self.assertIsNone(rows[0][1]["content"])
            rows[0][1]["content"] = "already materialized"
            recall._hydrate_scored_content(BrokenConnection(), rows)
            self.assertEqual(rows[0][1]["content"], "already materialized")

    def test_missing_hydration_row_fails_closed(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE memory (id TEXT, content TEXT)")
        with patch.dict(os.environ, {"ZMEM_RECALL_NARROW": "1"}):
            with self.assertRaisesRegex(RuntimeError, "disappeared"):
                recall._hydrate_content(conn, ["missing"])

    def test_lexical_cache_key_does_not_probe_embedding_profile(self):
        with patch.object(recall_reuse, "_store_path", return_value="store"), \
             patch.object(recall_reuse._store_generation, "read_mutation_generation", return_value="1"), \
             patch.object(recall_reuse._store_generation, "read_store_incarnation", return_value="1"), \
             patch.object(recall, "_embeddings_profile_identity", return_value="profile") as profile:
            lexical = recall_reuse.key_components(None, {"query": "example", "hybrid": False})
            self.assertIsNotNone(lexical)
            profile.assert_not_called()
            hybrid = recall_reuse.key_components(None, {"query": "example", "hybrid": True})
            self.assertIsNotNone(hybrid)
            profile.assert_called_once_with()
            self.assertNotEqual(lexical["embed"], hybrid["embed"])
            profile.return_value = "replacement-profile"
            changed = recall_reuse.key_components(None, {"query": "example", "hybrid": True})
            self.assertIsNotNone(changed)
            self.assertNotEqual(hybrid["embed"], changed["embed"])


if __name__ == "__main__":
    unittest.main()
