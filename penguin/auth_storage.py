"""Small, dependency-free checks for launcher and web authentication files."""

from __future__ import annotations

import os
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["auth_directory", "check_auth_file", "desktop_credentials_enabled"]


def desktop_credentials_enabled() -> bool:
    """Select the explicit provider store without a plaintext error fallback."""
    backend = os.getenv("PENGUIN_AUTH_CREDENTIAL_BACKEND", "file").strip().lower()
    if backend not in {"file", "keyring"}:
        raise ValueError("PENGUIN_AUTH_CREDENTIAL_BACKEND must be file or keyring.")
    return backend == "keyring"


def _indirect(details: os.stat_result) -> bool:
    return bool(
        stat.S_ISLNK(details.st_mode)
        or getattr(details, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def auth_directory(directory: Path, *, create: bool) -> None:
    """Refuse redirected cache paths before creating any descendant.

    Existing 0755 launcher directories remain usable on POSIX. The directory
    itself must belong to this user, and the credential files are private.
    """
    if not directory.is_absolute() or ".." in directory.parts:
        raise PermissionError("Invalid authentication directory")
    for path in (*reversed(directory.parents), directory):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise
            path.mkdir(mode=0o700, exist_ok=True)
            info = path.lstat()
        if _indirect(info) or not stat.S_ISDIR(info.st_mode):
            raise PermissionError("Indirect authentication directory")
        if os.name == "posix":
            if path == directory and (
                info.st_uid != os.getuid() or info.st_mode & 0o022
            ):
                raise PermissionError("Untrusted authentication directory")
            if info.st_uid not in {0, os.getuid()} or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise PermissionError("Untrusted authentication directory tree")


def check_auth_file(info: os.stat_result) -> None:
    """Reject links, special files, and POSIX files readable by another user."""
    if (
        _indirect(info)
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
    ):
        raise PermissionError("Unsafe authentication file")
