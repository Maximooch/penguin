"""Validated HTTP projection for explicit child lifecycle operations."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from penguin.multi.control import control_agent, managed_tree
from penguin.multi.controller import agent_tree_for, agent_trees_for
from penguin.system.execution_context import get_current_execution_context

__all__ = ["AgentControlRequest", "apply_agent_control", "remove_agent"]


class AgentControlRequest(BaseModel):
    """Bind a lifecycle request to one agent and optionally to one generation."""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["pause", "resume", "cancel", "restart", "delete"]
    task_id: str | None = None
    runtime_id: str | None = None
    root_session_id: str | None = None


async def apply_agent_control(
    core: Any, agent_id: str, request: AgentControlRequest
) -> dict[str, Any]:
    """Check route and body describe the same child before dispatch."""
    tree = agent_tree_for(core, create=False, recover=True)
    if request.root_session_id:
        context = get_current_execution_context()
        if context and (context.session_id or context.conversation_id):
            if tree is None or tree.root_id != request.root_session_id:
                raise ValueError("Cannot change the active root session")
        else:
            tree = next(
                (
                    item
                    for item in agent_trees_for(core)
                    if item.root_id == request.root_session_id
                ),
                None,
            )
            if tree is None:
                tree = agent_tree_for(
                    core,
                    create=False,
                    recover=True,
                    root_session_id=request.root_session_id,
                )
    if tree is None:
        raise ValueError("Unknown agent tree")
    if request.action in {"cancel", "restart"}:
        attempt = tree.executor.task_by_id(request.task_id or "")
        if not attempt or attempt.agent_id != agent_id:
            raise ValueError("Expected a task ID for this child")
        operation = f"{request.action}_agent_task"
        payload = {"task_id": attempt.task_id}
    else:
        if request.task_id is not None:
            raise ValueError("A task ID is only valid for cancel or restart")
        operation = f"{request.action}_sub_agent"
        payload = {"id": agent_id}
    if request.runtime_id is not None:
        payload["runtime_id"] = request.runtime_id
    with tree.activate():
        return await control_agent(core, operation, payload)


async def remove_agent(
    core: Any, agent_id: str, preserve_conversation: bool
) -> dict[str, bool]:
    """Apply the same idle-leaf and cleanup checks on the legacy DELETE route."""
    import inspect

    if managed_tree(core, agent_id) is not None:
        result = await control_agent(core, "delete_sub_agent", {"id": agent_id})
        return {"removed": result["deleted"]}
    removed = core.unregister_agent(
        agent_id, preserve_conversation=preserve_conversation
    )
    return {"removed": bool(await removed if inspect.isawaitable(removed) else removed)}
