"""Deterministic tests for Phase B1a/B1b StallECoreSupervisor & expected_long_running."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from penguin.core_runtime.elastic_cores import (
    clear_session_blackboard,
    get_session_blackboard,
    get_session_patch_buffer,
)
from penguin.core_runtime.elastic_e_cores import (
    StallECoreSupervisor,
    build_apply_speculative_patch_spec,
    parse_stall_diagnosis,
)
from penguin.core_runtime.elastic_governor import (
    ElasticRuntimeConfig,
    clear_session_governor,
)
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_tools import ProcessTools


class _FakeProcessRuntime:
    def __init__(self, *, expected_long_running: bool = False, recent_output: str = "") -> None:
        self.expected_long_running = expected_long_running
        self.recent_output = recent_output
        self.stopped_ids: list[str] = []

    def get_process_info(self, process_id: str) -> dict[str, Any]:
        return {
            "process_id": process_id,
            "command": "find . -name '*.ts'",
            "cwd": "/repo",
            "status": "running",
            "expected_long_running": self.expected_long_running,
            "elapsed_seconds": 4.2,
            "recent_output": self.recent_output,
        }

    def stop(self, process_id: str) -> dict[str, Any]:
        self.stopped_ids.append(process_id)
        return {"status": "completed", "process_status": "exited"}


@pytest.mark.asyncio
async def test_fast_tool_spawns_zero_ecores() -> None:
    sid = "b1-fast-zero"
    clear_session_blackboard(sid)
    clear_session_governor(sid)
    called = 0

    async def _fake_llm(_prompt: str) -> tuple[str, float, int, int]:
        nonlocal called
        called += 1
        return "{}", 0.001, 50, 20

    cfg = ElasticRuntimeConfig(llm_cores_enabled=True, stall_threshold_ms=250.0)
    sup = StallECoreSupervisor(session_id=sid, elastic_config=cfg, llm_fn=_fake_llm)

    async def _fast_tool() -> dict[str, Any]:
        await asyncio.sleep(0.01)
        return {"status": "completed", "returncode": 0, "result": "ok"}

    result, outcome = await sup.supervise_tool_execution(
        _fast_tool(),
        tool_name="execute_command",
        tool_args={"command": "echo hi"},
        call_id="c-fast",
    )
    assert result["returncode"] == 0
    assert outcome.woke is False
    assert called == 0
    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_l1_auto_abort_respects_expected_long_running_flag() -> None:
    # Case 1: expected_long_running=False + conf >= 0.92 -> auto-aborts runaway!
    sid1 = "b1-abort-runaway"
    clear_session_blackboard(sid1)
    clear_session_governor(sid1)
    fake_rt = _FakeProcessRuntime(expected_long_running=False)
    cancel_ev = threading.Event()

    async def _abort_llm(_prompt: str) -> tuple[str, float, int, int]:
        payload = {
            "action": "abort",
            "confidence": 0.96,
            "summary": "Unpruned find scanning nested node_modules",
            "steering_note": "Stop find . and switch to rg --files",
            "prefetch_paths": [],
        }
        return json.dumps(payload), 0.0005, 100, 40

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True, stall_threshold_ms=40.0, min_abort_confidence=0.92
    )
    sup = StallECoreSupervisor(session_id=sid1, elastic_config=cfg, llm_fn=_abort_llm)

    async def _stalling_tool() -> dict[str, Any]:
        for _ in range(50):
            if cancel_ev.is_set():
                return {"status": "cancelled", "returncode": -15, "result": "stopped"}
            await asyncio.sleep(0.01)
        return {"status": "completed", "returncode": 0, "result": "finished"}

    res, outcome = await sup.supervise_tool_execution(
        _stalling_tool(),
        tool_name="execute_command",
        tool_args={"command": "find . -name '*.ts'", "expected_long_running": False},
        call_id="c-runaway",
        process_id="proc_runaway",
        process_runtime=fake_rt,
        cancel_event=cancel_ev,
    )
    assert outcome.woke is True
    assert outcome.aborted_process is True
    assert fake_rt.stopped_ids == ["proc_runaway"]
    assert res["watchdog_aborted"] is True
    assert res["watchdog_tier"] == "L1"
    delta = await get_session_blackboard(sid1).consume_tail_delta_for_prompt("C0")
    assert "rg --files" in delta
    assert "watchdog:l1_abort:c-runaway" in delta
    clear_session_blackboard(sid1)
    clear_session_governor(sid1)

    # Case 2: expected_long_running=True -> NEVER auto-aborts, downgrades to advisory!
    sid2 = "b1-long-running-protected"
    clear_session_blackboard(sid2)
    clear_session_governor(sid2)
    fake_rt2 = _FakeProcessRuntime(expected_long_running=True)
    cancel_ev2 = threading.Event()
    sup2 = StallECoreSupervisor(session_id=sid2, elastic_config=cfg, llm_fn=_abort_llm)

    async def _intentional_long_tool() -> dict[str, Any]:
        await asyncio.sleep(0.12)
        return {"status": "completed", "returncode": 0, "result": "suite done"}

    res2, outcome2 = await sup2.supervise_tool_execution(
        _intentional_long_tool(),
        tool_name="process_poll",
        tool_args={"process_id": "proc_build"},
        call_id="c-build",
        process_id="proc_build",
        process_runtime=fake_rt2,
        cancel_event=cancel_ev2,
    )
    assert outcome2.woke is True
    assert outcome2.aborted_process is False
    assert fake_rt2.stopped_ids == []
    assert cancel_ev2.is_set() is False
    assert res2["returncode"] == 0
    delta2 = await get_session_blackboard(sid2).consume_tail_delta_for_prompt("C0")
    assert "steering[" in delta2
    clear_session_blackboard(sid2)
    clear_session_governor(sid2)


@pytest.mark.asyncio
async def test_fast_tool_completion_cancels_inflight_ecore_cleanly() -> None:
    sid = "b1-cancel-clean"
    clear_session_blackboard(sid)
    clear_session_governor(sid)
    ecore_cancelled = False

    async def _slow_llm(_prompt: str) -> tuple[str, float, int, int]:
        nonlocal ecore_cancelled
        try:
            await asyncio.sleep(5.0)
            return "{}", 0.01, 100, 50
        except asyncio.CancelledError:
            ecore_cancelled = True
            raise

    cfg = ElasticRuntimeConfig(llm_cores_enabled=True, stall_threshold_ms=30.0)
    sup = StallECoreSupervisor(session_id=sid, elastic_config=cfg, llm_fn=_slow_llm)

    async def _medium_tool() -> dict[str, Any]:
        await asyncio.sleep(0.08)
        return {"status": "completed", "returncode": 0, "result": "done"}

    res, outcome = await sup.supervise_tool_execution(
        _medium_tool(),
        tool_name="execute_command",
        tool_args={"command": "sleep 0.08"},
        call_id="c-med",
    )
    assert res["returncode"] == 0
    assert outcome.woke is True
    assert outcome.cancelled_fast is True
    assert ecore_cancelled is True
    assert sup.governor.snapshot()["in_flight_cores"] == 0
    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_b1a_prefetch_and_b1b_staged_patch_lifecycle(tmp_path: Path) -> None:
    sid = "b1-prefetch-and-patch"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    target_file = tmp_path / "app.py"
    target_file.write_text("x = 1\n", encoding="utf-8")

    async def _prefetch_and_patch_llm(_prompt: str) -> tuple[str, float, int, int]:
        payload = {
            "action": "stage_patch",
            "confidence": 0.90,
            "summary": "AssertionError in app.py line 1; staged fix x = 2",
            "steering_note": "Review staged patch for app.py",
            "prefetch_paths": ["app.py", "../escape.py"],
            "patch_path": "app.py",
            "patch_content": "x = 2\n",
        }
        return json.dumps(payload), 0.0004, 80, 60

    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        stall_threshold_ms=30.0,
        allow_speculative_patch=True,
    )
    sup = StallECoreSupervisor(
        session_id=sid, elastic_config=cfg, llm_fn=_prefetch_and_patch_llm
    )

    async def _read_file(rel: str) -> str:
        return (tmp_path / rel).read_text(encoding="utf-8")

    # 1. Failing tool -> staged patch stays in RAM (disk STILL untouched!)
    async def _failing_test() -> dict[str, Any]:
        await asyncio.sleep(0.12)
        return {"status": "completed", "returncode": 1, "result": "FAIL: assert x == 2"}

    _, outcome_fail = await sup.supervise_tool_execution(
        _failing_test(),
        tool_name="execute_command",
        tool_args={"command": "pytest"},
        call_id="c-fail",
        read_file_fn=_read_file,
    )
    assert outcome_fail.prefetched_paths == ("app.py",)  # ../escape.py rejected!
    assert outcome_fail.staged_patch_id is not None
    # Disk MUST NOT be mutated yet
    assert target_file.read_text(encoding="utf-8") == "x = 1\n"

    # C0 sees verified prefetch + staged patch on blackboard delta
    buf = get_session_patch_buffer(sid)
    delta = await get_session_blackboard(sid).consume_tail_delta_for_prompt(
        "C0", patch_buffer=buf
    )
    assert "prefetch:app.py (verified, E1/L2 ref=" in delta
    assert f"staged_patch id={outcome_fail.staged_patch_id}" in delta

    # C0 commits via declarative apply_speculative_patch tool
    spec = build_apply_speculative_patch_spec(None)
    listed = spec.handler({"action": "list"}, {"session_id": sid, "directory": str(tmp_path)})
    assert listed["count"] == 1
    committed = spec.handler(
        {"action": "commit", "patch_id": outcome_fail.staged_patch_id},
        {"session_id": sid, "directory": str(tmp_path)},
    )
    assert committed["committed"] is True
    assert target_file.read_text(encoding="utf-8") == "x = 2\n"

    # 2. Passing tool -> speculative patch auto-rolls back immediately!
    async def _passing_test() -> dict[str, Any]:
        await asyncio.sleep(0.12)
        return {"status": "completed", "returncode": 0, "result": "1 passed"}

    _, outcome_pass = await sup.supervise_tool_execution(
        _passing_test(),
        tool_name="execute_command",
        tool_args={"command": "pytest"},
        call_id="c-pass",
        read_file_fn=_read_file,
    )
    assert outcome_pass.staged_patch_id is None
    assert outcome_pass.rolled_back_patch_id is not None
    assert buf.pending_count == 0

    clear_session_blackboard(sid)
    clear_session_governor(sid)


def test_process_runtime_persists_expected_long_running_flag(tmp_path: Path) -> None:
    rt = ProcessRuntime(log_dir=tmp_path)
    tools = ProcessTools(rt)
    try:
        res = tools.execute(
            "process_start",
            {"command": "sleep 0.2", "expected_long_running": True},
            {"session_id": "s-lr", "agent_id": "default", "tool_call_id": "tc-1"},
        )
        pid = res["process_id"]
        info = rt.get_process_info(pid)
        assert info is not None
        assert info["expected_long_running"] is True
        rt.stop(pid)
    finally:
        tools.cleanup()


def test_parse_stall_diagnosis_defensive() -> None:
    d = parse_stall_diagnosis("```json\n{\"action\": \"steer\", \"confidence\": 1.4, \"prefetch_paths\": [\"a.py\", \"/etc/passwd\", \"../x\"]}\n```")
    assert d.action == "steer"
    assert d.confidence == 1.0
    assert d.prefetch_paths == ("a.py",)


def test_extract_ecore_usage_reads_client_handler_usage() -> None:
    from penguin.core_runtime.elastic_e_cores import (
        _extract_ecore_usage,
        resolve_fast_ecore_model_config,
    )

    class _FakeHandler:
        def __init__(self) -> None:
            self._last_usage = {
                "input_tokens": 412,
                "output_tokens": 128,
                "cost": 0.00018,
            }

        def get_last_usage(self) -> dict[str, Any]:
            return dict(self._last_usage)

    class _FakeClient:
        def __init__(self) -> None:
            self.client_handler = _FakeHandler()

    usage = _extract_ecore_usage(_FakeClient())
    assert usage["input_tokens"] == 412
    assert usage["output_tokens"] == 128
    assert usage["cost"] == pytest.approx(0.00018)

    # Also verify fast E-core config uses 2048 max_output_tokens headroom
    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        fast_model="deepseek/deepseek-v4.1-flash-1214",
    )
    fast_mc = resolve_fast_ecore_model_config(None, cfg)
    assert fast_mc is not None
    assert fast_mc.max_output_tokens == 2048


@pytest.mark.asyncio
async def test_default_ecore_llm_call_disables_openrouter_reasoning_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.core_runtime.elastic_e_cores import default_ecore_llm_call

    closed_sdk = False
    recorded_kwargs: dict[str, Any] = {}

    class _FakeAsyncSDK:
        async def close(self) -> None:
            nonlocal closed_sdk
            closed_sdk = True

    class _FakeHandler:
        def __init__(self) -> None:
            self.client = _FakeAsyncSDK()
            self._last_usage = {
                "input_tokens": 500,
                "output_tokens": 120,
                "cost": 0.00012,
            }

        def get_last_usage(self) -> dict[str, Any]:
            return dict(self._last_usage)

    class _FakeAPIClient:
        def __init__(self, _cfg: Any) -> None:
            self.client_handler = _FakeHandler()

        async def get_response(self, **kwargs: Any) -> str:
            recorded_kwargs.update(kwargs)
            return "- concise finding"

    monkeypatch.setattr("penguin.llm.api_client.APIClient", _FakeAPIClient)
    cfg = ElasticRuntimeConfig(
        llm_cores_enabled=True,
        fast_model="deepseek/deepseek-v4.1-flash-1214",
    )
    text, cost, tin, tout = await default_ecore_llm_call(
        "audit this", primary_model_config=None, elastic_config=cfg
    )
    assert text == "- concise finding"
    assert cost == pytest.approx(0.00012)
    assert tin == 500
    assert tout == 120
    assert recorded_kwargs["max_output_tokens"] == 2048
    assert recorded_kwargs["extra_body"] == {"reasoning": {"enabled": False}}
    assert closed_sdk is True


@pytest.mark.asyncio
async def test_stall_ecore_prefetch_in_multi_call_exclusive_wave_never_deadlocks() -> None:
    """Regression test for the 5013s production deadlock (2026-12-24):

    In a 2+-call wave routed through ``execute_tool_calls_concurrent``, the outer
    ``ResourceArbiter`` holds ``_exclusive_held`` around ``execute_command``.
    When the shell call exceeds ``stall_threshold_ms`` and ``E1`` returns
    ``prefetch_paths``, re-entering the same ``arbiter.acquire('read_file')``
    from inside the supervised task previously self-deadlocked forever.
    """
    from penguin.tools.arbiter import ResourceArbiter, execute_tool_calls_concurrent
    from penguin.tools.runtime import ToolCall

    sid = "b1-no-reentrant-deadlock"
    clear_session_blackboard(sid)
    clear_session_governor(sid)

    shared_arbiter = ResourceArbiter()
    prefetched = asyncio.Event()
    owners: list[asyncio.Task[Any] | None] = []
    reads: list[asyncio.Task[Any] | None] = []

    async def _prefetch_llm(_prompt: str) -> tuple[str, float, int, int]:
        return (
            json.dumps(
                {
                    "action": "prefetch",
                    "confidence": 0.85,
                    "summary": "Prefetching target source while test runs",
                    "steering_note": None,
                    "prefetch_paths": ["src/app.py"],
                }
            ),
            0.0001,
            80,
            30,
        )

    async def _read_file(rel: str) -> str:
        reads.append(asyncio.current_task())
        prefetched.set()
        return f"contents of {rel}"

    cfg = ElasticRuntimeConfig(llm_cores_enabled=True, stall_threshold_ms=30.0)

    async def _exec_call(call: ToolCall) -> dict[str, Any]:
        sup = StallECoreSupervisor(
            session_id=sid,
            elastic_config=cfg,
            arbiter=shared_arbiter,
            llm_fn=_prefetch_llm,
        )

        stalled = "test-player-damage" in str(call.arguments)
        if stalled:
            owners.append(asyncio.current_task())

        async def _run_shell() -> dict[str, Any]:
            if stalled:
                await prefetched.wait()
            return {"status": "completed", "returncode": 0, "result": "ok"}

        out, _ = await sup.supervise_tool_execution(
            _run_shell(),
            tool_name=call.name,
            tool_args=call.arguments if isinstance(call.arguments, dict) else {},
            call_id=call.id,
            read_file_fn=_read_file,
        )
        return out

    calls = [
        ToolCall(
            id="c1",
            name="execute_command",
            arguments={"command": "bash -c 'echo check'"},
            source="native_tool_call",
        ),
        ToolCall(
            id="c2",
            name="execute_command",
            arguments={"command": "bash tools/test-player-damage.sh"},
            source="native_tool_call",
        ),
    ]

    try:
        results = await asyncio.wait_for(
            execute_tool_calls_concurrent(
                calls,
                _exec_call,
                arbiter=shared_arbiter,
                max_concurrency=4,
            ),
            timeout=3.0,
        )
    finally:
        prefetched.set()
    assert len(owners) == 1
    assert reads == owners
    assert len(results) == 2
    assert all(r.status == "completed" for r in results)
    delta = await get_session_blackboard(sid).consume_tail_delta_for_prompt("C0")
    assert "prefetch:src/app.py" in delta

    clear_session_blackboard(sid)
    clear_session_governor(sid)


@pytest.mark.asyncio
async def test_resource_arbiter_timeout_on_cross_task_contention_does_not_leak() -> None:
    """Timeout on cross-task exclusive lock raises cleanly without leaking waiters."""
    from penguin.tools.arbiter import ResourceArbiter

    arb = ResourceArbiter()
    held = asyncio.Event()
    release = asyncio.Event()

    async def _holder() -> None:
        async with arb.acquire("execute_command", {"command": "rm -rf /tmp/nonexistent"}):
            held.set()
            await release.wait()

    holder_task = asyncio.create_task(_holder())
    await held.wait()

    with pytest.raises(asyncio.TimeoutError):
        async with arb.acquire("read_file", {"path": "a.py"}, timeout=0.05):
            pass

    with pytest.raises(asyncio.TimeoutError):
        async with arb.acquire("execute_command", {"command": "git checkout main"}, timeout=0.05):
            pass

    release.set()
    await holder_task

    # After holder releases, arbiter must be completely healthy and unblocked
    async with arb.acquire("read_file", {"path": "a.py"}, timeout=0.5):
        pass
    assert arb._exclusive_held is False
    assert arb._exclusive_waiters == 0
    assert arb._active_readers == 0


@pytest.mark.asyncio
async def test_stall_ecore_emits_e1_read_only_wave_core_label() -> None:
    from penguin.core_runtime.elastic_cores import ElasticWaveTracker

    sid = "b1-wave-label"
    clear_session_blackboard(sid)
    clear_session_governor(sid)
    events: list[tuple[str, dict[str, Any]]] = []

    def _capture(ev: str, payload: dict[str, Any]) -> None:
        events.append((ev, payload))

    async def _steer_llm(_prompt: str) -> tuple[str, float, int, int]:
        return (
            json.dumps(
                {
                    "action": "steer",
                    "confidence": 0.85,
                    "summary": "Narrow search scope",
                    "steering_note": "Use targeted path",
                }
            ),
            0.0002,
            100,
            40,
        )

    tracker = ElasticWaveTracker(session_id=sid, emit_event=_capture)
    await tracker.start_wave(1)
    cfg = ElasticRuntimeConfig(llm_cores_enabled=True, stall_threshold_ms=30.0)
    sup = StallECoreSupervisor(session_id=sid, elastic_config=cfg, llm_fn=_steer_llm)

    async def _slow_tool() -> dict[str, Any]:
        await asyncio.sleep(0.1)
        return {"status": "completed", "returncode": 0, "result": "ok"}

    await sup.supervise_tool_execution(
        _slow_tool(),
        tool_name="execute_command",
        tool_args={"command": "grep -rn foo ."},
        call_id="c-lbl",
        wave_tracker=tracker,
    )
    await tracker.finish_wave()

    updated = [p for e, p in events if e == "elastic.core.updated"]
    assert updated
    e1_entries = [p for p in updated if p.get("core_id") == "E1"]
    assert e1_entries, f"Expected E1 core in wave events, got {updated}"
    assert all(c["lock_class"] == "read_only" for c in e1_entries)
    assert all(c["tier"] == "L1" for c in e1_entries)
    assert all(c["activity"] == "stall_diagnose" for c in e1_entries)

    clear_session_blackboard(sid)
    clear_session_governor(sid)
