"""Independent queued turns share one child's policy and one active lease."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.control import control_agent
from penguin.multi.controller import agent_tree_for, shutdown_agent_trees
from penguin.multi.executor import AgentTask
from penguin.multi.messaging import send_messages
from penguin.multi.outcomes import AgentState
from penguin.multi.records import AgentTaskRecord
from penguin.multi.spawn import AgentAdmissionService


async def _send(core: Any, key: str, **kwargs: Any) -> dict[str, Any]:
    response = await core.tool_manager.execute_tool_async(
        "send_message",
        {
            "target": "reader",
            "content": key,
            "mode": "follow_up",
            "delivery_id": key,
            **kwargs,
        },
    )
    result = json.loads(response)
    assert result["status"] == "ok", result
    return result["receipts"]["reader"]


@pytest.mark.asyncio
async def test_accepted_followups_are_fifo_with_independent_immutable_attempts(
    core: Any,
) -> None:
    spec = (await AgentAdmissionService(core).spawn({"id": "reader"})).spec
    tree = agent_tree_for(core)
    calls = []
    first_started = asyncio.Event()
    release = asyncio.Event()

    async def run(agent: str, prompt: str, **scope: Any) -> str:
        assert agent == "reader" and scope["session_id"] == spec.session_id
        calls.append(prompt)
        if prompt == "first":
            first_started.set()
            await release.wait()
        return "ok"

    core.run_agent_prompt_in_session.side_effect = run
    async with child_turn(core):
        first = await _send(core, "first")
        await asyncio.wait_for(first_started.wait(), 3)
        try:
            second = await _send(core, "second")
            third = await _send(core, "third")
            assert await _send(core, "second") == second
            ids = [entry["target_task_id"] for entry in (first, second, third)]
            records = [tree.executor.task_by_id(task_id) for task_id in ids]
            assert [row.state for row in tree.store.tasks()] == [
                "running",
                "queued",
                "queued",
            ]
            assert len(set(ids)) == 3 and calls == ["first"]
            assert tree.executor.pending_count == 2
            assert tree.executor.scheduler.stats()["running"] == 1
            stats = tree.executor.get_status("reader")["messaging"]
            assert stats["queued_messages"] == 2
            with pytest.raises(ValueError, match="busy"):
                await tree.executor.submit("reader", "not a follow-up")
        finally:
            release.set()
        await asyncio.wait_for(asyncio.gather(*(item.task for item in records)), 5)
        parent = aggregate_result({"status": "completed"})
    assert calls == ["first", "second", "third"]
    assert parent["child_aggregation"]["successful"] == ids
    assert [row.state for row in tree.store.tasks()] == ["completed"] * 3
    assert (await _send(core, "second"))["state"] == "processed"
    assert calls == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_cancel_pending_by_id_never_cancels_another_turn(core: Any) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def run(_agent: str, prompt: str, **_scope: Any) -> str:
        calls.append(prompt)
        started.set()
        await release.wait()
        return "ok"

    core.run_agent_prompt_in_session.side_effect = run
    original = await AgentAdmissionService(core).spawn(
        {"id": "reader", "background": True, "initial_prompt": "running"}
    )
    await asyncio.wait_for(started.wait(), 3)
    tree = agent_tree_for(core)
    try:
        cancel = await _send(core, "cancel")
        final = await _send(core, "final")
        task_id = cancel["target_task_id"]
        assert tree.store.request_cancel(tree.root_id, task_id)
        await tree.control_monitor.apply()
        assert tree.executor.task_by_id(task_id).state == AgentState.CANCELLED
        assert original.task.state == AgentState.RUNNING
        assert not await tree.executor.cancel_task(task_id)
        await control_agent(core, "pause_sub_agent", {"id": "reader"})
    finally:
        release.set()
        await original.task.task
    queued = tree.executor.task_by_id(final["target_task_id"])
    assert queued.state == AgentState.QUEUED
    rejected = await send_messages(
        core, {"target": "reader", "content": "forbidden", "mode": "follow_up"}
    )
    assert rejected["receipts"]["reader"]["reason"] == "recipient_paused"
    await control_agent(core, "resume_sub_agent", {"id": "reader"})
    await asyncio.wait_for(queued.task, 3)
    assert calls == ["running", "final"]


@pytest.mark.asyncio
async def test_shutdown_cancels_unstarted_work_without_replay(
    core: Any, core_factory: Any
) -> None:
    started = asyncio.Event()

    async def run(*_a: Any, **_kw: Any) -> str:
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    core.run_agent_prompt_in_session.side_effect = run
    await AgentAdmissionService(core).spawn({"id": "reader"})
    await _send(core, "first")
    await asyncio.wait_for(started.wait(), 3)
    queued = await _send(core, "never-run")
    tree = agent_tree_for(core)
    assert await shutdown_agent_trees(core) == 2
    assert core.run_agent_prompt_in_session.await_count == 1
    assert not tree.executor.pending_count
    restored = core_factory()
    fresh = agent_tree_for(restored)
    assert (
        fresh.executor.task_by_id(queued["target_task_id"]).state
        == AgentState.CANCELLED
    )
    assert fresh.executor.get_status("reader")["messaging"]["queued_messages"] == 0
    restored.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_admission_failure_rolls_back_receipt_and_coroutine(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await AgentAdmissionService(core).spawn({"id": "reader"})
    tree = agent_tree_for(core)
    original = tree.store.start_task

    def fail(*args: Any) -> None:
        original(*args)
        raise RuntimeError("simulated storage failure")

    monkeypatch.setattr(tree.store, "start_task", fail)
    result = await send_messages(
        core, {"target": "reader", "content": "x", "mode": "follow_up"}
    )
    assert result["failed"] == ["reader"]
    assert not tree.store.tasks()
    assert tree.executor.messaging_status("reader")["deliveries"] == []
    assert not tree.executor.pending_count
    core.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_delegate_busy_and_waiting_use_same_delivery_id(core: Any) -> None:
    from penguin.utils.parser import ActionExecutor, ActionType, CodeActAction

    await AgentAdmissionService(core).spawn({"id": "reader"})
    entered, release = asyncio.Event(), asyncio.Event()

    async def run(*_a: Any, **_kw: Any) -> dict[str, str]:
        entered.set()
        await release.wait()
        return {"assistant_response": "review complete"}

    core.run_agent_prompt_in_session.side_effect = run
    request = {
        "child": "reader",
        "content": "review",
        "background": True,
        "delivery_id": "once",
        "wait": True,
        "timeout": 0,
    }
    manager = core.tool_manager
    first = json.loads(await manager.execute_tool_async("delegate", request))
    assert first["status"] == "timeout" and first["wait_timed_out"]
    await asyncio.wait_for(entered.wait(), 3)
    try:
        busy = json.loads(
            await manager.execute_tool_async(
                "delegate", {**request, "delivery_id": "new"}
            )
        )
        assert busy["code"] == "agent_busy"
        assert busy["receipt"]["state"] == "rejected"
        another = await _send(core, "explicit")
    finally:
        release.set()
    parser = ActionExecutor(manager, core.project_manager)
    replay = json.loads(
        await parser.execute_action(
            CodeActAction(ActionType.DELEGATE, json.dumps({**request, "timeout": 3}))
        )
    )
    assert replay["status"] == "ok"
    assert replay["result"] == "review complete"
    assert replay["task_id"] == first["task_id"]
    task = agent_tree_for(core).executor.task_by_id(another["target_task_id"])
    if task.task:
        await task.task
    assert core.run_agent_prompt_in_session.await_count == 2
    missing = json.loads(
        await manager.execute_tool_async("delegate", {**request, "child": "unknown"})
    )
    assert missing["code"] == "invalid_delegation"
    assert core.run_agent_prompt_in_session.await_count == 2


@pytest.mark.asyncio
async def test_parent_cancellation_removes_queued_descendants_before_dispatch(
    core: Any,
) -> None:
    await AgentAdmissionService(core).spawn({"id": "reader"})
    started = asyncio.Event()
    ready = asyncio.Event()

    async def run(*_a: Any, **_kw: Any) -> str:
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    async def parent() -> None:
        async with child_turn(core):
            await _send(core, "active")
            await started.wait()
            await _send(core, "waiting")
            ready.set()
            await asyncio.Event().wait()

    core.run_agent_prompt_in_session.side_effect = run
    owner = asyncio.create_task(parent())
    await asyncio.wait_for(ready.wait(), 3)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    tree = agent_tree_for(core)
    assert [row.state for row in tree.store.tasks()] == ["cancelled", "cancelled"]
    assert not tree.executor.followups.records
    assert core.run_agent_prompt_in_session.await_count == 1


@pytest.mark.asyncio
async def test_expired_followup_never_reaches_provider(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await AgentAdmissionService(core).spawn({"id": "reader"})
    tree = agent_tree_for(core)
    with monkeypatch.context() as patch:
        patch.setattr("penguin.multi.inbox.time", SimpleNamespace(time=lambda: 120))
        receipt = await _send(core, "expired", expires_in=1)
        task = tree.executor.task_by_id(receipt["target_task_id"])
    await asyncio.gather(task.task, return_exceptions=True)
    assert task.state == AgentState.CANCELLED
    assert (
        tree.executor.messaging_status("reader")["deliveries"][0]["state"] == "expired"
    )
    core.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_expiry_behind_busy_child_is_settled_without_waiting_for_a_slot(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def run(*_args: Any, **_kwargs: Any) -> str:
        entered.set()
        await release.wait()
        return "ok"

    core.run_agent_prompt_in_session.side_effect = run
    await AgentAdmissionService(core).spawn({"id": "reader"})
    tree = agent_tree_for(core)
    active = await _send(core, "first")
    await asyncio.wait_for(entered.wait(), 3)
    first = tree.executor.task_by_id(active["target_task_id"])
    try:
        with monkeypatch.context() as patch:
            patch.setattr("penguin.multi.inbox.time", SimpleNamespace(time=lambda: 120))
            queued = await _send(core, "second", expires_in=1)
        await tree.control_monitor.apply()
        task = tree.executor.task_by_id(queued["target_task_id"])
        assert task.state == AgentState.CANCELLED
        assert first.state == AgentState.RUNNING
        assert tree.executor.get_stats()["queued_follow_ups"] == 0
        status = tree.executor.messaging_status("reader")["deliveries"][0]
        assert status["state"] == "expired" and status["reason"] == "expired"
    finally:
        release.set()
        await first.task
    assert core.run_agent_prompt_in_session.await_count == 1


@pytest.mark.asyncio
async def test_unstarted_attempt_is_never_overtaken_or_replayed_after_owner_death(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = (await AgentAdmissionService(core).spawn({"id": "reader"})).spec
    tree = agent_tree_for(core)
    task = AgentTask("reader", "unstarted", state=AgentState.QUEUED)
    tree.store.start_task(AgentTaskRecord.snapshot(task, spec), task.prompt)
    with pytest.raises(ValueError, match="busy"):
        await tree.executor.submit("reader", "overtake")
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda _: True)
    assert tree.store.settle_interrupted() == 1
    assert tree.store.settle_interrupted() == 0
    (saved,) = tree.store.tasks()
    assert saved.state == "cancelled"
    assert saved.outcome.error["code"] == "owner_exited_before_dispatch"
    assert saved.outcome.evidence_ref == f"agent-task:{task.task_id}"
    core.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_failed_settlement_retries_before_dispatching_next_turn(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await AgentAdmissionService(core).spawn({"id": "reader"})
    tree = agent_tree_for(core)
    original = tree.store.advance_task

    def fail_terminal(record: AgentTaskRecord, result: Any = None) -> bool:
        if record.outcome.terminal_outcome:
            raise OSError("simulated busy disk")
        return original(record, result)

    with monkeypatch.context() as patch:
        patch.setattr(tree.store, "advance_task", fail_terminal)
        first = await _send(core, "first")
        second = await _send(core, "second")
        current = tree.executor.task_by_id(first["target_task_id"])
        waiting = tree.executor.task_by_id(second["target_task_id"])
        await asyncio.wait_for(current.task, 3)
        await tree.control_monitor.apply()
        assert current.persistence_error
        assert waiting.state == AgentState.QUEUED
        assert core.run_agent_prompt_in_session.await_count == 1
    await tree.control_monitor.apply()
    await asyncio.wait_for(waiting.task, 3)
    assert not current.persistence_error
    assert [row.state for row in tree.store.tasks()] == ["completed", "completed"]
    assert core.run_agent_prompt_in_session.await_count == 2
