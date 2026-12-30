"""A scoped conversation follows its own store object through an Engine turn."""

from __future__ import annotations

import asyncio
import gc
import weakref
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime.streaming_facade import StreamingCoreFacade
from penguin.engine import Engine, EngineSettings, _ScopedConversationManager
from penguin.llm.stream_handler import AgentStreamingStateManager
from penguin.system.conversation import ConversationSystem
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session

if TYPE_CHECKING:
    from pathlib import Path


def _runtime(store: SessionManager) -> tuple[Any, Any, Any]:
    core = StreamingCoreFacade()
    core._stream_manager = AgentStreamingStateManager()
    core.emit_ui_event = AsyncMock()
    core._runmode_stream_callback = None
    core._find_session_store = Mock(
        side_effect=AssertionError("An admitted turn must retain its own store")
    )
    conversation = ConversationSystem(session_manager=store)
    manager = SimpleNamespace(
        core=core,
        conversation=conversation,
        get_agent_conversation=lambda *_args, **_kwargs: conversation,
    )
    core.conversation_manager = manager
    engine = Engine(EngineSettings(), manager, Mock(), Mock(), Mock())
    return engine, manager, _ScopedConversationManager(manager, "default")


@pytest.mark.asyncio
async def test_native_stream_and_tool_result_share_one_managed_transcript(
    tmp_path: Path,
) -> None:
    store = SessionManager(str(tmp_path), auto_save_interval=0)
    engine, base, scoped = _runtime(store)
    assert scoped.conversation is not base.conversation
    sid = scoped.get_current_session().id
    try:
        scoped.conversation.prepare_conversation("question")
        await base.core._handle_stream_chunk(
            "checking", agent_id="default", session_id=sid
        )
        await engine._finalize_streaming_response(scoped, "checking", True, "default")
        await asyncio.gather(*base.core._opencode_background_tasks)
        scoped.add_action_result(
            "read_file", "result", tool_call_id="call_1", tool_arguments="{}"
        )
        assert scoped.save()
    finally:
        store.close()

    reader = SessionManager(str(tmp_path), auto_save_interval=0)
    restored = reader.load_session(sid)
    assert restored is not None
    assert [(m.role, m.content) for m in restored.messages] == [
        ("user", "question"),
        ("assistant", "checking"),
        ("tool", "result"),
    ]
    assert restored.messages[1].metadata["tool_calls"][0]["id"] == "call_1"
    assert restored.messages[2].metadata["tool_call_id"] == "call_1"


def test_scoped_session_switch_does_not_mutate_the_base_view(tmp_path: Path) -> None:
    store = SessionManager(str(tmp_path), auto_save_interval=0)
    _, base, scoped = _runtime(store)
    original = base.conversation.session
    other = store.create_session()
    assert scoped.conversation.load(other.id)
    scoped.conversation.add_assistant_message("isolated")
    assert scoped.save()
    assert not original.messages
    assert base.conversation.session is original
    assert [m.content for m in other.messages] == ["isolated"]
    store.close()


@pytest.mark.parametrize("operation", ["replace", "delete"])
@pytest.mark.parametrize("evicted", [False, True])
def test_old_scoped_writers_cannot_resurrect_session_history(
    tmp_path: Path, operation: str, evicted: bool
) -> None:
    store = SessionManager(
        str(tmp_path), auto_save_interval=0, max_sessions_in_memory=1
    )
    _, _, scoped = _runtime(store)
    old = scoped.get_current_session()
    sid = old.id
    scoped.conversation.add_assistant_message("stale")
    if evicted:
        store.create_session()
        assert sid not in store.sessions
    if operation == "replace":
        replacement = Session(id=sid, metadata={"title": "kept"})
        assert store.adopt_current_session(replacement)
    else:
        assert store.delete_session(sid)

    assert not scoped.save()
    with pytest.raises(ValueError, match=r"replaced|deleted"):
        scoped.conversation.add_assistant_message("late callback")
    with pytest.raises(ValueError, match=r"replaced|deleted"):
        scoped.add_action_result("other_tool", "late result", tool_call_id="late")
    assert not old.tool_result_records
    with pytest.raises(ValueError, match=r"replaced|deleted"):
        store.track_modified_session(old)
    with pytest.raises(ValueError, match=r"replaced|deleted"):
        store.request_save(old)
    store.close()

    reader = SessionManager(str(tmp_path), auto_save_interval=0)
    if operation == "replace":
        restored = reader.load_session(sid)
        assert restored is not None and restored.metadata["title"] == "kept"
        assert not restored.messages
    else:
        assert reader.read_session(sid).status == "missing"


@pytest.mark.asyncio
async def test_replaced_session_cannot_receive_the_old_stream(tmp_path: Path) -> None:
    store = SessionManager(str(tmp_path), auto_save_interval=0)
    engine, base, scoped = _runtime(store)
    sid = scoped.get_current_session().id
    await base.core._handle_stream_chunk("old", agent_id="default", session_id=sid)
    replacement = Session(id=sid)
    assert store.adopt_current_session(replacement)
    with pytest.raises(ValueError, match=r"replaced|deleted"):
        await engine._finalize_streaming_response(scoped, "old", True, "default")
    await asyncio.gather(*base.core._opencode_background_tasks)
    assert not base.core._stream_manager.get_active_agents()
    assert not replacement.messages
    fresh = _ScopedConversationManager(base, "default")
    assert fresh.get_current_session() is replacement
    store.close()


def test_ownership_entries_do_not_keep_transcripts_alive(tmp_path: Path) -> None:
    store = SessionManager(str(tmp_path), auto_save_interval=0)
    session = store.create_session()
    ref = weakref.ref(session)
    assert store.delete_session(session.id)
    del session
    gc.collect()
    assert ref() is None
    assert not store._live_sessions
    assert not store._retired_sessions
    store.close()
