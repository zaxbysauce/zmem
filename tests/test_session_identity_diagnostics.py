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


def _run_payload(tmp, session_id):
    (Path(tmp) / "core.md").write_text("X", encoding="utf-8")
    (Path(tmp) / "store.py").write_text(_STUB_STORE, encoding="utf-8",
                                       newline="\n")
    argv = [sys.executable, str(PAYLOAD),
            str(Path(tmp) / "core.md"), "", str(Path(tmp) / "store.py"),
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


if __name__ == "__main__":
    unittest.main()
