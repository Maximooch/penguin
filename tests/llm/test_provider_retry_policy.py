"""Properties for finite generation budgets and request-local replay protection."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import given, strategies as st

from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMCallResult,
    LLMCallStatus,
    LLMError,
)
from penguin.llm.retry import ProviderRetryPolicy
from penguin.llm.runtime import call_with_retry


@given(
    attempt=st.integers(min_value=1, max_value=5),
    visible=st.booleans(),
    buffered=st.booleans(),
    pending=st.booleans(),
    started=st.booleans(),
    retryable=st.booleans(),
    finish=st.sampled_from(list(FinishReason)),
    category=st.sampled_from(list(ErrorCategory)),
)
def test_retry_requires_an_unused_budget_and_no_side_effects(
    attempt: int,
    visible: bool,
    buffered: bool,
    pending: bool,
    started: bool,
    retryable: bool,
    finish: FinishReason,
    category: ErrorCategory,
) -> None:
    policy = ProviderRetryPolicy(max_retries=2)
    result = LLMCallResult(
        text="partial" if buffered else "",
        finish_reason=finish,
        status=LLMCallStatus.RETRYABLE_ERROR,
        error=LLMError(message="synthetic", category=category, retryable=retryable),
        tool_call_started=started,
    )
    retry = policy.next_retry(
        result,
        attempt=attempt,
        visible=visible,
        pending=pending,
        requested_tokens=None,
        adjusted_reservation=False,
        recovered_empty=False,
    )
    allowed = (
        attempt <= 2
        and not any((visible, buffered, pending, started))
        and retryable
        and finish
        not in {
            FinishReason.LENGTH,
            FinishReason.CONTENT_FILTER,
            FinishReason.TOOL_CALLS,
        }
        and category
        in {
            ErrorCategory.NETWORK,
            ErrorCategory.RATE_LIMIT,
            ErrorCategory.PROVIDER_UNAVAILABLE,
            ErrorCategory.TIMEOUT,
        }
    )
    assert (retry is not None) is allowed


@pytest.mark.parametrize(
    ("provider", "limit"),
    [
        ("openrouter", 2),
        ("anthropic", 2),
        ("openai", 1),
        ("other", 1),
    ],
)
def test_engine_may_reduce_the_provider_budget(provider: str, limit: int) -> None:
    client = SimpleNamespace(model_config=SimpleNamespace(provider=provider))
    for configured in (0, 1, 5):
        settings = SimpleNamespace(retry_attempts=configured, backoff_seconds=0.25)
        policy = ProviderRetryPolicy.for_client(client, settings=settings)
        assert policy.max_retries == min(configured, limit)
        assert policy.delay(1, None) == 0.25
        assert policy.delay(2, None) == 0.5
        assert policy.delay(10**9, float("nan")) == 60.0
        assert policy.delay(2, 0.0) == 0.0


@pytest.mark.asyncio
async def test_invalid_typed_response_never_dispatches_a_second_time() -> None:
    client = SimpleNamespace(
        get_response_result=AsyncMock(return_value="invalid"),
        get_response=AsyncMock(return_value="duplicate"),
    )
    with pytest.raises(TypeError, match="LLMCallResult"):
        await call_with_retry(
            api_client=client,
            messages=[],
            streaming=False,
            stream_callback=None,
            extra_kwargs={},
        )
    client.get_response_result.assert_awaited_once()
    client.get_response.assert_not_awaited()


@pytest.mark.asyncio
async def test_literal_error_prefix_remains_ordinary_assistant_text() -> None:
    text = "[Error: literal example from a manual]"
    client = SimpleNamespace(
        get_response_result=AsyncMock(return_value=LLMCallResult(text=text))
    )
    chunks: list[str] = []
    result = await call_with_retry(
        api_client=client,
        messages=[],
        streaming=True,
        stream_callback=chunks.append,
        extra_kwargs={},
    )
    assert result == text
    assert chunks == [text]
    client.get_response_result.assert_awaited_once()
