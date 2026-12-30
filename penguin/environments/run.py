"""Run one ordinary Penguin task within a verified checkout."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.environments.manager import workspace_for
from penguin.environments.models import EnvironmentFailure
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from penguin.environments.manager import EnvironmentManager

__all__ = ["run_in_environment"]


async def run_in_environment(
    core: Any,
    manager: EnvironmentManager,
    environment_id: str,
    objective: str,
    *,
    max_iterations: int | None = None,
) -> dict[str, Any]:
    """Delegate to the same RunMode and permission checks as an interactive task."""
    from penguin.run_mode import RunMode

    if not objective.strip():
        raise EnvironmentFailure("Provide a task objective")
    if max_iterations is not None and (
        type(max_iterations) is not int or max_iterations <= 0
    ):
        raise EnvironmentFailure("Iterations must be positive")
    if workspace_for(core) != manager.store.workspace:
        raise EnvironmentFailure("The run belongs to another workspace")
    run_id = f"run_{uuid4().hex}"
    async with manager.async_execution(environment_id, run_id) as lease:
        context = get_current_execution_context()
        assert context is not None
        request = {
            "id": "user_specified",
            "run_id": run_id,
            "environment_id": environment_id,
            "directory": lease.directory,
            "agent_id": context.agent_id or "default",
            "agent_mode": context.agent_mode or "build",
        }
        if context.session_id:
            request["session_id"] = context.session_id
        result = await RunMode(core, max_iterations=max_iterations).start(
            name="Isolated task" if lease.provider == "worktree" else "Local task",
            description=objective.strip(),
            context=request,
        )
    return {
        "run_id": run_id,
        "environment": manager.store.get(environment_id).public_view(),
        "result": result,
    }
