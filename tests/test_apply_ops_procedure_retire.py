"""A queued fold must reconcile installed procedures only after commit."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))

from storelib import ops, schema
from storelib.delivery_ledger import record_feedback_event
from storelib.procedures import (
    approve_procedure, create_procedure, install_procedure, render_procedure_skill,
)


class _Legacy:
    revoked = False
    capabilities = None
    principal_id = "legacy"
    scoped = False
    namespaces = None


class FoldProcedureRetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db_path = self.root / "store.sqlite3"
        env = patch.dict(os.environ, {"ZMEM_DATA": str(self.root),
                                     "ZMEM_MODELS_DIR": str(self.root / "missing"),
                                     "ZMEM_MODEL_AUTODOWNLOAD": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        schema.init_db(self.conn)
        schema.migrate(self.conn)
        self.content = "migration verified against the new schema"
        for mid, content, success in (("success-one", self.content, True),
                                      ("success-two", "rollback path verified in staging", True),
                                      ("counterexample", "the nearby deployment path is sharded", False)):
            count = 3 if success else 1
            self.conn.execute(
                "INSERT INTO memory(id,namespace,type,content,content_norm,signal,confidence,"
                "valid_from,ingestion_ts,applied_count,violated_count) "
                "VALUES (?, 'project:alpha', 'lesson', ?, ?, 'test', 0.9, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', ?, ?)",
                (mid, content, content, count if success else 0, 0 if success else count))
            for index in range(count):
                eid = f"evidence-{mid}-{index}"
                session = f"session-{mid}-{index}"
                kind = "test_result" if success else "tool_failure"
                timestamp = f"2026-01-01T00:00:{index:02d}Z"
                excerpt = f"{content}; observation {index}"
                digest = hashlib.sha256(f"{kind}|{timestamp}|{excerpt}".encode()).hexdigest()
                self.conn.execute(
                    "INSERT INTO evidence(id,session_id,lane,moment,kind,ts,hash,excerpt,ref_path,ref_offset) "
                    "VALUES (?,?,'main',?,?,?,?,?,'',0)",
                    (eid, session, index, kind, timestamp, digest, excerpt))
                self.conn.execute(
                    "INSERT INTO memory_evidence(memory_id,evidence_id) VALUES (?,?)", (mid, eid))
                record_feedback_event(str(self.root), session, f"event-{mid}-{index}", mid,
                                      "applied" if success else "violated", 1, eid)
        self.conn.commit()
        item = create_procedure(self.conn, namespace="project:alpha", title="Verify migration before rollout",
                                trigger="When a deployment changes the persisted schema",
                                steps=["Inspect the schema delta.", "Run the targeted migration test."],
                                verification="Confirm rollback and read paths in staging.",
                                source_memory_ids=["success-one", "success-two"],
                                counterexample_memory_ids=["counterexample"])
        self.conn.commit()
        digest = hashlib.sha256(render_procedure_skill(item).encode()).hexdigest()
        approve_procedure(self.conn, item.id, digest)
        self.conn.commit()
        [self.installed] = install_procedure(self.conn, item.id, skills_dirs=[self.root / "skills"])
        self.assertTrue(self.installed.exists())

    def _fold(self):
        op = {"op_id": uuid.uuid4().hex, "op": "add",
              "args": {"namespace": "project:alpha", "type": "lesson",
                       "content": self.content.replace(" ", "  ", 1)}}
        [receipt] = ops.apply_ops(self.conn, [op], default_principal=_Legacy())["receipts"]
        self.assertEqual(receipt["status"], "committed", receipt)
        self.assertTrue(receipt["deduped"], receipt)
        self.assertEqual(receipt["canonical_id"], "success-one")

    def test_committed_fold_retires_installation(self):
        self._fold()
        self.assertFalse(self.installed.exists())

    def test_caller_rollback_preserves_installation(self):
        self.conn.execute("BEGIN")
        self._fold()
        self.assertTrue(self.installed.exists())
        self.conn.rollback()
        self.assertTrue(self.installed.exists())
        self.assertEqual(self.conn.execute("SELECT taint FROM memory WHERE id='success-one'").fetchone()[0],
                         "trusted_internal")


if __name__ == "__main__":
    unittest.main()
