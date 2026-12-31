"""plugin-registries reports an unreadable registry as unreadable, not absent.

The failure is injected at os.stat for the one registry path, so the check
discriminates on every platform and also when the tests run as root.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "memory" / "scripts"))
import doctor  # noqa: E402


class UnreadableRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-registry-unreadable-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.relocated = self.tmp / "moved-claude"
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.relocated)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _check(self, registry: Path) -> dict:
        registry.parent.mkdir(parents=True)
        registry.write_text('{"version": 1, "plugins": []}', encoding="utf-8")
        real_stat = os.stat
        denied = str(registry)

        def stat(path, *args, **kwargs):
            if not isinstance(path, int) and os.fspath(path) == denied:
                raise PermissionError(13, "Permission denied", denied)
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(os, "stat", stat):
            return doctor._check_plugin_registries(self.home, REPO_ROOT)

    def _assert_unreadable(self, check: dict, host: str) -> None:
        record = check["details"]["registries"][host]
        self.assertEqual(record["status"], "warn", check)
        [warning] = record["warnings"]
        self.assertEqual(warning["kind"], "registry-unreadable", check)
        self.assertIn("PermissionError", warning["reason"])
        self.assertEqual(check["status"], "warn", check)

    def test_claude_registry(self):
        self._assert_unreadable(
            self._check(self.relocated / "plugins" / "installed_plugins.json"),
            "claude")

    def test_zcode_registry(self):
        self._assert_unreadable(
            self._check(self.home / ".zcode" / "cli" / "plugins"
                        / "installed_plugins.json"),
            "zcode")

    def test_absent_registries_still_skip(self):
        check = doctor._check_plugin_registries(self.home, REPO_ROOT)
        self.assertEqual(check["status"], "skip", check)


if __name__ == "__main__":
    unittest.main()
