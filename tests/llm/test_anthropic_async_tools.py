"""Contract and ProcessRuntime integration tests for Anthropic Async Tools."""

from __future__ import annotations

import asyncio
import sys
from functools import partial
from typing import Any

import pytest

from penguin.llm.adapters.anthropic import AnthropicAdapter
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_transform import normalize_anthropic_tools
from penguin.tools.anthropic_async_tools import (
    ANTHROPIC_WAIT_TOOL_TYPE,
    AnthropicAsyncToolBridge,
    build_anthropic_wait_tool,
    supports_anthropic_async_tools,
)
from penguin.tools.process_runtime import ProcessRuntime


def _make_adapter(monkeypatch: pytest.MonkeyPatch, model: str) -> AnthropicAdapter:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    cfg = ModelConfig(
        model=model,
        provider="anthropic",
        client_preference="native",
    )
    return AnthropicAdapter(cfg)


def test_supports_anthropic_async_tools_version_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_ANTHROPIC_ASYNC_TOOLS", raising=False)
    assert supports_anthropic_async_tools("claude-opus-4-8") is True
    assert supports_anthropic_async_tools("claude-opus-4.8-20261101") is True
    assert supports_anthropic_async_tools("claude-5-sonnet") is True
    assert supports_anthropic_async_tools("claude-sonnet-4-5") is False
    assert supports_anthropic_async_tools("claude-3-5-sonnet-20241022") is False

    monkeypatch.setenv("PENGUIN_ANTHROPIC_ASYNC_TOOLS", "true")
    assert supports_anthropic_async_tools("claude-sonnet-4-5") is True
    assert (
        supports_anthropic_async_tools("claude-opus-4-8", env_override=False) is False
    )


def test_normalize_anthropic_tools_preserves_wait_tool() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            },
        },
        build_anthropic_wait_tool(max_wait_seconds=120),
    ]
    normalized = normalize_anthropic_tools(tools)
    assert len(normalized) == 2
    assert normalized[0]["name"] == "read_file"
    assert "input_schema" in normalized[0]
    assert normalized[1] == {
        "type": ANTHROPIC_WAIT_TOOL_TYPE,
        "name": "wait",
        "max_wait_seconds": 120,
    }


@pytest.mark.asyncio
async def test_adapter_prepare_request_injects_wait_tool_for_opus_4_8(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_ANTHROPIC_ASYNC_TOOLS", raising=False)
    adapter = _make_adapter(monkeypatch, "claude-opus-4-8")
    base_tools = [
        {
            "name": "execute_command",
            "description": "Run shell command",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    prepared = await adapter.prepare_request(
        messages=[{"role": "user", "content": "Run tests"}],
        tools=base_tools,
        max_wait_seconds=300,
    )
    req_tools = prepared.body["tools"]
    assert len(req_tools) == 2
    assert req_tools[1] == {
        "type": ANTHROPIC_WAIT_TOOL_TYPE,
        "name": "wait",
        "max_wait_seconds": 300,
    }
    # Does not mutate caller's tool list or duplicate if already declared.
    assert len(base_tools) == 1
    prepared_again = await adapter.prepare_request(
        messages=[{"role": "user", "content": "Run tests"}],
        tools=req_tools,
    )
    assert len(prepared_again.body["tools"]) == 2


@pytest.mark.asyncio
async def test_adapter_does_not_inject_wait_tool_for_older_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_ANTHROPIC_ASYNC_TOOLS", raising=False)
    adapter = _make_adapter(monkeypatch, "claude-sonnet-4-5")
    prepared = await adapter.prepare_request(
        messages=[{"role": "user", "content": "Run tests"}],
        tools=[
            {
                "name": "read_file",
                "description": "Read",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
    )
    assert len(prepared.body["tools"]) == 1


def test_format_messages_preserves_running_and_late_result_without_duplicate_tool_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = _make_adapter(monkeypatch, "claude-opus-4-8")
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Run the test suite and inspect README.md."},
        {
            "role": "assistant",
            "content": "Starting the test suite.",
            "tool_calls": [
                {
                    "id": "toolu_build",
                    "type": "function",
                    "function": {
                        "name": "execute_command",
                        "arguments": '{"command": "pytest"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_build",
            "status": "running",
            "content": "Build queued in background",
        },
        {
            "role": "assistant",
            "content": "While tests run, I will read README.md.",
            "tool_calls": [
                {
                    "id": "toolu_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path": "README.md"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_read",
            "status": "completed",
            "content": "# Penguin",
        },
        {
            "role": "assistant",
            "content": "Waiting for the build to finish.",
            "tool_calls": [
                {
                    "id": "toolu_wait",
                    "type": "function",
                    "function": {"name": "wait", "arguments": '{"seconds": 30}'},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_wait",
            "status": "completed",
            "content": "Wait finished.",
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_build",
            "status": "completed",
            "content": "42 passed, 0 failed",
        },
    ]

    formatted = adapter.format_messages(messages)

    # First tool_result must preserve status="running".
    turn1_tool_msg = formatted[2]
    assert turn1_tool_msg["role"] == "user"
    assert turn1_tool_msg["content"][0] == {
        "type": "tool_result",
        "tool_use_id": "toolu_build",
        "content": "Build queued in background",
        "status": "running",
    }

    # Final user message has both toolu_wait and the late toolu_build result,
    # and NO duplicate assistant tool_use for toolu_build was synthesized!
    all_tool_use_ids = [
        block["id"]
        for msg in formatted
        if msg["role"] == "assistant" and isinstance(msg["content"], list)
        for block in msg["content"]
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    assert all_tool_use_ids == ["toolu_build", "toolu_read", "toolu_wait"]

    final_user = formatted[-1]
    assert final_user["role"] == "user"
    assert [b["tool_use_id"] for b in final_user["content"]] == [
        "toolu_wait",
        "toolu_build",
    ]
    assert final_user["content"][1]["status"] == "completed"
    assert "is_error" not in final_user["content"][1]


@pytest.mark.asyncio
async def test_process_runtime_async_bridge_running_then_wait_and_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = ProcessRuntime()
    # Hold the child at input() until the running acknowledgement was observed.
    # Startup latency varies across Windows hosts and under concurrent CI load.
    monkeypatch.setattr(runtime, "start", partial(runtime.start, stdin=True))
    bridge = AnthropicAsyncToolBridge(
        runtime, default_quick_wait_ms=40, poll_slice_ms=25
    )
    adapter = _make_adapter(monkeypatch, "claude-opus-4-8")
    py = sys.executable

    try:
        # 1. Fast command finishes synchronously within quick_wait_ms.
        fast_msg = await bridge.start_async_process(
            "toolu_fast",
            f'"{py}" -u -c "print(\'instant ok\', flush=True)"',
            quick_wait_ms=5_000,
        )
        assert fast_msg["status"] == "completed"
        assert "instant ok" in fast_msg["content"]
        assert not bridge.has_open_processes()

        # 2. Slow command returns status="running", then completes via handle_wait_tool.
        running_msg = await bridge.start_async_process(
            "toolu_slow",
            f"\"{py}\" -u -c \"print('started', flush=True); "
            "input(); print('42 passed', flush=True)\"",
            quick_wait_ms=40,
        )
        assert running_msg["status"] == "running"
        assert bridge.open_tool_use_ids == ["toolu_slow"]

        runtime.write_stdin(running_msg["metadata"]["process_id"], "go\n")
        wait_msgs = await bridge.handle_wait_tool("toolu_wait", seconds=5.0)
        assert len(wait_msgs) == 2
        assert wait_msgs[0]["tool_call_id"] == "toolu_wait"
        assert wait_msgs[1]["tool_call_id"] == "toolu_slow"
        assert wait_msgs[1]["status"] == "completed"
        assert "42 passed" in wait_msgs[1]["content"]
        assert not bridge.has_open_processes()

        # Verify the resulting conversation formats cleanly for Anthropic Messages API.
        formatted = adapter.format_messages(
            [
                {"role": "user", "content": "Run slow test"},
                {
                    "role": "assistant",
                    "content": "Starting test.",
                    "tool_calls": [
                        {
                            "id": "toolu_slow",
                            "type": "function",
                            "function": {"name": "execute_command", "arguments": "{}"},
                        }
                    ],
                },
                running_msg,
                {
                    "role": "assistant",
                    "content": "Waiting.",
                    "tool_calls": [
                        {
                            "id": "toolu_wait",
                            "type": "function",
                            "function": {"name": "wait", "arguments": '{"seconds": 3}'},
                        }
                    ],
                },
                *wait_msgs,
            ]
        )
        assert formatted[2]["content"][0]["status"] == "running"
        assert [b["tool_use_id"] for b in formatted[-1]["content"]] == [
            "toolu_wait",
            "toolu_slow",
        ]

        # 3. Drain the completed background job exactly once.
        bg_msg = await bridge.start_async_process(
            "toolu_bg",
            f'"{py}" -u -c "input(); print(\'bg done\', flush=True)"',
            quick_wait_ms=20,
        )
        assert bg_msg["status"] == "running"
        process_id = bg_msg["metadata"]["process_id"]
        assert not await bridge.drain_completed_results()
        runtime.write_stdin(process_id, "go\n")
        snapshot = await asyncio.to_thread(
            runtime.poll, process_id, wait_ms=5_000, wait_for_exit=True
        )
        assert snapshot["process_status"] == "exited"
        drained = await bridge.drain_completed_results()
        assert len(drained) == 1
        assert drained[0]["tool_call_id"] == "toolu_bg"
        assert drained[0]["status"] == "completed"
        assert "bg done" in drained[0]["content"]
        assert not await bridge.drain_completed_results()
    finally:
        runtime.cleanup()
