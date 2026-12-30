"""Bounded UTF-8 files with cooperative, cross-process read-modify-write."""

from __future__ import annotations

import os
import secrets
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.system.atomic_storage import interprocess_lock, replace_file, store_lock
from penguin.tools.core.file_reads import (
    open_no_follow,
    pin_posix_directory,
    pin_source_directory,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

__all__ = ["LocalTextFile"]


def _regular(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("Expected a regular private file with a single link")


def _read(fd: int, limit: int) -> str:
    before = os.fstat(fd)
    _regular(before)
    if before.st_size > limit:
        raise ValueError("Local data exceeds the size limit")
    with os.fdopen(fd, "rb", closefd=False) as source:
        data = source.read(limit + 1)
    after = os.fstat(fd)
    _regular(after)
    if (
        len(data) != before.st_size
        or len(data) != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise OSError("Local data changed during read")
    return data.decode("utf-8-sig")


@contextmanager
def _directory(path: Path) -> Iterator[int | None]:
    """Create only the selected leaf, with its parent already open."""
    if os.name == "nt":
        with pin_source_directory(path.parent):
            path.mkdir(exist_ok=True)
            with pin_source_directory(path):
                yield None
        return
    with pin_posix_directory(path.parent) as base:
        try:
            os.mkdir(path.name, mode=0o700, dir_fd=base)
        except FileExistsError:
            pass
        fd = os.open(
            path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=base
        )
        try:
            yield fd
        finally:
            os.close(fd)


@contextmanager
def _exclusive(directory: Path, fd: int | None) -> Iterator[None]:
    """Serialize writers even if this directory is renamed while an edit waits."""
    name = ".penguin-data.lock"
    if fd is None:
        lock = directory / name
        try:
            _regular(lock.lstat())
        except FileNotFoundError:
            pass
        with interprocess_lock(lock):
            yield
        return
    import fcntl

    flags = os.O_CREAT | os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW
    lock = os.open(name, flags, mode=0o600, dir_fd=fd)
    try:
        _regular(os.fstat(lock))
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


@dataclass(frozen=True, slots=True)
class LocalTextFile:
    """A single local file. A read never creates its directory or a lock."""

    path: Path
    limit: int

    def __post_init__(self) -> None:
        if (
            not self.path.is_absolute()
            or ".." in self.path.parts
            or not self.path.name
            or ":" in self.path.name
            or self.limit <= 0
        ):
            raise ValueError("Invalid local data target")

    def read(self) -> str | None:
        """Read a regular file, rejecting symbolic links and indirect ancestors."""
        try:
            with open_no_follow(self.path) as fd:
                return _read(fd, self.limit)
        except FileNotFoundError:
            return None

    def modify(self, change: Callable[[str | None], str | None]) -> bool:
        """Lock, reload and publish a complete replacement, or leave the file intact."""
        directory = self.path.parent
        with (
            store_lock(directory),
            _directory(directory) as fd,
            _exclusive(directory, fd),
        ):

            def current() -> str | None:
                if fd is None:
                    return self.read()
                if not os.path.samestat(os.fstat(fd), directory.lstat()):
                    raise OSError("Local data directory changed during edit")
                try:
                    source = os.open(
                        self.path.name,
                        os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                        dir_fd=fd,
                    )
                except FileNotFoundError:
                    return None
                try:
                    return _read(source, self.limit)
                finally:
                    os.close(source)

            original = current()
            updated = change(original)
            if updated is None or updated == original:
                return False
            encoded = updated.encode("utf-8")
            if len(encoded) > self.limit:
                raise ValueError("Local data exceeds the size limit")

            def validate() -> None:
                if current() != original:
                    raise OSError("Local data changed during edit")

            if fd is None:
                _publish_windows(self.path, encoded, validate)
            else:
                _publish_posix(fd, self.path.name, encoded, validate)
        return True


def _publish_posix(
    directory: int, name: str, data: bytes, validate: Callable[[], None]
) -> None:
    temporary = f".penguin-{secrets.token_hex(16)}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory,
    )
    published = False
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            validate()
            info = os.stat(temporary, dir_fd=directory, follow_symlinks=False)
            _regular(info)
            if not os.path.samestat(os.fstat(output.fileno()), info):
                raise OSError("Local staging file replaced during edit")
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            published = True
    finally:
        if not published:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def _publish_windows(path: Path, data: bytes, validate: Callable[[], None]) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".penguin-", suffix=".tmp", delete=False
        ) as output:
            temporary = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            before = os.fstat(output.fileno())

        def recheck() -> None:
            validate()
            info = temporary.lstat()
            _regular(info)
            if not os.path.samestat(before, info):
                raise OSError("Local staging file replaced during edit")

        replace_file(temporary, path, before_replace=recheck)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
