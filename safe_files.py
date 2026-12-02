# SPDX-FileCopyrightText: 2026 Melkyzedec
# SPDX-License-Identifier: AGPL-3.0-only

"""Filesystem operations anchored to an open directory."""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


if os.name == "nt":
    import ctypes as c
    import msvcrt
    from ctypes import wintypes as w

    _kernel = c.WinDLL("kernel32", use_last_error=True)
    _ntdll = c.WinDLL("ntdll")
    _advapi = c.WinDLL("advapi32", use_last_error=True)
    _DELETE = 0x10000
    _SYNCHRONIZE = 0x100000
    _READ_ATTRIBUTES = 0x80
    _DIRECTORY = 0x10
    _REPARSE = 0x400
    _SHARE_READ_WRITE = 3  # Keep the opened name pinned against removal or rename.
    _INVALID_HANDLE = c.c_void_p(-1).value

    class _IoStatus(c.Structure):
        _fields_ = [("status", c.c_void_p), ("information", c.c_size_t)]

    class _UnicodeString(c.Structure):
        _fields_ = [("length", w.USHORT), ("maximum", w.USHORT), ("buffer", w.LPWSTR)]

    class _ObjectAttributes(c.Structure):
        _fields_ = [("length", w.ULONG), ("root", w.HANDLE), ("name", c.POINTER(_UnicodeString)),
                    ("attributes", w.ULONG), ("security", c.c_void_p), ("quality", c.c_void_p)]

    class _TagInfo(c.Structure):
        _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]

    class _FileIdInfo(c.Structure):
        _fields_ = [("volume", c.c_uint64), ("identifier", c.c_ubyte * 16)]

    class _RenameInfo(c.Structure):
        _fields_ = [("replace", w.BOOL), ("root", w.HANDLE), ("length", w.DWORD), ("name", w.WCHAR * 1)]

    class _FullSizeInfo(c.Structure):
        _fields_ = [("total", c.c_int64), ("available", c.c_int64), ("actual_available", c.c_int64),
                    ("sectors_per_unit", w.ULONG), ("bytes_per_sector", w.ULONG)]

    def _bind(dll, name, result, *arguments):
        function = getattr(dll, name)
        function.restype = result
        function.argtypes = arguments
        return function

    _create = _bind(_kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, w.DWORD, w.DWORD,
                    c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    _close = _bind(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
    _get_info = _bind(_kernel, "GetFileInformationByHandleEx", w.BOOL, w.HANDLE, c.c_int,
                      c.c_void_p, w.DWORD)
    _set_info = _bind(_kernel, "SetFileInformationByHandle", w.BOOL, w.HANDLE, c.c_int,
                      c.c_void_p, w.DWORD)
    _get_volume = _bind(_kernel, "GetVolumeInformationByHandleW", w.BOOL, w.HANDLE, w.LPWSTR, w.DWORD,
                        c.c_void_p, c.c_void_p, c.POINTER(w.DWORD), w.LPWSTR, w.DWORD)
    _nt_open = _bind(_ntdll, "NtCreateFile", w.LONG, c.POINTER(w.HANDLE), w.ULONG,
                     c.POINTER(_ObjectAttributes), c.POINTER(_IoStatus), c.c_void_p,
                     w.ULONG, w.ULONG, w.ULONG, w.ULONG, c.c_void_p, w.ULONG)
    _nt_list = _bind(_ntdll, "NtQueryDirectoryFile", w.LONG, w.HANDLE, w.HANDLE, c.c_void_p,
                     c.c_void_p, c.POINTER(_IoStatus), c.c_void_p, w.ULONG, c.c_int,
                     c.c_ubyte, c.c_void_p, c.c_ubyte)
    _nt_volume = _bind(_ntdll, "NtQueryVolumeInformationFile", w.LONG, w.HANDLE,
                       c.POINTER(_IoStatus), c.c_void_p, w.ULONG, c.c_int)
    _nt_set = _bind(_ntdll, "NtSetInformationFile", w.LONG, w.HANDLE, c.POINTER(_IoStatus),
                    c.c_void_p, w.ULONG, c.c_int)
    _dos_error = _bind(_ntdll, "RtlNtStatusToDosError", w.ULONG, w.LONG)
    _convert_security = _bind(_advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW",
                              w.BOOL, w.LPCWSTR, w.DWORD, c.POINTER(c.c_void_p), c.c_void_p)
    _local_free = _bind(_kernel, "LocalFree", c.c_void_p, c.c_void_p)

    def _check(status):
        if status < 0:
            raise c.WinError(_dos_error(status))

    def _open_native(parent, name, access, *, create=False, directory=False, security=None,
                     share=_SHARE_READ_WRITE, object_flags=0x40):
        name_buffer = c.create_unicode_buffer(name)
        length = len(name.encode("utf-16-le", errors="surrogatepass"))
        name_info = _UnicodeString(length, length + 2, c.cast(name_buffer, w.LPWSTR))
        attributes = _ObjectAttributes(c.sizeof(_ObjectAttributes), parent, c.pointer(name_info),
                                       object_flags, security, None)
        handle = w.HANDLE()
        # Open the reparse point itself so callers can inspect or remove it.
        options = 0x200000 | 0x20  # FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT
        if create:
            options |= 1 if directory else 0x40  # FILE_DIRECTORY_FILE / FILE_NON_DIRECTORY_FILE
        _check(_nt_open(c.byref(handle), access | _READ_ATTRIBUTES | _SYNCHRONIZE,
                        c.byref(attributes), c.byref(_IoStatus()), None, 0,
                        share, 2 if create else 1, options, None, 0))
        return handle.value

    def _open_relative(parent, name, access, **options):
        if not name or name in {".", ".."} or any(char in name for char in "\\/\0:"):
            raise ValueError("Nom d’entrée invalide.")
        return _open_native(parent, name, access, **options)

    def _information(handle, kind, value):
        if not _get_info(handle, kind, c.byref(value), c.sizeof(value)):
            raise c.WinError(c.get_last_error())
        return value

    def _attributes(handle):
        return _information(handle, 9, _TagInfo()).attributes

    def _verify_identity(handle, expected):
        if expected is not None:
            info = _information(handle, 18, _FileIdInfo())
            identifier = int.from_bytes(bytes(info.identifier), "little")
            if (info.volume, identifier) != (expected.st_dev, expected.st_ino):
                raise OSError("L’entrée a changé depuis sa sélection.")

    def _delete(handle):
        value = c.c_ubyte(1)
        if not _set_info(handle, 4, c.byref(value), c.sizeof(value)):  # FileDispositionInfo
            raise c.WinError(c.get_last_error())

    def _rename(handle, parent, name):
        encoded = name.encode("utf-16-le", errors="surrogatepass")
        length = _RenameInfo.name.offset + len(encoded)
        buffer = c.create_string_buffer(max(length, c.sizeof(_RenameInfo)))
        info = _RenameInfo.from_buffer(buffer)
        info.root = parent
        info.length = len(encoded)
        c.memmove(c.addressof(buffer) + _RenameInfo.name.offset, encoded, len(encoded))
        _check(_nt_set(handle, c.byref(_IoStatus()), buffer, length, 10))  # FileRenameInformation

    def _as_file(handle, mode):
        try:
            flags = os.O_BINARY | (os.O_RDWR if "+" in mode else os.O_WRONLY)
            descriptor = msvcrt.open_osfhandle(handle, flags)
        except BaseException:
            _close(handle)
            raise
        try:
            return os.fdopen(descriptor, mode, buffering=0 if "+" in mode else -1)
        except BaseException:
            os.close(descriptor)
            raise

    class Directory:
        def __init__(self, handle):
            self.handle = handle

        @classmethod
        @contextmanager
        def open(cls, path, *, expected=None, removable=False, writable=False):
            path = Path(path).absolute()
            name, *components = path.parts
            if not name.startswith("\\\\?\\"):
                name = ("\\\\?\\UNC\\" + name[2:]) if name.startswith("\\\\") else ("\\\\?\\" + name)
            access = 1 | (6 if writable else 0) | (_DELETE if removable else 0)
            root_access = _READ_ATTRIBUTES if components else access | _READ_ATTRIBUTES
            handle = _create(name, root_access,
                             _SHARE_READ_WRITE, None, 3, 0x02200000, None)
            if handle == _INVALID_HANDLE:
                raise c.WinError(c.get_last_error())
            try:
                if components:
                    # Resolve below the volume root in one call, refusing intermediate reparses too.
                    child = _open_native(handle, "\\".join(components), access,
                                         object_flags=0x1040)  # CASE_INSENSITIVE | DONT_REPARSE
                    _close(handle)
                    handle = child
                if _attributes(handle) & (_REPARSE | _DIRECTORY) != _DIRECTORY:
                    raise OSError("Le dossier n’est pas un dossier ordinaire.")
                _verify_identity(handle, expected)
                yield cls(handle)
            finally:
                _close(handle)

        def names(self):
            buffer = c.create_string_buffer(16384)
            restart = 1
            while True:
                status = _nt_list(self.handle, None, None, None, c.byref(_IoStatus()), buffer,
                                  len(buffer), 12, 0, None, restart)  # FileNamesInformation
                restart = 0
                if status & 0xFFFFFFFF == 0x80000006:  # STATUS_NO_MORE_FILES
                    return
                _check(status)
                position = 0
                while True:
                    offset, _, size = (w.ULONG * 3).from_buffer(buffer, position)
                    name = buffer[position + 12:position + 12 + size].decode("utf-16-le", errors="surrogatepass")
                    if name not in {".", ".."}:
                        yield name
                    if not offset:
                        break
                    position += offset

        def available_space(self):
            info = _FullSizeInfo()
            _check(_nt_volume(self.handle, c.byref(_IoStatus()), c.byref(info), c.sizeof(info), 7))
            allocation_unit = info.sectors_per_unit * info.bytes_per_sector
            return info.available * allocation_unit, allocation_unit

        def delete(self):
            _delete(self.handle)

        def remove(self, name, *, expected=None, recursive=False):
            handle = _open_relative(self.handle, name, _DELETE | (1 if recursive else 0))
            try:
                attributes = _attributes(handle)
                if expected is not None:
                    if attributes & (_DIRECTORY | _REPARSE):
                        raise OSError("Le fichier sélectionné a été remplacé.")
                    _verify_identity(handle, expected)
                if recursive and attributes & (_REPARSE | _DIRECTORY) == _DIRECTORY:
                    directory = Directory(handle)
                    for child in list(directory.names()):
                        try:
                            directory.remove(child, recursive=True)
                        except FileNotFoundError:
                            pass
                _delete(handle)
            finally:
                _close(handle)

        @contextmanager
        def marker(self, name, *, expected=None):
            handle = _open_relative(self.handle, name, _DELETE | 3)
            try:
                if _attributes(handle) & (_REPARSE | _DIRECTORY):
                    raise OSError("Marqueur d’import invalide.")
                _verify_identity(handle, expected)
            except BaseException:
                _close(handle)
                raise
            with _as_file(handle, "r+b") as output:
                yield output, lambda: _delete(handle)

        def restore_marker(self, name, contents):
            handle = _open_relative(self.handle, name, 2, create=True, share=0)
            with _as_file(handle, "wb") as output:
                output.write(contents)

        @contextmanager
        def private_child(self):
            flags = w.DWORD()
            if not _get_volume(self.handle, None, 0, None, None, c.byref(flags), None, 0):
                raise c.WinError(c.get_last_error())
            if not flags.value & 8:  # FILE_PERSISTENT_ACLS
                raise OSError("Le volume ne prend pas en charge les permissions Windows.")
            name = f".frame-cutter-{uuid4().hex}"
            security = c.c_void_p()
            # Protected DACL with inheritable full control for the owner and SYSTEM.
            if not _convert_security("D:P(A;OICI;FA;;;OW)(A;OICI;FA;;;SY)", 1, c.byref(security), None):
                raise c.WinError(c.get_last_error())
            try:
                handle = _open_relative(self.handle, name, _DELETE | 7, create=True,
                                        directory=True, security=security)
            finally:
                _local_free(security)
            try:
                yield Directory(handle)
            finally:
                try:
                    _delete(handle)
                finally:
                    _close(handle)

        @contextmanager
        def staging(self):
            name = f".frame-cutter-{uuid4().hex}.part"
            handle = _open_relative(self.handle, name, _DELETE | 2, create=True, share=0)
            published = False

            def publish(destination, target):
                nonlocal published
                _rename(handle, destination.handle, target)
                published = True

            with _as_file(handle, "wb") as output:
                try:
                    yield output, publish
                finally:
                    if not published:
                        try:
                            _delete(handle)
                        except OSError:
                            pass

else:
    class Directory:
        def __init__(self, handle, parent=None, name=None):
            self.handle = handle
            self.parent = parent
            self.name = name

        @classmethod
        @contextmanager
        def open(cls, path, *, expected=None, removable=False, writable=False):
            path = Path(path)
            parent = None
            if removable and path != path.parent:
                parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                handle = os.open(path if parent is None else path.name,
                                 os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if expected is not None and not os.path.samestat(expected, os.fstat(handle)):
                        raise OSError("Le dossier a changé depuis sa sélection.")
                    yield cls(handle, parent, path.name)
                finally:
                    os.close(handle)
            finally:
                if parent is not None:
                    os.close(parent)

        def names(self):
            return iter(os.listdir(self.handle))

        def available_space(self):
            info = os.fstatvfs(self.handle)
            return info.f_bavail * info.f_frsize, info.f_frsize

        def delete(self):
            if not os.path.samestat(os.fstat(self.handle), os.stat(self.name, dir_fd=self.parent,
                                                                  follow_symlinks=False)):
                raise OSError("Le dossier a changé.")
            os.rmdir(self.name, dir_fd=self.parent)

        def remove(self, name, *, expected=None, recursive=False):
            info = os.stat(name, dir_fd=self.handle, follow_symlinks=False)
            if expected is not None and (not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, expected)):
                raise OSError("Le fichier a changé depuis sa sélection.")
            if recursive and stat.S_ISDIR(info.st_mode):
                handle = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.handle)
                try:
                    directory = Directory(handle, self.handle, name)
                    for child in directory.names():
                        try:
                            directory.remove(child, recursive=True)
                        except FileNotFoundError:
                            pass
                    directory.delete()
                finally:
                    os.close(handle)
            else:
                os.unlink(name, dir_fd=self.handle)

        @contextmanager
        def marker(self, name, *, expected=None):
            descriptor = os.open(name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.handle)
            with os.fdopen(descriptor, "r+b", buffering=0) as output:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or (expected is not None and not os.path.samestat(expected, info)):
                    raise OSError("Marqueur d’import invalide.")
                yield output, lambda: self.remove(name, expected=info)

        def restore_marker(self, name, contents):
            descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.handle)
            with os.fdopen(descriptor, "wb") as output:
                output.write(contents)

        @contextmanager
        def private_child(self):
            name = f".frame-cutter-{uuid4().hex}"
            os.mkdir(name, 0o700, dir_fd=self.handle)
            handle = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.handle)
            try:
                yield Directory(handle, self.handle, name)
            finally:
                try:
                    Directory(handle, self.handle, name).delete()
                finally:
                    os.close(handle)

        @contextmanager
        def staging(self):
            name = f".frame-cutter-{uuid4().hex}.part"
            descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.handle)

            def publish(destination, target):
                current = os.stat(name, dir_fd=self.handle, follow_symlinks=False)
                if not os.path.samestat(current, os.fstat(descriptor)):
                    raise OSError("Le fichier temporaire a changé.")
                os.link(name, target, src_dir_fd=self.handle, dst_dir_fd=destination.handle, follow_symlinks=False)

            with os.fdopen(descriptor, "wb") as output:
                try:
                    yield output, publish
                finally:
                    try:
                        self.remove(name, expected=os.fstat(descriptor))
                    except OSError:
                        pass


def delete_checked_file(path: Path, expected_directory: os.stat_result, expected_file: os.stat_result) -> None:
    with Directory.open(path.parent, expected=expected_directory) as directory:
        directory.remove(path.name, expected=expected_file)
