"""Stored task operations shared by the web domain handlers."""

from __future__ import annotations

import asyncio
from inspect import isawaitable
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.project.exceptions import StateTransitionError, TaskNotFoundError
from penguin.project.models import TaskStatus
from penguin.run_mode import RunMode
from penguin.web.services.http_errors import operation
from penguin.web.services.project_execution import bound_task
from penguin.web.services.project_payloads import serialize_task_payload

if TYPE_CHECKING:
    from penguin.core import PenguinCore
    from penguin.project.models import Project, Task
    from penguin.web.schemas.projects import (
        ClarificationAnswerRequest,
        TaskCreateRequest,
        TaskExecutionRequest,
    )

__all__ = [
    "approve",
    "create",
    "delete",
    "execute",
    "get",
    "list_tasks",
    "resume",
    "start",
]


async def _require_task(core: PenguinCore, task_id: str) -> Task:
    task = await core.project_manager.get_task_async(task_id)
    if task is None:
        raise HTTPException(404, detail=f"Task {task_id} not found")
    return task


async def _project(core: PenguinCore, task: Task) -> Project | None:
    lookup = getattr(core.project_manager, "get_project_async", None)
    if not task.project_id or not callable(lookup):
        return None
    candidate = lookup(task.project_id)
    project = await candidate if isawaitable(candidate) else candidate
    if project is None or project.id != task.project_id:
        raise HTTPException(409, detail="task_project_mismatch")
    return project


async def create(core: PenguinCore, request: TaskCreateRequest) -> dict[str, Any]:
    """Create a task and return the same public projection used by inspections."""
    with operation("Task creation"):
        task = await core.project_manager.create_task_async(
            project_id=request.project_id,
            title=request.title,
            description=request.description or request.title,
            parent_task_id=request.parent_task_id,
            priority=request.priority or 1,
        )
        return serialize_task_payload(task)


async def list_tasks(
    core: PenguinCore, project_id: str | None, status: str | None
) -> dict[str, Any]:
    """Interpret the case-insensitive API filter using the real task states."""
    with operation("Task listing"):
        try:
            selected = TaskStatus(status.strip().lower()) if status else None
        except ValueError as exc:
            options = ", ".join(item.value for item in TaskStatus)
            raise HTTPException(
                400, detail=f"Invalid status: {status}. Valid options: {options}"
            ) from exc
        tasks = await core.project_manager.list_tasks_async(
            project_id=project_id, status=selected
        )
        return {"tasks": [serialize_task_payload(task) for task in tasks]}


async def get(core: PenguinCore, task_id: str) -> dict[str, Any]:
    """Resolve a stored task and project its public state."""
    with operation("Task lookup"):
        return serialize_task_payload(await _require_task(core, task_id))


async def delete(core: PenguinCore, task_id: str) -> dict[str, Any]:
    """Return the deleted snapshot only after storage confirms deletion."""
    with operation("Task deletion"):
        task = await _require_task(core, task_id)
        await asyncio.to_thread(core.project_manager.storage.delete_task, task_id)
        return {
            "task": serialize_task_payload(task),
            "message": f"Task '{task.title}' deleted successfully.",
        }


def _status(task: Task, message: str) -> dict[str, Any]:
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status.value,
        "message": message,
    }


async def start(core: PenguinCore, task_id: str) -> dict[str, Any]:
    """Activate a task through the manager without claiming execution."""
    with operation("Task activation"):
        task = await _require_task(core, task_id)
        if task.status == TaskStatus.ACTIVE:
            return _status(task, "Task is already in active state")
        try:
            changed = await asyncio.to_thread(
                core.project_manager.update_task_status,
                task_id,
                TaskStatus.ACTIVE,
                "Started via API",
            )
        except TaskNotFoundError as exc:
            raise HTTPException(404, detail=str(exc)) from exc
        except StateTransitionError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if not changed:
            raise HTTPException(
                400,
                detail=(
                    "Cannot start task - invalid status transition from "
                    f"{task.status.value}"
                ),
            )
        updated = await _require_task(core, task_id)
        return _status(updated, "Task moved to active state successfully")


async def approve(core: PenguinCore, task_id: str) -> dict[str, Any]:
    """Complete only after the manager's review gate accepts the approval."""
    with operation("Task approval"):
        try:
            task = await core.project_manager.approve_task_async(
                task_id, reviewer="api", notes="Approved via API"
            )
        except TaskNotFoundError as exc:
            raise HTTPException(404, detail=str(exc)) from exc
        except StateTransitionError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return _status(task, "Task approved successfully")


async def _outcome(
    core: PenguinCore, task: Task, result: dict[str, Any]
) -> dict[str, Any]:
    updated = await core.project_manager.get_task_async(task.id)
    return {
        "task_id": task.id,
        "result": result,
        "task": serialize_task_payload(updated or task),
    }


async def resume(
    core: PenguinCore, task_id: str, request: ClarificationAnswerRequest
) -> dict[str, Any]:
    """Bind the answer to the caller, original task and transcript before resuming."""
    with operation("Task clarification"):
        task = await _require_task(core, task_id)
        project = await _project(core, task)
        async with bound_task(
            core, project, session_id=request.session_id, directory=request.directory
        ):
            result = await RunMode(core=core).resume_with_clarification(
                task_id=task_id,
                answer=request.answer,
                answered_by=request.answered_by,
                **({"question_id": request.question_id} if request.question_id else {}),
            )
        if result.get("message") == "clarification_scope_mismatch":
            raise HTTPException(409, detail="clarification_scope_mismatch")
        return await _outcome(core, task, result)


async def execute(
    core: PenguinCore, task_id: str, request: TaskExecutionRequest
) -> dict[str, Any]:
    """Launch one persisted task by exact identity under its project context."""
    with operation("Task execution"):
        task = await _require_task(core, task_id)
        if not getattr(core, "engine", None):
            raise HTTPException(
                503, detail="Engine layer not available for task execution"
            )
        project = await _project(core, task)
        async with bound_task(
            core, project, session_id=request.session_id, directory=request.directory
        ) as scope:
            result = await RunMode(core=core).start(
                name=task.title,
                description=task.description,
                context={
                    "task_id": task_id,
                    "project_id": task.project_id,
                    "priority": task.priority,
                    "session_id": scope.session_id,
                    "conversation_id": scope.conversation_id,
                    "directory": scope.directory,
                },
            )
        return await _outcome(core, task, result)
