"""Cover abrupt process death and durable replay binding on restart."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from unittest.mock import patch

from _capture_backlog_support import BacklogCase, CONTENT, NAMESPACE, SCRIPTS


class CrashRecoveryContract(BacklogCase):
    def _child(self, source):
        """Run the crash probe inside the parent test runner’s owned job."""
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", source],
            cwd=self.root, env=dict(os.environ), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
            check=False,
        ).returncode

    def test_process_dies_before_first_sidecar_file_is_created(self):
        self._assert_interrupted_schema_restarts(create_database=False)

    def test_process_dies_after_first_sidecar_file_before_schema(self):
        self._assert_interrupted_schema_restarts(create_database=True)

    def _assert_interrupted_schema_restarts(self, create_database):
        op_id = str(uuid.uuid4())
        source = "\n".join((
            "import os, sys",
            f"sys.path.insert(0, {str(SCRIPTS)!r})",
            "from storelib import capture_backlog, cli, write",
            "from storelib.prepared_embedding import VectorPreparationUnavailable",
            "create_file = capture_backlog._create_file",
            "def die_during_creation(path, **options):",
            f"    if {create_database!r}: create_file(path, **options)",
            "    os._exit(76)",
            "capture_backlog._create_file = die_during_creation",
            "def unavailable(*args, **kwargs):",
            "    raise VectorPreparationUnavailable('busy')",
            "write.prepare_embedding = unavailable",
            f"sys.argv = ['store.py', 'add', '--namespace', {NAMESPACE!r}, '--type', 'fact', '--content', {CONTENT!r}, '--capture-mode', 'auto', '--capture-op-id', {op_id!r}, '--json']",
            "cli.main()",
        ))
        self.assertEqual(self._child(source), 76)
        sidecar = next(self.root.glob(".capture-backlog-*"))
        self.assertEqual((sidecar / "queue.sqlite3").exists(), create_database)
        self.assertFalse((sidecar / "queue.ready").exists())
        self.assertEqual(self.status()["counts"]["pending"], 0)
        self.assertFalse((sidecar / "queue.ready").exists(), "status must not initialize custody")
        self.enqueue(op_id, extra=("--no-dedup",))
        self.assertTrue((sidecar / "queue.ready").is_file())
        self.assertEqual(self.status()["counts"]["pending"], 1)
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_visible_readiness_marker_is_resynced_after_first_flush_failure(self):
        from storelib import capture_backlog, write
        from storelib.prepared_embedding import VectorPreparationUnavailable

        op_id = str(uuid.uuid4())
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")), \
             patch.object(capture_backlog.os, "fsync", side_effect=OSError("first readiness flush failed")):
            code, out, err = self.add(op_id)
        self.assertEqual(code, 75, (out, err))
        sidecar = next(self.root.glob(".capture-backlog-*"))
        self.assertTrue((sidecar / "queue.ready").is_file())
        self.assertEqual(self.status()["counts"]["pending"], 0)
        with patch.object(capture_backlog.os, "fsync", wraps=os.fsync) as sync:
            self.enqueue(op_id)
        self.assertEqual(sync.call_count, 1 if os.name == "nt" else 3)
        self.assertEqual(self.status()["counts"]["pending"], 1)
        self.assertEqual(self.rows(), [])

    def test_missing_established_sidecar_is_refused_without_replacing_custody(self):
        self.enqueue(extra=("--no-dedup",))
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        self.assertTrue(queue.with_name("queue.ready").is_file())
        saved = self.root / "saved-queue.sqlite3"
        queue.rename(saved)
        try:
            for command in (("status",), ("replay",)):
                code, out, err = self.run_cli("capture-backlog", *command, "--json")
                self.assertEqual(code, 75, (command, out, err))
            code, out, err = self.add(uuid.uuid4())
            self.assertEqual(code, 75, (out, err))
            self.assertFalse(queue.exists())
            self.assertEqual(self.rows(), [])
        finally:
            saved.rename(queue)
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_process_dies_before_queue_commit_without_receipt_or_pending_row(self):
        op_id = str(uuid.uuid4())
        source = "\n".join((
            "import contextlib, os, sys",
            f"sys.path.insert(0, {str(SCRIPTS)!r})",
            "from storelib import capture_backlog, cli, write",
            "from storelib.prepared_embedding import VectorPreparationUnavailable",
            "@contextlib.contextmanager",
            "def die_before_commit(db):",
            "    db.execute('BEGIN IMMEDIATE')",
            "    yield",
            "    os._exit(72)",
            "capture_backlog._transaction = die_before_commit",
            "def unavailable(*args, **kwargs):",
            "    raise VectorPreparationUnavailable('busy')",
            "write.prepare_embedding = unavailable",
            f"sys.argv = ['store.py', 'add', '--namespace', {NAMESPACE!r}, '--type', 'fact', '--content', {CONTENT!r}, '--capture-mode', 'auto', '--capture-op-id', {op_id!r}, '--json']",
            "cli.main()",
        ))
        self.assertEqual(self._child(source), 72)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["counts"]["pending"], 0)
        self.enqueue(op_id)
        self.assertEqual(self.status()["counts"]["pending"], 1)

    def test_process_dies_after_target_receipt_commit_before_sidecar_ack(self):
        from storelib import capture_backlog

        op_id = self.enqueue(extra=("--no-dedup",))
        source = "\n".join((
            "import os, sys",
            f"sys.path.insert(0, {str(SCRIPTS)!r})",
            "import storelib",
            "from storelib import capture_backlog, cli",
            "storelib._refresh_env_state()",
            "capture_backlog.acknowledge = lambda *args: os._exit(73)",
            "sys.argv = ['store.py', 'capture-backlog', 'replay', '--limit', '1', '--json']",
            "cli.main()",
        ))
        code = self._child(source)
        self.assertEqual(code, 73)

        # Abrupt death leaves a live lease. The committed target operation
        # receipt and effect must both survive independently of that lease.
        rows_after_crash = self.rows()
        self.assertEqual(len(rows_after_crash), 1)
        self.assertEqual(rows_after_crash[0][1], CONTENT)
        self.assertTrue(rows_after_crash[0][2])
        self.assertEqual(self.status()["counts"]["leased"], 1)

        clock = [2000000000.0]
        with patch.object(capture_backlog, "now", side_effect=lambda: clock[0]):
            clock[0] += capture_backlog.LEASE_SECONDS + 1
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(self.rows(), rows_after_crash)
        self.assertEqual(self.status()["counts"]["applied"], 1)

    def test_process_dies_after_queue_receipt_commit_then_restart_replays(self):
        op_id = str(uuid.uuid4())
        source = "\n".join((
            "import os, sys",
            f"sys.path.insert(0, {str(SCRIPTS)!r})",
            "import storelib",
            "from storelib import capture_backlog, cli, write",
            "from storelib.prepared_embedding import VectorPreparationUnavailable",
            "storelib._refresh_env_state()",
            "original = capture_backlog.enqueue",
            "def commit_then_die(*args, **kwargs):",
            "    original(*args, **kwargs)",
            "    os._exit(74)",
            "capture_backlog.enqueue = commit_then_die",
            "write.prepare_embedding = lambda *a, **k: (_ for _ in ()).throw(VectorPreparationUnavailable('busy'))",
            f"sys.argv = ['store.py', 'add', '--namespace', {NAMESPACE!r}, '--type', 'fact', '--content', {CONTENT!r}, '--capture-mode', 'auto', '--capture-op-id', {op_id!r}, '--no-dedup', '--json']",
            "cli.main()",
        ))
        code = self._child(source)
        self.assertEqual(code, 74)
        self.assertEqual(self.rows(), [])
        status = self.status()
        self.assertEqual(status["counts"]["pending"], 1)
        self.assertEqual(status["items"][0]["op_id"], op_id)

        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertTrue(json.loads(out)["ok"])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], CONTENT)
        self.assertTrue(rows[0][2])
        self.assertEqual(self.status()["counts"]["applied"], 1)


    def test_replay_quarantines_pending_on_store_incarnation_change(self):
        from storelib.generation import rotate_incarnation_on_staging

        op_id = self.enqueue()
        # The official replacement path rotates this marker on the staged DB.
        # Change it in place here to isolate the incarnation guard from inode checks.
        self.assertIs(self.status()["items"][0]["target_matches"], True)
        rotate_incarnation_on_staging(self.store)
        item = self.status()["items"][0]
        self.assertEqual(item["op_id"], op_id)
        self.assertIs(item["target_matches"], False)
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["quarantined"], 1)
        self.assertEqual(self.rows(), [])
        item = self.status()["items"][0]
        self.assertEqual(item["op_id"], op_id)
        self.assertEqual(item["error_code"], "terminal")
        code, out, err = self.run_cli("capture-backlog", "retry", "--op-id", op_id)
        self.assertNotEqual(code, 0, (out, err))
        self.assertEqual(self.status()["counts"]["quarantined"], 1)

    def test_replay_quarantines_malformed_payload_without_exposing_it(self):
        op_id = self.enqueue()
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        sentinel = "broken private pending payload"
        with closing(sqlite3.connect(queue)) as conn:
            conn.execute("UPDATE captures SET payload=? WHERE op_id=?", (sentinel, op_id))
            conn.commit()
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["quarantined"], 1)
        self.assertNotIn(sentinel, out + err)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.status()["items"][0]["op_id"], op_id)


if __name__ == "__main__":
    import unittest
    unittest.main()
