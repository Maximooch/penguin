"""Provider state crosses accepted steps but never unrelated executions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from penguin.llm.codex_routing import CURRENT_CODEX_ROUTING, CodexRouting
from penguin.llm.provider_turn import (
    ProviderRunState,
    ProviderTurn,
    steer_active_response,
)
from penguin.llm.tool_journal import ToolJournal
from penguin.system.state import Session
from penguin.tools.runtime import ToolCall, ToolResult


def _manager() -> SimpleNamespace:
    session = Session()
    manager = SimpleNamespace(save_session=Mock(return_value=True))
    return SimpleNamespace(
        conversation=SimpleNamespace(session=session, session_manager=manager)
    )


def _turn(
    state: ProviderRunState,
    manager: SimpleNamespace,
    *,
    provider: str = "openai",
    agent: str = "main",
    client: object = None,
    model: str = "example",
) -> ProviderTurn:
    return state.prepare_turn(
        model_config=SimpleNamespace(provider=provider, model=model),
        api_client=client,
        manager=manager,
        session=manager.conversation.session,
        engine_id=17,
        agent_id=agent,
    )


def test_routing_is_per_agent_and_run_while_continuation_survives_clones() -> None:
    manager = _manager()
    state = ProviderRunState()
    first = _turn(state, manager).routing
    assert first
    first.capture("opaque-state")
    first.continuation.response_id = "resp_old"
    second = _turn(state, manager).routing
    assert second is first
    assert second.turn_state == "opaque-state"
    clone = _manager()
    clone.conversation.session = manager.conversation.session
    clone._replay_owner = manager.conversation
    later = _turn(ProviderRunState(), clone).routing
    assert later and later is not first
    assert later.turn_state is None
    assert later.continuation is first.continuation
    assert later.spending is not first.spending
    other = _turn(state, manager, agent="other").routing
    assert other and other.continuation is not first.continuation
    assert other.socket_key != first.socket_key
    assert other.spending is first.spending


@pytest.mark.asyncio
async def test_cancellation_restores_and_masks_nested_routes() -> None:
    parent = CodexRouting("parent")
    token = CURRENT_CODEX_ROUTING.set(parent)
    entered = asyncio.Event()

    async def child() -> None:
        state, manager = ProviderRunState(), _manager()
        turn = _turn(state, manager)
        try:
            with turn.activate():
                assert CURRENT_CODEX_ROUTING.get() is turn.routing
                with _turn(state, manager, provider="anthropic").activate():
                    assert CURRENT_CODEX_ROUTING.get() is None
                assert CURRENT_CODEX_ROUTING.get() is turn.routing
                entered.set()
                await asyncio.Event().wait()
        finally:
            assert CURRENT_CODEX_ROUTING.get() is parent

    try:
        task = asyncio.create_task(child())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert CURRENT_CODEX_ROUTING.get() is parent
    finally:
        CURRENT_CODEX_ROUTING.reset(token)


def test_replay_views_are_scoped_and_only_updated_after_admission() -> None:
    state, manager = ProviderRunState(), _manager()
    client = SimpleNamespace(get_last_response_result=Mock(return_value=None))

    def step(**kwargs: object) -> ProviderTurn:
        return _turn(state, manager, provider="openrouter", client=client, **kwargs)

    turn = step()
    assert turn.replay and turn.replay is step().replay
    assert turn.replay is not step(model="other").replay
    assert turn.replay is not step(agent="other").replay
    with turn.activate():
        assert CURRENT_CODEX_ROUTING.get() is None
    client.get_last_response_result.assert_not_called()
    turn.accept()
    client.get_last_response_result.assert_called_once_with()
    assert (
        turn.replay
        is not _turn(state, manager, provider="openrouter", client=object()).replay
    )


def test_steering_uses_the_same_provider_socket_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _manager()
    route = _turn(ProviderRunState(), manager).routing
    assert route
    steer = Mock(return_value=True)
    monkeypatch.setattr("penguin.llm.openai_socket.steer_active", steer)
    assert steer_active_response(17, "main", manager.conversation.session.id, "change")
    steer.assert_called_once_with(route.socket_key, "change")


@pytest.mark.parametrize("stage", ["checkpoint", "intent", "result"])
def test_durable_tool_journal_refuses_to_continue_on_failed_write(stage: str) -> None:
    manager = _manager()
    conversation = manager.conversation
    route = _turn(ProviderRunState(), manager).routing
    assert route and route.checkpoint
    save = conversation.session_manager.save_session
    journal = ToolJournal(conversation, conversation.session)
    call = ToolCall("call-1", "write_file", {}, "responses")
    if stage == "checkpoint":
        save.return_value = False
        with pytest.raises(RuntimeError, match="checkpoint"):
            route.checkpoint("resp_one")
        return
    route.checkpoint("resp_one")
    if stage == "intent":
        save.return_value = False
        with pytest.raises(RuntimeError, match="before execution"):
            journal.record_call(call)
    else:
        journal.record_call(call)
        save.return_value = False
        with pytest.raises(RuntimeError, match="tool result"):
            journal.record_result(
                call, ToolResult("call-1", "write_file", "completed", "ok")
            )
    # A failed save never authorizes a second dispatch.
    with pytest.raises(RuntimeError, match="repeat"):
        journal.record_call(call)
