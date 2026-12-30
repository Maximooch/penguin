"""Model boundaries, real native/XML messaging and isolated recipients."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from penguin.multi.aggregation import child_turn
from penguin.multi.controller import agent_tree_for, shutdown_agent_trees
from penguin.multi.inbox import AgentInbox
from penguin.multi.mailbox import AgentMailbox
from penguin.multi.messaging import send_messages
from penguin.multi.observation import agent_status
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.utils.parser import ActionExecutor, ActionType, CodeActAction


def _manager(session_id: str) -> Any:
    session = SimpleNamespace(id=session_id, messages=[])

    def add_message(**data: Any) -> None:
        session.messages.append(SimpleNamespace(**data))

    return SimpleNamespace(
        conversation=SimpleNamespace(session=session, add_message=add_message),
        save=Mock(return_value=True),
    )


@pytest.mark.asyncio
async def test_native_xml_retries_share_receipt_and_pending_mail_survives_restart(
    core: Any, core_factory: Any
) -> None:
    spec = (await AgentAdmissionService(core).spawn({"id": "reader"})).spec
    request = {"target": "reader", "content": "private note", "delivery_id": "same"}
    manager = core.tool_manager
    first = json.loads(await manager.execute_tool_async("send_message", request))
    parser = ActionExecutor(manager, core.project_manager)
    again = json.loads(
        await parser.execute_action(
            CodeActAction(ActionType.SEND_MESSAGE, json.dumps(request))
        )
    )
    assert first == again
    receipt = first["receipts"]["reader"]
    assert receipt["state"] == "accepted" and receipt["sender"] == "default"
    assert receipt["message_id"] == first["message_ids"]["reader"]
    assert receipt["session_id"] == spec.session_id
    assert "private note" not in repr(receipt)
    conflict = await send_messages(core, {**request, "content": "different"})
    assert conflict["receipts"]["reader"]["state"] == "rejected"
    await shutdown_agent_trees(core)
    restored = core_factory()
    tree = agent_tree_for(restored)
    status = agent_status(tree.executor, {"id": "reader"})["agent"]
    assert status["state"] == "idle"
    assert status["messaging"]["queued_messages"] == 1
    assert status["messaging"]["deliveries"] == [receipt]
    mailbox = AgentMailbox()
    cm = _manager(spec.session_id)

    async def step(*_a: Any, **_kw: Any) -> str:
        mailbox.deliver("reader", cm)
        assert cm.conversation.session.messages[0].content == "private note"
        status = tree.executor.get_status("reader")["messaging"]
        assert status["deliveries"][0]["state"] == "delivered"
        mailbox.note_progress("reader", spec.session_id, "step_completed")
        return "done"

    restored.run_agent_prompt_in_session.side_effect = step
    task = await tree.executor.submit("reader", "continue")
    await task.task
    assert task.state.value == "completed"
    result = await send_messages(restored, request)
    final = result["receipts"]["reader"]
    assert final["state"] == "processed" and final["target_task_id"] == task.task_id
    assert final["accepted_at"] <= final["delivered_at"] <= final["processed_at"]


@pytest.mark.asyncio
async def test_steer_persists_at_safe_boundary_and_retries_save_without_duplicates(
    core: Any,
) -> None:
    spec = (await AgentAdmissionService(core).spawn({"id": "reader"})).spec
    tree = agent_tree_for(core)
    cm = _manager(spec.session_id)
    cm.save.side_effect = [False, True, True]
    mailbox = AgentMailbox()
    inbox = AgentInbox(tree.store, tree.root_id, spec.runtime_id)
    boundary = asyncio.Event()
    resume = asyncio.Event()

    async def step(*_a: Any, **_kw: Any) -> str:
        mailbox.deliver("reader", cm)
        boundary.set()
        await resume.wait()
        assert not cm.conversation.session.messages
        assert mailbox.has_pending("reader", spec.session_id)
        mailbox.deliver("reader", _manager("another-session"))
        assert inbox.history()[0].state == "accepted"
        with pytest.raises(RuntimeError, match="Unable to save"):
            mailbox.deliver("reader", cm)
        assert inbox.history()[0].state == "accepted"
        mailbox.deliver("reader", cm)
        assert inbox.history()[0].state == "delivered"
        assert len(cm.conversation.session.messages) == 1
        mailbox.note_progress("reader", spec.session_id, "step_completed")
        assert inbox.history()[0].state == "processed"
        return "done"

    core.run_agent_prompt_in_session.side_effect = step
    task = await tree.executor.submit("reader", "inspect")
    try:
        await asyncio.wait_for(boundary.wait(), 3)
        request = {"target": "reader", "content": "change focus", "mode": "steer"}
        rejected = await send_messages(core, {**request, "target_task_id": "other"})
        assert rejected["receipts"]["reader"]["reason"] == "task_not_running"
        accepted = await send_messages(
            core, {**request, "target_task_id": task.task_id}
        )
        assert accepted["receipts"]["reader"]["target_task_id"] == task.task_id
    finally:
        resume.set()
        await task.task
    assert task.state.value == "completed", task.error
    assert not mailbox.has_pending("reader", spec.session_id)


@pytest.mark.asyncio
async def test_parent_completion_delivered_once_and_never_to_a_later_turn(
    core: Any,
) -> None:
    service = AgentAdmissionService(core)
    tree = agent_tree_for(core)
    mailbox = AgentMailbox()
    root = _manager(tree.root_id)
    root_inbox = AgentInbox(tree.store, tree.root_id, "root:default")
    async with child_turn(core):
        first = await service.spawn({"id": "one", "initial_prompt": "private prompt"})
        assert not mailbox.has_pending("default", tree.root_id)
        mailbox.deliver("default", root)
        mailbox.deliver("default", root)
        (notice,) = root.conversation.session.messages
        assert notice.metadata["source_task_id"] == first.task.task_id
        assert notice.metadata["delivery_kind"] == "completion"
        assert "private" not in notice.content
        assert root_inbox.history()[0].state == "delivered"
        mailbox.note_progress("default", tree.root_id, "step_completed")
        assert root_inbox.history()[0].state == "processed"
        await service.spawn({"id": "two", "initial_prompt": "second"})
    async with child_turn(core):
        mailbox.deliver("default", root)
        assert len(root.conversation.session.messages) == 1
    assert len(root_inbox.history()) == 2


@pytest.mark.asyncio
async def test_wrong_root_and_unregistered_recipients_cannot_fall_back_to_bus(
    core: Any,
) -> None:
    await AgentAdmissionService(core).spawn({"id": "owner"})
    tree = agent_tree_for(core)
    with execution_context_scope(ExecutionContext(session_id="unrelated")):
        result = await send_messages(
            core, {"targets": ["owner", "missing"], "content": "x"}
        )
    assert result["failed"] == ["owner", "missing"]
    assert result["sent_to"] == []
    assert (
        agent_status(tree.executor, {})["agents"]["owner"]["messaging"][
            "queued_messages"
        ]
        == 0
    )
