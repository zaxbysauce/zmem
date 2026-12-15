"""Supplemental public-CLI recovery checks for issue #663.

Install in tests/ before running; the seeded synthetic store is shared read-only.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import _store_guard  # noqa: F401 -- isolates the synthetic store seed

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "replay"

DRIVER = r'''
import os, runpy, sys
from pathlib import Path
script, marker, position, rollback, kind, *rest = sys.argv[1:]
n = int(rest.pop(0))
targets = [os.path.abspath(p) for p in rest[:n]]
args = rest[n:]
original = {p: open(p, "rb").read() for p in targets if os.path.isfile(p)}
seen = set()
failed = False
rollback_failed = False
real = os.replace
real_open = Path.open
open_counts = {}
def attempt(dest):
    global failed
    if not failed and dest not in seen:
        seen.add(dest)
        if len(seen) == 1:
            with open(marker + ".first", "w", encoding="utf-8") as f: f.write(dest)
        if len(seen) == int(position):
            failed = True
            with open(marker, "a", encoding="utf-8") as f: f.write("install\n")
            raise OSError("injected install failure")
def path_open(self, mode="r", *a, **kw):
    dest = os.path.abspath(os.fspath(self))
    if kind == "inject" and dest in targets[1:] and dest in original and mode == "r+b":
        open_counts[dest] = open_counts.get(dest, 0) + 1
        if open_counts[dest] == 2:
            attempt(dest)
    return real_open(self, mode, *a, **kw)
Path.open = path_open
def replace(src, dst, *a, **kw):
    global failed, rollback_failed
    dest = os.path.abspath(os.fsdecode(dst))
    if dest in targets:
        source_bytes = None
        try:
            with open(src, "rb") as f:
                source_bytes = f.read(1024 * 1024)
        except OSError:
            pass
        if failed and rollback == "yes" and not rollback_failed and dest in seen and source_bytes == original.get(dest):
            rollback_failed = True
            with open(marker, "a", encoding="utf-8") as f: f.write("rollback\n")
            raise OSError("injected rollback failure")
        attempt(dest)
    return real(src, dst, *a, **kw)
os.replace = replace
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OutputRecoveryAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="zmem-recovery-fixture-")
        cls.base = Path(cls.temp.name)
        cls.store = cls.base / "synthetic.sqlite"
        cls.gold = cls.base / "gold.jsonl"
        cls.gold.write_text(json.dumps({"id": "missing", "bucket": "as-of", "moment": "user-prompt",
            "namespace": "project:eval-asof", "expect": "inject", "must_include_ids": ["absent-evidence"],
            "query": "deploy release policy during the maintenance window", "as_of": "2026-01-10T00:00:00Z"}) + "\n", encoding="utf-8")
        cls.env = os.environ.copy()
        for key in ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
                    "ZMEM_SESSION", "ZMEM_QUERY_CONTEXT", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_MODELS_DIR"):
            cls.env.pop(key, None)
        cls.env.update(ZMEM_STORE=str(cls.base / "ambient.sqlite"), ZMEM_DATA=str(cls.base),
                       ZMEM_HOME=str(cls.base / "home"), ZMEM_MODELS_DIR=str(cls.base / "models"),
                       ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_EMBED_PROFILE="fake", PYTHONUTF8="1")
        with (cls.base / "seed-stdout").open("wb") as out, (cls.base / "seed-stderr").open("wb") as err:
            proc = subprocess.run([sys.executable, str(ROOT / "tests" / "fixtures" / "eval_store.py"), str(cls.store)],
                                  cwd=ROOT, env=cls.env, stdout=out, stderr=err, timeout=150, check=False)
        if proc.returncode:
            cls.temp.cleanup()
            raise RuntimeError("synthetic store seed failed: %s" % proc.returncode)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def exercise(self, kind, position, existing, double_fault=False):
        with tempfile.TemporaryDirectory(prefix="zmem-recovery-case-") as raw:
            d = Path(raw)
            dirs = [d / ("output-%d" % i) for i in range(3 if kind == "inject" else 2)]
            for directory in dirs:
                directory.mkdir()
            targets = [directory / "artifact.json" for directory in dirs]
            old = [b"prior artifact %d\n" % i for i in range(len(targets))]
            if existing:
                for target, data in zip(targets, old):
                    target.write_bytes(data)
            marker = d / "faults"
            if kind == "inject":
                script = ROOT / "scripts" / "eval_inject_runner.py"
                inputs = [self.store, self.gold]
                args = ["--store", str(self.store), "--gold", str(self.gold)]
                flags = ["--scorecard-row-out", "--json-out", "--profile-json-out"]
            else:
                script = ROOT / "scripts" / "eval_replay.py"
                inputs = [FIXTURES / "store.sqlite", FIXTURES / "decisions.log"]
                args = ["--store", str(inputs[0]), "--log", str(inputs[1]), "--days", "30"]
                flags = ["--scorecard-row-out", "--json-out"]
            before = [digest(path) for path in inputs]
            for flag, path in zip(flags, targets):
                args.extend([flag, str(path)])
            command = [sys.executable, "-c", DRIVER, str(script), str(marker), str(position),
                       "yes" if double_fault else "no", kind, str(len(targets)), *map(str, targets),
                       *args, "--scorecard"]
            with (d / "stdout").open("wb") as out, (d / "stderr").open("wb") as err:
                proc = subprocess.run(command, cwd=ROOT, env=self.env, stdout=out, stderr=err,
                                      timeout=180, check=False)
            with (d / "stderr").open("rb") as err:
                diagnostic = err.read(16384).decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 2, diagnostic)
            self.assertTrue(marker.is_file(), "install fault did not fire: " + diagnostic)
            faults = marker.read_text(encoding="utf-8").splitlines()
            self.assertEqual(faults, ["install", "rollback"] if double_fault else ["install"])
            self.assertEqual([digest(path) for path in inputs], before)
            if not double_fault:
                for target, data in zip(targets, old):
                    if existing:
                        self.assertEqual(target.read_bytes(), data)
                    else:
                        self.assertFalse(target.exists())
                for directory, target in zip(dirs, targets):
                    self.assertEqual(set(directory.iterdir()), {target} if existing else set())
            else:
                # A failed restore must leave the original bytes in a retained
                # regular file and identify that recovery path in diagnostics.
                recovery = re.search(r"\(recovery file: ([^\r\n]+)\)", diagnostic)
                self.assertIsNotNone(recovery, diagnostic)
                backup = Path(recovery.group(1))
                self.assertTrue(backup.resolve().is_relative_to(dirs[1].resolve()), diagnostic)
                self.assertTrue(backup.is_file(), diagnostic)
                self.assertEqual(backup.stat().st_size, len(old[1]), diagnostic)
                self.assertEqual(backup.read_bytes(), old[1], diagnostic)
                self.assertEqual(targets[0].read_bytes(), old[0])

    def run_plain(self, kind, d, row, report):
        if kind == "inject":
            script = ROOT / "scripts" / "eval_inject_runner.py"
            args = ["--store", str(self.store), "--gold", str(self.gold)]
        else:
            script = ROOT / "scripts" / "eval_replay.py"
            args = ["--store", str(FIXTURES / "store.sqlite"), "--log",
                    str(FIXTURES / "decisions.log"), "--days", "30"]
        args += ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)]
        with (d / "stdout").open("wb") as out, (d / "stderr").open("wb") as err:
            proc = subprocess.run([sys.executable, str(script), *args], cwd=ROOT, env=self.env,
                                  stdout=out, stderr=err, timeout=180, check=False)
        with (d / "stderr").open("rb") as err:
            diagnostic = err.read(16384).decode("utf-8", errors="replace")
        return proc.returncode, diagnostic

    def test_final_symlink_semantics_for_both_clis(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-links-") as raw:
                d = Path(raw)
                row, report = d / "row-link", d / "report-link"
                row_target, report_target = d / "row-target", d / "report-target"
                row_target.write_bytes(b"row target unchanged\n")
                report_target.write_bytes(b"old report\n")
                try:
                    row.symlink_to(row_target)
                    report.symlink_to(report_target)
                except OSError as exc:
                    self.skipTest("file symlinks unavailable: %s" % exc)
                code, diagnostic = self.run_plain(kind, d, row, report)
                self.assertEqual(code, 0, diagnostic)
                self.assertFalse(row.is_symlink())
                self.assertEqual(row_target.read_bytes(), b"row target unchanged\n")
                self.assertTrue(report.is_symlink())
                self.assertEqual(json.loads(row.read_text(encoding="utf-8")),
                                 json.loads(report_target.read_text(encoding="utf-8"))["scorecard"])

    def test_existing_injection_report_preserves_hardlink(self):
        with tempfile.TemporaryDirectory(prefix="zmem-hardlink-") as raw:
            d = Path(raw)
            row, report, peer = d / "row", d / "report", d / "peer"
            report.write_bytes(b"old report\n")
            try:
                os.link(report, peer)
            except OSError as exc:
                self.skipTest("hardlinks unavailable: %s" % exc)
            before = report.stat()
            code, diagnostic = self.run_plain("inject", d, row, report)
            self.assertEqual(code, 0, diagnostic)
            self.assertEqual((report.stat().st_dev, report.stat().st_ino), (before.st_dev, before.st_ino))
            self.assertEqual((peer.stat().st_dev, peer.stat().st_ino), (before.st_dev, before.st_ino))
            self.assertEqual(report.stat().st_mode, before.st_mode)
            if hasattr(before, "st_uid"):
                self.assertEqual(report.stat().st_uid, before.st_uid)
            self.assertEqual(peer.read_bytes(), report.read_bytes())
            self.assertEqual(json.loads(peer.read_text(encoding="utf-8"))["scorecard"],
                             json.loads(row.read_text(encoding="utf-8")))

    def test_unwritable_injection_report_refuses_without_changes(self):
        with tempfile.TemporaryDirectory(prefix="zmem-readonly-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            report.write_bytes(b"old report\n")
            report.chmod(0o444)
            try:
                if os.access(report, os.W_OK):
                    self.skipTest("host identity can write a read-only file")
                code, diagnostic = self.run_plain("inject", d, row, report)
                self.assertEqual(code, 2, diagnostic)
                self.assertEqual(report.read_bytes(), b"old report\n")
                self.assertFalse(row.exists())
            finally:
                report.chmod(0o600)

    def test_writable_injection_report_in_nonwritable_parent(self):
        with tempfile.TemporaryDirectory(prefix="zmem-locked-parent-") as raw:
            d = Path(raw)
            parent = d / "locked"
            parent.mkdir()
            report, row = parent / "report", d / "row"
            report.write_bytes(b"old report\n")
            parent.chmod(0o555)
            try:
                if os.access(parent, os.W_OK) or not os.access(report, os.W_OK):
                    self.skipTest("host cannot establish writable file in non-writable parent")
                code, diagnostic = self.run_plain("inject", d, row, report)
                self.assertEqual(code, 0, diagnostic)
                self.assertEqual(json.loads(row.read_text(encoding="utf-8")),
                                 json.loads(report.read_text(encoding="utf-8"))["scorecard"])
            finally:
                parent.chmod(0o700)

    def test_replay_rollback_restores_original_row_symlink(self):
        with tempfile.TemporaryDirectory(prefix="zmem-rollback-link-") as raw:
            d = Path(raw)
            row, target, report, marker = (d / name for name in ("row", "target", "report", "faults"))
            target.write_bytes(b"untouched link target\n")
            report.write_bytes(b"old report\n")
            try:
                row.symlink_to(target.name)
            except OSError as exc:
                self.skipTest("file symlinks unavailable: %s" % exc)
            script = ROOT / "scripts" / "eval_replay.py"
            args = ["--store", str(FIXTURES / "store.sqlite"), "--log", str(FIXTURES / "decisions.log"),
                    "--days", "30", "--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)]
            command = [sys.executable, "-c", DRIVER, str(script), str(marker), "2", "no", "replay", "2",
                       str(row), str(report), *args]
            with (d / "stdout").open("wb") as out, (d / "stderr").open("wb") as err:
                proc = subprocess.run(command, cwd=ROOT, env=self.env, stdout=out, stderr=err,
                                      timeout=180, check=False)
            with (d / "stderr").open("rb") as err:
                diagnostic = err.read(16384).decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 2, diagnostic)
            self.assertTrue(marker.is_file(), "install fault did not fire: " + diagnostic)
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["install"])
            self.assertEqual((d / "faults.first").read_text(encoding="utf-8"), str(row))
            self.assertTrue(row.is_symlink())
            self.assertEqual(os.readlink(row), target.name)
            self.assertEqual(target.read_bytes(), b"untouched link target\n")
            self.assertEqual(report.read_bytes(), b"old report\n")
            self.assertEqual({p.name for p in d.iterdir()}, {"row", "target", "report", "faults", "faults.first", "stdout", "stderr"})

    def test_dangling_injection_report_symlink_creates_target(self):
        with tempfile.TemporaryDirectory(prefix="zmem-dangling-link-") as raw:
            d = Path(raw)
            row, report, target = d / "row", d / "report", d / "new-target"
            try:
                report.symlink_to(target.name)
            except OSError as exc:
                self.skipTest("file symlinks unavailable: %s" % exc)
            code, diagnostic = self.run_plain("inject", d, row, report)
            self.assertEqual(code, 0, diagnostic)
            self.assertTrue(report.is_symlink())
            self.assertEqual(os.readlink(report), target.name)
            self.assertEqual(json.loads(row.read_text(encoding="utf-8")),
                             json.loads(target.read_text(encoding="utf-8"))["scorecard"])

    def test_replay_each_install_failure_restores_set(self):
        for position in (1, 2):
            for existing in (False, True):
                with self.subTest(position=position, existing=existing):
                    self.exercise("replay", position, existing)

    def test_injection_each_install_failure_restores_set(self):
        for position in (1, 2, 3):
            for existing in (False, True):
                with self.subTest(position=position, existing=existing):
                    self.exercise("inject", position, existing)

    def test_failed_rollback_retains_actionable_recovery(self):
        self.exercise("replay", 2, True, double_fault=True)


if __name__ == "__main__":
    unittest.main()
