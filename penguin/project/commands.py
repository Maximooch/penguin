"""Shared project start and Markdown run contract for local and HTTP callers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.security.scoped_paths import execution_roots
from penguin.system.execution_context import (
    ExecutionContext,
    get_current_execution_context,
    normalize_directory,
)
from penguin.utils.errors import RunModeBusyError

from .exceptions import ProjectError, ProjectNotFoundError, ValidationError
from .spec_parser import parse_project_specification_from_markdown
from .specification_source import read_specification
from .turns import project_scope

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from .manager import ProjectManager
    from .models import Project

__all__ = ["ProjectCommand", "resolve_project_identifier"]


def resolve_project_identifier(manager: ProjectManager, identifier: str) -> Project:
    """Prefer a literal ID and otherwise require a unique exact name."""
    project = manager.get_project(identifier) or manager.get_project_by_name(identifier)
    if project:
        return project
    matches = [item for item in manager.list_projects() if item.name == identifier]
    if len(matches) > 1:
        raise ValidationError(
            f"Ambiguous project name '{identifier}'. Use the project ID instead."
        )
    raise ProjectNotFoundError(
        f"Project '{identifier}' was not found by exact ID or exact name."
    )


@dataclass(frozen=True)
class ProjectCommand:
    """One invocation, using a trusted adapter for any transport-specific roots."""

    core: Any
    continuous: bool = True
    time_limit: int | None = None
    source_roots: tuple[Path, ...] | None = None
    check_directory: Callable[[str], str] | None = None
    verify_turn: Callable[[ExecutionContext], None] | None = None

    def _preflight(self) -> None:
        if type(self.continuous) is not bool or (
            self.time_limit is not None
            and (type(self.time_limit) is not int or self.time_limit < 1)
        ):
            raise ValidationError("Expected a positive whole number of minutes")
        if getattr(self.core, "_runmode_active", False):
            raise RunModeBusyError("RunMode is already running")

    def execution_scope(self, project: Project | None) -> ExecutionContext:
        """Resolve identical scoped roots on start, single task and answer."""
        from pathlib import Path

        parent = get_current_execution_context() or ExecutionContext()
        directory = parent.directory or getattr(project, "workspace_path", None)
        if directory:
            directory = (
                self.check_directory(str(directory))
                if self.check_directory
                else normalize_directory(str(directory))
            )
            roots = execution_roots()
            if not directory or (
                roots is not None
                and not any(Path(directory).is_relative_to(root) for root in roots)
            ):
                raise ValidationError(
                    "The project working directory is unavailable or unauthorized"
                )
        session_id = parent.conversation_id or parent.session_id
        return replace(
            parent,
            request_id=f"project:{uuid4().hex}",
            session_id=session_id,
            conversation_id=session_id,
            require_existing_session=bool(session_id)
            or parent.require_existing_session,
            directory=directory,
            allowed_roots=(directory,)
            if self.check_directory and directory
            else parent.allowed_roots,
            project_root=directory or parent.project_root,
            workspace_root=directory or parent.workspace_root,
        )

    async def start(self, project_identifier: str) -> dict[str, Any]:
        """Claim ready tasks from an existing project and await its real outcome."""
        self._preflight()
        manager = self.core.project_manager
        project = await asyncio.to_thread(
            resolve_project_identifier, manager, project_identifier
        )
        ready = await manager.get_ready_tasks_async(project.id)
        if not ready:
            if not await manager.list_tasks_async(project_id=project.id):
                raise ValidationError(
                    f"Project '{project.name}' has no tasks. "
                    "Initialize or import a Blueprint first."
                )
            raise ValidationError(
                f"Project '{project.name}' has no ready tasks to execute."
            )

        scope = self.execution_scope(project)
        context = {
            "project_id": project.id,
            "session_id": scope.session_id,
            "conversation_id": scope.conversation_id,
            "directory": scope.directory,
        }
        with project_scope(scope, self.verify_turn):
            result = await self.core.start_run_mode(
                name=project.name,
                description=project.description,
                context=context,
                continuous=self.continuous,
                time_limit=self.time_limit,
                mode_type="project",
            )
        return {
            "project": {
                "id": project.id,
                "name": project.name,
                "description": project.description,
                "status": project.status,
            },
            "execution": {
                "mode": "continuous" if self.continuous else "single-selection",
                "time_limit": self.time_limit,
                "ready_tasks": len(ready),
                "first_ready_task": ready[0].title,
                "result": result,
                "session_id": scope.session_id,
                "directory": scope.directory,
            },
        }

    async def run(
        self, *, spec_path: str | None, markdown_content: str | None
    ) -> dict[str, Any]:
        """Import one deterministic Markdown plan, then start that exact project."""
        self._preflight()
        content, source = await asyncio.to_thread(
            read_specification,
            spec_path=spec_path,
            markdown_content=markdown_content,
            roots=self.source_roots,
        )
        parsed = await parse_project_specification_from_markdown(
            markdown_content=content, project_manager=self.core.project_manager
        )
        if parsed.get("status") != "success":
            raise ValidationError(
                parsed.get("message", "Project spec parsing failed."),
                field="source",
                value=source,
            )
        project_id = (parsed.get("creation_result") or {}).get("project", {}).get("id")
        if not project_id:
            raise ProjectError("Markdown import did not return a project ID.")
        try:
            execution = await self.start(project_id)
        except RunModeBusyError as exc:
            raise RunModeBusyError(
                f"Imported project {project_id}. "
                "Wait for RunMode, then use project start."
            ) from exc
        return {"source": source, "parse": parsed, "execution": execution}
