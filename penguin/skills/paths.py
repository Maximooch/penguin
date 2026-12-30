"""Inspect static skill directories without following redirected resources."""

from __future__ import annotations

import os
import stat
from itertools import islice
from typing import TYPE_CHECKING

from penguin.tools.core.file_reads import read_source_text

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "IGNORED_DIRECTORIES",
    "STAGING_NAME",
    "directory_names",
    "ordinary_directory",
    "read_skill_text",
]

STAGING_NAME = ".skill-staging"
IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        STAGING_NAME,
    }
)
_MAX_MANIFEST = 256 * 1024


def ordinary_directory(path: Path) -> bool:
    """Reject links and junctions at every level before scanning names."""
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\\\"):
        return False
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return False
    return True


def directory_names(path: Path, remaining: int) -> list[str]:
    """Bound one directory read before sorting rather than materializing a tree."""
    if not ordinary_directory(path):
        raise OSError("Skill path is not an ordinary directory")
    with os.scandir(path) as entries:
        names = [entry.name for entry in islice(entries, remaining + 1)]
    if len(names) > remaining:
        raise OverflowError("Skill scan entry limit reached")
    return sorted(names)


def read_skill_text(path: Path) -> str:
    """Read a bounded, unlinked text manifest on Windows and POSIX."""
    if path.name != "SKILL.md" or ".." in path.parts:
        raise ValueError("Skill file must be named SKILL.md")
    if path.lstat().st_size > _MAX_MANIFEST:
        raise ValueError("Skill manifest exceeds the 256 KiB limit")
    text = read_source_text(path)
    if len(text.encode("utf-8")) > _MAX_MANIFEST:
        raise ValueError("Skill manifest exceeds the 256 KiB limit")
    return text.replace("\r\n", "\n")
