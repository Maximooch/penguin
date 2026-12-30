"""Rendering helpers for skills catalog and activation payloads."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from penguin.skills.models import Skill, SkillCatalogEntry

__all__ = ["list_skill_resources", "render_activation", "render_catalog"]

logger = logging.getLogger(__name__)
_RESOURCE_IGNORE_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv"}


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
    resources: list[str] = []
    root = skill.path.resolve()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if rel.name == "SKILL.md" or _RESOURCE_IGNORE_DIRS.intersection(rel.parts):
            continue
        try:
            target = path.resolve(strict=True)
            if not target.is_relative_to(root) or not target.is_file():
                continue
        except (OSError, RuntimeError):
            logger.debug("Skipping inaccessible skill resource %s", rel, exc_info=True)
            continue
        resolved = target.relative_to(root)
        if resolved.name == "SKILL.md" or _RESOURCE_IGNORE_DIRS.intersection(
            resolved.parts
        ):
            continue
        resources.append(rel.as_posix())
        if len(resources) >= max_resources:
            break
    return resources


def render_activation(skill: Skill, *, max_resources: int = 200) -> str:
    """Render an activated skill in structured XML-like wrappers."""
    resources = list_skill_resources(skill, max_resources=max_resources)
    lines = [
        f'<skill_content name="{skill.name}" source="{skill.source}" '
        f'path="{skill.path}">',
        skill.body,
        "</skill_content>",
    ]
    if resources:
        lines.extend(
            [
                f'<skill_resources name="{skill.name}">',
                *[f"- {resource}" for resource in resources],
                "</skill_resources>",
            ]
        )
    return "\n".join(lines).strip()
