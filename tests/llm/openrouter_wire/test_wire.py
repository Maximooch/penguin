"""OpenRouter wire contract including real SDK parsing of malformed streams."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import httpx
import pytest

from penguin.constants import get_catalog_max_output_tokens_cap
from penguin.core_runtime.model_runtime import build_model_config_for_model
from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMProviderError,
    ProviderRequestStatus,
)

from .fake_openrouter import RouterWire, stream
from .sse import USAGE, answer, chunk, error, events, tool_fragment

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
async def test_catalog_cap_and_reasoning_are_on_the_wire(
    wire: RouterWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def specs(_: str) -> dict[str, int]:
        return {"context_length": 1048576, "max_output_tokens": 393216}

    config, _ = await build_model_config_for_model(
        "openrouter/deepseek/deepseek-v4.1-flash-1017",
        model_configs={},
        fetch_specs=specs,
    )
    wire.configure(monkeypatch, config)
    wire.responses.append(answer("done"))
    assert await wire.call(streaming=False) == "done"
    [body] = wire.bodies
    assert body["max_tokens"] == get_catalog_max_output_tokens_cap()
    assert body["model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert body.get("reasoning") == ({"effort": "medium"} if wire.direct else None)
    assert "extra_headers" not in body
    assert (
        wire.gateway.get_last_request_lifecycle().status
        is ProviderRequestStatus.COMPLETED
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "detail", "expected", "retryable"),
    [
        (402, 402, "Insufficient credits", "billing", False),
        (429, "insufficient_quota", "Balance exhausted", "billing", False),
        (429, 429, "Rate limited", "rate_limit", True),
        (502, 502, "Bad gateway", "provider_unavailable", True),
        (503, 503, "No eligible provider", "provider_unavailable", True),
        (401, 401, "Unauthorized", "auth", False),
        (400, 400, "Invalid request", "bad_request", False),
    ],
)
async def test_http_errors_are_typed_without_hidden_sdk_retries(
    wire: RouterWire,
    status: int,
    code: int | str,
    detail: str,
    expected: str,
    retryable: bool,
) -> None:
    wire.responses.append(
        httpx.Response(
            status,
            json=error(code, detail, provider_name="wire"),
            headers={"Retry-After": "7"},
        )
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    failure = exc.value.error
    assert failure is wire.gateway.get_last_error()
    assert failure.category.value == expected
    assert failure.retryable is retryable
    assert failure.status_code == status
    assert failure.provider_data["provider_name"] == "wire"
    assert failure.retry_after_seconds == 7
    assert (
        wire.gateway.get_last_request_lifecycle().status is ProviderRequestStatus.FAILED
    )
    assert len(wire.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize(
    ("code", "category", "retryable"),
    [
        ("server_error", "provider_unavailable", True),
        ("insufficient_quota", "billing", False),
        ("429", "rate_limit", True),
    ],
)
async def test_provider_error_inside_http_success(
    wire: RouterWire,
    streaming: bool,
    code: str,
    category: str,
    retryable: bool,
) -> None:
    payload = error(code, "Provider stopped", retry_after_seconds="2.5")
    wire.responses.append(
        stream(events({**chunk(finish="error"), **payload}, done=False))
        if streaming
        else httpx.Response(200, json=payload)
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call(streaming=streaming)
    failure = exc.value.error
    assert failure.category.value == category
    assert failure.retryable is retryable
    assert failure.retry_after_seconds == 2.5
    assert failure.provider_data["error_code"] == code
    assert failure.message == "Provider stopped"
    assert wire.received == []
    assert wire.gateway.get_last_finish_reason() is FinishReason.ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("exc_type", [httpx.ReadError, httpx.RemoteProtocolError])
@pytest.mark.parametrize("visible", [False, True])
async def test_socket_error_after_deltas_is_disconnected(
    wire: RouterWire, exc_type: type[httpx.TransportError], visible: bool
) -> None:
    delta = chunk(content="partial") if visible else chunk(reasoning="thinking")
    response = stream(events(delta, done=False), exc_type(""))
    source = response.stream
    wire.responses.append(response)
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.category is ErrorCategory.NETWORK
    assert exc.value.retryable
    assert wire.received == (
        [("partial", "assistant")] if visible else [("thinking", "reasoning")]
    )
    assert (
        wire.gateway.get_last_request_lifecycle().status
        is ProviderRequestStatus.DISCONNECTED
    )
    assert source.closed


@pytest.mark.asyncio
async def test_usage_chunk_with_repeated_finish_is_only_accounting(
    wire: RouterWire,
) -> None:
    wire.responses.append(
        stream(
            events(
                ": OPENROUTER PROCESSING",
                chunk(content="hello "),
                chunk(content="world"),
                chunk(finish="stop"),
                {**chunk(finish="stop"), "usage": USAGE},
            )
        )
    )
    assert await wire.call() == "hello world"
    assert wire.received == [("hello ", "assistant"), ("world", "assistant")]
    assert wire.gateway.get_last_usage()["total_tokens"] == 22
    lifecycle = wire.gateway.get_last_request_lifecycle()
    assert lifecycle.status is ProviderRequestStatus.COMPLETED
    assert lifecycle.finish_reason is FinishReason.STOP
    assert lifecycle.provider_response_id == "gen-synthetic-001"
    assert lifecycle.terminal_event == "finish_reason"
    assert lifecycle.request_payload_hash
    assert wire.bodies[0]["stream_options"]["include_usage"] is True


@pytest.mark.asyncio
async def test_empty_length_is_truncation_and_cannot_execute_tools(
    wire: RouterWire,
) -> None:
    wire.responses.append(
        stream(
            events(
                chunk(reasoning="thinking"),
                tool_fragment(0, '{"path":', call_id="call_a", name="read_file"),
                {**chunk(finish="length"), "usage": USAGE},
            )
        )
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.finish_reason is FinishReason.LENGTH
    assert "truncat" in str(exc.value).lower()
    assert not exc.value.retryable
    assert not wire.gateway.has_pending_tool_call()
    assert wire.gateway.get_last_usage()["reasoning_tokens"] == 4


@pytest.mark.asyncio
async def test_unconfigured_watchdog_waits_and_cancellation_closes_stream(
    wire: RouterWire,
) -> None:
    release = asyncio.Event()
    response = stream(events(": OPENROUTER PROCESSING", done=False), release)
    source = response.stream
    wire.responses.append(response)

    async def call() -> None:
        try:
            await wire.call()
        finally:
            state = wire.gateway.get_last_request_lifecycle()
            assert state.status is ProviderRequestStatus.CANCELLED

    task = asyncio.create_task(call())
    await asyncio.wait_for(source.waiting.wait(), timeout=3)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert source.closed


@pytest.mark.asyncio
async def test_configured_idle_watchdog_cancels_stalled_stream(
    wire: RouterWire, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_OPENROUTER_STREAM_CHUNK_TIMEOUT_SECONDS", "0.01")
    response = stream(events(": OPENROUTER PROCESSING", done=False), asyncio.Event())
    source = response.stream
    wire.responses.append(response)
    with pytest.raises(LLMProviderError) as exc:
        await asyncio.wait_for(wire.call(), 3)
    assert exc.value.category is ErrorCategory.TIMEOUT
    assert source.closed


@pytest.mark.asyncio
async def test_missing_image_is_text_on_the_wire(
    wire: RouterWire, tmp_path: Path
) -> None:
    wire.messages[0]["content"] = [
        {"type": "image_url", "image_path": str(tmp_path / "deleted.png")}
    ]
    wire.responses.append(answer("ok"))
    assert await wire.call(streaming=False) == "ok"
    [part] = wire.bodies[0]["messages"][0]["content"]
    assert part["type"] == "text"
    assert "image_path" not in part
    assert "image_path" in wire.messages[0]["content"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [b"data: {bad}\n\n", b"data: {}\n\n", b"data: [DONE]\n\n"]
)
async def test_incomplete_stream_never_releases_inflight_tools(
    wire: RouterWire, bad: bytes
) -> None:
    wire.responses.append(
        stream(
            events(
                tool_fragment(0, '{"path":', call_id="c", name="read_file"), done=False
            ),
            bad,
        )
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.category is ErrorCategory.NETWORK
    assert exc.value.error.provider_data["tool_call_started"]
    assert not wire.gateway.has_pending_tool_call()
    assert not wire.gateway._tool_calls.has_open()
    wire.responses.append(answer("recovered"))
    assert await wire.call(streaming=False) == "recovered"
    assert not wire.gateway.has_pending_tool_call()
    assert wire.gateway.get_last_error() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hint", "expected"),
    [
        ("-1", None),
        ("inf", None),
        ("nan", None),
        ("invalid", None),
        ("123456789", 60.0),
    ],
)
async def test_delay_is_finite_nonnegative_and_bounded(
    wire: RouterWire, hint: str, expected: float | None
) -> None:
    wire.responses.append(
        httpx.Response(
            429, json=error(429, "Too many requests"), headers={"Retry-After": hint}
        )
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.retry_after_seconds == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "hint", "retryable", "affordable"),
    [
        ("openrouter_key_limit", "1", False, None),
        ("openrouter_in_flight_budget", None, False, None),
        ("openrouter_in_flight_budget", "3", True, None),
        ("openrouter_credits", None, False, 1200),
    ],
)
async def test_402_distinguishes_affordable_tokens_and_temporary_reservations(
    wire: RouterWire,
    source: str,
    hint: str | None,
    retryable: bool,
    affordable: int | None,
) -> None:
    message = "Requested 4096 tokens, but can only afford 1,200."
    wire.responses.append(
        httpx.Response(
            402,
            json=error(402, message, limit_source=source),
            headers={"Retry-After": hint} if hint else {},
        )
    )
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.retryable is retryable
    assert exc.value.category is (
        ErrorCategory.RATE_LIMIT if retryable else ErrorCategory.BILLING
    )
    assert exc.value.error.provider_data.get("affordable_tokens") == affordable
    assert exc.value.error.provider_data["limit_source"] == source


@pytest.mark.asyncio
async def test_plain_text_402_is_billing_without_disclosing_raw_body(
    wire: RouterWire,
) -> None:
    wire.responses.append(httpx.Response(402, text="sensitive upstream body"))
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.category is ErrorCategory.BILLING
    assert not exc.value.retryable
    assert "sensitive upstream body" not in repr(exc.value.error)


@pytest.mark.asyncio
async def test_terminal_tool_limit_discards_nonstreaming_calls(
    wire: RouterWire,
) -> None:
    body = answer("").json()
    choice = body["choices"][0]
    choice["finish_reason"] = "length"
    choice["message"]["tool_calls"] = [
        {
            "type": "function",
            "id": "partial",
            "function": {"name": "read_file", "arguments": "{"},
        }
    ]
    wire.responses.append(httpx.Response(200, json=body))
    with pytest.raises(LLMProviderError) as exc:
        await wire.call(streaming=False)
    assert exc.value.finish_reason is FinishReason.LENGTH
    assert not wire.gateway.has_pending_tool_call()


@pytest.mark.asyncio
async def test_repeated_and_whitespace_deltas_reach_the_callback_once(
    wire: RouterWire,
) -> None:
    wire.responses.append(
        stream(
            events(
                chunk(content="haha"),
                chunk(content="haha"),
                chunk(content=" "),
                chunk(content="ok", finish="stop"),
            )
        )
    )
    assert await wire.call() == "hahahaha ok"
    assert wire.received == [
        (part, "assistant") for part in ("haha", "haha", " ", "ok")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["truncated", "reused_index", "reused_id"])
async def test_malformed_terminal_tool_calls_are_not_runnable(
    wire: RouterWire, problem: str
) -> None:
    deltas = [tool_fragment(0, '{"path":', call_id="first", name="read_file")]
    if problem == "reused_index":
        deltas.append(tool_fragment(0, '"a"}', call_id="second"))
    if problem == "reused_id":
        deltas.append(tool_fragment(0, '"a"}'))
        deltas.append(tool_fragment(1, "{}", call_id="first", name="list_files"))
    wire.responses.append(stream(events(*deltas, chunk(finish="tool_calls"))))
    with pytest.raises(LLMProviderError, match="malformed tool calls") as exc:
        await wire.call()
    assert not exc.value.retryable
    assert exc.value.error.provider_data["tool_call_started"]
    assert wire.gateway.get_and_clear_pending_tool_calls() == []


@pytest.mark.asyncio
async def test_only_real_http_402_can_resize_a_reservation(wire: RouterWire) -> None:
    payload = error(402, "can only afford 1024", limit_source="openrouter_credits")
    wire.responses.append(stream(events(payload, done=False)))
    with pytest.raises(LLMProviderError) as exc:
        await wire.call()
    assert exc.value.category is ErrorCategory.BILLING
    assert "affordable_tokens" not in exc.value.error.provider_data
