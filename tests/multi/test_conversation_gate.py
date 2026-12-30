"""Process calls serialize the selected conversation, including direct child runs."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import MethodType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime import process_lifecycle, token_usage_runtime
from penguin.core_runtime.process_facade import ProcessCoreFacade
from penguin.multi.controller import agent_tree_for
from penguin.multi.messaging import send_messages
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from tests.llm.openrouter_wire.fake_openrouter import ScriptedStream

from .responses_wire import ResponsesTree, reply, tool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def wire(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ResponsesTree]:
    runtime = ResponsesTree(core, monkeypatch)
    core.process = MethodType(ProcessCoreFacade.process, core)
    core._emit_opencode_user_message_with_metadata = AsyncMock()
    core._emit_opencode_session_status = AsyncMock()
    core._ensure_opencode_session_status_heartbeat = Mock()
    core._cancel_opencode_session_status_heartbeat = Mock()
    monkeypatch.setattr(
        token_usage_runtime, "collect_process_token_usage", AsyncMock(return_value={})
    )
    sid = core.conversation_manager.get_current_session().id
    with execution_context_scope(ExecutionContext(session_id=sid, agent_id="default")):
        try:
            yield runtime
        finally:
            await runtime.close()


def _sid(wire: ResponsesTree) -> str:
    return wire.core.conversation_manager.get_current_session().id


def _hold(wire: ResponsesTree, agent: str) -> tuple[ScriptedStream, asyncio.Event]:
    release = asyncio.Event()
    delayed = reply("first complete", gate=release)
    body = delayed.stream
    assert isinstance(body, ScriptedStream)
    wire.script[agent].append(delayed)
    return body, release


@pytest.mark.asyncio
async def test_same_conversation_mismatched_tracking_scopes_and_cancelled_waiter(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    body, release = _hold(wire, "default")
    wire.script["default"].append(reply("second complete"))
    first = asyncio.create_task(core.process("first"))
    await asyncio.wait_for(body.waiting.wait(), 3)
    gate = process_lifecycle.get_session_request_gate(core, sid)
    assert gate.locked()
    with execution_context_scope(
        ExecutionContext(session_id="different", agent_id="default")
    ):
        cancelled = asyncio.create_task(core.process("drop", conversation_id=sid))
        second = asyncio.create_task(core.process("second", conversation_id=sid))
    try:
        await asyncio.sleep(0)
        assert not cancelled.done() and not second.done()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert len(wire.requests["default"]) == 1
        assert core._emit_opencode_user_message_with_metadata.await_count == 1
        assert gate.locked()
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert [r["assistant_response"] for r in results] == [
        "first complete",
        "second complete",
    ]
    assert not gate.locked()
    assert wire.peak == 1
    assert not process_lifecycle.active_request_session_ids(core)
    assert core._emit_opencode_user_message_with_metadata.await_count == 2


@pytest.mark.asyncio
async def test_direct_distinct_sessions_can_load_and_generate_concurrently(
    wire: ResponsesTree,
) -> None:
    core = wire.core
    held = [_hold(wire, "default") for _ in range(2)]
    pending = []
    for sid in ("session_a", "session_b"):
        with execution_context_scope(
            ExecutionContext(session_id=sid, agent_id="default")
        ):
            pending.append(asyncio.create_task(core.process(sid, conversation_id=sid)))
    try:
        await asyncio.wait_for(
            asyncio.gather(*(body.waiting.wait() for body, _ in held)), 4
        )
        assert wire.peak == 2
        assert wire.sessions["default"] == {"session_a", "session_b"}
        assert process_lifecycle.active_request_session_ids(core) == {
            "session_a",
            "session_b",
        }
    finally:
        for _, release in held:
            release.set()
        results = await asyncio.wait_for(asyncio.gather(*pending), 5)
    assert [row["status"] for row in results] == ["completed", "completed"]
    assert not process_lifecycle.active_request_session_ids(core)


@pytest.mark.asyncio
async def test_http_reservation_is_reused_only_by_its_actual_task(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    gate = process_lifecycle.get_session_request_gate(core, sid)
    wire.script["default"] = [reply("owner"), reply("queued")]
    async with asyncio.timeout(5):
        async with gate:
            queued = asyncio.create_task(core.process("separate"))
            await asyncio.sleep(0)
            assert not wire.requests
            result = await core.process("reserved")
            assert result["assistant_response"] == "owner"
            assert gate.locked() and not queued.done()
        assert (await queued)["assistant_response"] == "queued"
    assert not gate.locked()


def _shared_spawn(agent: str, *, background: bool = False) -> Any:
    return tool(
        f"spawn_{agent}",
        "spawn_sub_agent",
        id=agent,
        initial_prompt=agent,
        background=background,
        share_session=True,
    )


@pytest.mark.asyncio
async def test_nested_foreground_handoffs_retain_exclusion(
    wire: ResponsesTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_MAX_CONCURRENT_TASKS", "1")
    core, sid = wire.core, _sid(wire)
    wire.script["default"] = [
        _shared_spawn("reviewer"),
        reply("parent"),
        reply("unrelated"),
    ]
    wire.script["reviewer"] = [_shared_spawn("reader"), reply("reviewer")]
    body, release = _hold(wire, "reader")
    parent = asyncio.create_task(core.process("parent"))
    try:
        await asyncio.wait_for(body.waiting.wait(), 4)
        other = asyncio.create_task(core.process("other", conversation_id=sid))
        await asyncio.sleep(0)
        assert not other.done()
        assert len(wire.requests["default"]) == 1
        assert process_lifecycle.get_session_request_gate(core, sid).locked()
    finally:
        release.set()
        result = await asyncio.wait_for(parent, 5)
    assert result["status"] == "completed", result
    assert (await asyncio.wait_for(other, 4))["assistant_response"] == "unrelated"
    tree = agent_tree_for(core)
    assert [task.state for task in tree.store.tasks()] == ["completed", "completed"]
    assert all(ids == {sid} for ids in wire.sessions.values())
    assert wire.peak == 1
    assert not process_lifecycle.get_session_request_gate(core, sid).locked()


@pytest.mark.asyncio
async def test_bounded_wait_observes_pending_shared_child_without_blocking_parent(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    wire.script["default"] = [
        _shared_spawn("reader", background=True),
        tool("observe", "wait_for_agents", ids=["reader"], timeout=0.01),
    ]
    body, release = _hold(wire, "default")
    wire.script["reader"] = [reply("reader complete")]
    parent = asyncio.create_task(core.process("parent"))
    try:
        await asyncio.wait_for(body.waiting.wait(), 4)
        tree = agent_tree_for(core)
        child = tree.executor.latest("reader")
        assert child.state.value == "pending"
        assert child.started_at is None
        assert not wire.requests["reader"]
        assert tree.executor.scheduler.stats()["running"] == 0
        outputs = [
            item["output"]
            for item in wire.requests["default"][-1]["input"]
            if item.get("call_id") == "observe"
            and item.get("type") == "function_call_output"
        ]
        assert json.loads(outputs[-1])["wait_timed_out"]
    finally:
        release.set()
        result = await asyncio.wait_for(parent, 5)
    assert result["child_aggregation"]["running"] == [child.task_id]
    await asyncio.wait_for(child.task, 4)
    assert child.state.value == "completed"
    assert wire.sessions["reader"] == {sid}
    assert not process_lifecycle.get_session_request_gate(core, sid).locked()


@pytest.mark.asyncio
async def test_cancel_during_handoff_joins_child_before_next_writer(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    wire.script["default"] = [_shared_spawn("reader"), reply("next answer")]
    body, _release = _hold(wire, "reader")
    parent = asyncio.create_task(core.process("parent"))
    await asyncio.wait_for(body.waiting.wait(), 4)
    child = agent_tree_for(core).executor.latest("reader")
    next_turn = asyncio.create_task(core.process("next"))
    await asyncio.sleep(0)
    assert not next_turn.done()
    parent.cancel()
    async with asyncio.timeout(5):
        result = await parent
        assert result["aborted"]
        assert child.task.done() and child.state.value == "cancelled"
        assert body.closed
        assert (await next_turn)["assistant_response"] == "next answer"
    assert wire.peak == 1
    assert not process_lifecycle.active_request_session_ids(core)
    assert not process_lifecycle.get_session_request_gate(core, sid).locked()


@pytest.mark.asyncio
async def test_unbounded_wait_admits_only_the_selected_shared_child(
    wire: ResponsesTree,
) -> None:
    core = wire.core
    wire.script["default"] = [
        _shared_spawn("a", background=True),
        _shared_spawn("b", background=True),
        tool("wait", "wait_for_agents", ids=["b"]),
        reply("result"),
    ]
    wire.script["a"] = [reply("later")]
    body, release = _hold(wire, "b")
    parent = asyncio.create_task(core.process("parent"))
    try:
        await asyncio.wait_for(body.waiting.wait(), 4)
        assert not wire.requests["a"]
    finally:
        release.set()
        final = await asyncio.wait_for(parent, 5)
    tree = agent_tree_for(core)
    assert final["status"] == "partial"
    first = tree.executor.latest("a")
    assert final["child_aggregation"]["running"] == [first.task_id]
    assert final["child_aggregation"]["successful"] == [
        tree.executor.latest("b").task_id
    ]
    await asyncio.wait_for(first.task, 4)
    assert first.state.value == "completed"
    assert wire.peak == 1


@pytest.mark.asyncio
async def test_request_id_for_direct_call_does_not_replace_security_context(
    wire: ResponsesTree,
) -> None:
    from penguin.system.execution_context import get_current_execution_context

    context = ExecutionContext(
        session_id=_sid(wire),
        agent_id="default",
        permission_mode="plan",
        allowed_roots=("example",),
        approval_policy={"read": "ask"},
        subagents_enabled=False,
    )
    seen = []

    async def user_message(*args: Any, **kwargs: Any) -> None:
        seen.append(get_current_execution_context())

    wire.core._emit_opencode_user_message_with_metadata.side_effect = user_message
    wire.script["default"] = [reply("ok"), reply("ok")]
    with execution_context_scope(context):
        for _ in range(2):
            result = await wire.core.process("check")
            assert result["status"] == "completed"
            assert get_current_execution_context() is context
    assert len({item.request_id for item in seen}) == 2
    assert all(
        item.request_id and replace(item, request_id=None) == context for item in seen
    )


@pytest.mark.asyncio
async def test_later_request_can_lend_to_a_queued_followup_and_its_predecessor(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    wire.script["reader"] = [reply("first"), reply("next")]
    gate = process_lifecycle.get_session_request_gate(core, sid)
    async with asyncio.timeout(6), gate:
        # A request has reserved the resource while a prior background attempt
        # and its follow-up are still waiting for their first opportunity.
        await AgentAdmissionService(core).spawn(
            {
                "id": "reader",
                "share_session": True,
                "initial_prompt": "first",
                "background": True,
            }
        )
        queued = await send_messages(
            core, {"target": "reader", "mode": "follow_up", "content": "next"}
        )
        task_id = queued["receipts"]["reader"]["target_task_id"]
        wire.script["default"] = [
            tool("wait", "wait_for_agents", task_ids=[task_id]),
            reply("parent"),
        ]
        await asyncio.sleep(0)
        assert not wire.requests
        result = await core.process("now observe")
        assert result["child_aggregation"]["successful"] == [task_id]
        assert gate.locked()
    assert not gate.locked()
    assert len(wire.requests["reader"]) == 2
    assert [row.state for row in agent_tree_for(core).store.tasks()] == [
        "completed"
    ] * 2


@pytest.mark.asyncio
async def test_legacy_stream_finishes_before_core_load_of_the_same_session(
    wire: ResponsesTree,
) -> None:
    core = wire.core
    original = core.conversation_manager.conversation.session
    sid = "session_legacy_reader"
    entered, release = asyncio.Event(), asyncio.Event()

    async def stream(**_kwargs: Any) -> AsyncIterator[str]:
        yield "first "
        entered.set()
        await release.wait()
        yield "answer"

    core.conversation_manager.api_client = SimpleNamespace(
        get_streaming_response=stream
    )
    wire.script["default"] = [reply("next answer")]
    message = asyncio.create_task(
        ProcessCoreFacade.process_message(
            core,
            "first request",
            context={"note": "isolated"},
            conversation_id=sid,
            streaming=True,
        )
    )
    await asyncio.wait_for(entered.wait(), 4)
    next_turn = asyncio.create_task(core.process("next request", conversation_id=sid))
    try:
        await asyncio.sleep(0)
        assert not wire.requests
        assert not next_turn.done()
        assert process_lifecycle.get_session_request_gate(core, sid).locked()
    finally:
        release.set()
        first, second = await asyncio.wait_for(asyncio.gather(message, next_turn), 5)
    assert first == "first answer"
    assert second["assistant_response"] == "next answer"
    saved = core.conversation_manager.session_manager.load_session(sid)
    messages = [item.content for item in saved.messages]
    assert "note: isolated" in messages
    assert "first answer" in messages
    assert "next answer" in messages
    assert "note: isolated" not in [item.content for item in original.messages]
    assert core.conversation_manager.conversation.session is original
    assert not process_lifecycle.get_session_request_gate(core, sid).locked()


@pytest.mark.asyncio
async def test_cancelled_legacy_stream_releases_the_conversation(
    wire: ResponsesTree,
) -> None:
    core, sid = wire.core, _sid(wire)
    entered, closed = asyncio.Event(), asyncio.Event()

    async def stream(**_kwargs: Any) -> AsyncIterator[str]:
        try:
            yield "unfinished"
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    core.conversation_manager.api_client = SimpleNamespace(
        get_streaming_response=stream
    )
    task = asyncio.create_task(
        ProcessCoreFacade.process_message(
            core, "request", conversation_id=sid, streaming=True
        )
    )
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()
    assert not process_lifecycle.get_session_request_gate(core, sid).locked()
    assert "unfinished" not in [
        item.content for item in core.conversation_manager.conversation.session.messages
    ]


@pytest.mark.asyncio
async def test_without_engine_legacy_agent_activation_waits_for_current_writer() -> (
    None
):
    sessions = {
        key: SimpleNamespace(session=SimpleNamespace(id=key)) for key in ("one", "two")
    }
    manager = SimpleNamespace(
        conversation=sessions["one"], get_agent_conversation=sessions.get
    )
    entered, release = asyncio.Event(), asyncio.Event()
    observed = []

    async def run(**_kwargs: Any) -> str:
        selected = manager.conversation.session.id
        observed.append(selected)
        if selected == "one":
            entered.set()
            await release.wait()
        assert manager.conversation is sessions[selected]
        return selected

    manager.process_message = run
    manager.set_current_agent = lambda agent: setattr(
        manager, "conversation", sessions[agent]
    )
    owner = SimpleNamespace(engine=None, conversation_manager=manager)
    first = asyncio.create_task(
        ProcessCoreFacade.process_message(owner, "first", agent_id="one")
    )
    await asyncio.wait_for(entered.wait(), 4)
    second = asyncio.create_task(
        ProcessCoreFacade.process_message(owner, "second", agent_id="two")
    )
    try:
        await asyncio.sleep(0)
        assert observed == ["one"]
        assert manager.conversation is sessions["one"]
    finally:
        release.set()
    assert await asyncio.gather(first, second) == ["one", "two"]
