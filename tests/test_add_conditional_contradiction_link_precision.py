"""Precision acceptance coverage for conditional contradiction links (#551)."""

from __future__ import annotations

import _store_guard  # noqa: F401
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
NS = "project:contra-precision"
SEED = "Run the python test command from the repository root so imports resolve"
UNRELATED = "When the CI job fails, do not rerun the python command blindly"
LONG_SEED = ("Preserve the transaction journal during a database migration. Record the rollback "
             "identifier, then restore the payment ledger from its durable snapshot. The verified "
             "python command in the repository is part of the operator notes.")
LONG_DISTINCT = ("When an image batch exceeds memory, do not rerun the verified python command "
                 "from the repository. Lower the thumbnail resolution, record the rendering profile, "
                 "and resume from the media queue checkpoint after checking the object checksum.")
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


def _rows(tmp: str) -> list[tuple]:
    uri = f"file:{(Path(tmp) / 'store.sqlite').as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        return conn.execute(
            "SELECT content FROM memory WHERE namespace = ? ORDER BY rowid", (NS,)
        ).fetchall()


class ConditionalContradictionPrecisionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-contra-precision-")
        self.env = _env(self.tmp)
        seeded = _add(self.env, SEED)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_unrelated_negated_conditional_stores_without_contradiction_warning(self):
        result = _add(self.env, UNRELATED)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = _payload(result.stdout)
        self.assertEqual(payload.get("result"), "stored", payload)
        warnings = payload.get("warnings") or []
        self.assertFalse(
            any(isinstance(w, dict) and w.get("type") == "contradiction_link" for w in warnings),
            warnings,
        )
        self.assertNotIn("contradiction-link", result.stderr.lower())
        self.assertNotIn("contradiction link", result.stderr.lower())
        self.assertEqual(_rows(self.tmp), [(SEED,), (UNRELATED,)])

    def test_long_distinct_subject_pair_has_no_contradiction_link(self):
        self.assertGreaterEqual(len(LONG_SEED), 150)
        self.assertGreaterEqual(len(LONG_DISTINCT), 150)
        tmp = tempfile.mkdtemp(prefix="zmem-contra-long-")
        try:
            env = _env(tmp)
            seeded = _add(env, LONG_SEED)
            self.assertEqual(seeded.returncode, 0, seeded.stderr)
            result = _add(env, LONG_DISTINCT)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = _payload(result.stdout)
            self.assertEqual(payload.get("result"), "stored", payload)
            warnings = payload.get("warnings") or []
            self.assertFalse(
                any(isinstance(w, dict) and w.get("type") == "contradiction_link" for w in warnings),
                warnings,
            )
            self.assertNotIn("contradiction-link", result.stderr.lower())
            self.assertNotIn("contradiction link", result.stderr.lower())
            self.assertEqual([row[0] for row in _rows(tmp)], [LONG_SEED, LONG_DISTINCT])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
