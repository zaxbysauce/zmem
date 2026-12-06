"""Regression checks for cmd.exe argument screening."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import _store_guard  # noqa: E402,F401 (issue #244 test wiring guard)
from storelib import opcmds  # noqa: E402


class CmdScreeningTest(unittest.TestCase):
    def test_unsupported_script_path_tokens_fail_closed_for_cmd(self):
        unsupported = ("%TEMP%", "bang!path", "caret^path", 'quote"path', "café")
        for shell in (None, "cmd"):
            for token in unsupported:
                with self.subTest(shell=shell, token=token), mock.patch.object(
                    opcmds.os, "name", "nt"
                ):
                    rendered = opcmds.render_command(
                        ["python.exe", f"C:/scripts/{token}/run.py", "screen"],
                        shell=shell,
                    )
                    self.assertEqual(rendered["shell"], "PowerShell")
                    self.assertEqual(rendered["action_cmd"], "")
                    self.assertTrue(rendered["action_powershell"])

    def test_supported_script_path_has_cmd_form(self):
        with mock.patch.object(opcmds.os, "name", "nt"):
            rendered = opcmds.render_command(
                ["python.exe", "C:/scripts/plain/run.py", "screen"], shell="cmd"
            )

        self.assertTrue(rendered["action_cmd"])


if __name__ == "__main__":
    unittest.main()
