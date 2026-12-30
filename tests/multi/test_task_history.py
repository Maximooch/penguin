"""Typed outcomes, durable turn evidence and stale-observer contracts."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from penguin.multi.controller import agent_tree_for
from penguin.multi.executor import AgentExecutor
from penguin.multi.observation import agent_status, wait_for_agents
from penguin.multi.outcomes import (
    ChildExecutionOutcome,
    ParentAggregation,
    classify_agent_result,
)
from penguin.multi.spawn import AgentAdmissionService
from penguin.multi.store import AgentStore


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"status": "completed"}, "completed"),
        ({"assistant_response": "complete"}, "completed"),
        ({"status": "pending_review", "finish_status": "done"}, "completed"),
        ({"status": "failed"}, "failed"),
        ({"status": "provider_error", "error": {"category": "auth"}}, "failed"),
        ({"status": "provider_recoverable_error"}, "failed"),
        ({"status": "aborted"}, "aborted"),
        ({"aborted": True}, "aborted"),
        ({"status": "canceled"}, "cancelled"),
        ({"status": "timed_out"}, "timed_out"),
        ({"status": "running", "assistant_response": "partial"}, "unknown"),
        ({"status": "pending_review", "finish_status": "partial"}, "unknown"),
        ({"status": "pending_review", "finish_status": "blocked"}, "failed"),
        ({"status": "outcome_uncertain"}, "unknown"),
        ({"status": "provider_error", "error": {"outcome_uncertain": True}}, "unknown"),
        ({"lifecycle_status": "disconnected"}, "unknown"),
        (None, "unknown"),
        ({}, "unknown"),
        (asyncio.CancelledError(), "cancelled"),
        (TimeoutError(), "timed_out"),
        (ConnectionResetError(), "unknown"),
        (RuntimeError(), "failed"),
    ],
)
def test_terminal_classifier_distinguishes_non_success(result, expected):
    outcome = classify_agent_result(result)
    assert outcome.state.terminal
    assert outcome.state.value == expected


@pytest.mark.asyncio
async def test_history_survives_follow_up_without_reusing_task_identity(core, tmp_path):
    first_result = {
        "assistant_response": "evidence" * 4000,
        "usage": {"input_tokens": 12, "total_tokens": 15, "other": "private"},
    }
    second_result = {
        "status": "provider_recoverable_error",
        "error": {
            "diagnostic_id": "llm_0123456789",
            "message": "private provider data",
        },
    }
    core.run_agent_prompt_in_session.side_effect = [first_result, second_result]
    receipt = await AgentAdmissionService(core).spawn(
        {"id": "child", "initial_prompt": "first"}
    )
    first = receipt.task
    with pytest.raises(AttributeError):
        first.task_id = "other"
    tree = agent_tree_for(core)
    executor = tree.executor
    store = AgentStore(tmp_path)
    initial = store.tasks("parent-chat")[0]
    assert initial.task_id == first.task_id
    assert initial.outcome.usage == {"input_tokens": 12, "total_tokens": 15}
    assert len(initial.outcome.summary) == 1400
    assert initial.outcome.evidence_ref == "agent-task:" + first.task_id
    assert "first" not in json.dumps(initial.to_dict())
    assert store.task_prompt(initial.runtime_id, initial.task_id) == "first"
    second = await executor.submit("child", "follow up")
    await executor.wait_for("child")
    historical = executor.task_by_id(first.task_id)
    assert historical.task is None and historical.raw_result is None
    assert ChildExecutionOutcome.observe(historical) == initial.outcome
    assert second.task_id not in {first.task_id, "child", initial.runtime_id}
    assert [item.state for item in store.tasks("parent-chat")] == [
        "completed",
        "failed",
    ]
    assert store.evidence("parent-chat", first.task_id) == first_result
    page = agent_status(
        executor,
        {
            "task_id": first.task_id,
            "include_result": True,
            "result_offset": 4000,
        },
    )["agent"]
    assert page["result"] == first_result["assistant_response"][4000:8000]
    assert page["next_offset"] == 8000
    assert not store.advance_task(initial, result="stale callback")
    assert store.evidence("parent-chat", first.task_id) == first_result
    with pytest.raises(ValueError, match="Unknown task"):
        store.evidence("other-root", first.task_id)
    assert agent_status(executor, {"id": "child"})["agent"]["task_id"] == second.task_id
    result = await wait_for_agents(
        executor, {"task_ids": [first.task_id, second.task_id, "missing"]}
    )
    assert result["aggregation"]["successful"] == [first.task_id]
    assert result["aggregation"]["failed"] == [second.task_id]
    assert result["aggregation"]["unavailable"] == ["missing"]
    assert not result["aggregation"]["complete"]
    assert "private provider data" not in json.dumps(result)
    assert result["agent_status"][second.task_id]["error"] == {
        "code": "failed",
        "diagnostic_id": "llm_0123456789",
        "retryable": True,
    }
    public = ParentAggregation.collect([ChildExecutionOutcome.observe(first)]).to_dict(
        public=True
    )
    assert "evidenceevidence" not in json.dumps(public)


@pytest.mark.asyncio
async def test_wait_binds_to_the_selected_attempt_and_cannot_follow_a_replacement(
    core, monkeypatch
):
    release = asyncio.Event()
    observed = asyncio.Event()

    async def run(agent_id, prompt, **kwargs):
        await release.wait()
        return {"assistant_response": prompt}

    core.run_agent_prompt_in_session = run
    receipt = await AgentAdmissionService(core).spawn(
        {
            "id": "child",
            "initial_prompt": "original",
            "background": True,
        }
    )
    executor = agent_tree_for(core).executor
    original_wait = executor.wait_for_records

    async def replace(records, *, timeout):
        observed.set()
        await original_wait(records, timeout=timeout)
        await executor.submit("child", "other")

    monkeypatch.setattr(executor, "wait_for_records", replace)
    waiting = asyncio.create_task(wait_for_agents(executor, {"ids": ["child"]}))
    await asyncio.wait_for(observed.wait(), 2)
    release.set()
    result = await asyncio.wait_for(waiting, 2)
    assert result["waited_task_ids"] == [receipt.task.task_id]
    assert result["results"]["child"] == "original"
    await executor.wait_for("child")
    assert executor.latest("child").task_id != receipt.task.task_id
    assert not await executor.cancel_task(receipt.task.task_id)


@pytest.mark.asyncio
async def test_wait_deadline_does_not_settle_the_execution(core):
    started = asyncio.Event()

    async def run(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    core.run_agent_prompt_in_session = run
    tree = agent_tree_for(core)
    core.create_sub_agent("child", parent_agent_id="default", share_session=False)
    record = await tree.executor.submit("child", "work", execution_timeout=0.08)
    await asyncio.wait_for(started.wait(), 2)
    waiting = await wait_for_agents(tree.executor, {"ids": ["child"], "timeout": 0})
    assert waiting["wait_timed_out"] and waiting["aggregation"]["running"] == [
        record.task_id
    ]
    assert tree.store.tasks(tree.root_id)[0].state == "running"
    final = await asyncio.wait_for(
        wait_for_agents(tree.executor, {"ids": ["child"]}), 2
    )
    assert not final["wait_timed_out"]
    assert final["aggregation"]["failed"] == [record.task_id]
    assert tree.store.tasks(tree.root_id)[0].state == "timed_out"


@pytest.mark.asyncio
async def test_initial_task_and_runtime_commit_together(core, monkeypatch):
    tree = agent_tree_for(core)
    original = tree.store.start_task

    def fail(record, prompt):
        original(record, prompt)
        # Another reader cannot observe either half of the transaction.
        external = AgentStore(core.conversation_manager.workspace_path)
        assert external.runtimes(tree.root_id) == []
        assert external.tasks(tree.root_id) == []
        raise OSError("commit failed")

    monkeypatch.setattr(tree.store, "start_task", fail)
    with pytest.raises(OSError, match="commit failed"):
        await AgentAdmissionService(core).spawn(
            {"id": "child", "initial_prompt": "first"}
        )
    assert tree.store.runtimes() == []
    assert tree.store.tasks() == []
    assert tree.executor.get_all_status() == {}
    assert core.conversation_manager.list_agents() == ["default"]


@pytest.mark.asyncio
async def test_cancellation_cascades_and_public_errors_are_sanitized(caplog):
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def process(*, agent_id, **kwargs):
        if agent_id == "bad":
            raise RuntimeError("secret-token-not-for-the-log")
        if agent_id == "leaf":
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        await executor.submit("leaf", "do work")
        await executor.wait_for("leaf")

    executor = AgentExecutor(SimpleNamespace(process=process), max_concurrent=1)
    parent = await executor.submit("parent", "delegate")
    await asyncio.wait_for(entered.wait(), 2)
    assert await executor.cancel_task(parent.task_id)
    assert stopped.is_set()
    assert not await executor.cancel_task(parent.task_id)
    assert all(
        item["state"] == "cancelled" for item in executor.get_all_status().values()
    )
    await executor.submit("bad", "secret-prompt")
    result = await wait_for_agents(executor, {"ids": ["bad"]})
    assert "secret" not in json.dumps(result)
    assert "secret" not in caplog.text
    assert executor.scheduler.stats()["available"] == 1
