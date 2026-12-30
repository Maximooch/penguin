"""Public client lifecycle against fake processors with real asyncio cancellation."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin import ChatOptions, PenguinClient, create_client
from penguin.api_client import PenguinCore
from penguin.core_runtime.process_facade import ProcessCoreFacade
from penguin.utils.errors import PenguinError
from tests import test_engine_native_tool_isolation as isolation

engine_runtime = isolation.runtime


@pytest.fixture
def client_core(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    core = SimpleNamespace(
        process_message=AsyncMock(return_value="plain response"),
        process=AsyncMock(return_value={"assistant_response": "engine response"}),
        tool_manager=SimpleNamespace(shutdown_background_agents=AsyncMock()),
        conversation_manager=SimpleNamespace(
            close=Mock(), load_context_file=Mock(side_effect=[True, False])
        ),
    )

    async def create(**kwargs: Any) -> SimpleNamespace:
        await asyncio.sleep(0)
        return core

    monkeypatch.setattr(PenguinCore, "create", AsyncMock(side_effect=create))
    return core


@pytest.mark.asyncio
async def test_one_creation_and_one_cleanup_across_concurrent_calls(
    client_core: SimpleNamespace,
) -> None:
    client = PenguinClient()
    await asyncio.gather(client.initialize(), client.initialize())
    PenguinCore.create.assert_awaited_once()
    assert client.core is client_core
    assert not await client.load_context_files(["exists", "missing"])
    await asyncio.gather(client.close(), client.close())
    client_core.conversation_manager.close.assert_called_once()
    client_core.tool_manager.shutdown_background_agents.assert_awaited_once()
    with pytest.raises(RuntimeError, match="not initialized"):
        _ = client.core


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_close", [True, False])
async def test_owned_memory_provider_closes_once_after_agents(
    client_core: SimpleNamespace, supports_close: bool
) -> None:
    calls: list[str] = []
    manager = client_core.tool_manager
    manager.shutdown_background_agents = AsyncMock(
        side_effect=lambda: calls.append("agents")
    )
    manager.mcp_service = SimpleNamespace(
        shutdown=AsyncMock(side_effect=lambda: calls.append("mcp"))
    )
    manager.stop_memory_indexing = AsyncMock(side_effect=lambda: calls.append("stop"))
    if supports_close:
        manager.close_memory_provider = AsyncMock(
            side_effect=lambda: calls.append("close")
        )

    async with PenguinClient() as client:
        assert client.core is client_core
    await client.close()

    assert calls == ["agents", "mcp", "close" if supports_close else "stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image", "iterations"),
    [(None, None), ("picture.png", None), (None, 3), ("picture.png", 2)],
)
async def test_chat_options_reach_the_right_engine_path(
    client_core: SimpleNamespace, image: str | None, iterations: int | None
) -> None:
    options = ChatOptions(
        conversation_id="session",
        context={"note": "read this"},
        context_files=["context.md"],
        agent_id="reviewer",
        image_path=image,
        max_iterations=iterations,
    )
    async with PenguinClient() as client:
        result = await client.chat("check", options)
    assert options.context == {"note": "read this"}
    if not image and iterations is None:
        client_core.process_message.assert_awaited_once()
        client_core.process.assert_not_called()
        assert result == "plain response"
        return
    assert result == "engine response"
    client_core.process_message.assert_not_called()
    kwargs = client_core.process.await_args.kwargs
    assert kwargs["input_data"].get("image_path") == image
    assert kwargs["max_iterations"] == iterations
    assert kwargs["multi_step"] == (iterations is not None)
    assert kwargs["context"].get("tools_enabled", True) == (iterations is not None)
    assert kwargs["agent_id"] == "reviewer"
    assert kwargs["conversation_id"] == "session"
    assert kwargs["context_files"] == ["context.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize("iterations", [None, 3])
async def test_image_and_budget_reach_engine_via_real_process_dispatch(
    engine_runtime: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    iterations: int | None,
) -> None:
    core = ProcessCoreFacade()
    core.api_client = engine_runtime.api
    core.engine = engine_runtime.engine
    core.conversation_manager = core.engine.get_conversation_manager("default")
    core.conversation_manager.get_token_usage = Mock(return_value={})
    core.emit_ui_event = AsyncMock()
    core._ensure_opencode_session_status_heartbeat = Mock()
    core._cancel_opencode_session_status_heartbeat = Mock()
    core._emit_opencode_session_status = AsyncMock()
    core.engine.run_response = AsyncMock(return_value={"assistant_response": "many"})
    core.engine.run_single_turn = AsyncMock(return_value={"assistant_response": "one"})
    monkeypatch.setattr(PenguinCore, "create", AsyncMock(return_value=core))
    async with PenguinClient() as client:
        text = await client.chat(
            "look", ChatOptions(image_path="photo.png", max_iterations=iterations)
        )
    if iterations:
        assert text == "many"
        core.engine.run_single_turn.assert_not_called()
        options = core.engine.run_response.await_args.kwargs
        assert options["max_iterations"] == iterations
    else:
        assert text == "one"
        core.engine.run_response.assert_not_called()
        options = core.engine.run_single_turn.await_args.kwargs
        assert options["tools_enabled"] is False
    assert options["image_paths"] == ["photo.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chunks", [[], ["first", "second"]])
async def test_stream_delivers_assistant_text_once(
    client_core: SimpleNamespace, chunks: list[str]
) -> None:
    async def process(*, stream_callback: Any, **kwargs: Any) -> dict[str, str]:
        assert kwargs["input_data"] == {"text": "request", "image_path": "chart.png"}
        assert kwargs["max_iterations"] == 5
        await stream_callback("private", "reasoning")
        for chunk in chunks:
            await stream_callback(chunk)
        return {"assistant_response": "firstsecond"}

    client_core.process = process
    async with await create_client() as client:
        options = ChatOptions(image_path="chart.png", max_iterations=5)
        assert [part async for part in client.stream_chat("request", options)] == (
            chunks or ["firstsecond"]
        )
    PenguinCore.create.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [True, False])
async def test_partial_stream_reports_sanitized_terminal_failure(
    client_core: SimpleNamespace, raises: bool
) -> None:
    async def process(*, stream_callback: Any, **kwargs: Any) -> dict[str, str]:
        await stream_callback("partial")
        if raises:
            raise ValueError("private details")
        return {"status": "error", "error": "private details"}

    client_core.process = process
    async with PenguinClient() as client:
        async with aclosing(client.stream_chat("request")) as stream:
            assert await anext(stream) == "partial"
            with pytest.raises(PenguinError) as exc:
                await anext(stream)
    assert exc.value.code == "CHAT_FAILED"
    assert "private" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("close_client", [True, False])
async def test_close_drains_backpressured_producer(
    client_core: SimpleNamespace, close_client: bool
) -> None:
    finished = asyncio.Event()
    forwarded = []

    async def process(*, stream_callback: Any, **kwargs: Any) -> dict[str, str]:
        try:
            for i in range(500):
                forwarded.append(i)
                await stream_callback(str(i))
        finally:
            await asyncio.sleep(0)
            finished.set()
        return {"assistant_response": "unexpected"}

    client_core.process = process
    async with PenguinClient() as client:
        async with aclosing(client.stream_chat("request")) as stream:
            assert await anext(stream) == "0"
            assert len(forwarded) < 500
            if close_client:
                await asyncio.wait_for(client.close(), timeout=2)
                assert finished.is_set()
                assert await anext(stream, None) is None
        assert finished.is_set()
    client_core.conversation_manager.close.assert_called_once()
