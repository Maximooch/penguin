"""Run provider failures through real Engine lifecycle and event boundaries."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from penguin.system.execution_context import ExecutionContext, execution_context_scope

from .fake_openrouter import RouterWire, stream
from .sse import USAGE, answer, chunk, error, events, tool_fragment
from .test_replay import _engine

if TYPE_CHECKING:
    from penguin.system.state import Session


class _TranscriptStore:
    """An isolated request view writes to the one test-owned transcript."""

    def __init__(self, session: Session) -> None:
        self.current_session = session

    def session_for_request(self, session: Session) -> Session:
        assert session is self.current_session
        return session

    def mark_session_modified(self, session_id: str) -> None:
        assert session_id == self.current_session.id

    def check_session_boundary(self, session: Session) -> bool:
        assert session is self.current_session
        return False

    def save_session(self, session: Session) -> bool:
        assert session is self.current_session
        return True


def _runtime(wire: RouterWire) -> tuple[Any, Any, Any, Any]:
    execute = Mock(return_value="ok")
    engine, session = _engine(wire, execute)
    engine.settings.backoff_seconds = 0
    manager = engine.conversation_manager
    manager.get_current_session = lambda: session
    manager.conversation.session_manager = _TranscriptStore(session)
    manager.core = SimpleNamespace(
        emit_ui_event=AsyncMock(),
        abort_streaming_message=Mock(),
        finalize_streaming_message=Mock(return_value=None),
    )
    return engine, session, manager.core, execute


async def _run(engine: Any, wire: RouterWire, *, single: bool) -> dict[str, Any]:
    """Prime the request manager as the web process dispatcher does."""
    manager = engine.conversation_manager
    with execution_context_scope(
        ExecutionContext(
            session_id=manager.get_current_session().id,
            request_id="request-a",
            agent_id="default",
        )
    ):
        view = engine.get_conversation_manager("default")
        assert view.conversation is not manager.conversation
        assert view.get_current_session() is manager.get_current_session()
        engine.prime_scoped_conversation_manager("default", view)
        run = engine.run_single_turn if single else engine.run_response
        return await run("hello", streaming=True, stream_callback=wire.collect)


def _events(core: Any) -> list[dict[str, Any]]:
    return [
        call.args[1]
        for call in core.emit_ui_event.await_args_list
        if call.args[0] == "opencode_event"
        and call.args[1]["type"].startswith("provider.")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
async def test_engine_reports_a_failed_step_without_persisting_an_answer(
    wire: RouterWire, single: bool
) -> None:
    engine, session, core, execute = _runtime(wire)
    engine.settings.retry_attempts = 1
    wire.responses.extend(
        httpx.Response(503, json=error(503, "synthetic-sensitive-body"))
        for _ in range(2)
    )
    result = await _run(engine, wire, single=single)
    assert result["assistant_response"] == ""
    assert result["status"] == "provider_recoverable_error"
    assert result["recoverable"]
    assert result["error"]["category"] == "provider_unavailable"
    records = session.llm_request_lifecycles
    assert [r["attempt"] for r in records] == [1, 2]
    assert records[1]["previous_request_id"] == records[0]["request_id"]
    assert all(r["status"] == "failed" for r in records)
    notices = _events(core)
    assert [n["type"] for n in notices] == ["provider.retry", "provider.error"]
    for notice in notices:
        properties = notice["properties"]
        assert properties["requestID"] == "request-a"
        assert properties["sessionID"] == session.id
        assert properties["attempt"] == properties["max_attempts"] == 2
        assert properties["attempt_group_id"] == records[0]["attempt_group_id"]
    assert (
        notices[-1]["properties"]["diagnostic_id"] == result["error"]["diagnostic_id"]
    )
    assert "synthetic-sensitive-body" not in repr((result, notices))
    assert not [m for m in session.messages if m.role == "assistant"]
    assert core.abort_streaming_message.call_count == 2
    core.finalize_streaming_message.assert_not_called()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_engine_recovery_commits_only_the_successful_attempt(
    wire: RouterWire,
) -> None:
    engine, session, core, _ = _runtime(wire)
    wire.responses.extend(
        [
            stream(
                events(chunk(reasoning="uncommitted"), done=False), httpx.ReadError("")
            ),
            answer("final answer"),
        ]
    )
    result = await _run(engine, wire, single=True)
    assert result["assistant_response"] == "final answer"
    assert [n["type"] for n in _events(core)] == ["provider.retry"]
    assert core.abort_streaming_message.call_count == 1
    assert core.finalize_streaming_message.call_count == 1
    assert [m.content for m in session.messages if m.role == "assistant"] == [
        "final answer"
    ]
    assert [r["status"] for r in session.llm_request_lifecycles] == [
        "disconnected",
        "completed",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [True, False])
async def test_engine_interrupted_tool_or_text_has_no_retry_or_side_effect(
    wire: RouterWire, tool: bool
) -> None:
    engine, session, core, execute = _runtime(wire)
    delta = (
        tool_fragment(0, '{"path":"a.py"}', call_id="a", name="read_file")
        if tool
        else chunk(content="discard")
    )
    wire.responses.append(stream(events(delta, done=False), httpx.ReadError("lost")))
    result = await _run(engine, wire, single=False)
    assert result["assistant_response"] == ""
    assert result["error"]["partial_output"] is (not tool)
    assert [n["type"] for n in _events(core)] == ["provider.error"]
    assert not [m for m in session.messages if m.role in {"assistant", "tool"}]
    assert session.tool_call_records == []
    assert session.tool_result_records == []
    assert len(wire.requests) == 1
    assert not wire.gateway.has_pending_tool_call()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_long_run_releases_each_failed_or_cancelled_turn(
    wire: RouterWire,
) -> None:
    """Reuse the same client, engine, tool queue and session across 24 turns."""
    engine, session, core, execute = _runtime(wire)
    committed = []
    for index in range(24):
        phase = index % 4
        final = f"answer {index}"
        pending = tool_fragment(
            0, '{"path":"a.py"}', call_id=f"incomplete_{index}", name="read_file"
        )
        if phase == 0:
            # A syntactically valid fragment never becomes a runnable call
            # without a terminal provider event.
            response = stream(events(pending, done=False), asyncio.Event())
            source = response.stream
            wire.responses.append(response)
            task = asyncio.create_task(_run(engine, wire, single=True))
            await asyncio.wait_for(source.waiting.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert source.closed
        elif phase == 1:
            wire.responses.append(
                stream(
                    events(chunk(content="temporary"), done=False), httpx.ReadError("")
                )
            )
            result = await _run(engine, wire, single=False)
            assert result["status"] == "provider_recoverable_error"
            assert result["assistant_response"] == ""
        else:
            if phase == 2:
                wire.responses.extend(
                    [
                        stream(
                            events(chunk(reasoning="temporary"), done=False),
                            httpx.ReadError(""),
                        ),
                        answer(final),
                    ]
                )
            else:
                wire.responses.append(
                    stream(
                        events(
                            chunk(content=final),
                            {**chunk(finish="stop"), "usage": USAGE},
                        )
                    )
                )
            result = await _run(engine, wire, single=True)
            assert result["assistant_response"] == final
            committed.append(final)
        assert not wire.gateway.has_pending_tool_call()
        assert [
            m.content for m in session.messages if m.role == "assistant"
        ] == committed
        assert session.tool_call_records == [] and session.tool_result_records == []
    records = session.llm_request_lifecycles
    assert len(records) == len(wire.requests) == 30
    assert len({r["request_id"] for r in records}) == 30
    assert len({r["attempt_group_id"] for r in records}) == 24
    assert sum(r["status"] == "cancelled" for r in records) == 6
    assert core.finalize_streaming_message.call_count == 12
    assert core.abort_streaming_message.call_count == 18
    assert "temporary" not in repr(wire.bodies)
    assert "incomplete_" not in repr(wire.bodies)
    execute.assert_not_called()
