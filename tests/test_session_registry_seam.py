"""The session-registry seam (FC-1): one append, one verification.

The closeout gate refuses an ack for a session id no host session registered.
That check is only as good as the registry: an inverted ``anonymous-``
predicate on the writer side, or a verifier that disagrees with the writer,
either refuses every closeout or verifies none of them. These checks pin the
shared module (``skills/memory/scripts/storelib/session_registry.py``) and the
``store.py session-register`` wiring every host session start calls.

Everything runs inside ``tempfile.TemporaryDirectory``; no ambient ``ZMEM_*``
reaches a child, and nothing is written under the repository.
"""

from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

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
from storelib import session_registry  # noqa: E402

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_SESSION", "ZMEM_REMOTE_URL", "ZMEM_MODEL_AUTODOWNLOAD",
    "ZMEM_MODELS_DIR", "ZMEM_QUERY_CONTEXT", "ZMEM_INJECT",
    "ZMEM_TRANSCRIPT", "ZMEM_CAPTURE", "ZMEM_AUTO_RETAIN",
    "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA",
    "CLAUDE_PLUGIN_ROOT", "ZCODE_PLUGIN_ROOT", "PLUGIN_ROOT", "PLUGIN_DATA",
)


def _clean_env(tmp: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": os.path.join(tmp, "store.sqlite"),
        "ZMEM_DATA": tmp,
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_ROOT": str(REPO_ROOT),
        "PYTHONUTF8": "1",
    })
    return env


def _store(tmp: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args],
        capture_output=True, text=True, env=_clean_env(tmp), timeout=180,
    )


class RegisterSessionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.ops = os.path.join(self.tmp, "ops")
        self.registry_file = session_registry.registry_path(self.ops)

    def tearDown(self):
        self._tmp.cleanup()

    def test_append_writes_one_parseable_record_per_call(self):
        self.assertEqual(session_registry.MANIFEST_NAME, "sessions.jsonl")
        self.assertTrue(session_registry.register_session(
            self.ops, "host-session", "claude"))
        self.assertTrue(session_registry.register_session(
            self.ops, "host-session", "claude"))

        lines = Path(self.registry_file).read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2, "one line per registration, no more")
        first = json.loads(lines[0])
        self.assertEqual(first["session_id"], "host-session")
        self.assertEqual(first["host"], "claude")
        self.assertIs(first["anonymous"], False)
        self.assertIsInstance(first["ts"], float)

    def test_anonymous_flag_defaults_to_the_payload_convention(self):
        self.assertTrue(session_registry.register_session(
            self.ops, "anonymous-123-456", "codex"))
        record = json.loads(Path(self.registry_file).read_text(
            encoding="utf-8").splitlines()[0])
        self.assertIs(record["anonymous"], True)
        # An explicit flag still wins (the payload passes its own decision).
        self.assertTrue(session_registry.register_session(
            self.ops, "host-session", "codex", anonymous=True))
        second = json.loads(Path(self.registry_file).read_text(
            encoding="utf-8").splitlines()[1])
        self.assertIs(second["anonymous"], True)

    def test_unwritable_registry_returns_false_instead_of_raising(self):
        with mock.patch.object(session_registry.os, "makedirs",
                               side_effect=OSError("registry unavailable")):
            self.assertIs(session_registry.register_session(
                self.ops, "host-session", "claude"), False)


class SessionVerifiedTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.registry_file = os.path.join(self.tmp, "sessions.jsonl")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, *records) -> None:
        with open(self.registry_file, "w", encoding="utf-8") as handle:
            for record in records:
                handle.write(record + "\n")

    def test_registered_session_is_true(self):
        session_registry.register_session(self.tmp, "host-session", "claude")
        self.assertIs(session_registry.session_verified(
            self.registry_file, "host-session"), True)

    def test_anonymous_record_is_false(self):
        session_registry.register_session(
            self.tmp, "anonymous-123-456", "codex")
        self.assertIs(session_registry.session_verified(
            self.registry_file, "anonymous-123-456"), False)

    def test_absent_id_in_an_existing_registry_is_false(self):
        session_registry.register_session(self.tmp, "host-session", "claude")
        self.assertIs(session_registry.session_verified(
            self.registry_file, "some-other-session"), False)

    def test_missing_registry_file_is_none(self):
        self.assertIs(session_registry.session_verified(
            self.registry_file, "host-session"), None)

    def test_non_utf8_bytes_fail_closed(self):
        # The undecodable byte must answer False, not raise. It sits FIRST so
        # the decode failure really is what the verifier meets (a matching
        # record ahead of it legitimately answers True).
        Path(self.registry_file).write_bytes(
            b'\xff\xfe garbage\n'
            b'{"session_id":"host-session","anonymous":false}\n')
        self.assertIs(session_registry.session_verified(
            self.registry_file, "host-session"), False)

    def test_non_dict_json_line_fails_closed(self):
        self._write('[1, 2]', '"host-session"')
        self.assertIs(session_registry.session_verified(
            self.registry_file, "host-session"), False)

    def test_malformed_lines_do_not_hide_a_later_match(self):
        self._write("not json", "[1, 2]",
                    '{"session_id":"host-session","anonymous":false}')
        self.assertIs(session_registry.session_verified(
            self.registry_file, "host-session"), True)


class SessionRegisterCliTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_register_then_status_reports_session_verified(self):
        written = _store(self.tmp, "session-register",
                         "--session-id", "cli-registered-session",
                         "--host", "zcode")
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        receipt = json.loads(written.stdout)
        self.assertEqual(receipt["ok"], True)
        self.assertEqual(receipt["registered"], True)
        self.assertFalse((Path(self.tmp) / "store.sqlite").exists(),
                         "session-register is a sidecar and must never open "
                         "or create the store")

        status = _store(self.tmp, "closeout-status",
                        "--session-id", "cli-registered-session")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        report = json.loads(status.stdout)
        self.assertIs(report["session_verified"], True)
        self.assertFalse(report["ack_valid"], "step receipts are still missing")
        # The identity is satisfied, so the gate reports the receipt gap, not
        # the identity refusal (FC-3 names the identity cause only when it is
        # the whole refusal).
        self.assertNotIn("reason", report)

        unregistered = _store(self.tmp, "closeout-status",
                              "--session-id", "never-registered-session")
        self.assertIs(json.loads(unregistered.stdout)["session_verified"],
                      False)

    def test_failed_write_reports_registered_false_with_rc_zero(self):
        # An unwritable data dir must answer rc 0 (best-effort), never a
        # failure that could break a host's session start.
        blocked = Path(self.tmp) / "not-a-dir"
        blocked.write_text("file\n", encoding="utf-8")
        written = _store(self.tmp, "session-register",
                         "--session-id", "cli-registered-session",
                         "--host", "zcode", "--data-dir", str(blocked))
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        self.assertEqual(json.loads(written.stdout)["registered"], False)


class PayloadSeamTest(unittest.TestCase):
    """The SessionStart payload must write through the shared module."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self._sys_path = list(sys.path)
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "zmem_session_start_registry_seam", PAYLOAD)
        self.payload = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.payload)

    def tearDown(self):
        sys.path[:] = self._sys_path
        self._tmp.cleanup()

    def test_resolves_the_shared_module_from_the_store_tree(self):
        module = self.payload._load_session_registry(str(STORE_PY))
        self.assertIsNotNone(module, "the store tree carries the shared module")
        self.assertTrue(callable(module.register_session))
        self.assertTrue(callable(module.session_verified))
        self.assertIsNone(self.payload._load_session_registry(""))

    def test_writer_calls_the_shared_module_instead_of_the_fallback(self):
        seen = []

        class _Stub:
            @staticmethod
            def register_session(ops_dir, session_id, host, *, anonymous=None):
                seen.append((ops_dir, session_id, host, anonymous))
                return True

        # The payload prefers env-configured data dirs, so clear them: the
        # explicit argv data dir is the path this leg is about.
        saved = {key: os.environ.pop(key, None) for key in
                 ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
                  "ZCODE_PLUGIN_DATA")}
        try:
            with mock.patch.object(self.payload, "_load_session_registry",
                                   return_value=_Stub):
                self.payload._write_session_registry(
                    "host-session", "claude", False, data_dir=self.tmp,
                    store_py=str(STORE_PY))
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value

        # The writer now covers every root the verifier might read from (a
        # storeDirectory is exported to the hook env only, so the CLI may resolve
        # the default ~/.zmem). The primary root must be among them.
        primary = (os.path.join(self.tmp, "ops"), "host-session", "claude", False)
        self.assertIn(primary, seen,
                      f"the argv data dir must be written through the shared "
                      f"module: {seen}")
        self.assertTrue(
            all(entry[1:] == ("host-session", "claude", False) for entry in seen),
            f"every root must carry the same record: {seen}")
        self.assertFalse(
            (Path(self.tmp) / "ops" / "sessions.jsonl").exists(),
            "the inline fallback must not run when the shared module loads")



class NestedRegistryLineTest(unittest.TestCase):
    """RR-06: a deeply nested registry line must refuse, never raise."""

    def test_deeply_nested_registry_line_fails_closed(self):
        from storelib import session_registry

        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "ops" / "sessions.jsonl"
            registry.parent.mkdir(parents=True)
            registry.write_text("[" * 20000 + "\n", encoding="utf-8")
            self.assertIs(
                session_registry.session_verified(str(registry), "host-session"),
                False,
                "json.loads raises RecursionError on a nested line; the reader "
                "must treat it as a refusal, not let it escape the gate",
            )


if __name__ == "__main__":
    unittest.main()
