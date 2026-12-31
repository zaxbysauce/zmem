"""Release-directory inventory diagnostics (issue #392)."""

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
SCRIPTS = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import doctor  # noqa: E402
import drift  # noqa: E402

MANIFEST = REPO_ROOT / "release-manifest.json"
CODEX_ROOT = Path(".codex/plugins/cache/personal/zmem")
CLAUDE_ROOT = Path(".claude/plugins/cache/zmem/zmem")
ZCODE_ROOT = Path(".zcode/cli/plugins/cache/zmem/zmem")


def _write_manifest(root: Path, *, version="9.9.9", files=None):
    files = dict(files if files is not None else drift.load_manifest(root)["files"])
    payload = {
        "version": version,
        "algorithm": drift.ALGORITHM,
        "files": files,
        "digest": drift.aggregate(files),
    }
    (root / drift.MANIFEST_NAME).write_text(
        json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    return payload


class DoctorReleaseDirectoriesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-392-release-dirs-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.base = self.tmp / "healthy-release"
        self._make_healthy_release(self.base)
        self.previous = {
            key: os.environ.get(key)
            for key in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR", "CODEX_HOME",
                        "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
                        "ZMEM_MODEL_AUTODOWNLOAD")
        }
        os.environ["HOME"] = str(self.home)
        os.environ["USERPROFILE"] = str(self.home)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("CODEX_HOME", None)
        os.environ["ZMEM_STORE"] = str(self.tmp / "store.sqlite")
        os.environ["ZMEM_DATA"] = str(self.tmp)
        os.environ["ZMEM_MODELS_DIR"] = str(self.tmp / "missing-models")
        os.environ["ZMEM_MODEL_AUTODOWNLOAD"] = "0"

    def tearDown(self):
        for key, value in self.previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _make_healthy_release(self, target: Path):
        manifest = drift.load_manifest(REPO_ROOT)
        self.assertIsNotNone(manifest)
        for rel in manifest["files"]:
            src = REPO_ROOT.joinpath(*Path(rel).parts)
            dest = target.joinpath(*Path(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        shutil.copyfile(MANIFEST, target / "release-manifest.json")

    def _copy_release(self, name="0.169.0"):
        target = self.tmp / name
        shutil.copytree(self.base, target)
        return target

    def _checks(self, home=None):
        check = doctor._check_release_directories(home or self.home)
        return [check]

    def _check(self, checks, check_id="release-directories"):
        return next(check for check in checks if check["id"] == check_id)

    def _codex(self, home=None):
        root = (home or self.home) / CODEX_ROOT
        root.mkdir(parents=True, exist_ok=True)
        return root

    def test_healthy_copy_and_two_healthy_same_named_versions_pass(self):
        root = self._codex()
        shutil.copytree(self.base, root / "0.169.0")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)
        shutil.copytree(self.base, root / "0.170.0")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)

    def test_no_cache_roots_skips_and_existing_empty_roots_pass(self):
        check = self._check(self._checks())
        self.assertEqual(check["status"], "skip", check)
        for rel in (CODEX_ROOT, CLAUDE_ROOT, ZCODE_ROOT):
            (self.home / rel).mkdir(parents=True)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)

    def test_empty_and_marketplace_only_siblings_warn_without_failing(self):
        root = self._codex()
        (root / "0.170.0").mkdir()
        marketplace = root / "0.171.0"
        marketplace.mkdir()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (marketplace / "marketplace.json").write_text("{}\n", encoding="utf-8")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(check["details"]["offending_count"], 2, check)
        self.assertIn("0.170.0", json.dumps(check))
        self.assertIn("0.171.0", json.dumps(check))
        self.assertNotEqual(check["status"], "fail")

    def test_eight_file_tuple_warns_with_or_without_inventory(self):
        root = self._codex()
        tuple_dir = root / "0.172.0"
        tuple_dir.mkdir()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        manifest = drift.load_manifest(self.base)
        tuple_files = list(manifest["files"])[:8]
        for rel in tuple_files:
            dest = tuple_dir.joinpath(*Path(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.base.joinpath(*Path(rel).parts), dest)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("0.172.0", json.dumps(check))
        shutil.rmtree(tuple_dir)
        tuple_dir.mkdir()
        for rel in tuple_files:
            dest = tuple_dir.joinpath(*Path(rel).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.base.joinpath(*Path(rel).parts), dest)
        shutil.copyfile(MANIFEST, tuple_dir / "release-manifest.json")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("0.172.0", json.dumps(check))

    def test_missing_hook_host_schema_and_manifest_entries_warn(self):
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        cases = (
            ("missing-hook", "hooks/zmem-session-start.sh"),
            ("missing-host", "skills/memory/scripts/host.py"),
            ("missing-schema", "skills/memory/scripts/schema_meta.py"),
            ("missing-inventory", "release-manifest.json"),
        )
        for name, rel in cases:
            with self.subTest(name=name):
                release = self._copy_release(name)
                (release / rel).unlink()
                dest = root / name
                shutil.copytree(release, dest)
                check = self._check(self._checks())
                self.assertEqual(check["status"], "warn", check)
                self.assertIn(name, json.dumps(check))
                shutil.rmtree(dest)

    def test_bad_json_digest_and_files_shape_warn(self):
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for name, body in (
            ("bad-json", "{"),
            ("bad-digest", None),
            ("bad-files", json.dumps({"version": "9.9.9", "algorithm": drift.ALGORITHM,
                                      "files": [], "digest": "x"})),
        ):
            with self.subTest(name=name):
                release = self._copy_release(name)
                manifest_path = release / drift.MANIFEST_NAME
                if name == "bad-json":
                    manifest_path.write_text(body, encoding="utf-8")
                elif name == "bad-digest":
                    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
                    payload["digest"] = "0" * 64
                    manifest_path.write_text(json.dumps(payload), encoding="utf-8")
                else:
                    manifest_path.write_text(body, encoding="utf-8")
                dest = root / name
                shutil.copytree(release, dest)
                check = self._check(self._checks())
                self.assertEqual(check["status"], "warn", check)
                self.assertIn(name, json.dumps(check))
                shutil.rmtree(dest)

    def test_escaping_inventory_path_warns_as_missing(self):
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("escape")
        payload = json.loads((release / drift.MANIFEST_NAME).read_text(encoding="utf-8"))
        payload["files"] = {"../outside": "not-read"}
        payload["digest"] = drift.aggregate(payload["files"])
        (release / drift.MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")
        dest = root / "escape"
        shutil.copytree(release, dest)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("../outside", json.dumps(check))

    def test_pre_manifest_and_release_identity_rules(self):
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        legacy = root / "0.16.0"
        legacy.mkdir()
        (legacy / "legacy-release").write_text("old", encoding="utf-8")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)
        self.assertIn("predates", json.dumps(check).lower())
        self.assertIn("judged only for emptiness", json.dumps(check).lower())
        self.assertIn("judged only for emptiness", check["summary"], check)
        # The caveat belongs to the entry itself, whatever the summary says.
        legacy_entry = [entry for entry in check["details"]["complete"]
                        if entry["version"] == "0.16.0"]
        self.assertEqual(len(legacy_entry), 1, check)
        self.assertIn("judged only for emptiness", legacy_entry[0]["note"], check)
        empty = root / "0.16.1"
        empty.mkdir()
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        (empty / "placeholder").write_text("x", encoding="utf-8")
        shutil.rmtree(empty)
        mismatch = self._copy_release("declares-9.9.9")
        manifest_path = mismatch / drift.MANIFEST_NAME
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        payload["version"] = "0.168.0"
        manifest_path.write_text(json.dumps(payload), encoding="utf-8")
        dest = root / "0.169.0"
        shutil.copytree(mismatch, dest)
        shutil.rmtree(legacy)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)

    def test_self_consistent_reduced_inventory_is_disclosed_complete(self):
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("reduced")
        missing = "skills/memory/scripts/schema_meta.py"
        (release / missing).unlink()
        manifest = json.loads((release / drift.MANIFEST_NAME).read_text(encoding="utf-8"))
        del manifest["files"][missing]
        manifest["digest"] = drift.aggregate(manifest["files"])
        (release / drift.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
        shutil.copytree(release, root / "reduced")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)

    def test_relocated_claude_root_is_scanned(self):
        relocated = self.tmp / "relocated-claude"
        root = relocated / "plugins/cache/zmem/zmem"
        root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, relocated, ignore_errors=True)
        (root / "0.170.0").mkdir()
        env = {"CLAUDE_CONFIG_DIR": str(relocated)}
        with mock.patch.dict(os.environ, env, clear=False):
            check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("0.170.0", json.dumps(check))
        self.assertTrue(any(str(root) in finding["path"]
                            for finding in check["details"]["offending"]))

    def test_refresh_staging_and_backup_siblings_are_not_releases(self):
        # PR #648 review F-01: the host refresh leaves `.zmem-refresh-*`
        # staging directories and retained backups beside the releases. They
        # are not releases: an empty one is not reported, a full one is not
        # listed complete, and neither is ever advised for removal.
        root = self._codex()
        shutil.copytree(self._copy_release("0.169.0"), root / "0.169.0")
        staging = root / ".zmem-refresh-codex-cache-stage-0123abcd5678ef01.tmp"
        staging.mkdir()
        backup = root / ".zmem-refresh-codex-cache-backup-0123abcd5678ef01.tmp"
        shutil.copytree(self.base, backup)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)
        self.assertEqual(check["details"]["offending"], [])
        self.assertEqual([entry["version"]
                          for entry in check["details"]["complete"]], ["0.169.0"])
        self.assertNotIn("zmem-refresh", json.dumps(check))
        # Nothing was removed: the check is read-only.
        self.assertTrue(staging.is_dir() and backup.is_dir())

    def test_unreadable_release_directory_gets_access_advice(self):
        # Plan-critic PC-22 / owner-approved plan amendment: removal advice
        # for a permission error tells the user to delete what they cannot read.
        root = self._codex()
        release = root / "0.170.0"
        release.mkdir()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        original_iterdir = Path.iterdir

        def failing_iterdir(path):
            if path == release:
                raise PermissionError("directory denied")
            return original_iterdir(path)

        with mock.patch.object(Path, "iterdir", failing_iterdir):
            check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("directory denied", json.dumps(check))
        self.assertEqual([finding["kind"] for finding in check["details"]["offending"]],
                         ["unreadable"])
        notes = doctor._recommendations([check])
        self.assertFalse(any("remove the directory" in note.lower()
                             or "host refresh" in note.lower() for note in notes), notes)
        self.assertTrue(any("read access" in note.lower() for note in notes), notes)

        # An established empty release still gets the removal advice.
        (root / "0.171.0").mkdir()
        with mock.patch.object(Path, "iterdir", failing_iterdir):
            check = self._check(self._checks())
        notes = doctor._recommendations([check])
        self.assertTrue(any("remove the directory" in note and "read access" not in note
                            for note in notes), notes)
        self.assertTrue(any("read access" in note and "remove the directory" not in note
                            for note in notes), notes)

    def test_uninspectable_cache_root_warns_instead_of_raising(self):
        # Plan-critic PC-17 / PC-21: a cache root that cannot be inspected is a
        # structured warning, never an aborted report or a clean skip. The
        # failure is injected at the primitive the probe uses (os.stat), so the
        # test does not depend on how one Python version's is_dir behaves.
        self._codex()  # one inspectable root, so the no-roots return is not taken
        claude_root = self.home / ".claude" / "plugins" / "cache" / "zmem" / "zmem"
        claude_root.mkdir(parents=True)
        with self._deny_stat(claude_root):
            check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(check["details"]["offending_count"], 1, check)
        self.assertIn("stat denied", json.dumps(check))
        self.assertEqual(check["details"]["offending"][0]["kind"], "unreadable")
        self.assertEqual(check["details"]["complete_count"], 0, check)

        # With no inspectable root at all, the early return still reports them.
        all_roots = tuple(self.home / rel for rel in (CODEX_ROOT, CLAUDE_ROOT, ZCODE_ROOT))
        with self._deny_stat(*all_roots):
            check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertEqual(check["details"]["complete_count"], 0, check)
        self.assertEqual(check["details"]["offending_count"], 3, check)
        self.assertIn("could not be inspected", check["summary"])
        self.assertIn("stat denied", json.dumps(check))

        # A path that exists but is not a directory is a finding too.
        claude_root.rmdir()
        claude_root.write_text("", encoding="utf-8")
        check = self._check(self._checks())
        self.assertEqual([finding["kind"] for finding in check["details"]["offending"]],
                         ["unreadable"])
        self.assertIn("not a directory", json.dumps(check))

    def _deny_stat(self, *targets):
        """Make os.stat fail with a permission error for exactly these paths."""
        denied = {os.path.normcase(os.fspath(Path(target))) for target in targets}
        real_stat = os.stat

        def denied_stat(path, *args, **kwargs):
            if not isinstance(path, int):
                if os.path.normcase(os.fsdecode(os.fspath(path))) in denied:
                    raise PermissionError("stat denied")
            return real_stat(path, *args, **kwargs)

        return mock.patch("os.stat", denied_stat)

    def test_non_directory_cache_entries_are_ignored(self):
        root = self._codex()
        (root / "marketplace.json").write_text("{}", encoding="utf-8")
        self.addCleanup((root / "marketplace.json").unlink)
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)

    def test_inventory_files_cost_one_listing_per_directory(self):
        # Guardrail: the check once resolved (opened) every inventory-listed
        # file, which added seconds to doctor on a host with many cached
        # releases. It must list each directory once and resolve no file.
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("budget")
        shutil.copytree(release, root / "budget")
        files = drift.load_manifest(REPO_ROOT)["files"]
        directories = {Path(rel).parts[:-1] for rel in files}
        self.assertGreater(len(files), 100)
        listings = []
        real_scandir = os.scandir

        def counting_scandir(path=".", *args, **kwargs):
            listings.append(str(path))
            return real_scandir(path, *args, **kwargs)

        with mock.patch("os.scandir", counting_scandir), \
                mock.patch.object(Path, "resolve", side_effect=AssertionError(
                    "the release-directory check resolved a path")):
            check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)
        self.assertLessEqual(len(listings), len(directories) + 3, listings)

    def test_repeated_component_path_under_a_file_is_missing(self):
        # Plan-critic PC-12: the last component is found by position, so a
        # self-consistent inventory naming file/file cannot be satisfied by the
        # parent file alone, and a real dir/dir file is still found.
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("repeat")
        # A real file whose last component repeats its parent's name.
        nested = release / "skills" / "skills"
        nested.mkdir()
        (nested / "skills").write_text("x", encoding="utf-8")
        payload = json.loads((release / drift.MANIFEST_NAME).read_text(encoding="utf-8"))
        payload["files"] = {"release-manifest.json/release-manifest.json": "x",
                            "skills/skills/skills": "x"}
        payload["digest"] = drift.aggregate(payload["files"])
        (release / drift.MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")
        shutil.copytree(release, root / "repeat")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn("release-manifest.json/release-manifest.json", json.dumps(check))
        self.assertNotIn("skills/skills/skills", json.dumps(check), check)
        self.assertEqual(check["details"]["offending"][0]["missing_count"], 1, check)

    def test_unicode_names_ntfs_keeps_apart_are_not_merged(self):
        # Plan-critic PC-16: full Unicode case folding merges "ss" with "ß"
        # and "σ" with "ς"; NTFS keeps those names apart. Only ASCII letters
        # are folded, so a listed "ss" is missing when only "ß" exists.
        if os.name != "nt":
            self.skipTest("Windows name matching is what this pins")
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("unicode")
        (release / "ß").write_text("x", encoding="utf-8")
        (release / "ς").write_text("x", encoding="utf-8")
        payload = json.loads((release / drift.MANIFEST_NAME).read_text(encoding="utf-8"))
        payload["files"] = {"ss": "x", "σ": "x", "ß": "x"}
        payload["digest"] = drift.aggregate(payload["files"])
        (release / drift.MANIFEST_NAME).write_text(json.dumps(payload), encoding="utf-8")
        shutil.copytree(release, root / "unicode")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        missing = check["details"]["offending"][0]["missing"]
        self.assertEqual(sorted(missing), ["ss", "σ"], check)

    def test_case_only_rename_keeps_the_release_complete(self):
        # Plan-critic PC-13: NTFS matches names case-insensitively, so a
        # case-only rename of a listed directory or file must not warn.
        if os.name != "nt":
            self.skipTest("case-insensitive matching is a Windows property")
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("cased")
        dest = root / "cased"
        shutil.copytree(release, dest)
        renamed = dest / "SKILLS"
        (dest / "skills").rename(renamed)
        scripts = renamed / "memory" / "SCRIPTS"
        (renamed / "memory" / "scripts").rename(scripts)
        (scripts / "doctor.py").rename(scripts / "Doctor.py")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "pass", check)
        self.assertTrue((scripts / "Doctor.py").is_file())

    def test_linked_inventory_file_is_reported_missing(self):
        # A link inside a release is not followed: nothing outside the release
        # directory can make a listed path count as present.
        root = self._codex()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        release = self._copy_release("linked")
        dest = root / "linked"
        shutil.copytree(release, dest)
        rel = sorted(drift.load_manifest(REPO_ROOT)["files"])[0]
        target = dest.joinpath(*Path(rel).parts)
        outside = self.tmp / "outside-target"
        shutil.copyfile(target, outside)
        target.unlink()
        if not hasattr(os, "symlink"):
            self.skipTest("this host has no symbolic links")
        try:
            os.symlink(outside, target)
        except OSError:
            self.skipTest("symbolic links are not permitted on this host")
        check = self._check(self._checks())
        self.assertEqual(check["status"], "warn", check)
        self.assertIn(rel, json.dumps(check))


if __name__ == "__main__":
    suite = unittest.TestSuite()
    for name, obj in sorted(globals().items()):
        if (isinstance(obj, type) and issubclass(obj, unittest.TestCase)
                and obj.__module__ == __name__):
            suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(obj))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
