"""Bind web task admission, execution and scheduling to the requesting caller."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.project.claims import FirstTask
from penguin.project.turns import ProjectTurnError, project_turn
from penguin.runtime.runmode_outcome import RunModeOutcome
from penguin.runtime.time_limits import InvocationExpired, invocation
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.utils.errors import RunModeBusyError
from penguin.web.schemas.task_execution import TaskStreamRequest
from penguin.web.services.project_execution import bound_task

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from fastapi import BackgroundTasks

    from penguin.web.schemas.task_execution import TaskRequest

__all__ = ["TaskLaunch", "admit_launch", "execute_task_sync", "queue_task"]

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TaskLaunch:
    """An admitted RunMode call. Callers cannot supply an execution policy."""

    request: TaskRequest
    scope: ExecutionContext
    owner: str | None
    first_task: FirstTask

    async def run(
        self,
        core: Any,
        callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Execute inside the caller's live project scope."""
        arguments: dict[str, Any] = {}
        if self.first_task.task_id and not self.request.continuous:
            arguments["context"] = {
                "task_id": self.first_task.task_id,
                "project_id": self.first_task.project_id,
            }
        if callback is not None:
            arguments["websocket_event_callback"] = callback
        try:
            return await core.start_run_mode(
                name=self.request.name,
                description=None
                if self.first_task.task_id
                else self.request.description,
                continuous=self.request.continuous,
                time_limit=self.request.time_limit,
                first_task=self.first_task,
                **arguments,
            )
        except RunModeBusyError as exc:
            raise HTTPException(409, "RunMode is already running") from exc


async def _selected_task(core: Any, request: TaskRequest) -> Any:
    """Resolve persisted selectors before trusting a project directory or title."""
    selector = request.context if isinstance(request, TaskStreamRequest) else None
    manager = getattr(core, "project_manager", None)
    if selector:
        if manager is None:
            raise HTTPException(503, "Project storage not available")
        task = await manager.get_task_async(selector.task_id)
        if not task:
            raise HTTPException(404, "Task not found")
        if (
            task.title.casefold() != request.name.casefold()
            or (
                selector.project_id is not None
                and task.project_id != selector.project_id
            )
            or (
                request.description is not None
                and request.description != task.description
            )
        ):
            raise HTTPException(409, "Task selection mismatch")
        return task
    if (request.description and not request.continuous) or manager is None:
        return None
    matches = [
        task
        for task in await manager.list_tasks_async()
        if task.title.casefold() == request.name.casefold()
    ]
    if len(matches) > 1:
        raise HTTPException(409, "Ambiguous task name")
    if not matches:
        if not request.continuous:
            raise HTTPException(404, "Task not found")
        return None
    task = matches[0]
    if request.continuous and (
        request.name != task.title
        or (request.description is not None and request.description != task.description)
    ):
        raise HTTPException(409, "Task selection mismatch")
    return task


@asynccontextmanager
async def admit_launch(core: Any, request: TaskRequest) -> AsyncIterator[TaskLaunch]:
    """Check the selector and bind the transcript before starting RunMode."""
    if not getattr(core, "engine", None):
        raise HTTPException(503, "Engine layer not available")
    if getattr(core, "_runmode_active", False):
        raise HTTPException(409, "RunMode is already running")
    task = await _selected_task(core, request)
    project_id = task.project_id if task else None
    project = None
    if project_id:
        project = await core.project_manager.get_project_async(project_id)
        if not project:
            raise HTTPException(404, "Project not found")
    async with bound_task(
        core, project, session_id=request.transcript, directory=request.directory
    ) as scope:
        yield TaskLaunch(
            request,
            scope,
            approval_owner(),
            FirstTask(
                task.id if task else None,
                project_id,
                task.updated_at if task else None,
            ),
        )


async def _dispatch_accepted(
    core: Any, accepted: TaskLaunch, caller: ExecutionContext
) -> None:
    """Recheck an accepted launch even if the server runs it in a fresh context."""
    try:
        with (
            approval_owner_scope(accepted.owner),
            execution_context_scope(caller),
        ):
            async with admit_launch(core, accepted.request) as current:
                expected = replace(accepted.scope, request_id=current.scope.request_id)
                if current != replace(accepted, scope=expected):
                    _log.warning("Background task binding changed before dispatch")
                    return
                await current.run(core)
    except Exception as exc:
        # The HTTP response was already sent. Never echo the task prompt or policy.
        _log.error("Background task did not complete (%s)", type(exc).__name__)


async def queue_task(
    core: Any, request: TaskRequest, background: BackgroundTasks
) -> dict[str, str]:
    """Acknowledge admission only after the transcript and roots are valid."""
    caller = get_current_execution_context() or ExecutionContext()
    async with admit_launch(core, request) as launch:
        background.add_task(_dispatch_accepted, core, launch, caller)
    return {"status": "accepted"}


async def execute_task_sync(core: Any, request: TaskRequest) -> dict[str, Any]:
    """Preserve the direct Engine response and delegate scheduling to RunMode."""
    if not getattr(core, "engine", None):
        raise HTTPException(503, "Engine layer not available")
    if request.continuous:
        async with admit_launch(core, request) as launch:
            return await launch.run(core)

    prompt = f"Task: {request.name}"
    if request.description:
        prompt += f"\nDescription: {request.description}"
    limit = request.time_limit
    cap = timedelta(minutes=limit) if limit is not None else None
    arguments = {
        "task_prompt": prompt,
        "max_iterations": None,
        "task_name": request.name,
        "task_context": {"continuous": False, "time_limit": limit},
        "enable_events": True,
    }
    try:
        async with (
            invocation(None, None, cap),
            bound_task(
                core, None, session_id=request.transcript, directory=request.directory
            ),
            project_turn(core, arguments),
        ):
            result = await core.engine.run_task(**arguments)
    except InvocationExpired as exc:
        return RunModeOutcome(None, reason=str(exc)).view()
    except ProjectTurnError as exc:
        raise HTTPException(409, "Task session changed before execution") from exc
    return {
        "status": result.get("status", "unknown"),
        "response": result.get("assistant_response", ""),
        "iterations": result.get("iterations", 0),
        "execution_time": result.get("execution_time", 0),
        "action_results": result.get("action_results", []),
        "task_metadata": result.get("task", {}),
    }
