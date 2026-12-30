"""Explicitly answer a suspended project task through the normal RunMode path."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.run_mode import RunMode
from penguin.runtime.task_scope import task_scope
from penguin.system.execution_context import execution_context_scope

if TYPE_CHECKING:
    from penguin.core import PenguinCore

__all__ = ["answer_task"]


async def answer_task(
    core: PenguinCore,
    task_id: str,
    answer: str,
    *,
    question_id: str | None,
    session_id: str | None,
    directory: str | None,
) -> dict[str, Any]:
    """Pass an operator's reply to the matching project, caller and question."""
    manager = core.project_manager
    task = await manager.get_task_async(task_id)
    if task is None:
        raise ValueError("Task does not exist in this workspace")
    project = (
        await manager.get_project_async(task.project_id) if task.project_id else None
    )
    scope = task_scope(
        project,
        session_id=session_id,
        directory=directory,
        request_id=f"cli-task-answer:{task_id}",
    )
    with execution_context_scope(scope):
        return await RunMode(core=core).resume_with_clarification(
            task.id,
            answer,
            answered_by="cli",
            question_id=question_id,
        )
