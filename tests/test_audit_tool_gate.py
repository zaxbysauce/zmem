"""Acceptance tests for #514's passive pre-tool admission gate."""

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
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
BODY_PY = REPO_ROOT / "hooks" / "lib" / "zmem-recall-body.py"
PY = sys.executable
NS = "project:audit514-gate"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-514-gate-"))


@atexit.register
def _cleanup_scratch() -> None:
    shutil.rmtree(_SCRATCH, ignore_errors=True)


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
        "ZMEM_HOST": "zcode",
        "ZMEM_INJECT": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })
    if extra:
        env.update({k: str(v) for k, v in extra.items()})
    return env


class AuditToolGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-514-gate-case-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_body(self, store_path: Path, event: dict) -> dict:
        result = subprocess.run(
            [PY, str(BODY_PY), str(store_path), NS, "25000", "pretool"],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            env=_child_env(
                self.tmp,
                {"ZMEM_GATE_SENTINEL": str(self.tmp / "store-was-started")},
            ),
            cwd=str(REPO_ROOT),
            timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr[:400])
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            self.fail("pretool body stdout is not JSON: %s" % exc)
        self.assertIsInstance(payload, dict)
        return payload

    def _cli(self, *args: str):
        return subprocess.run(
            [PY, str(STORE_PY), *args],
            capture_output=True,
            text=True,
            env=_child_env(self.tmp),
            cwd=str(REPO_ROOT),
            timeout=180,
        )

    def _json(self, result: subprocess.CompletedProcess, label: str) -> dict:
        self.assertEqual(
            result.returncode, 0,
            "%s exited %d; stderr=%s" %
            (label, result.returncode, result.stderr.strip()[:400]),
        )
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            self.fail("%s stdout is not JSON: %s" % (label, exc))

    def test_known_read_and_list_events_skip_store_before_namespace_resolution(self):
        """Known cheap reads do not spawn the store child or resolve a namespace."""
        sentinel = self.tmp / "store-was-started"
        fake_store = self.tmp / "fake-store.py"
        fake_store.write_text(
            "from pathlib import Path\n"
            "import os\n"
            "Path(os.environ['ZMEM_GATE_SENTINEL']).write_text('started')\n"
            "print('{}')\n",
            encoding="utf-8",
        )
        event_template = {
            "session_id": "audit514-cheap-" + uuid.uuid4().hex[:8],
            "tool_name": "Bash",
        }
        for command in ("git status", "ls"):
            event = dict(event_template)
            event["tool_input"] = {"command": command}
            payload = self._run_body(
                fake_store,
                event,
            )
            self.assertEqual(payload, {}, "cheap %r must be a silent no-op" % command)
        self.assertFalse(
            sentinel.exists(),
            "known read/list event spawned the store before the gate",
        )

    def test_relevant_pretool_admits_a_scoped_obligation_once(self):
        marker = "audit514 obligation delivery marker " + uuid.uuid4().hex[:8]
        add = self._json(
            self._cli(
                "add", "--namespace", NS, "--type", "fact",
                "--content", "git stash pop " + marker,
                "--signal", "test", "--confidence", "0.9", "--json",
            ),
            "seed add",
        )
        memory_id = str(add["id"])
        sid = "audit514-relevant-" + uuid.uuid4().hex[:8]
        self._json(
            self._cli(
                "obligation", "put", "--namespace", NS,
                "--session-id", sid, "--memory-id", memory_id,
                "--operation", "git stash pop",
                "--expires-at", "2099-01-01T00:00:00Z", "--json",
            ),
            "obligation put",
        )
        event = {
            "session_id": sid,
            "tool_name": "Bash",
            "tool_input": {"command": "git stash pop"},
        }
        first = self._run_body(STORE_PY, event)
        first_context = str(first.get("additionalContext") or "")
        self.assertIn(marker, first_context)

        second = self._run_body(STORE_PY, event)
        second_context = str(second.get("additionalContext") or "")
        self.assertNotIn(
            marker,
            second_context,
            "the same relevant pretool event delivered the obligation twice",
        )


if __name__ == "__main__":
    unittest.main()
