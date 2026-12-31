"""mine-history reads transcripts from the effective Claude Code root."""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))

import history_mining  # noqa: E402
from _claude_config_cases import CASES, case_env  # noqa: E402


class TranscriptRootTest(unittest.TestCase):
    def test_case_table(self):
        for case in CASES:
            with self.subTest(case["name"]), case_env(case) as root:
                actual = history_mining.resolve_transcript_root()
                if case["config"] is None:
                    # Unresolvable: the literal value is named, never ~/.claude.
                    self.assertEqual(actual, Path(case["value"]) / "projects")
                else:
                    self.assertEqual(
                        os.path.abspath(actual),
                        str(root / case["config"] / "projects"))

    def test_transcript_dir_flag_wins(self):
        case = next(c for c in CASES if c["name"] == "absolute")
        with case_env(case) as root:
            self.assertEqual(
                history_mining.resolve_transcript_root(str(root / "flag")),
                root / "flag")

    def test_cli_scans_the_relocated_projects_directory(self):
        tmp = Path(tempfile.mkdtemp(prefix="zmem-ccd-mine-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        home, relocated = tmp / "home", tmp / "moved claude"
        folder = relocated / "projects" / "-some-project"
        folder.mkdir(parents=True)
        home.mkdir()
        (folder / "one.jsonl").write_text(
            json.dumps({"type": "user", "message": {
                "role": "user", "content": "hello"}}) + "\n",
            encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith("ZMEM_")}
        env.update({
            "HOME": str(home), "USERPROFILE": str(home),
            "CLAUDE_CONFIG_DIR": str(relocated),
            "ZMEM_STORE": str(tmp / "store.sqlite"), "ZMEM_DATA": str(tmp),
            "ZMEM_MODELS_DIR": str(tmp / "no-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(SCRIPTS / "store.py"),
             "mine-history", "--all-projects", "--json"],
            cwd=str(tmp), env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["scanned"]["files"], 1,
                         result.stdout)


if __name__ == "__main__":
    unittest.main()
