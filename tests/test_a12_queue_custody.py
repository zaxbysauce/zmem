"""Additional durable custody edge checks for issue #761."""
import _store_guard  # noqa: F401 (issue #244 isolation guard)

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import doctor
import host
from fleet import broker, opqueue


class QueueCustodyEdgesTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="zmem-a12-custody-")
        self.addCleanup(scratch.cleanup)
        # Broker paths retain configured spelling, while queue custody resolves it.
        self.root = Path(scratch.name).resolve(strict=True)
        self.env = {
            "ZMEM_STORE": str(self.root / "store.sqlite"),
            "ZMEM_DATA": str(self.root / "data"),
            "ZMEM_OPQUEUE_MAX_AGE_DAYS": "7",
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        }
        self.queue = opqueue.queue_path("local", self.env)

    def enqueue(self, content, env=None):
        source = self.env if env is None else env
        return opqueue.enqueue(
            "local", "capture",
            {"content": content, "type": "fact", "namespace": "user:global"},
            env=source)

    def age_rows(self, op_ids, env=None):
        source = self.env if env is None else env
        path = opqueue.queue_path("local", source)
        rows = [json.loads(line) for line in path.read_text(
            encoding="utf-8").splitlines() if line.strip()]
        for row in rows:
            if row.get("op_id") in op_ids:
                row["enqueued_at"] = time.time() - 8 * 86400.0
        path.write_text("".join(json.dumps(row) + "\n" for row in rows),
                        encoding="utf-8")
        return path

    def test_torn_journal_rewrite_uses_native_file_sync_and_preserves_tail(self):
        old = self.enqueue("expired queue row")
        queue = opqueue.queue_path("local", self.env)
        queue.write_bytes(
            (json.dumps({**old, "enqueued_at": time.time() - 8 * 86400.0})
             + "\n").encode("utf-8") + b'{"op_id":"queue-torn')
        journal = opqueue.expired_journal_path("local", self.env)
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(
            (json.dumps({"op_id": old["op_id"], "status": "expired"})
             + "\n").encode("utf-8") + b'{"op_id":"journal-torn')

        events = []
        opened_paths = {}
        parent_target = [None]
        real_open = Path.open
        real_fsync = os.fsync
        real_replace = os.replace
        real_parent_sync = opqueue._sync_parent_directory
        projected = {}

        def tracked_open(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if (path.parent == journal.parent
                    and (path.name.startswith(journal.name + ".tmp.")
                         or path.name.startswith(queue.name + ".tmp."))):
                opened_paths[handle.fileno()] = path
            return handle

        def tracked_fsync(fd):
            mode = os.fstat(fd).st_mode
            if stat.S_ISDIR(mode):
                events.append(("directory-fsync", parent_target[0]))
            else:
                events.append(("file-fsync", opened_paths.get(fd)))
            return real_fsync(fd)

        def tracked_replace(source, destination):
            events.append(("replace", Path(destination)))
            return real_replace(source, destination)

        def tracked_parent_sync(path):
            events.append(("parent-sync", Path(path)))
            parent_target[0] = Path(path)
            try:
                return real_parent_sync(path)
            finally:
                parent_target[0] = None

        real_size_check = opqueue._check_queue_size

        def tracked_size_check(path, projected_bytes, max_bytes):
            projected[Path(path)] = projected_bytes
            return real_size_check(path, projected_bytes, max_bytes)

        with (
            mock.patch.object(Path, "open", tracked_open),
            mock.patch.object(opqueue.os, "fsync", side_effect=tracked_fsync),
            mock.patch.object(opqueue.os, "replace", side_effect=tracked_replace),
            mock.patch.object(opqueue, "_sync_parent_directory",
                              side_effect=tracked_parent_sync),
            mock.patch.object(opqueue, "_check_queue_size",
                              side_effect=tracked_size_check),
        ):
            new = self.enqueue("live queue row")

        journal_rows = opqueue.read_journal(journal, self.env)
        self.assertEqual([row["op_id"] for row in journal_rows],
                         [old["op_id"]])
        self.assertTrue(journal.read_bytes().endswith(b'{"op_id":"journal-torn'))
        self.assertTrue(queue.read_bytes().endswith(b'{"op_id":"queue-torn'))
        self.assertIn(new["op_id"], {row.get("op_id") for row in
                                     opqueue.pending("local", self.env)})
        self.assertEqual(projected[journal], journal.stat().st_size)
        self.assertEqual(projected[queue], queue.stat().st_size)

        journal_file_sync = next(
            i for i, event in enumerate(events)
            if event == ("file-fsync", journal.with_name(
                journal.name + ".tmp.rewrite")))
        journal_replace = events.index(("replace", journal))
        queue_file_sync = next(
            i for i, event in enumerate(events)
            if event[0] == "file-fsync" and event[1] is not None
            and event[1].name.startswith(queue.name + ".tmp."))
        queue_replace = events.index(("replace", queue))
        self.assertLess(journal_file_sync, journal_replace)
        self.assertLess(queue_file_sync, queue_replace)
        self.assertLess(journal_replace, queue_file_sync)
        if os.name != "nt" and hasattr(os, "O_DIRECTORY"):
            journal_parent = events.index(("parent-sync", journal))
            self.assertLess(journal_replace, journal_parent)
            self.assertLess(journal_parent, queue_file_sync)
            self.assertIn(("directory-fsync", journal), events)

    def test_refusal_archive_is_private_and_keeps_live_preview(self):
        known = self.enqueue("known refusal body")
        unknown = self.enqueue("unknown refusal body")
        sentinel = "PRIVATE-HUB-DETAIL-761"
        opqueue.mark_receipts("local", [
            {"op_id": known["op_id"], "status": "rejected",
             "error": "namespace_not_allowed", "detail": sentinel},
            {"op_id": unknown["op_id"], "status": "rejected",
             "error": sentinel, "message": sentinel},
        ], self.env)
        self.age_rows({known["op_id"], unknown["op_id"]})
        self.enqueue("retained pending row")

        archive = opqueue.refused_journal_path("local", self.env)
        rows = opqueue.read_journal(archive, self.env)
        by_id = {row["op_id"]: row for row in rows}
        self.assertEqual(by_id[known["op_id"]]["error"], "namespace_not_allowed")
        self.assertEqual(by_id[unknown["op_id"]]["error"], "operation_rejected")
        archive_text = archive.read_text(encoding="utf-8")
        self.assertNotIn(sentinel, archive_text)
        self.assertNotIn("args", by_id[known["op_id"]])
        self.assertNotIn("receipt", by_id[known["op_id"]])

        live = self.enqueue("LIVE_SAFE_PREVIEW_761")
        opqueue.mark_receipts("local", [{
            "op_id": live["op_id"], "status": "rejected",
            "error": "namespace_not_allowed", "detail": sentinel,
        }], self.env)
        with mock.patch.dict(os.environ, self.env, clear=True):
            report = doctor._check_fleet_op_queue(Path(self.env["ZMEM_STORE"]))
        report_text = json.dumps(report)
        self.assertIn("LIVE_SAFE_PREVIEW_761", report_text)
        self.assertNotIn(sentinel, report_text)

    def test_refusal_archive_capacity_preserves_queue(self):
        env = {**self.env, "ZMEM_OPQUEUE_REFUSED_MAX_BYTES": "1"}
        refused = self.enqueue("capacity refusal body", env=env)
        opqueue.mark_receipts("local", [{
            "op_id": refused["op_id"], "status": "rejected",
            "error": "namespace_not_allowed",
        }], env)
        queue = opqueue.queue_path("local", env)
        self.age_rows({refused["op_id"]}, env)
        before = queue.read_bytes()

        with self.assertRaises(opqueue.QueueOverflowError):
            self.enqueue("must not prune refusal", env=env)

        self.assertEqual(queue.read_bytes(), before)
        self.assertFalse(opqueue.refused_journal_path("local", env).exists())

    def _aged_refusal(self, env):
        """One refused operation that the next enqueue must archive."""
        refused = self.enqueue("refused body", env=env)
        opqueue.mark_receipts("local", [{
            "op_id": refused["op_id"], "status": "rejected",
            "error": "namespace_not_allowed"}], env)
        self.age_rows({refused["op_id"]}, env)
        return refused["op_id"]

    def _overflow_message(self, env):
        with self.assertRaises(opqueue.QueueOverflowError) as caught:
            self.enqueue("new work", env=env)
        return str(caught.exception)

    def test_the_named_command_frees_a_full_refusal_archive(self):
        # Issue #768 criterion 6. A blank in the path needs quotes.
        env = {**self.env, "ZMEM_STORE": str(self.root / "a folder" / "store.sqlite")}
        journal = opqueue.refused_journal_path("local", env)
        journal.parent.mkdir(parents=True)
        for state in ("full", "over the limit", "torn last line"):
            with self.subTest(state=state):
                before = json.dumps({"op_id": "old " + state, "status": "rejected",
                                     "pad": "p" * 400}).encode("ascii") + b"\n"
                if state == "torn last line":
                    before += b'{"op_id": "torn'
                journal.write_bytes(before)
                env["ZMEM_OPQUEUE_REFUSED_MAX_BYTES"] = str(
                    len(before) - (state == "over the limit"))
                refused = self._aged_refusal(env)
                message = self._overflow_message(env)
                command = re.search(r"run: (.+)$", message)
                self.assertIsNotNone(command, message)
                subprocess.run(command[1], shell=True, check=True, timeout=60,
                               capture_output=True)
                self.assertFalse(journal.exists())
                self.assertEqual(self.enqueue("new work", env=env)["status"],
                                 "pending")
                self.assertEqual([row["op_id"] for row in opqueue.read_journal(
                    journal, env)], [refused])
                moved = [path for path in journal.parent.iterdir()
                         if path.is_file() and path.read_bytes() == before]
                self.assertEqual(len(moved), 1, "no archived record is lost")
                # Doctor and cutover read each *.jsonl file here as a queue.
                self.assertNotEqual(moved[0].suffix, ".jsonl")

    def test_the_named_limit_admits_refusals_that_need_more_room(self):
        # Moving the archive cannot help: these records alone pass the limit.
        env = {**self.env, "ZMEM_OPQUEUE_REFUSED_MAX_BYTES": "1"}
        refused = self._aged_refusal(env)
        message = self._overflow_message(env)
        self.assertNotIn("run:", message)
        limit = re.search(r"ZMEM_OPQUEUE_REFUSED_MAX_BYTES=(\d+)", message)
        self.assertIsNotNone(limit, message)
        env["ZMEM_OPQUEUE_REFUSED_MAX_BYTES"] = limit[1]
        self.enqueue("new work", env=env)
        self.assertEqual([row["op_id"] for row in opqueue.read_journal(
            opqueue.refused_journal_path("local", env), env)], [refused])

    def test_a_windows_path_that_a_shell_expands_gets_no_command(self):
        # cmd expands %NAME%; PowerShell expands $NAME, ` and [x].
        record = {"op_id": "new", "status": "rejected", "refused_at": 1.0}
        for name in ("plain folder", "a%TEMP%b", "a$HOME", "a`n", "a!b!", "a[b]"):
            with self.subTest(name):
                journal = self.root / name / "ops-local.refused.jsonl"
                journal.parent.mkdir()
                journal.write_text('{"op_id": "old"}\n' + "x" * 200, encoding="utf-8")
                with (mock.patch.object(opqueue.os, "name", "nt"),
                      self.assertRaises(opqueue.QueueOverflowError) as caught):
                    opqueue._archive_refusals(journal, [record], 200)
                message = str(caught.exception)
                self.assertIn(str(journal), message)
                self.assertRegex(message, r"\.old")
                if name == "plain folder":
                    self.assertIn(f'run: move "{journal}" "', message)
                else:
                    self.assertNotIn("run:", message)
                    self.assertIn(f"rename {journal} to ", message)

    def test_late_terminal_receipt_clears_only_its_known_expiry(self):
        old = self.enqueue("will be expired")
        self.age_rows({old["op_id"]})
        current = self.enqueue("still held in queue")
        self.assertEqual(opqueue.expired_total("local", self.env), 1)

        with mock.patch.object(opqueue, "read_journal",
                               side_effect=PermissionError("synthetic unreadable")):
            self.assertIsNone(opqueue.expired_total("local", self.env))

        opqueue.mark_receipts("local", [{
            "op_id": "unknown-late-id", "status": "committed",
        }], self.env)
        opqueue.mark_receipts("local", [{
            "op_id": old["op_id"], "status": "rejected",
            "error": "vector_preparation_retry",
        }], self.env)
        self.assertEqual(opqueue.expired_total("local", self.env), 1)

        opqueue.mark_receipts("local", [{
            "op_id": old["op_id"], "status": "committed",
        }], self.env)
        self.assertEqual(opqueue.expired_total("local", self.env), 0)
        self.assertNotIn(old["op_id"], {
            row.get("op_id") for row in opqueue.read_journal(
                opqueue.expired_journal_path("local", self.env), self.env)})
        self.assertIn(current["op_id"], {
            row["op_id"] for row in opqueue.pending("local", self.env)})

    def test_terminal_prune_retries_a_visible_journal_removal(self):
        recovered = self.enqueue("will be delivered")
        journal = opqueue.expired_journal_path("local", self.env)
        journal.write_text(json.dumps({**recovered, "status": "expired"}) + "\n",
                           encoding="utf-8")
        opqueue.mark_receipts("local", [{
            "op_id": recovered["op_id"], "status": "committed",
        }], self.env)
        self.age_rows({recovered["op_id"]})
        before = self.queue.read_bytes()
        native_parent_sync = opqueue._sync_parent_directory

        def fail_journal_parent(path):
            if path == journal:
                raise OSError("synthetic removal directory sync failure")
            native_parent_sync(path)

        with mock.patch.object(opqueue, "_sync_parent_directory",
                               side_effect=fail_journal_parent):
            with self.assertRaisesRegex(OSError, "removal directory sync"):
                self.enqueue("terminal prune cannot settle")
        self.assertEqual(self.queue.read_bytes(), before)
        self.assertEqual(opqueue.read_journal(journal, self.env), [])

        with mock.patch.object(opqueue.os, "replace", wraps=os.replace) as replace:
            self.enqueue("terminal prune now durable")
        self.assertEqual([call.args[1] for call in replace.call_args_list],
                         [journal, self.queue])
        self.assertEqual(opqueue.expired_total("local", self.env), 0)

    def test_late_receipt_retries_a_visible_journal_removal(self):
        expired = self.enqueue("will be sent before prune")
        self.age_rows({expired["op_id"]})
        self.enqueue("prune while an ordinary delivery is in flight")
        journal = opqueue.expired_journal_path("local", self.env)
        receipt = {"op_id": expired["op_id"], "status": "committed"}
        before = self.queue.read_bytes()

        with mock.patch.object(opqueue, "_sync_parent_directory",
                               side_effect=OSError("synthetic late receipt sync failure")):
            with self.assertRaisesRegex(OSError, "late receipt sync"):
                opqueue.mark_receipts("local", [receipt], self.env)
        self.assertEqual(self.queue.read_bytes(), before)
        self.assertEqual(opqueue.read_journal(journal, self.env), [])

        with mock.patch.object(opqueue.os, "replace", wraps=os.replace) as replace:
            opqueue.mark_receipts("local", [receipt], self.env)
        self.assertEqual([call.args[1] for call in replace.call_args_list], [journal])
        self.assertEqual(opqueue.expired_total("local", self.env), 0)

    def test_broker_noop_expired_cutoff_and_safe_expiry_logs(self):
        logs = []
        with (
            mock.patch.object(broker, "_remaining_ms", return_value=250),
            mock.patch.object(broker, "_log_record", side_effect=logs.append),
            mock.patch.object(opqueue, "flush") as flush,
        ):
            broker._flush_queue(object(), self.env, time.monotonic())
        self.assertEqual(flush.call_count, 0)
        self.assertEqual(logs, [])

        expired = self.enqueue("expired before broker no-op")
        self.age_rows({expired["op_id"]})
        terminal = self.enqueue("terminal before broker no-op")
        opqueue.mark_receipts("local", [{
            "op_id": terminal["op_id"], "status": "committed",
        }], self.env)
        logs.clear()
        with (
            mock.patch.object(broker, "_remaining_ms", return_value=250),
            mock.patch.object(broker, "_log_record", side_effect=logs.append),
            mock.patch.object(opqueue, "flush") as flush,
        ):
            broker._flush_queue(object(), self.env, time.monotonic())
        self.assertEqual(flush.call_count, 0)
        self.assertEqual(logs, [])

        with (
            mock.patch.object(broker, "_remaining_ms", return_value=250),
            mock.patch.object(broker, "_log_record", side_effect=logs.append),
            mock.patch.object(opqueue, "expired_total", return_value=None),
        ):
            broker._flush_queue(object(), self.env, time.monotonic())
        self.assertEqual([row["expired_total"] for row in logs], ["unknown"])
        logs.clear()

        queued = self.enqueue("held through expired cutoff")
        with (
            mock.patch.object(broker, "_remaining_ms", return_value=250),
            mock.patch.object(broker, "_log_record", side_effect=logs.append),
            mock.patch.object(opqueue, "flush", return_value={"ok": True, "expired_total": 1}) as flush,
        ):
            broker._flush_queue(object(), self.env, time.monotonic())
        flush.assert_called_once()
        self.assertEqual([row["expired_total"] for row in logs], [1])
        before = self.queue.read_bytes()
        pending_ids = {row["op_id"] for row in opqueue.pending("local", self.env)}
        positive_logs = [dict(record) for record in logs]
        cutoff_logs = []
        with (
            mock.patch.object(broker, "_remaining_ms", return_value=0),
            mock.patch.object(broker, "_log_record", side_effect=cutoff_logs.append),
            mock.patch.object(opqueue, "flush") as flush,
        ):
            broker._flush_queue(object(), self.env, time.monotonic() - 1)
        self.assertEqual(flush.call_count, 0)
        self.assertEqual(cutoff_logs, [])
        self.assertEqual(logs, positive_logs)
        self.assertEqual(self.queue.read_bytes(), before)
        self.assertIn(queued["op_id"], pending_ids)
        self.assertEqual({row["op_id"] for row in opqueue.pending("local", self.env)},
                         pending_ids)

        no_chunk_logs = []
        with (
            mock.patch.object(broker, "_remaining_ms", return_value=250),
            mock.patch.object(broker, "_log_record", side_effect=no_chunk_logs.append),
            mock.patch.object(opqueue, "flush", return_value=None) as flush,
        ):
            broker._flush_queue(object(), self.env, time.monotonic())
        flush.assert_called_once()
        self.assertEqual(no_chunk_logs, [], "BROKER_NO_CHUNK_REPEATED_HISTORY")
        self.assertEqual(self.queue.read_bytes(), before)

        sentinel = "PRIVATE-BROKER-PAYLOAD-761"
        for result, expected in (
            ({"ok": True, "expired_total": 3, "detail": sentinel}, 3),
            ({"ok": False, "error": "namespace_not_allowed",
              "expired_total": 4, "detail": sentinel}, 4),
        ):
            logs.clear()
            with (
                mock.patch.object(broker, "_remaining_ms", return_value=250),
                mock.patch.object(broker, "_log_record", side_effect=logs.append),
                mock.patch.object(opqueue, "flush", return_value=result),
            ):
                broker._flush_queue(object(), self.env, time.monotonic())
            self.assertEqual(len(logs), 1)
            self.assertEqual(logs[0].get("expired_total"), expected)
            self.assertNotIn(sentinel, json.dumps(logs))

    def test_data_directory_priority_core_log_and_legacy_queue_custody(self):
        configured = {
            "ZMEM_DATA": self.root / "zmem-data",
            "CLAUDE_PLUGIN_DATA": self.root / "claude-data",
            "ZCODE_PLUGIN_DATA": self.root / "zcode-data",
        }
        ordered = ("ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")
        for index, key in enumerate(ordered):
            env = {**self.env, "ZMEM_STORE": str(self.root / "custom.sqlite")}
            env.update({name: str(path) for name, path in configured.items()})
            for higher in ordered[:index]:
                env.pop(higher)
            expected = configured[key].resolve()
            self.assertEqual(host.configured_data_dir(env), expected)
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(broker._data_dir(), expected)
                core, revision = broker._tier0_cache_paths()
                self.assertEqual(core, expected / "broker" / "core.md")
                self.assertEqual(revision,
                                 expected / "broker" / "core.md.revision")
                broker._log_record({"event": "synthetic-path-check"})
                log_path = expected / broker._BROKER_LOG_NAME
                self.assertTrue(log_path.is_file())

        fallback_store = self.root / "fallback" / "custom.sqlite"
        fallback_env = {"ZMEM_STORE": str(fallback_store)}
        self.assertIsNone(host.configured_data_dir(fallback_env))
        with mock.patch.dict(os.environ, fallback_env, clear=True):
            self.assertEqual(broker._data_dir(), fallback_store.parent.resolve())

        exact = self.root / "exact-match"
        exact_env = {
            "ZMEM_STORE": str(exact / "store.sqlite"),
            "ZMEM_DATA": str(exact),
        }
        self.assertEqual(opqueue.queue_dir(exact_env), exact / "queue")
        self.assertEqual(opqueue.legacy_queue_dirs(exact_env), ())

        holding_data = self.root / "holding-data"
        custom_store = self.root / "custom-store" / "other.sqlite"
        holding_queue = holding_data / "queue"
        holding_queue.mkdir(parents=True)
        held_path = holding_queue / "ops-local.jsonl"
        held_bytes = b'{"op_id":"synthetic-holding-row"}\n'
        held_path.write_bytes(held_bytes)
        holding_env = {
            "ZMEM_STORE": str(custom_store),
            "ZMEM_DATA": str(holding_data),
        }
        active_queue = opqueue.queue_dir(holding_env)
        self.assertNotEqual(active_queue, holding_queue)
        self.assertIn(holding_queue.resolve(), opqueue.legacy_queue_dirs(holding_env))
        self.assertEqual(held_path.read_bytes(), held_bytes)

    def test_blocked_outcome_archives_before_stale_expiry_removal(self):
        row = self.enqueue("private blocked operation")
        pending = self.enqueue("different pending operation")
        self.age_rows({row["op_id"]})
        expiry = opqueue.expired_journal_path("local", self.env)
        refusal = opqueue.refused_journal_path("local", self.env)
        real_replace = os.replace

        def fail_queue_replace(source, target):
            if Path(target) == self.queue:
                raise OSError("queue rewrite failed")
            return real_replace(source, target)

        with mock.patch.object(opqueue.os, "replace", side_effect=fail_queue_replace):
            with self.assertRaisesRegex(OSError, "queue rewrite failed"):
                self.enqueue("prune attempt")
        opqueue.mark_receipts("local", [{
            "op_id": row["op_id"], "status": "blocked", "error": "dependency_not_committed",
        }], self.env)
        self.age_rows({pending["op_id"]})
        before = self.queue.read_bytes()
        expiry_before = expiry.read_bytes()
        with mock.patch.dict(os.environ, self.env, clear=True):
            live = doctor._check_fleet_op_queue(self.root / "store.sqlite")["details"]
        self.assertEqual(live["refused"], 1)
        with self.assertRaises(opqueue.QueueOverflowError):
            self.enqueue("archive must fit", {**self.env, "ZMEM_OPQUEUE_REFUSED_MAX_BYTES": "1"})
        self.assertEqual(self.queue.read_bytes(), before)
        self.assertEqual(expiry.read_bytes(), expiry_before, "MIXED_REFUSAL_FAILURE_CHANGED_EXPIRY")
        self.assertEqual([entry["op_id"] for entry in opqueue.read_journal(expiry, self.env)],
                         [row["op_id"]])

        self.enqueue("archive succeeds")
        archived = opqueue.read_journal(refusal, self.env)
        self.assertEqual([(entry["op_id"], entry["status"], entry["error"]) for entry in archived],
                         [(row["op_id"], "blocked", "dependency_not_committed")])
        self.assertNotIn("private blocked operation", json.dumps(archived))
        self.assertEqual([entry["op_id"] for entry in opqueue.read_journal(expiry, self.env)],
                         [pending["op_id"]])
        with mock.patch.dict(os.environ, self.env, clear=True):
            details = doctor._check_fleet_op_queue(self.root / "store.sqlite")["details"]
        self.assertEqual((details["refused"], details["expired"]), (1, 1))

    def test_custom_store_does_not_claim_active_default_queue_as_legacy(self):
        default_store = self.root / "store.sqlite"
        default_store.touch()
        self.enqueue("default store work")
        queue_before = self.queue.read_bytes()
        custom_store = self.root / "custom.sqlite"
        custom_env = {**self.env, "ZMEM_STORE": str(custom_store)}
        self.assertNotIn(self.queue.parent, opqueue.legacy_queue_dirs(custom_env))
        original_open = Path.open

        def read_selected_only(path, *args, **kwargs):
            if path == self.queue:
                self.fail("doctor read an ambiguous queue file")
            return original_open(path, *args, **kwargs)

        with (mock.patch.dict(os.environ, custom_env, clear=True),
              mock.patch.object(Path, "open", read_selected_only)):
            report = doctor._check_fleet_op_queue(custom_store)
        details = report["details"]
        self.assertEqual(report["status"], "warn")
        self.assertEqual(details["ambiguous_queue_dirs"], 1)
        self.assertNotIn("legacy_queue_paths", details)
        self.assertEqual(details["ambiguous_queue_paths"], [str(self.queue.parent)])
        self.assertIn("ownership is ambiguous", report["summary"])
        self.assertEqual(details["depth"], 0)
        self.assertEqual(self.queue.read_bytes(), queue_before)

        physical_queue = self.root / "aliased-default-queue"
        real_resolve = Path.resolve

        def resolve_with_alias(path, *args, **kwargs):
            if path == self.queue.parent:
                return physical_queue
            return real_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", resolve_with_alias):
            self.assertNotIn(physical_queue, opqueue.legacy_queue_dirs(custom_env))

        def resolve_default_elsewhere(path, *args, **kwargs):
            if path == default_store:
                return self.root / "other" / "store.sqlite"
            return real_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", resolve_default_elsewhere):
            self.assertIn(self.queue.parent, opqueue.legacy_queue_dirs(custom_env))

        with mock.patch.dict(os.environ, self.env, clear=True):
            active = doctor._check_fleet_op_queue(default_store)["details"]
        self.assertNotIn("ambiguous_queue_paths", active)
        self.assertEqual(active["depth"], 1)

        self.queue.write_bytes(b"")
        symlink_stub = self.queue.parent / "ops-symlink.jsonl"
        symlink_stub.write_bytes(b"nonempty")
        real_stat = Path.stat

        def stat_with_symlink(path, *args, **kwargs):
            if path == symlink_stub:
                self.assertIs(kwargs.get("follow_symlinks"), False)
                return mock.Mock(st_mode=stat.S_IFLNK, st_size=8)
            return real_stat(path, *args, **kwargs)

        with (mock.patch.dict(os.environ, custom_env, clear=True),
              mock.patch.object(Path, "stat", stat_with_symlink)):
            empty = doctor._check_fleet_op_queue(custom_store)
        self.assertNotIn("ambiguous_queue_paths", empty["details"])
        self.assertEqual(empty["status"], "pass")

        real_iterdir = Path.iterdir

        def limited_iterdir(path):
            if path == self.queue.parent:
                raise OSError("shared location unavailable")
            return real_iterdir(path)

        with (mock.patch.dict(os.environ, custom_env, clear=True),
              mock.patch.object(Path, "iterdir", limited_iterdir)):
            incomplete = doctor._check_fleet_op_queue(custom_store)
        self.assertEqual(incomplete["status"], "warn")
        self.assertTrue(incomplete["details"]["legacy_inventory_incomplete"])
        self.assertIn("Earlier or shared queue locations", incomplete["summary"])

    def test_foreground_known_idle_expiry_is_quiet(self):
        from contextlib import redirect_stderr
        from io import StringIO

        from storelib import remote_gate

        stderr = StringIO()
        with redirect_stderr(stderr), mock.patch.object(opqueue, "expired_total", return_value=3):
            remote_gate._report_expired_total(opqueue, self.env, None)
            remote_gate._report_expired_total(opqueue, self.env, {"ok": True, "expired_total": 3})
            remote_gate._report_expired_total(opqueue, self.env, {})
        self.assertEqual(stderr.getvalue(), "[zmem] ops-flush expired_total=3\n" * 2)
        stderr = StringIO()
        with redirect_stderr(stderr), mock.patch.object(opqueue, "expired_total", return_value=None):
            remote_gate._report_expired_total(opqueue, self.env, None)
        self.assertEqual(stderr.getvalue(), "[zmem] ops-flush expired_total=unknown\n")


if __name__ == "__main__":
    unittest.main()
