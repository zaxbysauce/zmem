"""Acceptance tests for the #514 obligation ledger.

The tests exercise the public ``store.py obligation`` command only.  They are
kept deliberately small so a failed command identifies the missing wire
contract instead of coupling the acceptance suite to the ledger schema.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
PY = sys.executable
NS = "project:audit514"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-514-obligations-"))


@atexit.register
def _cleanup_scratch() -> None:
    shutil.rmtree(_SCRATCH, ignore_errors=True)


# Pin the guard before importing it.  This test talks to the store through a
# child process, but the import-order guard is still part of the repository's
# direct-test contract.
os.environ["ZMEM_STORE"] = str(_SCRATCH / "guard.sqlite")
os.environ["ZMEM_DATA"] = str(_SCRATCH)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_guard  # noqa: F401,E402


_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID",
    "ZCODE_SESSION_ID", "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_INJECT_RECEIPT_WEIGHTING", "ZMEM_INJECT_ABSTAIN",
    "ZMEM_INJECT_MARGIN", "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR",
    "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT",
    "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT",
    "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER",
)


def _child_env(tmp: Path, extra: dict[str, object] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": str(tmp / "store.sqlite"),
        "ZMEM_DATA": str(tmp),
        "ZMEM_MODELS_DIR": str(tmp / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


class ObligationLifecycleTests(unittest.TestCase):
    """The obligation command is a reference ledger, not a memory writer."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-514-case-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cli(self, *args: str, extra_env: dict[str, object] | None = None):
        return subprocess.run(
            [PY, str(STORE_PY), *args],
            capture_output=True,
            text=True,
            env=_child_env(self.tmp, extra_env),
            cwd=str(REPO_ROOT),
            timeout=180,
        )

    def _json(self, result: subprocess.CompletedProcess, label: str) -> dict:
        self.assertEqual(
            result.returncode,
            0,
            "%s exited %d; stderr=%s" %
            (label, result.returncode, result.stderr.strip()[:400]),
        )
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            self.fail("%s stdout is not JSON: %s" % (label, exc))
        self.assertIsInstance(value, dict, "%s JSON must be an object" % label)
        return value

    def _add(self, content: str) -> str:
        result = self._cli(
            "add", "--namespace", NS, "--type", "fact",
            "--content", content, "--signal", "test", "--confidence", "0.9",
            "--json",
        )
        return str(self._json(result, "seed add")["id"])

    def _obligation(self, command: str, sid: str, memory_id: str,
                    *, expires_at: str = "2099-01-01T00:00:00Z") -> dict:
        args = [
            "obligation", command, "--namespace", NS,
            "--session-id", sid, "--memory-id", memory_id, "--json",
        ]
        if command == "put":
            args.extend(["--operation", "git stash pop", "--expires-at", expires_at])
        return self._json(self._cli(*args), "obligation %s" % command)

    def _pending(self, sid: str) -> list[dict]:
        payload = self._json(
            self._cli(
                "obligation", "list", "--namespace", NS,
                "--session-id", sid, "--json",
            ),
            "obligation list",
        )
        self.assertIn("pending", payload)
        self.assertIsInstance(payload["pending"], list)
        return payload["pending"]

    def test_put_list_complete_cancel_references_existing_memory_once(self):
        """A lifecycle keeps the memory id and never creates a second row."""
        memory_id = self._add("recoverable stash-pop obligation marker")
        sid = "audit514-" + uuid.uuid4().hex[:12]

        put = self._obligation("put", sid, memory_id)
        self.assertEqual(put.get("memory_id"), memory_id)
        pending = self._pending(sid)
        self.assertEqual([row.get("memory_id") for row in pending], [memory_id])
        self.assertEqual(pending[0].get("operation"), "git stash pop")

        self._obligation("complete", sid, memory_id)
        self.assertEqual(self._pending(sid), [])

        # Re-register the same existing memory and take the cancel terminal
        # path.  The pending projection must again contain only that reference.
        self._obligation("put", sid, memory_id)
        self.assertEqual([row.get("memory_id") for row in self._pending(sid)], [memory_id])
        self._obligation("cancel", sid, memory_id)
        self.assertEqual(self._pending(sid), [])

    def test_expiry_and_session_scope_are_fail_closed(self):
        memory_id = self._add("expired stash-pop obligation marker")
        sid = "audit514-expired-" + uuid.uuid4().hex[:8]
        other_sid = "audit514-other-" + uuid.uuid4().hex[:8]

        self._obligation(
            "put", sid, memory_id, expires_at="2000-01-01T00:00:00Z"
        )
        self.assertEqual(self._pending(sid), [])
        self.assertEqual(self._pending(other_sid), [])

        # A future obligation is visible only to its own session and can be
        # cancelled without changing the underlying memory row.
        self._obligation("put", sid, memory_id)
        self.assertEqual(self._pending(other_sid), [])
        self.assertEqual([row.get("memory_id") for row in self._pending(sid)], [memory_id])
        self._obligation("cancel", sid, memory_id)
        self.assertEqual(self._pending(sid), [])


if __name__ == "__main__":
    unittest.main()
