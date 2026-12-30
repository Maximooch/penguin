"""Descriptor-based reads for archives and source inspection."""

from __future__ import annotations

import os
import stat
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    FileOpener = Callable[[Path], AbstractContextManager[int]]


__all__ = [
    "find_visible_paths",
    "open_no_follow",
    "pin_posix_directory",
    "pin_source_directory",
    "read_source_text",
]

_MAX_SOURCE_BYTES = 2 * 1024 * 1024


def find_visible_paths(
    root: Path, pattern: str, allowed: Callable[[Path], bool]
) -> Iterator[Path]:
    """Prune denied subtrees before evaluating an untrusted file glob."""
    if not pattern or Path(pattern).anchor or ".." in Path(pattern).parts:
        raise ValueError("Expected a relative file pattern without traversal")
    for directory, folders, names in os.walk(root):
        base = Path(directory)
        folders[:] = [name for name in folders if allowed(base / name)]
        for name in (*folders, *names):
            item = base / name
            if item.relative_to(root).match(pattern) and allowed(item):
                yield item


@contextmanager
def pin_posix_directory(path: Path) -> Iterator[int]:
    """Hold a directory descriptor while rejecting indirect path components."""
    if not path.is_absolute() or ".." in path.parts:
        raise OSError("Expected an absolute path without traversal")
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory_flag is None:
        raise OSError("No descriptor-based containment support")
    with ExitStack() as stack:
        flags = os.O_RDONLY | directory_flag | nofollow
        directory = os.open(path.anchor, flags)
        stack.callback(os.close, directory)
        for component in path.parts[1:]:
            directory = os.open(component, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        yield directory


@contextmanager
def pin_source_directory(path: Path) -> Iterator[FileOpener]:
    """Reuse checked parent handles for sibling files during one directory scan."""
    if os.name == "nt":
        if not path.is_absolute() or ".." in path.parts:
            raise OSError("Expected an absolute path without traversal")
        from penguin.tools.core.windows_archive import pin_directory

        with pin_directory(path) as opener:
            yield opener
        return

    with pin_posix_directory(path) as directory:
        active = True

        @contextmanager
        def open_child(child: Path) -> Iterator[int]:
            if not active or child.parent != path or child.name in {"", ".", ".."}:
                raise OSError("Expected a direct file of the active directory")
            # A replaced FIFO must not block before fstat can reject it.
            descriptor = os.open(
                child.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            try:
                yield descriptor
            finally:
                os.close(descriptor)

        try:
            yield open_child
        finally:
            active = False


@contextmanager
def open_no_follow(path: Path) -> Iterator[int]:
    """Open each path component without following symlinks or junctions."""
    if os.name == "nt":
        from penguin.tools.core.windows_archive import open_archive_file

        with open_archive_file(path) as descriptor:
            yield descriptor
        return
    with (
        pin_source_directory(path.parent) as open_child,
        open_child(path) as descriptor,
    ):
        yield descriptor


def read_source_text(path: Path, *, opener: FileOpener | None = None) -> str:
    """Read a bounded regular file with a single link, rejecting replacements."""
    with (opener or open_no_follow)(path) as descriptor:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Expected an ordinary source file")
        if info.st_size > _MAX_SOURCE_BYTES:
            raise OSError("Source file exceeds the size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_SOURCE_BYTES + 1)
    if len(raw) > _MAX_SOURCE_BYTES:
        raise OSError("Source file exceeds the size limit")
    if b"\x00" in raw:
        raise OSError("Binary file")
    return raw.decode("utf-8-sig")
