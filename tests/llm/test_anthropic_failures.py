"""Anthropic failure, cancellation and usage contracts without external traffic."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMProviderError,
    ProviderRequestStatus,
)

from .provider_contract_fixtures import (
    ANTHROPIC_USAGE,
    AnthropicStreamChunk,
    AnthropicStreamDelta,
    build_anthropic_handler,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_partial_text_followed_by_failure_never_becomes_a_success(
    cancelled: bool,
) -> None:
    failure = asyncio.CancelledError() if cancelled else httpx.ReadError("")
    adapter = build_anthropic_handler(
        stream_chunks=[
            SimpleNamespace(
                type="message_start", message=SimpleNamespace(usage=ANTHROPIC_USAGE)
            ),
            AnthropicStreamChunk(
                "content_block_delta", AnthropicStreamDelta("text_delta", text="prefix")
            ),
            failure,
        ],
        final_text="",
        usage=ANTHROPIC_USAGE,
    )
    close = AsyncMock()
    adapter.async_client.messages.stream_response.close = close
    received = []
    expected = asyncio.CancelledError if cancelled else LLMProviderError
    with pytest.raises(expected):
        await adapter.get_response(
            [{"role": "user", "content": "hello"}],
            stream=True,
            stream_callback=received.append,
        )
    assert received == ["prefix"]
    assert adapter.get_last_request_lifecycle().status is (
        ProviderRequestStatus.CANCELLED
        if cancelled
        else ProviderRequestStatus.DISCONNECTED
    )
    assert adapter.get_last_error().retryable is not cancelled
    assert adapter.get_last_usage()["input_tokens"] == ANTHROPIC_USAGE.input_tokens
    close.assert_awaited_once()


@pytest.mark.asyncio
async def test_overload_is_typed_and_the_next_turn_is_clean() -> None:
    adapter = build_anthropic_handler(
        stream_chunks=[
            AnthropicStreamChunk(
                "error", error={"type": "overloaded_error", "message": "temporary"}
            )
        ],
        final_text="ok",
        usage=ANTHROPIC_USAGE,
    )
    messages = [{"role": "user", "content": "hello"}]
    with pytest.raises(LLMProviderError, match="temporary") as exc:
        await adapter.get_response(messages, stream=True)
    assert exc.value.category is ErrorCategory.PROVIDER_UNAVAILABLE
    assert exc.value.retryable
    assert adapter.get_last_request_lifecycle().terminal_event == "error"
    assert await adapter.get_response(messages, stream=False) == "ok"
    assert adapter.get_last_request_lifecycle().terminal_event == "completion"
    assert adapter.get_last_error() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", ".", "y"])
@pytest.mark.parametrize("streaming", [True, False])
async def test_empty_and_short_answers_do_not_generate_diagnostic_text(
    text: str, streaming: bool
) -> None:
    adapter = build_anthropic_handler(
        stream_chunks=[
            AnthropicStreamChunk(
                "content_block_delta", AnthropicStreamDelta("text_delta", text=text)
            ),
            AnthropicStreamChunk("message_stop"),
        ],
        final_text=text,
        usage=ANTHROPIC_USAGE,
    )
    assert await adapter.get_response([], stream=streaming) == text
    assert adapter.get_last_error() is None
    assert adapter.get_last_finish_reason() is FinishReason.STOP


@pytest.mark.asyncio
async def test_limit_after_native_tool_start_discards_partial_arguments() -> None:
    adapter = build_anthropic_handler(
        stream_chunks=[
            AnthropicStreamChunk(
                "content_block_start",
                content_block=SimpleNamespace(
                    type="tool_use", id="t", name="write_file", input={}
                ),
            ),
            SimpleNamespace(
                type="message_delta", delta=SimpleNamespace(stop_reason="max_tokens")
            ),
            AnthropicStreamChunk("message_stop"),
        ],
        final_text="",
        usage=ANTHROPIC_USAGE,
    )
    with pytest.raises(LLMProviderError) as exc:
        await adapter.get_response([], stream=True)
    assert exc.value.finish_reason is FinishReason.LENGTH
    assert not exc.value.retryable
    assert exc.value.error.provider_data["tool_call_started"] is True
    assert not adapter.has_pending_tool_call()
