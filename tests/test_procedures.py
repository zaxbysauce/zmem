"""Regression tests for source-backed procedure promotion lifecycle."""
from __future__ import annotations

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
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
from storelib import procedure_cli, procedures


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
        with self.assertRaisesRegex(ProcedureError, "approval digest does not match"):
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

    def _seed_cli_installed_procedure(self):
        db = self.root / "maintenance.sqlite"
        command = [sys.executable, str(STORE_SCRIPTS / "store.py")]
        env = dict(
            os.environ, ZMEM_STORE=str(db), ZMEM_DATA=str(self.root),
            ZMEM_MODELS_DIR=str(self.root / "no-models"), ZMEM_MODEL_AUTODOWNLOAD="0",
            ZMEM_CAPTURE_MODE="manual", ZMEM_AUTO_REKEY="0", ZMEM_ORGANIZE_IDLE_HOURS="0",
            ZMEM_BACKUP_DIR=str(self.root / "backups"),
            ZMEM_SKILLS_DIRS=str(self.root / "promoted"),
            ZMEM_PROMOTION_REVIEW_DIR=str(self.root / "review"),
        )
        subprocess.run(
            [*command, "add", "--content", "Initialize the maintenance test database.",
             "--type", "fact", "--namespace", "project:bootstrap"], env=env, check=True, timeout=60,
        )
        with closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("ATTACH DATABASE ? AS fixture", (str(self.db_path),))
            conn.execute("""
                INSERT INTO memory(id, namespace, type, content, confidence, signal, valid_from, ingestion_ts,
                                   applied_count, violated_count, taint, trust_score, tags)
                SELECT id, namespace, type, content, confidence, signal, valid_from, valid_from,
                       applied_count, violated_count, taint, trust_score, tags FROM fixture.memory
            """)
            conn.execute("INSERT INTO evidence SELECT * FROM fixture.evidence")
            conn.execute("INSERT INTO memory_evidence SELECT * FROM fixture.memory_evidence")
            conn.commit()
            with patch.object(self, "conn", conn):
                procedure = self.make_procedure()
                [installed] = self.approve_and_install(procedure, self.root / "skills-rekey")
        return command, env, db, procedure.id, installed

    def test_rekey_cli_retires_linked_install_after_the_namespace_commit(self) -> None:
        command, env, db, procedure_id, installed = self._seed_cli_installed_procedure()
        rekey = [*command, "rekey-namespace", "--from", "project:alpha", "--to", "project:beta"]
        subprocess.run([*rekey, "--dry-run"], env=env, check=True, timeout=60)
        self.assertTrue(installed.is_dir())
        subprocess.run([*rekey, "--confirm"], env=env, check=True, timeout=60)
        self.assertFalse(installed.exists())
        with closing(sqlite3.connect(db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT namespace FROM memory WHERE id='success-one'",
            ).fetchone()[0], "project:beta")
            (archive,) = conn.execute(
                "SELECT retired_path FROM procedure_installation_history WHERE procedure_id=?",
                (procedure_id,),
            ).fetchone()
        self.assertTrue((Path(archive) / "SKILL.md").is_file())

    def test_session_cadence_retires_linked_stale_install(self) -> None:
        command, env, db, procedure_id, installed = self._seed_cli_installed_procedure()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(
                "UPDATE memory SET content='changed before organize' WHERE id='success-one'",
            )
            conn.commit()
        self.assertTrue(installed.is_dir())
        subprocess.run([*command, "session-cadence"], env=env, check=True, timeout=60)
        self.assertFalse(installed.exists())
        with closing(sqlite3.connect(db)) as conn:
            (archive,) = conn.execute(
                "SELECT retired_path FROM procedure_installation_history WHERE procedure_id=?",
                (procedure_id,),
            ).fetchone()
        self.assertTrue((Path(archive) / "SKILL.md").is_file())

    def _rescan(self, command, env, expected_code=0):
        done = subprocess.run([*command, "rescan-secrets", "--apply"], env=env,
                              capture_output=True, encoding="utf-8", timeout=120)
        self.assertEqual(done.returncode, expected_code, done.stderr)
        self.assertEqual(len(done.stdout.splitlines()), 1, done.stdout)
        return json.loads(done.stdout), done.stderr

    def _leak(self, db, memory_id):
        """Put a made-up token in a source, as an old client could store it."""
        token = "ghp_" + "AbCdEfGhIjKlMnOpQrSt" + "UvWxYz0123456789"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE memory SET content = content || ? WHERE id=?",
                         (" with " + token, memory_id))
            conn.commit()

    def test_rescan_retires_the_procedure_of_a_redacted_memory(self) -> None:
        # Issue #772 item 63.
        command, env, db, _procedure_id, installed = self._seed_cli_installed_procedure()
        for source in ("success-one", "counterexample"):
            self._leak(db, source)
        reply, stderr = self._rescan(command, env)
        self.assertEqual(reply["ids"], ["counterexample", "success-one"])
        self.assertNotIn("procedure_retirement_error", reply)
        self.assertFalse(installed.exists())
        # The moved copy keeps its text, so the user must know where it is.
        with closing(sqlite3.connect(db)) as conn:
            (archive,) = conn.execute(
                "SELECT retired_path FROM procedure_installation_history").fetchone()
        self.assertIn(archive, stderr)
        self.assertIn("can still hold a secret", stderr)
        self.assertNotIn(archive, self._rescan(command, env)[1])

    def test_rescan_names_promoted_skills_that_it_cannot_move(self) -> None:
        # ``promote`` writes no manifest, so nothing can move its copies.
        command, env, db, _procedure_id, _installed = self._seed_cli_installed_procedure()
        skills = self.root / "promoted"
        subprocess.run([*command, "promote", "--id", "success-one", "--confirm",
                        "--install-approved"], env=env, check=True, timeout=120)
        [outdated] = skills.iterdir()

        def write(name, text):
            (skills / name).mkdir()
            (skills / name / "SKILL.md").write_text(text, encoding="utf-8")

        write("zmem-healthy", "- Promoted from zmem lesson `success-two` (x)\n")
        write("other-skill", "Not from zmem.\n")
        (skills / "zmem-empty").mkdir()
        reply, stderr = self._rescan(command, env)
        self.assertEqual(sorted(reply), ["ids", "mode", "rows_needing_review",
                                         "rows_scanned"])
        self.assertNotIn(str(skills), stderr)

        self._leak(db, "success-one")
        token = "ghp_" + "abcdefghijklmnopqrst" + "uvwxyz0123456789"
        write("zmem-by-hand", "A skill of the user.\n")
        write("zmem-" + token, "x" * 200_000)
        write("zmem-purged", "- Promoted from zmem lesson `not-in-the-store` (x)\n")
        before = sorted(skills.rglob("*"))
        # The second run has no row to redact, but the copies are still active.
        for ids in (["success-one"], []):
            reply, stderr = self._rescan(command, env)
            self.assertEqual(reply["ids"], ids)
            self.assertEqual(reply["promoted_skills_outdated"],
                             [str(outdated), str(skills / "zmem-purged")])
            unchecked = reply["promoted_skills_not_checked"]
            self.assertEqual(len(unchecked), 2, unchecked)
            self.assertIn(str(skills / "zmem-by-hand"), unchecked)
            for path in reply["promoted_skills_outdated"] + unchecked:
                self.assertIn(path, stderr)
            self.assertNotIn(token, json.dumps(reply) + stderr)
            self.assertNotIn("zmem-healthy", stderr)
        self.assertEqual(sorted(skills.rglob("*")), before)

    def test_rescan_does_not_wait_for_a_named_pipe(self) -> None:
        # Windows has no mkfifo. A directory is also not a regular file.
        make = getattr(os, "mkfifo", os.mkdir)
        command, env, _db, _procedure_id, _installed = self._seed_cli_installed_procedure()
        paths = []
        for folder, name in (("zmem-pipe", "SKILL.md"), ("zmem-pipe-2", procedures.MANIFEST_NAME)):
            path = self.root / "promoted" / folder
            path.mkdir(parents=True)
            make(path / name)
            paths.append(str(path))
        (self.root / "promoted" / "zmem-pipe-2" / "SKILL.md").write_text(
            "A skill of the user.\n", encoding="utf-8")
        reply, _stderr = self._rescan(command, env)
        self.assertEqual(reply["promoted_skills_not_checked"], paths)

    def test_rescan_retires_the_procedure_of_a_neighbour_that_got_tags(self) -> None:
        command, env, db, procedure_id, installed = self._seed_cli_installed_procedure()
        with closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(procedure_status(conn, procedure_id)[0], "current")
        # The link lane needs a model. Stand in for its tag change only.
        script = self.root / "rescan_with_tags.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(STORE_SCRIPTS)!r})\n"
            "from storelib import cli\n"
            "def rescan(conn, *, apply):\n"
            "    conn.execute(\"UPDATE memory SET tags='new-tag' WHERE id='success-two'\")\n"
            "    conn.commit()\n"
            "    return {'mode': 'apply', 'rows_scanned': 4, 'rows_needing_review': 1,\n"
            "            'ids': ['another-row']}\n"
            "cli.rescan_secrets = rescan\n"
            "sys.argv = ['store.py', *sys.argv[1:]]\n"
            "cli.main()\n", encoding="utf-8")
        reply, _ = self._rescan([command[0], str(script)], env)
        self.assertEqual(reply["ids"], ["another-row"])
        self.assertFalse(installed.exists())

    def test_rescan_still_replies_when_the_procedure_check_breaks(self) -> None:
        # The redaction is committed, so the exit code is not 2.
        command, env, db, _procedure_id, _installed = self._seed_cli_installed_procedure()
        self._leak(db, "success-one")
        script = self.root / "rescan_with_a_broken_check.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(STORE_SCRIPTS)!r})\n"
            "from storelib import cli, procedures\n"
            "def broken(*args, **kwargs):\n"
            "    raise RuntimeError('broken check')\n"
            "procedures.reconcile_all_installed_procedures = broken\n"
            "sys.argv = ['store.py', *sys.argv[1:]]\n"
            "cli.main()\n", encoding="utf-8")
        reply, stderr = self._rescan([command[0], str(script)], env, expected_code=6)
        self.assertEqual(reply["ids"], ["success-one"])
        self.assertEqual(reply["procedure_retirement_error"],
                         "procedure_retirement_incomplete")
        self.assertIn("broken check", stderr)

    def test_rescan_names_a_procedure_that_it_could_not_retire(self) -> None:
        command, env, db, _procedure_id, installed = self._seed_cli_installed_procedure()
        self._leak(db, "success-one")
        blocker = installed.parent.with_name(installed.parent.name + "-retired")
        blocker.write_text("not a directory", encoding="utf-8")
        # The second run has no row to redact, but the procedure is still active.
        for ids in (["success-one"], []):
            reply, stderr = self._rescan(command, env, expected_code=6)
            self.assertEqual(reply["ids"], ids)
            self.assertEqual(reply["procedure_retirement_error"],
                             "procedure_retirement_incomplete")
            self.assertIn(installed.name, stderr)
            self.assertTrue(installed.is_dir())
        blocker.unlink()
        reply, _ = self._rescan(command, env)
        self.assertNotIn("procedure_retirement_error", reply)
        self.assertFalse(installed.exists())

    def test_rescan_names_an_edited_copy_that_stays_active(self) -> None:
        command, env, db, _procedure_id, installed = self._seed_cli_installed_procedure()
        self._leak(db, "success-one")
        with (installed / "SKILL.md").open("a", encoding="utf-8") as handle:
            handle.write("an edit of the user\n")
        for ids in (["success-one"], []):
            reply, stderr = self._rescan(command, env)
            self.assertEqual(reply["ids"], ids)
            self.assertEqual(reply["procedure_retirement_error"],
                             "edited skill kept active: " + installed.name)
            self.assertIn(str(installed), stderr)
        self.assertTrue(installed.is_dir())
        shutil.rmtree(installed)
        reply, _ = self._rescan(command, env)
        self.assertNotIn("procedure_retirement_error", reply)

    def test_a_retirement_report_masks_a_credential_in_a_path(self) -> None:
        # The name of an old skill can quote a token that a newer rule knows.
        token = "ghp_" + "abcdefghijklmnopqrst" + "uvwxyz0123456789"
        path = self.root / "skills" / ("zmem-procedure-" + token)
        result = {"retired": [], "preserved": [], "failed": [f"{path}: no access"]}
        stderr = io.StringIO()
        with patch.object(procedures, "reconcile_all_installed_procedures",
                          return_value=result), redirect_stderr(stderr):
            self.assertFalse(procedure_cli.reconcile_after_source_change(self.conn))
        self.assertIn("no access", stderr.getvalue())
        self.assertNotIn(token, stderr.getvalue())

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
            with self.assertRaisesRegex(ProcedureError, "exclusive rename failed"):
                install_procedure(self.conn, procedure.id, skills_dirs=[root])
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].is_dir())
        self.assertEqual(list(created[0].iterdir()), [])
        with self.assertRaisesRegex(ProcedureError, "skill target already exists"):
            install_procedure(self.conn, procedure.id, skills_dirs=[root])

    def test_install_rechecks_reservation_before_filesystem_publish(self) -> None:
        class InterleavedConnection(sqlite3.Connection):
            after_commit = None

            def commit(self):
                super().commit()
                if self.after_commit is not None:
                    callback, self.after_commit = self.after_commit, None
                    callback()

        item = self.make_procedure()
        approve_procedure(self.conn, item.id, hashlib.sha256(
            render_procedure_skill(item).encode("utf-8"),
        ).hexdigest())
        self.conn.commit()
        root = self.root / "skills-interleaved"

        def replace_reservation():
            self.conn.execute(
                "UPDATE procedure_installation SET procedure_id='different-reservation'",
            )
            self.conn.commit()

        with closing(sqlite3.connect(self.db_path, factory=InterleavedConnection)) as installing:
            installing.row_factory = sqlite3.Row
            installing.after_commit = replace_reservation
            with self.assertRaisesRegex(ProcedureError, "skill target reservation changed"):
                install_procedure(installing, item.id, skills_dirs=[root])
        self.assertEqual(list(root.iterdir()), [])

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
        revoke_procedure(self.conn, procedure.id, "operator edit")
        self.conn.commit()
        with self.assertRaisesRegex(ProcedureError, "modified procedure directory"):
            retire_installed_procedure(self.conn, installed)
        self.assertIn("operator-maintained annotation", skill.read_text(encoding="utf-8"))
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep this file\n")
        self.assertTrue(installed.is_dir())

    def test_install_accepts_lexical_alias_but_keeps_target_under_skills_root(self) -> None:
        procedure = self.make_procedure()
        skills_root = self.root / "aliased-skills"
        skills_root.mkdir()
        aliased_root = skills_root / "nested" / ".."

        [installed] = self.approve_and_install(procedure, aliased_root)

        self.assertTrue(installed.is_dir())
        self.assertEqual(installed.resolve().parent, skills_root.resolve())

    def test_retirement_and_stale_absence_release_title_reservations(self) -> None:
        first = self.make_procedure()
        skills_root = self.root / "skills-title"
        [installed] = self.approve_and_install(first, skills_root)
        revoke_procedure(self.conn, first.id, "retire title reservation")
        self.conn.commit()

        outcome = reconcile_installed_procedures(self.conn, first.id)
        [archive] = outcome["retired"]
        self.assertTrue((Path(archive) / "SKILL.md").is_file())
        self.assertFalse(installed.exists())

        second = self.make_procedure()
        second_artifact = render_procedure_skill(second)
        approve_procedure(
            self.conn, second.id, hashlib.sha256(second_artifact.encode("utf-8")).hexdigest()
        )
        self.conn.commit()
        self.assertEqual(len(install_procedure(self.conn, second.id, skills_dirs=[skills_root])), 1)

        shutil.rmtree(installed)
        revoke_procedure(self.conn, second.id, "target removed manually")
        self.conn.commit()
        absent = reconcile_installed_procedures(self.conn, second.id)
        self.assertEqual(absent, {"retired": [], "preserved": [], "failed": []})

        third = self.make_procedure()
        third_artifact = render_procedure_skill(third)
        approve_procedure(
            self.conn, third.id, hashlib.sha256(third_artifact.encode("utf-8")).hexdigest()
        )
        self.conn.commit()
        self.assertEqual(len(install_procedure(self.conn, third.id, skills_dirs=[skills_root])), 1)

    def test_transient_retirement_error_is_reported_and_retry_succeeds(self) -> None:
        procedure = self.make_procedure()
        skills_root = self.root / "skills-transient"
        [installed] = self.approve_and_install(procedure, skills_root)
        revoke_procedure(self.conn, procedure.id, "retry transient retirement")
        self.conn.commit()

        original = procedures._rename_no_replace
        calls = 0

        def fail_once(source, target):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("simulated transient filesystem failure")
            return original(source, target)

        warning = io.StringIO()
        with patch.object(procedures, "_rename_no_replace", side_effect=fail_once), redirect_stderr(warning):
            procedure_cli.reconcile_after_source_change(self.conn, "success-one")
        self.assertIn("procedure retirement incomplete", warning.getvalue())
        self.assertIn("simulated transient filesystem failure", warning.getvalue())
        self.assertTrue(installed.exists())

        output = io.StringIO()
        with redirect_stdout(output):
            code = procedure_cli.run(self.conn, argparse.Namespace(procedure_action="reconcile"))
        self.assertEqual(code, 0)
        second = json.loads(output.getvalue())
        [archive] = second["retired"]
        self.assertTrue((Path(archive) / "SKILL.md").is_file())
        self.assertFalse(installed.exists())

    def test_install_cli_returns_controlled_error_during_database_contention(self) -> None:
        item = self.make_procedure()
        root = self.root / "skills"
        approved_hash = hashlib.sha256(render_procedure_skill(item).encode("utf-8")).hexdigest()
        approve_procedure(self.conn, item.id, approved_hash)
        self.conn.commit()
        self.conn.execute("PRAGMA busy_timeout=0")
        args = argparse.Namespace(procedure_action="install", id=item.id, skills_dir=[root])
        with closing(sqlite3.connect(self.db_path)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(procedure_cli.run(self.conn, args), 2)
            self.assertEqual(stderr.getvalue(), "[zmem] procedure: database is locked\n")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(procedure_cli.run(self.conn, args), 0)
        [installed] = json.loads(output.getvalue())
        self.assertEqual(install_procedure(self.conn, item.id, skills_dirs=[root]), [Path(installed)])

    def test_retirement_recovers_archive_location_after_history_write_failure(self) -> None:
        item = self.make_procedure()
        [installed] = self.approve_and_install(item, self.root / "skills-recovery")
        revoke_procedure(self.conn, item.id, "archive recovery")
        self.conn.execute("""
            CREATE TRIGGER refuse_history BEFORE INSERT ON procedure_installation_history
            BEGIN SELECT RAISE(ABORT, 'simulated history write failure'); END
        """)
        self.conn.commit()

        failed = reconcile_installed_procedures(self.conn, item.id)
        self.assertIn("simulated history write failure", failed["failed"][0])
        self.assertFalse(installed.exists())
        self.conn.execute("DROP TRIGGER refuse_history")
        self.conn.commit()

        retried = reconcile_installed_procedures(self.conn, item.id)
        self.assertEqual(retried["failed"], [])
        [archive] = retried["retired"]
        self.assertTrue((Path(archive) / "SKILL.md").is_file())
        history = self.conn.execute(
            "SELECT retired_path FROM procedure_installation_history WHERE procedure_id=?",
            (item.id,),
        ).fetchone()
        self.assertEqual(history[0], archive)
        self.assertIsNone(self.conn.execute(
            "SELECT path FROM procedure_installation WHERE procedure_id=?", (item.id,),
        ).fetchone())

    def test_install_retire_and_reconcile_cli_require_confirm(self) -> None:
        parser = argparse.ArgumentParser()
        procedure_cli.add_arguments(parser.add_subparsers().add_parser)
        for action, options in (
            ("install", ["--id", "approved-procedure"]),
            ("retire", ["--path", "owned-skill"]),
            ("reconcile", []),
        ):
            with self.subTest(action=action), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as failure:
                    parser.parse_args(["procedure", action, *options])
                self.assertEqual(failure.exception.code, 2)
                self.assertTrue(parser.parse_args(["procedure", action, *options, "--confirm"]).confirm)

    def test_reconcile_retains_ownership_when_skills_root_is_unavailable(self) -> None:
        item = self.make_procedure()
        root = self.root / "skills-disconnect"
        [installed] = self.approve_and_install(item, root)
        revoke_procedure(self.conn, item.id, "reconnect old root")
        self.conn.commit()
        disconnected = root.with_name("disconnected")
        root.rename(disconnected)

        result = reconcile_installed_procedures(self.conn, item.id)
        self.assertIn("skills root unavailable", result["failed"][0])
        self.assertEqual(self.conn.execute(
            "SELECT path FROM procedure_installation WHERE procedure_id=?", (item.id,),
        ).fetchone()[0], str(installed))

        root.mkdir()
        replaced = reconcile_installed_procedures(self.conn, item.id)
        self.assertIn("cannot verify original skills root", replaced["failed"][0])
        self.assertEqual(self.conn.execute(
            "SELECT path FROM procedure_installation WHERE procedure_id=?", (item.id,),
        ).fetchone()[0], str(installed))
        root.rmdir()
        disconnected.rename(root)
        [archive] = reconcile_installed_procedures(self.conn, item.id)["retired"]
        self.assertTrue((Path(archive) / "SKILL.md").is_file())
        self.assertFalse(installed.exists())

    def test_text_controls_are_rejected(self) -> None:
        for control in ("\u0085", "\u2028", "\u202e", "\u200b", "\udcff"):
            with self.subTest(control=hex(ord(control))):
                with self.assertRaisesRegex(ProcedureError, "title contains control characters"):
                    create_procedure(
                        self.conn,
                        namespace="project:alpha",
                        title=f"bad{control}title",
                        trigger="When a deployment changes the persisted schema",
                        steps=["Inspect the schema delta."],
                        verification="Confirm rollback and read paths in staging.",
                        source_memory_ids=["success-one"],
                        counterexample_memory_ids=["counterexample"],
                    )

    def test_script_join_controls_are_preserved(self) -> None:
        title = "श‌क्ति‍ मार्ग"
        procedure = create_procedure(
            self.conn,
            namespace="project:alpha",
            title=title,
            trigger="When a deployment changes the persisted schema",
            steps=["Inspect the schema delta."],
            verification="Confirm the rollback and read paths in staging.",
            source_memory_ids=["success-one", "success-two"],
            counterexample_memory_ids=["counterexample"],
        )
        self.assertIn(title, render_procedure_skill(procedure))
        skill_name = procedures._safe_skill_name(title, procedure.id)
        self.assertEqual(skill_name, "zmem-procedure-शक्ति-मार्ग")
        self.assertNotIn("\u200c", skill_name)
        self.assertNotIn("\u200d", skill_name)

    def test_joiner_cannot_mask_credential_like_title(self) -> None:
        with self.assertRaisesRegex(ProcedureError, "credential-like text"):
            create_procedure(
                self.conn,
                namespace="project:alpha",
                title="pass\u200dword: hunter2hunter2",
                trigger="When a deployment changes the persisted schema",
                steps=["Inspect the schema delta."],
                verification="Confirm the rollback and read paths in staging.",
                source_memory_ids=["success-one", "success-two"],
                counterexample_memory_ids=["counterexample"],
            )

    def test_inventory_continues_after_unreadable_owned_path(self) -> None:
        procedure = self.make_procedure()
        first_root = self.root / "skills-inventory-first"
        second_root = self.root / "skills-inventory-second"
        self.approve_and_install(procedure, first_root)
        self.approve_and_install(procedure, second_root)
        original = procedures._matches_installation
        calls = 0

        def unreadable_once(path, recorded):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("simulated locked manifest")
            return original(path, recorded)

        with patch.object(procedures, "_matches_installation", side_effect=unreadable_once):
            records = inventory_installed_procedures(
                self.conn, skills_dirs=[first_root, second_root]
            )
        self.assertEqual([item["status"] for item in records], ["modified", "current"])
        self.assertEqual(calls, 2)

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
        revoke_procedure(self.conn, procedure.id, "operator added file")
        self.conn.commit()
        with self.assertRaisesRegex(ProcedureError, "modified procedure directory"):
            retire_installed_procedure(self.conn, installed)
        self.assertEqual(skill.read_bytes(), original)
        self.assertEqual(extra.read_text(encoding="utf-8"), "keep this file\n")
        self.assertTrue(installed.is_dir())


if __name__ == "__main__":
    unittest.main()
