"""Task ownership for the continuous scheduler and the workflow backends."""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from penguin.project.manager import ProjectManager
    from penguin.project.models import Task

__all__ = ["FirstTask", "TaskClaim", "acquire_task", "scheduled_task"]


@dataclass(frozen=True)
class FirstTask:
    """Pin an admitted initial task or an explicitly ad hoc prompt.

    The version only protects selection through the first claim. A successful
    claim changes it, and later DAG selections have their own eligibility checks.
    """

    task_id: str | None
    project_id: str | None
    updated_at: str | None

    def matches(self, task: Task | None) -> bool:
        """Require the exact stored task or no stored task for an ad hoc prompt."""
        if task is None:
            return self.task_id is None and self.project_id is None
        return (task.id, task.project_id, task.updated_at) == (
            self.task_id,
            self.project_id,
            self.updated_at,
        )


@dataclass(frozen=True)
class TaskClaim:
    """Execution decision with an optional local ownership identifier."""

    acquired: bool
    owner: str | None = None


async def acquire_task(
    manager: ProjectManager,
    task_id: str,
    owner: str,
    *,
    expected_updated_at: str | None = None,
) -> Task | None:
    """Wait for the database decision even if the awaiting task is cancelled."""
    attempt = asyncio.create_task(
        asyncio.to_thread(
            manager.claim_task,
            task_id,
            owner=owner,
            reason="Claimed by scheduler",
            expected_updated_at=expected_updated_at,
        )
    )
    try:
        return await asyncio.shield(attempt)
    except asyncio.CancelledError:
        if await attempt is not None:
            await asyncio.to_thread(manager.release_task_claim, task_id, owner)
        raise


@asynccontextmanager
async def scheduled_task(
    manager: ProjectManager | None,
    task_id: str | None,
    *,
    expected_updated_at: str | None = None,
) -> AsyncIterator[TaskClaim]:
    """Return uncompleted scheduled tasks to the queue on exit or cancellation.

    One-shot prompts and third-party schedulers do not own local SQLite tasks.
    """
    from penguin.project.manager import ProjectManager

    if (
        not task_id
        or task_id == "user_specified"
        or not isinstance(manager, ProjectManager)
    ):
        yield TaskClaim(acquired=True)
        return
    owner = f"runmode-{uuid.uuid4().hex}"
    if (
        await acquire_task(
            manager, task_id, owner, expected_updated_at=expected_updated_at
        )
        is None
    ):
        yield TaskClaim(acquired=False)
        return
    try:
        yield TaskClaim(acquired=True, owner=owner)
    finally:
        # A completed, cancelled or reassigned task fails the ownership check.
        await asyncio.to_thread(manager.release_task_claim, task_id, owner)
