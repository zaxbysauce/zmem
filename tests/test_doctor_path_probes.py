"""Host-path probes classify a failure as unreadable (issue #392).

Every probe in this diff decides presence through one tri-state helper built
on ``os.stat``: absent, unreadable, or present. A path that cannot be read is
never reported as not installed, and never lets a check skip or pass. Each
test injects the failure at the primitive and asserts the branch reached.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCTOR = REPO_ROOT / "skills" / "memory" / "scripts" / "doctor.py"
sys.path.insert(0, str(DOCTOR.parent))
import doctor  # noqa: E402
import drift  # noqa: E402

CODEX_ROOT = Path(".codex/plugins/cache/personal/zmem")
SCRIPTS_DIR = Path("skills/memory/scripts")


def _key(path) -> str:
    return os.path.normcase(os.fsdecode(os.fspath(path)))


class _Deny:
    """Patched over a path-taking primitive: raises PermissionError for the
    named paths and passes everything else to the real function."""

    def __init__(self, real, *targets):
        self.real = real
        self.denied = {_key(target) for target in targets}

    def __call__(self, path=".", *args, **kwargs):
        if not isinstance(path, int) and _key(path) in self.denied:
            raise PermissionError("%s denied" % type(self).__name__.strip("_"))
        return self.real(path, *args, **kwargs)


class _Unreachable:
    """Raise the injected error for denied UNC paths; fail closed on other UNC paths.

    On Windows, a path that is not denied but is a UNC (network) path raises
    AssertionError instead of reaching the real os.stat. On POSIX, and on Windows
    for non-UNC paths (including mapped drives), the path passes through to the
    real stat; integer file descriptors always pass through. Nothing here touches
    the network for a denied or UNC path.
    """

    def __init__(self, error, *targets):
        self.error = error
        self.real = os.stat
        self.denied = {
            Path(os.fsdecode(os.fspath(target))) for target in targets
        }

    def __call__(self, path=".", *args, **kwargs):
        if isinstance(path, int):
            return self.real(path, *args, **kwargs)
        text = os.fsdecode(os.fspath(path))
        if Path(text) in self.denied:
            raise self.error
        if os.name == "nt" and os.path.normpath(text).startswith("\\\\"):
            raise AssertionError(
                "UNC fixture leak: %s would reach the real os.stat" % text)
        return self.real(path, *args, **kwargs)


class DoctorPathProbesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-392-path-probes-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        # Hermetic: an ambient relocation must not change which root is probed.
        # Restore any ambient value afterwards so a nested in-process runner
        # (test_doctor_unc_double_680.py) does not lose it.
        _prior_config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        def _restore_config_dir():
            if _prior_config_dir is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = _prior_config_dir
        self.addCleanup(_restore_config_dir)
        _prior_codex_home = os.environ.pop("CODEX_HOME", None)
        if _prior_codex_home is not None:
            self.addCleanup(os.environ.__setitem__, "CODEX_HOME",
                            _prior_codex_home)
        self.base = self.tmp / "healthy-release"
        for rel in drift.load_manifest(REPO_ROOT)["files"]:
            src = REPO_ROOT.joinpath(*Path(rel).parts)
            dest = self.base.joinpath(*Path(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        shutil.copyfile(REPO_ROOT / "release-manifest.json",
                        self.base / "release-manifest.json")

    def _codex(self):
        root = self.home / CODEX_ROOT
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _release(self, name):
        root = self._codex()
        shutil.copytree(self.base, root / name)
        return root / name

    def _deny_stat(self, *targets):
        return mock.patch("os.stat", _Deny(os.stat, *targets))

    def _release_check(self):
        return doctor._check_release_directories(self.home)

    def _kinds(self, check):
        return [finding["kind"] for finding in check["details"]["offending"]]

    # --- site 1: an override that cannot be resolved to a path ---------------
    def test_unresolvable_override_is_a_finding_in_every_check(self):
        # Only POSIX raises here (no home for "~<user>"); on Windows the same
        # value expands to a drive-relative path. The raise is injected at the
        # primitive so the test holds on both.
        error = RuntimeError("Could not determine home directory.")
        # An empty Codex release that does not depend on the Claude root:
        # it must still be reported while the Claude root is withheld.
        (self._codex() / "0.0.1-empty").mkdir()
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "~nobody/probe"}), \
                mock.patch.object(Path, "expanduser", side_effect=error):
            path, reported = doctor._effective_claude_config_dir(self.home)
            release = doctor._check_release_directories(self.home)
            native = doctor._check_claude_native_memory(self.home)
            retention = doctor._check_session_retention(self.home)
        self.assertEqual(path, Path("~nobody/probe"))
        self.assertIn("RuntimeError", reported)
        self.assertEqual(release["status"], "warn", release)
        by_host = {(finding["host"], finding["kind"]) for finding
                   in release["details"]["offending"]}
        self.assertEqual(by_host, {("claude", "unreadable"),
                                   ("codex", "empty")}, release)
        claude = [finding for finding in release["details"]["offending"]
                  if finding["host"] == "claude"]
        self.assertIn("configuration root unresolvable", claude[0]["reason"])
        self.assertTrue(any("read access" in note and "CLAUDE_CONFIG_DIR" in note
                            for note in doctor._recommendations([release])),
                        doctor._recommendations([release]))
        self.assertEqual(native["status"], "warn", native)
        self.assertEqual(native["details"]["error"], reported)
        # Retention has always passed rather than warned; it must not skip.
        self.assertEqual(retention["status"], "pass", retention)
        self.assertIn("could not be resolved", retention["summary"])
        self.assertEqual(retention["details"]["error"], reported)
        # The advice follows each finding: the Claude root was not established
        # as broken, so its advice is access repair; the empty Codex release
        # was, so it is advised for removal and named as Codex.
        notes = doctor._recommendations([release])
        self.assertTrue(any("read access" in note and "CLAUDE_CONFIG_DIR" in note
                            for note in notes), notes)
        removal = [note for note in notes if "remove the directory" in note]
        self.assertTrue(removal, notes)
        # The advice is general; the finding it answers names the directory.
        self.assertTrue(all(finding.get("path") for finding
                            in release["details"]["offending"]
                            if finding["kind"] == "empty"), release)
        # PR #648 review F-02: the two registry readers must not probe the
        # literal, unexpanded value and call the registry "not present".
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "~nobody/probe"}),\
                mock.patch.object(Path, "expanduser", side_effect=error):
            registries = doctor._check_plugin_registries(self.home, REPO_ROOT)
            host_checks = [
                check for check in doctor._host_install_checks(
                    self.home, self.tmp, REPO_ROOT)
                if check["details"].get("host") == "claude"]
        claude_registry = registries["details"]["registries"]["claude"]
        self.assertEqual(claude_registry["status"], "warn", registries)
        self.assertEqual([warning["kind"] for warning in claude_registry["warnings"]],
                         ["configuration-root-unresolvable"], claude_registry)
        self.assertIn("RuntimeError", claude_registry["warnings"][0]["reason"])
        # The ZCode registry does not depend on the Claude root: still skip.
        self.assertEqual(
            registries["details"]["registries"]["zcode"]["status"], "skip", registries)
        self.assertTrue(host_checks)
        for check in host_checks:
            self.assertEqual(check["status"], "warn", check)
            self.assertIn("could not be resolved", check["summary"], check)

    def test_unreachable_network_host_is_unreadable_not_absent(self):
        # PR #648 review F-04: Windows answers an unreachable network host
        # with "file not found" (winerror 53). The share may exist and be
        # offline, so that is unreadable, never "no installation".
        root = r"\\host\share"
        error = FileNotFoundError(2, "The network path was not found")
        error.winerror = 53

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": root}), \
                mock.patch("os.stat", _Unreachable(error, root + "\\x")):
            self.assertEqual(doctor._probe_path(root + "\\x"),
                             ("unreadable", "FileNotFoundError: " + str(error), False))
        # The check itself must read the unreachable root as unreadable,
        # never as "no Claude Code installation".
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": root}), \
                mock.patch("os.stat", _Unreachable(error, root)):
            native = doctor._check_claude_native_memory(self.home)
        self.assertEqual(native["status"], "warn", native)
        self.assertIn(str(error), json.dumps(native), native)
        # An unknown share or an unmapped drive is still absent.
        missing = FileNotFoundError(2, "The network name cannot be found")
        missing.winerror = 67
        with mock.patch("os.stat", side_effect=missing):
            self.assertEqual(doctor._probe_path(r"\\host\nosuchshare"),
                             ("absent", None, False))

    def test_entry_whose_type_cannot_be_read_is_unreadable_not_missing(self):
        # Implementation review IR-1: one listing entry whose stat fails
        # (the others are readable) must be "unreadable", never "missing",
        # or the release reads as incomplete and is advised for removal.
        release = self._release("0.170.0")
        scripts = release / SCRIPTS_DIR
        victim = next(path.name for path in scripts.iterdir() if path.is_file())
        real_scandir = os.scandir

        class Denied:
            def __init__(self, entry):
                self._entry = entry

            def __getattr__(self, name):
                return getattr(self._entry, name)

            def stat(self, *args, **kwargs):
                raise PermissionError("entry denied")

        class Listing:
            def __init__(self, entries):
                self._entries = entries

            def __enter__(self):
                return iter(self._entries)

            def __exit__(self, *exc):
                return False

        def scandir(path="."):
            with real_scandir(path) as entries:
                listing = list(entries)
            if os.path.normcase(os.fsdecode(os.fspath(path))) != _key(scripts):
                return Listing(listing)
            return Listing([Denied(entry) if entry.name == victim else entry
                            for entry in listing])

        with mock.patch.object(doctor.os, "scandir", scandir):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertIn(victim, str(check["details"]["offending"]))
        self.assertNotIn("incomplete", self._kinds(check))
        self.assertTrue(all(kind == "unreadable" for kind in self._kinds(check)),
                        check)
        self.assertFalse(any("remove the directory" in note
                             for note in doctor._recommendations([check])))
        check = self._release_check()
        self.assertEqual(check["status"], "pass", check)

    def test_build_report_completes_with_unresolvable_override(self):
        # PC-18: the whole report must be produced, not only the helper result.
        import sqlite3
        import storelib.schema as schema
        store = self.tmp / "store.sqlite"
        conn = sqlite3.connect(str(store))
        schema.init_db(conn)
        schema.migrate(conn)
        conn.close()
        real_expanduser = Path.expanduser

        def failing_expanduser(path):
            # "~" itself resolves (HOME is set); only "~<user>" has no home.
            first = path.parts[0] if path.parts else ""
            if first.startswith("~") and first != "~":
                raise RuntimeError("Could not determine home directory.")
            return real_expanduser(path)

        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "~nobody/probe"}), \
                mock.patch.object(Path, "expanduser", failing_expanduser):
            report = doctor.build_report(REPO_ROOT, REPO_ROOT, store_override=store)
        by_id = {check["id"]: check for check in report["checks"]}
        self.assertEqual(by_id["release-directories"]["status"], "warn")
        self.assertEqual(self._kinds(by_id["release-directories"]), ["unreadable"])
        self.assertEqual(by_id["claude-native-memory"]["status"], "warn")
        self.assertNotEqual(by_id["session-retention"]["status"], "skip")
        self.assertTrue(any("CLAUDE_CONFIG_DIR" in note and "read access" in note
                            for note in report["recommendations"]))

    # --- site 2: the Claude configuration directory (new guard) -------------
    def test_native_memory_root_unreadable_is_warn_not_skip(self):
        settings_dir = self.home / ".claude"
        settings_dir.mkdir()
        with self._deny_stat(settings_dir):
            check = doctor._check_claude_native_memory(self.home)
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("could not be inspected", check["summary"])
        self.assertIn("PermissionError", check["summary"] + str(check["details"]))
        # The same directory, readable, is inspected as before.
        check = doctor._check_claude_native_memory(self.home)
        self.assertNotIn("could not be inspected", check["summary"])

    def test_session_retention_root_unreadable_is_not_reported_absent(self):
        settings_dir = self.home / ".claude"
        settings_dir.mkdir()
        with self._deny_stat(settings_dir):
            check = doctor._check_session_retention(self.home)
        self.assertIn("could not be inspected", check["summary"])
        self.assertNotIn("no Claude Code installation", check["summary"])

    # --- site 5: a version directory that cannot be described ---------------
    def test_version_directory_unreadable_is_a_finding_not_a_pass(self):
        release = self._release("0.170.0")
        with self._deny_stat(release):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(self._kinds(check), ["unreadable"], check)
        self.assertIn("release directory unreadable", str(check["details"]["offending"]))
        self.assertEqual(check["details"]["complete_count"], 0, check)

    # --- sites 7 and 8: a directory on an inventory path cannot be listed ---
    def test_unlistable_inventory_directory_is_unreadable_not_missing(self):
        release = self._release("0.170.0")
        scripts = release / SCRIPTS_DIR
        self.assertTrue(scripts.is_dir())
        with mock.patch("os.scandir", _Deny(os.scandir, scripts)):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("could not be listed", str(check["details"]["offending"]))
        # Not re-labelled as a missing file: that advice says "remove it".
        self.assertNotIn("incomplete", self._kinds(check))
        self.assertEqual(check["details"]["complete_count"], 0, check)
        self.assertFalse(any("remove the directory" in note
                             for note in doctor._recommendations([check])))

    # --- site 9: a listing entry whose type cannot be read ------------------
    def test_undescribable_listing_entry_is_unreadable_not_missing(self):
        release = self._release("0.170.0")
        scripts = release / SCRIPTS_DIR
        victim = next(path.name for path in scripts.iterdir() if path.is_file())
        real_describe = doctor._describe_entry

        def failing_describe(entry):
            if entry.name == victim:
                raise PermissionError("entry denied")
            return real_describe(entry)

        with mock.patch.object(doctor, "_describe_entry", failing_describe):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("could not be listed", str(check["details"]["offending"]))
        self.assertNotIn("incomplete", self._kinds(check))
        # Readable again, the same release is complete.
        check = self._release_check()
        self.assertEqual(check["status"], "pass", check)

    def test_unreadable_manifest_is_unreadable_and_gets_access_advice(self):
        # Plan-critic round 8: drift.load_manifest answers None for a
        # permission error as well as for a malformed manifest, which turned
        # it into "incomplete" and its removal advice.
        release = self._release("0.170.0")
        manifest = release / "release-manifest.json"
        real_read_text = Path.read_text

        def denied_read_text(path, *args, **kwargs):
            if path == manifest:
                raise PermissionError("manifest denied")
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", denied_read_text):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(self._kinds(check), ["unreadable"], check)
        self.assertIn("manifest denied", str(check["details"]["offending"]))
        self.assertEqual(check["details"]["complete_count"], 0, check)
        notes = doctor._recommendations([check])
        self.assertTrue(any("read access" in note for note in notes), notes)
        self.assertFalse(any("remove the directory" in note for note in notes), notes)

    def test_unreadable_manifest_in_a_pre_manifest_release_is_not_complete(self):
        release = self._release("0.16.0")  # below 0.17.0: no manifest required
        manifest = release / "release-manifest.json"
        real_read_text = Path.read_text

        def denied_read_text(path, *args, **kwargs):
            if path == manifest:
                raise PermissionError("manifest denied")
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", denied_read_text):
            check = self._release_check()
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(check["details"]["complete_count"], 0, check)
        self.assertEqual(self._kinds(check), ["unreadable"], check)
        # Readable, malformed or absent: the release's own rules apply again.
        manifest.unlink()
        check = self._release_check()
        self.assertEqual(check["status"], "pass", check)

    def test_manifest_is_read_once_so_a_later_denied_read_cannot_matter(self):
        # Plan-critic round 9: the first revision read the manifest twice (its
        # own classified read, then drift.load_manifest), so a failure on the
        # second read regained the "incomplete" misclassification.
        release = self._release("0.170.0")
        manifest = release / "release-manifest.json"
        real_read_text = Path.read_text
        reads = []

        def counted_read_text(path, *args, **kwargs):
            if path == manifest:
                reads.append(path)
                if len(reads) > 1:
                    raise PermissionError("second read denied")
            return real_read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counted_read_text):
            check = self._release_check()
        self.assertEqual(check["status"], "pass", check)
        self.assertEqual(len(reads), 1, reads)

    def test_undecodable_manifest_is_damaged_content_not_denied_access(self):
        # Plan-critic PC-24: undecodable bytes were read; access is fine.
        release = self._release("0.170.0")
        (release / "release-manifest.json").write_bytes(b"\xff\xfe{\x00")
        check = self._release_check()
        self.assertEqual(self._kinds(check), ["incomplete"], check)
        notes = doctor._recommendations([check])
        self.assertTrue(any("remove the directory" in note for note in notes), notes)
        self.assertFalse(any("read access" in note for note in notes), notes)

    def test_inventory_reader_unavailable_keeps_the_independent_findings(self):
        # Plan-critic PC-23: roots, release directories and emptiness do not
        # need the inventory reader and must still be reported.
        root = self._codex()
        (root / "0.170.0").mkdir()
        healthy = self._release("0.171.0")
        with mock.patch.object(doctor, "drift", None):
            no_roots = doctor._check_release_directories(self.tmp / "no-such-home")
            check = self._release_check()
        self.assertEqual(no_roots["status"], "skip", no_roots)
        kinds = sorted(finding["kind"] for finding in check["details"]["offending"])
        self.assertEqual(kinds, ["empty", "unchecked"], check)
        self.assertEqual(check["details"]["complete_count"], 0, check)
        notes = doctor._recommendations([check])
        self.assertTrue(any("inventory reader did not load" in note for note in notes), notes)
        self.assertFalse(any("read access" in note for note in notes), notes)
        # Reader available: the same directories are judged on their inventory.
        self.assertTrue(healthy.is_dir())
        check = self._release_check()
        self.assertEqual(sorted(self._kinds(check)), ["empty"], check)

    def test_inventory_gates_match_the_drift_reader(self):
        # _validate_release_manifest applies drift.load_manifest's gates to
        # text that was read once. If drift's gates change, this fails.
        self.assertEqual(doctor._RELEASE_MANIFEST_NAME, drift.MANIFEST_NAME)
        good = (REPO_ROOT / "release-manifest.json").read_text(encoding="utf-8")
        payload = json.loads(good)
        variants = {
            "ok": good,
            "bad-json": "{",
            "not-object": "[]",
            "files-not-object": json.dumps(dict(payload, files=[])),
            "non-string-hash": json.dumps(
                dict(payload, files=dict(list(payload["files"].items())[:1], x=1))),
            "wrong-algorithm": json.dumps(dict(payload, algorithm="other")),
            "bad-digest": json.dumps(dict(payload, digest="0" * 64)),
            "deeply-nested": "[" * 2000 + "]" * 2000,
        }
        for name, text in variants.items():
            with self.subTest(name=name):
                directory = self.tmp / ("gates-" + name)
                directory.mkdir()
                (directory / drift.MANIFEST_NAME).write_text(text, encoding="utf-8")
                self.assertEqual(doctor._validate_release_manifest(text),
                                 drift.load_manifest(directory))

    def test_unusable_manifest_is_incomplete_and_gets_removal_advice(self):
        # A damaged inventory is not an access failure.
        release = self._release("bad-json")
        (release / "release-manifest.json").write_text("{", encoding="utf-8")
        check = self._release_check()
        self.assertEqual(self._kinds(check), ["incomplete"], check)
        notes = doctor._recommendations([check])
        self.assertTrue(any("remove the directory" in note for note in notes), notes)
        self.assertFalse(any("read access" in note for note in notes), notes)


if __name__ == "__main__":
    suite = unittest.TestSuite()
    for name, obj in sorted(globals().items()):
        if (isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                and obj.__module__ == __name__):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(obj))
    outcome = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if outcome.wasSuccessful() else 1)
