"""Implementation-time defect-class checks for #608 (PC-2..PC-5, PC-8).

These are NOT part of the frozen acceptance checkpoint
(``tests/test_session_identity_followups.py``). They prove the class-eradication
and consumer-safety edges the plan critic named: concatenated-record recovery,
torn-prefix non-promotion, marker refusal, recursion and malformed receipts, and
the shared/inline registry failure diagnostics.

Hermetic: every store path is a temporary directory; no ambient ``ZMEM_*``
reaches a child (``_store_guard`` enforces the pin at collection time).
"""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"
PAYLOAD = REPO_ROOT / "hooks" / "lib" / "zmem-session-start-payload.py"

sys.path.insert(0, str(SCRIPTS))
from storelib import cli, session_registry  # noqa: E402

_STUB_STORE = (
    "import json\n"
    "print(json.dumps({\"count\": 0, \"rendered\": \"\", \"results\": [],"
    " \"candidate_ids\": [], \"reason\": \"empty-pool\"}))\n"
)


def _clean_env(tmp, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ZMEM_")}
    env.update({
        "ZMEM_STORE": str(Path(tmp) / "store.sqlite"),
        "ZMEM_DATA": str(tmp),
        "HOME": str(tmp),
        "USERPROFILE": str(tmp),
        "PYTHONUTF8": "1",
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
    })
    env.update(extra)
    return env


def _store(tmp, *args):
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args],
        capture_output=True, text=True, env=_clean_env(tmp), timeout=180,
    )


def _stem(session_id):
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


class IteratorRecoveryTest(unittest.TestCase):
    def test_concatenated_records_are_both_yielded(self):
        text = ('{"session_id":"a","anonymous":false}'
                '{"session_id":"b","anonymous":false}\n')
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), session_registry.is_registry_record))
        self.assertEqual([r["session_id"] for r in records], ["a", "b"])

    def test_valid_record_then_torn_tail_keeps_the_valid_prefix(self):
        text = '{"session_id":"a","anonymous":false}{"session_id":"torn"\n'
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), session_registry.is_registry_record))
        self.assertEqual([r["session_id"] for r in records], ["a"])

    def test_leading_whitespace_and_blank_lines(self):
        text = '\n  \n   {"session_id":"a","anonymous":false}\n'
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), session_registry.is_registry_record))
        self.assertEqual([r["session_id"] for r in records], ["a"])

    def test_non_dict_values_are_skipped(self):
        text = '[1, 2]\n"x"\n{"session_id":"a","anonymous":false}\n'
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), session_registry.is_registry_record))
        self.assertEqual([r["session_id"] for r in records], ["a"])

    def test_no_prior_brace_fragment_is_not_promoted(self):
        # A genuine torn prefix with no closing brace must not be guessed at;
        # the writer prevents this fusion going forward.
        text = ('{"session_id":"a","host":"x'
                '{"session_id":"b","anonymous":false}\n')
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), session_registry.is_registry_record))
        self.assertEqual(records, [])

    def test_torn_outer_does_not_promote_nested_receipt(self):
        # The round-3 critic example: the nested object decodes through line
        # end but is NOT a top-level record.
        text = '{"detail":{"step":"promote","type":"step","ts":4102444800}\n'
        records = list(session_registry.iter_jsonl_records(
            text.splitlines(True), cli._receipt_record))
        self.assertEqual(records, [])


class MarkerAndReceiptRefusalTest(unittest.TestCase):
    def _run_ack(self, tmp, session_id):
        proc = _store(tmp, "closeout-ack", "--session-id", session_id)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        first = next((line for line in proc.stdout.splitlines() if line.strip()),
                     "")
        report = json.loads(first)
        self.assertIs(report.get("ok"), False)
        self.assertFalse((Path(tmp) / "ops" / (_stem(session_id)
                                               + ".closeout")).exists())
        return report

    def test_corrupt_marker_cannot_become_a_successful_ack(self):
        session_id = "sid-608-corrupt-marker"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".wrote")).write_bytes(
                b"123.0\n\xff\n")
            report = self._run_ack(tmp, session_id)
            self.assertIn("sidecar_error", report)

    def test_deeply_nested_receipts_refuse_without_traceback(self):
        session_id = "sid-608-nested-receipts"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".closeout-steps.jsonl")).write_text(
                "[" * 20000 + "\n", encoding="utf-8")
            self._run_ack(tmp, session_id)

    def test_malformed_receipt_fields_refuse_without_traceback(self):
        session_id = "sid-608-malformed-receipt"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".closeout-steps.jsonl")).write_text(
                '{"type":"review","memory_id":[],"ts":"bad"}\n',
                encoding="utf-8")
            self._run_ack(tmp, session_id)


class RegistryFailureDiagnosticsTest(unittest.TestCase):
    def test_shared_writer_records_a_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.write_bytes(b"not-a-directory\n")
            self.assertIs(session_registry.register_session(
                str(ops), "sid-608-shared", "claude"), False)
            log = (Path(tmp) / "zmem-decisions.log").read_text(encoding="utf-8")
            self.assertIn("sid=sid-608-shared", log)
            self.assertIn("registry-write-failed", log)

    def test_shared_writer_falls_back_to_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.write_bytes(b"not-a-directory\n")
            (Path(tmp) / "zmem-decisions.log").mkdir()
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured):
                self.assertIs(session_registry.register_session(
                    str(ops), "sid-608-stderr", "claude"), False)
            self.assertIn("registry-write-failed", captured.getvalue())
            self.assertIn("sid=sid-608-stderr", captured.getvalue())

    def test_cli_session_register_receipt_is_backed_by_a_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ops").write_bytes(b"not-a-directory\n")
            written = _store(tmp, "session-register", "--session-id",
                             "sid-608-cli", "--host", "opencode",
                             "--data-dir", tmp)
            self.assertEqual(written.returncode, 0,
                             written.stdout + written.stderr)
            self.assertIs(json.loads(written.stdout)["registered"], False)
            log = (Path(tmp) / "zmem-decisions.log").read_text(
                encoding="utf-8")
            self.assertIn("sid=sid-608-cli", log)


def _run_payload(tmp, session_id, store_py=None):
    (Path(tmp) / "core.md").write_text("X", encoding="utf-8")
    if store_py is None:
        (Path(tmp) / "store.py").write_text(_STUB_STORE, encoding="utf-8",
                                           newline="\n")
        store_py = Path(tmp) / "store.py"
    argv = [sys.executable, str(PAYLOAD),
            str(Path(tmp) / "core.md"), "", str(store_py),
            tmp, tmp, tmp, "project:fixture/zmem", "25000", "zcode",
            "", "", session_id, "", ""]
    return subprocess.run(argv, capture_output=True, text=True,
                          env=_clean_env(tmp), cwd=str(REPO_ROOT),
                          timeout=180)


class PayloadRegistryDiagnosticsTest(unittest.TestCase):
    def _run_payload(self, tmp, session_id):
        return _run_payload(tmp, session_id)

    def test_inline_fallback_repairs_the_boundary(self):
        session_id = "sid-608-inline"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            registry = ops / "sessions.jsonl"
            # Complete predecessor record WITHOUT its trailing newline.
            registry.write_text(
                json.dumps({"session_id": "predecessor", "ts": 1.0,
                            "host": "x", "anonymous": False},
                           separators=(",", ":")),
                encoding="utf-8")
            proc = self._run_payload(tmp, session_id)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("<<<ZMEM_JSON>>>", proc.stdout)
            self.assertIs(session_registry.session_verified(
                str(registry), session_id), True)

    def test_stderr_record_when_the_decision_log_is_unwritable(self):
        session_id = "sid-608-payload-stderr"
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ops").write_bytes(b"not-a-directory\n")
            (Path(tmp) / ".zmem").write_bytes(b"not-a-directory\n")
            (Path(tmp) / "zmem-decisions.log").mkdir()
            proc = self._run_payload(tmp, session_id)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("<<<ZMEM_JSON>>>", proc.stdout)
            self.assertIn("registry-write-failed", proc.stderr)
            self.assertIn("sid=" + session_id, proc.stderr)


def _append_worker(path, worker_id, count):
    """Top-level worker so Windows multiprocessing spawn can import it."""
    import sys as _sys
    _sys.path.insert(0, str(SCRIPTS))
    from storelib import session_registry as _registry
    for index in range(count):
        try:
            _registry.append_jsonl_record(
                path, {"session_id": "%s-%s" % (worker_id, index),
                       "anonymous": False})
        except OSError:
            pass


def _lock_wait_worker(path, queue, started):
    """Report how long _lock_handle had to retry while another process held it."""
    import sys as _sys
    import time as _time
    _sys.path.insert(0, str(SCRIPTS))
    from storelib import session_registry as _registry
    with open(path, "a+b") as handle:
        started.put("attempting")
        start = _time.monotonic()
        unlock = _registry._lock_handle(handle)
        elapsed = _time.monotonic() - start
        if unlock is not None:
            unlock()
    queue.put(elapsed)


class TornBoundaryTest(unittest.TestCase):
    """A genuinely truncated predecessor must not fuse with the next record.

    The frozen AC1 fixture uses a COMPLETE record missing only its newline,
    which the reader alone can recover. These legs use an unclosed prefix, so
    they fail when the writer's boundary repair is disabled.
    """

    def test_shared_writer_repairs_a_truncated_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            registry = ops / "sessions.jsonl"
            registry.write_bytes(b'{"session_id":"torn","host":"x')
            session_registry.register_session(str(ops), "sid-608-next", "claude")
            self.assertIs(session_registry.session_verified(
                str(registry), "sid-608-next"), True)

    def test_inline_fallback_repairs_a_truncated_prefix(self):
        session_id = "sid-608-inline-torn"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            registry = ops / "sessions.jsonl"
            registry.write_bytes(b'{"session_id":"torn","host":"x')
            proc = _run_payload(tmp, session_id)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIs(session_registry.session_verified(
                str(registry), session_id), True)

    def test_concurrent_appends_keep_every_record(self):
        import multiprocessing
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            path = ops / "sessions.jsonl"
            # A torn predecessor forces every worker through the repair
            # window, and the exact-ID assertion catches lost records that a
            # line count alone would miss.
            path.write_bytes(b'{"session_id":"torn","ts":"x')
            procs = [multiprocessing.Process(target=_append_worker,
                                             args=(str(path), n, 20))
                     for n in range(4)]
            for proc in procs:
                proc.start()
            for proc in procs:
                proc.join(timeout=120)
                self.assertEqual(proc.exitcode, 0)
            ids = set()
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    ids.add(record.get("session_id"))
            expected = {"%s-%s" % (n, i) for n in range(4) for i in range(20)}
            self.assertEqual(ids, expected,
                             "the advisory lock must serialize appends")

    def test_receipt_append_repairs_a_truncated_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            receipts = ops / "s.closeout-steps.jsonl"
            receipts.write_bytes(
                b'{"type":"step","step":"promote","detail":"partial')
            paths = {"ops": str(ops), "receipts": str(receipts)}
            with mock.patch.object(cli, "_closeout_ops_paths",
                                   return_value=paths):
                cli._closeout_append_receipt(
                    "sid-x", {"type": "step", "step": "capture"})
            records = list(session_registry.iter_jsonl_records(
                receipts.read_text(encoding="utf-8").splitlines(True),
                cli._receipt_record))
            self.assertIn("capture", [r.get("step") for r in records])


    def test_write_marker_append_repairs_a_truncated_prefix(self):
        session_id = "sid-608-wrote-marker"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            marker = ops / (_stem(session_id) + ".wrote")
            marker.write_bytes(b"200.0")
            with mock.patch.object(cli, "_injection_data_dir",
                                   return_value=str(tmp)):
                cli._session_write_marker("session:" + session_id)
            lines = marker.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2, lines)
            self.assertEqual(float(lines[0]), 200.0)
            self.assertEqual(cli._closeout_marker_ts(str(marker)),
                             float(lines[1]))


class FeedbackHardeningTest(unittest.TestCase):
    """Post-review feedback fixes (decision-log grammar, sidecar refusal)."""

    def _run_ack(self, tmp, session_id):
        proc = _store(tmp, "closeout-ack", "--session-id", session_id)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        first = next((line for line in proc.stdout.splitlines() if line.strip()),
                     "")
        return json.loads(first)

    def test_shared_failure_line_matches_the_shipped_decision_reader(self):
        from storelib import miss_rate
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.write_bytes(b"not-a-directory\n")
            session_registry.register_session(str(ops), "sid-608-grammar",
                                              "claude")
            lines = (Path(tmp) / "zmem-decisions.log").read_text(
                encoding="utf-8").splitlines()
            self.assertTrue(lines)
            for line in lines:
                self.assertIsNotNone(miss_rate._BG_LINE_RE.match(line), line)

    def test_payload_failure_line_matches_the_shipped_decision_reader(self):
        from storelib import miss_rate
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ops").write_bytes(b"not-a-directory\n")
            (_run_payload(tmp, "sid-608-payload-grammar"))
            lines = (Path(tmp) / "zmem-decisions.log").read_text(
                encoding="utf-8").splitlines()
            failed = [line for line in lines if "registry-write-failed" in line]
            self.assertTrue(failed, lines)
            for line in failed:
                self.assertIsNotNone(miss_rate._BG_LINE_RE.match(line), line)

    def test_sidecar_error_alone_blocks_ack(self):
        session_id = "sid-608-sidecar-alone"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            session_registry.register_session(str(ops), session_id, "zcode")
            receipts = ops / (_stem(session_id) + ".closeout-steps.jsonl")
            with open(receipts, "w", encoding="utf-8") as handle:
                for step in sorted(cli.CLOSEOUT_REQUIRED_STEPS):
                    handle.write(json.dumps({"step": step, "type": "step",
                                            "ts": time.time()}) + "\n")
            (ops / (_stem(session_id) + ".wrote")).write_bytes(
                b"1700000000.0\n\xff\n")
            report = self._run_ack(tmp, session_id)
            self.assertIn("sidecar_error", report)
            self.assertFalse(
                (ops / (_stem(session_id) + ".closeout")).exists())

    def test_receipts_decode_error_names_the_sidecar(self):
        session_id = "sid-608-receipts-named"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".closeout-steps.jsonl")).write_bytes(
                b'{"step":"x"}\n\xff\n')
            report = self._run_ack(tmp, session_id)
            self.assertIn("sidecar_error", report)
            self.assertIn("receipts", report["sidecar_error"])

    def test_marker_oserror_refuses_instead_of_reading_zero(self):
        session_id = "sid-608-marker-dir"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".wrote")).mkdir()
            report = self._run_ack(tmp, session_id)
            self.assertIn("sidecar_error", report)

    def test_non_finite_timestamps_are_rejected(self):
        self.assertFalse(cli._receipt_record(
            {"step": "x", "type": "step", "ts": float("inf")}))
        self.assertFalse(cli._receipt_record(
            {"step": "x", "type": "step", "ts": float("nan")}))
        self.assertEqual(cli._receipt_ts({"ts": float("inf")}), 0.0)


    def test_payload_shared_writer_line_matches_reader(self):
        from storelib import miss_rate
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ops").write_bytes(b"not-a-directory\n")
            proc = _run_payload(tmp, "sid-608-shared-grammar", STORE_PY)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [
                line for line in
                (Path(tmp) / "zmem-decisions.log").read_text(
                    encoding="utf-8").splitlines()
                if "registry-write-failed" in line]
            self.assertTrue(lines)
            for line in lines:
                self.assertIsNotNone(miss_rate._BG_LINE_RE.match(line), line)

    def test_sidecar_refusal_hint_and_scan_guard(self):
        session_id = "sid-608-hint"
        healthy_id = "sid-608-hint-healthy"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            (ops / (_stem(session_id) + ".wrote")).write_bytes(b"1.0\n\xff\n")
            with mock.patch.object(cli, "_injection_data_dir",
                                   return_value=tmp), \
                    mock.patch.object(cli, "_closeout_unreviewed_rows",
                                      side_effect=AssertionError(
                                          "the unreviewed scan must be "
                                          "skipped while the sidecar is "
                                          "corrupt")) as spy:
                report = cli._closeout_gate_report(session_id)
            self.assertTrue(report["sidecar_error"])
            spy.assert_not_called()
            with mock.patch.object(cli, "_injection_data_dir",
                                   return_value=tmp), \
                    mock.patch.object(cli, "_closeout_unreviewed_rows",
                                      return_value=[]) as spy2:
                cli._closeout_gate_report(healthy_id)
            spy2.assert_called_once()
            refusal = self._run_ack(tmp, session_id)
            self.assertIn("corrupt", refusal["hint"].lower())

    def test_non_finite_marker_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, value in (("inf", "inf"), ("neg", "-inf"),
                                ("nan", "nan")):
                marker = Path(tmp) / name
                marker.write_text(value + "\n", encoding="utf-8")
                with self.assertRaises(cli._CloseoutSidecarUnreadable):
                    cli._closeout_marker_ts(str(marker))
            finite = Path(tmp) / "finite"
            finite.write_text("123.5\n", encoding="utf-8")
            self.assertEqual(cli._closeout_marker_ts(str(finite)), 123.5)

    def test_payload_logs_exactly_one_failure_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "ops").write_bytes(b"not-a-directory\n")
            proc = _run_payload(tmp, "sid-608-one-line", STORE_PY)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [
                line for line in
                (Path(tmp) / "zmem-decisions.log").read_text(
                    encoding="utf-8").splitlines()
                if "registry-write-failed" in line]
            self.assertEqual(len(lines), 1, lines)

    def test_shared_writer_rotates_the_decision_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.write_bytes(b"not-a-directory\n")
            log = Path(tmp) / "zmem-decisions.log"
            log.write_bytes(b"a" * 262144)
            session_registry.register_session(str(ops), "sid-608-rotate",
                                              "claude")
            rotated = Path(tmp) / "zmem-decisions.log.1"
            self.assertEqual(rotated.stat().st_size, 262144)
            self.assertEqual(len(log.read_text(
                encoding="utf-8").splitlines()), 1)

    def test_the_append_lock_excludes_another_process(self):
        import multiprocessing
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "locked.jsonl"
            path.write_bytes(b"\n")
            queue = multiprocessing.Queue()
            started = multiprocessing.Queue()
            with open(path, "a+b") as handle:
                unlock = session_registry._lock_handle(handle)
                self.assertIsNotNone(unlock, "the lock must be obtainable")
                proc = multiprocessing.Process(
                    target=_lock_wait_worker, args=(str(path), queue, started))
                proc.start()
                self.assertEqual(started.get(timeout=60), "attempting")
                _time.sleep(0.6)
                unlock()
                proc.join(timeout=120)
                self.assertEqual(proc.exitcode, 0)
            waited = queue.get(timeout=30)
            self.assertGreaterEqual(
                waited, 0.3, "the second writer must wait for the lock")

    def test_receipt_append_falls_back_when_a_plus_b_is_denied(self):
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            receipts = ops / "r.jsonl"
            receipts.write_bytes(b'{"step":"old"')
            real_open = open

            def fake_open(path, mode="r", *args, **kwargs):
                if str(path) == str(receipts) and "+" in mode:
                    raise PermissionError("denied")
                return real_open(path, mode, *args, **kwargs)

            paths = {"ops": str(ops), "receipts": str(receipts)}
            with mock.patch.object(cli, "_closeout_ops_paths",
                                   return_value=paths), \
                    mock.patch("builtins.open", side_effect=fake_open):
                cli._closeout_append_receipt(
                    "sid-x", {"type": "step", "step": "capture"})
            data = receipts.read_bytes()
            self.assertTrue(data.startswith(b'{"step":"old"'))
            parsed = []
            for line in data.decode("utf-8").splitlines():
                try:
                    parsed.append(json.loads(line))
                except ValueError:
                    continue
            self.assertEqual([p.get("step") for p in parsed], ["capture"])


if __name__ == "__main__":
    unittest.main()
