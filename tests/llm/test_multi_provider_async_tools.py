"""Multi-provider contract tests for AsyncToolBridge across OpenAI, OpenRouter, and Gemini."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest

from penguin.llm.adapters.openai import OpenAIAdapter
from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_transform import normalize_openai_responses_tools
from penguin.tools.async_tool_bridge import (
    AsyncToolBridge,
    format_gemini_live_tool_response,
    format_openai_responses_deferred_outputs,
    normalize_gemini_live_tools,
)
from penguin.tools.process_runtime import ProcessRuntime


def test_openai_responses_tools_preserve_and_apply_async_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PENGUIN_OPENAI_ASYNC_TOOLS", raising=False)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "async": True,
            "function": {
                "name": "execute_command",
                "description": "Run shell command",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]
    normalized = normalize_openai_responses_tools(tools)
    assert "async" not in normalized[0]
    assert normalized[1]["async"] is True

    # Env var can enable async: true for default slow tools without modifying schemas.
    monkeypatch.setenv("PENGUIN_OPENAI_ASYNC_TOOLS", "true")
    plain_tools = [
        {
            "type": "function",
            "function": {
                "name": "execute_command",
                "description": "",
                "parameters": {},
            },
        },
        {
            "type": "function",
            "function": {"name": "read_file", "description": "", "parameters": {}},
        },
    ]
    env_norm = normalize_openai_responses_tools(plain_tools)
    assert env_norm[0]["async"] is True
    assert "async" not in env_norm[1]


def test_openai_adapter_skips_running_placeholder_and_emits_single_deferred_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    cfg = ModelConfig(model="gpt-5", provider="openai", client_preference="native")
    adapter = OpenAIAdapter(cfg)

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Run pytest and read README.md"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_build",
                    "type": "function",
                    "function": {
                        "name": "execute_command",
                        "arguments": '{"command":"pytest"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_build",
            "status": "running",
            "content": "Background process started",
            "metadata": {"async_tool_running": True},
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_read",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"README.md"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_read",
            "status": "completed",
            "content": "# Penguin",
        },
        {
            "role": "tool",
            "tool_call_id": "call_build",
            "status": "completed",
            "content": "42 passed",
            "metadata": {"async_tool_late_result": True},
        },
    ]

    items = adapter._build_codex_input_items(messages)
    fn_calls = [
        item["call_id"] for item in items if item.get("type") == "function_call"
    ]
    fn_outputs = [
        (item["call_id"], item["output"])
        for item in items
        if item.get("type") == "function_call_output"
    ]
    assert fn_calls == ["call_build", "call_read"]
    assert fn_outputs == [("call_read", "# Penguin"), ("call_build", "42 passed")]


def test_openrouter_formats_running_ack_and_late_completion_without_duplicate_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    cfg = ModelConfig(
        model="deepseek/deepseek-chat",
        provider="openrouter",
        client_preference="openrouter",
    )
    gw = OpenRouterGateway(cfg)

    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Run tests and check README"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_bg",
                    "type": "function",
                    "function": {
                        "name": "execute_command",
                        "arguments": '{"command":"pytest"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_bg",
            "status": "running",
            "content": "Background process started",
            "metadata": {"async_tool_running": True},
        },
        {"role": "assistant", "content": "Checking README while tests run."},
        {
            "role": "tool",
            "tool_call_id": "call_bg",
            "status": "completed",
            "content": "42 passed",
            "metadata": {"async_tool_late_result": True},
        },
    ]

    prepared = gw._clean_conversation_format(messages)
    # Only one assistant tool_call for call_bg (no duplicate synthesized for late result).
    assistant_tool_call_ids = [
        tc["id"]
        for m in prepared
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list)
        for tc in m["tool_calls"]
    ]
    assert assistant_tool_call_ids == ["call_bg"]

    # Ack stayed role="tool"; late completion became structured role="user" notification.
    assert prepared[2]["role"] == "tool"
    assert prepared[2]["tool_call_id"] == "call_bg"
    assert prepared[-1]["role"] == "user"
    assert "[Background tool completed: call_id=call_bg]" in prepared[-1]["content"]
    assert "42 passed" in prepared[-1]["content"]


def test_gemini_live_non_blocking_tools_and_response_scheduling() -> None:
    tools = [
        {
            "type": "function",
            "function": {
                "name": "execute_command",
                "description": "Run shell command",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    gemini_tools = normalize_gemini_live_tools(tools)
    assert gemini_tools == [
        {
            "functionDeclarations": [
                {
                    "name": "execute_command",
                    "description": "Run shell command",
                    "parameters": {"type": "object", "properties": {}},
                    "behavior": "NON_BLOCKING",
                }
            ]
        }
    ]

    payload = format_gemini_live_tool_response(
        {
            "role": "tool",
            "tool_call_id": "call_g1",
            "status": "completed",
            "content": "42 passed",
        },
        name="execute_command",
        scheduling="INTERRUPT",
    )
    assert payload == {
        "functionResponses": [
            {
                "id": "call_g1",
                "name": "execute_command",
                "response": {
                    "status": "completed",
                    "result": "42 passed",
                    "scheduling": "INTERRUPT",
                },
            }
        ]
    }


@pytest.mark.asyncio
async def test_shared_async_tool_bridge_produces_deferred_outputs_for_all_providers() -> (
    None
):
    runtime = ProcessRuntime()
    bridge = AsyncToolBridge(runtime, default_quick_wait_ms=25, poll_slice_ms=20)
    py = sys.executable

    try:
        running = await bridge.start_async_process(
            "call_multi",
            f'"{py}" -u -c "import time; time.sleep(0.15); print(\'multi ok\', flush=True)"',
            quick_wait_ms=25,
        )
        assert running["status"] == "running"
        assert format_openai_responses_deferred_outputs([running]) == []

        # Process launch and pipe draining can exceed 250 ms on a busy host.
        # Wait for the actual exit while leaving the bridge's cursor untouched.
        terminal = await asyncio.to_thread(
            runtime.poll,
            running["metadata"]["process_id"],
            since_sequence=0,
            wait_ms=5_000,
            wait_for_exit=True,
        )
        assert terminal["process_status"] == "exited"
        late = await bridge.drain_completed_results()
        assert len(late) == 1
        assert await bridge.drain_completed_results() == []

        openai_items = format_openai_responses_deferred_outputs(late)
        assert len(openai_items) == 1
        assert openai_items[0]["type"] == "function_call_output"
        assert openai_items[0]["call_id"] == "call_multi"
        assert "multi ok" in openai_items[0]["output"]

        gemini_resp = format_gemini_live_tool_response(
            late[0], name="execute_command", scheduling="WHEN_IDLE"
        )
        assert gemini_resp["functionResponses"][0]["id"] == "call_multi"
        assert "multi ok" in gemini_resp["functionResponses"][0]["response"]["result"]
    finally:
        runtime.cleanup()
