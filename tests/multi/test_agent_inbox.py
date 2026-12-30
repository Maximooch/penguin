"""Scoped inbox state transitions and notification durability."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.multi.controller import agent_tree_for
from penguin.multi.executor import AgentTask
from penguin.multi.inbox import AgentInbox
from penguin.multi.outcomes import AgentState
from penguin.multi.records import AgentTaskRecord
from penguin.multi.spawn import AgentAdmissionService
from penguin.multi.store import AgentStore

if TYPE_CHECKING:
    from pathlib import Path

_SENDER = {"owner": "root:default", "sender": "default", "source_task_id": None}
_ROOT = "parent-chat"


@pytest.mark.asyncio
async def test_competing_delivery_retries_conflict_and_preserve_fifo_after_restart(
    core: Any, tmp_path: Path
) -> None:
    spec = (await AgentAdmissionService(core).spawn({"id": "worker"})).spec
    box = AgentInbox(AgentStore(tmp_path), _ROOT, spec.runtime_id)

    def send() -> Any:
        return box.accept(spec, **_SENDER, content="first secret", delivery_id="one")

    first, replay = await asyncio.gather(
        asyncio.to_thread(send), asyncio.to_thread(send)
    )
    assert first == replay and first.state == "accepted"
    assert "secret" not in repr(first.to_dict())
    second = box.accept(spec, **_SENDER, content="second", delivery_id="two")
    with pytest.raises(ValueError, match="Conflicting"):
        box.accept(spec, **_SENDER, content="new", delivery_id="one")
    with pytest.raises(ValueError, match="Conflicting"):
        box.accept(
            spec, **_SENDER, content="second", mode="follow_up", delivery_id="two"
        )
    restored = AgentInbox(AgentStore(tmp_path), _ROOT, spec.runtime_id)
    assert restored.pending(spec.session_id, "task") == [
        (first, "first secret"),
        (second, "second"),
    ]
    assert not restored.pending("other", "task")
    assert not AgentInbox(box.store, "elsewhere", spec.runtime_id).history()
    assert not AgentInbox(box.store, _ROOT, "another").delivered(
        first.message_id, "task"
    )
    assert restored.delivered(first.message_id, "task")
    assert not restored.delivered(first.message_id, "task")
    assert restored.processed([first.message_id], "stale") == 0
    assert restored.processed([first.message_id, second.message_id], "task") == 1
    assert restored.processed([first.message_id], "task") == 0
    assert send().state == "processed"
    assert [msg.state for msg in restored.history()] == ["accepted", "processed"]


@pytest.mark.asyncio
async def test_steer_targets_a_running_attempt_and_expires_without_reassignment(
    core: Any,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def run(*_a: Any, **_kw: Any) -> dict[str, str]:
        started.set()
        await release.wait()
        return {"assistant_response": "secret answer"}

    core.run_agent_prompt_in_session.side_effect = run
    service = AgentAdmissionService(core)
    spec = (await service.spawn({"id": "worker"})).spec
    tree = agent_tree_for(core)
    box = AgentInbox(tree.store, tree.root_id, spec.runtime_id)
    rejected = box.accept(spec, **_SENDER, content="idle", mode="steer")
    assert rejected.state == "rejected" and rejected.reason == "task_not_running"
    task = await tree.executor.submit("worker", "task")
    try:
        await asyncio.wait_for(started.wait(), 2)
        steer = box.accept(
            spec, **_SENDER, content="live", mode="steer", delivery_id="bound"
        )
        assert steer.target_task_id == task.task_id
        assert not box.pending(spec.session_id, "stale")
        assert box.pending(spec.session_id, task.task_id) == [(steer, "live")]
        invalid = box.accept(
            spec, **_SENDER, content="wrong", mode="steer", target_task_id="wrong"
        )
        assert invalid.state == "rejected"
    finally:
        release.set()
        await task.task
    assert not box.pending(spec.session_id, task.task_id)
    assert (
        box.accept(
            spec, **_SENDER, content="live", mode="steer", delivery_id="bound"
        ).state
        == "expired"
    )
    notices = AgentInbox(tree.store, tree.root_id, "root:default")
    (notice,) = notices.history()
    assert notice.source_task_id == task.task_id
    assert notice.kind == "completion" and notice.session_id == tree.root_id
    assert not tree.store.advance_task(AgentTaskRecord.snapshot(task, spec))
    assert notices.history() == [notice]
    assert "secret" not in repr(notices.pending(tree.root_id, None))


@pytest.mark.asyncio
async def test_expiry_paused_admission_and_name_reuse(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.multi.control import control_agent

    service = AgentAdmissionService(core)
    spec = (await service.spawn({"id": "worker"})).spec
    tree = agent_tree_for(core)
    box = AgentInbox(tree.store, tree.root_id, spec.runtime_id)
    with monkeypatch.context() as patch:
        from types import SimpleNamespace

        patch.setattr("penguin.multi.inbox.time", SimpleNamespace(time=lambda: 50))
        notice = box.accept(spec, **_SENDER, content="expire", expires_in=2)
        assert notice.expires_at == 52
    assert box.history()[0].state == "expired"
    tree.executor.pause(spec.agent_id)
    assert (
        box.accept(spec, **_SENDER, content="cannot run", mode="follow_up").reason
        == "recipient_paused"
    )
    pending = box.accept(spec, **_SENDER, content="queue")
    await control_agent(core, "delete_sub_agent", {"id": spec.agent_id})
    assert box.history()[0].reason == "recipient_deleted"
    assert not box.delivered(pending.message_id, "new")
    assert box.accept(spec, **_SENDER, content="after deletion").state == "rejected"
    fresh = (await service.spawn({"id": "worker"})).spec
    assert fresh.runtime_id != spec.runtime_id
    assert not AgentInbox(tree.store, tree.root_id, fresh.runtime_id).history()


@pytest.mark.asyncio
async def test_late_and_interrupted_children_never_attach_to_a_new_parent_attempt(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = AgentAdmissionService(core)
    parent = (await service.spawn({"id": "parent"})).spec
    child = (await service.spawn({"id": "leaf", "parent": "parent"})).spec
    tree = agent_tree_for(core)
    inbox = AgentInbox(tree.store, _ROOT, parent.runtime_id)
    outer = AgentTask("parent", "parent")
    tree.store.start_task(AgentTaskRecord.snapshot(outer, parent), outer.prompt)
    inner = AgentTask("leaf", "child", ancestors=(outer.task_id,))
    tree.store.start_task(AgentTaskRecord.snapshot(inner, child), inner.prompt)
    outer.state = AgentState.COMPLETED
    assert tree.store.advance_task(AgentTaskRecord.snapshot(outer, parent))
    newer = AgentTask("parent", "new")
    new_record = AgentTaskRecord.snapshot(newer, parent)
    tree.store.start_task(replace(new_record, process_owner=None), newer.prompt)
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda _: True)
    assert tree.store.settle_interrupted() == 1
    assert tree.store.settle_interrupted() == 0
    (notice,) = inbox.history()
    assert notice.target_task_id == outer.task_id
    assert notice.source_task_id == inner.task_id
    assert notice.state == "expired"
    assert not inbox.pending(parent.session_id, newer.task_id)
