"""Regression tests for source-backed procedure promotion lifecycle."""
from __future__ import annotations

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import _store_guard  # noqa: F401 - register the shared temporary-store guard.

ROOT = Path(__file__).resolve().parents[1]
STORE_SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(STORE_SCRIPTS))

from storelib.delivery_ledger import record_feedback_event
from storelib.procedures import (
    ProcedureError,
    approve_procedure,
    create_procedure,
    get_procedure,
    install_procedure,
    inventory_installed_procedures,
    procedure_status,
    reconcile_installed_procedures,
    render_procedure_skill,
    retire_installed_procedure,
    revoke_procedure,
)


class ProcedureLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "store.sqlite3"
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript(
            """
            CREATE TABLE memory (
                id TEXT PRIMARY KEY,
                namespace TEXT NOT NULL,
                signal TEXT NOT NULL,
                confidence REAL NOT NULL,
                applied_count INTEGER NOT NULL DEFAULT 0,
                violated_count INTEGER NOT NULL DEFAULT 0,
                superseded_at TEXT,
                content TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'lesson',
                taint TEXT NOT NULL DEFAULT 'trusted_internal',
                trust_score REAL NOT NULL DEFAULT 1,
                tags TEXT NOT NULL DEFAULT '[]',
                source_ref TEXT NOT NULL DEFAULT '',
                source_hash TEXT NOT NULL DEFAULT '',
                valid_from TEXT NOT NULL,
                valid_until TEXT
            );
            CREATE TABLE evidence (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                lane TEXT NOT NULL,
                moment INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ts TEXT NOT NULL,
                hash TEXT NOT NULL,
                excerpt TEXT NOT NULL,
                ref_path TEXT NOT NULL DEFAULT '',
                ref_offset INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE memory_evidence (
                memory_id TEXT NOT NULL,
                evidence_id TEXT NOT NULL,
                PRIMARY KEY (memory_id, evidence_id)
            );
            """
        )
        self._seed_memory("success-one", "migration verified against the new schema")
        self._seed_memory("success-two", "rollback path verified in staging")
        self._seed_memory("counterexample", "the nearby deployment path is sharded")

    def _seed_memory(self, memory_id: str, content: str) -> None:
        is_success = memory_id.startswith("success-")
        count = 3 if is_success else 1
        verdict = "applied" if is_success else "violated"
        self.conn.execute(
            "INSERT INTO memory(id, namespace, signal, confidence, content, valid_from, "
            "applied_count, violated_count) "
            "VALUES (?, 'project:alpha', 'test', 0.9, ?, '2026-01-01T00:00:00Z', ?, ?)",
            (memory_id, content, count if is_success else 0, 0 if is_success else count),
        )
        for index in range(count):
            evidence_id = f"evidence-{memory_id}-{index}"
            session_id = f"session-{memory_id}-{index}"
            event_id = f"event-{memory_id}-{index}"
            kind = "test_result" if is_success else "tool_failure"
            timestamp = f"2026-01-01T00:00:{index:02d}Z"
            excerpt = f"{content}; observation {index}"
            digest = hashlib.sha256(f"{kind}|{timestamp}|{excerpt}".encode("utf-8")).hexdigest()
            self.conn.execute(
                "INSERT INTO evidence(id, session_id, lane, moment, kind, ts, hash, excerpt) "
                "VALUES (?, ?, 'main', ?, ?, ?, ?, ?)",
                (evidence_id, session_id, index, kind, timestamp, digest, excerpt),
            )
            self.conn.execute(
                "INSERT INTO memory_evidence(memory_id, evidence_id) VALUES (?, ?)",
                (memory_id, evidence_id),
            )
            record_feedback_event(
                str(self.db_path.parent),
                session_id,
                event_id,
                memory_id,
                verdict,
                1,
                evidence_id,
            )
        self.conn.commit()

    def make_procedure(self):
        procedure = create_procedure(
            self.conn,
            namespace="project:alpha",
            title="Verify migration before rollout",
            trigger="When a deployment changes the persisted schema",
            steps=["Inspect the schema delta.", "Run the targeted migration test."],
            verification="Confirm rollback and read paths in staging.",
            source_memory_ids=["success-one", "success-two"],
            counterexample_memory_ids=["counterexample"],
        )
        self.conn.commit()
        return procedure

    def approve_and_install(self, procedure, skills_root: Path):
        artifact = render_procedure_skill(procedure)
        approve_procedure(self.conn, procedure.id, hashlib.sha256(artifact.encode("utf-8")).hexdigest())
        self.conn.commit()
        return install_procedure(self.conn, procedure.id, skills_dirs=[skills_root])

    def test_requires_positive_and_counterexample_provenance(self) -> None:
        with self.assertRaises(ProcedureError):
            create_procedure(
                self.conn,
                namespace="project:alpha",
                title="Unattributed procedure",
                trigger="When the schema changes",
                steps=["Check the migration."],
                verification="Confirm the rollback.",
                source_memory_ids=["success-one"],
                counterexample_memory_ids=[],
            )
        self.conn.execute(
            "DELETE FROM memory_evidence WHERE memory_id = ?",
            ("counterexample",),
        )
        with self.assertRaises(ProcedureError):
            self.make_procedure()

        self.conn.execute(
            "INSERT INTO memory_evidence(memory_id, evidence_id) VALUES (?, ?)",
            ("counterexample", "evidence-counterexample-0"),
        )
        self.conn.execute(
            "UPDATE evidence SET hash = 'invalid' WHERE id = ?",
            ("evidence-success-one-0",),
        )
        with self.assertRaises(ProcedureError):
            self.make_procedure()
        self.conn.rollback()

        procedure = self.make_procedure()
        self.assertEqual(procedure.source_memory_ids, ("success-one", "success-two"))
        self.assertEqual(procedure.counterexample_memory_ids, ("counterexample",))

    def test_approval_binds_exact_rendered_artifact_and_reconciles_invalidation(self) -> None:
        procedure = self.make_procedure()
        rendered = render_procedure_skill(procedure)
        wrong_hash = hashlib.sha256((rendered + "\nchanged").encode("utf-8")).hexdigest()
        with self.assertRaises(ProcedureError):
            approve_procedure(self.conn, procedure.id, wrong_hash)

        approved_hash = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        approve_procedure(self.conn, procedure.id, approved_hash)
        self.conn.commit()
        installed_root = self.root / "skills"
        [installed] = install_procedure(self.conn, procedure.id, skills_dirs=[installed_root])
        self.assertEqual(procedure_status(self.conn, procedure.id)[0], "current")

        self.conn.execute("UPDATE memory SET content = ? WHERE id = ?", ("revised evidence", "success-one"))
        self.conn.commit()
        self.assertEqual(procedure_status(self.conn, procedure.id)[0], "stale")
        records = inventory_installed_procedures(self.conn, skills_dirs=[installed_root])
        self.assertEqual(records[0]["status"], "stale")
        outcome = reconcile_installed_procedures(self.conn, procedure.id)
        self.assertFalse(installed.exists())
        self.assertEqual(len(outcome["retired"]), 1)
        self.assertTrue((Path(outcome["retired"][0]) / "SKILL.md").is_file())

        revoke_procedure(self.conn, procedure.id, "source evidence was invalidated")
        self.conn.commit()
        reconcile_installed_procedures(self.conn, procedure.id)
        self.assertEqual(procedure_status(self.conn, procedure.id)[0], "revoked")

    def test_install_does_not_replace_a_concurrently_created_directory(self) -> None:
        from storelib import procedures

        procedure = self.make_procedure()
        digest = hashlib.sha256(render_procedure_skill(procedure).encode("utf-8")).hexdigest()
        approve_procedure(self.conn, procedure.id, digest)
        self.conn.commit()
        root = self.root / "skills"
        original = procedures._rename_no_replace
        created = []

        def contest_publish(source, target):
            target.mkdir()
            created.append(target)
            return original(source, target)

        with patch.object(procedures, "_rename_no_replace", side_effect=contest_publish):
            with self.assertRaises(ProcedureError):
                install_procedure(self.conn, procedure.id, skills_dirs=[root])
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].is_dir())
        self.assertEqual(list(created[0].iterdir()), [])
        with self.assertRaises(ProcedureError):
            install_procedure(self.conn, procedure.id, skills_dirs=[root])

    def test_new_success_does_not_stale_original_proof(self) -> None:
        procedure = self.make_procedure()
        roots = [self.root / "skills"]
        self.approve_and_install(procedure, *roots)
        additional = "evidence-success-two-0"
        self.conn.execute("INSERT INTO memory_evidence VALUES ('success-one', ?)", (additional,))
        for number in range(3):
            record_feedback_event(str(self.db_path.parent), "session-success-two-0", f"later-{number}",
                                  "success-one", "applied", 1, additional)
        self.conn.execute("UPDATE memory SET applied_count=6 WHERE id='success-one'")
        self.conn.commit()
        self.assertEqual(procedure_status(self.conn, procedure.id)[0], "current")
        self.conn.execute("DELETE FROM memory_evidence WHERE memory_id='success-one' AND evidence_id=?",
                          ("evidence-success-one-0",))
        self.conn.commit()
        self.assertEqual(procedure_status(self.conn, procedure.id)[0], "stale")

    def test_retirement_restores_edit_that_arrived_during_move(self) -> None:
        from storelib import procedures

        procedure = self.make_procedure()
        [installed] = self.approve_and_install(procedure, self.root / "skills")
        revoke_procedure(self.conn, procedure.id, "retire the generated copy")
        self.conn.commit()
        original = procedures._rename_no_replace

        def edit_before_rename(source, target):
            if source == installed:
                (source / "operator.md").write_text("preserve concurrent edit", encoding="utf-8")
            return original(source, target)

        with patch.object(procedures, "_rename_no_replace", side_effect=edit_before_rename):
            outcome = reconcile_installed_procedures(self.conn, procedure.id)
        self.assertEqual(outcome["retired"], [])
        self.assertIn(str(installed), outcome["preserved"])
        self.assertEqual((installed / "operator.md").read_text(encoding="utf-8"), "preserve concurrent edit")

    def test_retirement_preserves_operator_changes_and_extra_files(self) -> None:
        procedure = self.make_procedure()
        skills_root = self.root / "skills"
        [installed] = self.approve_and_install(procedure, skills_root)
        skill = installed / "SKILL.md"
        with skill.open("a", encoding="utf-8") as handle:
            handle.write("\noperator-maintained annotation\n")
        extra = installed / "operator-notes.txt"
        extra.write_text("keep this file\n", encoding="utf-8")

        records = inventory_installed_procedures(self.conn, skills_dirs=[skills_root])
        self.assertEqual(records[0]["status"], "modified")
        with self.assertRaises(ProcedureError):
            retire_installed_procedure(self.conn, installed)
        self.assertIn("operator-maintained annotation", skill.read_text(encoding="utf-8"))
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep this file\n")
        self.assertTrue(installed.is_dir())

    def test_extra_file_alone_blocks_retirement_without_touching_skill(self) -> None:
        procedure = self.make_procedure()
        skills_root = self.root / "skills-extra-only"
        [installed] = self.approve_and_install(procedure, skills_root)
        skill = installed / "SKILL.md"
        original = skill.read_bytes()
        extra = installed / "operator-notes.txt"
        extra.write_text("keep this file\n", encoding="utf-8")

        records = inventory_installed_procedures(self.conn, skills_dirs=[skills_root])
        self.assertEqual(records[0]["status"], "modified")
        with self.assertRaises(ProcedureError):
            retire_installed_procedure(self.conn, installed)
        self.assertEqual(skill.read_bytes(), original)
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep this file\n")
        self.assertTrue(installed.is_dir())


if __name__ == "__main__":
    unittest.main()
