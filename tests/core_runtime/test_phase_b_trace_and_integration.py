"""Integration tests for Phase B Trace v1 telemetry and core-profile tool gating."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from penguin.core_runtime.elastic_cores import clear_session_blackboard
from penguin.core_runtime.elastic_e_cores import StallECoreSupervisor
from penguin.core_runtime.elastic_fanout import ElasticFanoutExecutor, FanoutTarget
from penguin.core_runtime.elastic_governor import (
    ElasticRuntimeConfig,
    clear_session_governor,
)
from penguin.tools.tool_manager import ToolManager
from scripts.replay_trace_v1 import load_trace_jsonl, summarize_trace_records


@pytest.mark.asyncio
async def test_phase_b_trace_v1_end_to_end_replay_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_file = tmp_path / "trace-phase-b.jsonl"
    monkeypatch.setenv("PENGUIN_TRACE_V1_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_TRACE_V1_PATH", str(trace_file))

    sid = "b-trace-e2e"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    # 1. Stall E-core L1 abort emits elastic_core trace record
    async def _abort_llm(_prompt: str) -> tuple[str, float, int, int]:
        return (
            json.dumps(
                {
                    "action": "abort",
                    "confidence": 0.95,
                    "summary": "runaway find",
                    "steering_note": "use rg",
                }
            ),
            0.0005,
            120,
            40,
        )

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        budget_mode="ev_max",
        max_parallel_llm_cores=16,
        stall_threshold_ms=30.0,
    )
    sup = StallECoreSupervisor(session_id=sid, elastic_config=cfg, llm_fn=_abort_llm)

    async def _slow_cmd() -> dict[str, Any]:
        await asyncio.sleep(0.08)
        return {"status": "completed", "returncode": 0, "result": "done"}

    await sup.supervise_tool_execution(
        _slow_cmd(),
        tool_name="execute_command",
        tool_args={"command": "find .", "expected_long_running": False},
        call_id="c-stall-1",
    )

    # 2. 8-core fan-out surge emits elastic_core trace record with surge_width=8
    async def _fake_read(name: str, args: dict[str, Any]) -> str:
        await asyncio.sleep(0.02)
        return f"read:{args.get('path')}"

    async def _synth_llm(_prompt: str) -> tuple[str, float, int, int]:
        return "- ok", 0.0002, 50, 15

    fanout = ElasticFanoutExecutor(
        session_id=sid, elastic_config=cfg, llm_fn=_synth_llm
    )
    targets = [
        FanoutTarget(id=f"m{i}", goal=f"inspect {i}", paths=(f"f{i}.py",))
        for i in range(8)
    ]
    await fanout.run_wave(targets, _fake_read)

    records = load_trace_jsonl(trace_file)
    summary = summarize_trace_records(records)
    assert summary["e_core_calls"] == 2
    assert summary["e_core_hits"] == 2
    assert summary["speculative_hit_rate"] == 1.0
    assert summary["l1_watchdog_aborts"] == 1
    assert summary["peak_surge_width"] == 8
    assert summary["e_core_cost_usd"] > 0.0
    assert summary["e_core_wall_saved_ms"] > 0.0

    clear_session_blackboard(sid)
    clear_session_governor(sid)


def test_phase_b_tools_gated_cleanly_in_core_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_TOOL_PROFILE", "core")
    tm = ToolManager({}, lambda *_a: None, fast_startup=True)

    def _tool_names() -> set[str]:
        return {
            str(t.get("name") or (t.get("function") or {}).get("name") or "")
            for t in tm.get_responses_tools()
        }

    # Phase B off -> core profile stays lean (no apply_speculative_patch or elastic_fanout)
    monkeypatch.setenv("PENGUIN_ELASTIC_LLM_CORES", "false")
    names_off = _tool_names()
    assert "apply_speculative_patch" not in names_off
    assert "elastic_fanout" not in names_off

    # Phase B on -> core profile automatically exposes both Phase B tools!
    monkeypatch.setenv("PENGUIN_ELASTIC_LLM_CORES", "true")
    names_on = _tool_names()
    assert "apply_speculative_patch" in names_on
    assert "elastic_fanout" in names_on
