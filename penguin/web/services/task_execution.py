"""Execute a named web task with the same active time ceiling as the CLI."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from fastapi import HTTPException

from penguin.runtime.runmode_outcome import RunModeOutcome
from penguin.runtime.time_limits import InvocationExpired, invocation
from penguin.utils.errors import RunModeBusyError

__all__ = ["execute_task_sync"]


async def execute_task_sync(
    core: Any,
    *,
    name: str,
    description: str | None,
    continuous: bool,
    time_limit: int | None,
) -> dict[str, Any]:
    """Preserve the direct Engine response and delegate scheduling to RunMode."""
    if not getattr(core, "engine", None):
        raise HTTPException(503, "Engine layer not available")
    if continuous:
        try:
            return await core.start_run_mode(
                name=name,
                description=description,
                continuous=True,
                time_limit=time_limit,
            )
        except RunModeBusyError as exc:
            raise HTTPException(409, str(exc)) from exc

    prompt = f"Task: {name}"
    if description:
        prompt += f"\nDescription: {description}"
    cap = timedelta(minutes=time_limit) if time_limit is not None else None
    try:
        async with invocation(None, None, cap):
            result = await core.engine.run_task(
                task_prompt=prompt,
                max_iterations=None,
                task_name=name,
                task_context={"continuous": False, "time_limit": time_limit},
                enable_events=True,
            )
    except InvocationExpired as exc:
        return RunModeOutcome(None, reason=str(exc)).view()
    return {
        "status": result.get("status", "unknown"),
        "response": result.get("assistant_response", ""),
        "iterations": result.get("iterations", 0),
        "execution_time": result.get("execution_time", 0),
        "action_results": result.get("action_results", []),
        "task_metadata": result.get("task", {}),
    }
