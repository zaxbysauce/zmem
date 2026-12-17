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
script, marker, position, rollback, *rest = sys.argv[1:]
n = int(rest.pop(0))
def entry_key(value):
    path = Path(os.fsdecode(value))
    return os.path.normcase(os.fspath(path.parent.resolve() / path.name))
targets = {entry_key(p): p for p in rest[:n]}
args = rest[n:]
original = {key: Path(p).read_bytes() for key, p in targets.items() if os.path.isfile(p)}
seen = set()
failed = False
rollback_failed = False
real = os.replace
def attempt(dest):
    global failed
    if not failed and dest not in seen:
        seen.add(dest)
        if len(seen) == 1:
            with open(marker + ".first", "w", encoding="utf-8") as f: f.write(targets[dest])
        if len(seen) == int(position):
            failed = True
            with open(marker, "a", encoding="utf-8") as f: f.write("install\n")
            raise OSError("injected install failure")
def replace(src, dst, *a, **kw):
    global failed, rollback_failed
    dest = entry_key(dst)
    if dest in targets:
        name = Path(src).name
        if failed and rollback == "yes" and not rollback_failed and name == "old":
            rollback_failed = True
            with open(marker, "a", encoding="utf-8") as f: f.write("rollback\n")
            raise OSError("injected rollback failure")
        if name == "new":
            if dest in original:
                assert Path(dst).read_bytes() == original[dest], "old output changed before atomic replacement"
            attempt(dest)
    return real(src, dst, *a, **kw)
os.replace = replace
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


CLEANUP_DRIVER = r'''
import runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
real_rmdir = Path.rmdir
def rmdir(path):
    if path.name.startswith(".scorecard-"):
        raise PermissionError("injected scratch cleanup failure")
    return real_rmdir(path)
Path.rmdir = rmdir
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


HARDLINK_DENIED_DRIVER = r'''
import runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
marker = Path(args[args.index("--json-out") + 1]).parent / "hardlink-denied.marker"
real_hardlink = Path.hardlink_to
def hardlink_to(path, target):
    if path.name == "old" and path.parent.name.startswith(".scorecard-"):
        marker.write_text("attempted\n", encoding="utf-8")
        raise PermissionError("injected hardlink denial")
    return real_hardlink(path, target)
Path.hardlink_to = hardlink_to
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


COPY_ROLLBACK_DRIVER = r'''
import os, runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
profile = Path(args[args.index("--profile-json-out") + 1])
real_hardlink, real_replace = Path.hardlink_to, os.replace
def entry_key(value):
    path = Path(os.fsdecode(value))
    return os.path.normcase(os.fspath(path.parent.resolve() / path.name))
def hardlink_to(path, target):
    if path.name == "old" and path.parent.name.startswith(".scorecard-"):
        raise PermissionError("injected hardlink denial")
    return real_hardlink(path, target)
def replace(src, dst):
    if Path(src).name == "new" and entry_key(dst) == entry_key(profile):
        raise OSError("injected profile install failure")
    return real_replace(src, dst)
Path.hardlink_to, os.replace = hardlink_to, replace
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


FRESH_OUTPUT_DRIVER = r'''
import os, runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
row = Path(args[args.index("--scorecard-row-out") + 1])
report = Path(args[args.index("--json-out") + 1])
real_replace = os.replace
def entry_key(value):
    path = Path(os.fsdecode(value))
    return os.path.normcase(os.fspath(path.parent.resolve() / path.name))
def replace(src, dst):
    result = real_replace(src, dst)
    if Path(src).name == "new" and entry_key(dst) == entry_key(row):
        report.write_bytes(b"appeared during first install\n")
    return result
os.replace = replace
sys.argv = [script, *args]
runpy.run_path(script, run_name="__main__")
'''


RECURSION_DRIVER = r'''
import runpy, sys
from pathlib import Path
script, *args = sys.argv[1:]
report_parent = Path(args[args.index("--json-out") + 1]).parent
real_mkdir = Path.mkdir
def mkdir(path, *a, **kw):
    if path == report_parent:
        raise RecursionError("injected parent recursion")
    return real_mkdir(path, *a, **kw)
Path.mkdir = mkdir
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
                       "yes" if double_fault else "no", str(len(targets)), *map(str, targets),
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
                self.assertTrue(backup.resolve().is_relative_to(dirs[0].resolve()), diagnostic)
                self.assertTrue(backup.is_file(), diagnostic)
                self.assertEqual(backup.stat().st_size, len(old[0]), diagnostic)
                self.assertEqual(backup.read_bytes(), old[0], diagnostic)
                self.assertEqual(targets[1].read_bytes(), old[1])

    def run_plain(self, kind, d, row, report, *extra_args, driver=None):
        if kind == "inject":
            script = ROOT / "scripts" / "eval_inject_runner.py"
            args = ["--store", str(self.store), "--gold", str(self.gold)]
        else:
            script = ROOT / "scripts" / "eval_replay.py"
            args = ["--store", str(FIXTURES / "store.sqlite"), "--log",
                    str(FIXTURES / "decisions.log"), "--days", "30"]
        args += ["--scorecard", "--scorecard-row-out", str(row), "--json-out", str(report)]
        prefix = [sys.executable, "-c", driver] if driver else [sys.executable]
        with (d / "stdout").open("wb") as out, (d / "stderr").open("wb") as err:
            proc = subprocess.run([*prefix, str(script), *args, *extra_args], cwd=ROOT, env=self.env,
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

    def test_report_link_through_row_then_outside_is_rejected(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-chain-") as raw:
                d = Path(raw)
                directory, outside = d / "directory", d / "outside"
                directory.mkdir()
                outside.mkdir()
                row, report = d / "row", d / "report"
                escape = directory / "escape"
                try:
                    row.symlink_to(directory, target_is_directory=True)
                    escape.symlink_to(outside, target_is_directory=True)
                    report.symlink_to(row / "escape" / "report.json")
                except OSError as exc:
                    self.skipTest("directory or file symlinks unavailable: %s" % exc)
                code, diagnostic = self.run_plain(kind, d, row, report)
                self.assertEqual(code, 2, diagnostic)
                self.assertIn("contains another requested path", diagnostic)
                self.assertTrue(row.is_symlink())
                self.assertTrue(report.is_symlink())
                self.assertFalse((outside / "report.json").exists())

    @unittest.skipIf(os.name == "nt", "POSIX directory symlink replacement")
    def test_report_below_row_link_target_without_traversal_is_allowed(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-independent-target-") as raw:
                d = Path(raw)
                target = d / "target"
                target.mkdir()
                row, report = d / "row", target / "report"
                try:
                    row.symlink_to(target, target_is_directory=True)
                except OSError as exc:
                    self.skipTest("directory symlinks unavailable: %s" % exc)
                code, diagnostic = self.run_plain(kind, d, row, report)
                self.assertEqual(code, 0, diagnostic)
                self.assertFalse(row.is_symlink())
                self.assertEqual(json.loads(row.read_text(encoding="utf-8")),
                                 json.loads(report.read_text(encoding="utf-8"))["scorecard"])

    @unittest.skipIf(os.name == "nt", "POSIX missing-component symlink traversal")
    def test_broken_injection_report_link_route_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="zmem-broken-report-route-") as raw:
            d = Path(raw)
            row, report, target = d / "row", d / "report-link", d / "target"
            old = b"old target contents\n"
            target.write_bytes(old)
            try:
                report.symlink_to(Path("missing") / ".." / target.name)
            except OSError as exc:
                self.skipTest("file symlinks unavailable: %s" % exc)
            code, diagnostic = self.run_plain("inject", d, row, report)
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("link target parent is unreachable", diagnostic)
            self.assertFalse(row.exists())
            self.assertTrue(report.is_symlink())
            self.assertEqual(target.read_bytes(), old)
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    @unittest.skipIf(os.name == "nt", "POSIX symlink chain boundary")
    def test_injection_report_accepts_exactly_40_links(self):
        for hops in (40, 41):
            with self.subTest(hops=hops), tempfile.TemporaryDirectory(prefix="zmem-link-limit-") as raw:
                d = Path(raw)
                row, report, target = d / "row", d / "report", d / "target"
                target.write_bytes(b"old report\n")
                for n in reversed(range(hops)):
                    link = report if n == 0 else d / ("hop-%d" % n)
                    following = target if n == hops - 1 else d / ("hop-%d" % (n + 1))
                    try:
                        link.symlink_to(following.name)
                    except OSError as exc:
                        self.skipTest("file symlinks unavailable: %s" % exc)
                code, diagnostic = self.run_plain("inject", d, row, report)
                if hops == 40:
                    self.assertEqual(code, 0, diagnostic)
                    self.assertTrue(row.is_file())
                    self.assertTrue(report.is_symlink())
                    self.assertIn("scorecard", json.loads(target.read_text(encoding="utf-8")))
                else:
                    self.assertNotEqual(code, 0, diagnostic)
                    self.assertFalse(row.exists())
                    self.assertEqual(target.read_bytes(), b"old report\n")
                self.assertEqual(list(d.glob(".scorecard-*")), [])

    def test_replay_raw_input_route_through_row_link_is_rejected(self):
        with tempfile.TemporaryDirectory(prefix="zmem-replay-input-chain-") as raw:
            d = Path(raw)
            target, outside = d / "target", d / "outside"
            target.mkdir()
            outside.mkdir()
            store = outside / "store.sqlite"
            store.write_bytes((FIXTURES / "store.sqlite").read_bytes())
            row, report = d / "row", d / "report"
            try:
                row.symlink_to(target, target_is_directory=True)
                (target / "escape").symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest("directory symlinks unavailable: %s" % exc)
            code, diagnostic = self.run_plain("replay", d, row, report, "--store",
                                               str(row / "escape" / store.name))
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("contains another requested path", diagnostic)
            self.assertTrue(row.is_symlink())
            self.assertFalse(report.exists())
            self.assertEqual(store.read_bytes(), (FIXTURES / "store.sqlite").read_bytes())

    @unittest.skipIf(os.name == "nt", "POSIX missing-component traversal")
    def test_missing_component_in_row_parent_is_rejected(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-row-route-") as raw:
                d = Path(raw)
                row, report = d / "missing" / ".." / "row.json", d / "report.json"
                code, diagnostic = self.run_plain(kind, d, row, report)
                self.assertEqual(code, 2, diagnostic)
                self.assertIn("parent directory is unreachable", diagnostic)
                self.assertFalse((d / "row.json").exists())
                self.assertFalse(report.exists())

    @unittest.skipIf(os.name == "nt", "POSIX permission-bit fixture")
    def test_write_only_existing_injection_report(self):
        with tempfile.TemporaryDirectory(prefix="zmem-writeonly-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            report.write_bytes(b"previous report\n")
            report.chmod(0o200)
            try:
                if os.access(report, os.R_OK) or not os.access(report, os.W_OK):
                    self.skipTest("host cannot establish a write-only file")
                code, diagnostic = self.run_plain("inject", d, row, report)
                self.assertEqual(code, 0, diagnostic)
                self.assertTrue(row.is_file())
                self.assertEqual(report.stat().st_mode & 0o777, 0o200)
            finally:
                report.chmod(0o600)

    @unittest.skipIf(os.name == "nt", "POSIX permission-bit fixture")
    def test_write_only_report_without_hardlinks_fails_before_publication(self):
        with tempfile.TemporaryDirectory(prefix="zmem-writeonly-backup-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            old = b"previous report\n"
            report.write_bytes(old)
            report.chmod(0o200)
            try:
                if os.access(report, os.R_OK) or not os.access(report, os.W_OK):
                    self.skipTest("host cannot establish a write-only file")
                code, diagnostic = self.run_plain("inject", d, row, report,
                                                  driver=HARDLINK_DENIED_DRIVER)
                self.assertEqual(code, 2, diagnostic)
                self.assertIn(str(report.resolve()), diagnostic)
                self.assertIn("read permission or hard-link support", diagnostic)
                self.assertTrue((d / "hardlink-denied.marker").is_file())
                self.assertEqual(report.stat().st_mode & 0o777, 0o200)
                self.assertFalse(row.exists())
                self.assertEqual(list(d.glob(".scorecard-*")), [])
            finally:
                report.chmod(0o600)
            self.assertEqual(report.read_bytes(), old)

    @unittest.skipIf(os.name == "nt", "POSIX permission-bit fixture")
    def test_readable_report_without_hardlinks_uses_copy_backup(self):
        with tempfile.TemporaryDirectory(prefix="zmem-readable-backup-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            report.write_bytes(b"previous report\n")
            report.chmod(0o600)
            code, diagnostic = self.run_plain("inject", d, row, report,
                                              driver=HARDLINK_DENIED_DRIVER)
            self.assertEqual(code, 0, diagnostic)
            self.assertTrue((d / "hardlink-denied.marker").is_file())
            self.assertTrue(row.is_file())
            self.assertIn("scorecard", json.loads(report.read_text(encoding="utf-8")))
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    def test_copy_backup_restores_full_report_after_later_install_failure(self):
        with tempfile.TemporaryDirectory(prefix="zmem-copy-rollback-") as raw:
            d = Path(raw)
            row, report, profile = d / "row", d / "report", d / "profile"
            old = b"old report\n" + (b"complete-copy-check" * 8192)
            report.write_bytes(old)
            if os.name != "nt":
                report.chmod(0o640)
            code, diagnostic = self.run_plain("inject", d, row, report,
                                               "--profile-json-out", str(profile),
                                               driver=COPY_ROLLBACK_DRIVER)
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("injected profile install failure", diagnostic)
            self.assertEqual(report.read_bytes(), old)
            if os.name != "nt":
                self.assertEqual(report.stat().st_mode & 0o777, 0o640)
            self.assertFalse(row.exists())
            self.assertFalse(profile.exists())
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    def test_parent_creation_cannot_occupy_requested_row_path(self):
        with tempfile.TemporaryDirectory(prefix="zmem-parent-collision-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "row" / ".." / "report.json"
            code, diagnostic = self.run_plain("inject", d, row, report)
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("would occupy another requested file path", diagnostic)
            self.assertFalse(row.exists())
            self.assertFalse((d / "report.json").exists())
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    def test_fresh_output_appearing_after_first_install_is_not_overwritten(self):
        with tempfile.TemporaryDirectory(prefix="zmem-fresh-output-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            code, diagnostic = self.run_plain("inject", d, row, report,
                                               driver=FRESH_OUTPUT_DRIVER)
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("appeared after staging", diagnostic)
            self.assertFalse(row.exists())
            self.assertEqual(report.read_bytes(), b"appeared during first install\n")
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    def test_non_os_staging_error_cleans_prior_scratch(self):
        with tempfile.TemporaryDirectory(prefix="zmem-stage-recursion-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "new-parent" / "report"
            code, diagnostic = self.run_plain("inject", d, row, report,
                                               driver=RECURSION_DRIVER)
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("injected parent recursion", diagnostic)
            self.assertFalse(row.exists())
            self.assertFalse(report.exists())
            self.assertEqual(list(d.glob(".scorecard-*")), [])

    @unittest.skipIf(os.name == "nt", "POSIX replacement permission fixture")
    def test_read_only_existing_row_can_be_replaced(self):
        with tempfile.TemporaryDirectory(prefix="zmem-row-mode-") as raw:
            d = Path(raw)
            row, report = d / "row", d / "report"
            row.write_bytes(b"previous row\n")
            row.chmod(0o444)
            code, diagnostic = self.run_plain("replay", d, row, report)
            self.assertEqual(code, 0, diagnostic)
            self.assertTrue(report.is_file())
            self.assertNotEqual(row.read_bytes(), b"previous row\n")
            # The prior row writer replaced with a private temporary file.
            self.assertEqual(row.stat().st_mode & 0o777, 0o600)

    def test_existing_injection_report_rejects_hardlinks_without_changes(self):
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
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("multiple hard links", diagnostic)
            self.assertEqual((report.stat().st_dev, report.stat().st_ino), (before.st_dev, before.st_ino))
            self.assertEqual((peer.stat().st_dev, peer.stat().st_ino), (before.st_dev, before.st_ino))
            self.assertEqual(report.stat().st_mode, before.st_mode)
            if hasattr(before, "st_uid"):
                self.assertEqual(report.stat().st_uid, before.st_uid)
            self.assertEqual(peer.read_bytes(), b"old report\n")
            self.assertEqual(report.read_bytes(), b"old report\n")
            self.assertFalse(row.exists())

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

    def test_injection_report_in_nonwritable_parent_is_unchanged(self):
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
                self.assertEqual(code, 2, diagnostic)
                self.assertIn("choose a writable directory", diagnostic)
                self.assertEqual(report.read_bytes(), b"old report\n")
                self.assertFalse(row.exists())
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
            command = [sys.executable, "-c", DRIVER, str(script), str(marker), "2", "no", "2",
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

    def test_directory_symlink_ancestry_is_rejected_by_both_clis(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-directory-link-") as raw:
                d = Path(raw)
                row, target, alias = d / "row", d / "target", d / "alias"
                target.mkdir()
                report = target / "report"
                report.write_bytes(b"old report\n")
                try:
                    row.symlink_to(target, target_is_directory=True)
                    alias.symlink_to(row, target_is_directory=True)
                except OSError as exc:
                    self.skipTest("directory symlinks unavailable: %s" % exc)
                for parent in (row, alias):
                    code, diagnostic = self.run_plain(kind, d, row, parent / report.name)
                    self.assertEqual(code, 2, diagnostic)
                    self.assertIn("directory link", diagnostic)
                    self.assertTrue(row.is_symlink())
                    self.assertEqual((parent / report.name).read_bytes(), b"old report\n")

    def test_directory_symlink_ancestry_protects_injection_input(self):
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            row, target, report = d / "row", d / "inputs", d / "report"
            target.mkdir()
            gold = target / "gold.jsonl"
            gold.write_bytes(self.gold.read_bytes())
            try:
                row.symlink_to(target, target_is_directory=True)
            except OSError as exc:
                self.skipTest("directory symlinks unavailable: %s" % exc)
            code, diagnostic = self.run_plain("inject", d, row, report, "--gold", str(row / gold.name))
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("directory link", diagnostic)
            self.assertTrue(row.is_symlink())
            self.assertEqual((row / gold.name).read_bytes(), self.gold.read_bytes())
            self.assertFalse(report.exists())

    def test_cleanup_warning_preserves_success_and_gate_exit(self):
        for kind in ("inject", "replay"):
            for expected, flags in ((0, ()), (1, ("--require-evidence",))):
                with self.subTest(kind=kind, expected=expected), tempfile.TemporaryDirectory() as raw:
                    d = Path(raw)
                    row, report = d / "row", d / "report"
                    code, diagnostic = self.run_plain(kind, d, row, report, *flags, driver=CLEANUP_DRIVER)
                    self.assertEqual(code, expected, diagnostic)
                    self.assertIn("scorecard outputs published; warning:", diagnostic)
                    self.assertIn("injected scratch cleanup failure", diagnostic)
                    self.assertEqual(json.loads(row.read_text(encoding="utf-8")),
                                     json.loads(report.read_text(encoding="utf-8"))["scorecard"])

    @unittest.skipIf(os.name == "nt", "POSIX output modes and umask")
    def test_new_and_existing_file_modes(self):
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            row, report, profile = d / "row", d / "report", d / "profile"
            report.write_bytes(b"old report\n")
            report.chmod(0o664)
            old_umask = os.umask(0o027)
            try:
                code, diagnostic = self.run_plain("inject", d, row, report, "--profile-json-out", str(profile))
            finally:
                os.umask(old_umask)
            self.assertEqual(code, 0, diagnostic)
            self.assertEqual(row.stat().st_mode & 0o777, 0o600)
            self.assertEqual(profile.stat().st_mode & 0o777, 0o640)
            self.assertEqual(report.stat().st_mode & 0o777, 0o664)

    @unittest.skipIf(os.name == "nt", "POSIX private writer modes")
    def test_existing_row_and_replay_report_remain_private(self):
        for kind in ("inject", "replay"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix="zmem-private-mode-") as raw:
                d = Path(raw)
                row, report, profile = d / "row", d / "report", d / "profile"
                for path in (row, report):
                    path.write_bytes(b"old output\n")
                    path.chmod(0o644)
                extra = ()
                if kind == "inject":
                    profile.write_bytes(b"old profile\n")
                    profile.chmod(0o640)
                    extra = ("--profile-json-out", str(profile))
                code, diagnostic = self.run_plain(kind, d, row, report, *extra)
                self.assertEqual(code, 0, diagnostic)
                self.assertEqual(row.stat().st_mode & 0o777, 0o600)
                self.assertEqual(report.stat().st_mode & 0o777, 0o644 if kind == "inject" else 0o600)
                if kind == "inject":
                    self.assertEqual(profile.stat().st_mode & 0o777, 0o640)

    @unittest.skipIf(os.name == "nt", "POSIX non-regular sink")
    def test_injection_rejects_special_report_sink(self):
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            row = d / "row"
            code, diagnostic = self.run_plain("inject", d, row, Path(os.devnull))
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("not a file", diagnostic)
            self.assertFalse(row.exists())

    def test_bad_injection_compare_baseline_leaves_outputs_unchanged(self):
        with tempfile.TemporaryDirectory() as raw:
            d = Path(raw)
            row, report, profile = d / "row", d / "report", d / "profile"
            for path in (row, report, profile):
                path.write_bytes(b"previous output\n")
            baseline = d / "bad-baseline"
            baseline.write_bytes(b"malformed JSON\n")
            code, diagnostic = self.run_plain("inject", d, row, report, "--compare-baseline", str(baseline),
                                              "--profile-json-out", str(profile))
            self.assertEqual(code, 2, diagnostic)
            self.assertIn("baseline", diagnostic)
            self.assertEqual([path.read_bytes() for path in (row, report, profile)], [b"previous output\n"] * 3)


if __name__ == "__main__":
    unittest.main()
