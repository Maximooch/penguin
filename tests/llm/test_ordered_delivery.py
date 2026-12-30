"""Per-child observation for interruption and ordered dependencies."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.llm.runtime import execute_pending_tool_calls
from penguin.llm.tool_delivery import ToolDeliveries, plan_deliveries
from penguin.system.state import Session
from penguin.tools.runtime import ORDERED_TOOL_BATCH_NAME, ToolCall, ToolExecutionPolicy


async def _batch(
    execute: Any,
    events: list,
    *,
    max_calls: int | None = None,
    receipts: ToolDeliveries | None = None,
) -> list[dict[str, Any]]:
    children = [
        {"tool": "execute", "arguments": {"step": name}}
        for name in ("create", "inspect", "edit")
    ]
    calls = [
        {
            "name": ORDERED_TOOL_BATCH_NAME,
            "call_id": "batch",
            "arguments": {"tool_uses": children},
        }
    ]
    handler = SimpleNamespace(get_and_clear_pending_tool_calls=lambda: calls)

    async def started(data):
        events.append(("start", data["id"]))

    async def done(data):
        events.append(("done", data["id"], data["status"]))

    return await execute_pending_tool_calls(
        api_client=SimpleNamespace(client_handler=handler),
        tool_manager=SimpleNamespace(
            execute_tool=execute,
            get_available_tool_names=lambda: {ORDERED_TOOL_BATCH_NAME, "execute"},
        ),
        deliveries=receipts,
        execution_policy=ToolExecutionPolicy(max_calls=max_calls),
        persist_action_result=lambda _, ctx: events.append(
            ("transcript", ctx["tool_call_id"])
        ),
        persist_tool_result_record=lambda call, result: events.append(
            ("record", call.id, result.status)
        ),
        emit_action_start=started,
        emit_action_result=done,
    )


@pytest.mark.asyncio
async def test_completed_prerequisite_is_visible_before_dependent_dispatch(tmp_path):
    events = []
    path = tmp_path / "worktree"

    def execute(_, arguments):
        step = arguments["step"]
        if step == "create":
            path.mkdir()
        elif step == "inspect":
            assert path.exists()
            assert ("record", "batch:child:0:execute", "completed") in events
        else:
            (path / "done").write_text("done")
        return step

    results = await _batch(execute, events)
    assert results[0]["status"] == "completed"
    assert (path / "done").read_text() == "done"
    assert events.index(("done", "batch:child:0:execute", "completed")) < events.index(
        ("start", "batch:child:1:execute")
    )
    assert [e for e in events if e[0] == "transcript"] == [("transcript", "batch")]


@pytest.mark.asyncio
async def test_cancellation_preserves_siblings_and_blocks_replay_on_restart(tmp_path):
    events = []
    started = asyncio.Event()
    ran = []

    async def execute(_, arguments):
        step = arguments["step"]
        ran.append(step)
        if step == "inspect":
            started.set()
            await asyncio.Event().wait()
        return step

    task = asyncio.create_task(
        _batch(execute, events, receipts=ToolDeliveries(Session(id="a"), tmp_path))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ran == ["create", "inspect"]
    assert [e for e in events if e[0] == "record"] == [
        ("record", "batch:child:0:execute", "completed"),
        ("record", "batch:child:1:execute", "unknown"),
        ("record", "batch:child:2:execute", "cancelled"),
    ]
    assert ("start", "batch:child:2:execute") not in events
    assert not [e for e in events if e[0] == "transcript"]
    reply = await _batch(
        execute, events, receipts=ToolDeliveries(Session(id="a"), tmp_path)
    )
    assert reply[0]["delivery_state"] == "unknown"
    assert ran == ["create", "inspect"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [True, False])
async def test_skipped_children_are_never_reported_as_executed(error):
    events = []
    ran = []

    def execute(_, arguments):
        ran.append(arguments["step"])
        if error:
            raise RuntimeError("prerequisite failed")
        return "ok"

    results = await _batch(execute, events, max_calls=None if error else 1)
    assert ran == ["create"]
    assert results[0]["status"] == "error"
    assert "2 child calls cancelled before execution" in results[0]["result"]
    assert results[0]["ordered_batch"]["executed_count"] == 1
    assert results[0]["ordered_batch"]["cancelled_before_start"] == 2
    assert ("record", "batch:child:1:execute", "cancelled") in events
    assert ("record", "batch:child:2:execute", "cancelled") in events


@pytest.mark.asyncio
async def test_synthetic_child_ids_cannot_be_claimed_by_an_unrelated_outer_call():
    parent = ToolCall(
        id="batch",
        name=ORDERED_TOOL_BATCH_NAME,
        arguments={"tool_uses": [{"tool": "execute", "arguments": {"step": "a"}}]},
        source="responses",
    )
    duplicate = ToolCall(
        id="batch:child:0:execute",
        name="execute",
        arguments={"step": "b"},
        source="responses",
    )
    plan = await plan_deliveries([parent, duplicate])
    assert not plan.calls
    assert plan.blocked[0]["delivery_state"] == "conflict"


@pytest.mark.asyncio
async def test_out_of_order_reads_keep_their_original_call_and_argument(monkeypatch):
    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", "2")
    completed = asyncio.Event()
    order = []
    deliveries = []
    rows = [
        {"call_id": key, "name": "read_file", "arguments": {"path": key}}
        for key in ("slow", "fast")
    ]

    async def read(_, args):
        if args["path"] == "slow":
            await asyncio.wait_for(completed.wait(), 3)
        else:
            completed.set()
        order.append(args["path"])
        return f"contents of {args['path']}"

    handler = SimpleNamespace(get_and_clear_pending_tool_calls=lambda: rows)
    results = await execute_pending_tool_calls(
        api_client=SimpleNamespace(client_handler=handler),
        tool_manager=SimpleNamespace(execute_tool=read),
        persist_action_result=lambda result, ctx: deliveries.append(
            (ctx["tool_call_id"], result["result"])
        ),
    )
    assert order == ["fast", "slow"]
    assert deliveries == [("slow", "contents of slow"), ("fast", "contents of fast")]
    assert [result["tool_call_id"] for result in results] == ["slow", "fast"]
