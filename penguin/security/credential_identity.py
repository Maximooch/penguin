"""Stable local credential ownership without persisting a login credential."""

from __future__ import annotations

import os
import secrets
import stat
from typing import TYPE_CHECKING

from penguin.system.atomic_storage import interprocess_lock, store_lock
from penguin.system.session_paths import is_indirect_path

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["local_identity_key"]


def _private(path: Path, *, directory: bool) -> None:
    details = path.lstat()
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if is_indirect_path(path) or not expected_type(details.st_mode):
        raise PermissionError("Unsafe local identity storage")
    if os.name == "posix" and (
        details.st_uid != os.getuid() or details.st_mode & 0o077
    ):
        raise PermissionError("Local identity storage is not private")


def _read(path: Path) -> bytes:
    _private(path, directory=False)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
            raise PermissionError("Local identity changed during open")
        key = stream.read(33)
    if len(key) != 32:
        raise ValueError("Local identity storage requires recovery")
    return key


def local_identity_key() -> bytes:
    """Load or create a profile key solely for identifying verified credentials.

    Protect first use across processes. Never rotate or replace unreadable,
    non-private, malformed or redirected key material automatically. The key
    does not sign browser sessions and cannot be used to log in.
    """
    from penguin.config import get_user_config_path

    parent = get_user_config_path().parent
    if not parent.is_absolute() or is_indirect_path(parent):
        raise PermissionError("Invalid configuration directory for local identity")
    directory = parent / "private"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private(directory, directory=True)
    path = directory / "credential-owner.key"
    try:
        return _read(path)
    except (FileNotFoundError, ValueError):
        # A simultaneous creator may still be flushing its first write.
        pass
    with store_lock(directory), interprocess_lock(directory / "identity.lock"):
        _private(directory, directory=True)
        if is_indirect_path(path):
            raise PermissionError("Unsafe local identity storage")
        if not path.exists():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(path, flags, 0o600), "wb") as output:
                output.write(secrets.token_bytes(32))
                output.flush()
                os.fsync(output.fileno())
        return _read(path)
