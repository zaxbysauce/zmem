"""Acceptance checks for issue #703 (AC4-AC6) â€” queued losses are visible.

AC4-AC6 are RED at base, GREEN after the fix:
- AC4: at base `enqueue` silently drops expired pending entries (no report,
  no durable record); after the fix the drop is recorded as `expired` and
  reported at the next enqueue.
- AC5: at base `doctor --fleet`'s fleet-op-queue check returns "pass" while
  the queue holds a refused (rejected-receipt) op; after the fix it warns
  with the refusal reasons and counts.
- AC6: at base the [PENDING] overlay shows the OLDEST five and no hidden
  count; after the fix it shows the newest five plus the number hidden.

Runs under pytest and standalone (CI convention):
``python -X utf8 -m pytest -q tests/test_a12_queue_losses_visible.py`` or
``python tests/test_a12_queue_losses_visible.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_PIN_KEYS = (
    "ZMEM_HOME", "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_INJECT",
    "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_TOKENS_FILE",
    "ZMEM_MCP_URL", "ZMEM_REMOTE_URL", "ZMEM_OPQUEUE_MAX_BYTES",
    "ZMEM_OPQUEUE_MAX_AGE_DAYS",
)


class LossesVisibleBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a12-losses-")
        self._saved = {k: os.environ.get(k) for k in _PIN_KEYS}
        for k in _PIN_KEYS:
            os.environ.pop(k, None)
        os.environ.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(self._tmp, "store.sqlite"),
            "ZMEM_DATA": self._tmp,
            "ZMEM_MODELS_DIR": os.path.join(self._tmp, "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        from fleet import opqueue
        self.opqueue = opqueue
        self.env = dict(os.environ)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _enqueue(self, content, **kw):
        return self.opqueue.enqueue(
            "local", "capture",
            {"content": content, "type": "fact",
             "namespace": "user:global"},
            env=self.env, **kw)

    def _queue_path(self):
        return self.opqueue.queue_path("local", self.env)

    def _expire_entry(self, op_id, days=8.0):
        path = self._queue_path()
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            if obj.get("op_id") == op_id:
                obj["enqueued_at"] = time.time() - days * 86400.0
            lines.append(json.dumps(obj))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class ExpiredPendingIsReportedTest(LossesVisibleBase):
    """AC4 (issue #703): a pruned pending op is recorded as `expired` and
    the drop is reported at the next enqueue. RED at base, GREEN after the
    fix."""

    def test_expired_pending_is_reported(self):
        # Base case: report + durable journal record (PC-3), with 26
        # SIMULTANEOUS expiries and exact counts/IDs (consult: a 25-row
        # truncation mutant dies).
        aged = [self._enqueue(f"a12 losses aged probe {i}") for i in range(26)]
        for entry in aged:
            self._expire_entry(entry["op_id"])
        new = self._enqueue("a12 losses new probe")
        report_count = new.get("expired_dropped")
        if report_count is None:
            self.fail(
                "expired pending op was dropped silently (no report at the "
                f"next enqueue: returned entry {new!r} names no expired "
                "count; AC4 requires the drop to be reported)")
        # PC-3/PC-4: the EXACT count (a truncating or clamping mutant dies).
        self.assertEqual(report_count, 26, new)
        journal = self._queue_path().with_name(
            self._queue_path().name.replace(".jsonl", ".expired.jsonl"))
        if not journal.exists():
            self.fail(
                "the expired pending ops left no durable expired journal "
                f"(expected {journal}; AC4 requires the drop to be RECORDED "
                "as expired)")
        expired_rows = [json.loads(l) for l in
                        journal.read_text(encoding="utf-8").splitlines()
                        if l.strip()]
        self.assertEqual(len(expired_rows), 26,
                         "the durable journal must account for EVERY expiry "
                         f"(PC-3: a 25-row truncation mutant dies here)")
        journalled = {r.get("op_id") for r in expired_rows}
        self.assertEqual(len(journalled), 26,
                         "each expiry must be recorded exactly once")
        for entry in aged:
            self.assertIn(entry["op_id"], journalled)
        for row in expired_rows:
            self.assertEqual(row.get("status"), "expired", row)
        still_pending = [e["op_id"] for e in
                         self.opqueue.pending("local", self.env)]
        for entry in aged:
            self.assertNotIn(entry["op_id"], still_pending)
        self.assertIn(new["op_id"], still_pending)
        # PC-3: aged NON-PENDING rows are dropped without expiry
        # reclassification; the RAW queue file is the evidence (consult).
        committed_old = {
            "op_id": uuid.uuid4().hex, "op": "capture",
            "args": {"content": "a12 losses aged committed probe",
                     "namespace": "user:global"},
            "client_seq": 90, "status": "committed",
            "enqueued_at": time.time() - 8 * 86400.0,
            "receipt": {"status": "committed"},
        }
        with self._queue_path().open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(committed_old) + "\n")
        queue_bytes_before = self._queue_path().read_bytes()
        new2 = self._enqueue("a12 losses after aged committed probe")
        self.assertEqual(new2.get("expired_dropped", 0), 0, new2)
        expired_rows = [json.loads(l) for l in
                        journal.read_text(encoding="utf-8").splitlines()
                        if l.strip()]
        self.assertNotIn(committed_old["op_id"],
                         {r.get("op_id") for r in expired_rows},
                         "an aged committed row must NOT be journalled as "
                         "expired")
        raw_queue = self._queue_path().read_text(encoding="utf-8")
        self.assertNotIn(committed_old["op_id"], raw_queue,
                         "the aged committed row is dropped from the raw "
                         "queue file")
        self.assertIn(new2["op_id"], raw_queue)
        # A limit that not even one expiry record fits still refuses, and
        # the refusal changes neither file. A journal that is only full does
        # not refuse any more (issue #765, FullExpiredJournalTest).
        fresh = self._enqueue("a12 losses near-cap probe " + "x" * 200)
        self._expire_entry(fresh["op_id"])
        queue_bytes_before_refusal = self._queue_path().read_bytes()
        journal_bytes_before_refusal = journal.read_bytes()
        cap_env = dict(self.env)
        cap_env["ZMEM_OPQUEUE_MAX_BYTES"] = "60"
        with self.assertRaises(self.opqueue.QueueOverflowError):
            self.opqueue.enqueue(
                "local", "capture",
                {"content": "a12 losses overflow probe", "type": "fact",
                 "namespace": "user:global"},
                env=cap_env)
        self.assertEqual(self._queue_path().read_bytes(),
                         queue_bytes_before_refusal,
                         "the refused prune-enqueue must leave the queue "
                         "bytes unchanged")
        self.assertEqual(journal.read_bytes(), journal_bytes_before_refusal)
        # PC-3 retry after partial failure: the journal fsync happens
        # BEFORE the queue rewrite; injecting the rewrite failure after the
        # journal write leaves the queue unchanged while the journal holds
        # the rows; the retry re-expires them and the op_id dedup prevents
        # duplicates; staged rows are not double-counted.
        for e in self.opqueue.pending("local", self.env):
            self._expire_entry(e["op_id"])
        aged_count = len(self.opqueue.pending("local", self.env))
        self.assertGreaterEqual(aged_count, 3)
        call_state = {"fsyncs": 0}

        def failing_fsync(fd):
            call_state["fsyncs"] += 1
            import stat as _stat
            if not _stat.S_ISDIR(self.opqueue.os.fstat(fd).st_mode):
                # Fail every FILE sync EXCEPT the first (the journal's —
                # it must succeed so the journal is durable before the
                # queue rewrite's fsync, which is the second FILE sync
                # and the one that fails here).
                if call_state["fsyncs"] >= 2:
                    raise OSError("queue fsync failed")

        real_fsync = self.opqueue.os.fsync
        self.opqueue.os.fsync = failing_fsync
        try:
            with self.assertRaises(OSError):
                self.opqueue.enqueue(
                    "local", "capture",
                    {"content": "a12 losses retry probe", "type": "fact",
                     "namespace": "user:global"},
                    env=self.env)
        finally:
            self.opqueue.os.fsync = real_fsync
        self.assertEqual(len(self.opqueue.pending("local", self.env)),
                         aged_count,
                         "the failed enqueue must leave the queue unchanged")
        # The journal write happened BEFORE the injected rewrite failure:
        # every expired row is already durably journalled.
        expired_rows = [json.loads(l) for l in
                        journal.read_text(encoding="utf-8").splitlines()
                        if l.strip()]
        journalled = {r.get("op_id") for r in expired_rows}
        for e in self.opqueue.pending("local", self.env):
            self.assertIn(e["op_id"], journalled,
                          "the journal must be durable before the queue "
                          "rewrite (staged rows are recoverable)")
        # PC-3 (consult round 4): STAGED rows (journalled but still
        # pending) are NOT counted as expired — the doctor's expired count
        # excludes ONLY the staged rows: 26 durable expiries remain counted
        # while the 3 staged rows are subtracted (a mutant removing the
        # staged-subtraction filter reports 29 and dies; a mutant that
        # removes journal reading entirely reports 0 and dies).
        import doctor
        doc = doctor._check_fleet_op_queue(Path(self._tmp) / "store.sqlite")
        self.assertEqual(doc.get("details", {}).get("expired"), 26,
                         "the expired count must be the 26 durable "
                         f"expiries minus only the staged rows ({doc!r})")
        retry = self.opqueue.enqueue(
            "local", "capture",
            {"content": "a12 losses retry probe", "type": "fact",
             "namespace": "user:global"},
            env=self.env)
        # PC-3 (consult): the retry's report is the EXACT count pruned by
        # THIS enqueue (a mutant adding already-journalled rows reports
        # double and dies).
        self.assertEqual(retry.get("expired_dropped"), aged_count, retry)
        expired_rows = [json.loads(l) for l in
                        journal.read_text(encoding="utf-8").splitlines()
                        if l.strip()]
        ids = [r.get("op_id") for r in expired_rows]
        self.assertEqual(len(ids), len(set(ids)),
                         "the journal must deduplicate by op_id across "
                         "retry-after-partial-failure (PC-3)")
        # PC-3 (consult): torn-tail preservation — a torn last journal line
        # occupies its OWN unchanged line and the appended expiry is a
        # SEPARATE parseable JSON line (a mutant omitting the separator
        # newline fuses the fragment with the new record and dies here).
        with journal.open("ab") as fh:
            fh.write(b'{"op_id": "torn')
        torn_raw = journal.read_text(encoding="utf-8")
        self.assertTrue(torn_raw.endswith('{"op_id": "torn'),
                        "the torn fragment is the last bytes of the file")
        torn_probe = self._enqueue("a12 losses torn-tail probe")
        self._expire_entry(torn_probe["op_id"])
        self.opqueue.enqueue(
            "local", "capture",
            {"content": "a12 losses torn-tail trigger", "type": "fact",
             "namespace": "user:global"},
            env=self.env)
        raw = journal.read_text(encoding="utf-8")
        lines = raw.split("\n")
        self.assertEqual(lines[-1], "",
                         "the journal ends with a newline after an append")
        nonempty = [l for l in lines if l.strip()]
        self.assertEqual(nonempty[-2], '{"op_id": "torn',
                         "the torn fragment occupies its own unchanged "
                         "line (a fusion mutant dies here)")
        expiry_lines = []
        for l in nonempty:
            try:
                obj = json.loads(l)
            except ValueError:
                continue  # the torn fragment is the only non-JSON line
            expiry_lines.append(obj)
        self.assertIn(torn_probe["op_id"],
                      {r.get("op_id") for r in expiry_lines},
                      "the appended expiry is a separate parseable JSON "
                      "line (the newline-guard mutant makes it unparseable)")
        self.assertEqual(len(expiry_lines), 30,
                         "26 initial + 3 retry-leg + 1 torn-tail expiry "
                         "= 30 parseable journal rows (the trigger entry "
                         "is live, not expired)")

    def _expire_entry(self, op_id, days=8.0, env=None):
        path = self._queue_path() if env is None else \
            self.opqueue.queue_path("local", env)
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            if obj.get("op_id") == op_id:
                obj["enqueued_at"] = time.time() - days * 86400.0
            lines.append(json.dumps(obj))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class FullExpiredJournalTest(LossesVisibleBase):
    """Issue #765: the expired journal has a size and an age limit. Neither
    refuses an enqueue, and a removed record stays counted."""

    def setUp(self):
        super().setUp()
        self.env["ZMEM_OPQUEUE_MAX_BYTES"] = "3000"
        os.environ["ZMEM_OPQUEUE_MAX_BYTES"] = "3000"
        self.journal = self.opqueue.expired_journal_path("local", self.env)

    def _journal_ids(self):
        return [row["op_id"] for row in self.opqueue.read_journal(
            self.journal, self.env) if "op_id" in row]

    def _assert_total(self, total):
        """The flush total, the doctor details and the doctor text agree."""
        import doctor
        removed = total - len(self._journal_ids())
        self.assertEqual(self.opqueue.expired_total("local", self.env), total)
        report = doctor._check_fleet_op_queue(Path(self._tmp) / "store.sqlite")
        self.assertEqual(report["status"], "warn")
        self.assertEqual(report["details"]["expired"], total, report)
        self.assertEqual(report["details"].get("expired_records_removed", 0),
                         removed, report)
        self.assertIn(f"Expired operations: {total}.", report["summary"])
        if removed:
            self.assertIn(f"removed {removed} of these records",
                          report["summary"])

    def _expire_one_by_one(self, count):
        ids = []
        for i in range(count):
            entry = self._enqueue(f"a12 full journal probe {i}")
            self._expire_entry(entry["op_id"])
            ids.append(entry["op_id"])
        return ids

    def test_a_full_journal_does_not_refuse_an_enqueue(self):
        ids = self._expire_one_by_one(30)
        last = self._enqueue("a12 full journal last")
        self.assertEqual(last["expired_dropped"], 1)
        self.assertLessEqual(self.journal.stat().st_size, 3000)
        kept = self._journal_ids()
        self.assertTrue(0 < len(kept) < 30, kept)
        self.assertEqual(kept, ids[-len(kept):], "the newest records stay")
        self._assert_total(30)

    def test_a_retry_does_not_count_a_removed_record_twice(self):
        self._expire_one_by_one(30)
        queue_file, real_replace = self._queue_path(), os.replace

        def fail_queue_replace(source, target):
            if Path(target) == queue_file:
                raise OSError("queue rewrite failed")
            return real_replace(source, target)

        before = queue_file.read_bytes()
        with mock.patch.object(self.opqueue.os, "replace", fail_queue_replace):
            for _ in range(3):
                with self.assertRaisesRegex(OSError, "queue rewrite failed"):
                    self._enqueue("a12 full journal retry")
        self.assertEqual(queue_file.read_bytes(), before)
        self._enqueue("a12 full journal retry")
        self._assert_total(30)

    def test_a_full_queue_can_expire_at_once(self):
        self._expire_one_by_one(3)
        self._enqueue("x")
        with self.assertRaises(self.opqueue.QueueOverflowError):
            while True:
                self._enqueue("x")
        ids = [row["op_id"] for row in self.opqueue.pending("local", self.env)]
        self.assertGreater(len(ids), 5)
        for op_id in ids:
            self._expire_entry(op_id)
        new = self._enqueue("a12 after the outage")
        self.assertEqual(new["expired_dropped"], len(ids))
        self.assertLessEqual(self.journal.stat().st_size, 3000)
        self.assertEqual([i for i in self._journal_ids() if i in ids], ids,
                         "every operation of this prune keeps its record")
        self._assert_total(3 + len(ids))

    def test_an_unreadable_line_does_not_refuse_an_enqueue(self):
        self._expire_one_by_one(2)
        with self.journal.open("ab") as handle:
            handle.write(b'{"op_id": "' + b"t" * 4000)
        self._enqueue("a12 after a torn line")
        self.assertLessEqual(self.journal.stat().st_size, 3000)
        # A torn line is an append that broke off, and no lost operation.
        self._assert_total(2)

    def test_a_torn_last_line_near_the_limit_does_not_refuse_an_enqueue(self):
        # Issue #768 criterion 8. A rewrite puts a blank line before the torn
        # line, and the next append puts a newline after it.
        now = 1790000000.5  # a fixed clock: each run has the same sizes
        recent = json.dumps({"op_id": "recent", "expired_at": now,
                             "pad": "p" * 1200})
        torn = '{"op_id": "torn'
        journals = {
            "rewritten before": [json.dumps({"removed_records": 2}), recent,
                                 "", torn],
            "rewritten now": [json.dumps({"op_id": "aged", "expired_at": 1}),
                              recent, torn],
        }
        pending = json.dumps({
            "op_id": "pending", "op": "add", "args": {}, "client_seq": 1,
            "status": "pending", "enqueued_at": now - 8 * 86400.0}) + "\n"
        self._queue_path().parent.mkdir(parents=True, exist_ok=True)

        def journal_size_after_enqueue(lines, limit):
            self._queue_path().write_text(pending, encoding="utf-8")
            self.journal.write_text("\n".join(lines), encoding="utf-8")
            env = {**self.env, "ZMEM_OPQUEUE_MAX_BYTES": str(limit)}
            with mock.patch.object(self.opqueue.time, "time", return_value=now):
                self.opqueue.enqueue("local", "add", {"content": "new"}, env=env)
            self.assertIn("pending", [row.get("op_id") for row in
                                      self.opqueue.read_journal(self.journal, env)])
            return self.journal.stat().st_size

        for name, lines in journals.items():
            size = journal_size_after_enqueue(lines, 100000)
            self.assertIn(torn, self.journal.read_text(encoding="utf-8"))
            for limit in range(size - 6, size + 3):
                with self.subTest(journal=name, limit=limit - size):
                    self.assertLessEqual(
                        journal_size_after_enqueue(lines, limit), limit)

    def test_a_torn_last_line_stays_when_no_append_follows(self):
        # PR #800: only an append puts a newline after the torn line. Here the
        # new journal has exactly the size of the limit.
        now = 1790000000.5
        recent = json.dumps({"op_id": "recent", "expired_at": now,
                             "pad": "p" * 1200})
        staged = json.dumps({"op_id": "pending", "expired_at": now})
        torn = '{"op_id": "torn'
        count = json.dumps({"removed_records": 2})
        queued = json.dumps({
            "op_id": "pending", "op": "add", "args": {}, "client_seq": 1,
            "status": "pending", "enqueued_at": now - 8 * 86400.0}) + "\n"
        cases = {
            "nothing expires": ("", [
                count, json.dumps({"op_id": "aged", "expired_at": 1}), recent,
                "", torn]),
            "a retry of a prune": (queued, [count, recent, staged, "", torn]),
        }
        self._queue_path().parent.mkdir(parents=True, exist_ok=True)
        for name, (queue, lines) in cases.items():
            def journal_after_enqueue(limit):
                self._queue_path().write_text(queue, encoding="utf-8")
                self.journal.write_text("\n".join(lines), encoding="utf-8")
                env = {**self.env, "ZMEM_OPQUEUE_MAX_BYTES": str(limit)}
                with mock.patch.object(self.opqueue.time, "time", return_value=now):
                    self.opqueue.enqueue("local", "add", {"content": "new"}, env=env)
                return self.journal.read_bytes()

            with self.subTest(name):
                whole = journal_after_enqueue(100000)
                self.assertTrue(whole.endswith(torn.encode("ascii")), whole)
                self.assertNotIn(b"aged", whole)
                self.assertEqual(journal_after_enqueue(len(whole)), whole)

    def _write_aged_journal(self, *ages):
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text("".join(json.dumps({
            "op_id": f"aged-{days}", "op": "capture", "status": "expired",
            "args": {"content": f"private text {days}",
                     "namespace": "project:private"},
            "expired_at": time.time() - days * 86400.0}) + "\n"
            for days in ages), encoding="utf-8")

    def test_an_aged_record_is_removed_and_stays_counted(self):
        self._write_aged_journal(40, 31, 29)
        self.assertEqual(self._enqueue("a12 quiet queue")["expired_dropped"], 0)
        text = self.journal.read_text(encoding="utf-8")
        self.assertNotIn("private text 40", text)
        self.assertNotIn("private text 31", text)
        self.assertIn("private text 29", text)
        self._assert_total(3)
        # The count survives the next change of the journal.
        self._expire_one_by_one(1)
        self._enqueue("a12 quiet queue again")
        self._assert_total(4)

    def test_a_record_of_an_op_that_the_queue_holds_is_not_counted(self):
        held = self._enqueue("a12 held by the queue")
        self.journal.write_text(json.dumps({
            "op_id": held["op_id"], "status": "expired",
            "expired_at": time.time() - 31 * 86400.0}) + "\n", encoding="utf-8")
        self._enqueue("a12 removes the aged record")
        self.assertEqual(self._journal_ids(), [])
        self.assertEqual(self.opqueue.expired_total("local", self.env), 0)

    def test_a_journal_error_does_not_refuse_an_enqueue_without_expiries(self):
        self._write_aged_journal(31)
        before = self.journal.read_bytes()
        real_replace = os.replace

        def fail_journal_replace(source, target):
            if Path(target) == self.journal:
                raise OSError("journal is locked")
            return real_replace(source, target)

        with mock.patch.object(self.opqueue.os, "replace", fail_journal_replace):
            entry = self._enqueue("a12 journal locked")
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(self.journal.read_bytes(), before)
        self.assertEqual([e["op_id"] for e in self.opqueue.pending(
            "local", self.env)], [entry["op_id"]])


class UndeliverableOpTest(LossesVisibleBase):
    """Issue #768: a request body is strict JSON in UTF-8. It cannot hold a
    lone surrogate or a NaN, so an op with one never reaches the hub."""

    def test_an_undeliverable_op_does_not_stop_the_flush(self):
        bad = [self.opqueue.enqueue("local", "supersede", args, env=self.env)
               for args in ({"id_or_dep": "\ud800", "reason": "probe"},
                            {"id_or_dep": "x", "reason": "a \ud83d cut"},
                            {"id_or_dep": "x", "confidence": float("nan")})]
        good = self._enqueue("a12 deliverable")
        sent = []

        class Hub:
            def apply_ops(self, ops, principal="", deadline_ms=None):
                try:
                    json.dumps(ops, ensure_ascii=False,
                               allow_nan=False).encode("utf-8")
                except ValueError:
                    return {"ok": False, "reason": "hub-unreachable"}
                sent.extend(op["op_id"] for op in ops)
                return {"ok": True, "receipts": [
                    {"op_id": op["op_id"], "status": "committed"} for op in ops]}

        result = self.opqueue.flush("local", Hub(), env=self.env)
        self.assertEqual((result["ok"], sent), (True, [good["op_id"]]))
        self.assertEqual(self.opqueue.pending("local", self.env), [])
        import doctor
        details = doctor._check_fleet_op_queue(
            Path(self._tmp) / "store.sqlite")["details"]
        self.assertEqual(details["refused"], len(bad))
        self.assertEqual({row["error"] for row in details["refused_sample"]},
                         {"invalid_operation"})


class DoctorReportsRefusedOpsTest(LossesVisibleBase):
    """AC5 (issue #703): doctor warns with refusal reasons and counts.
    RED at base, GREEN after the fix."""

    def test_doctor_reports_refused_ops(self):
        rejected = {
            "op_id": uuid.uuid4().hex, "op": "capture",
            "args": {"content": "a12 refused probe",
                     "namespace": "project:a12-foreign-ns"},
            "client_seq": 1, "status": "rejected",
            "enqueued_at": time.time(),
            "receipt": {"status": "rejected",
                        "error": "namespace_not_allowed"},
        }
        self._queue_path().parent.mkdir(parents=True, exist_ok=True)
        self._queue_path().write_text(
            json.dumps(rejected) + "\n", encoding="utf-8")
        import doctor
        fn = getattr(doctor, "_check_fleet_op_queue", None)
        self.assertIsNotNone(fn, "doctor check function missing")
        res = fn(Path(self._tmp) / "store.sqlite")
        if res.get("status") != "warn":
            self.fail(
                "doctor reported "
                f"{res.get('status')} while the queue holds a refused op "
                f"({res.get('details', {})!r}; AC5 requires a warning with "
                "the refusal reasons and counts)")
        details = res.get("details", {})
        # PC-6 (consult): the count must be the EXACT integer for the
        # seeded refusal — a 2*len(rejected) mutant reports 2 and dies.
        self.assertEqual(details.get("refused"), 1,
                         f"AC5 requires the exact refused count (details: "
                         f"{details!r})")
        self.assertIn("namespace_not_allowed", json.dumps(details), res)
        # The short list names the op and the first words of the content.
        self.assertIn("capture", json.dumps(details), res)
        self.assertIn("a12 refused probe", json.dumps(details), res)
        # Wrong-positive control (PC-6): TWO rejected ops must report
        # exactly 2 — the doubled-count mutant (4) dies here too.
        second = dict(rejected)
        second["op_id"] = uuid.uuid4().hex
        second["client_seq"] = 3
        self._queue_path().write_text(
            json.dumps(rejected) + "\n" + json.dumps(second) + "\n",
            encoding="utf-8")
        two = fn(Path(self._tmp) / "store.sqlite")
        self.assertEqual(two.get("details", {}).get("refused"), 2,
                         f"AC5: two refusals must count exactly 2 ({two!r})")
        # Healthy control (PC-6): a queue holding ONLY committed history
        # must stay pass — the check is shown to accept the healthy case.
        committed = {
            "op_id": uuid.uuid4().hex, "op": "capture",
            "args": {"content": "a12 committed probe",
                     "namespace": "user:global"},
            "client_seq": 4, "status": "committed",
            "enqueued_at": time.time(),
            "receipt": {"status": "committed"},
        }
        self._queue_path().write_text(
            json.dumps(committed) + "\n", encoding="utf-8")
        healthy = fn(Path(self._tmp) / "store.sqlite")
        self.assertEqual(healthy.get("status"), "pass",
                         "a committed-only queue must stay healthy "
                         f"({healthy!r})")


class OverlayShowsNewestTest(LossesVisibleBase):
    """AC6 (issue #703): the overlay shows the newest five and the number
    not shown."""

    def test_overlay_shows_newest(self):
        for i in range(7):
            self._enqueue(f"a12 overlay probe {i}")
        overlay = self.opqueue.render_pending("", "local", self.env)
        if "a12 overlay probe 6" not in overlay:
            self.fail(
                "pending overlay showed stale entries and hid the newest "
                "op (probe 6 missing; AC6 requires the newest five)")
        # PC-7: EXACTLY the newest five are shown; the two oldest are
        # absent; the hidden count names exactly two.
        for stale in ("a12 overlay probe 0", "a12 overlay probe 1"):
            self.assertNotIn(stale, overlay,
                             f"AC6: only the newest five may be shown "
                             f"({stale} leaked into the overlay)")
        for shown in ("a12 overlay probe 2", "a12 overlay probe 3",
                      "a12 overlay probe 4", "a12 overlay probe 5"):
            self.assertIn(shown, overlay, f"AC6: {shown} must be shown")
        # PC-7 (consult round 3): the COMPLETE hidden-count line, asserted
        # by EQUALITY and exactly once — a mutant emitting two hidden-count
        # messages on one physical line (or a wrong count) dies.
        hidden_lines = [l.strip() for l in overlay.splitlines()
                        if "more queued op(s) not shown" in l]
        self.assertEqual(len(hidden_lines), 1,
                         f"AC6: exactly one hidden-count line (overlay:\n"
                         f"{overlay})")
        self.assertEqual(hidden_lines[0], "+2 more queued op(s) not shown",
                         f"AC6: exactly 2 ops are hidden (line: "
                         f"{hidden_lines[0]!r})")
        self.assertNotIn("+12 more", overlay,
                         "the hidden=len(rows)+5 mutant must die")




def _run_one(case, name):
    """Run one unittest check under the published module-level pytest name
    (published-argv parity) while the class form serves the CI direct
    runner. Re-raises the target assertion's own diagnostic."""
    import unittest as _ut
    suite = _ut.TestSuite([case(name)])
    runner = _ut.TextTestRunner(verbosity=0, stream=sys.stderr)
    result = runner.run(suite)
    for _test, text in (result.failures + result.errors):
        raise AssertionError(text)

def test_a_full_journal_does_not_refuse_an_enqueue():
    _run_one(FullExpiredJournalTest,
             "test_a_full_journal_does_not_refuse_an_enqueue")


def test_a_torn_last_line_near_the_limit_does_not_refuse_an_enqueue():
    _run_one(FullExpiredJournalTest,
             "test_a_torn_last_line_near_the_limit_does_not_refuse_an_enqueue")


def test_a_torn_last_line_stays_when_no_append_follows():
    _run_one(FullExpiredJournalTest,
             "test_a_torn_last_line_stays_when_no_append_follows")


def test_an_aged_record_is_removed_and_stays_counted():
    _run_one(FullExpiredJournalTest,
             "test_an_aged_record_is_removed_and_stays_counted")


def test_overlay_shows_newest():
    _run_one(OverlayShowsNewestTest, "test_overlay_shows_newest")

def test_doctor_reports_refused_ops():
    _run_one(DoctorReportsRefusedOpsTest, "test_doctor_reports_refused_ops")

def test_expired_pending_is_reported():
    _run_one(ExpiredPendingIsReportedTest, "test_expired_pending_is_reported")

if __name__ == "__main__":
    unittest.main()