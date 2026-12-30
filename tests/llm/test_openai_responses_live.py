"""One small paid Responses request per explicitly enabled OpenAI route."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from penguin.llm.adapters.openai import OpenAIAdapter
from penguin.llm.api_client import ConnectionPoolManager
from penguin.llm.contracts import FinishReason, ProviderRequestStatus
from penguin.llm.model_config import ModelConfig
from penguin.system.execution_context import ExecutionContext, execution_context_scope


def _adapter(monkeypatch: pytest.MonkeyPatch, route: str) -> OpenAIAdapter:
    """Use only the credentials and model selected for this smoke test."""
    switch = f"PENGUIN_LIVE_OPENAI_{route.upper()}"
    if os.environ.get(switch) != "1":
        pytest.skip(f"Set {switch}=1 to authorize a live request")
    model = os.environ.get("PENGUIN_LIVE_OPENAI_MODEL", "").strip()
    if not model:
        pytest.fail("Select PENGUIN_LIVE_OPENAI_MODEL for this route")
    subscription = route == "subscription"
    required = f"{switch}_TOKEN"
    token = os.environ.get(required, "").strip()
    if not token:
        pytest.fail(f"Set {required} for the selected route")

    # No implicit use or refresh of a saved account, and no cross-route fallback.
    monkeypatch.setattr(
        "penguin.llm.adapters.openai.get_provider_credential", lambda _: None
    )
    for key in (
        "OPENAI_BASE_URL",
        "PENGUIN_OPENAI_COMPACT_THRESHOLD",
        "OPENAI_OAUTH_REFRESH_TOKEN",
        "OPENAI_OAUTH_EXPIRES_AT_MS",
        "OPENAI_ACCOUNT_ID",
        "OPENAI_API_KEY",
        "OPENAI_OAUTH_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    if subscription:
        monkeypatch.setenv("OPENAI_OAUTH_ACCESS_TOKEN", token)
        account = os.environ.get(f"{switch}_ACCOUNT_ID", "").strip()
        if account:
            monkeypatch.setenv("OPENAI_ACCOUNT_ID", account)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", token)
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
    return OpenAIAdapter(
        ModelConfig(
            model=model,
            provider="openai",
            client_preference="native",
            reasoning_enabled=False,
            native_tools=False,
        )
    )


@pytest.mark.parametrize("route", ["native", "subscription"])
def test_live_smoke_requires_route_specific_opt_in(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    other = "subscription" if route == "native" else "native"
    monkeypatch.delenv(f"PENGUIN_LIVE_OPENAI_{route.upper()}", raising=False)
    monkeypatch.setenv(f"PENGUIN_LIVE_OPENAI_{other.upper()}", "1")
    with pytest.raises(pytest.skip.Exception):
        _adapter(monkeypatch, route)


@pytest.mark.parametrize("route", ["native", "subscription"])
@pytest.mark.asyncio
async def test_live_smoke_preflight_isolates_routes_without_network(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setenv(f"PENGUIN_LIVE_OPENAI_{route.upper()}", "1")
    monkeypatch.setenv("PENGUIN_LIVE_OPENAI_MODEL", "gpt-5.2")
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "background")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://incompatible.invalid")
    monkeypatch.setenv("PENGUIN_LIVE_OPENAI_NATIVE_TOKEN", "sk-test")
    monkeypatch.setenv("PENGUIN_LIVE_OPENAI_SUBSCRIPTION_TOKEN", "test-token")
    monkeypatch.setenv("PENGUIN_LIVE_OPENAI_SUBSCRIPTION_ACCOUNT_ID", "acct-test")
    monkeypatch.setenv("OPENAI_API_KEY", "wrong-key")
    monkeypatch.setenv("OPENAI_OAUTH_ACCESS_TOKEN", "wrong-token")
    monkeypatch.setenv("OPENAI_OAUTH_REFRESH_TOKEN", "never-use")
    adapter = _adapter(monkeypatch, route)
    prepared = await adapter.prepare_request([{"role": "user", "content": "OK"}])
    assert prepared.route == (
        "openai.responses" if route == "native" else "openai.codex_oauth.responses"
    )
    assert "background" not in prepared.body
    assert "OPENAI_OAUTH_REFRESH_TOKEN" not in os.environ
    assert "OPENAI_BASE_URL" not in os.environ
    assert adapter._client_kwargs["api_key"] == (
        "sk-test" if route == "native" else "test-token"
    )
    assert os.environ.get("OPENAI_ACCOUNT_ID") == (
        None if route == "native" else "acct-test"
    )


@pytest.mark.live
@pytest.mark.parametrize("route", ["native", "subscription"])
@pytest.mark.asyncio
async def test_live_openai_response(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Exercise one SDK or subscription request with no tools or runtime retries."""
    adapter = _adapter(monkeypatch, route)
    pool = ConnectionPoolManager()
    monkeypatch.setattr(
        ConnectionPoolManager, "get_instance", classmethod(lambda _cls: pool)
    )
    messages = [{"role": "user", "content": "Reply with the single word OK."}]
    context = ExecutionContext(session_id=f"penguin-smoke-{uuid4().hex}")
    try:
        with execution_context_scope(context):
            prepared = await adapter.prepare_request(messages, max_output_tokens=256)
            assert prepared.route == (
                "openai.responses"
                if route == "native"
                else "openai.codex_oauth.responses"
            )
            assert "prompt_cache_key" in prepared.body
            assert "tools" not in prepared.body
            async with asyncio.timeout(90):
                text = await adapter.get_response(messages, max_output_tokens=256)
        lifecycle = adapter.get_last_request_lifecycle()
        assert lifecycle and lifecycle.status == ProviderRequestStatus.COMPLETED
        assert lifecycle.transport == ("sdk" if route == "native" else "sse")
        assert adapter.get_last_finish_reason() == FinishReason.STOP
        assert adapter.get_last_error() is None
        assert text.strip()
    finally:
        if adapter._client is not None:
            await adapter.client.close()
        await pool.close_all()
