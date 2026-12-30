"""Fault injection for native tool identity, admission and result redelivery."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.engine import Engine
from penguin.llm.runtime import execute_pending_tool_calls
from penguin.llm.tool_delivery import ToolDeliveries, plan_deliveries
from penguin.system.conversation import ConversationSystem
from penguin.system.state import Session
from penguin.tools.runtime import (
    ToolCall,
    ToolExecutionPolicy,
    ToolResult,
    tool_call_record_from_tool_call,
    tool_result_record_from_tool_result,
)

if TYPE_CHECKING:
    from pathlib import Path


def _call(key: str, value: int = 1) -> ToolCall:
    return ToolCall(
        id=key, name="increment", arguments={"value": value}, source="responses"
    )


def _row(key: str, value: int = 1) -> dict[str, Any]:
    return {"call_id": key, "name": "increment", "arguments": {"value": value}}


async def _run(
    rows: list[dict[str, Any]],
    execute: Any,
    *,
    receipts: ToolDeliveries | None = None,
    delivered: list[str] | None = None,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    recorded = [] if delivered is None else delivered
    handler = SimpleNamespace(get_and_clear_pending_tool_calls=lambda: rows)
    return await execute_pending_tool_calls(
        api_client=SimpleNamespace(client_handler=handler),
        tool_manager=SimpleNamespace(execute_tool=execute),
        persist_action_result=lambda _, meta: recorded.append(meta["tool_call_id"]),
        deliveries=receipts,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_same_batch_duplicate_executes_once_and_preserves_empty_outputs():
    counter = []
    delivered = []
    results = await _run(
        [
            _row("one"),
            {**_row("one"), "arguments": '{ "value" : 1 }'},
            _row("two"),
            _row("three", 3),
        ],
        lambda _, args: counter.append(args["value"]) or "",
        delivered=delivered,
    )
    assert counter == [1, 1, 3]
    assert delivered == ["one", "two", "three"]
    assert [result["tool_call_id"] for result in results] == delivered


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", [_row("x", 3), {**_row("x"), "name": "erase"}])
async def test_conflicting_call_ids_reject_whole_batch_before_any_dispatch(conflict):
    observed = []
    results = await _run(
        [_row("safe"), _row("x"), conflict],
        lambda *_: observed.append("executed"),
        prepare_turn=lambda: observed.append("prepared"),
        persist_tool_call_record=lambda _: observed.append("persisted"),
    )
    assert not observed
    assert results[0]["delivery_state"] == "conflict"
    assert "fresh call IDs" in results[0]["result"]


@pytest.mark.asyncio
async def test_mismatched_eager_result_cannot_be_attributed_to_a_new_call():
    plan = await plan_deliveries([_call("x")], prefetched_calls={"x": _call("x", 7)})
    assert not plan.calls
    assert plan.blocked[0]["delivery_state"] == "conflict"


@pytest.mark.asyncio
async def test_concurrent_admission_restart_and_distinct_session(tmp_path: Path):
    started, finish = asyncio.Event(), asyncio.Event()
    count = 0

    async def increment(*_):
        nonlocal count
        count += 1
        started.set()
        await finish.wait()
        return "operator-private-output"

    def ledger(owner="operator-private-session"):
        return ToolDeliveries(Session(id=owner), tmp_path)

    rows = [_row("operator-private-id")]
    task = asyncio.create_task(_run(rows, increment, receipts=ledger()))
    try:
        await asyncio.wait_for(started.wait(), 5)
        duplicate = await _run(rows, increment, receipts=ledger())
        assert duplicate[0]["delivery_state"] == "unknown"
        assert count == 1
    finally:
        finish.set()
        first = await task
    assert first[0]["result"] == "operator-private-output"
    # No Python object or old transcript is shared with this restart.
    duplicate = await _run(rows, increment, receipts=ledger())
    assert duplicate[0]["delivery_state"] == "completed"
    assert "operator-private-output" not in repr(duplicate)
    assert count == 1
    other = await _run(rows, increment, receipts=ledger("second"))
    assert other[0]["result"] == "operator-private-output"
    assert count == 2
    contents = (tmp_path / ".tool-delivery.sqlite3").read_bytes()
    assert b"operator-private" not in contents
    assert b"increment" not in contents


@pytest.mark.asyncio
async def test_batch_rejected_after_conflict_does_not_consume_fresh_ids(tmp_path):
    store = ToolDeliveries(Session(id="a"), tmp_path)
    assert (await store.admit([_call("old")])).calls
    plan = await store.admit([_call("fresh"), _call("old", 2)])
    assert plan.blocked[0]["delivery_state"] == "conflict"
    assert (await store.admit([_call("fresh")])).calls


@pytest.mark.asyncio
async def test_cancel_after_side_effect_leaves_unknown_and_never_reexecutes(tmp_path):
    effect = asyncio.Event()
    calls = []

    async def mutate(*_):
        calls.append(1)
        effect.set()
        await asyncio.Event().wait()

    owner = ToolDeliveries(Session(id="a"), tmp_path)
    task = asyncio.create_task(_run([_row("x")], mutate, receipts=owner))
    await asyncio.wait_for(effect.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    restarted = ToolDeliveries(Session(id="a"), tmp_path)
    reply = await _run([_row("x")], lambda *_: calls.append(2), receipts=restarted)
    assert calls == [1]
    assert reply[0]["delivery_state"] == "unknown"
    assert "Inspect" in reply[0]["result"]


@pytest.mark.asyncio
async def test_storage_failure_denies_launch_without_exposing_paths(tmp_path):
    (tmp_path / ".tool-delivery.sqlite3").mkdir()
    store = ToolDeliveries(Session(id="session"), tmp_path)
    calls = []
    result = await _run([_row("x")], lambda *_: calls.append(1), receipts=store)
    assert not calls
    assert result[0]["delivery_state"] == "unavailable"
    assert str(tmp_path) not in repr(result)


@pytest.mark.asyncio
async def test_policy_exclusion_does_not_create_a_receipt(tmp_path):
    store = ToolDeliveries(Session(id="session"), tmp_path)
    seen = []
    await _run(
        [_row("one"), _row("two", 2)],
        lambda _, args: seen.append(args["value"]),
        receipts=store,
        execution_policy=ToolExecutionPolicy(max_calls=1),
    )
    await _run(
        [_row("two", 2)], lambda _, args: seen.append(args["value"]), receipts=store
    )
    assert seen == [1, 2]


@pytest.mark.asyncio
async def test_imported_session_keeps_history_without_local_sqlite(tmp_path):
    previous = Session(id="a")
    call = _call("previous")
    previous.add_tool_call_record(tool_call_record_from_tool_call(call))
    owner = ToolDeliveries(previous, tmp_path)
    assert (await owner.admit([call])).blocked[0]["delivery_state"] == "unknown"
    result = ToolResult(
        call_id=call.id, name=call.name, status="completed", output="retained"
    )
    previous.add_tool_result_record(
        tool_result_record_from_tool_result(result, tool_call=call)
    )
    assert (await owner.admit([call])).blocked[0]["delivery_state"] == "completed"
    conflict = await owner.admit([_call("previous", 42)])
    assert conflict.blocked[0]["delivery_state"] == "conflict"
    assert not list(tmp_path.iterdir())


def test_late_duplicate_does_not_attach_to_new_user_turn():
    session = Session()
    conversation = ConversationSystem(
        session_manager=SimpleNamespace(
            current_session=session,
            mark_session_modified=lambda _: None,
            check_session_boundary=lambda _: False,
        )
    )
    conversation.session = session
    first = conversation.add_action_result(
        "increment", "done", tool_call_id="x", tool_arguments='{"value":1}'
    )
    conversation.add_message("user", "Resume")
    again = conversation.add_action_result(
        "increment", "done", tool_call_id="x", tool_arguments='{ "value": 1 }'
    )
    assert first is again
    with pytest.raises(ValueError, match="Conflicting result"):
        conversation.add_action_result(
            "increment", "different", tool_call_id="x", tool_arguments='{"value":1}'
        )
    assert [row.role for row in session.messages] == ["assistant", "tool", "user"]


@pytest.mark.asyncio
async def test_engine_retry_does_not_leave_an_empty_holder_or_republish(tmp_path):
    session = Session()
    conversation = ConversationSystem(
        session_manager=SimpleNamespace(
            current_session=session,
            base_path=tmp_path,
            mark_session_modified=lambda _: None,
            check_session_boundary=lambda _: False,
        )
    )
    conversation.session = session
    conversation.add_message("user", "Increment once")
    cm = SimpleNamespace(
        conversation=conversation,
        get_current_session=lambda: session,
        add_action_result=conversation.add_action_result,
    )
    engine = Engine.__new__(Engine)
    engine._tool_execution_policy = Mock(return_value=ToolExecutionPolicy())
    engine._persist_tool_image_artifacts = Mock()
    engine._emit_tool_event = AsyncMock()
    handler = SimpleNamespace(get_and_clear_pending_tool_calls=lambda: [_row("add")])
    client = SimpleNamespace(client_handler=handler)
    manager = SimpleNamespace(execute_tool=Mock(return_value="done"))
    first = await engine._handle_responses_tool_calls(client, manager, cm)
    assert first[0]["result"] == "done"
    conversation.add_message("user", "What happened?")
    replay = await engine._handle_responses_tool_calls(client, manager, cm)
    assert replay[0]["delivery_state"] == "completed"
    assert [m.role for m in session.messages] == ["user", "assistant", "tool", "user"]
    assert len(session.tool_call_records) == len(session.tool_result_records) == 1
    manager.execute_tool.assert_called_once()
    engine._emit_tool_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_transcript_after_a_mutation_does_not_report_success(tmp_path):
    owner = ToolDeliveries(Session(id="a"), tmp_path)
    effects = []

    def lose_transcript(*_):
        raise OSError("storage not available")

    result = await _run(
        [_row("x")],
        lambda *_: effects.append(1) or "done",
        receipts=owner,
        persist_tool_result_record=lose_transcript,
    )
    assert result[0]["delivery_state"] == "unknown"
    replay = await _run(
        [_row("x")],
        lambda *_: effects.append(2),
        receipts=ToolDeliveries(Session(id="a"), tmp_path),
    )
    assert replay[0]["delivery_state"] == "unknown"
    assert effects == [1]
