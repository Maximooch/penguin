"""Workspace authority and evidence checks for the existing approval endpoint."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import HTTPException, Request

from penguin.project.exceptions import StateTransitionError, StorageError
from penguin.project.models import TaskStatus

__all__ = ["approve_task", "require_workspace_operator"]


def require_workspace_operator(request: Request) -> None:
    """Reject credentials that authorize only service-to-service interactions."""
    if getattr(request.state, "auth_method", None) in {"link_service", "a2a_service"}:
        raise HTTPException(403, "A local workspace credential is required")


async def approve_task(manager: Any, task_id: str) -> dict[str, str]:
    """Revalidate the latest review and report changed evidence as a conflict."""
    try:
        task = await manager.get_task_async(task_id)
        if not task:
            raise HTTPException(404, "Task not found")
        if task.status == TaskStatus.PENDING_REVIEW:
            task.approve("api", notes="Approved via API")
            if not await asyncio.to_thread(manager.storage.update_task, task):
                raise HTTPException(409, "The submitted task has changed")
            task = await manager.get_task_async(task_id)
        if not task or task.status != TaskStatus.COMPLETED:
            raise HTTPException(409, "Task must be pending_review before approval")
        return {
            "id": task.id,
            "title": task.title,
            "status": task.status.value,
            "message": "Task approved successfully",
        }
    except StateTransitionError as exc:
        raise HTTPException(409, "Review is no longer current") from exc
    except StorageError as exc:
        raise HTTPException(503, "Task history unavailable") from exc
