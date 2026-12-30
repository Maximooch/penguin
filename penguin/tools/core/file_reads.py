"""Descriptor-based reads for archives and source inspection."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = ["open_no_follow", "read_source_text"]

_MAX_SOURCE_BYTES = 2 * 1024 * 1024


@contextmanager
def open_no_follow(path: Path) -> Iterator[int]:
    """Open each path component without following symlinks or junctions."""
    if not path.is_absolute() or ".." in path.parts:
        raise OSError("Expected an absolute path without traversal")
    if os.name == "nt":
        from penguin.tools.core.windows_archive import open_archive_file

        with open_archive_file(path) as descriptor:
            yield descriptor
        return

    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory_flag is None:
        raise OSError("No descriptor-based containment support")
    with ExitStack() as stack:
        flags = os.O_RDONLY | directory_flag | nofollow
        directory = os.open(path.anchor, flags)
        stack.callback(os.close, directory)
        for component in path.parts[1:-1]:
            directory = os.open(component, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        # A replaced FIFO must not block before fstat can reject it.
        descriptor = os.open(
            path.name, os.O_RDONLY | nofollow | os.O_NONBLOCK, dir_fd=directory
        )
        stack.callback(os.close, descriptor)
        yield descriptor


def read_source_text(path: Path) -> str:
    """Read a bounded regular file with a single link, rejecting replacements."""
    with open_no_follow(path) as descriptor:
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
