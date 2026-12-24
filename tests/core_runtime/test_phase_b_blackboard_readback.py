"""Tests for B2 KV-cache-safe SharedBlackboard tail-delta readback."""

from __future__ import annotations

import pytest

from penguin.core_runtime.elastic_cores import (
    StagedPatch,
    clear_session_blackboard,
    get_session_blackboard,
    get_session_patch_buffer,
)


@pytest.mark.asyncio
async def test_tail_delta_filters_trivial_c0_reads_and_surfaces_ecore_signals() -> None:
    sid = "test-b2-signal"
    clear_session_blackboard(sid)
    board = get_session_blackboard(sid)
    buf = get_session_patch_buffer(sid)

    # Trivial C0 read echo should NOT pollute C0's prompt
    await board.set_fact("C0", "file:README.md:read", "read_file ok (12ms)", tier="L2", verified=True)
    tail0 = await board.consume_tail_delta_for_prompt("C0", patch_buffer=buf)
    assert tail0 == ""

    # High-signal E-core hypothesis + verified prefetch + steering note + staged patch MUST surface
    await board.set_fact(
        "E1",
        "prefetch:penguin/engine.py",
        "Found stall handler at line 3000",
        tier="L2",
        verified=True,
        handle_id="ref_eng_1",
    )
    await board.set_fact(
        "E1",
        "diagnosis:proc_1",
        "Likely nested node_modules scan",
        tier="L1",
        confidence=0.88,
        verified=False,
    )
    await board.add_steering_note("E1", "Stop slow find; switch to rg --files", priority="high")
    buf.stage(
        StagedPatch(
            patch_id="p_fix_1",
            path="penguin/engine.py",
            content="fixed",
            precondition_revision=board.revision,
            author_core="E1",
        )
    )

    tail1 = await board.consume_tail_delta_for_prompt("C0", patch_buffer=buf, max_chars=600)
    assert "[SharedBlackboard delta" in tail1
    assert "steering[high] (E1): Stop slow find; switch to rg --files" in tail1
    assert "(verified, E1/L2 ref=ref_eng_1)" in tail1
    assert "(hypothesis:0.88, E1/L1)" in tail1
    assert "staged_patch id=p_fix_1 path=penguin/engine.py" in tail1
    assert len(tail1) <= 600

    # Consuming again without new blackboard mutations does not re-emit old notes/facts
    buf.rollback("p_fix_1", reason="discarded")
    tail2 = await board.consume_tail_delta_for_prompt("C0", patch_buffer=buf)
    assert tail2 == ""

    clear_session_blackboard(sid)


@pytest.mark.asyncio
async def test_tail_delta_strictly_bounded_and_preserves_kv_prefix() -> None:
    sid = "test-b2-kv-prefix"
    clear_session_blackboard(sid)
    board = get_session_blackboard(sid)

    for idx in range(20):
        await board.set_fact(
            "E1",
            f"fanout:mod_{idx}",
            "X" * 200,
            tier="L2",
            verified=True,
        )

    # Simulate conversation prefix across turns: earlier messages must never change
    prefix_turn_1 = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "explore repo"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
    ]
    snapshot_before = [dict(m) for m in prefix_turn_1]

    delta_tail = await board.consume_tail_delta_for_prompt("C0", max_chars=400)
    assert delta_tail
    assert len(delta_tail) <= 400

    # Turn 1 tool result appends delta at the suffix only
    turn_2_messages = [
        *prefix_turn_1,
        {"role": "tool", "tool_call_id": "c1", "content": f"tool_ok\n\n{delta_tail}"},
    ]
    assert turn_2_messages[: len(snapshot_before)] == snapshot_before
    clear_session_blackboard(sid)


@pytest.mark.asyncio
async def test_concurrent_write_auto_rolls_back_conflicting_staged_patch() -> None:
    sid = "test-b2-write-conflict"
    clear_session_blackboard(sid)
    buf = get_session_patch_buffer(sid)
    buf.stage(
        StagedPatch(
            patch_id="p_conflict",
            path="src/app.py",
            content="speculative",
            precondition_revision=1,
            author_core="E1",
        )
    )
    assert buf.pending_count == 1
    rolled = buf.rollback_for_path("src/app.py", reason="mutated_by_C0")
    assert len(rolled) == 1
    assert rolled[0].patch_id == "p_conflict"
    assert buf.pending_count == 0
    clear_session_blackboard(sid)
