"""Regression checks for staged write embeddings (issue #476, AC2).

Runs without a model or network. Store state is pinned to a temporary directory
before importing storelib, and tests/_store_guard remains active.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
if __name__ == "__main__":
    _direct_store = tempfile.TemporaryDirectory(prefix="zmem-476-direct-")
    os.environ["ZMEM_STORE"] = str(Path(_direct_store.name) / "store.sqlite")

sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)

from storelib import episodes, schema, sync, write  # noqa: E402
from storelib.prepared_embedding import (  # noqa: E402
    PreparedEmbedding,
    StalePreparedEmbedding,
    VectorPreparationUnavailable,
)
import embed_profiles  # noqa: E402
from schema_meta import normalize_content  # noqa: E402


class PreparedEmbeddingContractTest(unittest.TestCase):
    def setUp(self):
        self._test_tmp = tempfile.TemporaryDirectory(
            prefix="zmem-prepared-embedding-case-",
        )
        self.addCleanup(self._test_tmp.cleanup)
        store = Path(self._test_tmp.name) / "store.sqlite"
        model_env = patch.dict(os.environ, {
            "ZMEM_STORE": str(store),
            "ZMEM_DATA": self._test_tmp.name,
            "ZMEM_EMBED_PROFILE": "fake",
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_WRITE_EMBEDDING_WORKER": "0",
        })
        model_env.start()
        self.addCleanup(model_env.stop)
        self.conn = schema.connect_path(store)
        self.addCleanup(self.conn.close)
        schema.init_db(self.conn)
        schema.migrate(self.conn)
        self.conn.commit()

    def _stage(self, conn, content, **_options):
        self.assertFalse(conn.in_transaction, "embedding ran under a SQL transaction")
        profile = embed_profiles.resolve_active_profile()
        return PreparedEmbedding(
            content=content,
            normalized_content=normalize_content(content),
            profile=profile,
            vector=embed_profiles.fake_embed(content),
        )

    def _seed_state(self):
        with patch.object(write, "prepare_embedding", side_effect=self._stage):
            result = write.add_memory(
                self.conn,
                namespace="project:prepared-476",
                type_="state",
                content="The current endpoint is api.example.test.",
                signal="test",
                expiry_class="endpoint",
                now="2026-01-01T00:00:00Z",
                link_attr_propagate=False,
            )
        return str(result)

    def _snapshot(self, memory_id):
        row = self.conn.execute(
            "SELECT id, content, superseded_at, valid_until, embedding, embedding_model "
            "FROM memory WHERE id=?", (memory_id,),
        ).fetchone()
        expiry = self.conn.execute(
            "SELECT inject_until, expiry_class FROM memory_expiry WHERE memory_id=?",
            (memory_id,),
        ).fetchone()
        try:
            vectors = self.conn.execute(
                "SELECT count(*) FROM memory_vec WHERE memory_id=?", (memory_id,),
            ).fetchone()[0]
        except sqlite3.OperationalError:
            vectors = None
        return (tuple(row) if row else None, tuple(expiry) if expiry else None, vectors)

    def test_update_validates_effective_size_before_preparing(self):
        memory_id = self._seed_state()
        effective = "x" * (write.MAX_CONTENT_CHARS + 1)
        with patch.object(write, "apply_capture_policy", return_value=(effective, "", "", [])):
            with patch.object(write, "prepare_embedding") as prepare:
                with self.assertRaises(write.ContentTooLarge):
                    write.prepare_update_embedding(self.conn, mid=memory_id, content="short")
        prepare.assert_not_called()

    def test_update_preparation_failure_keeps_old_row_vector_and_expiry(self):
        memory_id = self._seed_state()
        before = self._snapshot(memory_id)
        observed_transactions = []

        def unavailable(conn, content, **_options):
            observed_transactions.append(conn.in_transaction)
            raise VectorPreparationUnavailable("test worker unavailable")

        with patch.object(write, "prepare_embedding", side_effect=unavailable):
            with self.assertRaises(VectorPreparationUnavailable):
                write.update_memory(
                    self.conn,
                    mid=memory_id,
                    content="The current endpoint is edge.example.test.",
                    now="2026-01-02T00:00:00Z",
                    skip_dedup=True,
                )

        self.assertEqual(observed_transactions, [False])
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._snapshot(memory_id), before)

    def test_caller_owned_episode_close_uses_embedding_staged_before_transaction(self):
        member_content = "The operator remembers the blue relay cable."
        with patch.object(write, "prepare_embedding", side_effect=self._stage):
            member_id = str(write.add_memory(
                self.conn,
                namespace="project:prepared-476",
                type_="fact",
                content=member_content,
                signal="test",
                link_attr_propagate=False,
            ))
        episode = episodes.episode_open(
            self.conn, namespace="project:prepared-476",
        )
        episodes.episode_add(
            self.conn, episode_id=episode["id"], memory_id=member_id,
        )
        summary = episodes.build_extractive_summary([member_content])
        staged = []
        with patch.object(write, "prepare_embedding", side_effect=self._stage) as prep:
            prepared = write.prepare_add_embedding(
                self.conn,
                content=summary,
                source_ref=f"episode:{episode['id']}",
                tags=episodes.EPISODE_SUMMARY_TAGS,
                capture_mode="auto",
            )
            staged.append(prep.call_args.args[0].in_transaction)
            self.conn.execute("BEGIN IMMEDIATE")
            closed = episodes.episode_close(
                self.conn,
                episode_id=episode["id"],
                with_summary=True,
                _prepared_embedding=prepared,
            )
            self.conn.commit()

        self.assertEqual(staged, [False])
        self.assertTrue(closed["summary_memory_id"])
        self.assertEqual(
            self.conn.execute(
                "SELECT summary_memory_id FROM episode WHERE id=?",
                (episode["id"],),
            ).fetchone()[0],
            closed["summary_memory_id"],
        )
        self.assertEqual(
            [tuple(row) for row in self.conn.execute(
                "SELECT memory_id FROM episode_memory WHERE episode_id=?",
                (episode["id"],),
            ).fetchall()],
            [(member_id,)],
        )
        self.assertIsNone(self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (member_id,),
        ).fetchone()[0])

    def test_caller_owned_pointer_reuses_staged_default_date(self):
        from storelib import knowledge

        fields = dict(target="notes", key="guide", version=1,
                      full_sha256="a" * 64, summary="Useful guide")
        with patch.object(write, "prepare_embedding", side_effect=self._stage):
            with patch.object(knowledge, "now_iso", return_value="2026-01-01T00:00:00Z"):
                prepared = knowledge.prepare_link_pointer_embedding(self.conn, **fields)
            self.conn.execute("BEGIN IMMEDIATE")
            with patch.object(knowledge, "now_iso", return_value="2026-01-01T00:00:01Z"):
                result = knowledge.link_pointer(
                    self.conn, namespace="project:prepared-476", **fields,
                    expected_row_id=None, _prepared_embedding=prepared)
            self.assertTrue(self.conn.in_transaction)
            self.conn.commit()
        self.assertEqual(result["status"], "created")
        pointer = knowledge.get_pointer(self.conn, "project:prepared-476", "notes", "guide")
        self.assertEqual(pointer.date, "2026-01-01T00:00:00Z")

    def test_caller_owned_pointer_real_model_requires_preparation_and_rolls_back(self):
        from storelib import knowledge, prepared_embedding
        from unittest.mock import Mock

        fields = dict(target="notes", key="guide", version=1,
                      full_sha256="a" * 64, summary="Useful guide")
        with patch.object(write, "prepare_embedding", side_effect=self._stage):
            original = knowledge.link_pointer(
                self.conn, namespace="project:prepared-476", **fields,
                expected_row_id=None)
        self.conn.execute("BEGIN IMMEDIATE")
        backend = Mock()
        with patch.object(embed_profiles, "resolve_active_profile", return_value="minilm"), \
             patch.object(prepared_embedding, "_local_absence", return_value=None), \
             patch.object(write, "_embeddings", backend), \
             patch.object(write, "prepare_embedding") as prepare:
            with self.assertRaisesRegex(
                knowledge.KnowledgePointerPreparationRequired,
                "prepare_link_pointer_embedding before BEGIN",
            ):
                knowledge.link_pointer(
                    self.conn, namespace="project:prepared-476", target="notes",
                    key="guide", version=2, full_sha256="b" * 64,
                    summary="Updated guide", expected_row_id=original["row_id"])
        prepare.assert_not_called()
        backend.embed_text.assert_not_called()
        self.assertTrue(self.conn.in_transaction)
        self.assertIsNone(self.conn.execute(
            "SELECT superseded_at FROM memory WHERE id=?", (original["row_id"],)
        ).fetchone()[0])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 1)
        self.conn.rollback()

    def test_stale_prepared_update_refuses_before_tombstoning_or_side_state_change(self):
        memory_id = self._seed_state()
        before = self._snapshot(memory_id)
        stale = PreparedEmbedding(
            content="The current endpoint is edge.example.test.",
            normalized_content=normalize_content(
                "The current endpoint is edge.example.test."
            ),
            profile=embed_profiles.resolve_active_profile(),
            vector=embed_profiles.fake_embed(
                "The current endpoint is edge.example.test."
            ),
        )

        with self.assertRaises(StalePreparedEmbedding):
            write.update_memory(
                self.conn,
                mid=memory_id,
                content="The current endpoint is proxy.example.test.",
                now="2026-01-03T00:00:00Z",
                skip_dedup=True,
                _prepared_embedding=stale,
            )

        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._snapshot(memory_id), before)


    def test_add_refuses_vector_after_store_profile_commits_during_preparation(self):
        def reprofile(conn, content, **options):
            prepared = self._stage(conn, content, **options)
            other = sqlite3.connect(Path(self._test_tmp.name) / "store.sqlite")
            try:
                other.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('embedding_profile','minilm')")
                other.commit()
            finally:
                other.close()
            return prepared

        with patch.object(write, "prepare_embedding", side_effect=reprofile):
            with self.assertRaisesRegex(StalePreparedEmbedding, "store embedding profile changed"):
                write.add_memory(self.conn, namespace="project:prepared-476",
                                 type_="fact", content="The dock has a blue switch.")
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)

    def test_ingest_reports_retryable_preparation_before_consuming_row(self):
        ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        path = Path(self._test_tmp.name) / "rows.jsonl"
        rows = [
            {"id": mid, "namespace": "project:prepared-476", "type": "fact",
             "content": content, "signal": "test", "confidence": 0.9,
             "ingestion_ts": "2026-11-16T15:00:00Z",
             "valid_from": "2026-11-16T15:00:00Z"}
            for mid, content in zip(ids, ("lighthouse graphite", "saffron meadow"))
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        with patch.object(sync, "prepare_embedding",
                          side_effect=VectorPreparationUnavailable("test worker busy")) as prep:
            with self.assertRaises(VectorPreparationUnavailable):
                sync.cmd_ingest_jsonl(self.conn, in_path=str(path), source_ref=None)
            prep.assert_called_once()
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)

        with patch.object(sync, "prepare_embedding", side_effect=self._stage):
            self.assertEqual(sync.cmd_ingest_jsonl(self.conn, in_path=str(path), source_ref=None), 0)
        self.assertEqual({row[0] for row in self.conn.execute("SELECT id FROM memory")}, set(ids))

    def test_strict_and_auto_strict_propagate_retry_without_partial_commit(self):
        path = Path(self._test_tmp.name) / "strict.jsonl"
        ids = [str(uuid.uuid4()), str(uuid.uuid4())]
        stamp = "2026-11-16T15:00:00Z"
        rows = [
            {"id": mid, "namespace": "project:prepared-476", "type": "fact",
             "content": content, "signal": "test", "confidence": 0.9,
             "ingestion_ts": stamp, "valid_from": stamp}
            for mid, content in zip(ids, ("lighthouse graphite", "saffron meadow"))
        ]
        # An evidence record selects strict processing in the automatic path.
        rows.append({
            "table": "evidence", "id": str(uuid.uuid4()), "session_id": "strict-test",
            "lane": "codex", "moment": "user_prompt", "kind": "turn", "ts": stamp,
            "hash": hashlib.sha256(f"turn|{stamp}|Strict test evidence".encode()).hexdigest(),
            "excerpt": "Strict test evidence", "ref_path": "x", "ref_offset": 0,
        })
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

        ingest_row = sync._ingest_row

        def fail_second_apply(conn, obj, **kwargs):
            if obj["id"] == ids[1]:
                self.assertTrue(conn.in_transaction)
                self.assertIsNotNone(conn.execute(
                    "SELECT 1 FROM memory WHERE id=?", (ids[0],),
                ).fetchone())
                raise VectorPreparationUnavailable("test retry during strict apply")
            return ingest_row(conn, obj, **kwargs)

        # Strict import preserves IDs and skips embedding, so inject at the
        # row-apply boundary while retaining the real importer and first insert.
        for command in (sync.cmd_ingest_jsonl_strict, sync.cmd_ingest_jsonl):
            with self.subTest(command=command.__name__):
                with patch.object(sync, "_ingest_row", side_effect=fail_second_apply) as apply:
                    with self.assertRaisesRegex(VectorPreparationUnavailable, "strict apply"):
                        command(self.conn, in_path=str(path), source_ref=None)
                self.assertEqual(apply.call_count, 2)
                self.assertFalse(self.conn.in_transaction)
                self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)

    def test_caller_owned_rescan_uses_nested_fallback(self):
        memory_id = self._seed_state()
        placeholder = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        self.conn.execute(
            "UPDATE memory SET content=? WHERE id=?",
            (f"Old documentation contained {placeholder}", memory_id),
        )
        self.conn.commit()
        before = self._snapshot(memory_id)

        self.conn.execute("BEGIN IMMEDIATE")
        with patch.object(write, "prepare_embedding", side_effect=self._stage) as prepare:
            result = write.rescan_secrets(self.conn, apply=True)
        self.assertEqual(result["ids"], [memory_id])
        self.assertTrue(self.conn.in_transaction)
        prepare.assert_not_called()
        successor = self.conn.execute(
            "SELECT content, embedding FROM memory WHERE update_of=?", (memory_id,),
        ).fetchone()
        self.assertIsNotNone(successor)
        self.assertIn("[REDACTED_SECRET]", successor[0])
        self.assertIsNotNone(successor[1])
        self.conn.rollback()
        self.assertEqual(self._snapshot(memory_id), before)
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM memory WHERE update_of=?", (memory_id,),
        ).fetchone())


if __name__ == "__main__":
    unittest.main()
