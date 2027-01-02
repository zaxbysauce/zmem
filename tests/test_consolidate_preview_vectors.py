"""Parity and resource limits for the semantic consolidation preview."""

import importlib
import os as _os
import sqlite3
import struct
import sys as _sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _store_guard  # noqa: F401 (issue #244 isolation guard)

_sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
from storelib.schema import _load_vec

scan = importlib.import_module("storelib.consolidate")


class PreviewVectorSnapshotTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "preview.sqlite"
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        try:
            _load_vec(self.conn)
        except (ImportError, sqlite3.OperationalError) as exc:
            self.skipTest(f"sqlite-vec unavailable: {exc}")
        self.conn.execute(
            "CREATE VIRTUAL TABLE memory_vec USING vec0("
            "embedding float[2] distance_metric=cosine, memory_id TEXT)"
        )

    def add_vector(self, name, x, y):
        vector = struct.pack("<2f", x, y)
        self.conn.execute(
            "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)", (vector, name)
        )
        return vector

    def test_snapshot_keeps_global_scores_and_resolves_ties_by_rowid(self):
        seed = self.add_vector("project-seed", 1.0, 0.0)
        self.add_vector("other-project", 0.9, 0.3)
        self.add_vector("project-peer", 0.9, -0.3)
        self.add_vector("far", 0.0, 1.0)
        snapshot = scan._open_preview_vector_snapshot(self.conn)
        self.assertIsNotNone(snapshot)
        with closing(snapshot):
            actual = snapshot.top_k(seed, 3, 0.8)
            expected = self.conn.execute(
                "SELECT memory_id, distance FROM memory_vec "
                "WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (seed, 3),
            ).fetchall()
            self.assertEqual(
                {(row["memory_id"], row["distance"]) for row in actual},
                {tuple(row) for row in expected},
            )
            self.assertEqual(
                [row["memory_id"] for row in snapshot.top_k(seed, 2, 0.8)],
                ["project-seed", "other-project"],
            )

    def test_live_changes_exclude_candidates_without_restarting_ranking(self):
        self.conn.execute(
            "CREATE TABLE memory (id TEXT PRIMARY KEY, namespace TEXT, content TEXT, "
            "tags TEXT, type TEXT, confidence REAL, signal TEXT, retrieval_count INT, "
            "surfaced_count INT, embedding BLOB, embedding_model TEXT, ingestion_ts TEXT, "
            "taint TEXT, source_ref TEXT, superseded_at TEXT, "
            "path_pattern TEXT NOT NULL DEFAULT '')"
        )
        cohort = ("seed", "active", "superseded", "rekeyed", "index-replaced", "body-reembedded")
        embedding = struct.pack("<2f", 1.0, 0.0)
        rotated = struct.pack("<2f", 0.0, 1.0)
        for name in cohort:
            self.add_vector(name, 1.0, 0.0)
            self.conn.execute(
                "INSERT INTO memory(id, namespace, embedding) VALUES (?, ?, ?)",
                (name, "project:a", embedding),
            )
        self.conn.commit()
        snapshot = scan._open_preview_vector_snapshot(self.conn)
        self.assertIsNotNone(snapshot)
        with closing(snapshot):
            self.assertFalse(self.conn.in_transaction)
            with closing(sqlite3.connect(self.path)) as writer:
                _load_vec(writer)
                writer.execute("UPDATE memory SET superseded_at = 'now' WHERE id = 'superseded'")
                writer.execute("UPDATE memory SET namespace = 'project:b' WHERE id = 'rekeyed'")
                writer.execute(
                    "UPDATE memory_vec SET embedding = ? WHERE memory_id = 'index-replaced'",
                    (rotated,),
                )
                writer.execute(
                    "UPDATE memory SET embedding = ? WHERE id = 'body-reembedded'", (rotated,),
                )
                writer.execute(
                    "INSERT INTO memory_vec(embedding, memory_id) VALUES (?, ?)", (embedding, "new"),
                )
                writer.execute(
                    "INSERT INTO memory(id, namespace, embedding) VALUES (?, ?, ?)",
                    ("new", "project:a", embedding),
                )
                writer.commit()

            seed = self.conn.execute("SELECT * FROM memory WHERE id = 'seed'").fetchone()
            neighbors, truncated = scan._gather_neighbors(
                self.conn, seed, [seed], use_lexical=False, lexical_tokens={},
                effective_threshold=0.8, absorbed=set(), preview_vectors=snapshot,
            )
            self.assertEqual([row["id"] for row, _ in neighbors], ["active"])
            self.assertFalse(truncated)

    def test_invalid_seed_vector_is_skipped_in_both_paths(self):
        self.add_vector("neighbor", 1.0, 0.0)
        snapshot = scan._open_preview_vector_snapshot(self.conn)
        self.assertIsNotNone(snapshot)
        seed = {"id": "seed", "namespace": "project:a", "embedding": struct.pack("<f", 1.0)}
        with closing(snapshot):
            for vectors in (None, snapshot):
                with self.subTest(cached=vectors is not None):
                    neighbors, truncated = scan._gather_neighbors(
                        self.conn, seed, [seed], use_lexical=False, lexical_tokens={},
                        effective_threshold=0.8, absorbed=set(), preview_vectors=vectors,
                    )
                    self.assertEqual((neighbors, truncated), ([], False))

    def test_snapshot_declines_expired_deadline(self):
        self.add_vector("late", 1.0, 0.0)
        with mock.patch.object(scan, "_PREVIEW_BUILD_SECONDS", 0):
            self.assertIsNone(scan._open_preview_vector_snapshot(self.conn))

    def test_snapshot_declines_over_budget(self):
        self.add_vector("over-budget", 1.0, 0.0)
        with mock.patch.object(scan, "_PREVIEW_VECTOR_BYTES", 1):
            self.assertIsNone(scan._open_preview_vector_snapshot(self.conn))


if __name__ == "__main__":
    unittest.main()
