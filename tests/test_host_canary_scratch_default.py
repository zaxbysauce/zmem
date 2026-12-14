"""Regression tests for default host-canary scratch cleanup (issue #392)."""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import importlib.util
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
CANARY = REPO_ROOT / "scripts" / "host_canary.py"


def _load_canary():
    spec = importlib.util.spec_from_file_location("host_canary_scratch_test", CANARY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CanaryScratchDefaultTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-392-canary-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.temp_root = self.tmp / "redirected-temp"
        self.temp_root.mkdir()
        self.repo_tmp = REPO_ROOT / "tmp"
        self.repo_tmp_existed = self.repo_tmp.exists()

    def _run(self, *args):
        env = {k: v for k, v in os.environ.items()
               if k not in ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_CONFIG_DIR")}
        env.update({
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "TMPDIR": str(self.temp_root),
            "TEMP": str(self.temp_root),
            "TMP": str(self.temp_root),
            "ZMEM_STORE": str(self.tmp / "decoy.sqlite"),
            "ZMEM_DATA": str(self.tmp / "decoy-data"),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        })
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(CANARY), *args],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
            timeout=180,
        )

    def test_default_self_test_uses_redirected_temp_and_cleans(self):
        proc = self._run("--host", "claude", "--self-test")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("verdict=pass", proc.stdout)
        store = Path(proc.stdout.rsplit("store=", 1)[1].split()[0])
        scratch = store.parents[0]
        self.assertTrue(store.resolve().is_relative_to(self.temp_root.resolve()))
        self.assertFalse(scratch.exists())
        self.assertEqual(self.repo_tmp.exists(), self.repo_tmp_existed)

    def test_explicit_data_dir_is_kept(self):
        explicit = self.tmp / "explicit"
        proc = self._run("--host", "claude", "--self-test", "--data-dir", str(explicit))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(explicit.is_dir())
        self.assertTrue((explicit / "store.sqlite").is_file())

    def test_default_lane_cleans_up(self):
        proc = self._run("--host", "codex", "--lane", "codex-trust")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(any(path.name.startswith("zmem-lane-")
                             for path in self.temp_root.iterdir()))
        self.assertEqual(self.repo_tmp.exists(), self.repo_tmp_existed)

    def test_early_failing_self_test_cleans_up(self):
        proc = self._run("--host", "claude", "--self-test",
                         "--plugin-root", str(self.tmp / "missing-plugin"))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse(any(path.name.startswith("zmem-canary-")
                             for path in self.temp_root.iterdir()))

    def test_probe_store_path_cleans_up(self):
        proc = self._run("--host", "claude", "--probe-store-path")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("mode=probe", proc.stdout)
        self.assertFalse(any(path.name.startswith("zmem-canary-")
                             for path in self.temp_root.iterdir()))

    def test_repeated_in_process_main_calls_have_no_stale_registration(self):
        module = _load_canary()
        env = {k: v for k, v in os.environ.items()
               if k not in ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_CONFIG_DIR")}
        env.update({
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "TMPDIR": str(self.temp_root),
            "TEMP": str(self.temp_root),
            "TMP": str(self.temp_root),
            "ZMEM_STORE": str(self.tmp / "decoy.sqlite"),
            "ZMEM_DATA": str(self.tmp / "decoy-data"),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        })
        old = {k: os.environ.get(k) for k in env}
        try:
            os.environ.update(env)
            with mock.patch("sys.stdout"):
                self.assertEqual(module.main(["--host", "claude", "--probe-store-path"]), 0)
                self.assertFalse(any(path.name.startswith("zmem-canary-")
                                     for path in self.temp_root.iterdir()))
                self.assertEqual(module.main(["--host", "claude", "--probe-store-path"]), 0)
            self.assertFalse(any(path.name.startswith("zmem-canary-")
                                 for path in self.temp_root.iterdir()))
        finally:
            for key in env:
                if old[key] is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old[key]

    def test_hermes_lanes_that_return_early_clean_up_their_scratch(self):
        # Plan-critic PC-5, carried to the implementation review: a Hermes
        # lane that returns before any probe (no executable, so skip; an
        # unusable executable, so a measurement failure) leaves no scratch
        # directory behind. The lane's own copies live under that directory.
        module = _load_canary()
        env = {k: v for k, v in os.environ.items()
               if k not in ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_CONFIG_DIR")}
        env.update({
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "TMPDIR": str(self.temp_root),
            "TEMP": str(self.temp_root),
            "TMP": str(self.temp_root),
            "ZMEM_STORE": str(self.tmp / "decoy.sqlite"),
            "ZMEM_DATA": str(self.tmp / "decoy-data"),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        absent = self.tmp / "no-hermes"
        unusable = self.tmp / "bad-hermes"
        unusable.mkdir()
        (unusable / "hermes").write_bytes(b"not an executable\n")
        old = {k: os.environ.get(k) for k in env}
        codes = []
        try:
            os.environ.update(env)
            with mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                for lane, root in (("hermes-gateway", absent),
                                   ("hermes-provider-mode", absent),
                                   ("hermes-compat-mode", absent),
                                   ("hermes-gateway", unusable),
                                   ("hermes-provider-mode", unusable)):
                    codes.append(module.main(
                        ["--host", "hermes", "--lane", lane,
                         "--hermes-root", str(root)]))
        finally:
            for key in env:
                if old[key] is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old[key]
        self.assertTrue(codes)
        self.assertFalse(any(path.name.startswith(("zmem-lane-", "zmem-canary-"))
                             for path in self.temp_root.iterdir()),
                         sorted(path.name for path in self.temp_root.iterdir()))
        self.assertEqual(self.repo_tmp.exists(), self.repo_tmp_existed)

    def test_hermes_lanes_that_fail_midway_clean_up_their_scratch(self):
        # Plan-critic PC-5, round 2: the exits that happen after the lane has
        # set up its isolated home and seeded a store: a failed seed, a probe
        # deadline, an exception inside the probe, and an exception while the
        # lane is still setting up. Each leaves no scratch directory.
        module = _load_canary()
        env = {k: v for k, v in os.environ.items()
               if k not in ("ZMEM_STORE", "ZMEM_DATA", "CLAUDE_CONFIG_DIR")}
        env.update({
            "HOME": str(self.tmp / "home"),
            "USERPROFILE": str(self.tmp / "home"),
            "TMPDIR": str(self.temp_root),
            "TEMP": str(self.temp_root),
            "TMP": str(self.temp_root),
            "ZMEM_STORE": str(self.tmp / "decoy.sqlite"),
            "ZMEM_DATA": str(self.tmp / "decoy-data"),
            "ZMEM_MODELS_DIR": str(self.tmp / "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
        })
        root = self.tmp / "hermes-root"
        root.mkdir()
        (root / "hermes").write_bytes(b"not an executable\n")
        head = "cdf4c76" + "0" * 32

        def measured(argv, **kwargs):
            # A host that measures cleanly and then, for a chat probe, hits
            # its deadline (the runner answers None).
            argv = [str(a) for a in argv]
            if argv[-1] == "--version":
                return subprocess.CompletedProcess(argv, 0, b"Hermes 0.21.1\n", b"")
            if "rev-parse" in argv:
                return subprocess.CompletedProcess(argv, 0, head, b"")
            return None

        def lane(name):
            return ["--host", "hermes", "--lane", name,
                    "--hermes-root", str(root)]

        # Every case measures the host cleanly (the fake executable cannot
        # start, which would otherwise end the lane at hermes-measure-failed
        # before reaching the branch under test), and the lane's result is
        # read back to prove the intended branch ran.
        seeded = {"id": "seeded", "marker": "row"}
        cases = (
            ("seed-failed", lane("hermes-provider-mode"), "hermes-seed-failed",
             mock.patch.object(module, "seed_row", return_value=None)),
            ("deadline", lane("hermes-provider-mode"), "deadline",
             mock.patch.object(module, "run_command", side_effect=measured)),
            ("lane-error", lane("hermes-compat-mode"), "lane-error",
             mock.patch.object(
                 module, "_run_hermes_probe",
                 side_effect=RuntimeError("probe exploded"))),
        )
        old = {k: os.environ.get(k) for k in env}
        codes = []
        reasons = {}
        labels = []
        real_finalize = module._lane_finalize

        def recording_finalize(*args, **kwargs):
            result = real_finalize(*args, **kwargs)
            reasons[labels[-1]] = result["reason"]
            return result

        try:
            os.environ.update(env)
            with mock.patch("sys.stdout"), mock.patch("sys.stderr"), \
                    mock.patch.object(module, "run_command", measured), \
                    mock.patch.object(module, "seed_row", return_value=seeded), \
                    mock.patch.object(module, "_lane_finalize",
                                      side_effect=recording_finalize):
                for label, argv, reason, patched in cases:
                    labels.append(label)
                    with patched as seam:
                        codes.append((label, module.main(argv)))
                    # The case's own seam was reached (the deadline case
                    # measures the host twice before its chat probe).
                    self.assertGreaterEqual(seam.call_count, 1, label)
                self.assertEqual(
                    reasons, {label: reason for label, _, reason, _ in cases})
                # An exception while the lane is setting up is caught by main,
                # which reports it and still removes the scratch directory.
                with mock.patch.object(module, "snapshot_inventories",
                                       side_effect=RuntimeError("setup exploded")):
                    codes.append(("setup-error", module.main(lane("hermes-gateway"))))
        finally:
            for key in env:
                if old[key] is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old[key]
        self.assertEqual([label for label, _ in codes],
                         ["seed-failed", "deadline", "lane-error", "setup-error"])
        # A lane that completes with a failing verdict exits 0: the verdict is
        # in its artifact. Only the escaped-setup case is a nonzero exit.
        self.assertEqual([code for _, code in codes], [0, 0, 0, 1], codes)
        self.assertFalse(any(path.name.startswith(("zmem-lane-", "zmem-canary-"))
                             for path in self.temp_root.iterdir()),
                         sorted(path.name for path in self.temp_root.iterdir()))
        self.assertEqual(self.repo_tmp.exists(), self.repo_tmp_existed)

    def test_cleanup_retries_a_transient_lock(self):
        # Observed under the swarm probe runner: the scratch directory's
        # workdir stayed locked for a moment after the hook chain exited and
        # a single removal attempt left the scratch behind with a passing
        # verdict. A lock that clears is retried; nothing is reported.
        module = _load_canary()
        data_dir = self.tmp / "transient-lock"
        data_dir.mkdir()
        real_rmtree = shutil.rmtree
        attempts = []

        def flaky_rmtree(path, *args, **kwargs):
            attempts.append(path)
            if len(attempts) <= 2:
                raise PermissionError(32, "The process cannot access the file")
            real_rmtree(path, *args, **kwargs)

        def registered(argv):
            # The lane has claimed this existing directory as its scratch.
            module._DEFAULT_DATA_DIR = data_dir
            return 7

        with mock.patch.object(module, "_run_main", side_effect=registered), \
                mock.patch.object(module, "_SCRATCH_RETRY_WAITS", (0.0, 0.0)), \
                mock.patch.object(module.shutil, "rmtree",
                                  side_effect=flaky_rmtree), \
                mock.patch("sys.stderr") as err:
            err.write.side_effect = lambda text: None
            self.assertEqual(module.main([]), 7)
        self.assertEqual(len(attempts), 3)
        self.assertFalse(data_dir.exists())

    def _persistent_failure(self, rmtree_error=PermissionError("busy"),
                            lstat_error=None):
        """Drive main with a lane that passed and a removal that keeps
        failing; `lstat_error`, when given, is what stat'ing the scratch
        directory raises."""
        module = _load_canary()
        data_dir = self.temp_root / "cleanup-failure"
        data_dir.mkdir()
        self.addCleanup(shutil.rmtree, data_dir, True)

        def registered(argv):
            module._DEFAULT_DATA_DIR = data_dir
            return 0

        stderr = []
        with mock.patch.object(module, "_run_main", side_effect=registered), \
                mock.patch.object(module, "_SCRATCH_RETRY_WAITS", ()), \
                mock.patch.object(module.shutil, "rmtree",
                                  side_effect=rmtree_error), \
                mock.patch.object(module.os, "lstat",
                                  side_effect=lstat_error), \
                mock.patch.object(module.sys, "stderr") as err:
            err.write.side_effect = lambda text: stderr.append(text)
            code = module.main([])
        return code, stderr, data_dir

    def test_cleanup_failure_is_reported_and_leaves_the_exit_code(self):
        # The approved plan's edge case: a removal that keeps failing prints
        # one line naming the directory and does not change the exit code.
        # (Whether that should change is the owner's decision, ASK-392-6.)
        code, stderr, data_dir = self._persistent_failure()
        self.assertEqual(code, 0)
        self.assertTrue(any("unable to remove scratch directory" in line.lower()
                            for line in stderr))
        self.assertTrue(data_dir.exists())

    def test_unstatable_scratch_is_not_treated_as_removed(self):
        # Review R7: a path that cannot be stat'ed is not an absent one.
        # Only the scratch directory itself being missing counts as removed.
        # Review R8: an error from the stat itself is neither; it is retried
        # through every wait and then reported, not allowed to end them.
        module, stderr, attempts = self._stat_error_run(
            stat_error=PermissionError("denied"), fail_times=99)
        self.assertTrue(any("unable to remove scratch directory" in line.lower()
                            for line in stderr))
        self.assertEqual(len(attempts), 3)

    def test_a_transient_stat_error_is_retried(self):
        # The removal fails once and the stat then errors once; the next
        # attempt removes the scratch and nothing is reported.
        module, stderr, attempts = self._stat_error_run(
            stat_error=PermissionError("denied"), fail_times=1)
        self.assertEqual(stderr, [])
        self.assertEqual(len(attempts), 2)

    def _stat_error_run(self, stat_error, fail_times):
        module = _load_canary()
        data_dir = self.temp_root / "stat-error"
        data_dir.mkdir()
        real_rmtree, real_lstat = shutil.rmtree, os.lstat
        attempts, stats = [], []

        def flaky_rmtree(path, *args, **kwargs):
            attempts.append(path)
            if len(attempts) <= fail_times:
                raise PermissionError(32, "The process cannot access the file")
            real_rmtree(path, *args, **kwargs)

        def flaky_lstat(path, *dir_fd, **kwargs):
            stats.append(path)
            if len(stats) <= fail_times:
                raise stat_error
            return real_lstat(path, *dir_fd, **kwargs)

        def registered(argv):
            module._DEFAULT_DATA_DIR = data_dir
            return 0

        stderr = []
        with mock.patch.object(module, "_run_main", side_effect=registered), \
                mock.patch.object(module, "_SCRATCH_RETRY_WAITS", (0.0, 0.0)), \
                mock.patch.object(module.shutil, "rmtree",
                                  side_effect=flaky_rmtree), \
                mock.patch.object(module.os, "lstat", side_effect=flaky_lstat), \
                mock.patch.object(module.sys, "stderr") as err:
            err.write.side_effect = lambda text: stderr.append(text)
            module.main([])
        return module, stderr, attempts

    def test_a_vanished_child_is_not_a_removed_scratch(self):
        # shutil.rmtree raises FileNotFoundError from an inner unlink or
        # rmdir too; while the scratch directory itself still exists that
        # is a failed removal, not a completed one.
        code, stderr, data_dir = self._persistent_failure(
            rmtree_error=FileNotFoundError("child vanished"))
        self.assertTrue(any("unable to remove scratch directory" in line.lower()
                            for line in stderr))
        self.assertTrue(data_dir.exists())

    def test_a_scratch_removed_elsewhere_is_not_a_failure(self):
        module = _load_canary()
        data_dir = self.temp_root / "already-gone"

        def registered(argv):
            module._DEFAULT_DATA_DIR = data_dir
            return 0

        with mock.patch.object(module, "_run_main", side_effect=registered), \
                mock.patch.object(module, "_SCRATCH_RETRY_WAITS", ()), \
                mock.patch.object(module.sys, "stderr") as err:
            err.write.side_effect = lambda text: None
            self.assertEqual(module.main([]), 0)


if __name__ == "__main__":
    suite = unittest.TestSuite()
    for name, obj in sorted(globals().items()):
        if (isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                and obj.__module__ == __name__):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(obj))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
