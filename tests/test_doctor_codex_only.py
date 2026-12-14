"""Claude-native-memory applicability and effective-config tests."""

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
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR = REPO_ROOT / "skills" / "memory" / "scripts" / "doctor.py"
sys.path.insert(0, str(DOCTOR.parent))
import doctor  # noqa: E402
sys.path.insert(0, str(REPO_ROOT / "tests"))
from test_doctor import DoctorCliTest, DoctorInstallSkewTest  # noqa: E402


class DoctorCodexOnlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-392-codex-only-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.store = self.tmp / "store.sqlite"
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("CLAUDE_CONFIG_DIR", "ZMEM_STORE", "ZMEM_DATA",
                                 "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD")}
        self.env.update({
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "ZMEM_STORE": str(self.store),
            "ZMEM_DATA": str(self.tmp),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })

    def _doctor(self, env=None):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", str(DOCTOR), "--format", "json"],
            cwd=str(REPO_ROOT), env=env or self.env,
            capture_output=True, text=True, timeout=90,
        )
        self.assertTrue(result.stdout.strip(), result.stderr)
        return result, json.loads(result.stdout)

    @staticmethod
    def _native(report):
        return next(check for check in report["checks"]
                    if check["id"] == "claude-native-memory")

    def test_absent_claude_root_skips_and_doctor_exits_zero(self):
        result, report = self._doctor()
        check = self._native(report)
        self.assertEqual(check["status"], "skip")
        self.assertIn("no Claude Code installation detected", check["summary"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_claude_root_that_is_not_a_directory_skips(self):
        # The approved plan (AC6 option A): skip when the effective root is
        # not a directory, for the default root and for an override alike.
        # Final-critic F6: the check used to read settings that cannot exist
        # and report a failure.
        (self.home / ".claude").write_text("not a directory", encoding="utf-8")
        result, report = self._doctor()
        check = self._native(report)
        self.assertEqual(check["status"], "skip", check)
        self.assertIn("no Claude Code installation detected", check["summary"])
        self.assertEqual(result.returncode, 0, result.stderr)
        relocated = self.tmp / "relocated-file"
        relocated.write_text("not a directory", encoding="utf-8")
        result, report = self._doctor(dict(self.env, CLAUDE_CONFIG_DIR=str(relocated)))
        self.assertEqual(self._native(report)["status"], "skip", self._native(report))

    def test_present_claude_root_without_disabling_setting_fails(self):
        config = self.home / ".claude"
        config.mkdir()
        result, report = self._doctor()
        check = self._native(report)
        self.assertEqual(check["status"], "fail")
        inspected = [item["path"] for item in check["details"]["inspected"]]
        self.assertTrue(any(path.startswith(str(config)) for path in inspected),
                        inspected)
        self.assertFalse(any("relocated" in path for path in inspected), inspected)
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_kill_switch_passes_without_claude_installation(self):
        env = dict(self.env, CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
        result, report = self._doctor(env)
        self.assertEqual(self._native(report)["status"], "pass")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_relocated_config_root_with_enabled_native_memory_fails(self):
        relocated = self.tmp / "relocated"
        relocated.mkdir()
        (relocated / "settings.json").write_text(
            json.dumps({"autoMemoryEnabled": True}), encoding="utf-8")
        (relocated / "plugins").mkdir()
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(relocated))
        result, report = self._doctor(env)
        check = self._native(report)
        self.assertEqual(check["status"], "fail", check)
        inspected = [item["path"] for item in check["details"]["inspected"]]
        self.assertTrue(any(path.startswith(str(relocated)) for path in inspected),
                        inspected)
        self.assertFalse(any(str(self.home) in path for path in inspected),
                        inspected)
        self.assertEqual(result.returncode, 1, result.stderr)
        # Plan-critic PC-9 (round 2): the human-facing advice must not point
        # at the default location the relocated install does not read.
        self.assertIn("Disable Claude native memory", json.dumps(report["recommendations"]))
        self.assertNotIn("~/.claude/settings", json.dumps(report["recommendations"]))

    def test_whitespace_only_override_uses_default_root(self):
        # Inspection and advice share one predicate: a whitespace-only
        # override counts as unset everywhere.
        config = self.home / ".claude"
        config.mkdir()
        env = dict(self.env, CLAUDE_CONFIG_DIR="   ")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "   "}):
            self.assertEqual(doctor._effective_claude_config_dir(self.home)[0], config)
            retention = doctor._check_session_retention(self.home)
        self.assertIn("~/.claude/settings.json", retention["summary"], retention)
        result, report = self._doctor(env)
        self.assertEqual(self._native(report)["status"], "fail")
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_install_skew_class_restores_ambient_override(self):
        # Plan-critic PC-11: the class clears the variable for its tests and
        # must put the ambient value back afterwards.
        hostile = self.tmp / "ambient-relocated"
        hostile.mkdir()
        case = DoctorInstallSkewTest("test_duplicate_install_is_fail_duplicate_install")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(hostile)}):
            case.setUp()
            self.assertNotIn("CLAUDE_CONFIG_DIR", os.environ)
            case.tearDown()
            # The restore is registered as a cleanup, which tearDown does not run.
            case.doCleanups()
            self.assertEqual(os.environ.get("CLAUDE_CONFIG_DIR"), str(hostile))

    def test_empty_override_uses_default_root(self):
        config = self.home / ".claude"
        config.mkdir()
        env = dict(self.env, CLAUDE_CONFIG_DIR="")
        result, report = self._doctor(env)
        self.assertEqual(self._native(report)["status"], "fail")
        self.assertEqual(result.returncode, 1, result.stderr)

    def test_shared_clean_pass_builder_strips_hostile_override(self):
        config = self.home / ".claude"
        config.mkdir()
        (config / "settings.json").write_text(
            json.dumps({"autoMemoryEnabled": False}), encoding="utf-8")
        builder = DoctorCliTest.__new__(DoctorCliTest)
        builder.home = self.home
        builder.bin = self.tmp / "bin"
        builder.bin.mkdir()
        child_env = builder._base_env()
        child_env.update({
            "ZMEM_STORE": str(self.store),
            "ZMEM_DATA": str(self.tmp),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        self.assertNotIn("CLAUDE_CONFIG_DIR", child_env)
        hostile = self.tmp / "hostile-relocated"
        hostile.mkdir()
        (hostile / "plugins").mkdir()
        (hostile / "settings.json").write_text(
            json.dumps({"autoMemoryEnabled": True}), encoding="utf-8")
        hostile_env = dict(child_env, CLAUDE_CONFIG_DIR=str(hostile))
        result, report = self._doctor(child_env)
        self.assertEqual(self._native(report)["status"], "pass")
        self.assertEqual(result.returncode, 0, result.stderr)
        direct_result, direct_report = self._doctor(hostile_env)
        self.assertEqual(self._native(direct_report)["status"], "fail")
        self.assertEqual(direct_result.returncode, 1, direct_result.stderr)

    def test_sibling_checks_use_the_relocated_root(self):
        # Phase 4.2 sweep: the other Claude-scoped checks must not decide
        # "no Claude Code installation" from the default directory alone.
        relocated = self.tmp / "relocated-sibling"
        relocated.mkdir()
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(relocated))
        result, report = self._doctor(env)
        retention = next(check for check in report["checks"]
                         if check["id"] == "session-retention")
        self.assertNotEqual(retention["status"], "skip", retention)
        # Plan-critic PC-9: the advice names the file that was inspected, not
        # the default location the relocated install does not read.
        self.assertIn(str(relocated / "settings.json"), retention["summary"], retention)
        self.assertNotIn("~/.claude/settings.json", retention["summary"], retention)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(relocated)}):
            registries = doctor._check_plugin_registries(self.home, REPO_ROOT)
        registry_checks = registries["details"]["registries"]  # keyed by host
        claude_registry = str(relocated / "plugins" / "installed_plugins.json")
        self.assertEqual(registry_checks["claude"]["path"], claude_registry, registries)
        zcode_registry = str(self.home / ".zcode" / "cli" / "plugins" / "installed_plugins.json")
        self.assertEqual(registry_checks["zcode"]["path"], zcode_registry, registries)

    def test_default_root_advice_keeps_the_default_location(self):
        config = self.home / ".claude"
        config.mkdir()
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(doctor._effective_claude_config_dir(self.home)[0], config)
            retention = doctor._check_session_retention(self.home)
        self.assertEqual(retention["status"], "pass", retention)
        self.assertIn("~/.claude/settings.json", retention["summary"], retention)

    def test_ambient_override_does_not_leak_into_shared_builder(self):
        # The in-process assertion that the shared child environment drops
        # CLAUDE_CONFIG_DIR must hold under an ambient override as well.
        config = self.home / ".claude"
        config.mkdir()
        builder = DoctorCliTest.__new__(DoctorCliTest)
        builder.home = self.home
        builder.bin = self.tmp / "bin"
        builder.bin.mkdir()
        hostile = self.tmp / "hostile-relocated"
        hostile.mkdir()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(hostile)}):
            child_env = builder._base_env()
            effective = doctor._effective_claude_config_dir(self.home)[0]
        self.assertNotIn("CLAUDE_CONFIG_DIR", child_env)
        self.assertEqual(effective, hostile)


if __name__ == "__main__":
    suite = unittest.TestSuite()
    for name, obj in sorted(globals().items()):
        if (isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                and obj.__module__ == __name__):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(obj))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
