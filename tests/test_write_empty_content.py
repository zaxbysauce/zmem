"""Acceptance coverage for refusing empty writes (issues #548/#551)."""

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
from contextlib import closing
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STORE_PY = REPO_ROOT / "skills" / "memory" / "scripts" / "store.py"
NS = "project:write-empty-acceptance"


def _env(tmp: str) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith("ZMEM_")
        and key not in {"CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA"}
    }
    env.update({
        "ZMEM_STORE": str(Path(tmp) / "store.sqlite"),
        "ZMEM_DATA": tmp,
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "ZMEM_MODELS_DIR": str(Path(tmp) / "missing-models"),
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


def _rows(tmp: str) -> list[tuple]:
    db = Path(tmp) / "store.sqlite"
    uri = f"file:{db.as_posix()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return conn.execute(
            "SELECT id, content, update_of, superseded_at FROM memory "
            "WHERE namespace = ? ORDER BY rowid", (NS,)
        ).fetchall()


def _assert_refusal(test: unittest.TestCase, result: subprocess.CompletedProcess[str]) -> None:
    test.assertEqual(result.returncode, 2, result.stderr)
    test.assertEqual(result.stdout, "")
    lines = result.stderr.splitlines()
    test.assertEqual(len(lines), 1, result.stderr)
    test.assertTrue(lines[0].startswith("[zmem] refusing write:"), result.stderr)
    test.assertIn("empty", lines[0].lower(), result.stderr)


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
            ("format-only direct", "\u200b\ufeff", None),
            ("format-only stdin", "-", " \u2060\n"),
        ):
            with self.subTest(label=label):
                result = self._add(content, stdin=stdin)
                _assert_refusal(self, result)
        self.assertEqual(_rows(self.tmp), [])

    def test_update_empty_stdin_and_blank_direct_leave_original_live(self):
        original = "original live content"
        seeded = self._add(original)
        self.assertEqual(seeded.returncode, 0, seeded.stderr)
        row_id = _json(seeded.stdout).get("id")
        self.assertIsInstance(row_id, str)
        before = _rows(self.tmp)
        self.assertEqual(len(before), 1)
        self.assertEqual(before[0][1], original)
        for label, content, stdin in (
            ("empty stdin", "-", ""),
            ("blank direct", "   \t\n", None),
            ("format-only direct", "\u200b", None),
            ("format-only stdin", "-", " \ufeff\n"),
        ):
            with self.subTest(label=label):
                result = _run(self.env, "update", "--id", row_id,
                              "--content", content, "--json", stdin=stdin)
                _assert_refusal(self, result)
                self.assertEqual(_rows(self.tmp), before)
        current = _run(self.env, "get", "--id", row_id)
        self.assertEqual(current.returncode, 0, current.stderr)
        self.assertIn(original, current.stdout)
        self.assertNotIn("successor", current.stdout.lower())

    def test_nonempty_add_and_update_preserve_content(self):
        added = self._add("one-word")
        self.assertEqual(added.returncode, 0, added.stderr)
        row_id = _json(added.stdout).get("id")
        self.assertIsInstance(row_id, str)
        updated_content = "  two\u200d words  "
        updated = _run(self.env, "update", "--id", row_id,
                       "--content", updated_content, "--reason", "updated", "--json")
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertTrue(_json(updated.stdout).get("created_new"))
        rows = _rows(self.tmp)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1], "one-word")
        self.assertEqual(rows[1][1], updated_content)
        self.assertEqual(rows[1][2], rows[0][0])
        self.assertIsNotNone(rows[0][3])
        self.assertIsNone(rows[1][3])
        padded = self._add("  preserve add padding  ")
        self.assertEqual(padded.returncode, 0, padded.stderr)
        self.assertEqual(_rows(self.tmp)[-1][1], "  preserve add padding  ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
