"""Static installed skills from approved Python distribution metadata."""

from __future__ import annotations

import re
import sysconfig
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.skills.models import SkillDiagnostic
from penguin.skills.paths import ordinary_directory

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["package_manifests"]

_GROUP = "penguin.skills"
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)


def _installed_roots() -> list[str]:
    paths = sysconfig.get_paths()
    return list(dict.fromkeys(paths[key] for key in ("purelib", "platlib")))


def package_manifests(
    packages: tuple[str, ...], diagnostics: list[SkillDiagnostic]
) -> Iterator[tuple[Path, str]]:
    """Resolve static `package.folder` entries without importing their modules."""
    if not packages:
        return
    roots = _installed_roots()
    for name in packages:
        try:
            found = list(metadata.distributions(name=name, path=roots))
            if len(found) != 1:
                raise ValueError("Expected a single installed distribution")
            dist = found[0]
            root = Path(dist.locate_file(""))
            if str(root) not in roots or not ordinary_directory(root):
                raise ValueError("Unsupported package location")
            files = {record.as_posix() for record in dist.files or ()}
            entries = [entry for entry in dist.entry_points if entry.group == _GROUP]
            if not entries:
                raise ValueError("No skill declarations")
            for entry in sorted(entries, key=lambda item: item.name):
                if not _MODULE.fullmatch(entry.value):
                    raise ValueError("Expected a static package path")
                relative = Path(*entry.value.split(".")) / "SKILL.md"
                if relative.as_posix() not in files:
                    raise ValueError("Missing package data")
                yield root / relative, entry.name
        except (OSError, ValueError, TypeError, UnicodeError):
            diagnostics.append(
                SkillDiagnostic(
                    path=name,
                    severity="warning",
                    source="package",
                    code="invalid_skill_package",
                    message="Expected a static SKILL.md and penguin.skills entry",
                )
            )
