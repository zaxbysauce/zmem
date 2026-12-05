"""Managed-provider capture regressions for issue #477 / #577."""
from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import sqlite3
import struct
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from _capture_backlog_support import BacklogCase, CONTENT
from storelib import generation, managed_index, prepared_embedding, schema, write


SPACE = "zmem-space-v1:" + "c" * 64
VECTOR = struct.pack("<16f", 1.0, *([0.0] * 15))


def provider():
    return SimpleNamespace(
        space=SimpleNamespace(marker=SPACE, dimensions=16, model_sha256="c" * 64),
        backend=SimpleNamespace(device="remote"), fallback=None,
    )


def install_space(path):
    with closing(schema.connect_path(path)) as conn:
        managed_index.rebuild(
            conn, target_dim=16, marker=SPACE, managed=True,
            embed_batch=lambda items: [VECTOR for _ in items],
            bump_generation=generation.bump_mutation_generation,
            vec_create_sql=schema._vec0_create_sql, profile="managed", batch_size=1,
        )


class ManagedCaptureBacklogTests(BacklogCase):
    def setUp(self):
        super().setUp()
        install_space(self.store)
        self.managed = provider()
        import managed_provider

        self.provider_module = managed_provider
        env_patch = patch.dict(os.environ, {
            "ZMEM_EMBED_PROFILE": "managed",
            managed_provider.CONFIG_ENV: str(self.root / "fixture-provider.json"),
        })
        env_patch.start()
        self.addCleanup(env_patch.stop)
        patcher = patch.object(managed_provider, "selected_embedding", lambda: self.managed)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_manual_managed_provider_unavailable_keeps_warned_lexical_path(self):
        def unavailable(*_args):
            raise self.provider_module.ProviderError("provider offline")

        with patch.object(self.provider_module, "run", side_effect=unavailable):
            code, out, err = self.add(mode="manual")

        self.assertEqual(code, 0, (out, err))
        self.assertIn("warning", err.lower())
        ack = json.loads(out)
        self.assertTrue(ack.get("ok"))
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], "")
        self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_keyed_auto_managed_failure_queues_then_replay_uses_current_provider(self):
        op_id = "2e8fca45-a75c-44d1-b45b-0b7d266cd15f"

        def unavailable(*_args):
            raise self.provider_module.ProviderError("provider offline")

        with patch.object(self.provider_module, "run", side_effect=unavailable) as run:
            code, out, err = self.add(op_id)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["result"], "queued")
        self.assertEqual(self.rows(), [])

        seen = []

        def healthy(selected, kind, items):
            self.assertIs(selected, self.managed)
            self.assertEqual(kind, "document")
            self.assertEqual(items, [CONTENT])
            seen.append((selected, kind, list(items)))
            return [[1.0] + [0.0] * 15]

        original_prepare = write.prepare_embedding

        def prepare(conn, *args, **kwargs):
            self.assertFalse(conn.in_transaction)
            return original_prepare(conn, *args, **kwargs)

        with patch.object(write, "prepare_embedding", side_effect=prepare), \
             patch.object(self.provider_module, "run", side_effect=healthy) as run:
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(len(seen), 1)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], SPACE)
        self.assertEqual(self.status()["counts"]["pending"], 0)

    def test_managed_space_change_after_preparation_is_typed_stale(self):
        good = [1.0] + [0.0] * 15
        prepare_embedding = prepared_embedding.prepare_embedding

        def prepare_then_change(conn, content, **kwargs):
            staged = prepare_embedding(conn, content, **kwargs)
            with closing(sqlite3.connect(self.store)) as other:
                other.execute("UPDATE meta SET value=? WHERE key='managed_embedding_space'",
                              ("zmem-space-v1:" + "d" * 64,))
                other.commit()
            return staged

        with patch.object(self.provider_module, "run", return_value=[good]), \
             patch.object(write, "prepare_embedding", side_effect=prepare_then_change):
            code, out, err = self.add("d37a35b1-a1e9-4cdc-91e8-cbff451e7c00")

        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["result"], "queued")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["counts"]["pending"], 1)


if __name__ == "__main__":
    import unittest
    unittest.main()
