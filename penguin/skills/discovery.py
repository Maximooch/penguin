"""Bounded discovery across operator-selected and trusted project paths."""

from __future__ import annotations

import os
import stat
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.config_skills import SkillsConfig
from penguin.skills.models import Skill, SkillDiagnostic
from penguin.skills.packages import package_manifests
from penguin.skills.parser import SkillParseError, parse_skill_file
from penguin.skills.paths import (
    IGNORED_DIRECTORIES,
    STAGING_NAME,
    directory_names,
    ordinary_directory,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["configured_scan_roots", "discover_skills", "get_skills_config"]


def get_skills_config(config: Any) -> dict[str, Any]:
    """Keep the existing mapping API while validating every discovery source."""
    return SkillsConfig.from_config(config).model_dump(mode="json")


def configured_scan_roots(
    config: Any,
    *,
    project_root: str | Path | None = None,
) -> list[tuple[Path, str]]:
    """Anchor relative user paths at home, never at the current checkout."""
    settings = SkillsConfig.from_config(config)
    if not settings.enabled:
        return []
    paths = settings.scan_paths
    roots = [(Path.home() / Path(item).expanduser(), "user") for item in paths.user]
    if settings.include_bundled:
        package = Path(__file__).resolve().parents[1]
        roots.extend(
            (package / Path(item).expanduser(), "bundled") for item in paths.bundled
        )
    if settings.trust_project_skills:
        project = (
            Path(project_root or os.environ.get("PENGUIN_PROJECT_ROOT") or os.getcwd())
            .expanduser()
            .resolve()
        )
        for item in paths.project:
            candidate = project / item
            if candidate.is_relative_to(project):
                roots.append((candidate, "project"))
    return roots


def _scan(
    root: Path, source: str, settings: SkillsConfig, diagnostics: list[SkillDiagnostic]
) -> Iterator[Path]:
    """Walk top-down and prune before descending into hostile or deep trees."""
    if any(part.casefold() == STAGING_NAME for part in root.parts):
        return
    remaining = min(100000, max(256, settings.max_skill_dirs * 32))
    queue = deque([(root, 0)])
    while queue:
        folder, depth = queue.popleft()
        try:
            names = directory_names(folder, remaining)
            remaining -= len(names)
        except FileNotFoundError:
            continue
        except OverflowError:
            diagnostics.append(
                SkillDiagnostic(
                    str(root),
                    "warning",
                    "scan_limit",
                    "Skill scan entry limit reached",
                    source,
                )
            )
            return
        except OSError:
            diagnostics.append(
                SkillDiagnostic(
                    str(folder),
                    "warning",
                    "scan_root_not_directory",
                    "Skill directory must be local, accessible and unlinked",
                    source,
                )
            )
            continue
        if "SKILL.md" in names:
            yield folder / "SKILL.md"
        for name in names:
            if name.casefold() in IGNORED_DIRECTORIES or name == "SKILL.md":
                continue
            path = folder / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                continue
            if not stat.S_ISDIR(info.st_mode):
                continue
            if depth >= settings.max_scan_depth:
                diagnostics.append(
                    SkillDiagnostic(
                        str(path),
                        "warning",
                        "max_depth_exceeded",
                        f"Stopped at max_scan_depth={settings.max_scan_depth}",
                        source,
                    )
                )
                continue
            queue.append((path, depth + 1))


def _candidates(
    settings: SkillsConfig,
    project: str | Path | None,
    diagnostics: list[SkillDiagnostic],
) -> Iterator[tuple[Path, str, str | None]]:
    roots = configured_scan_roots(settings, project_root=project)
    for root, source in roots:
        if source != "project":
            for path in _scan(root, source, settings, diagnostics):
                yield path, source, None
    for path, name in package_manifests(settings.packages, diagnostics):
        yield path, "package", name
    for root, source in roots:
        if source == "project":
            for path in _scan(root, source, settings, diagnostics):
                yield path, source, None


def discover_skills(
    config: Any,
    *,
    project_root: str | Path | None = None,
) -> tuple[list[Skill], list[SkillDiagnostic]]:
    """Load valid manifests deterministically and keep the first matching name."""
    settings = SkillsConfig.from_config(config)
    diagnostics: list[SkillDiagnostic] = []
    if not settings.enabled:
        return [], diagnostics
    seen: dict[str, Skill] = {}
    candidates = _candidates(settings, project_root, diagnostics)
    for index, (path, source, expected) in enumerate(candidates):
        if index >= settings.max_skill_dirs:
            diagnostics.append(
                SkillDiagnostic(
                    str(path),
                    "warning",
                    "max_skill_dirs_reached",
                    f"Stopped after {settings.max_skill_dirs} candidate skills",
                    source,
                )
            )
            break
        try:
            if not ordinary_directory(path.parent) or path.resolve(strict=True) != path:
                raise OSError("Indirect manifest")
            if path.lstat().st_nlink != 1:
                raise OSError("Linked manifest")
            skill = parse_skill_file(path, source=source)
            if expected is not None and expected != skill.name:
                raise SkillParseError(
                    "Manifest name differs from the package entry point"
                )
        except (OSError, RuntimeError):
            diagnostics.append(
                SkillDiagnostic(
                    str(path),
                    "warning",
                    "invalid_skill_path",
                    "Skill manifest must be unlinked and within its own directory",
                    source,
                )
            )
            continue
        except SkillParseError as exc:
            diagnostics.append(
                SkillDiagnostic(
                    str(path),
                    "error",
                    "invalid_skill",
                    str(exc),
                    source,
                )
            )
            continue
        previous = seen.get(skill.name)
        if previous is not None:
            diagnostics.append(
                SkillDiagnostic(
                    str(skill.skill_file),
                    "warning",
                    "duplicate_skill_name",
                    f"Duplicate skill name `{skill.name}` ignored. "
                    f"First match kept at {previous.skill_file}",
                    source,
                    skill.name,
                )
            )
            continue
        seen[skill.name] = skill
    return sorted(seen.values(), key=lambda item: item.name), diagnostics
