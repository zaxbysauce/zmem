"""Check CAPTURE sidecar custody through real SQLite locks and file permissions."""
import _store_guard  # noqa: F401  (issue #244 isolation guard)
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import sqlite3
from pathlib import Path
import subprocess
from threading import Barrier, Event
import unittest
from unittest.mock import patch
import uuid

from _capture_backlog_support import BacklogCase, NAMESPACE, VectorPreparationUnavailable, write
import storelib
from storelib import capture_backlog, capture_write
from storelib.schema import connect_path


class BacklogRuntimeContract(BacklogCase):
    def test_lookup_waits_for_first_sidecar_schema(self):
        self._check_first_open_race(pause_before_lock=False)

    def test_lookup_retries_when_it_wins_the_new_owner_lock(self):
        self._check_first_open_race(pause_before_lock=True)

    def test_second_producer_retries_when_it_wins_the_new_owner_lock(self):
        self._check_first_open_race(pause_before_lock=True, second_producer=True)

    def _check_first_open_race(self, pause_before_lock, second_producer=False):
        op_id = str(uuid.uuid4())
        contender_id = str(uuid.uuid4()) if second_producer else op_id
        payload = {"content": "First admission must initialize custody before readers enter."}
        overlapping_writer = Event()
        reader_progress = Event()
        create_file = capture_backlog._create_file
        enter = capture_backlog.RuntimeDirectory.__enter__
        exit_runtime = capture_backlog.RuntimeDirectory.__exit__

        def pause_writer():
            overlapping_writer.set()
            self.assertTrue(reader_progress.wait(5), "reader did not attempt to open the sidecar")

        def hold_first_open(path, **kwargs):
            create_file(path, **kwargs)
            if not pause_before_lock and path.name == "queue.sqlite3":
                pause_writer()

        def observe_lock(runtime):
            if pause_before_lock and runtime.create and not overlapping_writer.is_set():
                # Simulate the writer publishing the owner.lock file before
                # its exclusive lock call. The reader can acquire the byte lock.
                enter(runtime)
                exit_runtime(runtime, None, None, None)
                pause_writer()
            try:
                return enter(runtime)
            except OSError:
                if overlapping_writer.is_set():
                    reader_progress.set()
                raise

        def observe_exit(runtime, *args):
            exit_runtime(runtime, *args)
            if overlapping_writer.is_set():
                reader_progress.set()

        def enqueue():
            with closing(connect_path(self.store)) as conn:
                capture_backlog.enqueue(conn, op_id, payload)

        def contend():
            try:
                with closing(connect_path(self.store)) as conn:
                    if second_producer:
                        capture_backlog.enqueue(conn, contender_id, payload)
                    return capture_backlog.lookup(conn, contender_id, payload)
            finally:
                reader_progress.set()

        with (
            patch.object(capture_backlog, "_create_file", side_effect=hold_first_open),
            patch.object(capture_backlog.RuntimeDirectory, "__enter__", observe_lock),
            patch.object(capture_backlog.RuntimeDirectory, "__exit__", observe_exit),
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            writer = workers.submit(enqueue)
            self.assertTrue(overlapping_writer.wait(5), "first writer did not reach the barrier")
            reader = workers.submit(contend)
            writer.result(timeout=5)
            self.assertEqual(reader.result(timeout=5), "pending")
        self.assertEqual(self.status()["counts"]["pending"], 2 if second_producer else 1)

    def test_parallel_automatic_admissions_while_target_writer_is_locked(self):
        count = 16
        start = Barrier(count, timeout=10)
        identities = [str(uuid.uuid4()) for _ in range(count)]

        def submit(index, op_id):
            with closing(connect_path(self.store)) as conn:
                start.wait()
                # A busy sidecar can refuse one delivery without taking custody.
                # The producer retries the same operation while the target stays locked.
                for attempt in range(5):
                    try:
                        write.add_memory(
                            conn, namespace=NAMESPACE, type_="fact",
                            content=f"Station {index} has a dedicated relay.",
                            capture_mode="auto", _capture_op_id=op_id,
                        )
                    except capture_write.QueuedCapture as queued:
                        return queued.op_id
                    except capture_write.AdmissionUnavailable:
                        if attempt == 4:
                            raise
                    else:
                        self.fail("embedding failure must admit to the sidecar")

        with closing(connect_path(self.store)) as target:
            target.execute("BEGIN IMMEDIATE")
            with patch.object(write, "prepare_embedding",
                              side_effect=VectorPreparationUnavailable("busy")), \
                 ThreadPoolExecutor(max_workers=count) as workers:
                receipts = list(workers.map(submit, range(count), identities, timeout=15))
            self.assertEqual(target.execute("SELECT COUNT(*) FROM memory").fetchone()[0], 0)
            target.rollback()

        self.assertEqual(receipts, identities)
        self.assertEqual(self.status()["counts"]["pending"], count)

    def test_conflicting_payload_cannot_queue_after_direct_commit(self):
        op_id = str(uuid.uuid4())
        preparing = Event()
        committed = Event()
        normal_prepare = write.prepare_embedding

        def prepare(conn, content, **kwargs):
            if content == "Claim B was produced by a different event.":
                preparing.set()
                if not committed.wait(10):
                    raise AssertionError("direct writer did not commit")
                raise VectorPreparationUnavailable("busy")
            return normal_prepare(conn, content, **kwargs)

        def write_intent(content):
            with closing(connect_path(self.store)) as conn:
                return write.add_memory(
                    conn, namespace=NAMESPACE, type_="fact", capture_mode="auto",
                    content=content, _capture_op_id=op_id,
                )

        with patch.object(write, "prepare_embedding", side_effect=prepare), \
             ThreadPoolExecutor(max_workers=1) as worker:
            delayed = worker.submit(write_intent, "Claim B was produced by a different event.")
            try:
                self.assertTrue(preparing.wait(10))
                stored = write_intent("Claim A owns this source event.")
            finally:
                committed.set()
            with self.assertRaisesRegex(capture_backlog.BacklogError, "different payload"):
                delayed.result(timeout=10)

        self.assertEqual(self.rows()[0][0], str(stored))
        self.assertEqual(self.status()["counts"]["pending"], 0)
        self.assertEqual(len(self.rows()), 1)

    def test_conflicting_direct_effect_cannot_overtake_committed_custody(self):
        op_id = str(uuid.uuid4())
        preparing = Event()
        admitted = Event()
        normal_prepare = write.prepare_embedding

        def prepare(conn, content, **kwargs):
            if content == "Claim A is already in durable custody.":
                raise VectorPreparationUnavailable("busy")
            preparing.set()
            if not admitted.wait(10):
                raise AssertionError("sidecar did not commit")
            return normal_prepare(conn, content, **kwargs)

        def write_intent(content):
            with closing(connect_path(self.store)) as conn:
                return write.add_memory(
                    conn, namespace=NAMESPACE, type_="fact", capture_mode="auto",
                    content=content, _capture_op_id=op_id,
                )

        with patch.object(write, "prepare_embedding", side_effect=prepare), \
             ThreadPoolExecutor(max_workers=1) as worker:
            delayed = worker.submit(write_intent, "Claim B arrived with the same identifier.")
            try:
                self.assertTrue(preparing.wait(10))
                with self.assertRaises(capture_write.QueuedCapture):
                    write_intent("Claim A is already in durable custody.")
            finally:
                admitted.set()
            with self.assertRaisesRegex(capture_backlog.BacklogError, "identity conflict"):
                delayed.result(timeout=10)

        self.assertEqual(self.rows(), [])
        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual([row[1] for row in self.rows()],
                         ["Claim A is already in durable custody."])

    def test_pinned_wal_refuses_admission_without_losing_pending_rows(self):
        first = self.enqueue(content="First durable capture remains pending.")
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        wal = Path(str(queue) + "-wal")

        # Keep a real readonly WAL snapshot open while a second write commits.
        reader = sqlite3.connect(queue.as_uri() + "?mode=ro", uri=True)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM captures").fetchone()
            with patch.object(capture_backlog, "WAL_CHECKPOINT_BYTES", 1 << 30):
                second = self.enqueue(content="Second durable capture extends the WAL.")
            self.assertGreater(wal.stat().st_size, 1)
            before = wal.stat().st_size

            blocked = str(uuid.uuid4())
            with patch.object(capture_backlog, "WAL_CHECKPOINT_BYTES", 1), \
                 patch.object(write, "prepare_embedding",
                              side_effect=VectorPreparationUnavailable("busy")):
                code, out, _ = self.add(blocked, "Pinned checkpoint must refuse this capture.")
            self.assertEqual(code, 75)
            self.assertEqual(out, "", "refused admission must not print a receipt")
            with patch.object(capture_backlog, "WAL_CHECKPOINT_BYTES", 1):
                code, out, err = self.add(str(uuid.uuid4()), "A healthy write does not need to grow the sidecar WAL.")
            self.assertEqual(code, 0, (out, err))
            self.assertEqual(json.loads(out)["result"], "stored")
            self.assertEqual(wal.stat().st_size, before)
            self.assertEqual(self.status()["counts"]["pending"], 2)
            self.assertEqual({item["op_id"] for item in self.status()["items"]},
                             {first, second})
        finally:
            reader.rollback()
            reader.close()

        # Once the reader releases its snapshot, the same bounded maintenance
        # path can checkpoint and accept a new item.
        with patch.object(capture_backlog, "WAL_CHECKPOINT_BYTES", 1):
            recovered = self.enqueue(content="Admission recovers after reader closes.")
        self.assertEqual(self.status()["counts"]["pending"], 3)
        self.assertEqual({item["op_id"] for item in self.status()["items"]},
                         {first, second, recovered})

    def test_keyed_add_without_local_model_stores_without_vector_or_queueing(self):
        missing_models = self.root / "models-that-do-not-exist"
        lexical_store = self.root / "lexical.sqlite"
        env = {
            "ZMEM_STORE": str(lexical_store),
            "ZMEM_MODELS_DIR": str(missing_models),
            "ZMEM_EMBED_PROFILE": "minilm",
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "ZMEM_WRITE_EMBEDDING_WORKER": "0",
        }
        op_id = str(uuid.uuid4())
        try:
            with patch.dict(os.environ, env), patch.object(self, "store", lexical_store):
                storelib._refresh_env_state()
                code, out, err = self.run_cli("init")
                self.assertEqual(code, 0, (out, err))
                code, out, err = self.add(op_id, "Keyed text stores despite absent local model.")
                self.assertEqual(code, 0, (out, err))
                ack = json.loads(out)
                self.assertTrue(ack.get("ok"), ack)
                self.assertEqual(ack.get("result"), "stored")
                memory_id = ack.get("id")
                self.assertTrue(memory_id)
                self.assertEqual(self.rows()[0][0], memory_id)
                self.assertEqual(self.rows()[0][2], "", "no embedding model should be recorded")
                with closing(connect_path(lexical_store)) as conn:
                    vector_table = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
                    ).fetchone()
                    if vector_table is not None:
                        vector_count = conn.execute(
                            "SELECT count(*) FROM memory_vec WHERE memory_id=?", (memory_id,)
                        ).fetchone()[0]
                        self.assertEqual(vector_count, 0, "no vector should be recorded")
                self.assertEqual(self.status()["counts"]["pending"], 0)
        finally:
            storelib._refresh_env_state()

    def test_stale_embedding_remains_pending_and_reprepares(self):
        from storelib.prepared_embedding import PreparedEmbedding, StalePreparedEmbedding

        op_id = self.enqueue(content="A profile switch requires preparing this capture again.")
        with patch.object(
            PreparedEmbedding, "vector_for",
            side_effect=StalePreparedEmbedding("embedding identity changed"),
        ) as stale:
            code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        stale.assert_called_once()
        self.assertEqual(json.loads(out)["deferred"], 1)
        status = self.status()
        self.assertEqual(status["items"][0]["op_id"], op_id)
        self.assertEqual(status["counts"]["pending"], 1)
        self.assertEqual(status["counts"]["quarantined"], 0)
        self.assertEqual(self.rows(), [])

        code, out, err = self.replay()
        self.assertEqual(code, 0, (out, err))
        self.assertEqual(json.loads(out)["applied"], 1)
        self.assertEqual(len(self.rows()), 1)

    def test_existing_hard_linked_queue_is_refused(self):
        op_id = self.enqueue()
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        alias = self.root / "queue-alias"
        os.link(queue, alias)
        try:
            code, out, err = self.run_cli("capture-backlog", "status", "--json")
            self.assertEqual(code, 75, (out, err))
            self.assertEqual(out, "")
        finally:
            alias.unlink()
        self.assertEqual(self.status()["items"][0]["op_id"], op_id)

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_group_readable_queue_is_refused_without_losing_custody(self):
        op_id = self.enqueue()
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        queue.chmod(0o640)
        try:
            code, out, err = self.run_cli("capture-backlog", "status", "--json")
            self.assertEqual(code, 75, (out, err))
            self.assertEqual(out, "")
            self.assertIn("capture_backlog_unavailable", err)
        finally:
            queue.chmod(0o600)
        self.assertEqual(self.status()["items"][0]["op_id"], op_id)

    @unittest.skipUnless(os.name == "nt", "Windows DACLs")
    def test_existing_queue_with_additional_reader_is_refused(self):
        op_id = self.enqueue()
        self.assertEqual(self.status()["items"][0]["op_id"], op_id)
        queue = next(self.root.glob(".capture-backlog-*/queue.sqlite3"))
        icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        subprocess.run(
            [str(icacls), str(queue), "/grant", "*S-1-1-0:(R)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=10,
        )
        code, out, err = self.run_cli("capture-backlog", "status", "--json")
        self.assertEqual(code, 75, (out, err))
        self.assertEqual(out, "")
        self.assertIn("capture_backlog_unavailable", err)


if __name__ == "__main__":
    unittest.main()
