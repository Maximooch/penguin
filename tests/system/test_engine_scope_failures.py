"""A failed request must never fall back to a shared conversation pointer."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime.conversations import resolve_conversation_manager
from penguin.engine import _CURRENT_ENGINE_RUN_STATE, Engine, EngineSettings
from penguin.engine_runtime.errors import ConversationScopeError
from penguin.system.conversation import ConversationSystem
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session

if TYPE_CHECKING:
    from pathlib import Path


def _engine(manager: Any) -> Engine:
    engine = Engine(EngineSettings(), manager, Mock(), Mock(), Mock())
    engine._llm_step = AsyncMock(side_effect=AssertionError("Unexpected LLM request"))
    return engine


class _Uncopyable(SimpleNamespace):
    def __copy__(self) -> Any:
        raise RuntimeError("private selection diagnostic")


class _Shared(SimpleNamespace):
    def __copy__(self) -> Any:
        return self


class _IgnoredBinding(SimpleNamespace):
    def __setattr__(self, name: str, value: Any) -> None:
        if name == "session" and hasattr(self, "session"):
            return
        super().__setattr__(name, value)


class _WrongOwner:
    def session_for_request(self, session: Any) -> Session:
        return Session()


@pytest.mark.parametrize(
    ("kind", "view"),
    [
        ("selection", SimpleNamespace),
        ("missing", SimpleNamespace),
        ("conversation", _Uncopyable),
        ("conversation", _Shared),
        ("conversation", _IgnoredBinding),
        ("session", _Uncopyable),
        ("session", _Shared),
        ("store", SimpleNamespace),
    ],
)
@pytest.mark.asyncio
async def test_scope_failure_aborts_before_preparation_and_rolls_back(
    kind: str, view: type[SimpleNamespace]
) -> None:
    session = (view if kind == "session" else SimpleNamespace)(
        id="private", messages=[]
    )
    selected = (view if kind == "conversation" else SimpleNamespace)(
        session=session,
        prepare_conversation=Mock(),
        session_manager=_WrongOwner() if kind == "store" else None,
    )
    select = Mock(return_value=None if kind == "missing" else selected)
    if kind == "selection":
        select.side_effect = RuntimeError("private selection diagnostic")
    base = SimpleNamespace(session=Session(), prepare_conversation=Mock())
    manager = SimpleNamespace(conversation=base, get_agent_conversation=select)
    engine = _engine(manager)
    owner = SimpleNamespace(engine=engine, conversation_manager=manager)
    previous = _CURRENT_ENGINE_RUN_STATE.get()
    context = ExecutionContext(request_id="request-a", session_id="private")
    with execution_context_scope(context):
        with pytest.raises(ConversationScopeError) as error:
            resolve_conversation_manager(owner, None, log=Mock())
        assert "private" not in str(error.value)
        assert error.value.code == "CONVERSATION_SCOPE_UNAVAILABLE"
        with pytest.raises(ConversationScopeError):
            await engine.run_single_turn("do not append")
        assert _CURRENT_ENGINE_RUN_STATE.get() is previous
        assert get_current_execution_context() is context
        assert not engine._pending_scoped_conversation_managers
    selected.prepare_conversation.assert_not_called()
    base.prepare_conversation.assert_not_called()
    engine._llm_step.assert_not_called()
    assert not selected.session.messages and not base.session.messages

    # A subsequent healthy request is not poisoned by the failed attempt.
    select.side_effect = None
    select.return_value = SimpleNamespace(session=Session())
    with engine._run_state_scope("default"):
        next_view = engine.get_conversation_manager()
        assert next_view.conversation is not select.return_value
        assert next_view.get_current_session() is not select.return_value.session


@pytest.mark.parametrize("operation", ["replace", "delete"])
@pytest.mark.parametrize("stage", ["preload", "active"])
@pytest.mark.asyncio
async def test_stale_preload_cannot_run_against_the_replacement(
    tmp_path: Path, operation: str, stage: str
) -> None:
    store = SessionManager(str(tmp_path), auto_save_interval=0)
    try:
        conversation = ConversationSystem(session_manager=store)
        original = conversation.session
        manager = SimpleNamespace(conversation=conversation)
        engine = _engine(manager)
        context = ExecutionContext(request_id="request", session_id=original.id)
        replacement = Session(id=original.id)
        with execution_context_scope(context):
            initial = engine.get_conversation_manager()
            engine.prime_scoped_conversation_manager("default", initial)
            with engine._run_state_scope("default") as run:
                if stage == "active":
                    assert engine.get_conversation_manager() is initial
                if operation == "replace":
                    assert store.adopt_current_session(replacement)
                else:
                    assert store.delete_session(original.id)
                with pytest.raises(ConversationScopeError):
                    engine._resolve_components("default")
                assert not engine._pending_scoped_conversation_managers
                if stage == "preload":
                    assert not run.scoped_conversation_managers
            if operation == "replace":
                fresh = engine.get_conversation_manager()
                assert fresh.get_current_session() is replacement
            else:
                with pytest.raises(ConversationScopeError):
                    await engine.run_response("do not restore a deleted session")
        assert not replacement.messages and not original.messages
        assert conversation.session is original
        engine._llm_step.assert_not_called()
    finally:
        store.close()


@pytest.mark.parametrize("mismatch", ["manager", "agent", "unscoped"])
def test_reject_foreign_preloaded_view_without_caching_it(mismatch: str) -> None:
    manager = SimpleNamespace(conversation=SimpleNamespace(session=Session()))
    engine = _engine(manager)
    with execution_context_scope(ExecutionContext(request_id="request")):
        if mismatch == "unscoped":
            pending = manager
        elif mismatch == "agent":
            engine.register_agent(agent_id="other", conversation_manager=manager)
            pending = engine.get_conversation_manager("other")
        else:
            another = SimpleNamespace(conversation=SimpleNamespace(session=Session()))
            pending = _engine(another).get_conversation_manager("default")
        engine.prime_scoped_conversation_manager("default", pending)
        with engine._run_state_scope("default") as run:
            with pytest.raises(ConversationScopeError):
                engine.get_conversation_manager("default")
            assert not run.scoped_conversation_managers
            assert not engine._pending_scoped_conversation_managers
