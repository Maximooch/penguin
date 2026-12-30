"""Concurrent calls must keep tool queues, lifecycle and result metadata separate."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.llm import api_client as client_module
from penguin.llm.api_client import APIClient
from penguin.llm.contracts import FinishReason, LLMCallResult
from penguin.llm.model_config import ModelConfig

from .provider_contract_fixtures import build_openrouter_handler


def _client(monkeypatch: pytest.MonkeyPatch) -> APIClient:
    gateway = build_openrouter_handler(
        monkeypatch, stream_chunks=[], usage={}, final_text=""
    )
    monkeypatch.setattr(client_module, "get_adapter", lambda *_: gateway)
    client = APIClient(
        ModelConfig(model="fake", provider="fake", client_preference="native")
    )
    monkeypatch.setattr(client, "count_tokens", lambda _: 3)
    return client


def _completion(label: str, tokens: int) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=label,
                    reasoning=f"thinking-{label}",
                    tool_calls=[
                        {
                            "id": label,
                            "function": {"name": "read_file", "arguments": "{}"},
                        }
                    ],
                ),
                finish_reason="tool_calls",
            )
        ],
        usage={"prompt_tokens": tokens, "completion_tokens": 5},
    )


@pytest.mark.asyncio
async def test_overlapping_calls_cannot_drain_other_tools_or_lifecycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    adapter = client.client_handler
    first_sent = asyncio.Event()
    second_returned = asyncio.Event()
    first_drained = asyncio.Event()
    eager: dict[str, list[dict[str, Any]]] = {"one": [], "two": []}

    async def create(*, messages: list[dict[str, Any]], **_: Any) -> SimpleNamespace:
        label = messages[-1]["content"]
        if label == "one":
            first_sent.set()
            await second_returned.wait()
        return _completion(label, 11 if label == "one" else 22)

    monkeypatch.setattr(adapter.client.chat.completions, "create", create)

    async def call(label: str) -> tuple[LLMCallResult, list[dict[str, Any]]]:
        if label == "two":
            await first_sent.wait()
        accumulator = adapter._tool_calls
        accumulator.set_on_call_ready(eager[label].append)
        try:
            result = await client.get_response_result(
                [{"role": "user", "content": label}], stream=False
            )
        finally:
            accumulator.set_on_call_ready(None)
        if label == "two":
            second_returned.set()
            await first_drained.wait()
        pending = adapter.get_and_clear_pending_tool_calls()
        if label == "one":
            first_drained.set()
        assert client.get_last_response_result() is result
        assert result.lifecycle is adapter.get_last_request_lifecycle()
        assert adapter.get_last_reasoning() == f"thinking-{label}"
        return result, pending

    first, second = await asyncio.wait_for(asyncio.gather(call("one"), call("two")), 5)
    assert first[0].lifecycle is not second[0].lifecycle
    for (result, pending), label, tokens in [(first, "one", 11), (second, "two", 22)]:
        assert result.text == label
        assert result.finish_reason is FinishReason.TOOL_CALLS
        assert result.reasoning == f"thinking-{label}"
        assert result.usage["input_tokens"] == tokens
        assert result.tool_calls == pending == eager[label]
        assert [call["call_id"] for call in pending] == [label]
    assert client.get_last_response_result() is None
    assert adapter.get_last_request_lifecycle() is None
    assert not adapter.has_pending_tool_call()


@pytest.mark.asyncio
async def test_child_task_cannot_steal_parent_queue_and_returns_its_own_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    adapter = client.client_handler

    async def create(*, messages: list[dict[str, Any]], **_: Any) -> SimpleNamespace:
        return _completion(messages[-1]["content"], 7)

    monkeypatch.setattr(adapter.client.chat.completions, "create", create)

    async def child() -> LLMCallResult:
        assert adapter.get_and_clear_pending_tool_calls() == []
        return await client.get_response_result([{"role": "user", "content": "child"}])

    parent = await client.get_response_result([{"role": "user", "content": "parent"}])
    result = await asyncio.create_task(child())
    assert result.tool_calls[0]["call_id"] == "child"
    assert client.get_last_response_result() is parent
    assert adapter.get_and_clear_pending_tool_calls() == parent.tool_calls
    assert parent.tool_calls[0]["call_id"] == "parent"
