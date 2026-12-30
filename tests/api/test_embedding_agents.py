"""Blocking and async clients share contracts without reusing a caller's loop."""

from __future__ import annotations

import asyncio
import contextvars
import subprocess
from contextlib import aclosing, closing
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

import penguin.agent as agent_module
from penguin.agent import PenguinAgent, PenguinAgentAsync
from penguin.core_runtime import stream_cleanup
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from tests import test_engine_native_tool_isolation as isolation

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

engine_runtime = isolation.runtime


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    async def execute_tool_async(name: str, args: dict[str, Any]) -> str:
        return get_current_execution_context().session_id

    def get_tools() -> list[Any]:
        return [
            {"name": get_current_execution_context().session_id},
            {},
            {"name": None},
            None,
        ]

    instance = SimpleNamespace(
        engine=SimpleNamespace(
            run_single_turn=AsyncMock(return_value={"assistant_response": "hello"}),
            run_task=AsyncMock(return_value={"status": "completed"}),
        ),
        tool_manager=SimpleNamespace(
            _process_tools=SimpleNamespace(cleanup=Mock()),
            stop_memory_indexing=AsyncMock(),
            shutdown_background_agents=AsyncMock(),
            tools=[{"name": "unfiltered"}],
            get_tools=get_tools,
            execute_tool_async=execute_tool_async,
        ),
        conversation_manager=SimpleNamespace(
            load=Mock(return_value=True),
            load_context_file=Mock(return_value=True),
            close=Mock(),
        ),
        create_conversation=Mock(return_value="session-1"),
        get_current_model=Mock(
            return_value={
                "provider": "local",
                "model": "demo",
                "max_output_tokens": 64,
                "api_base": "private",
            }
        ),
    )
    monkeypatch.setattr(
        agent_module.PenguinCore, "create", AsyncMock(return_value=instance)
    )
    return instance


def test_sync_lifetime_and_per_call_permissions(core: SimpleNamespace) -> None:
    loops = []
    active = contextvars.ContextVar("active", default="outside")

    async def stream(prompt: str) -> AsyncGenerator[str, None]:
        token = active.set(prompt)
        try:
            for chunk in ("one", "two", "three"):
                loops.append(asyncio.get_running_loop())
                yield chunk
        finally:
            assert active.get() == prompt
            active.reset(token)

    core.engine.stream = stream
    with PenguinAgent(model="local/demo", workspace="project") as agent:
        agent_module.PenguinCore.create.assert_awaited_once_with(
            model="local/demo",
            provider=None,
            workspace_path="project",
            enable_cli=False,
        )
        assert agent.chat("text", tools_enabled=False) == "hello"
        assert not core.engine.run_single_turn.await_args.kwargs["tools_enabled"]
        assert agent.run_task("multi") == {"status": "completed"}
        assert list(agent.stream("full")) == ["one", "two", "three"]
        with closing(agent.stream("partial")) as partial:
            assert next(partial) == "one"
        unfinished = agent.stream("pending")
        assert next(unfinished) == "one"
        assert active.get() == "outside"
        assert len(set(loops)) == 1
        for session_id in ("session-a", "session-b"):
            with execution_context_scope(ExecutionContext(session_id=session_id)):
                assert agent.list_tools() == [session_id]
                assert agent.run_tool("allowed", {}) == session_id
        assert agent.new_conversation() == "session-1"
        assert agent.load_conversation("saved")
        core.conversation_manager.load.assert_called_once_with(
            "saved", require_existing_session=True
        )
        assert agent.attach_context_file("readme.md")
        assert agent.current_model() == {
            "provider": "local",
            "model": "demo",
            "client_preference": None,
            "max_tokens": 64,
            "max_output_tokens": 64,
        }
    unfinished.close()
    agent.close()
    assert loops[0].is_closed()
    core.conversation_manager.close.assert_called_once()
    core.tool_manager._process_tools.cleanup.assert_called_once()
    core.tool_manager.stop_memory_indexing.assert_awaited_once()
    core.tool_manager.shutdown_background_agents.assert_awaited_once()
    with pytest.raises(RuntimeError, match="closed"):
        agent.chat("ignored")


def test_sync_errors_are_propagated_once(core: SimpleNamespace) -> None:
    core.engine.run_single_turn.side_effect = RuntimeError("already accepted")
    with PenguinAgent() as agent, pytest.raises(RuntimeError, match="already accepted"):
        agent.chat("request")
    core.engine.run_single_turn.assert_awaited_once()


@pytest.mark.asyncio
async def test_reject_blocking_use_before_starting_any_work(
    core: SimpleNamespace,
) -> None:
    with pytest.raises(RuntimeError, match="PenguinAgentAsync"):
        PenguinAgent()
    agent_module.PenguinCore.create.assert_not_called()


@pytest.mark.asyncio
async def test_async_borrows_core_and_preserves_tool_context(
    core: SimpleNamespace,
) -> None:
    with execution_context_scope(ExecutionContext(session_id="current")):
        async with PenguinAgentAsync(core) as agent:
            assert await agent.list_tools() == ["current"]
            assert await agent.run_tool("allowed", {}) == "current"
            assert await agent.new_conversation() == "session-1"
            assert await agent.load_conversation("saved")
            assert await agent.attach_context_file("readme.md")
        core.conversation_manager.close.assert_not_called()
        core.tool_manager.shutdown_background_agents.assert_not_awaited()
        with pytest.raises(RuntimeError, match="closed"):
            await agent.chat("ignored")
        async with await PenguinAgentAsync.create() as owned:
            assert await owned.chat("new request") == "hello"
        await owned.close()
        core.conversation_manager.close.assert_called_once()


@pytest.mark.asyncio
async def test_owned_cleanup_drains_stores_even_after_worker_failure(
    core: SimpleNamespace,
) -> None:
    core.tool_manager.shutdown_background_agents.side_effect = RuntimeError("worker")
    with pytest.raises(RuntimeError, match="worker"):
        async with await PenguinAgentAsync.create():
            pass
    core.tool_manager.stop_memory_indexing.assert_awaited_once()
    core.tool_manager._process_tools.cleanup.assert_called_once()
    core.conversation_manager.close.assert_called_once()


@pytest.mark.parametrize("module", ["penguin.agent", "penguin.core", "penguin.web"])
def test_cold_imports(module: str) -> None:
    source = (
        f"import {module}\n"
        "from penguin import PenguinAgent, PenguinAPI\n"
        "from penguin.agent import PenguinAgentAsync, AgentManager, AgentConfig\n"
        "from penguin.web import PenguinAPI as WebAPI\n"
        "assert PenguinAgent.__module__ == 'penguin.agent'\n"
        "assert PenguinAPI is WebAPI and callable(WebAPI.chat)\n"
    )
    result = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-c", source],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
async def test_early_stream_close_joins_the_real_engine_producer(
    engine_runtime: SimpleNamespace,
) -> None:
    stopped = asyncio.Event()

    async def provider(*args: Any, stream_callback: Any, **kwargs: Any) -> str:
        try:
            stream_callback("first")
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            stopped.set()

    engine_runtime.api.get_response = provider
    agent = PenguinAgentAsync(SimpleNamespace(engine=engine_runtime.engine))
    async with aclosing(agent.stream("prompt")) as stream:
        assert await anext(stream) == "first"
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_stream_close_detaches_a_stuck_transport_and_disallows_late_persistence(
    engine_runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_cleanup, "_STOP_TIMEOUT_SECONDS", 0.0)
    ready = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    save = Mock()
    engine_runtime.engine.get_conversation_manager("default").save = save

    async def provider(*args: Any, stream_callback: Any, **kwargs: Any) -> str:
        stream_callback("first")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ready.set()
            await release.wait()
            stream_callback("late")
            finished.set()
            return "late"

    engine_runtime.api.get_response = provider
    stream = engine_runtime.engine.stream("prompt")
    assert await anext(stream) == "first"
    try:
        await asyncio.wait_for(stream.aclose(), timeout=2)
        await asyncio.wait_for(ready.wait(), timeout=2)
    finally:
        release.set()
    await asyncio.wait_for(finished.wait(), timeout=2)
    save.assert_not_called()


@pytest.mark.asyncio
async def test_consumer_cancellation_is_not_lost_while_draining() -> None:
    started = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()

    async def provider() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            draining.set()
            await release.wait()

    task = asyncio.create_task(provider())
    await started.wait()
    consumer = asyncio.create_task(stream_cleanup.stop_producer(task))
    await draining.wait()
    consumer.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await consumer
    finally:
        release.set()
        await task
