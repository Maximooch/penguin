"""Offline API dispatch regression for OpenRouter reasoning parameters."""

from __future__ import annotations

import json

import httpx
import pytest

from penguin.llm.contracts import ErrorCategory, LLMProviderError
from penguin.llm.model_config import ModelConfig
from penguin.llm.openrouter_gateway import OpenRouterGateway


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning", [True, False], ids=["direct", "sdk"])
async def test_openrouter_nonstream_auth_failure_preserves_request_shape(
    reasoning: bool,
) -> None:
    """Both paths must read a failed HTTP body and preserve model settings."""
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            401, json={"error": {"code": 401, "message": "Invalid key"}}
        )

    config = ModelConfig(
        model="openai/gpt-5" if reasoning else "openai/gpt-4",
        provider="openrouter",
        client_preference="openrouter",
        api_key="synthetic",
        reasoning_enabled=reasoning,
        reasoning_effort="medium" if reasoning else None,
        max_output_tokens=100,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        gateway = OpenRouterGateway(
            config, base_url="https://openrouter.invalid/api/v1", http_client=client
        )
        with pytest.raises(LLMProviderError, match="Invalid key") as failure:
            await gateway.get_response(
                messages=[{"role": "user", "content": "hello"}],
                max_output_tokens=50,
                stream=False,
            )
        assert failure.value.category is ErrorCategory.AUTH
        assert failure.value.status_code == 401
        assert not failure.value.retryable
        [request] = requests
        body = json.loads(request.content)
        assert body["max_tokens"] == 50
        assert body.get("reasoning") == config.get_reasoning_config()
        assert gateway.get_last_request_lifecycle().transport == (
            "http" if reasoning else "sdk"
        )
        assert config.max_output_tokens == 100
