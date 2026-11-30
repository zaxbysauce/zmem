"""Acceptance tests for the #515 opt-in selection policy controls."""

from __future__ import annotations

import atexit
from datetime import datetime, timezone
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
NS = "project:audit515-selection"

_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-515-selection-"))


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


class AuditSelectionPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-515-selection-case-"))
        self.query = "passive recall policy"
        self.ordinary_query = "weighted recall candidate"
        self.protected_id = self._add(
            "protected passive recall policy constraint", "constraint"
        )
        self.baseline_id = self._add(
            (self.ordinary_query + " ") * 2, "fact"
        )
        self.weighted_id = self._add(
            self.ordinary_query + " weaker", "fact"
        )
        self.tie_id = self._add(
            self.query + " ordinary azure candidate", "fact"
        )
        self.tie_peer_id = self._add(
            self.query + " ordinary terra candidate", "fact"
        )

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
            result.returncode, 0,
            "%s exited %d; stderr=%s" %
            (label, result.returncode, result.stderr.strip()[:400]),
        )
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            self.fail("%s stdout is not JSON: %s" % (label, exc))
        self.assertIsInstance(value, dict)
        return value

    def _add(self, content: str, row_type: str) -> str:
        payload = self._json(
            self._cli(
                "add", "--namespace", NS, "--type", row_type,
                "--content", content, "--signal", "test",
                "--confidence", "0.8", "--json",
            ),
            "seed add",
        )
        return str(payload["id"])

    def _prefetch(
        self,
        sid: str,
        extra_env: dict[str, object] | None = None,
        query: str | None = None,
        budget: int = 1500,
    ) -> dict:
        return self._json(
            self._cli(
                "prefetch", "--query", query or self.query, "--namespace", NS,
                "--session-id", sid, "--moment", "user_prompt",
                "--lane", "codex", "--for-injection", "--json",
                "--budget-tokens", str(budget), "--global-limit", "0",
                extra_env=extra_env,
            ),
            "prefetch",
        )

    @staticmethod
    def _result_ids(payload: dict) -> list[str]:
        ids = []
        for row in payload.get("results", []):
            if isinstance(row, dict) and row.get("id"):
                ids.append(str(row["id"]))
        return ids

    def _record_weighting_receipts(self) -> None:
        """Create three independent same-session assistant-use receipts."""
        for index in range(3):
            sid = "audit515-weight-" + uuid.uuid4().hex[:10]
            reserved = self._json(
                self._cli(
                    "prefetch", "--query", self.ordinary_query, "--namespace", NS,
                    "--session-id", sid, "--moment", "user_prompt",
                    "--lane", "codex", "--for-injection", "--json", "--reserve",
                ),
                "prefetch reserve",
            )
            reservation = str(reserved["reservation"])
            ack = self._json(
                self._cli("prefetch-ack", "--reservation", reservation),
                "prefetch ack",
            )
            self.assertIn(self.weighted_id, ack.get("committed", []))
            transcript = self.tmp / ("weight-%d.jsonl" % index)
            transcript.write_text(
                json.dumps({
                    "type": "message", "role": "assistant", "sessionId": sid,
                    "timestamp": datetime.now(timezone.utc).isoformat().replace(
                        "+00:00", "Z"
                    ),
                    "text": "used memory %s" % self.weighted_id,
                }) + "\n",
                encoding="utf-8",
            )
            receipt = self._json(
                self._cli(
                    "delivery-clear", "--session-id", sid, "--namespace", NS,
                    "--transcript", str(transcript), "--json",
                ),
                "delivery clear",
            ).get("receipt")
            self.assertIn(self.weighted_id, (receipt or {}).get("cited_ids", []))

    def test_default_controls_and_opt_ins_preserve_constraints_and_abstain_ties(self):
        baseline = self._prefetch(
            "audit515-default-" + uuid.uuid4().hex[:8],
            query=self.ordinary_query,
            budget=196,
        )
        baseline_ids = self._result_ids(baseline)
        self.assertEqual(
            baseline_ids,
            [self.baseline_id],
            "default one-slot policy selected unexpected ordinary IDs: %r" % baseline,
        )
        self.assertNotIn(self.weighted_id, baseline_ids)

        self._record_weighting_receipts()
        weighted = self._prefetch(
            "audit515-weighted-" + uuid.uuid4().hex[:8],
            {"ZMEM_INJECT_RECEIPT_WEIGHTING": "1"},
            self.ordinary_query,
            budget=196,
        )
        weighted_ids = self._result_ids(weighted)
        self.assertEqual(
            weighted_ids,
            [self.weighted_id],
            "receipt weighting did not change the one-slot ordinary ID: %r"
            % weighted,
        )

        # Independent protected/tie experiment: inspect only actual rendered
        # result rows.  Candidate IDs are pre-gate and cannot prove that a row
        # reached the host.
        control = self._prefetch("audit515-tied-control-" + uuid.uuid4().hex[:8])
        self.assertTrue(
            {self.protected_id, self.tie_id, self.tie_peer_id}
            <= set(self._result_ids(control)),
            "the abstention control must deliver the protected row and both ordinary rows",
        )
        abstained = self._prefetch(
            "audit515-abstain-" + uuid.uuid4().hex[:8],
            {
                "ZMEM_INJECT_ABSTAIN": "1",
                "ZMEM_INJECT_MARGIN": "1.0",
            },
            self.query,
        )
        abstained_ids = set(self._result_ids(abstained))
        self.assertNotIn(self.tie_id, abstained_ids)
        self.assertNotIn(self.tie_peer_id, abstained_ids)
        self.assertIn(
            self.protected_id,
            abstained_ids,
            "margin abstention removed the protected constraint from rendered results",
        )


if __name__ == "__main__":
    unittest.main()
