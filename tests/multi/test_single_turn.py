"""An isolated coordinator turn never becomes an interactive agent."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from penguin.core_runtime.conversation_gate import resolved_turn
from penguin.multi.control import control_agent
from penguin.multi.controller import (
    agent_tree_for,
    check_single_turn_owner,
    shutdown_agent_trees,
)
from penguin.multi.inbox import AgentInbox
from penguin.multi.spawn import AgentAdmissionService

_REQUEST = {
    "id": "reader",
    "initial_prompt": "private assignment",
    "request_id": "durable-approval",
    "context_policy": "task",
    "default_tools": [],
}


@pytest.mark.asyncio
async def test_single_turn_requires_trusted_admission_and_exact_task(core: Any) -> None:
    service = AgentAdmissionService(core)
    with pytest.raises(ValueError, match="Unknown"):
        await service.spawn({**_REQUEST, "single_turn": True})
    for removed in ("initial_prompt", "request_id", "context_policy", "default_tools"):
        with pytest.raises(ValueError, match="bounded"):
            service.admit_once({k: v for k, v in _REQUEST.items() if k != removed})

    async def respond(agent: str, prompt: str, **scope: Any) -> dict[str, str]:
        check_single_turn_owner(core, agent, scope["session_id"])
        with pytest.raises(ValueError, match="assigned"):
            check_single_turn_owner(core, agent, "unrelated")
        return {"assistant_response": "private evidence"}

    core.run_agent_prompt_in_session.side_effect = respond
    first = service.admit_once(_REQUEST)
    spec = first.spec
    task = first.task
    assert spec.single_turn and spec.initial_task_id == task.task_id
    await asyncio.sleep(0)
    assert not task.ready.is_set()
    core.run_agent_prompt_in_session.assert_not_called()
    for agent, session in (
        ("reader", spec.session_id),
        ("default", spec.session_id),
        ("reader", "different"),
    ):
        with pytest.raises(ValueError, match="assigned"):
            async with resolved_turn(core, agent, session, None, log=None):
                pytest.fail("A different turn entered the private conversation")
    with pytest.raises(ValueError, match="cannot create"):
        await service.spawn({"id": "child", "parent": "reader"})
    with pytest.raises(ValueError, match="Conflicting"):
        await service.spawn(_REQUEST)
    task.ready.set()
    await service.tree.executor.wait_for_records([task])
    assert task.state.value == "completed"
    with pytest.raises(ValueError, match="single-turn"):
        await control_agent(core, "restart_agent_task", {"task_id": task.task_id})
    with pytest.raises(ValueError, match="single-turn"):
        await service.tree.executor.submit("reader", "other")
    store = service.tree.store
    [record] = store.tasks()
    with pytest.raises(ValueError, match="no longer registered"):
        store.start_task(replace(record, task_id="other"), "other")
    assert not AgentInbox(store, service.tree.root_id, "root:default").history()
    core.run_agent_prompt_in_session.assert_awaited_once()
    await shutdown_agent_trees(core)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["message", "follow_up", "steer"])
async def test_single_turn_declines_external_steering_even_for_stale_spec(
    core: Any, mode: str
) -> None:
    service = AgentAdmissionService(core)
    receipt = service.admit_once(_REQUEST)
    spec = receipt.spec
    box = AgentInbox(service.tree.store, spec.root_session_id, spec.runtime_id)
    delivery = box.accept(
        replace(spec, single_turn=False),
        owner="root:default",
        sender="default",
        source_task_id=None,
        content="unreviewed instructions",
        mode=mode,
    )
    assert delivery.state == "rejected" and delivery.reason == "single_turn"
    assert not box.pending(spec.session_id, receipt.task.task_id)
    await shutdown_agent_trees(core)
    core.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_restart_retires_dead_single_turn_without_replay_or_loss_of_history(
    core: Any, core_factory: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AgentAdmissionService(core)
    receipt = service.admit_once(_REQUEST)
    store = service.tree.store
    [running] = store.tasks()
    # Recreate the persisted pre-crash state without leaving a live task.
    await shutdown_agent_trees(core)
    import json

    with store.transaction() as db:
        db.execute(
            "UPDATE agent_tasks SET state=?, record=? WHERE task=?",
            (running.state, json.dumps(running.to_dict()), running.task_id),
        )
    other = core_factory()
    with pytest.raises(ValueError, match="live or unconfirmed"):
        agent_tree_for(other)
    assert store.runtimes() == [receipt.spec]
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda _: True)
    restored = agent_tree_for(other)
    assert not restored.runtimes and not store.runtimes()
    [attempt] = store.tasks()
    assert attempt.task_id == running.task_id and attempt.state == "unknown"
    assert not AgentInbox(store, restored.root_id, "root:default").history()
    assert "reader" not in other.conversation_manager.agent_sessions
    other.run_agent_prompt_in_session.assert_not_called()
    await shutdown_agent_trees(other)
