"""Acceptance coverage for refusing empty writes (issues #548/#551)."""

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
NS = "project:write-empty-acceptance"
STRIP = {
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_SESSION",
}


def _env(tmp: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in STRIP}
    env.update({
        "ZMEM_STORE": str(Path(tmp) / "store.sqlite"),
        "ZMEM_DATA": tmp,
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_SESSION": "write-empty-test",
        "PYTHONUTF8": "1",
    })
    return env


def _run(env: dict[str, str], *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(STORE_PY), *args],
        input=stdin, capture_output=True, text=True, encoding="utf-8", env=env,
        timeout=180,
    )


def _json(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


class EmptyWriteAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-empty-write-")
        self.env = _env(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, content: str, *, stdin: str | None = None):
        return _run(self.env, "add", "--namespace", NS, "--type", "lesson",
                    "--content", content, "--signal", "reviewer",
                    "--confidence", "0.9", "--json", stdin=stdin)

    def test_add_empty_stdin_and_direct_blank_inputs_refuse_without_rows(self):
        for label, content, stdin in (
            ("empty stdin", "-", ""),
            ("empty direct", "", None),
            ("whitespace direct", " \t\r\n ", None),
        ):
            with self.subTest(label=label):
                result = self._add(content, stdin=stdin)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertRegex(result.stderr, r"(?m)^\[zmem\] refusing write:.*empty")
        listed = _run(self.env, "list", "--namespace", NS, "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertNotIn(NS, listed.stdout)
        self.assertEqual(_json(listed.stdout).get("memories", []), [])

    def test_update_empty_stdin_and_blank_direct_leave_original_live(self):
        original = "original live content"
        seeded = self._add(original)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        row_id = _json(seeded.stdout).get("id")
        self.assertIsInstance(row_id, str)
        for label, content, stdin in (
            ("empty stdin", "-", ""),
            ("blank direct", "   \t\n", None),
        ):
            with self.subTest(label=label):
                result = _run(self.env, "update", "--id", row_id,
                              "--content", content, "--json", stdin=stdin)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertRegex(result.stderr, r"(?m)^\[zmem\] refusing write:.*empty")
        current = _run(self.env, "get", "--id", row_id, "--json")
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertIn(original, current.stdout)
        self.assertNotIn("successor", current.stdout.lower())

    def test_nonempty_add_and_update_preserve_content(self):
        added = self._add("one-word")
        self.assertEqual(added.returncode, 0, added.stderr)
        row_id = _json(added.stdout).get("id")
        self.assertIsInstance(row_id, str)
        updated_content = "  two words  "
        updated = _run(self.env, "update", "--id", row_id,
                       "--content", updated_content, "--json")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertIn(updated_content, updated.stdout)
        got = _run(self.env, "get", "--id", row_id, "--json")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(updated_content, got.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
