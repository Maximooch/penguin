"""Agent work belongs to one runtime root across native and ActionXML entry points."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.multi.controller import agent_trees_for
from penguin.multi.executor import AgentExecutor, get_executor, set_executor
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import ActionExecutor


@pytest.fixture
def manager() -> ToolManager:
    manager = ToolManager({}, lambda *_args: None, fast_startup=True)
    manager.set_core(SimpleNamespace(tool_manager=manager))
    return manager


def test_no_ambient_executor_leaks_between_cores(manager: ToolManager) -> None:
    executor = manager._get_agent_executor(create=True)
    other = SimpleNamespace()
    assert get_executor() is None
    assert get_executor(other, create=False) is None
    assert get_executor(other) is not executor
    assert get_executor(manager._core) is executor


def test_simultaneous_first_lookup_publishes_one_tree(manager: ToolManager) -> None:
    barrier = Barrier(8)

    def attach() -> AgentExecutor:
        barrier.wait(timeout=5)
        return manager._get_agent_executor(create=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(attach) for _ in range(8)]
        assert len({future.result() for future in futures}) == 1
    assert len(agent_trees_for(manager._core)) == 1


def test_the_tool_manager_adopts_an_executor_made_for_its_core(
    manager: ToolManager,
) -> None:
    made_by_actionxml = get_executor(manager._core)

    assert manager._get_agent_executor(create=True) is made_by_actionxml


@pytest.mark.asyncio
async def test_actionxml_uses_the_tool_manager_executor(core: Any) -> None:
    await AgentAdmissionService(core).spawn({"id": "worker"})
    actions = ActionExecutor(core.tool_manager, core.project_manager)
    result = json.loads(
        await actions._delegate(
            '{"child":"worker","content":"check","background":true,"wait":true}'
        )
    )
    executor = core.tool_manager._get_agent_executor(create=False)
    assert result["status"] == "ok"
    assert executor.latest("worker").task_id == result["task_id"]
    assert len(agent_trees_for(core)) == 1


@pytest.mark.asyncio
async def test_isolated_descendants_and_shutdown_on_one_core(
    manager: ToolManager,
) -> None:
    core = manager._core
    started = {root: asyncio.Event() for root in ("alpha", "beta")}
    executors = {}

    async def process(input_data, agent_id):
        root = input_data["text"]
        with execution_context_scope(
            ExecutionContext(session_id=f"{root}-child", agent_id=agent_id)
        ):
            assert get_executor(core) is executors[root]
            assert manager._get_agent_executor(create=False) is executors[root]
            started[root].set()
            await asyncio.Event().wait()

    core.process = process
    for root in started:
        with execution_context_scope(ExecutionContext(session_id=root)):
            assert manager._get_agent_executor(create=False) is None
            executor = get_executor(core)
            executors[root] = executor
            await executor.spawn_agent("worker", root)
            assert manager._get_agent_executor(create=True) is executor
            with pytest.raises(RuntimeError, match="active"):
                set_executor(AgentExecutor(core))

    await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started.values())), 2)
    assert executors["alpha"] is not executors["beta"]
    assert manager._get_agent_executor(create=False) is None
    assert len(agent_trees_for(core)) == 2
    with pytest.raises(RuntimeError, match="active"):
        manager.set_core(SimpleNamespace())
    assert await manager.shutdown_background_agents() == 2
    for executor in executors.values():
        assert executor.get_status("worker")["state"] == "cancelled"
        with pytest.raises(RuntimeError, match="shutting down"):
            await executor.spawn_agent("late", "work")
    with pytest.raises(RuntimeError, match="shutting down"):
        get_executor(core)
    manager.set_core(SimpleNamespace())
    assert manager._get_agent_executor(create=False) is None
