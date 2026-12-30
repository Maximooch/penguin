"""Embedding contract through the Engine, callbacks, streams and real sessions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime.conversation_facade import ConversationCoreFacade
from penguin.core_runtime.process_facade import ProcessCoreFacade
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_manager import SessionManager
from penguin.system.state import Message, MessageCategory
from penguin.utils.errors import PenguinError
from penguin.web.app import PenguinAPI
from tests import test_engine_native_tool_isolation as isolation

if TYPE_CHECKING:
    from pathlib import Path

engine_runtime = isolation.runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [isolation.NATIVE, isolation.FALLBACK])
async def test_disable_tools_reaches_real_engine_and_blocks_native_and_actionxml(
    engine_runtime: SimpleNamespace, config: SimpleNamespace
) -> None:
    runtime = engine_runtime
    runtime.api.model_config = config
    runtime.handler.get_and_clear_last_tool_call.return_value = {
        "call_id": "local-1",
        "name": "execute_command",
        "arguments": '{"command":"echo nope"}',
    }
    runtime.provider.side_effect = ["<execute_command>echo nope</execute_command>"]
    core = ProcessCoreFacade()
    core.engine = runtime.engine
    core.api_client = runtime.api
    core.conversation_manager = runtime.engine.get_conversation_manager("default")
    core.conversation_manager.get_token_usage = Mock(return_value={})
    core.emit_ui_event = AsyncMock()
    core._ensure_opencode_session_status_heartbeat = Mock()
    core._cancel_opencode_session_status_heartbeat = Mock()
    core._emit_opencode_session_status = AsyncMock()
    result = await PenguinAPI(core).chat("Inspect only", tools_enabled=False)
    assert (
        result["assistant_response"] == "<execute_command>echo nope</execute_command>"
    )
    assert result["action_results"] == []
    assert runtime.provider.await_count == 1
    assert runtime.provider.call_args.args[4] == {}
    runtime.tools.execute_tool.assert_not_called()
    runtime.executor.execute_action.assert_not_awaited()
    runtime.tools.get_responses_tools.assert_not_called()


@pytest.mark.asyncio
async def test_single_and_two_argument_callbacks_are_invoked_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def process(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["streaming"]
        assert kwargs["input_data"] == {"text": "hello", "image_path": "sample.png"}
        await kwargs["stream_callback"]("reason", "reasoning")
        await kwargs["stream_callback"]("text", "assistant")
        return {"assistant_response": "text"}

    core = SimpleNamespace(engine=object(), process=process)
    api = PenguinAPI(core)
    seen = []

    def sync_callback(chunk: str) -> None:
        seen.append(chunk)

    result = await api.chat(
        "hello", image_path="sample.png", on_chunk=sync_callback, include_reasoning=True
    )
    assert result["reasoning"] == "reason"
    assert result["message"] == result["assistant_response"] == "text"
    assert result["status"] == "completed"
    assert result["completion_type"] == "chat"
    assert result["iterations"] == 0 and result["action_results"] == []
    assert seen == ["reason", "text"]
    seen.clear()

    async def callback(chunk: str, kind: str = "assistant") -> None:
        seen.append((chunk, kind))
        raise TypeError("private-callback-detail")

    result = await api.chat("hello", image_path="sample.png", on_chunk=callback)
    assert result["status"] == "completed"
    assert seen == [("reason", "reasoning"), ("text", "assistant")]
    assert "private-callback-detail" not in caplog.text
    assert "reasoning" not in result


@pytest.mark.asyncio
async def test_stream_preserves_order_and_handles_non_streaming_fallback_once() -> None:
    async def process(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["multi_step"] is False
        assert kwargs["context"]["tools_enabled"] is False
        await kwargs["stream_callback"]("think", "reasoning")
        if kwargs["input_data"]["text"] == "stream":
            await kwargs["stream_callback"]("first", "assistant")
            await kwargs["stream_callback"]("second", "assistant")
        return {"assistant_response": "firstsecond"}

    api = PenguinAPI(SimpleNamespace(engine=object(), process=process))
    assert [item async for item in api.stream_chat("stream", tools_enabled=False)] == [
        ("reasoning", "think"),
        ("assistant", "first"),
        ("assistant", "second"),
    ]
    assert [
        item async for item in api.stream_chat("fallback", tools_enabled=False)
    ] == [("reasoning", "think"), ("assistant", "firstsecond")]


@pytest.mark.asyncio
async def test_closing_saturated_stream_cancels_and_joins_its_producer() -> None:
    full = asyncio.Event()
    finished = asyncio.Event()
    produced = []

    async def process(**kwargs: Any) -> dict[str, Any]:
        try:
            for index in range(1000):
                if index == 33:
                    full.set()
                await kwargs["stream_callback"](str(index), "assistant")
                produced.append(index)
            return {"assistant_response": "done"}
        finally:
            finished.set()

    api = PenguinAPI(SimpleNamespace(engine=object(), process=process))
    stream = api.stream_chat("long")
    assert await anext(stream) == ("assistant", "0")
    await asyncio.wait_for(full.wait(), 1)
    assert len(produced) <= 33
    await asyncio.wait_for(stream.aclose(), 1)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_stream_and_chat_have_visible_safe_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def process(**kwargs: Any) -> dict[str, Any]:
        if callback := kwargs["stream_callback"]:
            await callback("partial", "assistant")
        raise RuntimeError("private-failure-detail")

    api = PenguinAPI(SimpleNamespace(engine=object(), process=process))
    result = await api.chat("chat")
    assert result["status"] == result["completion_type"] == "error"
    assert result["message"] == result["error"]
    assert result["assistant_response"] == ""
    stream = api.stream_chat("stream")
    assert await anext(stream) == ("assistant", "partial")
    with pytest.raises(PenguinError) as error:
        await anext(stream)
    assert error.value.code == "CHAT_FAILED"
    assert "private-failure-detail" not in caplog.text + str(result) + str(error.value)
    assert api.get_health()["ready"] is False
    empty = PenguinAPI(SimpleNamespace(engine=None))
    assert (await empty.chat("missing"))["status"] == "error"


@pytest.mark.asyncio
async def test_provider_error_preserves_safe_typed_metadata() -> None:
    api = PenguinAPI(
        SimpleNamespace(
            engine=object(),
            process=AsyncMock(
                return_value={
                    "status": "provider_recoverable_error",
                    "iterations": 2,
                    "assistant_response": "private-details",
                    "error": {
                        "message": "private-details",
                        "category": "rate_limit",
                        "status_code": 429,
                    },
                }
            ),
        )
    )
    response = await api.chat("request")
    assert response["status"] == "provider_recoverable_error"
    assert response["error"]["category"] == "rate_limit"
    assert response["error"]["status_code"] == 429
    assert response["error"]["retryable"]
    assert response["iterations"] == 2
    assert "private-details" not in str(response)


@pytest.mark.asyncio
async def test_chat_scope_preserves_ownership_without_session_fallback() -> None:
    active = ExecutionContext(
        session_id="selected", agent_id="reviewer", permission_mode="read_only"
    )

    async def process(**kwargs: Any) -> dict[str, Any]:
        context = get_current_execution_context()
        assert context.session_id == "selected"
        assert context.permission_mode == active.permission_mode
        assert context.agent_id == active.agent_id
        assert context.require_existing_session
        assert kwargs["conversation_id"] == "selected"
        return {"status": "session_not_found", "error": {"code": "session_not_found"}}

    core = SimpleNamespace(engine=object(), process=AsyncMock(side_effect=process))
    api = PenguinAPI(core)
    with execution_context_scope(active):
        assert (await api.chat("no", conversation_id="other"))["error"]
        assert (await api.chat("no", conversation_id="../invalid"))["error"]
        assert (await api.chat("ok", conversation_id="selected"))[
            "status"
        ] == "session_not_found"
        assert get_current_execution_context() is active
    core.process.assert_awaited_once()


@pytest.mark.asyncio
async def test_conversation_helpers_use_synchronous_store_without_switching_history(
    tmp_path: Path,
) -> None:
    manager = SessionManager(base_path=str(tmp_path), auto_save_interval=0)
    try:
        core = ConversationCoreFacade()
        core.conversation_manager = SimpleNamespace(
            session_manager=manager,
            current_agent_id="default",
            agent_session_managers={"default": manager},
            list_conversations=lambda **kwargs: manager.list_sessions(
                limit=kwargs["limit"], offset=kwargs["offset"]
            ),
        )
        api = PenguinAPI(core)
        first = await api.create_conversation("Original")
        session = manager.current_session
        session.messages.extend(
            [
                Message("system", "private instructions", MessageCategory.SYSTEM),
                Message("user", "ordinary message", MessageCategory.DIALOG),
                Message("assistant", "visible reply", MessageCategory.DIALOG),
            ]
        )
        manager.mark_session_modified(first)
        assert manager.save_session(session)
        second = await api.create_conversation("Unrelated")
        rows = await api.list_conversations(limit=2)
        assert {item["title"] for item in rows} == {"Original", "Unrelated"}
        assert [
            item["content"] for item in await api.get_conversation_history(first)
        ] == ["ordinary message", "visible reply"]
        assert (await api.get_conversation_history(first, limit=1))[0][
            "content"
        ] == "visible reply"
        with pytest.raises(KeyError):
            await api.get_conversation_history("missing")
        with pytest.raises(ValueError):
            await api.get_conversation_history("../invalid")
        assert manager.current_session.id == second
    finally:
        manager.close()
