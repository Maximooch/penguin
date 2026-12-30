"""Stream ownership stays stable through callback, commit, abort and retry."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime.process_streaming import prepare_engine_process_context
from penguin.core_runtime.stream_scope import StreamScope, resolve_stream_scope
from penguin.core_runtime.streaming_facade import StreamingCoreFacade
from penguin.engine import Engine, EngineSettings
from penguin.llm.stream_handler import AgentStreamingStateManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import Session

_ADMITTED = ExecutionContext(
    session_id="session-a", conversation_id="conversation-a", agent_id="default"
)
_OTHER = ExecutionContext(
    session_id="session-b", conversation_id="conversation-b", agent_id="reviewer"
)


def _fixture() -> tuple[StreamingCoreFacade, Any, Any]:
    owner = StreamingCoreFacade()
    session = Session(id="session-a")
    conversation = SimpleNamespace(
        session=session,
        add_assistant_message=Mock(),
        get_formatted_messages=lambda **_kwargs: [{"role": "user", "content": "hello"}],
    )
    manager = SimpleNamespace(
        core=owner,
        get_current_session=lambda: conversation.session,
        conversation=conversation,
        current_agent_id="default",
    )
    owner.engine = Engine(EngineSettings(), manager, Mock(), Mock(), Mock())
    owner.conversation_manager = manager
    owner._stream_manager = AgentStreamingStateManager()
    owner._runmode_stream_callback = None
    owner.emit_ui_event = AsyncMock()
    owner._find_session_store = Mock(
        return_value=(session, SimpleNamespace(request_save=Mock(return_value=True)))
    )
    return owner, manager, session


def _admit(owner: Any, manager: Any, *, context: Any = _ADMITTED) -> Any:
    return prepare_engine_process_context(
        owner,
        conversation_manager=manager,
        conversation_id=None,
        agent_id=None,
        streaming=True,
        stream_callback=None,
        execution_context=context,
        log=logging.getLogger(__name__),
    )


@pytest.mark.parametrize(
    ("hints", "expected"),
    [
        ({}, StreamScope("reviewer", "session-b", "conversation-b")),
        ({"stream_scope_id": "a:worker"}, StreamScope("worker", "a", "a")),
        ({"stream_scope_id": "worker"}, StreamScope("worker", None, None)),
        ({"session_id": "a", "agent_id": "worker"}, StreamScope("worker", "a", "a")),
        ({"conversation_id": "a"}, StreamScope("reviewer", "a", "a")),
    ],
)
def test_explicit_stream_identity_precedes_ambient_context(
    hints: dict[str, str], expected: StreamScope
) -> None:
    assert resolve_stream_scope(execution_context=_OTHER, **hints) == expected


@pytest.mark.parametrize("hints", [{"session_id": "other"}, {"agent_id": "other"}])
def test_conflicting_explicit_identifiers_cannot_redirect_persistence(
    hints: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="Conflicting"):
        resolve_stream_scope(stream_scope_id="a:worker", **hints)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["success", "error", "cancel", "finalize_cancel"])
@pytest.mark.parametrize("context", [_ADMITTED, None])
async def test_engine_callbacks_keep_the_admitted_scope_after_a_switch(
    terminal: str, context: ExecutionContext | None
) -> None:
    """Run a whole Engine step with another conversation active at completion."""
    owner, manager, session = _fixture()
    engine = owner.engine
    engine._resolve_components = Mock(
        return_value=(
            manager,
            engine.api_client,
            engine.tool_manager,
            engine.action_executor,
        )
    )
    admitted = _admit(owner, manager, context=context)
    assert admitted.stream_scope_id == "session-a:default"
    owner._stream_manager.handle_chunk("other", agent_id="session-b:reviewer")

    async def respond(*args: Any, **kwargs: Any) -> str:
        manager.conversation.session = Session(id="session-b")
        await admitted.stream_callback("original", "assistant")
        if terminal == "error":
            raise RuntimeError("provider failed")
        if terminal == "cancel":
            raise asyncio.CancelledError
        return "original"

    engine._call_llm_with_retry = respond
    if terminal == "finalize_cancel":
        engine._inject_reasoning_fallback_note = AsyncMock(
            side_effect=asyncio.CancelledError
        )
    with execution_context_scope(_OTHER), engine._run_state_scope("default"):
        call = engine._llm_step(
            streaming=True,
            stream_callback=admitted.stream_callback,
            agent_id="default",
            tools_enabled=False,
        )
        if terminal == "success":
            response = await call
            assert response["assistant_response"] == "original"
        else:
            exc = RuntimeError if terminal == "error" else asyncio.CancelledError
            with pytest.raises(exc):
                await call
    await asyncio.gather(*owner._opencode_background_tasks)
    assert owner._stream_manager.get_active_agents() == ["session-b:reviewer"]
    assert [m.content for m in session.messages] == (
        ["original"] if terminal == "success" else []
    )
    manager.conversation.add_assistant_message.assert_not_called()
    events = [
        call.args[1]
        for call in owner.emit_ui_event.await_args_list
        if call.args[0] == "stream_chunk"
    ]
    assert events and events[-1]["is_final"]
    assert {event["session_id"] for event in events} == {"session-a"}
    assert {event["conversation_id"] for event in events} == (
        {"conversation-a"} if context else {"session-a"}
    )
    assert {event["agent_id"] for event in events} == {"default"}


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_identical_non_chunk_turns_have_independent_commits(
    streaming: bool,
) -> None:
    owner, manager, session = _fixture()
    session.messages.append(SimpleNamespace(role="assistant", content="same"))
    await owner.engine._finalize_streaming_response(manager, "same", streaming)
    manager.conversation.add_assistant_message.assert_called_once_with("same")


@pytest.mark.asyncio
async def test_failed_save_never_appends_a_second_copy_via_fallback() -> None:
    owner, manager, session = _fixture()
    owner._find_session_store.return_value[1].request_save.return_value = False
    manager.conversation.add_message = Mock()
    callback = _admit(owner, manager).stream_callback
    await callback("once")
    with pytest.raises(OSError, match="Could not save"):
        await owner.engine._finalize_streaming_response(manager, "once", True)
    manager.conversation.add_message.assert_not_called()
    manager.conversation.add_assistant_message.assert_not_called()
    assert [m.content for m in session.messages] == ["once"]
