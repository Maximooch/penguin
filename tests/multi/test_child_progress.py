"""Committed-only child progress under nested observation and crash recovery."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from penguin.multi.controller import agent_tree_for
from penguin.multi.executor import AgentTask
from penguin.multi.progress import child_feed_scope, read_progress
from penguin.multi.records import AgentTaskRecord
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope

_ROOT = "parent-chat"


@pytest.mark.asyncio
async def test_single_slot_nested_statuses_keep_parent_and_attempt_identity(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_MAX_CONCURRENT_TASKS", "1")
    tree = agent_tree_for(core)
    service = AgentAdmissionService(core)

    async def run(agent: str, _prompt: str, **options: Any) -> dict[str, Any]:
        if agent == "outer":
            with execution_context_scope(
                ExecutionContext(agent_id=agent, session_id=options["session_id"])
            ):
                receipt = await service.spawn(
                    {"id": "leaf", "initial_prompt": "private assignment"}
                )
                assert receipt.task.state.value == "completed"
        return {"assistant_response": "private answer", "usage": {"total_tokens": 42}}

    core.run_agent_prompt_in_session.side_effect = run
    with child_feed_scope(_ROOT, "receipt") as feed:
        outer = await asyncio.wait_for(
            service.spawn({"id": "outer", "initial_prompt": "private"}), 5
        )
    first = read_progress(tree.store, _ROOT, "receipt", limit=3)
    assert first.more and not first.active
    rest = read_progress(tree.store, _ROOT, "receipt", first.events[-1]["id"])
    assert not rest.active and not rest.more
    events = first.events + rest.events
    assert events == read_progress(tree.store, _ROOT, "receipt").events
    assert len({event["id"] for event in events}) == len(events)
    assert {event["provider_execution_id"] for event in events} == {
        feed.provider_execution_id
    }
    leaf = tree.executor.latest("leaf")
    for task, parent, phases in (
        (
            outer.task,
            feed.parent_execution_id,
            ["announced", "queued", "running", "waiting", "checkpoint", "terminal"],
        ),
        (leaf, outer.task.task_id, ["announced", "queued", "running", "terminal"]),
    ):
        own = [event for event in events if event["child_execution_id"] == task.task_id]
        assert [event["type"] for event in own] == [
            "task.child." + phase for phase in phases
        ]
        assert {event["parent_execution_id"] for event in own} == {parent}
        assert own[-1]["outcome"]["usage"] == {"total_tokens": 42}
        assert own[-1]["outcome"]["evidence_ref"] == "agent-task:" + task.task_id
    assert "private" not in json.dumps(events)
    with tree.store.transaction() as db:
        rows = [dict(row) for row in db.execute("SELECT * FROM agent_progress")]
    assert "private" not in repr(rows)


@pytest.mark.asyncio
async def test_rollback_and_recovery_follow_original_receipt_only(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = agent_tree_for(core)
    receipt = await AgentAdmissionService(core).spawn({"id": "worker"})
    task = AgentTask("worker", "private")
    record = AgentTaskRecord.snapshot(task, receipt.spec)
    with child_feed_scope(_ROOT, "original"):
        with pytest.raises(RuntimeError, match="abort"), tree.store.transaction():
            tree.store.start_task(record, task.prompt)
            raise RuntimeError("abort")
        assert not read_progress(tree.store, _ROOT, "original").events
        tree.store.start_task(record, task.prompt)
    pending = read_progress(tree.store, _ROOT, "original")
    assert pending.active
    assert len(pending.events) == 2
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda _: True)
    with child_feed_scope(_ROOT, "other"):
        assert tree.store.settle_interrupted() == 1
        assert tree.store.settle_interrupted() == 0
        assert not tree.store.advance_task(record)
    assert not read_progress(tree.store, _ROOT, "other").events
    assert not read_progress(tree.store, "other-root", "original").events
    after = pending.events[-1]["id"]
    for root, fingerprint in [("other-root", "original"), (_ROOT, "other")]:
        with pytest.raises(LookupError):
            read_progress(tree.store, root, fingerprint, after)
    final = read_progress(tree.store, _ROOT, "original", after)
    assert not final.active
    (event,) = final.events
    assert event["type"] == "task.child.uncertain"
    assert event["outcome"]["lifecycle"] == "outcome_uncertain"
    assert not read_progress(tree.store, _ROOT, "original", event["id"]).events


@pytest.mark.asyncio
async def test_unrelated_task_metadata_cannot_publish_to_a_receipt(core: Any) -> None:
    service = AgentAdmissionService(core)
    tree = agent_tree_for(core)
    with child_feed_scope("different", "secret"):
        await service.spawn({"id": "unrelated", "initial_prompt": "first"})
    await tree.executor.spawn_agent(
        "unrelated",
        "second",
        metadata={"receipt": "secret", "provider_execution_id": "forged"},
    )
    await tree.executor.wait_for("unrelated")
    assert not read_progress(tree.store, _ROOT, "secret").events
    assert not read_progress(tree.store, "different", "secret").events
