"""Verify cache boundaries on the actual serialized OpenRouter messages."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import pytest

from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.state import MessageCategory

from .sse import answer

if TYPE_CHECKING:
    from .fake_openrouter import RouterWire


@pytest.mark.asyncio
async def test_prefix_survives_notes_tool_results_images_and_ledger_writes(
    wire: RouterWire,
) -> None:
    conversation = ConversationSystem(
        context_window_manager=ContextWindowManager(
            api_client=wire.client, max_context_images=2, config_obj={}
        )
    )
    epoch = ContextEpoch()
    base = conversation.add_message("system", "fixed", MessageCategory.SYSTEM)
    conversation.add_context("project instructions", source="AGENTS.md")
    conversation.add_message("user", "explore")
    wire.client.set_system_prompt("fixed")

    async def send() -> list[dict[str, Any]]:
        before = deepcopy(conversation.session)
        messages = conversation.get_formatted_messages(epoch=epoch)
        wire.responses.append(answer("ok"))
        result = await wire.client.get_response_result(messages, stream=False)
        assert result.text == "ok"
        assert conversation.session == before
        return wire.bodies[-1]["messages"]

    previous = await send()
    for i in range(3):
        conversation.add_message("assistant", "")
        conversation.add_action_result(
            "read_image",
            "attached below",
            tool_call_id=f"image_{i}",
            tool_arguments=f'{{"path":"{i}.png"}}',
        )
        conversation.add_message(
            "user",
            [
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,image{i}"},
                }
            ],
        )
        conversation.add_context(f"progress {i}", source="notes")
        base.metadata["debug"] = i
        current = await send()
        if i < 2:
            assert epoch.reason == "append"
            assert current[: len(previous)] == previous
        else:
            assert epoch.reason == "image_limit"
            assert current[:3] == previous[:3]
            assert "base64,image0" not in str(current)
            assert "base64,image1" in str(current)
            assert "base64,image2" in str(current)
        previous = current

    assert epoch.generation == 2
    assert await send() == previous
    assert epoch.reason == "append"
    conversation.add_message("system", "access revoked", MessageCategory.SYSTEM)
    changed = await send()
    assert epoch.reason == "prefix_changed"
    assert changed[1] == {"role": "system", "content": "access revoked"}
