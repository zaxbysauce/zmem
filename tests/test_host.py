"""Plain-unittest tests for skills/memory/scripts/host.py.

Run: python tests/test_host.py
No pytest / third-party test harness required — matches the repo convention
(no existing test infra) per PLAN.md P1.
"""

from __future__ import annotations
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import host  # noqa: E402


ENV_KEYS = ["ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA", "ZMEM_CORE_MD",
            "ZMEM_SKILLS_DIRS", "OneDrive", "CLAUDE_CONFIG_DIR"]


class TestStorePathPrecedence(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        for k in ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        self._patcher.stop()

    def test_zmem_store_wins_over_everything(self):
        os.environ["ZMEM_STORE"] = r"C:\explicit\store.sqlite"
        os.environ["ZMEM_DATA"] = r"C:\zmemdata"
        os.environ["CLAUDE_PLUGIN_DATA"] = r"C:\claudedata"
        os.environ["ZCODE_PLUGIN_DATA"] = r"C:\zcodedata"
        self.assertEqual(host.resolve_store_path(), Path(r"C:\explicit\store.sqlite"))

    def test_zmem_data_wins_over_plugin_data(self):
        os.environ["ZMEM_DATA"] = r"C:\zmemdata"
        os.environ["CLAUDE_PLUGIN_DATA"] = r"C:\claudedata"
        os.environ["ZCODE_PLUGIN_DATA"] = r"C:\zcodedata"
        self.assertEqual(host.resolve_store_path(), Path(r"C:\zmemdata") / "store.sqlite")

    def test_claude_plugin_data_wins_over_zcode(self):
        os.environ["CLAUDE_PLUGIN_DATA"] = r"C:\claudedata"
        os.environ["ZCODE_PLUGIN_DATA"] = r"C:\zcodedata"
        self.assertEqual(host.resolve_store_path(), Path(r"C:\claudedata") / "store.sqlite")

    def test_zcode_plugin_data_used_alone(self):
        os.environ["ZCODE_PLUGIN_DATA"] = r"C:\zcodedata"
        self.assertEqual(host.resolve_store_path(), Path(r"C:\zcodedata") / "store.sqlite")

    def test_default_is_dot_zmem_when_nothing_set(self):
        # No env vars set, no legacy store present -> new box-neutral default.
        with mock.patch.object(Path, "exists", return_value=False):
            result = host.resolve_store_path()
        self.assertEqual(result, Path(os.path.expanduser("~")) / ".zmem" / "store.sqlite")

    def test_legacy_used_only_if_it_already_exists_and_new_default_does_not(self):
        home = Path(os.path.expanduser("~"))
        zmem_default = home / ".zmem" / "store.sqlite"
        legacy = home / ".zcode" / "memory" / "store.sqlite"

        def fake_exists(self):
            if self == zmem_default:
                return False
            if self == legacy:
                return True
            return False

        with mock.patch.object(Path, "exists", fake_exists):
            result = host.resolve_store_path()
        self.assertEqual(result, legacy)

    def test_new_default_wins_once_it_exists(self):
        home = Path(os.path.expanduser("~"))
        zmem_default = home / ".zmem" / "store.sqlite"

        def fake_exists(self):
            return self == zmem_default

        with mock.patch.object(Path, "exists", fake_exists):
            result = host.resolve_store_path()
        self.assertEqual(result, zmem_default)


class TestCoreMdPath(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        for k in ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        self._patcher.stop()

    def test_explicit_override(self):
        os.environ["ZMEM_CORE_MD"] = r"C:\somewhere\core.md"
        self.assertEqual(host.resolve_core_md_path(), Path(r"C:\somewhere\core.md"))

    def test_derives_from_store_dir(self):
        os.environ["ZMEM_DATA"] = r"C:\zmemdata"
        self.assertEqual(host.resolve_core_md_path(), Path(r"C:\zmemdata") / "core.md")


class TestResolveSkillsDirs(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        for k in ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        self._patcher.stop()

    def test_default_includes_codex_claude_and_zcode_skills_dirs(self):
        home = Path(os.path.expanduser("~"))
        dirs = host.resolve_skills_dirs()
        self.assertEqual(
            dirs,
            [
                home / ".codex" / "skills",
                home / ".claude" / "skills",
                home / ".zcode" / "skills",
                # Issue #66: the box-wide default gained the OpenCode dir —
                # promotion targets all four hosts, not just three.
                home / ".config" / "opencode" / "skills",
            ],
        )

    def test_default_skills_dirs_includes_opencode(self):
        """Issue #66: the exact ORDERED four-path default — ~/.codex/skills,
        ~/.claude/skills, ~/.zcode/skills, ~/.config/opencode/skills."""
        home = Path(os.path.expanduser("~"))
        self.assertEqual(
            host.resolve_skills_dirs(),
            [
                home / ".codex" / "skills",
                home / ".claude" / "skills",
                home / ".zcode" / "skills",
                home / ".config" / "opencode" / "skills",
            ],
        )

    def test_skills_dirs_override_is_authoritative(self):
        """An explicit ZMEM_SKILLS_DIRS wins wholesale: exactly those dirs,
        in the given order — the default list never leaks in."""
        base = Path(tempfile.gettempdir())
        dir_a = base / "oc-a" / "skills"
        dir_b = base / "oc-b" / "skills"
        dir_c = base / "oc-c" / "skills"
        os.environ["ZMEM_SKILLS_DIRS"] = os.pathsep.join(
            [str(dir_a), str(dir_b), str(dir_c)])
        self.assertEqual(
            host.resolve_skills_dirs(), [dir_a, dir_b, dir_c])

    def test_skills_dirs_deduplicates(self):
        """Duplicate entries collapse to the FIRST occurrence, order
        otherwise preserved."""
        base = Path(tempfile.gettempdir())
        dir_a = base / "oc-dedup" / "skills"
        dir_b = base / "oc-other" / "skills"
        os.environ["ZMEM_SKILLS_DIRS"] = os.pathsep.join(
            [str(dir_a), str(dir_b), str(dir_a)])
        self.assertEqual(host.resolve_skills_dirs(), [dir_a, dir_b])

    def test_override_via_pathsep_delimited_env(self):
        # NOTE: must not use literal Windows drive-letter paths (e.g. r"C:\a\skills")
        # here: on POSIX, os.pathsep is ":" which collides with the drive-letter
        # colon, corrupting the split. Use platform-appropriate fixture paths.
        base = Path(tempfile.gettempdir())
        dir_a = base / "a" / "skills"
        dir_b = base / "b" / "skills"
        os.environ["ZMEM_SKILLS_DIRS"] = os.pathsep.join([str(dir_a), str(dir_b)])
        dirs = host.resolve_skills_dirs()
        self.assertEqual(dirs, [dir_a, dir_b])

    def test_override_dedupes_same_resolved_path(self):
        base = Path(tempfile.gettempdir())
        dir_a = base / "a" / "skills"
        os.environ["ZMEM_SKILLS_DIRS"] = os.pathsep.join([str(dir_a), str(dir_a)])
        dirs = host.resolve_skills_dirs()
        self.assertEqual(len(dirs), 1)

    def test_override_expands_tilde(self):
        os.environ["ZMEM_SKILLS_DIRS"] = "~/customskills"
        dirs = host.resolve_skills_dirs()
        self.assertEqual(dirs, [Path(os.path.expanduser("~/customskills"))])

    def test_schema_fallback_matches_four_dir_default_and_override(self):
        """Plan R2 F10: the schema.py fallback (host.py unimportable) is
        directly tested. Simulates host.py being absent by nulling
        storelib.schema._host (saved/restored) and asserts the inline
        four-dir default and the authoritative override arm. NOTE: the
        fallback's override arm does not itself dedup resolved duplicates
        (host.resolve_skills_dirs owns that; see
        test_skills_dirs_deduplicates) — pinning non-dedup here would bless
        a gap, so only the arms the fallback implements are asserted."""
        import storelib.schema as schema_mod

        os.environ["ZMEM_STORE"] = str(
            Path(tempfile.gettempdir())
            / "zmem-hosttest-fallback-store.sqlite")
        saved = schema_mod._host
        schema_mod._host = None
        try:
            home = Path(os.path.expanduser("~"))
            self.assertEqual(
                schema_mod._resolve_skills_dirs(),
                [
                    home / ".codex" / "skills",
                    home / ".claude" / "skills",
                    home / ".zcode" / "skills",
                    home / ".config" / "opencode" / "skills",
                ],
            )
            base = Path(tempfile.gettempdir())
            dir_a = base / "oc-fallback-a"
            dir_b = base / "oc-fallback-b"
            os.environ["ZMEM_SKILLS_DIRS"] = os.pathsep.join(
                [str(dir_a), str(dir_b)])
            self.assertEqual(
                schema_mod._resolve_skills_dirs(), [dir_a, dir_b])
        finally:
            schema_mod._host = saved


class TestLocalFsGuard(unittest.TestCase):
    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        os.environ.pop("OneDrive", None)

    def tearDown(self):
        self._patcher.stop()

    @unittest.skipUnless(os.name == "nt", "UNC paths are a Windows-only concept")
    def test_rejects_unc_path(self):
        with self.assertRaises(ValueError):
            host.assert_local_fs(Path(r"\\server\share\x"))

    def test_rejects_forward_slash_unc(self):
        with self.assertRaises(ValueError):
            host.assert_local_fs(Path("//server/share/x"))

    def test_rejects_under_onedrive(self):
        os.environ["OneDrive"] = r"D:\Cloud\OneDrive"
        with self.assertRaises(ValueError):
            host.assert_local_fs(Path(r"D:\Cloud\OneDrive\zmem"))

    def test_allows_local_drive_letter(self):
        os.environ["OneDrive"] = r"D:\Cloud\OneDrive"
        # Should not raise. (Placeholder username: assert_local_fs is a
        # UNC/OneDrive/remote-drive string guard, so a non-real path with the
        # same shape exercises the same branch without leaking a home path.)
        host.assert_local_fs(Path(r"C:\Users\<user>\.zmem"))

    def test_no_crash_when_onedrive_env_unset(self):
        os.environ.pop("OneDrive", None)
        os.environ.pop("OneDriveConsumer", None)
        os.environ.pop("OneDriveCommercial", None)
        host.assert_local_fs(Path(r"C:\Users\<user>\.zmem"))


class TestLocalFsGuardFollowsLinks(unittest.TestCase):
    """A symlink/junction must not launder a OneDrive (or share) location into
    a local-looking one: _norm/os.path.abspath does not follow links, so before
    the fix a local path linking into OneDrive sailed straight through."""

    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        for k in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            os.environ.pop(k, None)
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-symlinkguard-"))

    def tearDown(self):
        import shutil
        self._patcher.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _symlink_or_skip(self, target: Path, link: Path) -> None:
        try:
            os.symlink(str(target), str(link), target_is_directory=True)
            return
        except (OSError, NotImplementedError, AttributeError) as sym_err:
            # Unprivileged Windows without Developer Mode cannot create
            # symlinks — but CAN create a directory JUNCTION, which is the
            # form of this bypass most likely to exist on a real box anyway
            # and which Path.resolve() follows identically.
            if os.name != "nt":
                self.skipTest(f"symlink creation unavailable: {sym_err}")
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                               capture_output=True, text=True)
            if r.returncode != 0 or not link.exists():
                self.skipTest(
                    f"neither symlink ({sym_err}) nor junction ({r.stderr.strip()}) "
                    "could be created")

    def test_symlink_into_onedrive_is_rejected(self):
        onedrive = self.tmp / "FakeOneDrive"
        (onedrive / "zmem").mkdir(parents=True)
        os.environ["OneDrive"] = str(onedrive)
        link = self.tmp / "local-looking-link"
        self._symlink_or_skip(onedrive / "zmem", link)
        with self.assertRaises(ValueError):
            host.assert_local_fs(link)

    def test_symlink_to_a_normal_local_dir_is_accepted(self):
        onedrive = self.tmp / "FakeOneDrive"
        (onedrive / "zmem").mkdir(parents=True)
        os.environ["OneDrive"] = str(onedrive)
        plain = self.tmp / "plain-local"
        plain.mkdir()
        link = self.tmp / "ok-link"
        self._symlink_or_skip(plain, link)
        host.assert_local_fs(link)  # must not raise

    def test_resolve_failure_falls_back_to_the_literal_path(self):
        """.resolve() blowing up for an unrelated reason (an ACL we cannot
        traverse) must not hard-fail a valid local path — and must not stop the
        literal-form checks from running."""
        local = self.tmp / "plain-local"
        local.mkdir()
        with mock.patch.object(Path, "resolve", side_effect=OSError("nope")):
            host.assert_local_fs(local)  # no raise
            with self.assertRaises(ValueError):
                host.assert_local_fs(Path("//server/share/x"))


@unittest.skipIf(os.name == "nt", "POSIX chmod path; Windows uses icacls")
class TestSetOwnerOnlyPermsPosix(unittest.TestCase):
    """On non-Windows the hardening used to be a silent no-op, leaving the
    box-wide plaintext store at the umask default (commonly group- or
    world-readable)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-posixperms-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_directory_becomes_owner_only(self):
        d = self.tmp / "data"
        d.mkdir()
        os.chmod(d, 0o777)
        host.set_owner_only_perms(d)
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)

    def test_file_becomes_owner_only(self):
        f = self.tmp / "core.md"
        f.write_text("secret\n", encoding="utf-8")
        os.chmod(f, 0o666)
        host.set_owner_only_perms(f)
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_hardens_even_when_USER_is_unset(self):
        f = self.tmp / "core2.md"
        f.write_text("secret\n", encoding="utf-8")
        os.chmod(f, 0o666)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("USER", None)
            os.environ.pop("USERNAME", None)
            host.set_owner_only_perms(f)
        self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_never_raises_on_a_missing_path(self):
        host.set_owner_only_perms(self.tmp / "does-not-exist")


class TestSetOwnerOnlyPermsBranch(unittest.TestCase):
    """Platform-independent proof of the non-Windows branch: it must run chmod
    with owner-only modes and must NOT be gated behind the USERNAME/USER lookup
    (chmod needs no username, and a container with USER unset would otherwise
    silently skip hardening entirely)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-permbranch-"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _chmod_calls(self, target: Path):
        with mock.patch.object(os, "name", "posix"), \
                mock.patch.object(os, "chmod") as chmod, \
                mock.patch.object(host.subprocess, "run") as run, \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("USER", None)
            os.environ.pop("USERNAME", None)
            host.set_owner_only_perms(target)
        self.assertFalse(run.called, "icacls must not run off-Windows")
        return chmod.call_args_list

    def test_directory_gets_0700_without_a_username(self):
        d = self.tmp / "data"
        d.mkdir()
        self.assertEqual(self._chmod_calls(d), [mock.call(d, 0o700)])

    def test_file_gets_0600_without_a_username(self):
        f = self.tmp / "core.md"
        f.write_text("secret\n", encoding="utf-8")
        self.assertEqual(self._chmod_calls(f), [mock.call(f, 0o600)])

    def _icacls_args(self, target: Path):
        with mock.patch.object(os, "name", "nt"), \
                mock.patch.object(host.subprocess, "run") as run, \
                mock.patch.dict(os.environ, {"USERNAME": "Brett"}, clear=False):
            host.set_owner_only_perms(target)
        self.assertTrue(run.called, "Windows branch must call icacls")
        return run.call_args[0][0]

    def test_windows_branch_preserves_inheritance_for_directories(self):
        d = self.tmp / "data"
        d.mkdir()
        args = self._icacls_args(d)
        self.assertEqual(args[:3], ["icacls", str(d), "/grant"])
        self.assertNotIn("/inheritance:r", args)
        self.assertIn("Brett:(OI)(CI)F", args)

    def test_windows_branch_preserves_inheritance_for_files(self):
        f = self.tmp / "core.md"
        f.write_text("secret\n", encoding="utf-8")
        args = self._icacls_args(f)
        self.assertEqual(args[:3], ["icacls", str(f), "/grant"])
        self.assertNotIn("/inheritance:r", args)
        self.assertIn("Brett:F", args)


@unittest.skipUnless(sys.platform == "win32", "icacls is Windows-only")
class TestSetOwnerOnlyPerms(unittest.TestCase):
    """Regression test for a real bug found during P6 verification: a bare
    `icacls DIR /inheritance:r /grant:r user:F` grants rights on the directory
    object only (no inheritable ACE), so a file created in that directory
    *after* hardening can end up with an effectively empty DACL and become
    unreadable to the very same user. Reproduced on a real (non-temp)
    C:\\Users\\<you>\\... path, not just under AppData\\Local\\Temp: on a
    fresh ZMEM_DATA dir, every session-start after the first silently lost
    core.md (PermissionError swallowed by the hook's fail-open error handling).
    Directories must get (OI)(CI) so children inherit read/write."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-ownerperms-"))

    def tearDown(self):
        import shutil
        try:
            shutil.rmtree(self.tmp, ignore_errors=True)
        except Exception:
            pass

    def test_file_created_after_hardening_is_still_readable(self):
        host.set_owner_only_perms(self.tmp)
        # Simulate what happens next in the real flow: a file (core.md,
        # store.sqlite) gets created in the now-hardened directory.
        f = self.tmp / "core.md"
        f.write_text("hello from the hardened dir\n", encoding="utf-8")
        # Must be readable by this same process/user without raising.
        self.assertEqual(f.read_text(encoding="utf-8"), "hello from the hardened dir\n")

    def test_never_raises_on_missing_username(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("USERNAME", None)
            os.environ.pop("USER", None)
            host.set_owner_only_perms(self.tmp)  # must not raise


class TestBusyRetry(unittest.TestCase):
    def test_retries_on_locked_then_succeeds(self):
        import sqlite3
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 3:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        with mock.patch("time.sleep", return_value=None):
            result = host.busy_retry(flaky, attempts=5)
        self.assertEqual(result, "ok")
        self.assertEqual(calls["n"], 3)

    def test_reraises_non_lock_operational_error(self):
        import sqlite3

        def boom():
            raise sqlite3.OperationalError("no such table: x")

        with self.assertRaises(sqlite3.OperationalError):
            host.busy_retry(boom, attempts=3)

    def test_exhausts_attempts_and_raises(self):
        import sqlite3

        def always_locked():
            raise sqlite3.OperationalError("database is locked")

        with mock.patch("time.sleep", return_value=None):
            with self.assertRaises(sqlite3.OperationalError):
                host.busy_retry(always_locked, attempts=3)


class TestImportSmoke(unittest.TestCase):
    """End-to-end: build a tiny source store, import it, assert row-count
    parity and source-unchanged proof."""

    def test_import_preserves_row_count_and_source(self):
        import importlib.util

        # The module file is literally import-store.py; '-' isn't valid in a
        # module name for a plain import statement, so load it by path.
        spec = importlib.util.spec_from_file_location(
            "zmem_import_store", SCRIPTS_DIR / "import-store.py"
        )
        import_store = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(import_store)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source_dir = tmp_path / "source"
            dest_dir = tmp_path / "dest"
            source_dir.mkdir()
            source_store = source_dir / "store.sqlite"

            # Build a minimal real store via store.py's own schema so the
            # import script's row-count/integrity queries are meaningful.
            spec2 = importlib.util.spec_from_file_location(
                "zmem_store_for_test", SCRIPTS_DIR / "store.py"
            )
            # store.py resolves STORE_PATH at import time from the environment;
            # point it at our temp source before exec'ing the module.
            with mock.patch.dict(os.environ, {"ZMEM_STORE": str(source_store)}, clear=False):
                store_mod = importlib.util.module_from_spec(spec2)
                spec2.loader.exec_module(store_mod)
                conn = store_mod.connect()
                store_mod.init_db(conn)
                store_mod.migrate(conn)
                store_mod.add_memory(
                    conn, namespace="user:global", type_="fact",
                    content="test memory one", signal="test",
                )
                store_mod.add_memory(
                    conn, namespace="user:global", type_="fact",
                    content="test memory two", signal="test",
                )
                expected_live = conn.execute(
                    "SELECT count(*) FROM memory WHERE superseded_at IS NULL"
                ).fetchone()[0]
                conn.close()

            (source_dir / "core.md").write_text("# core\n", encoding="utf-8")

            result = import_store.run_import(source_store, dest_dir, force=False)

            self.assertTrue(result["source_unchanged"])
            self.assertEqual(result["dest_integrity_check"], "ok")
            self.assertEqual(result["dest_live_rows"], expected_live)
            self.assertTrue((dest_dir / "core.md").exists())

            # Re-hash the source ourselves, independent of the script, as a
            # second source-untouched proof.
            after_hash = import_store._file_fingerprint(source_store)["sha256"]
            self.assertEqual(after_hash, result["source_sha256_after"])

            # A second import into the same non-empty dest without --force
            # must refuse rather than silently overwrite.
            with self.assertRaises(FileExistsError):
                import_store.run_import(source_store, dest_dir, force=False)

            # --force allows the overwrite.
            result2 = import_store.run_import(source_store, dest_dir, force=True)
            self.assertTrue(result2["source_unchanged"])

    def test_hindsight_source_dispatches_to_deterministic_destination(self):
        """Issue #181: --source hindsight maps the committed ten-record
        fixture to a deterministic destination (counts + digest), refuses a
        second run without --force, and a forced re-run reproduces the same
        digest."""
        import hashlib
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "zmem_import_store_hindsight", SCRIPTS_DIR / "import-store.py"
        )
        import_store = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(import_store)

        fixtures = Path(__file__).resolve().parent / "fixtures" / "hindsight"
        expected_bytes = (fixtures / "expected.jsonl").read_bytes()
        expected_digest = hashlib.sha256(expected_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "dest"
            result = import_store.run_hindsight_import(
                fixtures / "import.jsonl", dest_dir, force=False)

            self.assertEqual(result["source_count"], 10)
            self.assertEqual(result["destination_count"], 10)
            self.assertEqual(result["output_sha256"], expected_digest)
            self.assertEqual(
                (dest_dir / "hindsight-import.jsonl").read_bytes(),
                expected_bytes)

            # A second import into the same non-empty dest without --force
            # must refuse rather than silently overwrite.
            with self.assertRaises(FileExistsError):
                import_store.run_hindsight_import(
                    fixtures / "import.jsonl", dest_dir, force=False)

            # --force reproduces the identical digest.
            result2 = import_store.run_hindsight_import(
                fixtures / "import.jsonl", dest_dir, force=True)
            self.assertEqual(result2["output_sha256"], expected_digest)


class TestLegacyPluginStoreFallback(unittest.TestCase):
    """PR review PRR-002 (HIGH): a user who has not yet run import-store.py must
    not have their existing per-plugin store become invisible.

    P1 removed the original unconditional `~/.zcode/cli/plugins/data/*zmem*/`
    scan because it out-ranked `~/.zmem` and would have defeated the box-wide
    migration. These tests pin the corrected ordering: the legacy store is found
    ONLY as a last resort, and `~/.zmem` reclaims priority the moment it exists.
    """

    def setUp(self):
        self._patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._patcher.start()
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self.tmp = tempfile.mkdtemp()
        self.home = Path(self.tmp)
        self._home_patcher = mock.patch.object(
            os.path, "expanduser", lambda p: p.replace("~", str(self.home), 1)
        )
        self._home_patcher.start()

    def tearDown(self):
        self._home_patcher.stop()
        self._patcher.stop()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make(self, rel: str) -> Path:
        p = self.home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        return p

    def test_legacy_plugin_store_found_when_nothing_else_exists(self):
        legacy = self._make(".zcode/cli/plugins/data/zmem@zaxbyhub/store.sqlite")
        self.assertEqual(host.resolve_store_path(), legacy)

    def test_zmem_default_outranks_legacy_plugin_store(self):
        self._make(".zcode/cli/plugins/data/zmem@zaxbyhub/store.sqlite")
        box_wide = self._make(".zmem/store.sqlite")
        # Post-cutover: the box-wide store must win, or the migration is defeated.
        self.assertEqual(host.resolve_store_path(), box_wide)

    def test_manual_legacy_outranks_plugin_legacy(self):
        self._make(".zcode/cli/plugins/data/zmem@zaxbyhub/store.sqlite")
        manual = self._make(".zcode/memory/store.sqlite")
        self.assertEqual(host.resolve_store_path(), manual)

    def test_env_still_outranks_every_legacy_probe(self):
        self._make(".zcode/cli/plugins/data/zmem@zaxbyhub/store.sqlite")
        os.environ["ZMEM_DATA"] = str(self.home / "explicit")
        self.assertEqual(host.resolve_store_path(), self.home / "explicit" / "store.sqlite")

    def test_no_store_anywhere_returns_new_box_wide_default(self):
        self.assertEqual(host.resolve_store_path(), self.home / ".zmem" / "store.sqlite")

    def test_newest_plugin_store_wins_when_several_match(self):
        import time
        older = self._make(".zcode/cli/plugins/data/zmem@old/store.sqlite")
        newer = self._make(".zcode/cli/plugins/data/zmem@new/store.sqlite")
        old_t = time.time() - 10_000
        os.utime(older, (old_t, old_t))
        self.assertEqual(host.resolve_store_path(), newer)


if __name__ == "__main__":
    unittest.main()
