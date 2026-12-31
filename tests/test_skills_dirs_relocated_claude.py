"""The default skills directories include a relocated Claude Code's `skills`."""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))

# storelib freezes the store path at import: pin it to a temp directory first.
_DATA = tempfile.mkdtemp(prefix="zmem-ccd-skills-")
atexit.register(shutil.rmtree, _DATA, True)
os.environ["ZMEM_STORE"] = str(Path(_DATA) / "store.sqlite")
os.environ["ZMEM_DATA"] = _DATA

import doctor  # noqa: E402
import host  # noqa: E402
from storelib import schema  # noqa: E402
from _claude_config_cases import CASES, case_env  # noqa: E402


def _expected(root: Path, case: dict) -> list[str]:
    home = root / "home"
    dirs = [home / ".codex" / "skills", home / ".claude" / "skills"]
    if case["skills"] is not None:
        dirs.append(root / case["skills"] / "skills")
    dirs += [home / ".zcode" / "skills", home / ".config" / "opencode" / "skills"]
    return [str(path) for path in dirs]


class SkillsDirsTest(unittest.TestCase):
    def test_host_resolver(self):
        for case in CASES:
            with self.subTest(case["name"]), case_env(case) as root:
                self.assertEqual(
                    [str(p) for p in host.resolve_skills_dirs()],
                    _expected(root, case))

    def test_schema_resolver_with_and_without_host_module(self):
        for case in CASES:
            with self.subTest(case["name"]), case_env(case) as root:
                self.assertEqual(
                    [str(p) for p in schema._resolve_skills_dirs()],
                    _expected(root, case))
                with mock.patch.object(schema, "_host", None):
                    self.assertEqual(
                        [str(p) for p in schema._resolve_skills_dirs()],
                        _expected(root, case))

    def test_doctor_agrees_on_the_effective_root(self):
        for case in CASES:
            with self.subTest(case["name"]), case_env(case) as root:
                path, error = doctor._effective_claude_config_dir(root / "home")
                if case["config"] is None:
                    self.assertIsNotNone(error)
                else:
                    self.assertIsNone(error)
                    self.assertEqual(os.path.abspath(path), str(root / case["config"]))

    def test_explicit_list_wins_unchanged(self):
        case = next(c for c in CASES if c["name"] == "absolute")
        with case_env(case) as root:
            os.environ["ZMEM_SKILLS_DIRS"] = str(root / "only")
            self.assertEqual(host.resolve_skills_dirs(), [root / "only"])
            self.assertEqual(schema._resolve_skills_dirs(), [root / "only"])
            with mock.patch.object(schema, "_host", None):
                self.assertEqual(schema._resolve_skills_dirs(), [root / "only"])

    def test_symlink_to_the_default_root_adds_nothing(self):
        case = next(c for c in CASES if c["name"] == "same as default")
        with case_env(case) as root:
            link = root / "linked"
            try:
                link.symlink_to(root / "home" / ".claude", target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")
            os.environ["CLAUDE_CONFIG_DIR"] = str(link)
            self.assertEqual(
                [str(p) for p in host.resolve_skills_dirs()], _expected(root, case))


if __name__ == "__main__":
    unittest.main()
