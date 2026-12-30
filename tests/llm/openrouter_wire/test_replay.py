"""Exercise two real Engine turns around a synthetic native tool call."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.engine import (
    _CURRENT_ENGINE_RUN_STATE,
    Engine,
    EngineRunState,
    EngineSettings,
)
from penguin.system.conversation import ConversationSystem
from penguin.system.state import Session

from .fake_openrouter import RouterWire, stream
from .sse import answer, chunk, events, tool_fragment

if TYPE_CHECKING:
    from collections.abc import Callable


def _engine(
    wire: RouterWire,
    execute: Callable[[str, dict[str, str]], str],
) -> tuple[Engine, Session]:
    session = Session()
    conversation = ConversationSystem(
        session_manager=SimpleNamespace(
            current_session=session,
            mark_session_modified=lambda _id: None,
            check_session_boundary=lambda _session: False,
        )
    )
    conversation.session = session
    conversation.add_message("user", "Read a.py")
    manager = SimpleNamespace(
        conversation=conversation,
        add_action_result=conversation.add_action_result,
        core=None,
    )
    tools = SimpleNamespace(
        execute_tool=execute,
        get_responses_tools=lambda: [
            {
                "type": "function",
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            }
        ],
    )
    engine = Engine(EngineSettings(), manager, wire.client, tools, SimpleNamespace())
    return engine, session


@pytest.mark.asyncio
async def test_engine_replays_openrouter_details_only_on_matching_tool_turn(
    wire: RouterWire,
) -> None:
    executed = []

    def execute(name: str, arguments: dict[str, Any]) -> str:
        executed.append((name, arguments))
        return "ok"

    engine, session = _engine(wire, execute)
    details = [
        {"type": "reasoning.text", "index": 0, "text": "read it"},
        {"type": "reasoning.summary", "index": 1, "summary": "summary"},
        {
            "type": "reasoning.encrypted",
            "index": 2,
            "data": "opaque-data",
            "format": "test-v1",
        },
    ]
    wire.responses.extend(
        [
            stream(
                events(
                    chunk(reasoning_details=[{**details[2], "data": "opaque-"}]),
                    tool_fragment(0, '{"path":', call_id="call_a", name="read_file"),
                    chunk(reasoning_details=[{**details[0], "text": "read "}]),
                    chunk(reasoning_details=[details[1]]),
                    tool_fragment(0, '"a.py"}'),
                    chunk(
                        reasoning_details=[
                            {"index": 0, "text": "it"},
                            {"index": 2, "data": "data"},
                        ]
                    ),
                    chunk(finish="tool_calls"),
                )
            ),
            answer("done"),
            answer("new run"),
        ]
    )
    state = EngineRunState(model_config=wire.client.model_config)
    token = _CURRENT_ENGINE_RUN_STATE.set(state)
    try:
        first = await engine._llm_step(streaming=True, stream_callback=wire.collect)
        result = wire.client.get_last_response_result()
        assert result is not None
        assert result.provider_data["reasoning_details"] == details
        assert first["assistant_response"] == ""
        assert executed == [("read_file", {"path": "a.py"})]
        assert not wire.gateway.has_pending_tool_call()
        assert "opaque-data" not in repr(session)
        second = await engine._llm_step(streaming=False)
        assert second["assistant_response"] == "done"
        second_turn = wire.bodies[1]["messages"]
        assistant = second_turn[-2]
        assert assistant["role"] == "assistant"
        assert assistant["tool_calls"][0]["id"] == "call_a"
        assert assistant["tool_calls"][0]["function"]["arguments"] == '{"path":"a.py"}'
        assert assistant["reasoning_details"] == details
        assert second_turn[-1]["tool_call_id"] == "call_a"
        assert "opaque-data" not in repr(session)
    finally:
        _CURRENT_ENGINE_RUN_STATE.reset(token)
    token = _CURRENT_ENGINE_RUN_STATE.set(
        EngineRunState(model_config=wire.client.model_config)
    )
    try:
        await engine._llm_step(streaming=False)
        assert "opaque-data" not in repr(wire.bodies[2])
        assert len(executed) == 1
    finally:
        _CURRENT_ENGINE_RUN_STATE.reset(token)
