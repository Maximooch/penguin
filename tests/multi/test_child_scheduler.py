"""Deterministic concurrency, cancellation and nested child scheduler probes."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from penguin.engine import Engine
from penguin.multi.controller import agent_tree_for, shutdown_agent_trees
from penguin.multi.executor import AgentExecutor
from penguin.multi.scheduler import ChildScheduler
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.tool_manager import ToolManager


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_one_slot_can_service_a_nested_tree(monkeypatch, background):
    monkeypatch.setenv("PENGUIN_MAX_CONCURRENT_TASKS", "1")
    core = SimpleNamespace(create_sub_agent=lambda *a, **kw: None)
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    manager.set_core(core)
    entered = []

    async def run(agent_id, prompt, **kwargs):
        with execution_context_scope(
            ExecutionContext(agent_id=agent_id, session_id=agent_id)
        ):
            tree = agent_tree_for(core)
            stats = tree.executor.scheduler.stats()
            assert stats["running"] == 1
            assert stats["waiting"] == len(entered)
            entered.append(agent_id)
            if agent_id == "leaf":
                return {"assistant_response": "leaf evidence"}
            child = "middle" if agent_id == "outer" else "leaf"
            payload = json.loads(
                await manager._execute_spawn_sub_agent(
                    {"id": child, "initial_prompt": "work", "background": background}
                )
            )
            assert payload["parent"] == agent_id
            if background:
                waited = json.loads(await manager._execute_wait_for_agents({}))
                assert agent_id not in waited["waited_agent_ids"]
                assert waited["agent_status"][child]["state"] == "completed"
            else:
                assert payload["state"] == "completed"
            return {"assistant_response": child}

    core.run_agent_prompt_in_session = run
    with execution_context_scope(ExecutionContext(session_id="root")):
        receipt = await asyncio.wait_for(
            AgentAdmissionService(core).spawn(
                {
                    "id": "outer",
                    "initial_prompt": "start",
                }
            ),
            timeout=3,
        )
        tree = agent_tree_for(core)
        assert receipt.payload()["state"] == "completed"
        assert entered == ["outer", "middle", "leaf"]
        assert tree.runtimes["leaf"].depth == 3
        assert (
            tree.executor.get_status("leaf")["parent_task_id"]
            == tree.executor.get_status("middle")["task_id"]
        )
        assert tree.executor.scheduler.stats() == {
            "limit": 1,
            "available": 1,
            "queued": 0,
            "running": 0,
            "waiting": 0,
        }


@pytest.mark.asyncio
async def test_one_core_has_one_fifo_queue_across_sessions(monkeypatch):
    monkeypatch.setenv("PENGUIN_MAX_CONCURRENT_TASKS", "1")
    entered = []
    blocked = asyncio.Event()
    first = asyncio.Event()

    async def process(*, agent_id, **kwargs):
        entered.append(agent_id)
        if agent_id == "a":
            first.set()
            await blocked.wait()
        return {"assistant_response": agent_id}

    core = SimpleNamespace(process=process)
    left = agent_tree_for(core, root_session_id="left").executor
    right = agent_tree_for(core, root_session_id="right").executor
    assert left.scheduler is right.scheduler
    await left.spawn_agent("a", "one")
    await asyncio.wait_for(first.wait(), 2)
    await right.spawn_agent("b", "two")
    await left.spawn_agent("c", "three")
    await right.spawn_agent("d", "four")
    await asyncio.sleep(0)
    assert left.scheduler.stats()["queued"] == 3
    assert await left.cancel("c")
    assert left.scheduler.stats()["queued"] == 2
    blocked.set()
    await asyncio.wait_for(asyncio.gather(left.wait_for_all(), right.wait_for_all()), 3)
    assert entered == ["a", "b", "d"]
    assert right.scheduler.stats()["available"] == 1
    assert await shutdown_agent_trees(core) == 0


@pytest.mark.asyncio
async def test_cancel_between_slot_handoff_and_wakeup_preserves_capacity():
    scheduler = ChildScheduler(1)
    await scheduler.acquire()
    first = asyncio.create_task(scheduler.acquire())
    second = asyncio.create_task(scheduler.acquire())
    await asyncio.sleep(0)
    assert scheduler.stats()["queued"] == 2
    scheduler.release()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(second, 2)
    assert scheduler.stats()["running"] == 1
    scheduler.release()
    assert scheduler.stats()["available"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["wait_for", "wait_for_all", "wait_for_change"])
async def test_cancel_observer_never_cancels_the_observed_turn(method):
    started, release = asyncio.Event(), asyncio.Event()

    async def process(**kwargs):
        started.set()
        await release.wait()
        return "done"

    executor = AgentExecutor(SimpleNamespace(process=process), max_concurrent=1)
    await executor.spawn_agent("worker", "work")
    await asyncio.wait_for(started.wait(), 2)
    waiter = getattr(executor, method)
    observer = asyncio.create_task(
        waiter("worker" if method == "wait_for" else ["worker"])
    )
    await asyncio.sleep(0)
    observer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await observer
    assert executor.get_status("worker")["state"] == "running"
    release.set()
    assert await executor.wait_for("worker", timeout=2) == "done"


def test_zero_admission_slots_fail_before_queueing():
    with pytest.raises(ValueError, match="positive"):
        AgentExecutor(SimpleNamespace(), max_concurrent=0)


@pytest.mark.asyncio
async def test_nested_wait_timeout_is_immediate_and_next_step_rejoins_queue():
    timed_out, entered, release, next_step = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )

    def deliver(agent_id, conversation):
        next_step.set()
        raise RuntimeError("fake boundary")

    async def process(*, agent_id, **kwargs):
        if agent_id == "leaf":
            entered.set()
            await release.wait()
            return "leaf"
        await executor.spawn_agent("leaf", "inner")
        with pytest.raises(asyncio.TimeoutError):
            await executor.wait_for("leaf", timeout=0)
        timed_out.set()
        engine = SimpleNamespace(
            _resolve_components=lambda _: (None, None, None, None),
            agent_mailbox=SimpleNamespace(deliver=deliver),
        )
        with pytest.raises(RuntimeError, match="fake boundary"):
            await Engine._llm_step(engine, agent_id=agent_id)
        return "outer"

    executor = AgentExecutor(SimpleNamespace(process=process), max_concurrent=1)
    await executor.spawn_agent("outer", "outer")
    try:
        await asyncio.wait_for(asyncio.gather(entered.wait(), timed_out.wait()), 2)
        assert not next_step.is_set()
        assert executor.scheduler.stats()["queued"] == 1
        assert executor.get_status("leaf")["state"] == "running"
    finally:
        release.set()
    assert await executor.wait_for("outer", timeout=2) == "outer"
    assert next_step.is_set()
    assert executor.scheduler.stats()["available"] == 1
