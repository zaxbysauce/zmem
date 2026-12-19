"""Session-identity registry hardening — acceptance checks (trace 608).

Exactly one test per published acceptance criterion; every check is
RED at base and GREEN after the fix (proved by executed replay, not by
assertion here). The checks freeze the definition of "fixed" before any
fix exists and were authored at arm's length from the implementer.

AC1 test_joined_tail_keeps_the_next_record
    A registry line left without its trailing newline (a torn write) must
    not fuse with the next session's appended record: the NEXT session's
    record stays verifiable.
AC2 test_failed_registry_write_is_observable
    A failed registry write is recorded somewhere an operator or agent can
    see, while the host session start still succeeds.
AC3 test_receipts_decode_error_fails_closed
    A non-UTF8 byte in the closeout step-receipts file refuses with the
    documented rc 2 JSON report instead of exiting with a traceback.
"""

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS / "store.py"
PAYLOAD = REPO_ROOT / "hooks" / "lib" / "zmem-session-start-payload.py"

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO_ROOT / "tests" / "fixtures"))
from eval_store import BASE_ENV  # noqa: E402
from storelib import session_registry  # noqa: E402

# The argv shape (and the stub store beside core.md) follows
# tests/test_session_start.py; its private helpers are not imported.
_STUB_STORE = (
    "import json\n"
    "print(json.dumps({\"count\": 0, \"rendered\": \"\", \"results\": [],"
    " \"candidate_ids\": [], \"reason\": \"empty-pool\"}))\n"
)


class SessionIdentityFollowupsTest(unittest.TestCase):
    maxDiff = None

    def test_joined_tail_keeps_the_next_record(self):
        """AC1: a torn first record must not fuse with the NEXT session's.

        RED at base — the append lands directly on the unterminated first
        record, the two records become one physical line, the reader's
        json.loads rejects that line, and session-b verifies False. GREEN
        after the fix. The torn FIRST record may or may not verify once
        repaired; this AC binds only the next session's record.
        """
        with tempfile.TemporaryDirectory() as tmp:
            ops_dir = os.path.join(tmp, "ops")
            os.makedirs(ops_dir)
            registry = session_registry.registry_path(ops_dir)
            torn = {"session_id": "session-a", "ts": 1.0,
                    "host": "claude", "anonymous": False}
            # Torn write: raw JSON WITHOUT its trailing newline.
            with open(registry, "wb") as handle:
                handle.write(
                    json.dumps(torn, separators=(",", ":")).encode("utf-8"))

            session_registry.register_session(ops_dir, "session-b", "claude")

            # The torn first record may or may not verify; the AC binds only
            # the next session.
            self.assertIs(
                session_registry.session_verified(registry, "session-b"),
                True,
                "the next session's record must stay verifiable after a "
                "torn (newline-less) predecessor line",
            )

    def test_failed_registry_write_is_observable(self):
        """AC2: a failed registry write is observable; session start survives.

        RED at base only on the log-line assertion — the payload swallows
        every registry-write failure, so no failure record is written at
        all (the rc-0 / payload-parse leg already passes). GREEN after the
        fix.
        """
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "core.md").write_text("AC2-TIER0-CORE",
                                               encoding="utf-8")
            (Path(tmp) / "store.py").write_text(_STUB_STORE,
                                                encoding="utf-8",
                                                newline="\n")
            # Force a REAL registry write failure (OSError, no mocks) for
            # BOTH roots _registry_roots returns: <tmp> (primary, from
            # ZMEM_STORE/ZMEM_DATA) and <tmp>/.zmem (from
            # os.path.expanduser("~")). A REGULAR FILE at each root makes
            # every os.makedirs(ops_dir, exist_ok=True) / append fail.
            Path(tmp, "ops").write_bytes(b"not-a-directory\n")
            Path(tmp, ".zmem").write_bytes(b"not-a-directory\n")

            sid = "sid-608-registry-observable"
            env = dict(os.environ)
            env.update(BASE_ENV)
            env.update({
                "ZMEM_STORE": str(Path(tmp) / "store.sqlite"),
                "ZMEM_DATA": tmp,
                "HOME": tmp,
                "USERPROFILE": tmp,
                "ZMEM_INJECT": "1",
            })
            # Host session-id env vars must not supply the identity; argv[12
            # ] is the only source (the pattern tests/test_session_start.py
            # pins for its registration test).
            for key in ("ZMEM_SESSION", "CLAUDE_SESSION_ID",
                        "ZCODE_SESSION_ID"):
                env.pop(key, None)

            argv = [sys.executable, str(PAYLOAD),
                    str(Path(tmp) / "core.md"), "", str(Path(tmp) / "store.py"),
                    tmp, tmp, tmp, "project:fixture/zmem", "25000", "zcode",
                    "", "", sid, "", ""]
            proc = subprocess.run(argv, capture_output=True, env=env,
                                  cwd=str(REPO_ROOT), timeout=120)
            out = proc.stdout.decode("utf-8", "replace")

            # (a) The host session start still succeeds and its envelope is
            # a parseable <<<ZMEM_JSON>>> payload.
            self.assertEqual(proc.returncode, 0,
                             proc.stderr.decode("utf-8", "replace"))
            self.assertIn("<<<ZMEM_JSON>>>", out)
            envelope = out.split("<<<ZMEM_JSON>>>")[-1].split("<<<END>>>")[0]
            json.loads(envelope)

            # (b) The failure lands on the existing diagnostic surface.
            # WHY this surface: the registry writer lives inside the
            # SessionStart payload, and that payload's own fail-open
            # diagnostic channel is _write_decision_line ->
            # <data dir>/zmem-decisions.log (the decision telemetry operators
            # and agents already read; issue #129 consolidated decision lines
            # there). A registry failure recorded on stderr or in a new file
            # would be invisible to the existing readers, so the AC binds
            # this surface. WHY the substring net is stable: decision-line
            # fields are added and dropped across issues (lane/ver/t_ms
            # suffixes, margin tails), so pinning an exact line format would
            # break on the next field change; the three semantic tokens
            # (sid=<session id>, a registry/identity name, a failure word)
            # are the AC's own contract and survive reformatting. No key
            # name beyond them is asserted.
            log = Path(tmp) / "zmem-decisions.log"
            self.assertTrue(log.is_file(),
                            "the payload's decision log must exist")
            lines = log.read_text(encoding="utf-8",
                                  errors="replace").splitlines()
            hits = [line for line in lines
                    if f"sid={sid}" in line
                    and re.search(r"(?i)(registry|identity)", line)
                    and re.search(r"(?i)(fail|error|unwritable|denied|"
                                  r"unavailable|exc=[1-9])", line)]
            self.assertTrue(
                hits,
                "a failed registry write must be recorded on "
                "zmem-decisions.log as one line carrying sid=" + sid +
                ", a registry/identity token and a failure word; log was:\n"
                + "\n".join(lines),
            )

    def test_receipts_decode_error_fails_closed(self):
        """AC3: a non-UTF8 receipts byte refuses with rc 2, never a traceback.

        RED at base — `_closeout_read_receipts`'s outer handler catches only
        OSError, so the UnicodeDecodeError (a ValueError) escapes the closeout
        dispatch and the process dies with rc 1, empty stdout and a traceback
        on stderr. GREEN after the fix.

        Sibling observation, deliberately NOT asserted in this AC:
        `_closeout_marker_ts` has the same outer `except OSError` shape and is
        evaluated BEFORE the receipts read in `_closeout_gate_report` (marker
        timestamps at cli.py:3476-3477, receipts at :3478), so a non-UTF8
        `.wrote` marker would escape the same way; AC3 as published binds
        only the receipts file.
        """
        sid = "sid-608-receipts-utf8"
        with tempfile.TemporaryDirectory() as tmp:
            ops = Path(tmp) / "ops"
            ops.mkdir()
            stem = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]
            receipts = ops / (stem + ".closeout-steps.jsonl")
            receipts.write_bytes(b'{"step":"x"}\n\xff\n')

            env = dict(os.environ)
            env.update(BASE_ENV)
            env["ZMEM_STORE"] = str(Path(tmp) / "store.sqlite")
            env["ZMEM_DATA"] = tmp
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(STORE_PY),
                 "closeout-ack", "--session-id", sid],
                capture_output=True, cwd=str(REPO_ROOT), env=env, timeout=120)

            self.assertEqual(
                proc.returncode, 2,
                proc.stdout.decode("utf-8", "replace")
                + proc.stderr.decode("utf-8", "replace"))
            out = proc.stdout.decode("utf-8", "replace")
            first = next((line for line in out.splitlines() if line.strip()),
                         "")
            self.assertTrue(
                first.strip(),
                "the rc 2 refusal must print its JSON report on stdout; "
                f"stdout was {out!r}")
            try:
                report = json.loads(first)
            except ValueError as exc:
                self.fail("stdout's first non-empty line must be the rc 2 "
                          f"JSON report: {first!r} ({exc})")
            self.assertIsInstance(report, dict)
            self.assertIs(report.get("ok"), False,
                          "the documented refusal report carries ok: false")
            self.assertNotIn(
                "Traceback", proc.stderr.decode("utf-8", "replace"),
                "a non-UTF8 receipts byte must never surface as a traceback")


if __name__ == "__main__":
    unittest.main()
