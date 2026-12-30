"""All engine entry points must account for owned and observed child attempts."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.engine import Engine, EngineSettings
from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.controller import agent_tree_for
from penguin.multi.observation import wait_for_agents
from penguin.multi.outcomes import AgentState
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope


@pytest.fixture
def engine(core, monkeypatch):
    manager = SimpleNamespace(conversation=SimpleNamespace(prepare_conversation=Mock()))
    engine = Engine(
        EngineSettings(streaming_default=False),
        manager,
        SimpleNamespace(),
        core.tool_manager,
        SimpleNamespace(),
    )
    monkeypatch.setattr(
        engine, "_resolve_agent", AsyncMock(return_value=("default", None))
    )
    monkeypatch.setattr(
        engine,
        "_resolve_components",
        lambda *_: (manager, None, core.tool_manager, None),
    )
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_response", "run_single_turn", "run_task"])
async def test_running_child_forces_partial_parent_and_snapshot_does_not_drift(
    core, engine, monkeypatch, entry
):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def work(*a, **kw):
        started.set()
        await finish.wait()
        return {"assistant_response": "eventual answer"}

    core.run_agent_prompt_in_session.side_effect = work
    service = AgentAdmissionService(core)

    async def parent(*a, **kw):
        await service.spawn(
            {"id": "child", "initial_prompt": "assignment", "background": True}
        )
        await asyncio.wait_for(started.wait(), 2)
        return {
            "status": "pending_review" if entry == "run_task" else "completed",
            "assistant_response": "all done",
            "finish_status": "done",
        }

    target = "_llm_step" if entry == "run_single_turn" else "_iteration_loop"
    monkeypatch.setattr(engine, target, parent)
    callback = AsyncMock()
    options = (
        {"on_completion": callback, "enable_events": False}
        if entry == "run_task"
        else {}
    )
    result = await getattr(engine, entry)("parent", **options)
    attempt = service.tree.executor.latest("child")
    assert result["partial"] and result["finish_status"] == "partial"
    if entry == "run_task":
        assert result["status"] == "pending_review"
        callback.assert_awaited_once_with(result)
    else:
        assert result["status"] == "partial"
    aggregation = result["child_aggregation"]
    assert not aggregation["complete"] and not aggregation["settled"]
    assert aggregation["running"] == [attempt.task_id]
    finish.set()
    await service.tree.executor.wait_for("child")
    assert attempt.state == AgentState.COMPLETED
    assert aggregation["children"][0]["state"] == "running"
    assert aggregate_result({"status": "completed"}) == {"status": "completed"}


@pytest.mark.asyncio
async def test_child_evidence_survives_parent_provider_failure(
    core, engine, monkeypatch
):
    error = {"category": "transport", "outcome_uncertain": True}
    core.run_agent_prompt_in_session.return_value = {
        "assistant_response": "private completed evidence",
        "usage": {"total_tokens": 31},
    }

    async def parent(*args):
        await AgentAdmissionService(core).spawn(
            {"id": "one", "initial_prompt": "private prompt"}
        )
        return {"status": "provider_error", "error": error, "assistant_response": ""}

    monkeypatch.setattr(engine, "_iteration_loop", parent)
    result = await engine.run_response("parent")
    assert result["status"] == "provider_error"
    assert result["error"] is error
    tree = agent_tree_for(core)
    task = tree.executor.latest("one")
    aggregation = result["child_aggregation"]
    assert aggregation["successful"] == [task.task_id]
    assert "private" not in json.dumps(result)
    child = aggregation["children"][0]
    assert child["usage"]["total_tokens"] == 31
    assert child["evidence_ref"] == "agent-task:" + task.task_id
    assert tree.store.evidence(tree.root_id, task.task_id)["assistant_response"] == (
        "private completed evidence"
    )


@pytest.mark.asyncio
async def test_observed_missing_and_failed_children_survive_partial_finish(core):
    service = AgentAdmissionService(core)
    core.run_agent_prompt_in_session.return_value = {
        "error": {"message": "private provider traceback"},
        "status": "provider_error",
    }
    receipt = await service.spawn({"id": "bad", "initial_prompt": "test"})
    async with child_turn(core):
        await wait_for_agents(service.tree.executor, {"ids": ["bad", "missing"]})
        await wait_for_agents(
            service.tree.executor, {"task_ids": [receipt.task.task_id]}
        )
        result = aggregate_result({"status": "completed"})
    assert result["status"] == "partial"
    aggregation = result["child_aggregation"]
    assert aggregation["failed"] == [receipt.task.task_id]
    assert aggregation["unavailable"] == ["missing"]
    assert len(aggregation["children"]) == 2
    assert "private" not in json.dumps(aggregation)


@pytest.mark.asyncio
async def test_cancelling_parent_cancels_new_children_but_only_observes_previous(core):
    service = AgentAdmissionService(core)
    ready = asyncio.Event()
    entered = asyncio.Event()

    async def work(agent_id, *args, **kwargs):
        if agent_id == "owned":
            entered.set()
        await asyncio.Event().wait()

    core.run_agent_prompt_in_session.side_effect = work
    previous = await service.spawn(
        {"id": "previous", "initial_prompt": "old", "background": True}
    )

    async def parent():
        async with child_turn(core):
            await service.spawn(
                {"id": "owned", "initial_prompt": "owned task", "background": True}
            )
            await entered.wait()
            ready.set()
            await wait_for_agents(service.tree.executor, {"ids": ["owned", "previous"]})

    run = asyncio.create_task(parent())
    await asyncio.wait_for(ready.wait(), 2)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert service.tree.executor.latest("owned").state == AgentState.CANCELLED
    assert previous.task.state == AgentState.RUNNING
    await service.tree.executor.cancel_task(previous.task.task_id)


@pytest.mark.asyncio
async def test_concurrent_roots_and_nested_runs_have_disjoint_aggregates(core):
    both = asyncio.Barrier(2)

    async def parent(agent_id):
        with execution_context_scope(
            ExecutionContext(session_id=agent_id, agent_id="default")
        ):
            async with child_turn(core):
                service = AgentAdmissionService(core)
                receipt = await service.spawn({"id": agent_id, "initial_prompt": "run"})
                await both.wait()
                async with child_turn(core):
                    nested = await service.spawn(
                        {
                            "id": agent_id + "-nested",
                            "parent": agent_id,
                            "initial_prompt": "nested",
                        }
                    )
                    inner = aggregate_result({"status": "completed"})
                outer = aggregate_result({"status": "completed"})
                assert inner["child_aggregation"]["successful"] == [nested.task.task_id]
                assert outer["child_aggregation"]["successful"] == [
                    receipt.task.task_id
                ]
                assert outer["status"] == "completed"

    await asyncio.gather(parent("a"), parent("b"))


@pytest.mark.asyncio
async def test_event_and_parent_reply_share_the_same_snapshot(
    core, engine, monkeypatch
):
    from penguin.utils.events import EventBus

    finish = asyncio.Event()
    published = []
    service = AgentAdmissionService(core)

    async def work(*args, **kwargs):
        await finish.wait()
        return {"assistant_response": "now finished"}

    async def deliver(event, data):
        published.append(data)
        finish.set()
        await service.tree.executor.wait_for("child")

    monkeypatch.setattr(
        EventBus, "get_instance", lambda: SimpleNamespace(publish=deliver)
    )
    core.run_agent_prompt_in_session.side_effect = work
    async with child_turn(core):
        receipt = await service.spawn(
            {"id": "child", "initial_prompt": "audit", "background": True}
        )
        await engine._publish_task_event(
            "COMPLETED", {"id": "audit"}, {"finish_status": "done"}
        )
        result = aggregate_result({"status": "pending_review", "finish_status": "done"})
    assert receipt.task.state == AgentState.COMPLETED
    assert published[0]["child_aggregation"] == result["child_aggregation"]
    assert result["child_aggregation"]["running"] == [receipt.task.task_id]
    assert published[0]["finish_status"] == result["finish_status"] == "partial"


@pytest.mark.asyncio
async def test_spawn_replay_contributes_existing_evidence_without_a_second_attempt(
    core,
):
    service = AgentAdmissionService(core)
    request = {"id": "child", "initial_prompt": "work", "request_id": "retry"}
    initial = await service.spawn(request)
    async with child_turn(core):
        retry = await service.spawn(request)
        result = aggregate_result({"status": "completed"})
    assert retry.replayed
    assert result["child_aggregation"]["successful"] == [initial.task.task_id]
    core.run_agent_prompt_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_publication_has_no_phantom_child(core, monkeypatch):
    service = AgentAdmissionService(core)
    original = service.tree.executor.register

    def fail(task):
        original(task)
        raise ValueError("post-registration fault")

    monkeypatch.setattr(service.tree.executor, "register", fail)
    async with child_turn(core):
        with pytest.raises(ValueError, match="post-registration"):
            await service.spawn({"id": "bad", "initial_prompt": "test"})
        assert aggregate_result({"status": "completed"}) == {"status": "completed"}
