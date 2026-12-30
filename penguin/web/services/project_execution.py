"""Bind HTTP and Python project launches to existing transcripts and roots."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.project.commands import ProjectCommand
from penguin.project.exceptions import ProjectNotFoundError, ValidationError
from penguin.project.turns import project_scope
from penguin.security.scoped_paths import execution_roots
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.utils.errors import RunModeBusyError

from .session_admission import SessionAdmissionError, read_existing_session
from .session_restore import effective_directory, resolve_directory

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["bound_task", "run_project_workflow", "start_project_execution"]


def _source_roots(core: Any, directory: str | None) -> tuple[Path, ...]:
    if directory is not None:
        return (Path(directory),)
    runtime = getattr(core, "runtime_config", None)
    configured = (
        getattr(runtime, "project_root", None),
        getattr(runtime, "workspace_root", None)
        or getattr(getattr(core, "config", None), "workspace_path", None),
    )
    return tuple(Path(root).expanduser().resolve() for root in configured if root)


def _binding(
    core: Any, session_id: str | None, directory: str | None
) -> ExecutionContext:
    parent = get_current_execution_context() or ExecutionContext()
    if (
        parent.session_id is not None
        and parent.conversation_id is not None
        and parent.session_id != parent.conversation_id
    ):
        raise SessionAdmissionError(409, "session_mismatch")
    prior = parent.conversation_id or parent.session_id
    if prior and session_id is not None and prior != session_id:
        raise SessionAdmissionError(409, "session_mismatch")
    target = session_id if session_id is not None else prior
    if parent.require_existing_session and not target:
        raise SessionAdmissionError(409, "session_id_required")
    actor, mode = parent.agent_id, parent.agent_mode
    selected = resolve_directory(core, directory) if directory is not None else None
    caller_directory = parent.directory or parent.project_root or parent.workspace_root
    caller_root = None
    if caller_directory:
        caller_root = resolve_directory(core, caller_directory)
        if selected and not Path(selected).is_relative_to(caller_root):
            raise SessionAdmissionError(409, "directory_mismatch")
        if not selected and (parent.directory or target is None):
            selected = caller_root
    if target is not None:
        session = read_existing_session(core, target, agent_id=actor)
        actor = (
            actor
            or getattr(getattr(core, "engine", None), "default_agent_id", None)
            or "default"
        )
        saved = session.metadata
        if (saved.get("agent_id") or saved.get("agentID") or actor) != actor:
            raise SessionAdmissionError(409, "session_agent_mismatch")
        saved_mode = saved.get("_opencode_agent_mode_v1") or saved.get("agent_mode")
        if saved_mode and (
            saved_mode not in ("plan", "build") or (mode and mode != saved_mode)
        ):
            raise SessionAdmissionError(409, "session_mode_mismatch")
        mode = saved_mode or mode
        bound = resolve_directory(core, effective_directory(core, session))
        if selected and Path(selected) != Path(bound):
            raise SessionAdmissionError(409, "directory_mismatch")
        if caller_root and not Path(bound).is_relative_to(caller_root):
            raise SessionAdmissionError(409, "directory_mismatch")
        selected = bound
        saved_roots = saved.get("execution_allowed_roots")
        if saved_roots is not None and (
            not isinstance(saved_roots, list)
            or not saved_roots
            or not all(
                isinstance(value, str) and Path(value).is_absolute()
                for value in saved_roots
            )
            or not any(Path(selected).is_relative_to(root) for root in saved_roots)
        ):
            raise SessionAdmissionError(403, "invalid_execution_roots")
    roots = execution_roots()
    if (
        selected
        and roots is not None
        and not any(Path(selected).is_relative_to(root) for root in roots)
    ):
        raise SessionAdmissionError(403, "invalid_execution_roots")
    return replace(
        parent,
        session_id=target,
        conversation_id=target,
        directory=selected,
        agent_id=actor,
        agent_mode=mode,
        allowed_roots=(selected,) if selected else parent.allowed_roots,
    )


@asynccontextmanager
async def _command(
    core: Any,
    continuous: bool,
    time_limit: int | None,
    session_id: str | None,
    directory: str | None,
) -> AsyncIterator[ProjectCommand]:
    caller = get_current_execution_context() or ExecutionContext()
    binding = await asyncio.to_thread(_binding, core, session_id, directory)

    def verify(scope: ExecutionContext) -> None:
        # Re-read the transcript with the original caller's restrictions.
        # Projected permissions must not replace revoked stored grants.
        with execution_context_scope(caller):
            checked = _binding(core, scope.session_id, scope.directory)
        with execution_context_scope(checked):
            current = command.execution_scope(None)
        if replace(current, request_id=scope.request_id) != scope:
            raise SessionAdmissionError(409, "project_session_changed")

    try:
        with execution_context_scope(binding):
            command = ProjectCommand(
                core,
                continuous=continuous,
                time_limit=time_limit,
                source_roots=_source_roots(core, binding.directory),
                check_directory=lambda path: resolve_directory(core, path),
                verify_turn=verify,
            )
            yield command
    except ValidationError as exc:
        detail = (
            {"message": str(exc), "source": exc.value}
            if exc.field == "source"
            else str(exc)
        )
        raise HTTPException(400, detail) from exc
    except (FileNotFoundError, ProjectNotFoundError) as exc:
        raise HTTPException(404, str(exc)) from exc
    except RunModeBusyError as exc:
        raise HTTPException(409, str(exc)) from exc


@asynccontextmanager
async def bound_task(
    core: Any,
    project: Any,
    *,
    session_id: str | None,
    directory: str | None,
) -> AsyncIterator[ExecutionContext]:
    """Apply identical transcript and workspace checks to a task and its answer."""
    async with _command(core, False, None, session_id, directory) as command:
        scope = command.execution_scope(project)
        with project_scope(scope, command.verify_turn):
            yield scope


async def start_project_execution(
    *,
    core: Any,
    project_identifier: str,
    continuous: bool,
    time_limit: int | None,
    session_id: str | None = None,
    directory: str | None = None,
) -> dict[str, Any]:
    """Execute the specified existing project."""
    async with _command(core, continuous, time_limit, session_id, directory) as command:
        return await command.start(project_identifier)


async def run_project_workflow(
    *,
    core: Any,
    spec_path: str | None,
    markdown_content: str | None,
    continuous: bool,
    time_limit: int | None,
    session_id: str | None = None,
    directory: str | None = None,
) -> dict[str, Any]:
    """Import Markdown from one admitted source and execute the created project."""
    async with _command(core, continuous, time_limit, session_id, directory) as command:
        return await command.run(spec_path=spec_path, markdown_content=markdown_content)
