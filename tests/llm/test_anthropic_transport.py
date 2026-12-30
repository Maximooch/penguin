"""Offline Anthropic wire, idle-deadline and stream release contracts."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anthropic
import pytest

from penguin.llm import anthropic_transport
from penguin.llm.adapters.anthropic import AnthropicAdapter, sdk_httpx
from penguin.llm.api_client import APIClient
from penguin.llm.contracts import ErrorCategory, LLMProviderError, ProviderRequestStatus
from penguin.llm.model_config import ModelConfig
from penguin.llm.runtime import call_with_retry

from .provider_contract_fixtures import (
    ANTHROPIC_USAGE,
    AnthropicResponse,
    AnthropicStreamChunk,
    AnthropicStreamDelta,
    build_anthropic_handler,
)

_IDLE = "PENGUIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_SECONDS"
_MESSAGES = [{"role": "user", "content": "hello"}]


def _text(text: str = "answer") -> AnthropicStreamChunk:
    return AnthropicStreamChunk(
        "content_block_delta", AnthropicStreamDelta("text_delta", text=text)
    )


class _Stream:
    def __init__(
        self, *events: Any, pings: bool = False, final_stall: bool = False
    ) -> None:
        self.events = list(events)
        self.pings = pings
        self.final_stall = final_stall
        self.waiting = asyncio.Event()
        self.closed = 0

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> Any:
        if self.events:
            return self.events.pop(0)
        self.waiting.set()
        if self.pings:
            return AnthropicStreamChunk("ping")
        await asyncio.Event().wait()
        raise AssertionError("Unexpected release")

    async def get_final_message(self) -> Any:
        if self.final_stall:
            await asyncio.Event().wait()
        return SimpleNamespace(stop_reason="end_turn", usage={})

    async def aclose(self) -> None:
        self.closed += 1


def _adapter(stream: _Stream) -> Any:
    adapter = build_anthropic_handler(
        stream_chunks=[], final_text="ok", usage=ANTHROPIC_USAGE
    )
    adapter.async_client.messages.create = AsyncMock(return_value=stream)
    return adapter


@pytest.mark.parametrize("value", ["", "0", "-1", "nan", "inf", "bad"])
def test_invalid_settings_cannot_remove_the_watchdog(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(_IDLE, value)
    assert anthropic_transport.stream_idle_seconds() == 600


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["headers", "idle", "ping", "text", "tool", "final"])
async def test_stalled_stream_is_released_before_next_request(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv(_IDLE, "0.01")
    first = _Stream(pings=mode == "ping", final_stall=mode == "final")
    if mode == "text":
        first.events.append(_text("partial"))
    if mode == "tool":
        first.events.append(
            AnthropicStreamChunk(
                "content_block_start",
                content_block=SimpleNamespace(
                    type="tool_use", id="tool_1", name="read"
                ),
            )
        )
    if mode == "final":
        first.events.append(AnthropicStreamChunk("message_stop"))
    adapter = _adapter(first)
    if mode == "headers":

        async def stall(**_kwargs: Any) -> None:
            await asyncio.Event().wait()

        adapter.async_client.messages.create = stall
    seen = AsyncMock()
    async with asyncio.timeout(3):
        with pytest.raises(LLMProviderError) as raised:
            await adapter.get_response(_MESSAGES, stream=True, stream_callback=seen)
    error = raised.value.error
    assert error.category is ErrorCategory.TIMEOUT
    assert error.retryable
    assert error.provider_data["chunk_timeout_seconds"] == 0.01
    assert error.provider_data["phase"] == {
        "headers": "response_headers",
        "final": "final_message",
    }.get(mode, "next_event")
    assert bool(error.provider_data.get("tool_call_started")) == (mode == "tool")
    assert not adapter.get_and_clear_pending_tool_calls()
    lifecycle = adapter.get_last_request_lifecycle()
    assert lifecycle.status is ProviderRequestStatus.DISCONNECTED
    assert lifecycle.ended_at is not None
    assert first.closed == int(mode != "headers")
    assert seen.await_count == int(mode == "text")

    second = _Stream(_text(), AnthropicStreamChunk("message_stop"))
    adapter.async_client.messages.create = AsyncMock(return_value=second)
    assert await adapter.get_response(_MESSAGES, stream=True) == "answer"
    assert second.closed == 1
    assert adapter.get_last_error() is None
    assert (
        adapter.get_last_request_lifecycle().status is ProviderRequestStatus.COMPLETED
    )


@pytest.mark.asyncio
async def test_external_cancellation_keeps_its_own_lifecycle() -> None:
    stream = _Stream()
    adapter = _adapter(stream)
    statuses = []

    async def request() -> None:
        try:
            await adapter.get_response(_MESSAGES, stream=True)
        finally:
            statuses.append(adapter.get_last_request_lifecycle().status)

    async with asyncio.timeout(3):
        task = asyncio.create_task(request())
        await stream.waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert statuses == [ProviderRequestStatus.CANCELLED]
    assert stream.closed == 1


@pytest.mark.asyncio
async def test_slow_callback_is_outside_provider_idle_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_IDLE, "0.005")
    stream = _Stream(_text("one"), _text("two"), AnthropicStreamChunk("message_stop"))
    adapter = _adapter(stream)

    async def consume(_text: str, _kind: str) -> None:
        await asyncio.sleep(0.02)

    assert (
        await adapter.get_response(_MESSAGES, stream=True, stream_callback=consume)
        == "onetwo"
    )
    assert stream.closed == 1


@pytest.mark.asyncio
async def test_transport_options_reach_sdk_but_never_the_json_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the installed SDK against a recording, network-free transport."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fixture")
    config = ModelConfig(
        model="claude-sonnet-4-6",
        provider="anthropic",
        client_preference="native",
        api_key="sk-ant-fixture",
    )
    adapter = AnthropicAdapter(config)
    requests = []

    def capture(request: Any) -> Any:
        requests.append(request)
        return sdk_httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                b"event: content_block_delta\n"
                b'data: {"type":"content_block_delta","index":0,'
                b'"delta":{"type":"text_delta","text":"ok"}}\n\n'
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
            ),
        )

    try:
        for client in (adapter.sync_client, adapter.async_client):
            assert client.max_retries == 0
            assert client.timeout.as_dict() == {
                "connect": 5,
                "write": 10,
                "pool": 10,
                "read": 600,
            }
        await adapter.async_client.close()
        adapter.async_client = anthropic.AsyncAnthropic(
            api_key="sk-ant-fixture",
            max_retries=0,
            http_client=sdk_httpx.AsyncClient(
                transport=sdk_httpx.MockTransport(capture)
            ),
        )
        prepared = await adapter.prepare_request(_MESSAGES, stream=True)
        assert await adapter.get_response(_MESSAGES, stream=True) == "ok"
        assert len(requests) == 1
        assert requests[0].extensions["timeout"] == {
            "connect": 5,
            "write": 10,
            "pool": 10,
            "read": None,
        }
        assert json.loads(requests[0].content) == prepared.body
    finally:
        await adapter.async_client.close()
        adapter.sync_client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["none", "text", "tool"])
async def test_stall_retries_only_before_visible_text_or_a_tool(
    monkeypatch: pytest.MonkeyPatch, progress: str
) -> None:
    monkeypatch.setenv(_IDLE, "0.005")
    stream = _Stream()
    if progress == "text":
        stream.events.append(_text("visible"))
    elif progress == "tool":
        stream.events.append(
            AnthropicStreamChunk(
                "content_block_start",
                content_block=SimpleNamespace(
                    type="tool_use", id="tool_1", name="read"
                ),
            )
        )
    adapter = _adapter(stream)
    create = adapter.async_client.messages.create
    create.side_effect = [
        stream,
        AnthropicResponse(text="recovered", usage=ANTHROPIC_USAGE),
    ]
    monkeypatch.setattr("penguin.llm.api_client.get_adapter", lambda *_a, **_k: adapter)
    client = APIClient(adapter.model_config)
    assert client.client_handler is adapter
    monkeypatch.setattr(client, "count_tokens", lambda _: 2)
    seen = []
    request = call_with_retry(
        api_client=client,
        messages=_MESSAGES,
        streaming=True,
        stream_callback=seen.append,
        extra_kwargs={},
        sleep=AsyncMock(),
    )
    async with asyncio.timeout(3):
        if progress == "none":
            assert await request == "recovered"
            assert create.await_count == 2
            assert seen == ["recovered"]
        else:
            with pytest.raises(LLMProviderError) as exc:
                await request
            assert exc.value.category is ErrorCategory.TIMEOUT
            assert create.await_count == 1
            assert seen == (["visible"] if progress == "text" else [])
    assert stream.closed == 1


@pytest.mark.asyncio
async def test_stalled_close_cannot_change_a_terminal_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(anthropic_transport, "_SETUP_SECONDS", 0.005)
    stream = _Stream(_text(), AnthropicStreamChunk("message_stop"))
    release = AsyncMock(side_effect=asyncio.Event().wait)
    monkeypatch.setattr(stream, "aclose", release)
    adapter = _adapter(stream)
    async with asyncio.timeout(3):
        assert await adapter.get_response(_MESSAGES, stream=True) == "answer"
    assert (
        adapter.get_last_request_lifecycle().status is ProviderRequestStatus.COMPLETED
    )
    release.assert_awaited_once()
