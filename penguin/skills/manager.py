"""Skill manager for discovery, catalog state, activation, and session dedupe."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.skills.discovery import discover_skills
from penguin.skills.models import Skill, SkillCatalogEntry, SkillDiagnostic
from penguin.skills.parser import SkillParseError, parse_skill_file
from penguin.skills.renderer import render_activation, render_catalog

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["SkillManager"]


class SkillManager:
    """Coordinates skill discovery and activation for a Penguin runtime."""

    def __init__(self, config: Any, *, project_root: str | Path | None = None):
        self.config = config
        self.project_root = (
            Path(project_root).resolve() if project_root is not None else None
        )
        self._skills: dict[str, Skill] = {}
        self._diagnostics: list[SkillDiagnostic] = []
        self._activated_by_session: dict[str, set[str]] = {}
        self.refresh()

    def refresh(self) -> None:
        """Refresh discovered skills from disk."""
        skills, diagnostics = discover_skills(
            self.config, project_root=self.project_root
        )
        retained = {
            skill.name for skill in skills if self._skills.get(skill.name) == skill
        }
        for activated in self._activated_by_session.copy().values():
            activated.intersection_update(retained)
        self._skills = {skill.name: skill for skill in skills}
        self._diagnostics = diagnostics

    @property
    def diagnostics(self) -> list[SkillDiagnostic]:
        return list(self._diagnostics)

    def catalog(self) -> list[SkillCatalogEntry]:
        """Return compact catalog entries sorted by name."""
        return [
            SkillCatalogEntry(
                name=skill.name,
                description=skill.description,
                source=skill.source,
                path=str(skill.path),
            )
            for skill in sorted(self._skills.values(), key=lambda item: item.name)
            if self._visible(skill)
        ]

    def _forget(self, skill: Skill) -> None:
        if self._skills.get(skill.name) is skill:
            self._skills.pop(skill.name)
            for activated in self._activated_by_session.copy().values():
                activated.discard(skill.name)

    def _visible(self, skill: Skill) -> bool:
        """Drop removed manifests even in a long-running backend."""
        try:
            info = skill.skill_file.lstat()
        except OSError:
            pass
        else:
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                return True
        self._forget(skill)
        return False

    def render_catalog_context(self) -> str:
        """Render compact catalog for startup/session CONTEXT loading."""
        return render_catalog(self.catalog())

    def get(self, name: str) -> Skill | None:
        """Revalidate a selected manifest before returning cached instructions."""
        skill = self._skills.get(name)
        if skill is None or not self._visible(skill):
            return None
        try:
            current = parse_skill_file(skill.skill_file, source=skill.source)
        except SkillParseError:
            current = None
        if current != skill:
            self._forget(skill)
            return None
        return skill

    def list_payload(self) -> dict[str, Any]:
        return {
            "skills": [entry.__dict__ for entry in self.catalog()],
            "diagnostics": [diagnostic.__dict__ for diagnostic in self.diagnostics],
        }

    def active_names(self, session_id: str = "default") -> list[str]:
        """Return activated skill names for a session."""
        names = self._activated_by_session.get(session_id, set()).copy()
        return sorted(name for name in names if self.get(name) is not None)

    def is_active(self, name: str, session_id: str = "default") -> bool:
        """Check whether a skill is already active for a session."""
        return (
            name in self._activated_by_session.get(session_id, set())
            and self.get(name) is not None
        )

    def activate(
        self,
        name: str,
        *,
        session_id: str = "default",
        max_resources: int = 200,
        load_context: Callable[[str], str | None] | None = None,
    ) -> dict[str, Any]:
        """Activate a skill for a session and return rendered content."""
        skill = self.get(name)
        if skill is None:
            return {
                "status": "not_found",
                "error": f"Skill not found: {name}",
                "available_skills": [entry.name for entry in self.catalog()],
            }

        content = render_activation(skill, max_resources=max_resources)
        change = load_context(content) if load_context else None
        activated = self._activated_by_session.setdefault(session_id, set())
        duplicate = name in activated and change in {None, "unchanged"}
        activated.add(name)

        return {
            "status": "already_active" if duplicate else "activated",
            "duplicate": duplicate,
            "skill": SkillCatalogEntry(
                name=skill.name,
                description=skill.description,
                source=skill.source,
                path=str(skill.path),
            ).__dict__,
            "content": content,
            **({"context_status": change} if change is not None else {}),
        }

    def deactivate(
        self,
        name: str,
        *,
        session_id: str = "default",
        remove_context: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        """Deactivate a skill for a session."""
        skill = self.get(name)
        if skill is None:
            return {
                "status": "not_found",
                "error": f"Skill not found: {name}",
                "available_skills": [entry.name for entry in self.catalog()],
            }

        removed = remove_context and remove_context() == "removed"
        activated = self._activated_by_session.setdefault(session_id, set())
        was_active = name in activated or bool(removed)
        activated.discard(name)

        return {
            "status": "deactivated" if was_active else "not_active",
            "was_active": was_active,
            "skill": SkillCatalogEntry(
                name=skill.name,
                description=skill.description,
                source=skill.source,
                path=str(skill.path),
            ).__dict__,
        }
