"""Consistent request scopes for project task execution and explicit answers."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import TYPE_CHECKING

from penguin.system.execution_context import (
    ExecutionContext,
    get_current_execution_context,
    normalize_directory,
)

if TYPE_CHECKING:
    from penguin.project.models import Project

__all__ = ["TaskScopeError", "task_scope"]


class TaskScopeError(ValueError):
    """An external request conflicts with the current execution scope."""


def task_scope(
    project: Project | None,
    *,
    request_id: str,
    session_id: str | None = None,
    directory: str | None = None,
) -> ExecutionContext:
    """Keep caller permissions, agent restrictions and roots when entering RunMode."""
    inherited = get_current_execution_context() or ExecutionContext()
    current_session = inherited.session_id or inherited.conversation_id
    if current_session and session_id and current_session != session_id:
        raise TaskScopeError("Task session conflicts with the active caller")
    session_id = current_session or session_id
    provided = normalize_directory(directory)
    if directory and not provided:
        raise TaskScopeError("Task directory does not exist")
    base = inherited.directory or inherited.project_root or inherited.workspace_root
    if base and provided and os.path.normcase(base) != os.path.normcase(provided):
        raise TaskScopeError("Task directory conflicts with the active caller")
    resolved = (
        base
        or provided
        or normalize_directory(getattr(project, "workspace_path", None))
    )
    return replace(
        inherited,
        session_id=session_id,
        conversation_id=inherited.conversation_id or session_id,
        directory=resolved,
        project_root=inherited.project_root or resolved,
        workspace_root=inherited.workspace_root or resolved,
        request_id=request_id,
    )
