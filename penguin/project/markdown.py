"""Deterministic import of the small Markdown project specification format."""

from __future__ import annotations

import logging
import re
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any

from penguin.system.session_paths import is_indirect_path
from penguin.tools.core.file_reads import pin_source_directory

from .exceptions import ValidationError
from .models import Task, TaskStatus

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .models import Project
    from .storage import ProjectStorage

__all__ = [
    "MAX_MARKDOWN_BYTES",
    "initial_tasks",
    "parse_markdown",
    "save_import",
    "validate_outline",
]

logger = logging.getLogger(__name__)

MAX_MARKDOWN_BYTES = 512 * 1024
_MAX_TASKS = 500
_TITLE = re.compile(r"#\s+(.+)")
_SECTION = re.compile(r"##\s+Tasks\s*:?", re.IGNORECASE)
_BULLET = re.compile(r"[-*]\s+(.+)")


def _valid_title(text: str) -> bool:
    return (
        isinstance(text, str)
        and bool(text.strip())
        and len(text) <= 1024
        and not any(ord(char) < 32 for char in text)
    )


def _validate_tasks(titles: list[str]) -> None:
    if not isinstance(titles, list) or not 1 <= len(titles) <= _MAX_TASKS:
        raise ValidationError("Expected 1 to 500 tasks under a ## Tasks heading")
    if any(not _valid_title(title) or title != title.strip() for title in titles):
        raise ValidationError("Invalid task title")
    if len(set(titles)) != len(titles):
        raise ValidationError("Task titles must be unique")


def validate_outline(title: str, titles: list[str]) -> None:
    """Enforce the same project and task bounds for previews and imports."""
    if not _valid_title(title):
        raise ValidationError("Expected a project title starting with '# '")
    _validate_tasks(titles)


def parse_markdown(content: str) -> dict[str, Any]:
    """Read one H1 and one flat task list. Never execute or silently drop a line."""
    if (
        not isinstance(content, str)
        or len(content) > MAX_MARKDOWN_BYTES
        or len(content.encode("utf-8")) > MAX_MARKDOWN_BYTES
        or "\x00" in content
    ):
        raise ValidationError("Expected a UTF-8 Markdown specification up to 512 KiB")
    title: str | None = None
    titles: list[str] = []
    in_tasks = found = False
    fence = ""
    for original in content.removeprefix("\ufeff").splitlines():
        line = original.strip()
        if not line:
            continue
        if fence:
            if line.startswith(fence):
                fence = ""
            continue
        if line.startswith(("~~~", "```")):
            if in_tasks:
                raise ValidationError("Use a flat list of tasks without code blocks")
            fence = line[: len(line) - len(line.lstrip(line[0]))]
            continue
        if header := _TITLE.fullmatch(line):
            if title is not None:
                raise ValidationError("Expected one project title")
            title = header.group(1).strip()
            continue
        if _SECTION.fullmatch(line):
            if found or not title:
                raise ValidationError(
                    "Expected one ## Tasks section after the project title"
                )
            in_tasks = found = True
            continue
        if line.startswith("#"):
            in_tasks = False
            continue
        if not in_tasks:
            continue
        task = _BULLET.fullmatch(line)
        if (
            not task
            or line != original.rstrip()
            or task.group(1).startswith(("[ ]", "[x]", "[X]"))
        ):
            raise ValidationError(
                "Use one flat list of '- task' entries, or import a Blueprint"
            )
        titles.append(task.group(1).strip())
    validate_outline(title or "", titles)
    return {
        "project": {
            "name": title,
            "description": f"A project named '{title}' parsed from Markdown.",
        },
        "tasks": [
            {
                "title": name,
                "description": name,
                "priority": index,
                "dependencies": [],
                "acceptance_criteria": [],
            }
            for index, name in enumerate(titles)
        ],
    }


def initial_tasks(
    project: Project, titles: list[str], generate_id: Callable[[str], str]
) -> list[Task]:
    """Prepare independent tasks for one atomic project and task insert."""
    _validate_tasks(titles)
    return [
        Task(
            id=generate_id(title),
            project_id=project.id,
            title=title,
            description=title,
            status=TaskStatus.ACTIVE,
            priority=priority,
            created_at=project.created_at,
            updated_at=project.created_at,
        )
        for priority, title in enumerate(titles)
    ]


def _remove_empty(directory: Path) -> None:
    """Roll back only directories this import created, preserving concurrent edits."""
    try:
        directory.rmdir()
    except FileNotFoundError:
        return
    except OSError:
        logger.warning("Could not remove empty import directory")


def save_import(storage: ProjectStorage, project: Project, tasks: list[Task]) -> None:
    """Create only new import directories and publish all rows in one transaction."""
    parent = storage.artifact_root / "projects"
    folder = parent / project.id
    context = folder / "context"
    if is_indirect_path(parent):
        raise ValidationError("Project imports require a local projects directory")
    with pin_source_directory(storage.artifact_root):
        parent.mkdir(exist_ok=True)
        with pin_source_directory(parent), ExitStack() as rollback:
            folder.mkdir(mode=0o700)
            rollback.callback(_remove_empty, folder)
            with pin_source_directory(folder):
                context.mkdir(mode=0o700)
                rollback.callback(_remove_empty, context)
                storage.create_project(project, tasks=tasks)
                rollback.pop_all()
