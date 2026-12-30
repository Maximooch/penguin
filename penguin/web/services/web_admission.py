"""Host-local admission state shared by workers serving the same user profile."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING

from penguin.auth_storage import auth_directory, check_auth_file

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = ["AdmissionUnavailable", "admission_write", "private_database"]


class AdmissionUnavailable(RuntimeError):
    """Admission cannot safely proceed while its backing store is unavailable."""


def private_database(path: Path) -> Path:
    """Reject linked stores and journals before SQLite can act on them."""
    directory = path.parent
    auth_directory(directory, create=True)
    if os.name == "posix" and directory.lstat().st_mode & 0o077:
        raise PermissionError("Web admission state requires a private directory")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    check_auth_file(path.lstat())
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            check_auth_file(path.with_name(path.name + suffix).lstat())
        except FileNotFoundError:
            continue
    return path


@contextmanager
def admission_write() -> Iterator[sqlite3.Connection]:
    """Serialize small, bounded transactions. Never degrade to a worker-local cache."""
    from penguin.config import get_user_config_path

    path = get_user_config_path().parent / "private" / "web" / "admission.db"
    try:
        db = sqlite3.connect(private_database(path), timeout=2, isolation_level=None)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()
    except (sqlite3.Error, OSError) as exc:
        raise AdmissionUnavailable("Web admission temporarily unavailable") from exc
