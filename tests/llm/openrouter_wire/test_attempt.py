"""APIClient must separate diagnostic, tool, and assistant channels."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from penguin.llm.contracts import (
    ErrorCategory,
    LLMCallStatus,
    ProviderRequestStatus,
)

from .fake_openrouter import RouterWire, stream
from .sse import answer, chunk, error, events, tool_fragment


@pytest.mark.asyncio
async def test_typed_error_has_no_assistant_text_but_legacy_call_has_diagnostic(
    wire: RouterWire,
) -> None:
    wire.responses.extend(
        httpx.Response(402, json=error(402, "Insufficient credits (diag_id=or_fixed)"))
        for _ in range(2)
    )
    result = await wire.client.get_response_result(wire.messages, stream=False)
    assert result.error is not None and result.error.category is ErrorCategory.BILLING
    assert result.status is LLMCallStatus.FATAL_ERROR
    assert result.text == ""
    assert result.diagnostic_id == "or_fixed"
    assert not result.completed_event_seen
    assert result.lifecycle.status is ProviderRequestStatus.FAILED
    legacy = await wire.client.get_response(wire.messages, stream=False)
    assert "Add credits" in legacy
    assert "Diagnostic ID: or_fixed" in legacy
    assert wire.client.get_last_response_result().text == ""
    assert len(wire.requests) == 2


@pytest.mark.asyncio
async def test_diagnostic_looking_assistant_text_remains_an_answer(
    wire: RouterWire,
) -> None:
    wire.responses.append(answer("[Error: a literal example]"))
    result = await wire.client.get_response_result(wire.messages, stream=False)
    assert result.succeeded
    assert result.error is None
    assert result.diagnostic_id is None
    assert result.text == "[Error: a literal example]"


@pytest.mark.asyncio
async def test_nested_callback_can_use_same_client_without_stealing_outer_calls(
    wire: RouterWire,
) -> None:
    wire.responses.extend(
        [
            stream(
                events(
                    tool_fragment(0, '{"path":', call_id="outer", name="read_file"),
                    chunk(content="Reading"),
                    tool_fragment(0, '"a"}'),
                    chunk(finish="tool_calls"),
                )
            ),
            answer("nested"),
        ]
    )
    nested = []

    async def callback(text: str, message_type: str) -> None:
        if message_type == "assistant":
            nested.append(
                await wire.client.get_response_result(
                    [{"role": "user", "content": text}], stream=False
                )
            )

    outer = await wire.client.get_response_result(
        wire.messages, stream=True, stream_callback=callback
    )
    [inner] = nested
    assert inner.succeeded and inner.text == "nested"
    assert inner.usage["total_tokens"] == 22
    assert not inner.tool_calls and not inner.streamed_assistant_chunks
    assert inner.lifecycle is not outer.lifecycle
    assert outer.text == "Reading"
    assert outer.streamed_assistant_chunks
    assert outer.tool_calls[0]["arguments"] == '{"path":"a"}'
    assert wire.client.get_last_response_result() is outer
    assert wire.gateway.get_and_clear_pending_tool_calls() == outer.tool_calls


@pytest.mark.asyncio
async def test_disconnect_marks_partial_output_and_tools_without_releasing_them(
    wire: RouterWire,
) -> None:
    wire.responses.append(
        stream(
            events(
                chunk(content="partial"),
                tool_fragment(0, "{", name="read_file"),
                done=False,
            ),
            httpx.ReadError("lost socket"),
        )
    )
    result = await wire.client.get_response_result(
        wire.messages, stream=True, stream_callback=wire.collect
    )
    assert result.status is LLMCallStatus.RETRYABLE_ERROR
    assert result.streamed_assistant_chunks and result.tool_call_started
    assert wire.received == [("partial", "assistant")]
    assert result.text == "" and not result.pending_tool_call
    assert result.tool_calls == []
    assert not wire.gateway.has_pending_tool_call()
    wire.responses.append(answer("again"))
    next_attempt = await wire.client.get_response_result(wire.messages, stream=False)
    assert next_attempt.succeeded
    assert (
        not next_attempt.tool_call_started
        and not next_attempt.streamed_assistant_chunks
    )


@pytest.mark.asyncio
async def test_typed_cancellation_propagates_after_output_and_records_cancellation(
    wire: RouterWire,
) -> None:
    response = stream(events(chunk(content="partial"), done=False), asyncio.Event())
    source = response.stream
    wire.responses.append(response)

    async def run() -> None:
        try:
            await wire.client.get_response_result(
                wire.messages, stream=True, stream_callback=wire.collect
            )
        finally:
            result = wire.client.get_last_response_result()
            assert result.status is LLMCallStatus.CANCELLED
            assert result.streamed_assistant_chunks
            assert result.text == ""
            assert result.lifecycle.status is ProviderRequestStatus.CANCELLED

    task = asyncio.create_task(run())
    await asyncio.wait_for(source.waiting.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert source.closed
