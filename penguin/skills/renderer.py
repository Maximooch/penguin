"""Rendering helpers for skills catalog and activation payloads."""

from __future__ import annotations

import logging
import stat
from collections import deque
from html import escape
from typing import TYPE_CHECKING

from penguin.skills.paths import IGNORED_DIRECTORIES, directory_names

if TYPE_CHECKING:
    from collections.abc import Iterable

    from penguin.skills.models import Skill, SkillCatalogEntry

__all__ = ["list_skill_resources", "render_activation", "render_catalog"]

logger = logging.getLogger(__name__)
_MAX_RESOURCE_ENTRIES = 10000


def render_catalog(entries: Iterable[SkillCatalogEntry]) -> str:
    """Render compact skill catalog for CONTEXT injection."""
    entries = list(entries)
    if not entries:
        return ""

    lines = [
        "# Available Agent Skills",
        "",
        "Skills are optional task-specific instructions. Use `activate_skill` "
        "to load full skill instructions when relevant.",
        "",
    ]
    for entry in entries:
        lines.append(f"- `{entry.name}` ({entry.source}): {entry.description}")
    return "\n".join(lines)


def list_skill_resources(skill: Skill, *, max_resources: int = 200) -> list[str]:
    """List regular files whose names and resolved targets stay inside the skill."""
    if max_resources <= 0:
        return []
    from penguin.security.protected_paths import ProtectedPaths

    protected = ProtectedPaths(())
    resources: list[str] = []
    root = skill.path
    pending = deque([root])
    remaining = _MAX_RESOURCE_ENTRIES
    while pending and len(resources) < max_resources:
        directory = pending.popleft()
        try:
            names = directory_names(directory, remaining)
            remaining -= len(names)
        except (OSError, OverflowError):
            logger.debug("Skipping inaccessible skill directory", exc_info=True)
            continue
        for name in names:
            if name == "SKILL.md" or name in IGNORED_DIRECTORIES:
                continue
            path = directory / name
            try:
                if protected.denies(path, (root,)):
                    continue
                target = path.resolve(strict=True)
                if not target.is_relative_to(root) or protected.denies(target, (root,)):
                    continue
                relative = target.relative_to(root)
                if target.name == "SKILL.md" or IGNORED_DIRECTORIES.intersection(
                    relative.parts
                ):
                    continue
                info = target.stat()
                if stat.S_ISDIR(info.st_mode):
                    if path == target and len(relative.parts) <= 16:
                        pending.append(path)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
            except (OSError, RuntimeError):
                logger.debug("Skipping inaccessible skill resource", exc_info=True)
                continue
            resources.append(path.relative_to(root).as_posix())
            if len(resources) >= max_resources:
                break
    return sorted(resources)


def render_activation(skill: Skill, *, max_resources: int = 200) -> str:
    """Render an activated skill in structured XML-like wrappers."""
    resources = list_skill_resources(skill, max_resources=max_resources)
    lines = [
        f'<skill_content name="{skill.name}" source="{skill.source}" '
        f'path="{escape(str(skill.path))}">',
        skill.body,
        "</skill_content>",
    ]
    if resources:
        lines.extend(
            [
                f'<skill_resources name="{skill.name}">',
                *[f"- {escape(resource)}" for resource in resources],
                "</skill_resources>",
            ]
        )
    return "\n".join(lines).strip()
