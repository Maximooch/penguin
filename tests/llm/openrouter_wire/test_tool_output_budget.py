"""Exercise aggregate result limits through real Engine and OpenRouter encoders."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING

import pytest

from penguin.config_context import ContextPolicy, ToolOutputPolicy
from penguin.engine import _CURRENT_ENGINE_RUN_STATE, EngineRunState
from penguin.system.context_window import ContextWindowManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.output_handles import read_ref

from .fake_openrouter import stream
from .sse import answer, chunk, events, tool_fragment
from .test_replay import _engine

if TYPE_CHECKING:
    from .fake_openrouter import RouterWire


@pytest.mark.asyncio
async def test_engine_caps_one_batch_and_retains_original_recoverable_results(
    wire: RouterWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {"0": "tiny", "1": "alpha\n" * 400, "2": "beta\n" * 500}
    calls = []

    def execute(name: str, arguments: dict[str, str]) -> str:
        assert name == "read_file"
        calls.append(arguments["path"])
        return values[arguments["path"]]

    engine, session = _engine(wire, execute)
    manager = ContextWindowManager(
        api_client=wire.client,
        policy=ContextPolicy(tool_outputs=ToolOutputPolicy(max_turn_chars=600)),
    )
    engine.conversation_manager.conversation.context_window = manager
    monkeypatch.setenv("PENGUIN_TOOL_OUTPUT_MAX_CHARS", "32000")
    wire.responses.extend(
        [
            stream(
                events(
                    *(
                        tool_fragment(
                            i,
                            json.dumps({"path": str(i)}),
                            call_id=f"call_{i}",
                            name="read_file",
                        )
                        for i in range(3)
                    ),
                    chunk(finish="tool_calls"),
                )
            ),
            answer("done"),
        ]
    )
    state = EngineRunState(model_config=wire.client.model_config)
    token = _CURRENT_ENGINE_RUN_STATE.set(state)
    try:
        with execution_context_scope(ExecutionContext(session_id=session.id)):
            await engine._llm_step(streaming=True, stream_callback=wire.collect)
            assert sorted(calls) == ["0", "1", "2"]
            await engine._llm_step(streaming=False)
            rows = wire.bodies[-1]["messages"]
            assert rows[: len(wire.bodies[0]["messages"])] == wire.bodies[0]["messages"]
            holder = rows[-4]
            replies = rows[-3:]
            assert holder["role"] == "assistant"
            assert [row["role"] for row in replies] == ["tool"] * 3
            assert sum(len(row["content"]) for row in replies) <= 600
            assert replies[0]["content"] == "tiny"
            for index, (call, row) in enumerate(zip(holder["tool_calls"], replies)):
                assert call["id"] == row["tool_call_id"] == f"call_{index}"
                assert json.loads(call["function"]["arguments"]) == {"path": str(index)}
                if index:
                    match = re.search(r"read_ref\(handle='([^']+)'\)", row["content"])
                    assert match
                    assert read_ref(match[1])["content"] == values[str(index)]
            assert [m.content for m in session.messages if m.role == "tool"] == list(
                values.values()
            )
            assert len(calls) == 3
    finally:
        _CURRENT_ENGINE_RUN_STATE.reset(token)
