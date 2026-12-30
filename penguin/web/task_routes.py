"""HTTP adapters for task inspection, execution and clarification."""

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends

from penguin.core import PenguinCore
from penguin.web.dependencies import get_core
from penguin.web.schemas.projects import (
    ClarificationAnswerRequest,
    TaskCreateRequest,
    TaskExecutionRequest,
)
from penguin.web.schemas.task_execution import TaskRequest
from penguin.web.services import tasks
from penguin.web.services.task_execution import (
    execute_task_sync as run_sync_task,
    queue_task,
)

__all__ = [
    "complete_task",
    "create_task",
    "delete_task",
    "execute_task",
    "execute_task_from_project",
    "execute_task_sync",
    "get_task",
    "list_tasks",
    "resume_task_clarification",
    "router",
    "start_task",
]

router = APIRouter()


@router.post("/api/v1/tasks", response_model=None)
async def create_task(
    request: TaskCreateRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Create a new task in a project."""
    return await tasks.create(core, request)


@router.get("/api/v1/tasks", response_model=None)
async def list_tasks(
    project_id: str | None = None,
    status: str | None = None,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """List tasks, optionally filtered by project or status."""
    return await tasks.list_tasks(core, project_id, status)


@router.get("/api/v1/tasks/{task_id}", response_model=None)
async def get_task(
    task_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Get a specific task by ID."""
    return await tasks.get(core, task_id)


@router.delete("/api/v1/tasks/{task_id}", response_model=None)
async def delete_task(
    task_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Delete a task by ID."""
    return await tasks.delete(core, task_id)


@router.post("/api/v1/tasks/{task_id}/clarification/resume", response_model=None)
async def resume_task_clarification(
    task_id: str,
    request: ClarificationAnswerRequest,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Answer the latest open clarification request and resume task execution."""
    return await tasks.resume(core, task_id, request)


@router.post("/api/v1/tasks/{task_id}/start", response_model=None)
async def start_task(
    task_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Return a task to active status without claiming it for execution."""
    return await tasks.start(core, task_id)


@router.post("/api/v1/tasks/{task_id}/complete", response_model=None)
async def complete_task(
    task_id: str, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Approve a review-ready task into completed status."""
    return await tasks.approve(core, task_id)


@router.post(
    "/api/v1/tasks/{task_id}/execute",
    response_model=None,
    description=(
        "Execute a task using RunMode so web responses preserve "
        "current lifecycle truth."
    ),
)
async def execute_task_from_project(
    task_id: str,
    request: TaskExecutionRequest | None = None,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Execute one persisted task and return the refreshed state."""
    return await tasks.execute(core, task_id, request or TaskExecutionRequest())


@router.post("/api/v1/tasks/execute", response_model=None)
async def execute_task(
    request: TaskRequest,
    background_tasks: BackgroundTasks,
    core: PenguinCore = Depends(get_core),
) -> dict[str, Any]:
    """Validate and accept one background RunMode request."""
    return await queue_task(core, request, background_tasks)


@router.post("/api/v1/tasks/execute-sync", response_model=None)
async def execute_task_sync(
    request: TaskRequest, core: PenguinCore = Depends(get_core)
) -> dict[str, Any]:
    """Await a bounded Engine task or continuous RunMode execution."""
    return await run_sync_task(core, request)
