"""Run scripted Responses requests through real managed parent and child turns."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.llm.provider_limiter import ProviderScheduler
from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.controller import agent_tree_for
from penguin.multi.spawn import AgentAdmissionService
from penguin.multi.store import AgentStore
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from tests.llm.codex_oauth_fixtures import codex_text_delta
from tests.llm.openrouter_wire.fake_openrouter import ScriptedStream, stream

from .responses_wire import ResponsesTree, event_bytes, reply, tool

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path


@pytest.fixture
async def wire(
    core: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ResponsesTree]:
    runtime = ResponsesTree(core, monkeypatch)
    root = core.conversation_manager.get_current_session().id
    with execution_context_scope(ExecutionContext(session_id=root, agent_id="default")):
        try:
            yield runtime
        finally:
            await runtime.close()


@pytest.mark.asyncio
async def test_parent_waits_for_an_isolated_child(wire: ResponsesTree) -> None:
    wire.script["default"] = [
        tool(
            "spawn",
            "spawn_sub_agent",
            id="reader",
            initial_prompt="audit",
            background=True,
        ),
        tool("wait", "wait_for_agents", ids=["reader"], timeout=4),
        reply("Parent complete."),
    ]
    wire.script["reader"] = [reply("audit complete")]
    result = await wire.run()
    assert result["status"] == "completed", (result, wire.requests.keys())
    tree = agent_tree_for(wire.core)
    (record,) = tree.store.tasks()
    assert tree.root_id == record.root_session_id, (wire.sessions, result)
    assert record.state == "completed", (result, record)
    assert result["child_aggregation"]["successful"] == [record.task_id]
    assert len(wire.requests["default"]) == 3
    assert len(wire.requests["reader"]) == 1
    assert wire.sessions["reader"] == {record.session_id}
    assert wire.sessions["default"].isdisjoint(wire.sessions["reader"])


def _wait(*children: str) -> httpx.Response:
    return tool("wait", "wait_for_agents", ids=list(children), timeout=4)


def _spawn(agent: str, *, background: bool = True) -> httpx.Response:
    return tool(
        f"spawn_{agent}",
        "spawn_sub_agent",
        id=agent,
        initial_prompt=f"check {agent}",
        background=background,
    )


def _calls(wire: ResponsesTree) -> dict[str, int]:
    return {actor: len(calls) for actor, calls in wire.requests.items()}


@pytest.mark.asyncio
async def test_nested_foreground_spawn_yields_the_last_slot(
    wire: ResponsesTree, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_MAX_CONCURRENT_TASKS", "1")
    wire.scheduler = ProviderScheduler(1)
    wire.script["default"] = [_spawn("reviewer"), _wait("reviewer"), reply("done")]
    wire.script["reviewer"] = [
        _spawn("reader", background=False),
        reply("review complete"),
    ]
    wire.script["reader"] = [reply("one finding")]
    result = await wire.run()
    assert result["status"] == "completed", (result, _calls(wire))
    tree = agent_tree_for(wire.core)
    assert _calls(wire) == {"default": 3, "reviewer": 2, "reader": 1}
    parent, child = tree.store.tasks()
    assert parent.state == child.state == "completed"
    assert child.parent_task_id == parent.task_id
    assert child.session_id != parent.session_id
    assert tree.store.evidence(tree.root_id, parent.task_id)["child_aggregation"][
        "successful"
    ] == [child.task_id]
    assert result["child_aggregation"]["successful"] == [parent.task_id]
    assert tree.executor.scheduler.stats() == {
        "running": 0,
        "queued": 0,
        "waiting": 0,
        "limit": 1,
        "available": 1,
    }
    assert wire.scheduler.stats()["available"] == 1
    assert wire.peak == 1


@pytest.mark.asyncio
async def test_two_matching_display_names_and_replayed_identity_do_not_collide(
    wire: ResponsesTree,
) -> None:
    common = {"display_name": "Review", "initial_prompt": "first", "background": True}
    wire.script["default"] = [
        tool("a", "spawn_sub_agent", id="alpha", request_id="x", **common),
        tool("b", "spawn_sub_agent", id="beta", request_id="y", **common),
        tool("c", "spawn_sub_agent", id="alpha", request_id="x", **common),
        tool("d", "spawn_sub_agent", id="different", request_id="x", **common),
        _wait("alpha", "beta"),
        reply("done"),
    ]
    release = asyncio.Event()
    bodies = []
    for name in ("alpha", "beta"):
        waiting = reply(f"{name} findings", gate=release)
        assert isinstance(waiting.stream, ScriptedStream)
        bodies.append(waiting.stream)
        wire.script[name] = [waiting]
    parent = asyncio.create_task(wire.run())
    try:
        await asyncio.wait_for(
            asyncio.gather(*(body.waiting.wait() for body in bodies)), 4
        )
        assert wire.peak == wire.scheduler.stats()["active"] == 2
    finally:
        release.set()
        result = await parent
    tree = agent_tree_for(wire.core)
    assert _calls(wire) == {"default": 6, "alpha": 1, "beta": 1}, result
    alpha, beta = tree.store.tasks()
    assert alpha.session_id != beta.session_id
    assert alpha.task_id != beta.task_id
    assert [spec.display_name for spec in tree.runtimes.values()] == [
        "Review",
        "Review",
    ]
    assert result["child_aggregation"]["successful"] == [alpha.task_id, beta.task_id]
    assert not result["child_aggregation"]["running"]
    outputs = {
        item["call_id"]: item["output"]
        for req in wire.requests["default"]
        for item in req["input"]
        if item.get("type") == "function_call_output"
    }
    assert json.loads(outputs["c"])["task_id"] == alpha.task_id
    assert json.loads(outputs["c"])["replayed"]
    assert "error" in json.loads(outputs["d"])


@pytest.mark.asyncio
async def test_parent_frozen_with_running_child_followed_by_cancellation(
    wire: ResponsesTree,
) -> None:
    release = asyncio.Event()
    delayed = reply("must not be observed", gate=release)
    body = delayed.stream
    assert isinstance(body, ScriptedStream)
    wire.script["default"] = [_spawn("reader"), reply("Partial answer")]
    wire.script["reader"] = [delayed]
    result = await wire.run()
    await asyncio.wait_for(body.waiting.wait(), 3)
    tree = agent_tree_for(wire.core)
    task = tree.executor.latest("reader")
    assert result["status"] == "partial"
    assert result["child_aggregation"]["running"] == [task.task_id]
    assert await tree.executor.cancel_task(task.task_id)
    assert body.closed
    assert tree.store.tasks()[0].state == "cancelled"
    assert wire.scheduler.stats()["active"] == 0
    assert result["child_aggregation"]["running"] == [task.task_id]
    assert _calls(wire) == {"default": 2, "reader": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["before_headers", "mid_stream", "rate_limit", "fatal"]
)
async def test_failure_matrix_never_reports_a_successful_child(
    wire: ResponsesTree, scenario: str
) -> None:
    faults = {
        "before_headers": httpx.ConnectError("sensitive upstream"),
        "mid_stream": stream(
            event_bytes([codex_text_delta("partial answer")]),
            httpx.ReadError("sensitive upstream"),
        ),
        "rate_limit": httpx.Response(
            429,
            json={
                "error": {"message": "sensitive upstream", "type": "rate_limit_error"}
            },
        ),
        "fatal": httpx.Response(
            400,
            json={
                "error": {
                    "message": "sensitive upstream",
                    "type": "invalid_request_error",
                }
            },
        ),
    }
    wire.script["default"] = [_spawn("reader"), _wait("reader"), reply("partial")]
    wire.script["reader"] = [faults[scenario]]
    result = await wire.run()
    tree = agent_tree_for(wire.core)
    (child,) = tree.store.tasks()
    details = tree.store.evidence(tree.root_id, child.task_id)
    session = wire.core.conversation_manager.get_agent_conversation("reader").session
    attempts = session.llm_request_lifecycles
    assert _calls(wire) == {"default": 3, "reader": 1}, (details, attempts)
    assert child.state == "failed", details
    assert result["status"] == "partial", result
    assert child.outcome.error["retryable"] == (scenario != "fatal"), details
    expected = "partial" if scenario == "mid_stream" else "failed"
    assert result["child_aggregation"][expected] == [child.task_id], details
    assert "sensitive upstream" not in json.dumps(result)
    assert len(attempts) == 1
    assert attempts[0]["status"] == (
        "disconnected" if scenario in {"before_headers", "mid_stream"} else "failed"
    ), attempts
    assert wire.scheduler.stats()["active"] == 0


@pytest.mark.asyncio
async def test_retry_after_disconnect_releases_request_and_counts_both_attempts(
    wire: ResponsesTree,
) -> None:
    wire.core.engine.settings.retry_attempts = 1
    wire.script["default"] = [_spawn("reader"), _wait("reader"), reply("answer")]
    wire.script["reader"] = [httpx.ConnectError("early disconnect"), reply("found")]
    result = await wire.run()
    tree = agent_tree_for(wire.core)
    assert result["status"] == "completed", result
    assert _calls(wire) == {"default": 3, "reader": 2}
    session = wire.core.conversation_manager.get_agent_conversation("reader").session
    first, second = session.llm_request_lifecycles
    assert first["status"] == "disconnected"
    assert second["status"] == "completed"
    assert first["attempt_group_id"] == second["attempt_group_id"]
    assert second["previous_request_id"] == first["request_id"]
    assert second["attempt"] == 2
    metrics = tree.executor.get_stats()["metrics"]
    assert metrics["provider_attempts"] == 2
    assert metrics["provider_disconnects"] == metrics["provider_retries"] == 1
    assert wire.scheduler.stats()["available"] == 2


@pytest.mark.asyncio
async def test_failed_parent_continuation_keeps_child_evidence_private_and_pageable(
    wire: ResponsesTree,
) -> None:
    answer = "evidence" * 1200 + "PRIVATE END"
    wire.script["reader"] = [reply(answer)]
    wire.script["default"] = [
        _spawn("reader"),
        _wait("reader"),
        httpx.ConnectError("parent disconnected"),
    ]
    result = await wire.run()
    tree = agent_tree_for(wire.core)
    (child,) = tree.store.tasks()
    assert result["status"] == "provider_recoverable_error"
    aggregate = result["child_aggregation"]
    assert aggregate["successful"] == [child.task_id]
    assert aggregate["children"][0]["evidence_ref"] == f"agent-task:{child.task_id}"
    assert "PRIVATE END" not in json.dumps(result)
    assert "PRIVATE END" not in json.dumps(wire.requests["default"])
    pages = []
    offset = 0
    while offset is not None:
        status = await wire.core.tool_manager.execute_tool_async(
            "get_agent_status",
            {"task_id": child.task_id, "include_result": True, "result_offset": offset},
        )
        page = json.loads(status)["agent"]
        assert len(page["result"]) <= 4000
        pages.append(page["result"])
        offset = page["next_offset"]
    assert "".join(pages) == answer


@pytest.mark.asyncio
async def test_queued_child_cancellation_cannot_open_a_provider_request(
    wire: ResponsesTree,
) -> None:
    wire.scheduler = ProviderScheduler(1)
    release = asyncio.Event()
    delayed = reply("complete", gate=release)
    body = delayed.stream
    assert isinstance(body, ScriptedStream)
    wire.script["first"] = [delayed]
    service = AgentAdmissionService(wire.core)
    async with child_turn(wire.core):
        first = await service.spawn(
            {"id": "first", "initial_prompt": "first", "background": True}
        )
        await asyncio.wait_for(body.waiting.wait(), 3)
        other = await service.spawn(
            {"id": "other", "initial_prompt": "queued", "background": True}
        )
        async with asyncio.timeout(3):
            while not wire.scheduler.stats()["queued"]:
                await asyncio.sleep(0)
        assert await agent_tree_for(wire.core).executor.cancel_task(other.task.task_id)
        release.set()
        await asyncio.wait_for(first.task.task, 3)
        result = aggregate_result({"status": "completed"})
    assert result["status"] == "partial"
    assert result["child_aggregation"]["cancelled"] == [other.task.task_id]
    assert result["child_aggregation"]["successful"] == [first.task.task_id]
    assert _calls(wire) == {"first": 1}
    assert wire.scheduler.stats()["available"] == 1


@pytest.mark.asyncio
async def test_crash_snapshot_of_dispatched_attempt_is_uncertain_and_never_replayed(
    wire: ResponsesTree, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = asyncio.Event()
    delayed = reply("not yet finished", gate=release)
    body = delayed.stream
    assert isinstance(body, ScriptedStream)
    wire.script["reader"] = [delayed]
    wire.script["default"] = [_spawn("reader"), reply("partial")]
    result = await wire.run()
    await asyncio.wait_for(body.waiting.wait(), 3)
    tree = agent_tree_for(wire.core)
    # Snapshot a real dispatched task, then reconcile that independent database
    # as a new server would after observing a confirmed local owner exit.
    crashed = AgentStore(tmp_path / "crashed")
    with tree.store.transaction() as source, crashed.transaction() as dest:
        source.backup(dest)
    (pending,) = crashed.tasks()
    assert pending.state == "running"
    assert result["child_aggregation"]["running"] == [pending.task_id]
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda _: True)
    assert crashed.settle_interrupted(tree.root_id) == 1
    assert crashed.settle_interrupted(tree.root_id) == 0
    (final,) = crashed.tasks()
    assert final.outcome.lifecycle == "outcome_uncertain"
    assert final.outcome.error["retryable"] is False
    assert final.task_id == pending.task_id
    assert not crashed.advance_task(pending)
    release.set()
    await asyncio.wait_for(tree.executor.latest("reader").task, 3)
    assert tree.store.tasks()[0].state == "completed"
    assert crashed.tasks()[0].state == "unknown"
    assert _calls(wire) == {"default": 2, "reader": 1}
