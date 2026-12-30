"""Tests for PENGUIN_EAGER_TOOLS, ProcessTools L0 watchdog, and Trace v1 JSONL."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import time
from typing import Any

import pytest

from penguin.engine import EngineSettings
from penguin.llm.runtime import (
    EagerReadDispatcher,
    eager_tool_calls_enabled,
    execute_pending_tool_calls,
)
from penguin.llm.tool_call_accumulator import ToolCallAccumulator
from penguin.telemetry.trace_v1 import (
    TraceV1Record,
    TraceV1Sink,
    emit_trace_v1,
    trace_v1_enabled,
)
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_tools import ProcessTools
from tests.tools.process_commands import python_command
from scripts.replay_trace_v1 import load_trace_jsonl, summarize_trace_records


def test_eager_tool_calls_switch_env_and_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_EAGER_TOOLS", raising=False)
    monkeypatch.delenv("PENGUIN_EAGER_TOOL_CALLS", raising=False)
    assert eager_tool_calls_enabled(EngineSettings()) is False
    assert eager_tool_calls_enabled(EngineSettings(eager_tool_calls=True)) is True

    monkeypatch.setenv("PENGUIN_EAGER_TOOLS", "true")
    assert eager_tool_calls_enabled(EngineSettings(eager_tool_calls=False)) is True

    monkeypatch.setenv("PENGUIN_EAGER_TOOLS", "0")
    assert eager_tool_calls_enabled(EngineSettings(eager_tool_calls=True)) is False


@pytest.mark.asyncio
async def test_eager_dispatcher_fires_read_only_shell_and_files_mid_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace_path = tmp_path / "trace-v1.jsonl"
    monkeypatch.setenv("PENGUIN_TRACE_V1_PATH", str(trace_path))

    class _TM:
        async def execute_tool(
            self, name: str, args: dict[str, Any], **_kw: Any
        ) -> str:
            await asyncio.sleep(0.05)
            return f"ok:{name}"

    class _Handler:
        def __init__(self, acc: ToolCallAccumulator) -> None:
            self._tool_calls = acc

        def get_and_clear_pending_tool_calls(self) -> list[dict[str, Any]]:
            return self._tool_calls.drain()

    class _Client:
        def __init__(self, acc: ToolCallAccumulator) -> None:
            self.client_handler = _Handler(acc)
            self.model_config = type(
                "MC", (), {"provider": "openai", "model": "gpt-6.3-astra"}
            )()

    tm = _TM()
    from penguin.system.execution_context import ExecutionContext, execution_context_scope

    # In default/ask mode (permission_mode=None), eager dispatch skips shell
    # tools so it never triggers an approval prompt mid-stream, while still
    # eagerly prefetching read_file.
    ask_dispatcher = EagerReadDispatcher(tool_manager=tm)
    ask_acc = ToolCallAccumulator()
    ask_acc.set_on_call_ready(ask_dispatcher.on_call_ready)
    with execution_context_scope(ExecutionContext(session_id="s_ask", permission_mode=None)):
        ask_acc.open_call("a0", call_id="a0", name="execute_command")
        ask_acc.close_call("a0", arguments=json.dumps({"command": "git status --short"}))
        ask_acc.open_call("a1", call_id="a1", name="read_file")
        ask_acc.close_call("a1", arguments=json.dumps({"path": "README.md"}))
    assert set(ask_dispatcher.prefetched) == {"a1"}
    ask_dispatcher.cancel_all()

    dispatcher = EagerReadDispatcher(tool_manager=tm)
    acc = ToolCallAccumulator()
    acc.set_on_call_ready(dispatcher.on_call_ready)

    t0 = time.perf_counter()
    # Stream 2 read-only shell calls + 1 read_file call spaced 25ms apart under full_access.
    streamed = [
        ("c0", "execute_command", {"command": "git status --short"}),
        ("c1", "read_file", {"path": "README.md"}),
        ("c2", "execute_command", {"command": "rg -n def penguin/core.py"}),
    ]
    with execution_context_scope(
        ExecutionContext(session_id="s_full", permission_mode="full_access")
    ):
        for cid, name, args in streamed:
            acc.open_call(cid, call_id=cid, name=name)
            await asyncio.sleep(0.025)
            acc.close_call(cid, arguments=json.dumps(args))
    acc.set_on_call_ready(None)

    assert set(dispatcher.prefetched) == {"c0", "c1", "c2"}
    results = await execute_pending_tool_calls(
        api_client=_Client(acc),
        tool_manager=tm,
        persist_action_result=lambda _r, _m: None,
        eager_prefetched=dispatcher.prefetched,
        arbiter=dispatcher.arbiter,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert [r["tool_call_id"] for r in results] == ["c0", "c1", "c2"]
    # Serial would be 75ms stream + 150ms tools = 225ms; eager overlaps to ~125ms.
    assert elapsed_ms < 190.0

    # Verify Trace v1 JSONL captured all 3 eager tool calls cleanly.
    assert trace_v1_enabled() is True
    records = load_trace_jsonl(trace_path)
    assert len(records) == 3
    summary = summarize_trace_records(records)
    assert summary["tool_calls"] == 3
    assert summary["eager_dispatched_calls"] == 3
    assert summary["concurrency_classes"]["read_only"] == 3


def test_process_tools_execute_command_l0_watchdog_aborts_doomed_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_L0_WATCHDOG", "true")
    runtime = ProcessRuntime()
    tools = ProcessTools(runtime)
    py = sys.executable
    try:
        cmd = (
            f'"{py}" -u -c '
            "\"import time; print('ModuleNotFoundError: No module named bogus_xyz', flush=True); "
            'time.sleep(2.5)"'
        )
        t0 = time.perf_counter()
        result = tools.execute(
            "execute_command",
            {"command": cmd, "yield_time_ms": 2000},
            {"session_id": "s1"},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert result.get("watchdog_aborted") is True
        assert result.get("watchdog_tier") == "L0"
        assert "L0 Watchdog aborted doomed process" in str(result.get("result"))
        assert elapsed_ms < 1000.0
    finally:
        tools.close()


def test_trace_v1_sink_and_replay_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "custom-trace.jsonl"
    monkeypatch.setenv("PENGUIN_TRACE_V1_PATH", str(path))
    sink = TraceV1Sink(path)
    assert sink.write(
        TraceV1Record(
            kind="llm_turn",
            provider="openai",
            model="gpt-6.3-astra",
            exec_ms=4000.0,
            input_tokens=10000,
            output_tokens=200,
            cache_read_tokens=8000,
            cache_hit_ratio=0.8,
        )
    )
    assert emit_trace_v1(
        TraceV1Record(
            kind="tool_call",
            tool_name="execute_command",
            concurrency_class="read_only",
            eager=True,
            exec_ms=100.0,
        )
    )
    assert emit_trace_v1(
        TraceV1Record(
            kind="watchdog",
            tier="L0",
            tool_name="execute_command",
            outcome="aborted",
        )
    )

    records = load_trace_jsonl(path)
    summary = summarize_trace_records(records)
    assert summary["llm_turns"] == 1
    assert summary["tool_calls"] == 1
    assert summary["watchdog_aborts"] == 1
    assert summary["cache_hit_ratio"] == 0.8
    assert summary["eager_dispatched_calls"] == 1


def test_openai_adapter_reset_preserves_eager_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.llm.adapters.openai import OpenAIAdapter
    from penguin.llm.model_config import ModelConfig

    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    adapter = OpenAIAdapter(
        ModelConfig(model="gpt-5", provider="openai", client_preference="native")
    )
    fired: list[dict[str, Any]] = []
    adapter._tool_calls.set_on_call_ready(fired.append)

    # Resetting between turns must keep the attached eager callback intact.
    adapter._reset_tool_call_state()
    adapter._capture_responses_tool_event(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_eager_1",
                "name": "execute_command",
                "arguments": '{"command": "git status"}',
            },
        }
    )
    assert len(fired) == 1
    assert fired[0]["call_id"] == "call_eager_1"


def test_core_tool_profile_and_tool_search_progressive_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.tools.tool_manager import ToolManager
    from penguin.tools.tool_profile import active_tool_profile, search_tool_catalog

    monkeypatch.setenv("PENGUIN_TOOL_PROFILE", "core")
    assert active_tool_profile() == "core"

    tm = ToolManager(config={}, log_error_func=lambda *_a, **_kw: None)
    core_tools = tm.get_responses_tools(include_web_search=False)
    core_names = {t["name"] for t in core_tools}
    assert len(core_names) <= 16
    assert "execute_command" in core_names
    assert "read_ref" in core_names
    assert "tool_search" in core_names
    assert "select_tests" in core_names
    assert "browser_open_tab" not in core_names

    # Searching for browser tools activates them on demand.
    search_res = tm._execute_tool_search(
        {"query": "browser open tab", "limit": 5, "activate": True}
    )
    assert any(m["name"] == "browser_open_tab" for m in search_res["matches"])
    assert "browser_open_tab" in search_res["activated"]

    after_tools = tm.get_responses_tools(include_web_search=False)
    after_names = {t["name"] for t in after_tools}
    assert "browser_open_tab" in after_names

    # Full profile still returns the broader catalog.
    monkeypatch.setenv("PENGUIN_TOOL_PROFILE", "full")
    full_tools = tm.get_responses_tools(include_web_search=False)
    assert len(full_tools) > len(core_tools) + 15

    # Standalone catalog ranker prefers exact/name matches first.
    ranked = search_tool_catalog(tm.get_tools(), "memory_search", limit=3)
    assert ranked[0]["name"] == "memory_search"


def test_l0_watchdog_does_not_poison_request_id_on_delayed_first_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commands silent for >100ms must still finish in-band instead of spinning on cached request_id."""
    monkeypatch.setenv("PENGUIN_L0_WATCHDOG", "true")
    runtime = ProcessRuntime(log_dir=tmp_path)
    tools = ProcessTools(runtime)
    ctx = {
        "session_id": "sess_delay",
        "agent_id": "default",
        "directory": str(tmp_path),
        "tool_call_id": "call_delay_1",
    }
    try:
        res = tools.execute(
            "execute_command",
            {
                "command": python_command(
                    "import time; time.sleep(0.25); print('done_after_delay')"
                ),
                "yield_time_ms": 2000,
            },
            ctx,
        )
        assert res["process_status"] == "exited"
        assert "done_after_delay" in res["output"]
        assert res["action"] == "execute_command"
    finally:
        tools.close()


def test_process_poll_preserves_canonical_action_name(tmp_path: Path) -> None:
    """process_poll must stamp action='process_poll' so models never see/call unknown 'process'."""
    runtime = ProcessRuntime(log_dir=tmp_path)
    tools = ProcessTools(runtime)
    ctx = {
        "session_id": "sess_poll",
        "agent_id": "default",
        "directory": str(tmp_path),
        "tool_call_id": "call_poll_start",
    }
    try:
        started = tools.execute(
            "process_start",
            {"command": python_command("print('hello_poll')")},
            ctx,
        )
        polled = tools.execute(
            "process_poll",
            {"process_id": started["process_id"], "wait_ms": 1000},
            {**ctx, "tool_call_id": "call_poll_1"},
        )
        assert polled["action"] == "process_poll"
    finally:
        tools.close()


def test_tool_result_surfaces_error_when_result_and_output_missing() -> None:
    """Dicts like {'error': 'Unknown tool: process'} must never render as empty string."""
    from penguin.tools.runtime import tool_result_from_action_result

    tr = tool_result_from_action_result(
        {"action": "process", "error": "Unknown tool: process"}
    )
    assert tr.status == "error"
    assert "Unknown tool: process" in tr.output


@pytest.mark.parametrize(
    "mutating_cmd",
    [
        "awk 'BEGIN{system(\"rm -rf /tmp/x\")}'",
        "sed 'w /tmp/pwn' file.txt",
        "sed -n '1e rm -rf /tmp/x' file.txt",
        "env rm -rf /tmp/x",
        "git diff --output=/tmp/x",
        "git -c core.pager=sh status",
        "sort -o /tmp/x file.txt",
        "uniq input.txt output.txt",
        "rg --pre=sh pattern",
        "date -s '2026-01-01'",
        "find . -fprint0 /tmp/x",
    ],
)
def test_read_only_shell_classifier_rejects_mutating_bypasses(mutating_cmd: str) -> None:
    from penguin.tools.arbiter import is_read_only_shell_command

    assert is_read_only_shell_command(mutating_cmd) is False
