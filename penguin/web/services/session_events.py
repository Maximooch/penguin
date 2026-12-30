"""OpenCode-shaped session event emission helpers."""

from __future__ import annotations

import logging
from typing import Any

from penguin.system.runtime_events import wrap_opencode_event

__all__ = [
    "emit_session_created_event",
    "emit_session_deleted_event",
    "emit_session_diff_event",
    "emit_session_event",
    "emit_session_goal_event",
    "emit_session_goal_updated_events",
    "emit_session_updated_event",
]

logger = logging.getLogger(__name__)


async def emit_session_event(
    core: Any,
    event_type: str,
    info: dict[str, Any],
) -> None:
    """Emit an OpenCode-shaped session lifecycle event."""
    event_bus = getattr(core, "event_bus", None)
    emit = getattr(event_bus, "emit", None)
    if not callable(emit):
        return

    session_id = info.get("id") if isinstance(info, dict) else None
    properties: dict[str, Any] = {"info": info}
    if isinstance(session_id, str) and session_id:
        properties["sessionID"] = session_id

    try:
        await emit(
            "opencode_event",
            wrap_opencode_event(
                event_type,
                properties,
                default_session_id=session_id if isinstance(session_id, str) else None,
            ),
        )
    except Exception:
        logger.debug("Failed to emit %s event", event_type, exc_info=True)


async def emit_session_created_event(core: Any, info: dict[str, Any]) -> None:
    """Emit OpenCode-shaped session.created event."""
    await emit_session_event(core, "session.created", info)


async def emit_session_goal_event(
    core: Any, session_id: str, goal: dict[str, Any] | None
) -> None:
    """Emit session.goal.updated with explicit goal state."""
    emit = getattr(getattr(core, "event_bus", None), "emit", None)
    if not callable(emit):
        return
    properties: dict[str, Any] = {"sessionID": session_id, "goal": goal}
    if goal and goal.get("time_budget_seconds"):
        # Numeric accounting and run identity survive the public ledger's
        # allowlist. The objective and prose stay in the private session.
        result = goal.get("last_result")
        status = goal["status"]
        if goal.get("active_run_id") and status == "active":
            status = "running"
        elif isinstance(result, dict):
            reason = result.get("status")
            evidence = result.get("evidence")
            if (
                (
                    status == "paused"
                    and reason == "time_budget_reached"
                    and isinstance(evidence, dict)
                    and evidence.get("deadline") == goal["time_budget_deadline"]
                )
                or (status == "active" and reason == "interrupted")
                or (status == "paused" and reason == "uncertain_tool_outcome")
            ):
                status = reason
        properties.update(
            runID=goal.get("active_run_id") or goal.get("last_run_id"),
            status=status,
            attempt=goal["budget_attempts"],
            elapsed_ms=int(goal["time_used_seconds"] * 1000),
            total_tokens=goal["tokens_used"],
            action_count=goal["budget_actions"],
            iterations=goal["budget_iterations"],
            time_budget_seconds=goal["time_budget_seconds"],
        )
    try:
        await emit(
            "opencode_event",
            wrap_opencode_event(
                "session.goal.updated",
                properties,
                default_session_id=session_id,
            ),
        )
    except Exception:
        logger.debug("Failed to emit session.goal.updated event", exc_info=True)


async def emit_session_goal_updated_events(
    core: Any,
    session_id: str,
    goal: dict[str, Any] | None,
) -> None:
    """Emit the goal event and the compatibility session refresh event."""

    await emit_session_goal_event(core, session_id, goal)
    from penguin.web.services.session_view import get_session_info

    info = get_session_info(core, session_id)
    if isinstance(info, dict):
        await emit_session_updated_event(core, info)


async def emit_session_updated_event(core: Any, info: dict[str, Any]) -> None:
    """Emit OpenCode-shaped session.updated event."""
    await emit_session_event(core, "session.updated", info)


async def emit_session_deleted_event(core: Any, info: dict[str, Any]) -> None:
    """Emit OpenCode-shaped session.deleted event."""
    await emit_session_event(core, "session.deleted", info)


async def emit_session_diff_event(
    core: Any,
    session_id: str,
    diff: list[dict[str, Any]],
) -> None:
    """Emit OpenCode-shaped session.diff event."""
    emit = getattr(getattr(core, "event_bus", None), "emit", None)
    if not callable(emit):
        return
    try:
        await emit(
            "opencode_event",
            wrap_opencode_event(
                "session.diff",
                {
                    "sessionID": session_id,
                    "diff": diff,
                },
                default_session_id=session_id,
            ),
        )
    except Exception:
        logger.debug("Failed to emit session.diff event", exc_info=True)
