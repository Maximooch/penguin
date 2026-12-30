"""Clean up owned tasks and child services without deleting session history."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from penguin.security.agent_registry import agent_registry_for

if TYPE_CHECKING:
    from penguin.multi.controller import AgentTreeController
    from penguin.multi.records import AgentRuntimeSpec

__all__ = ["dispose_tree", "release_runtime", "stop_processes"]

logger = logging.getLogger(__name__)


async def stop_processes(
    core: Any, spec: AgentRuntimeSpec, *, task_id: str | None = None
) -> None:
    """Bounded group shutdown for one attempt, or the whole retiring runtime."""
    runtime = getattr(getattr(core, "tool_manager", None), "_process_runtime", None)
    if runtime is None or not spec.session_id:
        return
    handles = runtime.list_processes(
        owner=(spec.session_id, spec.agent_id), agent_task_id=task_id
    )
    stops = [
        asyncio.to_thread(runtime.stop, handle)
        for handle, status in handles.items()
        if status != "exited"
    ]
    if stops:
        # Wait for all groups even when one fails to exit.
        results = await asyncio.gather(*stops, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise RuntimeError("Failed to stop an owned child process") from result


def release_runtime(
    tree: AgentTreeController, spec: AgentRuntimeSpec, *, archive: bool = False
) -> None:
    """Detach one idle leaf. Shutdown keeps its persisted runtime for recovery."""
    agent = spec.agent_id
    if tree.runtimes.get(agent) is not spec:
        return
    current = tree.executor.latest(agent)
    if current and not current.state.terminal:
        raise ValueError("Cancel the active task before deleting its agent")
    if any(other.parent_agent_id == agent for other in tree.runtimes.values()):
        raise ValueError("Delete child agents first")
    core = tree.core
    manager = getattr(core, "conversation_manager", None)
    stores = getattr(manager, "agent_session_managers", None)
    if isinstance(stores, dict) and agent in stores:
        store = stores[agent]
        if not any(item is store for key, item in stores.items() if key != agent):
            store.close()
    if archive and tree.store:
        tree.store.archive(spec)
    elif archive and spec.environment_id:
        from penguin.environments.manager import workspace_for
        from penguin.multi.environments import close_checkout

        close_checkout(workspace_for(core), spec)
    registry = agent_registry_for(core)
    if registry is not None:
        registry.unregister(agent)
    engine = getattr(core, "engine", None)
    if engine is not None:
        engine.unregister_agent(agent)
    for name in (
        "_agent_api_clients",
        "_agent_model_overrides",
        "_agent_tool_defaults",
    ):
        cache = getattr(core, name, None)
        if isinstance(cache, dict):
            cache.pop(agent, None)
    if manager is not None:
        manager.remove_agent(agent)
    tree.detach(spec)


async def dispose_tree(tree: AgentTreeController) -> int:
    """Cancel the tree once and join every isolated child before its parent."""
    cancelled = await tree.executor.shutdown()
    failures = []
    for spec in sorted(tree.runtimes.values(), key=lambda spec: -spec.depth):
        try:
            await stop_processes(tree.core, spec)
            release_runtime(tree, spec)
        except Exception as error:
            failures.append(error)
            logger.error(
                "Agent disposal failed runtime_id=%s cause=%s",
                spec.runtime_id,
                type(error).__name__,
            )
    if failures:
        raise RuntimeError("Failed to dispose all agent runtimes") from failures[0]
    return cancelled
