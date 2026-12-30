"""Scoped child lifecycle operations for native tools, ActionXML, HTTP and Python."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.multi.controller import agent_tree_for, agent_trees_for
from penguin.multi.disposal import release_runtime, stop_processes
from penguin.multi.executor import current_agent_task
from penguin.multi.policy import AGENT_CONTROL_TOOLS
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.multi.controller import AgentTreeController
    from penguin.multi.records import AgentRuntimeSpec

__all__ = ["control_agent", "managed_tree", "owned_child"]


def managed_tree(core: Any, agent_id: str) -> AgentTreeController | None:
    """Resolve a managed child before falling back to legacy primary agents."""
    tree = agent_tree_for(core, create=False, recover=True)
    if tree and agent_id in tree.runtimes:
        return tree
    if any(agent_id in other.runtimes for other in agent_trees_for(core)):
        raise ValueError("Unknown child in this agent tree")
    return None


def owned_child(tree: AgentTreeController, agent_id: str) -> AgentRuntimeSpec:
    """Only allow a parent to manage its own descendants on this root."""
    spec = tree.runtimes.get(agent_id)
    if not spec:
        raise ValueError("Unknown child in this agent tree")
    if agent_id in tree.retiring:
        raise ValueError("Agent is being deleted")
    task = current_agent_task()
    if task:
        if tree.executor.latest(task.agent_id) is not task or task.state.terminal:
            raise ValueError("Agent task no longer owns this execution")
        actor = task.agent_id
    else:
        actor = getattr(get_current_execution_context(), "agent_id", None) or "default"
    cursor = spec
    for _ in range(len(tree.runtimes)):
        if cursor.parent_agent_id == actor:
            return spec
        parent = tree.runtimes.get(cursor.parent_agent_id)
        if parent is None:
            break
        cursor = parent
    raise ValueError("Only a parent can manage a child agent")


async def control_agent(
    core: Any, operation: str, request: Mapping[str, Any]
) -> dict[str, Any]:
    """Apply one explicit lifecycle operation to a child or immutable attempt."""
    if operation not in AGENT_CONTROL_TOOLS:
        raise ValueError("Unknown agent operation")
    selector, _ = AGENT_CONTROL_TOOLS[operation]
    identifier = request.get(selector)
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError(f"{operation} requires '{selector}'")
    if set(request) - {selector, "runtime_id", "_tool_call_id", "tool_call_id"}:
        raise ValueError("Unknown agent control option")
    tree = agent_tree_for(core, create=False, recover=True)
    if tree is None:
        raise ValueError("Unknown child in this agent tree")
    executor = tree.executor
    attempt = executor.task_by_id(identifier) if selector == "task_id" else None
    if selector == "task_id" and attempt is None:
        raise ValueError("Unknown task in this agent tree")
    spec = owned_child(tree, attempt.agent_id if attempt else identifier)
    if (attempt and attempt.runtime_id != spec.runtime_id) or (
        "runtime_id" in request and request["runtime_id"] != spec.runtime_id
    ):
        raise ValueError("Agent runtime no longer matches")
    agent = spec.agent_id
    response: dict[str, Any] = {
        "status": "ok",
        "agent_id": agent,
        "runtime_id": spec.runtime_id,
    }
    if attempt is not None:
        if operation == "cancel_agent_task":
            cancelled = await executor.cancel_task(attempt.task_id)
            if attempt.metadata.get("cleanup_failed"):
                raise RuntimeError("Child process cleanup incomplete")
            return {
                **response,
                "task_id": attempt.task_id,
                "state": attempt.state.value,
                "cancelled": cancelled,
            }
        if not attempt.state.terminal:
            raise ValueError("Cancel or finish the task before restarting")
        prompt = (
            tree.store.task_prompt(spec.runtime_id, attempt.task_id)
            if tree.store
            else attempt.prompt
        )
        new = await executor.submit(
            agent,
            prompt,
            execution_timeout=attempt.execution_timeout,
            restarts_task_id=attempt.task_id,
        )
        return {
            **response,
            "task_id": new.task_id,
            "state": new.state.value,
            "restarts_task_id": attempt.task_id,
        }
    if operation == "delete_sub_agent":
        latest = executor.latest(agent)
        if latest and not latest.state.terminal:
            raise ValueError("Cancel the active task before deleting its agent")
        if any(child.parent_agent_id == agent for child in tree.runtimes.values()):
            raise ValueError("Delete child agents first")
        tree.retiring.add(agent)
        try:
            await stop_processes(core, spec)
            release_runtime(tree, spec, archive=True)
        finally:
            tree.retiring.discard(agent)
        return {**response, "deleted": True, "history_preserved": True}
    if operation == "resume_sub_agent":
        executor.resume(agent)
        return {**response, "resumed": True, "paused": False}
    executor.pause(agent)
    response["paused"] = True
    if operation == "stop_sub_agent":
        response["deprecated"] = True
        response["background_cancelled"] = await executor.cancel(agent)
    return response
