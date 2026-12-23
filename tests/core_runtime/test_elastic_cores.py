"""Deterministic tests for ElasticCore, upgraded SharedBlackboard, MultiStreamMux, and live SSE waves."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.core_runtime.elastic_cores import (
    ElasticCoreScheduler,
    ElasticPolicy,
    SharedBlackboard,
    SpeculativeDraft,
    SpeculativePatchBuffer,
    StagedPatch,
    StreamTurnChunk,
    WatchdogVerdict,
    clear_session_blackboard,
    get_session_blackboard,
)
from penguin.llm.runtime import execute_pending_tool_calls
from penguin.llm.stream_handler import MultiStreamMux
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.runtime_events import event_category
from penguin.tools.runtime import ToolCall, ToolResult


@pytest.mark.asyncio
async def test_shared_blackboard_provenance_ttl_invalidation_and_push_hook() -> None:
    board = SharedBlackboard(session_id="sess_bb", default_ttl_seconds=60.0)
    pushed: list[tuple[str, dict[str, Any]]] = []
    board.subscribe(lambda etype, payload: pushed.append((etype, payload)))

    rev1 = await board.set_fact(
        "C1",
        "file:penguin/engine.py:symbols",
        "Engine.run_response",
        tier="L2",
        verified=True,
        handle_id="ref_001",
    )
    rev2 = await board.set_fact(
        "C2",
        "hypothesis:root_cause",
        "Might be a race in arbiter",
        tier="L2",
        confidence=0.62,
        verified=False,
    )
    await board.set_fact(
        "C3",
        "ephemeral:probe",
        "short-lived",
        tier="L0",
        ttl_seconds=0.01,
    )
    assert rev2 > rev1
    assert len(pushed) == 3
    assert pushed[0][0] == "elastic.blackboard.updated"
    assert pushed[0][1]["verified"] is True
    assert pushed[0][1]["handle_id"] == "ref_001"

    await asyncio.sleep(0.02)
    assert await board.get_entry("ephemeral:probe") is None

    verified_delta = await board.delta_since(0, verified_only=True)
    assert "file:penguin/engine.py:symbols" in verified_delta.new_facts
    assert "hypothesis:root_cause" not in verified_delta.new_facts
    prompt_note = verified_delta.format_for_prompt()
    assert "verified" in prompt_note
    assert "ref=ref_001" in prompt_note

    # Write-triggered path invalidation drops stale file facts.
    removed = await board.invalidate_path("penguin/engine.py", core_id="C1")
    assert "file:penguin/engine.py:symbols" in removed
    assert await board.get_entry("file:penguin/engine.py:symbols") is None


@pytest.mark.asyncio
async def test_speculative_patch_buffer_conflict_detection_and_invalidation() -> None:
    board = SharedBlackboard(session_id="sess_patch")
    await board.set_fact("C1", "file:foo.py:read", "old contents", verified=True)
    buf = SpeculativePatchBuffer(blackboard=board)

    p1 = StagedPatch(patch_id="p1", path="foo.py", content="v2", precondition_revision=1, author_core="C1")
    p2 = StagedPatch(patch_id="p2", path="foo.py", content="v3", precondition_revision=1, author_core="C2")

    assert buf.stage(p1, reject_on_conflict=True) is True
    assert buf.stage(p2, reject_on_conflict=True) is False
    assert len(buf.rolled_back) == 1
    assert buf.rolled_back[0][1] == "path_conflict"

    applied: list[str] = []
    committed = buf.commit("p1", apply_fn=lambda p: applied.append(p.content))
    assert committed == p1
    assert applied == ["v2"]
    await asyncio.sleep(0)
    assert await board.get_entry("file:foo.py:read") is None


def test_multi_stream_mux_tracks_concurrent_cores_with_tier_and_reaps() -> None:
    mux = MultiStreamMux(agent_id="default")
    ev0 = mux.handle_chunk("C0", "Planning ", tier="L3")
    ev1 = mux.handle_chunk("C1", "Reading ", tier="L2")
    assert mux.active_count == 2
    assert mux.peak_active == 2
    assert ev0[0].data["core_id"] == "C0"
    assert ev0[0].data["tier"] == "L3"
    assert ev1[0].data["tier"] == "L2"

    msg, _ = mux.finalize_lane("C1", reap=True)
    assert msg is not None
    assert mux.active_count == 1
    assert mux.peak_active == 2


@pytest.mark.asyncio
async def test_elastic_scheduler_eager_reads_and_watchdog_abort() -> None:
    scheduler = ElasticCoreScheduler(
        policy=ElasticPolicy(
            max_cores=4,
            eager_read_only=True,
            stall_threshold_ms=20.0,
        )
    )
    scheduler.reset_run_clock()

    async def _stream() -> AsyncIterator[StreamTurnChunk]:
        yield StreamTurnChunk(text="Checking ")
        yield StreamTurnChunk(
            tool_open={"key": 0, "call_id": "c0", "name": "read_file"},
        )
        yield StreamTurnChunk(
            tool_close={"key": 0, "arguments": json.dumps({"path": "README.md"})}
        )
        await asyncio.sleep(0.03)
        yield StreamTurnChunk(text="done.")

    async def _exec(call: ToolCall) -> str:
        await asyncio.sleep(0.02)
        return f"read:{call.name}"

    text, results = await scheduler.execute_streamed_turn(_stream(), _exec)
    assert text == "Checking done."
    assert len(results) == 1
    assert scheduler.metrics.eager_dispatched_calls == 1

    # Stalling tool triggers L0 watchdog abort + rolls back speculative draft.
    async def _stalling_tool(
        cancel: asyncio.Event, emit: Any
    ) -> ToolResult:
        emit("ModuleNotFoundError: No module named 'foo'\n")
        for _ in range(25):
            if cancel.is_set():
                return ToolResult(call_id="t1", name="execute_command", output="aborted", status="cancelled")
            await asyncio.sleep(0.01)
        return ToolResult(call_id="t1", name="execute_command", output="finished", status="completed")

    async def _watchdog(_name: str, chunks: Any) -> WatchdogVerdict:
        if any("ModuleNotFoundError" in c for c in chunks):
            return WatchdogVerdict(should_cancel=True, reason="ModuleNotFoundError")
        return WatchdogVerdict(should_cancel=False)

    async def _spec(_bb: SharedBlackboard, _tc: ToolCall) -> SpeculativeDraft:
        await asyncio.sleep(0.005)
        return SpeculativeDraft(patch_id="sp1", path="a.py", content="x=1", tokens_spent=42)

    res, committed = await scheduler.execute_stalling_tool_with_elastic_cores(
        ToolCall(id="t1", name="execute_command", arguments={"command": "pytest"}, source="responses"),
        _stalling_tool,
        watchdog_fn=_watchdog,
        speculative_fn=_spec,
    )
    assert res.status == "cancelled"
    assert committed is None
    assert scheduler.metrics.watchdog_early_cancels == 1
    assert scheduler.metrics.peak_active_cores >= 2
    assert len(scheduler._active_cores) == 1


@pytest.mark.asyncio
async def test_execute_pending_tool_calls_emits_live_elastic_wave_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_ELASTIC_CORES", "true")
    clear_session_blackboard("sess_live_wave")
    events: list[tuple[str, dict[str, Any]]] = []

    async def _emit_elastic(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    class _Handler:
        def __init__(self) -> None:
            self._calls = [
                {"name": "read_file", "arguments": json.dumps({"path": "a.py"}), "call_id": "c1"},
                {"name": "read_file", "arguments": json.dumps({"path": "b.py"}), "call_id": "c2"},
            ]

        def get_and_clear_pending_tool_calls(self) -> list[dict[str, str]]:
            out = list(self._calls)
            self._calls = []
            return out

    async def _exec_tool(name: str, args: dict[str, Any], **_kw: Any) -> str:
        await asyncio.sleep(0.02)
        return f"contents:{args.get('path')}"

    with execution_context_scope(ExecutionContext(session_id="sess_live_wave")):
        await execute_pending_tool_calls(
            api_client=SimpleNamespace(
                client_handler=_Handler(),
                model_config=SimpleNamespace(provider="openrouter", model="deepseek"),
            ),
            tool_manager=SimpleNamespace(execute_tool=_exec_tool),
            persist_action_result=lambda *_args: None,
            emit_elastic_event=_emit_elastic,
        )

    types = [etype for etype, _ in events]
    assert "elastic.wave.started" in types
    assert "elastic.core.updated" in types
    assert "elastic.arbiter.state" in types
    assert "elastic.blackboard.updated" in types
    assert types[-1] == "elastic.wave.completed"
    assert event_category("elastic.wave.started") == "tool_action_lifecycle"

    board = get_session_blackboard("sess_live_wave")
    snap = await board.snapshot()
    assert len(snap) >= 2
    clear_session_blackboard("sess_live_wave")


@pytest.mark.asyncio
async def test_live_per_step_usage_accumulates_without_double_counting() -> None:
    from penguin.tui_adapter.part_events import PartEventAdapter

    emitted: list[tuple[str, dict[str, Any]]] = []

    class _Bus:
        async def emit(self, event_type: str, payload: dict[str, Any]) -> None:
            emitted.append((event_type, payload))

    adapter = PartEventAdapter(event_bus=_Bus())
    adapter._session_id = "s_cost"
    await adapter.update_assistant_usage(
        "msg_1",
        tokens={"input": 1000, "output": 100, "reasoning": 0, "cache": {"read": 800, "write": 0}},
        cost=0.004,
        accumulate=True,
    )
    await adapter.update_assistant_usage(
        "msg_1",
        tokens={"input": 2000, "output": 150, "reasoning": 50, "cache": {"read": 1800, "write": 0}},
        cost=0.006,
        accumulate=True,
    )
    msg = adapter._active_messages["msg_1"]
    assert msg.tokens["input"] == 3000
    assert msg.tokens["output"] == 250
    assert msg.tokens["cache"]["read"] == 2600
    assert pytest.approx(msg.cost, rel=1e-6) == 0.010
    assert len(emitted) == 2

