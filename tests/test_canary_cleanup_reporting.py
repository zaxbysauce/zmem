"""Issue #665: report default-scratch cleanup failure in the lane artifact."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _store_guard  # noqa: F401  (issue #244 isolation guard)

CANARY = Path(__file__).resolve().parents[1] / "scripts" / "host_canary.py"
LANE_NOTE = "codex binary not on PATH; skip per schema nullity"
VERDICT = "skip"
REASON = "executable-absent"
CLEANUP_ERROR = "injected permanent cleanup failure"
LEFTOVER_NOTE = re.compile(
    r"leftover|cleanup|clean-up|not[- ]removed|unable[- ]to[- ]remove"
    r"|scratch|remaining|incomplete|persist", re.IGNORECASE)
PATH_TOKEN = re.compile(r"(?:^|[\s;:'\"])(?:[A-Za-z]:|[~.])?[/\\]")


def _load_canary():
    spec = importlib.util.spec_from_file_location("host_canary_665", CANARY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CanaryCleanupReportingTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(
            prefix="zmem-665-cleanup-"))
        self.tmp = Path(tmp).resolve()
        self.temp_root = self.tmp / "redirected-temp"
        self.temp_root.mkdir()

    def _run(self, artifact, *, inject_failure, extra_argv=()):
        module = _load_canary()
        events = []
        lane_dirs = []
        real_rmtree = module.shutil.rmtree
        real_write = module.write_result

        def fixture_lane(_plugin_root, data_dir, result_path):
            lane_dirs.append(data_dir)
            snapshot = module.snapshot_inventories(data_dir)
            result = module.build_result(
                "codex-trust", "codex", VERDICT, REASON, notes=LANE_NOTE,
                trust_state=str(data_dir / "state.json"))
            return module._lane_finalize(
                "codex-trust", "codex", data_dir, result_path,
                snapshot, snapshot, result)

        def observed_rmtree(path, *args, **kwargs):
            target = Path(path)
            if target in lane_dirs:
                events.append(("cleanup", target))
                if inject_failure:
                    raise PermissionError(13, CLEANUP_ERROR)
            return real_rmtree(path, *args, **kwargs)

        def observed_write(path, result):
            real_write(path, result)
            if Path(path) == artifact:
                events.append(("publish", artifact.read_bytes()))

        health = {
            name: {"status": "not_applicable", "reason": "store-absent"}
            for name in ("fts", "vector", "entity", "graph", "temporal")
        }
        argv = ["--host", "codex", "--lane", "codex-trust",
                "--result-json", str(artifact), *extra_argv]
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(module, "run_codex_trust_lane", fixture_lane),
            mock.patch.object(module, "lane_health", return_value=health),
            mock.patch.object(module, "write_result", observed_write),
            mock.patch.object(module, "_SCRATCH_RETRY_WAITS", ()),
            mock.patch.object(module.shutil, "rmtree", observed_rmtree),
            mock.patch.object(tempfile, "tempdir", str(self.temp_root)),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = module.main(argv)
        self.assertEqual(len(lane_dirs), 1)
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn(f"verdict={VERDICT} reason={REASON}", stdout.getvalue())
        raw = artifact.read_bytes()
        published = [value for action, value in events if action == "publish"]
        self.assertEqual(published, [raw], "publish the requested artifact exactly once")
        post = json.loads(raw)
        self.assertEqual(post["verdict"], VERDICT)
        self.assertEqual(post["reason"], REASON)
        return lane_dirs[0], stderr.getvalue(), events, raw, post["notes"]

    def _assert_no_auto_scratch_path(self, scratch, raw):
        self.assertTrue(scratch.is_absolute())
        artifact = json.dumps(json.loads(raw))
        for path in (str(scratch), scratch.as_posix(), scratch.name):
            self.assertNotIn(json.dumps(path)[1:-1], artifact)

    def test_failed_default_cleanup_keeps_exit_and_verdict_and_records_leftover(self):
        artifact = self.tmp / "failure.json"
        scratch, err, events, raw, notes = self._run(
            artifact, inject_failure=True)
        self.assertEqual(scratch.parent, self.temp_root)
        self.assertTrue(scratch.is_dir())
        self.assertIn(("cleanup", scratch), events)
        self.assertIn("unable to remove scratch directory", err.lower())
        self.assertIn(str(scratch), err)
        self.assertIn(LANE_NOTE, notes)
        self.assertIn("default scratch directory was not removed", notes)
        self.assertRegex(notes, LEFTOVER_NOTE)
        self._assert_no_auto_scratch_path(scratch, raw)
        self.assertNotRegex(notes, PATH_TOKEN)
        artifact_text = json.dumps(json.loads(raw))
        for detail in (CLEANUP_ERROR, "PermissionError", "[Errno 13]"):
            self.assertNotIn(detail, artifact_text)
        self.assertLess(events.index(("cleanup", scratch)),
                        events.index(("publish", raw)))

    def test_successful_default_cleanup_adds_no_leftover_note(self):
        scratch, _err, events, raw, notes = self._run(
            self.tmp / "control.json", inject_failure=False)
        self.assertEqual(scratch.parent, self.temp_root)
        self.assertIn(("cleanup", scratch), events)
        self.assertFalse(scratch.exists())
        self.assertIn(LANE_NOTE, notes)
        self.assertNotRegex(notes, LEFTOVER_NOTE)
        self._assert_no_auto_scratch_path(scratch, raw)

    def test_explicit_data_dir_keeps_dir_and_adds_no_note(self):
        explicit = self.temp_root / "explicit-data"
        scratch, _err, events, _raw, notes = self._run(
            self.tmp / "explicit.json", inject_failure=True,
            extra_argv=("--data-dir", str(explicit)))
        self.assertEqual(scratch, explicit)
        self.assertTrue(explicit.is_dir())
        self.assertNotIn(("cleanup", explicit), events)
        self.assertIn(LANE_NOTE, notes)
        self.assertNotRegex(notes, LEFTOVER_NOTE)


if __name__ == "__main__":
    unittest.main()
