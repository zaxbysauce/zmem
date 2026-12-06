"""Regression probes for release-gate tests under inherited environments.

Run with: python tests/test_release_gate_environment.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path


TESTS = Path(__file__).resolve().parent
FEEDBACK = TESTS / "test_release_gate_feedback.py"
_GIT_INDEXED = re.compile(r"^GIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+)$", re.I)


def _isolated_env() -> dict[str, str]:
    """Keep caller state while removing only indexed Git config overrides."""
    return {key: value for key, value in os.environ.items()
            if not _GIT_INDEXED.fullmatch(key)}


def _run_tests(*names: str, env: dict[str, str]) -> int:
    """Run selected methods in one bounded child; let output stream normally."""
    # The selected suite may run six Git calls (60 s each) and two gate
    # calls (120 s each). Give their own deadlines and cleanup time to fire
    # before timing out the enclosing runner.
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(FEEDBACK), *names],
        cwd=str(TESTS.parent), env=env, timeout=660, stdin=subprocess.DEVNULL)
    return result.returncode


class ReleaseGateEnvironmentTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows environment restoration case")
    def test_environment_patch_preserves_inherited_empty_git_value(self):
        env = _isolated_env()
        env.update({
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "test.fixtureValue",
            "GIT_CONFIG_VALUE_0": "",
            "PYTHONIOENCODING": "utf-8",
        })
        self.assertEqual(
            _run_tests(
                "IndeterminateInputsTest.test_empty_tag_universe_fails_closed_in_github_actions",
                "IndeterminateInputsTest.test_empty_tag_universe_synthetic_fixture_stays_informational",
                env=env),
            0,
            "patching GITHUB_ACTIONS must not corrupt inherited Git config "
            "before the following scratch-repository test",
        )

    def test_utf8_child_handles_conflicting_python_io_encoding(self):
        env = _isolated_env()
        env["PYTHONIOENCODING"] = "cp1252"
        self.assertEqual(
            _run_tests(
                "CollisionMatchingTest.test_equal_version_reemit_passes_fresh_and_bump_names_retag_remedy",
                env=env),
            0,
            "release-gate subprocess output must decode as UTF-8 even when "
            "the inherited Python I/O encoding is cp1252",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
