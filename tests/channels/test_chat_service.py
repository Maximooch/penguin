"""Exercise the channel service without FastAPI, a network or a bot account."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.channels import ChatPolicyError, ChatService, ChatTurn
from penguin.core_runtime import process_lifecycle
from penguin.core_runtime.process_facade import ProcessCoreFacade
from penguin.prompt import workspace
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.task_cancellation import preserve_cancellation
from tests import test_engine_native_tool_isolation as isolation

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

engine_runtime = isolation.runtime


class _Events:
    def __init__(self) -> None:
        self.callbacks = set()

    def subscribe(self, name: str, callback: Callable[..., Any]) -> None:
        assert name == "opencode_event"
        self.callbacks.add(callback)

    def unsubscribe(self, name: str, callback: Callable[..., Any]) -> None:
        assert name == "opencode_event"
        self.callbacks.remove(callback)

    async def retry(self, sid: str, rid: str) -> None:
        for callback in tuple(self.callbacks):
            await callback(
                "opencode_event",
                {
                    "type": "provider.retry",
                    "properties": {
                        "sessionID": sid,
                        "requestID": rid,
                        "category": "network",
                        "message": "private",
                        "provider_data": "private",
                    },
                },
            )


class _Channel:
    def __init__(self) -> None:
        self.fragments: list[tuple[str, str]] = []
        self.retries: list[dict[str, Any]] = []

    async def fragment(self, chunk: str, kind: str) -> None:
        self.fragments.append((chunk, kind))

    async def retry(self, event: dict[str, Any]) -> None:
        self.retries.append(event)


@pytest.mark.asyncio
async def test_channel_binds_scope_retries_and_owner_without_inheriting_workspace(
    tmp_path: Path,
) -> None:
    channel = _Channel()
    events = _Events()
    scope = ExecutionContext(
        session_id="session",
        request_id="request",
        agent_id="support",
        agent_mode="plan",
        allowed_roots=(str(tmp_path),),
        permission_mode="read_only",
        subagents_enabled=False,
        approval_policy={"shell": "deny"},
    )
    model, client = object(), object()
    late = []

    async def process(**kwargs: Any) -> dict[str, Any]:
        assert get_current_execution_context() == replace(
            scope, conversation_id="session", require_existing_session=True
        )
        assert approval_owner() == "verified"
        assert not workspace._enabled.get()
        assert preserve_cancellation.get()
        assert kwargs["input_data"] == {
            "text": "hello",
            "client_message_id": "stable",
            "image_paths": ["staged.png"],
        }
        assert kwargs["agent_id"] == "support"
        assert kwargs["context"] == {"tools_enabled": False}
        assert kwargs["multi_step"] is False
        assert kwargs["api_client_override"] is client
        assert kwargs["model_config_override"] is model
        emit = kwargs["stream_callback"]
        late.append(emit)
        await emit("discard", "reasoning")
        await events.retry("other", "request")
        await events.retry("session", "other")
        await events.retry("session", "request")
        await emit("answer")
        return {"status": "completed", "assistant_response": "answer"}

    core = SimpleNamespace(
        process=process, event_bus=events, supports_tool_free_chat=True
    )
    turn = ChatTurn(
        "hello",
        scope,
        client_message_id=" stable ",
        context={"tools_enabled": True},
        image_paths=("staged.png",),
        model_config=model,
        api_client=client,
    )
    parent = ExecutionContext(session_id="interactive")
    with (
        approval_owner_scope("operator"),
        workspace.workspace_session(),
        execution_context_scope(parent),
    ):
        result = await ChatService(core).process(
            turn,
            on_fragment=channel.fragment,
            on_retry=channel.retry,
            approval_owner="verified",
        )
        assert get_current_execution_context() == parent
        assert approval_owner() == "operator"
        assert workspace._enabled.get()
        assert not preserve_cancellation.get()
    assert result["assistant_response"] == "answer"
    await late[0]("unowned")
    assert channel.fragments == [("discard", "reasoning"), ("answer", "assistant")]
    assert len(channel.retries) == 1 and "private" not in repr(channel.retries)
    assert not events.callbacks and not process_lifecycle.active_request_session_ids(
        core
    )


@pytest.mark.asyncio
async def test_session_queue_cancellation_parallelism_and_cleanup() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    seen: list[str] = []
    owners: set[str | None] = set()

    async def process(**kwargs: Any) -> dict[str, Any]:
        owners.add(approval_owner())
        text = kwargs["input_data"]["text"]
        seen.append(text)
        if text == "hold":
            started.set()
            await release.wait()
        return {"assistant_response": text}

    core = SimpleNamespace(process=process, supports_tool_free_chat=True)
    service = ChatService(core)

    def send(text: str, sid: str = "A") -> asyncio.Task:
        turn = ChatTurn(text, ExecutionContext(session_id=sid))
        return asyncio.create_task(service.process(turn))

    held = send("hold")
    await asyncio.wait_for(started.wait(), 2)
    queued = send("queued")
    dropped = send("discard")
    try:
        await asyncio.wait_for(send("independent", "B"), 2)
        assert seen == ["hold", "independent"]
        assert set(process_lifecycle.session_tasks(core, "A")) == {
            held,
            queued,
            dropped,
        }
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        held.cancel()
        with pytest.raises(asyncio.CancelledError):
            await held
        assert (await asyncio.wait_for(queued, 2))["assistant_response"] == "queued"
        assert seen == ["hold", "independent", "queued"]
        assert len(owners) == 3 and None not in owners
    finally:
        release.set()
        await asyncio.gather(held, queued, dropped, return_exceptions=True)
    assert not process_lifecycle.active_request_session_ids(core)
    assert not process_lifecycle.get_session_request_gate(core, "A").locked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scope",
    [
        ExecutionContext(),
        ExecutionContext(session_id="../invalid"),
        ExecutionContext(session_id="a", conversation_id="b"),
    ],
)
async def test_invalid_channel_scope_never_dispatches(scope: ExecutionContext) -> None:
    core = SimpleNamespace(process=AsyncMock(), supports_tool_free_chat=True)
    with pytest.raises(ChatPolicyError):
        await ChatService(core).process(ChatTurn("hello", scope))
    core.process.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_policy_requires_engine_support_and_explicit_grants() -> None:
    scope = ExecutionContext(session_id="task", permission_mode="read_only")
    core = SimpleNamespace(
        process=AsyncMock(return_value={}),
        runtime_config=SimpleNamespace(security_enabled=False),
    )
    service = ChatService(core)
    turn = ChatTurn("hello", scope)
    with pytest.raises(ChatPolicyError, match="unavailable"):
        await service.process(turn)
    with pytest.raises(ChatPolicyError, match="context files"):
        await service.process(replace(turn, context_files=("secrets.txt",)))
    guarded = replace(turn, tools_enabled=True)
    with pytest.raises(ChatPolicyError):
        await service.process(guarded, approval_owner="verified")
    core.runtime_config.security_enabled = True
    with pytest.raises(ChatPolicyError):
        await service.process(guarded)
    with pytest.raises(ChatPolicyError):
        await service.process(
            replace(guarded, scope=ExecutionContext(session_id="task")),
            approval_owner="verified",
        )
    with pytest.raises(ChatPolicyError):
        await service.process_admitted(guarded)
    core.process.assert_not_awaited()
    await service.process(guarded, approval_owner="verified")
    core.process.assert_awaited_once()


def _native_core(runtime: SimpleNamespace) -> ProcessCoreFacade:
    core = ProcessCoreFacade()
    core.engine = runtime.engine
    core.api_client = runtime.api
    core.conversation_manager = core.engine.get_conversation_manager("default")
    core.conversation_manager.get_token_usage = Mock(return_value={})
    core.conversation_manager.conversation.load = Mock(return_value=True)
    core.emit_ui_event = AsyncMock()
    core._ensure_opencode_session_status_heartbeat = Mock()
    core._cancel_opencode_session_status_heartbeat = Mock()
    core._emit_opencode_session_status = AsyncMock()
    return core


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [isolation.NATIVE, isolation.FALLBACK])
async def test_tool_free_channel_excludes_native_and_actionxml_execution(
    engine_runtime: SimpleNamespace,
    config: SimpleNamespace,
) -> None:
    runtime = engine_runtime
    runtime.api.model_config = config
    runtime.handler.get_and_clear_last_tool_call.return_value = {
        "call_id": "one",
        "name": "execute_command",
        "arguments": '{"command":"echo nope"}',
    }
    runtime.provider.side_effect = ["<execute_command>echo nope</execute_command>"]
    core = _native_core(runtime)
    sid = core.conversation_manager.conversation.session.id
    turn = ChatTurn("Read only", ExecutionContext(session_id=sid), streaming=False)
    result = await asyncio.wait_for(ChatService(core).process(turn), 3)
    assert result["action_results"] == []
    assert (
        result["assistant_response"] == "<execute_command>echo nope</execute_command>"
    )
    assert runtime.provider.call_args.args[4] == {}
    runtime.tools.execute_tool.assert_not_called()
    runtime.executor.execute_action.assert_not_awaited()
    core.conversation_manager.conversation.load.assert_called_once_with(
        sid, require_existing_session=True
    )


@pytest.mark.asyncio
async def test_engine_loss_never_falls_back_to_legacy_action_dispatch(
    engine_runtime: SimpleNamespace,
) -> None:
    core = _native_core(engine_runtime)
    core.get_response = AsyncMock()

    def lose_engine(*args: Any, **kwargs: Any) -> bool:
        core.engine = None
        return True

    core.conversation_manager.conversation.load = lose_engine
    sid = core.conversation_manager.conversation.session.id
    turn = ChatTurn("No tools", ExecutionContext(session_id=sid), streaming=False)
    result = await asyncio.wait_for(ChatService(core).process(turn), 3)
    assert result["error"]["code"] == "tool_free_chat_unavailable"
    core.get_response.assert_not_awaited()
    engine_runtime.provider.assert_not_awaited()
