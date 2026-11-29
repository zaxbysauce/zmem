"""Precision acceptance coverage for conditional contradiction links (#551)."""

from __future__ import annotations

import _store_guard  # noqa: F401
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
NS = "project:contra-precision"
SEED = "Always restore probe files with git checkout -- after every probe"
UNRELATED = "If release notes mention git checkout --, do not discuss repository recovery; use the deployment runbook"
LONG_UNRELATED = ("When a deployment incident is being documented, keep the release note concise "
                  "and link the runbook; do not alter the repository checkout or recovery procedure.")
STRIP = {"ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
         "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_SESSION"}


def _env(tmp: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STRIP}
    env.update({"ZMEM_STORE": str(Path(tmp) / "store.sqlite"), "ZMEM_DATA": tmp,
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "ZMEM_SESSION": "contra-precision",
                "PYTHONUTF8": "1"})
    return env


def _add(env: dict[str, str], content: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), "add", "--namespace", NS,
         "--type", "lesson", "--content", content, "--signal", "reviewer",
         "--confidence", "0.9", "--json"], capture_output=True, text=True,
        encoding="utf-8", env=env, timeout=180)


def _payload(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


class ConditionalContradictionPrecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-contra-precision-")
        self.env = _env(self.tmp)
        seeded = _add(self.env, SEED)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unrelated_negated_conditional_stores_without_contradiction_warning(self):
        for content in (UNRELATED, LONG_UNRELATED):
            with self.subTest(content=content):
                result = _add(self.env, content)
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = _payload(result.stdout)
                self.assertEqual(payload.get("result"), "stored", payload)
                warnings = json.dumps(payload.get("warnings") or [])
                self.assertNotIn(SEED, warnings)
                self.assertNotRegex(result.stderr, r"(?i)contradiction_link|contradiction link")


if __name__ == "__main__":
    unittest.main(verbosity=2)
