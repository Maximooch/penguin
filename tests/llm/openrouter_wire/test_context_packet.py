"""Engine must reserve fixed overhead before either transport sends a request."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from penguin.config_context import ContextPolicy
from penguin.engine import _CURRENT_ENGINE_RUN_STATE, EngineRunState
from penguin.system.context_window import ContextWindowManager
from penguin.system.state import Message, MessageCategory
from penguin.utils.errors import ContextWindowExceededError

from .sse import answer
from .test_replay import _engine

if TYPE_CHECKING:
    from .fake_openrouter import RouterWire


@pytest.mark.asyncio
async def test_schemas_and_prompt_count_before_submitting_the_packet(
    wire: RouterWire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session = _engine(wire, lambda *_: "unused")
    window = ContextWindowManager(
        model_config=wire.client.model_config,
        token_counter=len,
        policy=ContextPolicy(target_prompt_tokens=1000),
    )
    engine.conversation_manager.conversation.context_window = window
    session.messages.insert(
        0, Message(role="user", content="older" * 75, category=MessageCategory.DIALOG)
    )
    wire.client.set_system_prompt("fixed prompt" * 10)
    tools = [{"type": "function", "name": "read_file", "description": "x" * 450}]
    monkeypatch.setattr(
        "penguin.engine.prepare_turn_tools", lambda *_args, **_kwargs: {"tools": tools}
    )
    state = EngineRunState(model_config=wire.client.model_config)
    token = _CURRENT_ENGINE_RUN_STATE.set(state)
    try:
        wire.responses.append(answer("done"))
        result = await engine._llm_step(streaming=False)
        assert result["assistant_response"] == "done"
        assert wire.bodies[0]["messages"] == [
            {"role": "system", "content": "fixed prompt" * 10},
            {"role": "user", "content": "Read a.py"},
        ]
        assert wire.bodies[0]["tools"]
        assert session.messages[0].content == "older" * 75
        assert window.get_token_usage()["total"] == 0
        wire.client.set_system_prompt("too large" * 200)
        with pytest.raises(ContextWindowExceededError, match="overhead"):
            await engine._llm_step(streaming=False)
        assert len(wire.requests) == 1
    finally:
        _CURRENT_ENGINE_RUN_STATE.reset(token)


@pytest.mark.asyncio
async def test_user_content_cannot_replace_an_identical_system_instruction(
    wire: RouterWire,
) -> None:
    wire.client.set_system_prompt("fixed")
    system = {"role": "system", "content": "fixed"}
    user = {"role": "user", "content": "fixed"}
    for source, expected in [
        ([system], [system]),
        ([system, user], [system, user]),
        ([user, system, system], [system, user]),
    ]:
        wire.responses.append(answer())
        result = await wire.client.get_response_result(source, stream=False)
        assert result.succeeded
        assert wire.bodies[-1]["messages"] == expected
