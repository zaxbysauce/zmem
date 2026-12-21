"""Exercise CLI cleanup policy through the real canary dispatcher."""

import importlib.util
import contextlib
import io
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch


SELF_TEST_MODES = ("self-test", "compact-self-test")


def load_canary():
    for parent in Path(__file__).resolve().parents:
        path = parent / "scripts" / "host_canary.py"
        if path.is_file():
            break
    else:
        raise FileNotFoundError("scripts/host_canary.py")
    spec = importlib.util.spec_from_file_location("_strict_cleanup_canary", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {spec.name: module}):
        spec.loader.exec_module(module)
    return module


class StrictCleanupTest(unittest.TestCase):
    def setUp(self):
        self.canary = load_canary()

    def run_canary(self, *, mode, strict, cleanup_fails, prior_status=0, caller_owned=False):
        canary = self.canary
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            plugin = root / "plugin"
            (plugin / "hooks").mkdir(parents=True)
            (plugin / "hooks" / "zmem-launch.js").touch()
            caller_dir = root / "caller-owned"
            host = "codex" if mode == "codex-trust" else "claude"
            argv = ["--host", host, "--plugin-root", str(plugin)]
            if mode == "codex-trust":
                argv.extend(["--lane", "codex-trust"])
            elif mode != "live":
                argv.append(f"--{mode}")
            if strict:
                argv.append("--fail-on-scratch-leftover")
            if caller_owned:
                argv.extend(["--data-dir", str(caller_dir)])

            def remove_scratch(path):
                Path(path).resolve().relative_to(root)
                if cleanup_fails:
                    raise OSError("injected cleanup failure")
                return real_remove_scratch(path)

            real_remove_scratch = canary._remove_scratch
            with ExitStack() as stack:
                stack.enter_context(patch.object(tempfile, "tempdir", str(root)))
                for context in (
                    patch.object(canary, "build_child_env", return_value={"ZMEM_STORE": str(root / "store")}),
                    patch.object(canary, "codex_manifest_precheck", return_value=None),
                    patch.object(canary, "import_host_module"),
                    patch.object(canary, "resolve_namespace", return_value="test"),
                    patch.object(canary, "seed_row", return_value="test-row"),
                    patch.object(canary, "run_drift_check"),
                    patch.object(canary, "fresh_decision_line", return_value="test decision"),
                    patch.object(canary, "line_ids_ground_row", return_value=True),
                    patch.object(canary, "envelope_additional_context", return_value=canary.MARKER),
                    patch.object(canary, "print_lane_health_json"),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    stack.enter_context(context)
                standard = stack.enter_context(patch.object(canary, "self_test", return_value=(prior_status, "")))
                compact = stack.enter_context(patch.object(canary, "compact_self_test", return_value=(prior_status, "")))
                probe = stack.enter_context(patch.object(canary, "probe_store_path", return_value=prior_status))
                live = stack.enter_context(patch.object(canary, "live_session", return_value=(prior_status, "")))
                if mode != "live":
                    live.side_effect = AssertionError("unexpected live session")
                lane = stack.enter_context(patch.object(
                    canary, "run_codex_trust_lane", side_effect=RuntimeError("injected lane crash")
                ))
                verdict = stack.enter_context(patch.object(canary, "verdict_line"))
                lane_verdict = stack.enter_context(patch.object(canary, "_lane_verdict_line"))
                cleanup = stack.enter_context(patch.object(canary, "_remove_scratch", side_effect=remove_scratch))
                try:
                    result = canary.main(argv)
                except SystemExit as exc:
                    self.fail(f"canary aborted before returning a verdict: {exc}; {stderr.getvalue()}")

            drives = {
                "self-test": standard,
                "compact-self-test": compact,
                "probe-store-path": probe,
                "live": live,
                "codex-trust": lane,
            }
            for name, drive in drives.items():
                if name == mode:
                    drive.assert_called_once()
                else:
                    drive.assert_not_called()
            lane_verdict.assert_not_called()
            if mode == "probe-store-path":
                verdict.assert_not_called()
                scratch = probe.call_args.args[1]
            elif mode == "codex-trust":
                verdict.assert_not_called()
                self.assertIn("lane codex-trust crashed: RuntimeError: injected lane crash", stderr.getvalue())
                scratch = lane.call_args.args[1]
            else:
                verdict.assert_called_once()
                self.assertEqual(verdict.call_args.args[1:3], (mode, "fail" if prior_status else "pass"))
                scratch = drives[mode].call_args.args[2].parent
            if caller_owned:
                cleanup.assert_not_called()
                self.assertTrue(caller_dir.is_dir())
            else:
                cleanup.assert_called_once_with(scratch)
                self.assertEqual(scratch.exists(), cleanup_fails)
                if cleanup_fails:
                    self.assertIn(str(scratch), stderr.getvalue())
            return result

    def test_strict_cleanup_failure_changes_success(self):
        for mode in SELF_TEST_MODES:
            with self.subTest(mode=mode):
                result = self.run_canary(mode=mode, strict=True, cleanup_fails=True)
                self.assertIsInstance(result, int)
                self.assertEqual(result, 1)

    def test_strict_flag_no_effect_outside_self_test(self):
        # --fail-on-scratch-leftover must not change exit status for
        # probe-store-path, live, or lane modes: strict_cleanup evaluates
        # False there (host_canary.py:2924-2928). Inject a cleanup failure so
        # the flag *can* change the status — it still must not.
        for mode, prior in (("probe-store-path", 0), ("live", 0)):
            with self.subTest(mode=mode):
                result_strict = self.run_canary(
                    mode=mode, strict=True, cleanup_fails=True, prior_status=prior)
                result_default = self.run_canary(
                    mode=mode, strict=False, cleanup_fails=True, prior_status=prior)
                self.assertEqual(result_strict, result_default)
                self.assertEqual(result_strict, prior)

        # Lane: a completed lane (not an injected crash) with cleanup failure
        # and the strict flag still exits 0, because strict_cleanup is False
        # for lane mode.
        module = self.canary
        lane_result = {"lane": "codex-trust", "host": "codex", "verdict": "pass",
                       "reason": "-"}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch.object(module, "run_codex_trust_lane", return_value=lane_result),
            patch.object(module, "_remove_scratch", side_effect=OSError("leftover")),
            patch.object(module, "_SCRATCH_RETRY_WAITS", ()),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code_strict = module.main(["--host", "codex", "--lane", "codex-trust",
                                      "--fail-on-scratch-leftover"])
        stdout2, stderr2 = io.StringIO(), io.StringIO()
        with (
            patch.object(module, "run_codex_trust_lane", return_value=lane_result),
            patch.object(module, "_remove_scratch", side_effect=OSError("leftover")),
            patch.object(module, "_SCRATCH_RETRY_WAITS", ()),
            contextlib.redirect_stdout(stdout2),
            contextlib.redirect_stderr(stderr2),
        ):
            code_default = module.main(["--host", "codex", "--lane", "codex-trust"])
        self.assertEqual(code_strict, code_default)
        self.assertEqual(code_strict, 0)

    def test_strict_cleanup_success_preserves_success(self):
        for mode in SELF_TEST_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self.run_canary(mode=mode, strict=True, cleanup_fails=False), 0)

    def test_strict_cleanup_failure_preserves_original_failure(self):
        prior = self.canary.EXIT_SESSION_UNSUPPORTED
        self.assertNotEqual(prior, 0)
        for mode in SELF_TEST_MODES:
            with self.subTest(mode=mode):
                result = self.run_canary(mode=mode, strict=True, cleanup_fails=True, prior_status=prior)
                self.assertEqual(result, prior)

    def test_default_cleanup_failure_preserves_success(self):
        for mode in SELF_TEST_MODES:
            with self.subTest(mode=mode):
                self.assertEqual(self.run_canary(mode=mode, strict=False, cleanup_fails=True), 0)

    def test_strict_mode_leaves_caller_owned_directory_alone(self):
        result = self.run_canary(mode="self-test", strict=True, cleanup_fails=True, caller_owned=True)
        self.assertEqual(result, 0)

    def test_probe_cleanup_failure_preserves_original_failure(self):
        prior = 23
        result = self.run_canary(mode="probe-store-path", strict=False, cleanup_fails=True, prior_status=prior)
        self.assertEqual(result, prior)

    def test_live_cleanup_failure_preserves_original_failure(self):
        prior = self.canary.EXIT_SESSION_UNSUPPORTED
        self.assertNotEqual(prior, 0)
        result = self.run_canary(mode="live", strict=False, cleanup_fails=True, prior_status=prior)
        self.assertEqual(result, prior)

    def test_lane_cleanup_failure_preserves_crash_status(self):
        result = self.run_canary(mode="codex-trust", strict=False, cleanup_fails=True)
        self.assertEqual(result, 1)

    def test_result_json_inside_owned_scratch_is_refused(self):
        # --result-json inside the owned default scratch must be refused
        # after the lane runs: exit 1, no artifact written, stderr diagnostic.
        # A path outside the owned scratch fails at write time, not via this
        # refusal (control case below).
        module = self.canary

        with tempfile.TemporaryDirectory(prefix="zmem-665-refusal-") as td:
            scratch_root = Path(td)
            known_scratch = scratch_root / "owned-scratch"
            known_scratch.mkdir(parents=True)
            result_path = known_scratch / "out.json"

            result = {"lane": "codex-trust", "host": "codex", "verdict": "skip",
                      "reason": "executable-absent",
                      "notes": "codex binary not on PATH; skip per schema nullity"}

            def fake_default_data_dir(prefix, host):
                module._DEFAULT_DATA_DIR = known_scratch
                return known_scratch

            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch.object(module, "_default_data_dir", side_effect=fake_default_data_dir),
                patch.object(module, "run_codex_trust_lane", return_value=result),
                patch.object(module, "_remove_scratch"),
                patch.object(module, "_SCRATCH_RETRY_WAITS", ()),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                code = module.main(["--host", "codex", "--lane", "codex-trust",
                                   "--result-json", str(result_path)])

            self.assertEqual(code, 1)
            self.assertIn("requested result path is inside owned scratch", stderr.getvalue())
            self.assertFalse(result_path.exists(), "refusal must not write the artifact")

            # Control: result path outside the owned scratch fails at write time,
            # not via the inside-scratch refusal.
            outside_result = scratch_root / "outside" / "out.json"
            stdout2, stderr2 = io.StringIO(), io.StringIO()
            with (
                patch.object(module, "_default_data_dir", side_effect=fake_default_data_dir),
                patch.object(module, "run_codex_trust_lane", return_value=result),
                patch.object(module, "_remove_scratch"),
                patch.object(module, "_SCRATCH_RETRY_WAITS", ()),
                contextlib.redirect_stdout(stdout2),
                contextlib.redirect_stderr(stderr2),
            ):
                code2 = module.main(["--host", "codex", "--lane", "codex-trust",
                                    "--result-json", str(outside_result)])

            self.assertEqual(code2, 0)  # outside path writes successfully (parent created)
            self.assertNotIn("requested result path is inside owned scratch", stderr2.getvalue())


if __name__ == "__main__":
    unittest.main()
