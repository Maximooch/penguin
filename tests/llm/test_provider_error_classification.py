import pytest

from penguin.llm.contracts import ErrorCategory
from penguin.llm.provider_transform import build_llm_error, normalize_error_category


@pytest.mark.parametrize("status_code", [500, 502, 503, 520, 521, 523, 525, 526, 527, 529])
def test_transient_upstream_and_cloudflare_5xx_are_retryable(status_code: int) -> None:
    err = build_llm_error(
        message=f"OpenAI OAuth Codex stream_request failed (status={status_code})",
        provider="openai",
        model="gpt-6.3-astra",
        status_code=status_code,
    )
    assert err.category == ErrorCategory.PROVIDER_UNAVAILABLE
    assert err.retryable is True


@pytest.mark.parametrize("status_code", [408, 504, 522, 524])
def test_timeout_status_codes_are_retryable(status_code: int) -> None:
    err = build_llm_error(
        message=f"Gateway timeout (status={status_code})",
        provider="openai",
        model="gpt-6.3-astra",
        status_code=status_code,
    )
    assert err.category == ErrorCategory.TIMEOUT
    assert err.retryable is True


def test_501_not_implemented_remains_non_retryable() -> None:
    assert normalize_error_category(status_code=501) == ErrorCategory.RUNTIME
    err = build_llm_error(
        message="Not implemented",
        provider="openai",
        status_code=501,
    )
    assert err.retryable is False
