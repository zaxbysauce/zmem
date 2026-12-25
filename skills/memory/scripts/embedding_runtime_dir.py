"""Private, single-owner discovery directory for the embedding worker."""
from __future__ import annotations

import json
import os
import secrets
import stat
import time
from pathlib import Path

_MAX_RECORD = 16384
_ENDPOINT = "endpoint.json"
_LOCK = "owner.lock"

# Win32 access rights, creation dispositions, and file open flags.
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_READ_CONTROL = 0x00020000
_DELETE = 0x00010000
_READ_ATTRIBUTES = 0x0080
_CREATE_NEW = 1
_OPEN_EXISTING = 3
_OPEN_ALWAYS = 4
_SHARE_READ_WRITE = 3
_SHARE_READ_WRITE_DELETE = 7
_NORMAL_ATTRIBUTES = 0x0080
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32
_ERROR_ALREADY_EXISTS = 183


class RuntimeDirectory:
    """Pin the directory, verify its security, and optionally own its lock."""

    def __init__(self, path, create=False, *, inherit_children=False, lock_existing=False):
        self.inherit_children = inherit_children
        self.lock_existing = lock_existing
        self.path = Path(os.path.abspath(os.fspath(path)))
        self.create = create
        self._impl = None

    def __enter__(self):
        if os.name == "nt":
            impl = _WindowsDirectory(self.path, self.create, self.inherit_children, self.lock_existing)
        else:
            impl = _PosixDirectory(self.path, self.create, self.lock_existing)
        try:
            impl.open()
        except BaseException as exc:
            impl.close()
            if isinstance(exc, OSError):
                # The component that refused; it can be a parent of self.path.
                exc.refused_path = str(getattr(impl, "current", self.path))
            raise
        self._impl = impl
        return self

    def __exit__(self, *args):
        self._impl.close()
        self._impl = None

    def sync_directory(self):
        """Persist the pinned directory and its entry in its parent on POSIX."""
        if os.name != "nt":
            for directory in reversed(self._impl.dirs[-2:]):
                os.fsync(directory)

    def publish(self, record):
        if not self.create:
            raise RuntimeError("directory is not an unpublished owner")
        if not isinstance(record, dict):
            raise ValueError("record must be an object")
        data = json.dumps(record, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(data) > _MAX_RECORD:
            raise ValueError("record too large")
        self._impl.publish(data)

    def read(self):
        data = self._impl.read()
        value = json.loads(data.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("record must be an object")
        return value

    def remove(self):
        self._impl.remove()

    def discard_stale(self, record):
        """Remove a reaped owned generation while holding the existing lock.

        POSIX relies on cooperating owners respecting that lock, as does remove():
        a same-user process ignoring it can replace the entry between stat and unlink.
        """
        if self._impl is None or not self.lock_existing or self.create or self._impl.lock is None:
            raise RuntimeError("existing owner lock required")
        if (not isinstance(record, dict) or set(record) != {"port", "secret"}
                or type(record["port"]) is not int or not isinstance(record["secret"], str)):
            raise ValueError("invalid endpoint record")
        return self._impl.discard_stale(record)


def _matches_record(data, record):
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return (isinstance(value, dict) and set(value) == {"port", "secret"}
            and type(value["port"]) is int and isinstance(value["secret"], str)
            and value == record)


class _PosixDirectory:
    def __init__(self, path, create, lock_existing):
        self.path, self.create = path, create
        self.lock_existing = lock_existing
        self.dirs = []
        self.lock = None
        self.published = False
        self.identity = None
        self.endpoint_fd = None

    @staticmethod
    def _check(fd, mode, directory=False):
        info = os.fstat(fd)
        if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
                or (directory and not stat.S_ISDIR(info.st_mode))
                or (not directory and not stat.S_ISREG(info.st_mode))):
            raise PermissionError("insecure runtime object")

    @staticmethod
    def _check_ancestor(fd):
        info = os.fstat(fd)
        if info.st_uid not in (0, os.geteuid()):
            raise PermissionError("untrusted runtime ancestor owner")
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise PermissionError("writable runtime ancestor")

    def open(self):
        import fcntl
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parts = self.path.parts
        self.current = Path(parts[0])
        current = os.open(parts[0], flags)
        self.dirs.append(current)
        self._check_ancestor(current)
        for i, part in enumerate(parts[1:]):
            last = i == len(parts[1:]) - 1
            self.current = Path(*parts[:i + 2])
            if last and self.create:
                try:
                    os.mkdir(part, 0o700, dir_fd=current)
                except FileExistsError:
                    pass
            current = os.open(part, flags, dir_fd=current)
            self.dirs.append(current)
            if not last:
                self._check_ancestor(current)
        self._check(current, 0o700, True)
        if self.create or self.lock_existing:
            flags = os.O_RDWR | os.O_NOFOLLOW
            if self.create:
                flags |= os.O_CREAT
            self.current = self.path / _LOCK
            self.lock = os.open(_LOCK, flags, 0o600, dir_fd=current)
            self._check(self.lock, 0o600)
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if self.create:
            # A previous owner may have died without removing its record.
            try:
                os.unlink(_ENDPOINT, dir_fd=current)
            except FileNotFoundError:
                pass

    def publish(self, data):
        if self.lock is None or self.published:
            raise RuntimeError("directory is not an unpublished owner")
        directory = self.dirs[-1]
        name = ".ready-" + secrets.token_hex(16)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            try:
                self._check(fd, 0o600)
                info = os.fstat(fd)
                self.identity = (info.st_dev, info.st_ino)
                # Keep the inode alive even if its last directory entry is removed.
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(name, _ENDPOINT, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                self.endpoint_fd = fd
                fd = None
                self.published = True
            finally:
                if fd is not None:
                    os.close(fd)
                os.unlink(name, dir_fd=directory)
        except BaseException:
            try:
                if self.published:
                    self.remove()
            finally:
                # Rollback can itself fail; never retain a partial publication.
                self._release_endpoint()
            raise

    def _release_endpoint(self):
        fd = self.endpoint_fd
        self.endpoint_fd = None
        self.identity = None
        self.published = False
        if fd is not None:
            os.close(fd)

    def read(self):
        fd = os.open(_ENDPOINT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.dirs[-1])
        try:
            self._check(fd, 0o600)
            with os.fdopen(fd, "rb") as stream:
                fd = None
                data = stream.read(_MAX_RECORD + 1)
            if len(data) > _MAX_RECORD:
                raise ValueError("record too large")
            return data
        finally:
            if fd is not None:
                os.close(fd)

    def discard_stale(self, record):
        directory = self.dirs[-1]
        try:
            fd = os.open(_ENDPOINT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return False
        try:
            self._check(fd, 0o600)
            info = os.fstat(fd)
            data = os.read(fd, _MAX_RECORD + 1)
            if len(data) > _MAX_RECORD or not _matches_record(data, record):
                return False
            try:
                current = os.stat(_ENDPOINT, dir_fd=directory, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                    return False
                os.unlink(_ENDPOINT, dir_fd=directory)
            except FileNotFoundError:
                return False
            return True
        finally:
            os.close(fd)

    def remove(self):
        if self.lock is None or not self.published:
            raise RuntimeError("not the publishing owner")
        info = os.stat(_ENDPOINT, dir_fd=self.dirs[-1], follow_symlinks=False)
        if (info.st_dev, info.st_ino) != self.identity:
            raise RuntimeError("endpoint generation changed")
        os.unlink(_ENDPOINT, dir_fd=self.dirs[-1])
        self._release_endpoint()

    def close(self):
        try:
            self._release_endpoint()
        finally:
            if self.lock is not None:
                os.close(self.lock)
                self.lock = None
            for fd in reversed(self.dirs):
                os.close(fd)
            self.dirs.clear()


class _WindowsDirectory:
    """Use non-delete-sharing handles to pin every component and read by handle."""

    def __init__(self, path, create, inherit_children, lock_existing):
        import ctypes
        from ctypes import wintypes
        self.c, self.w = ctypes, wintypes
        self.path, self.create = path, create
        self.inherit_children = inherit_children
        self.lock_existing = lock_existing
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        p, d, h = ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE
        self.k.CreateFileW.argtypes = [wintypes.LPCWSTR, d, d, p, d, d, h]
        self.k.CreateFileW.restype = h
        self.k.CloseHandle.argtypes = [h]
        self.k.GetCurrentProcess.restype = h
        self.k.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        self.k.GetDriveTypeW.restype = d
        self.k.LocalFree.argtypes = [p]
        self.k.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, p]
        self.k.GetFileInformationByHandleEx.argtypes = [h, ctypes.c_int, p, d]
        self.k.ReadFile.argtypes = [h, p, d, ctypes.POINTER(d), p]
        self.k.WriteFile.argtypes = [h, p, d, ctypes.POINTER(d), p]
        self.k.FlushFileBuffers.argtypes = [h]
        self.k.MoveFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        self.k.DeleteFileW.argtypes = [wintypes.LPCWSTR]
        self.k.LockFileEx.argtypes = [h, d, d, d, d, p]
        self.k.SetFileInformationByHandle.argtypes = [h, ctypes.c_int, p, d]
        self.a.OpenProcessToken.argtypes = [h, d, ctypes.POINTER(h)]
        self.a.GetTokenInformation.argtypes = [h, ctypes.c_int, p, d, ctypes.POINTER(d)]
        self.a.ConvertSidToStringSidW.argtypes = [p, ctypes.POINTER(p)]
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [wintypes.LPCWSTR, d, ctypes.POINTER(p), p]
        self.a.GetSecurityInfo.argtypes = [h, ctypes.c_int, d, ctypes.POINTER(p), p, ctypes.POINTER(p), p, ctypes.POINTER(p)]
        self.a.GetSecurityDescriptorControl.argtypes = [p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(d)]
        self.a.GetAclInformation.argtypes = [p, p, d, ctypes.c_int]
        self.a.GetAce.argtypes = [p, d, ctypes.POINTER(p)]
        self.a.EqualSid.argtypes = [p, p]
        self.handles = []
        self.lock = None
        self.descriptor = None
        self.published = False
        self.endpoint_handle = None

    def _error(self):
        raise self.c.WinError(self.c.get_last_error())

    def _retry_path_operation(self, operation, *paths, missing_ok=False):
        """Allow a short time for a prior reader to close a delete-pending file."""
        deadline = time.monotonic() + 0.25
        while True:
            if operation(*(str(path) for path in paths)):
                return
            error = self.c.get_last_error()
            if missing_ok and error == _ERROR_FILE_NOT_FOUND:
                return
            remaining = deadline - time.monotonic()
            if error not in (_ERROR_ACCESS_DENIED, _ERROR_SHARING_VIOLATION) or remaining <= 0:
                raise self.c.WinError(error)
            time.sleep(min(0.01, remaining))

    def _token(self):
        c, w = self.c, self.w
        token = w.HANDLE()
        if not self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, c.byref(token)):
            self._error()
        try:
            size = w.DWORD()
            self.a.GetTokenInformation(token, 1, None, 0, c.byref(size))
            if not size.value:
                self._error()
            self.token_buffer = c.create_string_buffer(size.value)
            if not self.a.GetTokenInformation(token, 1, self.token_buffer, size, c.byref(size)):
                self._error()
            self.sid = c.cast(self.token_buffer, c.POINTER(c.c_void_p))[0]
            sid_string = c.c_void_p()
            if not self.a.ConvertSidToStringSidW(self.sid, c.byref(sid_string)):
                self._error()
            try:
                text = c.wstring_at(sid_string)
            finally:
                self.k.LocalFree(sid_string)
            sd = c.c_void_p()
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                "O:" + text + "D:P(A;" + ("OICI" if self.inherit_children else "")
                + ";FA;;;" + text + ")", 1, c.byref(sd), None
            ):
                self._error()
            self.descriptor = sd
        finally:
            self.k.CloseHandle(token)

    def _attributes(self):
        c, w = self.c, self.w
        class SecurityAttributes(c.Structure):
            _fields_ = [("length", w.DWORD), ("descriptor", c.c_void_p), ("inherit", w.BOOL)]
        return SecurityAttributes(c.sizeof(SecurityAttributes), self.descriptor, False)

    def _open(self, path, access, disposition=_OPEN_EXISTING, directory=False, secure=False,
              share=_SHARE_READ_WRITE):
        c = self.c
        attrs = self._attributes() if disposition != _OPEN_EXISTING else None
        handle = self.k.CreateFileW(str(path), access, share, c.byref(attrs) if attrs else None,
                                    disposition, _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else _NORMAL_ATTRIBUTES), None)
        if handle == c.c_void_p(-1).value:
            self._error()
        try:
            info = (self.w.DWORD * 2)()
            if not self.k.GetFileInformationByHandleEx(handle, 9, c.byref(info), c.sizeof(info)):
                self._error()
            if (info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or bool(info[0] & stat.FILE_ATTRIBUTE_DIRECTORY) != directory):
                raise PermissionError("reparse point or unexpected object type")
            if secure:
                self._check_security(handle)
            return handle
        except BaseException:
            try:
                # Only a successful CREATE_NEW with DELETE access proves ownership.
                if disposition == _CREATE_NEW and access & _DELETE:
                    delete = c.c_ubyte(1)
                    if not self.k.SetFileInformationByHandle(handle, 4, c.byref(delete), c.sizeof(delete)):
                        self._error()
            finally:
                if not self.k.CloseHandle(handle):
                    self._error()
            raise

    def _check_security(self, handle):
        c, w = self.c, self.w
        owner, acl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
        result = self.a.GetSecurityInfo(handle, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(descriptor))
        if result:
            raise OSError(result, "GetSecurityInfo failed")
        try:
            control, revision = w.WORD(), w.DWORD()
            if not owner.value or not self.a.EqualSid(owner, self.sid) or not acl.value:
                raise PermissionError("wrong owner or NULL DACL")
            if not self.a.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision)):
                self._error()
            if not control.value & 0x1000:
                raise PermissionError("unprotected DACL")
            info = (w.DWORD * 3)()
            if not self.a.GetAclInformation(acl, c.byref(info), c.sizeof(info), 2):
                self._error()
            if not info[0]:
                raise PermissionError("empty DACL")
            for i in range(info[0]):
                ace = c.c_void_p()
                if not self.a.GetAce(acl, i, c.byref(ace)):
                    self._error()
                header = (c.c_ubyte * 4).from_address(ace.value)
                # Only ordinary, explicit allow ACEs for this user's SID.
                if header[0] != 0 or header[1] & 0x10 or not self.a.EqualSid(ace.value + 8, self.sid):
                    raise PermissionError("untrusted DACL entry")
        finally:
            self.k.LocalFree(descriptor)

    def open(self):
        c = self.c
        self._token()
        parts = self.path.parts
        if not parts or str(parts[0]).startswith("\\\\"):
            raise OSError("UNC runtime directories are unsupported")
        if self.k.GetDriveTypeW(str(parts[0])) in (0, 1, 4):
            raise OSError("remote or unavailable runtime drive")
        path = self.current = Path(parts[0])
        self.handles.append(self._open(path, _READ_ATTRIBUTES, directory=True))
        for i, part in enumerate(parts[1:]):
            path = self.current = path / part
            last = i == len(parts[1:]) - 1
            if last and self.create:
                attrs = self._attributes()
                if not self.k.CreateDirectoryW(str(path), c.byref(attrs)) and c.get_last_error() != _ERROR_ALREADY_EXISTS:
                    self._error()
            self.handles.append(self._open(path, _READ_ATTRIBUTES | (_READ_CONTROL if last else 0),
                                           directory=True, secure=last))
        if len(parts) == 1:
            raise OSError("runtime directory cannot be a volume root")
        if self.create or self.lock_existing:
            disposition = _OPEN_ALWAYS if self.create else _OPEN_EXISTING
            self.current = path / _LOCK
            self.lock = self._open(path / _LOCK, _GENERIC_READ | _GENERIC_WRITE | _READ_CONTROL,
                                   disposition, secure=True)
            class Overlapped(c.Structure):
                _fields_ = [("internal", c.c_size_t), ("internal_high", c.c_size_t),
                            ("offset", self.w.DWORD), ("offset_high", self.w.DWORD), ("event", self.w.HANDLE)]
            self.overlapped = Overlapped()
            if not self.k.LockFileEx(self.lock, 3, 0, 1, 0, c.byref(self.overlapped)):
                self._error()
        if self.create:
            self._retry_path_operation(self.k.DeleteFileW, path / _ENDPOINT, missing_ok=True)

    def publish(self, data):
        if self.lock is None or self.published:
            raise RuntimeError("directory is not an unpublished owner")
        c = self.c
        temporary = self.path / (".ready-" + secrets.token_hex(16))
        handle = None
        try:
            handle = self._open(temporary, _GENERIC_WRITE | _READ_CONTROL | _DELETE,
                                _CREATE_NEW, secure=True, share=_SHARE_READ_WRITE_DELETE)
            count = self.w.DWORD()
            buffer = c.create_string_buffer(data)
            if not self.k.WriteFile(handle, buffer, len(data), c.byref(count), None) or count.value != len(data):
                self._error()
            if not self.k.FlushFileBuffers(handle):
                self._error()
            self.endpoint_handle = handle
            handle = None
            self.published = True
            # Retain ownership before the move, including if the move reports
            # failure after changing the namespace.
            self._retry_path_operation(self.k.MoveFileW, temporary, self.path / _ENDPOINT)
        except BaseException:
            if self.published:
                self.remove()
            raise
        finally:
            if handle is not None:
                # Delete only the file we created, through its retained handle.
                delete = c.c_ubyte(1)
                self.k.SetFileInformationByHandle(handle, 4, c.byref(delete), c.sizeof(delete))
                self.k.CloseHandle(handle)

    def read(self):
        c = self.c
        handle = self._open(self.path / _ENDPOINT, _GENERIC_READ | _READ_CONTROL,
                            secure=True, share=_SHARE_READ_WRITE_DELETE)
        try:
            buf = c.create_string_buffer(_MAX_RECORD + 1)
            count = self.w.DWORD()
            if not self.k.ReadFile(handle, buf, len(buf), c.byref(count), None):
                self._error()
            if count.value > _MAX_RECORD:
                raise ValueError("record too large")
            return buf.raw[:count.value]
        finally:
            self.k.CloseHandle(handle)

    def discard_stale(self, record):
        c = self.c
        try:
            # Deny delete sharing so the checked name cannot be replaced while held.
            handle = self._open(self.path / _ENDPOINT, _GENERIC_READ | _READ_CONTROL | _DELETE,
                                secure=True, share=_SHARE_READ_WRITE)
        except FileNotFoundError:
            return False
        try:
            buf = c.create_string_buffer(_MAX_RECORD + 1)
            count = self.w.DWORD()
            if not self.k.ReadFile(handle, buf, len(buf), c.byref(count), None):
                self._error()
            if count.value > _MAX_RECORD or not _matches_record(buf.raw[:count.value], record):
                return False
            delete = c.c_ubyte(1)
            if not self.k.SetFileInformationByHandle(handle, 4, c.byref(delete), c.sizeof(delete)):
                self._error()
            return True
        finally:
            self.k.CloseHandle(handle)

    def remove(self):
        if self.lock is None or not self.published:
            raise RuntimeError("not the publishing owner")
        delete = self.c.c_ubyte(1)
        if not self.k.SetFileInformationByHandle(self.endpoint_handle, 4, self.c.byref(delete), self.c.sizeof(delete)):
            self._error()
        self.k.CloseHandle(self.endpoint_handle)
        self.endpoint_handle = None
        self.published = False

    def close(self):
        if self.endpoint_handle is not None:
            self.k.CloseHandle(self.endpoint_handle)
            self.endpoint_handle = None
        if self.lock is not None:
            self.k.CloseHandle(self.lock)
            self.lock = None
        for handle in reversed(self.handles):
            self.k.CloseHandle(handle)
        self.handles.clear()
        if self.descriptor:
            self.k.LocalFree(self.descriptor)
            self.descriptor = None
