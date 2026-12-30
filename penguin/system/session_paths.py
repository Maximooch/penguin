"""Safe, portable names for file-backed Penguin sessions."""

from __future__ import annotations

import re
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["is_indirect_path", "is_session_id", "session_path", "validate_session_id"]

# Leave room in a 255-byte filename for the backup and atomic-write suffixes.
_SESSION_ID = re.compile(r"[a-zA-Z0-9_-]{1,230}")
_RESERVED = re.compile(
    r"session_index|con|prn|aux|nul|com[1-9]|lpt[1-9]", re.IGNORECASE
)


def is_session_id(value: object) -> bool:
    """Check an untrusted ID without allowing an index or Windows device alias."""
    return (
        isinstance(value, str)
        and _SESSION_ID.fullmatch(value) is not None
        and _RESERVED.fullmatch(value) is None
    )


def validate_session_id(value: str) -> str:
    """Return an exact valid ID, raising ValueError instead of rewriting it."""
    if not is_session_id(value):
        raise ValueError("Invalid session ID")
    return value


def is_indirect_path(path: Path) -> bool:
    """Reject symlinks, Windows reparse points and hard-linked storage files."""
    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)
    )


def session_path(
    directory: Path, session_id: str, file_format: str = "json", *, backup: bool = False
) -> Path:
    """Build a session filename without following an existing symbolic link."""
    validate_session_id(session_id)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", file_format):
        raise ValueError("Invalid session file format")
    suffix = ".bak" if backup else ""
    path = directory / f"{session_id}.{file_format}{suffix}"
    if is_indirect_path(path):
        raise ValueError("Unsafe session file")
    return path
