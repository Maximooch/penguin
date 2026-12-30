"""Shared deny rules for structured file operations and discovered descendants."""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["SENSITIVE_PATTERNS", "ProtectedPaths"]

_PRIVATE_DIRECTORIES = frozenset({".ssh", ".aws", ".gnupg"})
SENSITIVE_PATTERNS = frozenset(
    {
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "*secret*",
        "*credential*",
        "*password*",
        *_PRIVATE_DIRECTORIES,
    }
)


def _compile(patterns: Iterable[str]) -> re.Pattern[str]:
    alternatives = [fnmatch.translate(pattern.casefold()) for pattern in patterns]
    return re.compile("|".join(alternatives) if alternatives else r"(?!)")


_DEFAULT = _compile(SENSITIVE_PATTERNS)


class ProtectedPaths:
    """Match path components, operator globs and directory trees portably."""

    def __init__(self, patterns: Iterable[str]) -> None:
        relative: set[str] = set()
        absolute: set[str] = set()
        for pattern in patterns:
            if not isinstance(pattern, str) or not pattern.strip():
                raise ValueError("Expected a nonempty denied path")
            path = Path(pattern.replace("\\", "/")).expanduser()
            if path.is_absolute():
                absolute.add(path.as_posix())
                if not any(char in pattern for char in "*?["):
                    absolute.add(path.resolve().as_posix())
            else:
                text = path.as_posix()
                relative.add(text)
                if text.startswith("**/"):
                    relative.add(text[3:])
        self.absolute = _compile(absolute) if absolute else None
        self.relative = _compile(relative)
        self.everything = "." in relative or "*" in relative or "**" in relative

    def denies(self, path: Path, roots: tuple[Path, ...]) -> bool:
        """Check a lexical or canonical absolute path, including its ancestors.

        Root-relative patterns keep the same meaning when a request switches
        directories. A matching parent directory protects all descendants.
        """
        if self.everything:
            return True
        for part in path.parts[1:]:
            if part.casefold() in _PRIVATE_DIRECTORIES:
                return True
            if os.name == "nt" and (
                ":" in part or (part != ".." and part.rstrip(". ") != part)
            ):
                return True
        if self.absolute is not None and any(
            self.absolute.fullmatch(parent.as_posix().casefold())
            for parent in (path, *path.parents)
        ):
            return True
        relative = {
            path.relative_to(root) for root in roots if path.is_relative_to(root)
        }
        if not relative:
            relative.add(path)
        for candidate in relative:
            if self._relative_denied(candidate):
                return True
        return False

    def _relative_denied(self, path: Path) -> bool:
        for part in (path, *path.parents):
            if not part.name:
                continue
            name = part.name.casefold()
            if self.relative.fullmatch(name) or self.relative.fullmatch(
                part.as_posix().casefold()
            ):
                return True
            # A checked-in template is conventionally public. An explicit
            # operator rule above still wins, including a supplied .env.*.
            if name != ".env.example" and _DEFAULT.fullmatch(name):
                return True
        return False
