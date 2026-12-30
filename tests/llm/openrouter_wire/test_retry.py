"""One replay budget across real SDK and direct HTTP retries."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from penguin.llm.contracts import ErrorCategory, LLMProviderError, ProviderRequestStatus
from penguin.llm.runtime import call_with_retry
from penguin.utils.errors import LLMEmptyResponseError

from .fake_openrouter import RouterWire, stream
from .sse import answer, chunk, error, events, tool_fragment

if TYPE_CHECKING:
    from penguin.llm.retry import RetryNotice


def _billing(tokens: int) -> httpx.Response:
    return httpx.Response(
        402,
        json=error(
            402,
            f"Requested 4096 tokens, but can only afford {tokens:,}.",
            limit_source="openrouter_credits",
        ),
    )


async def _run(wire: RouterWire, **kwargs: Any) -> str:
    kwargs.setdefault("sleep", AsyncMock())
    return await call_with_retry(
        api_client=wire.client,
        messages=wire.messages,
        streaming=kwargs.pop("streaming", True),
        stream_callback=wire.collect,
        extra_kwargs=kwargs.pop("extra_kwargs", {}),
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("affordable", "expected"), [(1200, 1136), (530, 512)])
async def test_402_lowers_only_this_attempt_reservation(
    wire: RouterWire, affordable: int, expected: int
) -> None:
    wire.responses.extend([_billing(affordable), answer()])
    notices: list[RetryNotice] = []
    kwargs = {"max_output_tokens": 4096}
    assert await _run(wire, extra_kwargs=kwargs, on_retry=notices.append) == "Recovered"
    assert [b["max_tokens"] for b in wire.bodies] == [4096, expected]
    assert kwargs == {"max_output_tokens": 4096}
    assert wire.client.model_config.max_output_tokens == 4096
    assert [n.category for n in notices] == ["reservation"]
    assert wire.received == [("Recovered", "assistant")]


@pytest.mark.asyncio
@pytest.mark.parametrize("tokens", [400, 9000])
async def test_402_never_increases_or_uses_an_unsafe_reservation(
    wire: RouterWire, tokens: int
) -> None:
    wire.responses.append(_billing(tokens))
    with pytest.raises(LLMProviderError) as exc:
        await _run(wire, extra_kwargs={"max_output_tokens": 4096})
    assert exc.value.category is ErrorCategory.BILLING
    assert exc.value.diagnostic_id
    assert len(wire.requests) == 1


@pytest.mark.asyncio
async def test_second_reservation_failure_stays_billing(wire: RouterWire) -> None:
    wire.responses.extend([_billing(1100), _billing(900)])
    with pytest.raises(LLMProviderError) as exc:
        await _run(wire)
    assert exc.value.category is ErrorCategory.BILLING
    assert [body["max_tokens"] for body in wire.bodies][1:] == [1036]
    assert wire.received == []


@pytest.mark.asyncio
async def test_in_flight_budget_waits_for_hint_then_replays_once(
    wire: RouterWire,
) -> None:
    wire.responses.extend(
        [
            httpx.Response(
                402,
                headers={"Retry-After": "3"},
                json=error(402, "wait", limit_source="openrouter_in_flight_budget"),
            ),
            answer(),
        ]
    )
    delay = AsyncMock()
    assert await _run(wire, sleep=delay) == "Recovered"
    delay.assert_awaited_once_with(3.0)
    assert [body["stream"] for body in wire.bodies] == [True, False]
    assert wire.received == [("Recovered", "assistant")]


@pytest.mark.asyncio
async def test_backoff_records_group_and_previous_failure_for_each_attempt(
    wire: RouterWire,
) -> None:
    wire.responses.extend(
        [
            stream(
                events(chunk(reasoning="first"), done=False), httpx.ReadError("lost")
            ),
            httpx.Response(
                429, json=error(429, "limited"), headers={"Retry-After": "200"}
            ),
            answer(),
        ]
    )
    notices: list[RetryNotice] = []
    records: list[dict[str, Any]] = []
    usage: list[dict[str, Any]] = []
    delay = AsyncMock()

    def on_retry(notice: RetryNotice) -> None:
        notices.append(notice)
        records.append(wire.client.get_last_request_lifecycle().to_dict())

    assert (
        await _run(wire, sleep=delay, on_retry=on_retry, usage_callback=usage.append)
        == "Recovered"
    )
    records.append(wire.client.get_last_request_lifecycle().to_dict())
    assert len(usage) == 3
    assert usage[-1]["total_tokens"] == 22
    assert [call.args for call in delay.await_args_list] == [(0.5,), (60.0,)]
    assert [notice.attempt for notice in notices] == [2, 3]
    assert all(n.max_attempts == 3 and n.diagnostic_id for n in notices)
    assert [n.previous_request_id for n in notices] == [
        r["request_id"] for r in records[:2]
    ]
    assert [r["attempt"] for r in records] == [1, 2, 3]
    assert [r["previous_error_category"] for r in records] == [
        None,
        "network",
        "rate_limit",
    ]
    assert [r["previous_request_id"] for r in records] == [
        None,
        records[0]["request_id"],
        records[1]["request_id"],
    ]
    assert len({r["request_id"] for r in records}) == 3
    assert {r["attempt_group_id"] for r in records} == {notices[0].attempt_group_id}
    assert [r["status"] for r in records] == ["disconnected", "failed", "completed"]
    assert wire.received == [("first", "reasoning"), ("Recovered", "assistant")]


@pytest.mark.asyncio
async def test_503_exhaustion_is_exactly_three_generation_requests(
    wire: RouterWire,
) -> None:
    wire.responses.extend(
        httpx.Response(503, json=error(503, "overloaded")) for _ in range(3)
    )
    delay = AsyncMock()
    with pytest.raises(LLMProviderError) as exc:
        await _run(wire, sleep=delay)
    assert exc.value.category is ErrorCategory.PROVIDER_UNAVAILABLE
    assert [call.args for call in delay.await_args_list] == [(0.5,), (1.0,)]
    assert len(wire.requests) == 3
    assert wire.received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [False, True])
async def test_disconnect_after_output_or_discarded_tool_is_terminal(
    wire: RouterWire, tool: bool
) -> None:
    delta = (
        tool_fragment(0, "{", name="read_file", call_id="a")
        if tool
        else chunk(content="partial")
    )
    wire.responses.append(stream(events(delta, done=False), httpx.ReadError("lost")))
    with pytest.raises(LLMProviderError) as exc:
        await _run(wire)
    assert exc.value.partial_output is (not tool)
    assert exc.value.category is ErrorCategory.NETWORK
    assert len(wire.requests) == 1
    assert wire.received == ([] if tool else [("partial", "assistant")])
    assert not wire.gateway.has_pending_tool_call()


@pytest.mark.asyncio
async def test_cancellation_during_backoff_never_dispatches_again(
    wire: RouterWire,
) -> None:
    wire.responses.append(httpx.Response(503, json=error(503, "unavailable")))

    async def cancel(_: float) -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _run(wire, sleep=cancel)
    assert len(wire.requests) == 1
    assert (
        wire.client.get_last_request_lifecycle().status
        is ProviderRequestStatus.CANCELLED
    )


@pytest.mark.asyncio
async def test_empty_recovery_sends_short_tool_results_and_preserves_history(
    wire: RouterWire,
) -> None:
    calls = [
        {
            "type": "function",
            "id": f"t{i}",
            "function": {"name": "read", "arguments": "{}"},
        }
        for i in range(6)
    ]
    wire.messages.append({"role": "assistant", "content": "", "tool_calls": calls})
    for i in range(len(calls)):
        wire.messages.append(
            {
                "role": "tool",
                "tool_call_id": f"t{i}",
                "content": "a" * 12000 + f" artifact={i}",
            }
        )
    before = deepcopy(wire.messages)
    wire.responses.extend([answer(""), answer()])
    assert await _run(wire, streaming=False) == "Recovered"
    assert wire.messages == before
    outgoing = wire.bodies[-1]["messages"]
    tools = [row for row in outgoing if row["role"] == "tool"]
    assert [t["tool_call_id"] for t in tools] == [c["id"] for c in calls]
    assert sum(len(t["content"]) for t in tools) <= 8192
    assert all(0 < len(t["content"]) <= 2048 for t in tools)
    assert tools[-1]["content"].endswith("artifact=5")
    assert outgoing[-1]["role"] == "user"


@pytest.mark.asyncio
async def test_second_empty_is_structured_and_does_not_begin_a_new_budget(
    wire: RouterWire,
) -> None:
    wire.responses.extend([answer(""), answer("")])
    with pytest.raises(LLMEmptyResponseError) as exc:
        await _run(wire, streaming=False)
    assert exc.value.diagnostics["attempts"] == 2
    assert exc.value.diagnostic_id
    assert len(wire.requests) == 2
    assert wire.received == []
