"""Legacy protocols use the managed inbox before any transient steering."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from penguin.engine import Engine
from penguin.multi.controller import agent_tree_for
from penguin.multi.messaging import send_messages
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.message_bus import ProtocolMessage


@pytest.mark.asyncio
async def test_protocol_retries_and_tool_retries_share_a_receipt(core: Any) -> None:
    await AgentAdmissionService(core).spawn({"id": "child"})
    engine = SimpleNamespace(
        agents=core.engine.agents,
        tool_manager=core.tool_manager,
        get_conversation_manager=Mock(side_effect=AssertionError("transient path")),
    )
    message = ProtocolMessage("forged", "child", "inspect", message_id="example")
    assert await Engine.queue_agent_message(engine, message)
    same = await send_messages(
        core, {"target": "child", "content": "inspect", "delivery_id": "example"}
    )
    assert same["receipts"]["child"]["sender"] == "default"
    message.content = "conflicting"
    assert not await Engine.queue_agent_message(engine, message)
    engine.get_conversation_manager.assert_not_called()
    assert (
        agent_tree_for(core).executor.messaging_status("child")["queued_messages"] == 1
    )
