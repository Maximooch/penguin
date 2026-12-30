"""Read-only Windows handles for the conversation archive.

Windows lacks openat/O_NOFOLLOW. Keep every directory handle open without
FILE_SHARE_DELETE until the file is closed, and inspect each opened object
itself before following the next path component.
"""

from __future__ import annotations

import ctypes
import os
import stat
from contextlib import AbstractContextManager, ExitStack, contextmanager
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = ["open_archive_file", "pin_directory"]

_FILE_READ_ATTRIBUTES = 0x80
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 1
_FILE_SHARE_WRITE = 2
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _FileInfo(ctypes.Structure):
    """BY_HANDLE_FILE_INFORMATION fields reported by the kernel."""

    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("creation", wintypes.FILETIME),
        ("access", wintypes.FILETIME),
        ("written", wintypes.FILETIME),
        ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD),
        ("link_count", wintypes.DWORD),
        ("index_high", wintypes.DWORD),
        ("index_low", wintypes.DWORD),
    ]


@lru_cache(maxsize=1)
def _kernel() -> Any:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_FileInfo),
    ]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    return kernel


def _open_component(path: Path, *, directory: bool) -> int:
    """Return a checked handle or fail closed, including for junctions."""
    kernel = _kernel()
    handle = kernel.CreateFileW(
        str(path),
        _FILE_READ_ATTRIBUTES if directory else _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE if directory else _FILE_SHARE_READ,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle == _INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _FileInfo()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise ctypes.WinError(error)
    if (
        info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or bool(info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY) != directory
        or (not directory and info.link_count != 1)
    ):
        kernel.CloseHandle(handle)
        raise OSError("Unsafe archive component")
    return handle


@contextmanager
def pin_directory(
    directory: Path,
) -> Iterator[Callable[[Path], AbstractContextManager[int]]]:
    """Hold checked directory handles while opening any of their direct files."""
    if (
        not directory.is_absolute()
        or len(directory.drive) != 2
        or ".." in directory.parts
    ):
        raise OSError("Expected a local absolute directory")
    with ExitStack() as stack:
        current = Path(directory.anchor)
        for part in directory.parts[1:]:
            current /= part
            handle = _open_component(current, directory=True)
            stack.callback(_kernel().CloseHandle, handle)
        active = True

        @contextmanager
        def open_child(path: Path) -> Iterator[int]:
            if not active or path.parent != directory or path.name in {"", ".", ".."}:
                raise OSError("Expected a direct file of the active directory")
            if ":" in path.name:
                raise OSError("File streams are not supported")
            with _open_file(path) as descriptor:
                yield descriptor

        try:
            yield open_child
        finally:
            active = False


@contextmanager
def _open_file(path: Path) -> Iterator[int]:
    import msvcrt

    with ExitStack() as stack:
        handle = _open_component(path, directory=False)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            _kernel().CloseHandle(handle)
            raise
        # The CRT now owns the HANDLE. Exactly one close is required.
        stack.callback(os.close, descriptor)
        yield descriptor


@contextmanager
def open_archive_file(path: Path) -> Iterator[int]:
    """Yield a binary descriptor while all local ancestors remain pinned."""
    with pin_directory(path.parent) as open_child, open_child(path) as descriptor:
        yield descriptor
