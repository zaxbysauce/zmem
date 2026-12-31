"""The host refresh installs into the effective Claude Code root.

Every destination is under a temp directory; the operator home is injected.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

from test_refresh_hosts import (  # noqa: E402
    VERSION,
    _claude_v2,
    _json_bytes,
    _make_checkout,
    _write,
    _zcode_v1,
    refresh_hosts,
)

CLAUDE_CACHE = Path("plugins/cache/zmem/zmem") / VERSION
CLAUDE_REGISTRY = Path("plugins/installed_plugins.json")


def _snapshot(root: Path) -> dict:
    """Every file and directory below root, the refresh lock excluded."""
    return {
        path.relative_to(root).as_posix():
            None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
        if path.name != refresh_hosts._REFRESH_LOCK_NAME
    }


class ClaudeRootRefreshTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(
            tempfile.mkdtemp(prefix="zmem-refresh-ccd-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.checkout = _make_checkout(self.tmp)
        self.home = self.tmp / "fake-home"
        self.home.mkdir()
        self.moved = self.tmp / "moved clau\u00e9"
        self.report = self.tmp / "report.json"
        _write(self.home / ".zcode/cli/plugins/installed_plugins.json",
               _json_bytes(_zcode_v1()))
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def _seed(self, root: Path) -> None:
        _write(root / CLAUDE_REGISTRY, _json_bytes(_claude_v2()))

    def _main(self, value, *args: str, report: Path | None = None):
        if value is not None:
            os.environ["CLAUDE_CONFIG_DIR"] = str(value)
        argv = ["--checkout", str(self.checkout),
                "--report", str(report or self.report), *args]
        stderr = io.StringIO()
        with mock.patch.object(refresh_hosts.Path, "home",
                               return_value=self.home):
            with contextlib.redirect_stderr(stderr):
                status = refresh_hosts.main(argv)
        return status, stderr.getvalue()

    def _entry(self, root: Path) -> dict:
        document = json.loads((root / CLAUDE_REGISTRY).read_text(encoding="utf-8"))
        return document["plugins"]["zmem@zmem"][0]

    def _assert_installed(self, root: Path) -> None:
        self.assertTrue((root / CLAUDE_CACHE / "hooks/zmem-recall.sh").is_file())
        self.assertEqual(self._entry(root)["installPath"], str(root / CLAUDE_CACHE))
        rows = json.loads(self.report.read_text(encoding="utf-8"))["hosts"]
        row = next(r for r in rows if r["host"] == "claude")
        self.assertEqual(row["cacheRoot"], str(root / CLAUDE_CACHE))
        self.assertEqual(row["registryPath"], str(root / CLAUDE_REGISTRY))

    def test_installs_under_the_relocated_root_only(self):
        self._seed(self.moved)
        self._seed(self.home / ".claude")
        default_before = _snapshot(self.home / ".claude")
        status, error = self._main(self.moved)
        self.assertEqual(status, 0, error)
        self._assert_installed(self.moved)
        self.assertEqual(_snapshot(self.home / ".claude"), default_before)

    def test_works_without_any_default_claude_directory(self):
        self._seed(self.moved)
        status, error = self._main(self.moved, "--hosts", "claude")
        self.assertEqual(status, 0, error)
        self._assert_installed(self.moved)
        self.assertFalse((self.home / ".claude").exists())

    def test_tilde_and_relative_values(self):
        for value, root in (("~/moved", self.home / "moved"),
                            ("rel-root", self.tmp / "rel-root")):
            with self.subTest(value):
                self._seed(root)
                previous = os.getcwd()
                os.chdir(self.tmp)
                try:
                    status, error = self._main(value, "--hosts", "claude")
                finally:
                    os.chdir(previous)
                self.assertEqual(status, 0, error)
                self._assert_installed(root)

    def test_blank_value_uses_the_default_root(self):
        self._seed(self.home / ".claude")
        status, error = self._main("   ", "--hosts", "claude")
        self.assertEqual(status, 0, error)
        self._assert_installed(self.home / ".claude")

    def test_missing_relocated_root_fails_and_writes_nowhere(self):
        self._seed(self.home / ".claude")
        before = _snapshot(self.home)
        status, error = self._main(self.moved)
        self.assertEqual(status, 1)
        self.assertIn(str(self.moved / CLAUDE_REGISTRY), error)
        self.assertFalse(self.moved.exists())
        self.assertEqual(_snapshot(self.home), before)

    def test_unresolvable_value_fails_only_a_claude_refresh(self):
        self._seed(self.home / ".claude")
        before = _snapshot(self.home / ".claude")
        status, error = self._main("~zmem-no-such-user", "--hosts", "claude")
        self.assertEqual(status, 1)
        self.assertIn("CLAUDE_CONFIG_DIR", error)
        self.assertEqual(_snapshot(self.home / ".claude"), before)
        status, error = self._main(None, "--hosts", "zcode")
        self.assertEqual(status, 0, error)

    def test_parent_traversal_is_rejected(self):
        self._seed(self.moved)
        before = _snapshot(self.moved)
        (self.tmp / "other").mkdir()
        status, error = self._main(
            str(self.tmp / "other") + os.sep + ".." + os.sep + self.moved.name,
            "--hosts", "claude")
        self.assertEqual(status, 1)
        self.assertIn("parent traversal", error)
        self.assertEqual(_snapshot(self.moved), before)

    def _symlink(self, link: Path, target: Path) -> None:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink creation unavailable: {exc}")

    def test_symlinked_relocated_root_is_rejected(self):
        self._seed(self.moved)
        before = _snapshot(self.moved)
        self._symlink(self.tmp / "link", self.moved)
        status, error = self._main(self.tmp / "link", "--hosts", "claude")
        self.assertEqual(status, 1)
        self.assertIn("symlink", error)
        self.assertEqual(_snapshot(self.moved), before)

    def test_symlink_below_the_relocated_root_is_rejected(self):
        outside = self.tmp / "outside"
        _write(outside / "installed_plugins.json", _json_bytes(_claude_v2()))
        before = _snapshot(outside)
        self.moved.mkdir()
        self._symlink(self.moved / "plugins", outside)
        status, error = self._main(self.moved, "--hosts", "claude")
        self.assertEqual(status, 1)
        self.assertIn("symlink", error)
        self.assertEqual(_snapshot(outside), before)

    def test_root_inside_another_host_cache_is_rejected(self):
        inside = (self.home / ".zcode/cli/plugins/cache/zmem/zmem"
                  / VERSION / "nested")
        self._seed(inside)
        before = _snapshot(self.home)
        status, error = self._main(inside, "--hosts", "claude,zcode")
        self.assertEqual(status, 1)
        self.assertIn("overlaps", error)
        self.assertEqual(_snapshot(self.home), before)

    def test_dry_run_writes_nothing(self):
        self._seed(self.moved)
        before = _snapshot(self.moved)
        status, error = self._main(self.moved, "--hosts", "claude", "--dry-run")
        self.assertEqual(status, 0, error)
        self.assertEqual(_snapshot(self.moved), before)

    def test_report_inside_the_relocated_cache_is_rejected(self):
        self._seed(self.moved)
        before = _snapshot(self.moved)
        report = self.moved / "plugins/cache/zmem/zmem/report.json"
        status, error = self._main(self.moved, "--hosts", "claude",
                                   report=report)
        self.assertEqual(status, 1)
        self.assertIn("report path is inside claude cache", error)
        self.assertEqual(_snapshot(self.moved), before)

    def test_failed_replacement_rolls_back_the_relocated_root(self):
        self._seed(self.moved)
        before = _snapshot(self.moved)
        real_replace = os.replace
        zcode_registry = str(self.home / ".zcode/cli/plugins/installed_plugins.json")

        def replace(source, destination):
            if str(destination) == zcode_registry:
                raise OSError("injected")
            return real_replace(source, destination)

        with mock.patch.object(refresh_hosts.os, "replace", replace):
            status, error = self._main(self.moved, "--hosts", "claude,zcode")
        self.assertEqual(status, 1)
        self.assertIn("injected", error)
        # Empty parents the run created are removed with the rest.
        self.assertEqual(_snapshot(self.moved), before)

    def test_stale_staged_temp_in_the_relocated_root_is_swept(self):
        self._seed(self.moved)
        stale = (self.moved / "plugins/cache/zmem/zmem"
                 / (".zmem-refresh-claude-cache-" + "a" * 32))
        stale.mkdir(parents=True)
        status, error = self._main(self.moved, "--hosts", "claude")
        self.assertEqual(status, 0, error)
        self.assertFalse(stale.exists())


if __name__ == "__main__":
    unittest.main()
