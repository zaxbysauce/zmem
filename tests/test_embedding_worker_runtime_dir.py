"""Acceptance tests for the embedding worker's private discovery material."""
from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import ctypes
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"))
from embedding_runtime_dir import RuntimeDirectory  # noqa: E402


RECORD = {"port": 12345, "generation": "generation-1", "secret": "test-secret"}


def endpoint(path: Path) -> Path:
    file = path / "endpoint.json"
    if not file.is_file():
        raise AssertionError(f"missing endpoint file: {file}")
    return file


class RuntimeDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-worker-dir-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "runtime"

    def publish(self):
        with RuntimeDirectory(self.path, create=True) as directory:
            directory.publish(RECORD)
        return endpoint(self.path)

    def test_publish_read_remove_and_exclusive_publish(self):
        with RuntimeDirectory(self.path, create=True) as server:
            server.publish(RECORD)
            with self.assertRaises(RuntimeError):
                server.publish({**RECORD, "secret": "replacement"})
            with RuntimeDirectory(self.path) as client:
                self.assertEqual(client.read(), RECORD)
            server.remove()
        with RuntimeDirectory(self.path) as client:
            with self.assertRaises(FileNotFoundError):
                client.read()

    @unittest.skipUnless(os.name == "posix", "POSIX hard-link publication")
    def test_partial_publish_rolls_back_owned_endpoint(self):
        real_unlink = os.unlink
        failed = False

        def unlink(name, *args, **kwargs):
            nonlocal failed
            if str(name).startswith(".ready-") and not failed:
                failed = True
                raise OSError("temporary cleanup failed")
            return real_unlink(name, *args, **kwargs)

        with RuntimeDirectory(self.path, create=True) as directory:
            with patch("embedding_runtime_dir.os.unlink", side_effect=unlink):
                with self.assertRaisesRegex(OSError, "temporary cleanup failed"):
                    directory.publish(RECORD)
            self.assertFalse((self.path / "endpoint.json").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX inode ownership")
    def test_remove_preserves_replacement_endpoint(self):
        with RuntimeDirectory(self.path, create=True) as directory:
            directory.publish(RECORD)
            file = self.path / "endpoint.json"
            file.unlink()
            file.write_text("replacement")
            with self.assertRaisesRegex(RuntimeError, "endpoint generation changed"):
                directory.remove()
            self.assertEqual(file.read_text(), "replacement")

    @unittest.skipUnless(os.name == "posix", "POSIX inode ownership")
    def test_endpoint_fd_lifetime(self):
        with RuntimeDirectory(self.path, create=True) as directory:
            impl = directory._impl
            directory.publish(RECORD)
            fd = impl.endpoint_fd
            info = os.fstat(fd)
            self.assertEqual((info.st_dev, info.st_ino), impl.identity)
            directory.remove()
            self.assertIsNone(impl.endpoint_fd)
            self.assertIsNone(impl.identity)
            with self.assertRaises(OSError):
                os.fstat(fd)

            directory.publish(RECORD)
            fd = impl.endpoint_fd
        self.assertIsNone(impl.endpoint_fd)
        self.assertIsNone(impl.identity)
        self.assertFalse(impl.published)
        with self.assertRaises(OSError):
            os.fstat(fd)

    @unittest.skipUnless(os.name == "posix", "POSIX inode ownership")
    def test_mismatch_retains_fd_until_close(self):
        with RuntimeDirectory(self.path, create=True) as directory:
            impl = directory._impl
            directory.publish(RECORD)
            fd = impl.endpoint_fd
            (self.path / "endpoint.json").unlink()
            (self.path / "endpoint.json").write_text("replacement")
            with self.assertRaisesRegex(RuntimeError, "endpoint generation changed"):
                directory.remove()
            self.assertEqual(os.fstat(fd).st_nlink, 0)
            self.assertEqual(impl.endpoint_fd, fd)
            self.assertTrue(impl.published)
        with self.assertRaises(OSError):
            os.fstat(fd)
        self.assertEqual((self.path / "endpoint.json").read_text(), "replacement")

    @unittest.skipUnless(os.name == "posix", "POSIX inode ownership")
    def test_failed_publication_releases_fd(self):
        with RuntimeDirectory(self.path, create=True) as directory:
            impl = directory._impl
            checked = []
            real_check = impl._check

            def check(fd, *args, **kwargs):
                real_check(fd, *args, **kwargs)
                checked.append(fd)

            with patch.object(impl, "_check", side_effect=check):
                with patch("embedding_runtime_dir.os.link", side_effect=OSError("link failed")):
                    with self.assertRaisesRegex(OSError, "link failed"):
                        directory.publish(RECORD)
            self.assertEqual(len(checked), 1)
            with self.assertRaises(OSError):
                os.fstat(checked[0])
            self.assertIsNone(impl.endpoint_fd)
            self.assertIsNone(impl.identity)
            self.assertFalse(impl.published)

    @unittest.skipUnless(os.name == "posix", "POSIX inode ownership")
    def test_failed_rollback_releases_fd(self):
        real_unlink = os.unlink
        with RuntimeDirectory(self.path, create=True) as directory:
            impl = directory._impl
            retained = []
            real_release = impl._release_endpoint

            def release():
                retained.append(impl.endpoint_fd)
                real_release()

            def unlink(name, *args, **kwargs):
                if str(name).startswith(".ready-") or name == "endpoint.json":
                    raise OSError("cleanup failed")
                return real_unlink(name, *args, **kwargs)

            with patch.object(impl, "_release_endpoint", side_effect=release):
                with patch("embedding_runtime_dir.os.unlink", side_effect=unlink):
                    with self.assertRaisesRegex(OSError, "cleanup failed"):
                        directory.publish(RECORD)
            self.assertEqual(len(retained), 1)
            with self.assertRaises(OSError):
                os.fstat(retained[0])
            self.assertIsNone(impl.endpoint_fd)
            self.assertIsNone(impl.identity)
            self.assertFalse(impl.published)

    @unittest.skipUnless(os.name == "posix", "POSIX modes and uid")
    def test_posix_owner_modes_and_weak_permissions_refused(self):
        file = self.publish()
        for item, mode in ((self.path, 0o700), (file, 0o600)):
            info = item.stat()
            self.assertEqual(info.st_uid, os.geteuid())
            self.assertEqual(stat.S_IMODE(info.st_mode), mode)
        os.chmod(self.path, 0o755)
        with self.assertRaises(Exception):
            with RuntimeDirectory(self.path) as directory:
                directory.read()
        os.chmod(self.path, 0o700)
        os.chmod(file, 0o644)
        with self.assertRaises(Exception):
            with RuntimeDirectory(self.path) as directory:
                directory.read()

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_posix_symlink_directory_and_endpoint_refused(self):
        file = self.publish()
        alias = self.root / "alias"
        alias.symlink_to(self.path, target_is_directory=True)
        with self.assertRaises(Exception):
            with RuntimeDirectory(alias) as directory:
                directory.read()
        target = self.root / "external"
        target.write_bytes(file.read_bytes())
        file.unlink()
        file.symlink_to(target)
        with self.assertRaises(Exception):
            with RuntimeDirectory(self.path) as directory:
                directory.read()

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks")
    def test_posix_symlink_ancestor_refused(self):
        parent = self.root / "parent"
        parent.mkdir(mode=0o700)
        path = parent / "runtime"
        with RuntimeDirectory(path, create=True) as directory:
            directory.publish(RECORD)
        alias = self.root / "parent-link"
        alias.symlink_to(parent, target_is_directory=True)
        with self.assertRaises(Exception):
            with RuntimeDirectory(alias / "runtime") as directory:
                directory.read()

    @unittest.skipUnless(os.name == "posix", "POSIX uid ownership")
    def test_posix_wrong_owner_refused(self):
        if os.geteuid() != 0:
            self.skipTest("requires POSIX chown privilege")
        file = self.publish()
        for item in (self.path, file):
            os.chown(item, 1, -1)
            try:
                with self.assertRaises(Exception):
                    with RuntimeDirectory(self.path) as directory:
                        directory.read()
            finally:
                os.chown(item, 0, -1)

    @unittest.skipUnless(os.name == "nt", "Windows handle ownership")
    def test_windows_validation_failure_cleans_only_created_file(self):
        import embedding_runtime_dir as runtime

        with RuntimeDirectory(self.path, create=True) as directory:
            impl = directory._impl
            with patch.object(impl, "_check_security", side_effect=PermissionError("validation failed")):
                with self.assertRaisesRegex(PermissionError, "validation failed"):
                    directory.publish(RECORD)
            self.assertEqual(list(self.path.glob(".ready-*")), [])
            self.assertTrue((self.path / "owner.lock").exists())

            directory.publish(RECORD)
            with patch.object(impl, "_check_security", side_effect=PermissionError("validation failed")):
                with self.assertRaisesRegex(PermissionError, "validation failed"):
                    impl._open(self.path / "endpoint.json", runtime._READ_CONTROL | runtime._DELETE,
                               secure=True, share=runtime._SHARE_READ_WRITE_DELETE)
            self.assertTrue((self.path / "endpoint.json").exists())
            with RuntimeDirectory(self.path) as reader:
                self.assertEqual(reader.read(), RECORD)
            directory.remove()

    @unittest.skipUnless(os.name == "nt", "Windows DACLs")
    def test_windows_owner_and_protected_dacl(self):
        file = self.publish()
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        advapi.GetSecurityDescriptorControl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
        advapi.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        token = wintypes.HANDLE()
        self.assertTrue(advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)))
        try:
            size = wintypes.DWORD()
            advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
            self.assertGreater(size.value, 0)
            buffer = ctypes.create_string_buffer(size.value)
            self.assertTrue(advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)))
            user_sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
            for item in (self.path, file):
                owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
                result = advapi.GetNamedSecurityInfoW(str(item), 1, 0x00000005, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
                self.assertEqual(result, 0)
                try:
                    self.assertTrue(advapi.EqualSid(owner, user_sid), str(item))
                    self.assertTrue(dacl.value, f"NULL DACL: {item}")
                    control, revision = wintypes.WORD(), wintypes.DWORD()
                    self.assertTrue(advapi.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)))
                    self.assertTrue(control.value & 0x1000, f"unprotected DACL: {item}")
                finally:
                    kernel.LocalFree(descriptor)
        finally:
            kernel.CloseHandle(token)

    @unittest.skipUnless(os.name == "nt", "Windows DACLs")
    def test_windows_weak_directory_and_file_dacls_refused(self):
        file = self.publish()
        icacls = str(Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe")
        # Use the well-known Everyone SID so this does not depend on locale.
        def grant_everyone(path):
            subprocess.run([icacls, str(path), "/grant", "*S-1-1-0:(R)"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        grant_everyone(file)
        with self.assertRaises(Exception):
            with RuntimeDirectory(self.path) as directory:
                directory.read()
        file.unlink()
        with RuntimeDirectory(self.path, create=True) as directory:
            directory.publish(RECORD)
        grant_everyone(self.path)
        with self.assertRaises(Exception):
            with RuntimeDirectory(self.path) as directory:
                directory.read()

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_windows_junction_directory_refused(self):
        self.publish()
        junction = self.root / "junction"
        cmd = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
        subprocess.run([cmd, "/d", "/c", "mklink", "/J", str(junction), str(self.path)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(junction.rmdir)
        with self.assertRaises(Exception):
            with RuntimeDirectory(junction) as directory:
                directory.read()

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_windows_junction_ancestor_refused(self):
        parent = self.root / "parent"
        parent.mkdir()
        path = parent / "runtime"
        with RuntimeDirectory(path, create=True) as directory:
            directory.publish(RECORD)
        junction = self.root / "parent-junction"
        cmd = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
        subprocess.run([cmd, "/d", "/c", "mklink", "/J", str(junction), str(parent)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(junction.rmdir)
        with self.assertRaises(Exception):
            with RuntimeDirectory(junction / "runtime") as directory:
                directory.read()


if __name__ == "__main__":
    unittest.main()
