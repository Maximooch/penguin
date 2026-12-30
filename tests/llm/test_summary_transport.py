"""Check auxiliary requests through the real API client, limiter and SDK."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from penguin.config_context import ConversationSummaryPolicy
from penguin.llm import provider_limiter, summary_transport
from penguin.llm.adapters.anthropic import AnthropicAdapter
from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.api_client import APIClient
from penguin.llm.contracts import FinishReason, LLMCallResult, LLMCallStatus
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_limiter import ProviderScheduler
from penguin.llm.summary_transport import (
    SummaryUnavailable,
    request_summary,
    route_fingerprint,
)
from penguin.utils.diagnostics import diagnostics

from .provider_contract_fixtures import ANTHROPIC_USAGE, AnthropicResponse


@pytest.fixture
def scheduler(monkeypatch: pytest.MonkeyPatch) -> ProviderScheduler:
    scheduler = ProviderScheduler(limit=1)
    monkeypatch.setattr(provider_limiter, "get_provider_scheduler", lambda: scheduler)
    monkeypatch.setattr(OpenRouterGateway, "count_tokens", lambda *_: 12)
    return scheduler


@pytest.fixture
def policy() -> ConversationSummaryPolicy:
    return ConversationSummaryPolicy(
        enabled=True, model="example/small", max_output_tokens=320
    )


def _client() -> APIClient:
    model = ModelConfig(
        model="example/main",
        provider="openrouter",
        client_preference="openrouter",
        native_tools=True,
        streaming_enabled=True,
        max_output_tokens=4096,
        api_key="synthetic-credential",
    )
    active = APIClient(model, base_url="https://unit.invalid/api/v1")
    active.set_system_prompt("unrelated persona")
    return active


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_isolated_call_uses_the_same_endpoint_and_one_provider_slot(
    monkeypatch: pytest.MonkeyPatch,
    scheduler: ProviderScheduler,
    policy: ConversationSummaryPolicy,
    failed: bool,
) -> None:
    active = _client()
    original = deepcopy(active.model_config)
    sent: list[httpx.Request] = []
    slots: list[int] = []
    clients: list[Any] = []
    original_create = summary_transport._new_client

    def capture(*args: Any) -> Any:
        client = original_create(*args)
        clients.append(client)
        return client

    async def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        slots.append(scheduler.stats()["active"])
        if len(sent) > 1:
            pytest.fail("A summary must never be resubmitted automatically")
        if failed:
            return httpx.Response(
                503, json={"error": {"message": "temporarily unavailable"}}
            )
        return httpx.Response(
            200,
            json={
                "id": "unit-summary",
                "object": "chat.completion",
                "model": "example/small",
                "created": 1234,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "short record"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 43,
                    "completion_tokens": 7,
                    "total_tokens": 50,
                    "cost": 0.001,
                },
            },
        )

    def isolated(model_config: ModelConfig, **kwargs: Any) -> OpenRouterGateway:
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return OpenRouterGateway(model_config, http_client=http, **kwargs)

    async def forbid(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A summary escaped its scripted transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    monkeypatch.setattr("penguin.llm.adapters.openrouter.OpenRouterGateway", isolated)
    monkeypatch.setattr(summary_transport, "_new_client", capture)
    usage: dict[str, int | float] = {}
    try:
        call = request_summary(active, policy, "summary policy", "middle turns", usage)
        if failed:
            with pytest.raises(SummaryUnavailable) as error:
                await call
            assert error.value.submitted
        else:
            assert await call == "short record"
            assert usage["input_tokens"] == 43
            assert usage["output_tokens"] == 7
        assert slots == [1]
        assert scheduler.stats()["available"] == 1
        assert active.model_config == original
        assert active.system_prompt == "unrelated persona"
        assert active.get_last_response_result() is None
        assert not active.client_handler.client.is_closed()
        assert clients[0].client_handler.client.is_closed()
        assert clients[0].model_config.native_tools is False
        assert len(sent) == 1
        assert str(sent[0].url) == "https://unit.invalid/api/v1/chat/completions"
        assert sent[0].headers["authorization"] == "Bearer synthetic-credential"
        body = json.loads(sent[0].content)
        assert body["model"] == "example/small"
        assert body["max_tokens"] == 320
        assert not body.get("stream")
        assert "tools" not in body
        assert body["messages"] == [
            {"role": "system", "content": "summary policy"},
            {"role": "user", "content": "middle turns"},
        ]
    finally:
        await active.client_handler.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["link", "proxy", "headers", "identity", "over_limit", "custom"]
)
async def test_refuse_routing_changes_or_billing_context(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
    scheduler: ProviderScheduler,
    policy: ConversationSummaryPolicy,
) -> None:
    async def forbid(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("An unsupported route submitted a request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    active = _client()
    subject: Any = active
    original = route_fingerprint(active)
    if kind == "link":
        active._link_context = object()
    elif kind == "proxy":
        active._base_url = "https://link.invalid/inference"
    elif kind == "headers":
        active._extra_headers["X-Link-Invocation-ID"] = "bill-once"
    elif kind == "identity":
        active.client_handler.client.api_key = "other"
        assert route_fingerprint(active) != original
    elif kind == "over_limit":
        monkeypatch.setattr(OpenRouterGateway, "count_tokens", lambda *_: 1_000_000)
    else:
        subject = SimpleNamespace(model_config=active.model_config)
    try:
        with pytest.raises(SummaryUnavailable) as exc:
            await request_summary(subject, policy, "policy", "data", {})
        assert not exc.value.submitted
        assert scheduler.stats()["active"] == 0
        assert not active.client_handler.client.is_closed()
    finally:
        await active.client_handler.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["background", "websocket", "persistent", "limit", "oauth"]
)
async def test_native_route_restrictions_precede_sdk_construction(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    policy: ConversationSummaryPolicy,
) -> None:
    class RestrictedRoute:
        def _peek_oauth_record_for_prepare(self) -> dict[str, str] | None:
            return {"type": "oauth"} if mode == "oauth" else None

        @property
        def client(self) -> Any:
            pytest.fail("A restricted route initialized its SDK")

    monkeypatch.delenv("PENGUIN_OPENAI_TASK_LIMIT_USD", raising=False)
    monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
    if mode in {"background", "websocket"}:
        monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", mode)
    elif mode == "limit":
        monkeypatch.setenv("PENGUIN_OPENAI_TASK_LIMIT_USD", "0.10")
    active = object.__new__(APIClient)
    active.client_handler = RestrictedRoute()
    active.model_config = ModelConfig(
        model="example",
        provider="openai",
        client_preference="native",
    )
    if mode == "persistent":
        active.model_config.reasoning_effort = "persistent"
    assert route_fingerprint(active)
    with pytest.raises(SummaryUnavailable) as exc:
        await request_summary(active, policy, "policy", "data", {})
    assert not exc.value.submitted


@pytest.mark.asyncio
async def test_anthropic_sends_only_one_request(
    monkeypatch: pytest.MonkeyPatch,
    scheduler: ProviderScheduler,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unit-credential")
    monkeypatch.setattr(diagnostics, "_tokenizer", SimpleNamespace(encode=list))
    requests: list[dict[str, Any]] = []

    async def capture(_handler: AnthropicAdapter, params: dict[str, Any]) -> Any:
        assert scheduler.stats()["active"] == 1
        requests.append(params)
        return AnthropicResponse(text="short record", usage=ANTHROPIC_USAGE)

    monkeypatch.setattr(AnthropicAdapter, "_create_messages", capture)
    active = APIClient(
        ModelConfig(
            model="claude-sonnet-4-6",
            provider="anthropic",
            client_preference="native",
            max_output_tokens=150,
        )
    )
    try:
        usage: dict[str, int | float] = {}
        assert (
            await request_summary(
                active,
                ConversationSummaryPolicy(enabled=True),
                "summary policy",
                "turns",
                usage,
            )
            == "short record"
        )
        assert len(requests) == 1
        body = requests[0]
        assert body["max_tokens"] == 150
        assert body["system"] == "summary policy"
        assert body["stream"] is False
        assert "tools" not in body
        assert usage["input_tokens"] == 11
        assert usage["output_tokens"] == 5
        assert scheduler.stats()["active"] == 0
    finally:
        active.client_handler.sync_client.close()
        await active.client_handler.async_client.close()


def _isolated(
    monkeypatch: pytest.MonkeyPatch, result: LLMCallResult
) -> SimpleNamespace:
    client = SimpleNamespace(
        model_config=ModelConfig(
            model="example/small", provider="openrouter", max_output_tokens=320
        ),
        set_system_prompt=lambda _: None,
        count_tokens=lambda _: 17,
        get_response_result=AsyncMock(return_value=result),
    )
    monkeypatch.setattr(summary_transport, "_new_client", lambda *_: client)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"finish_reason": FinishReason.LENGTH},
        {"pending_tool_call": True},
        {"tool_call_started": True},
        {"tool_calls": [{"name": "run"}]},
        {"status": LLMCallStatus.CANCELLED},
        {"text": "  "},
    ],
)
async def test_rejected_output_still_counts_sanitized_usage_exactly_once(
    fields: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    scheduler: ProviderScheduler,
    policy: ConversationSummaryPolicy,
) -> None:
    result = LLMCallResult(
        **{"text": "short record", **fields},
        usage={
            "input_tokens": 19,
            "output_tokens": 5,
            "reasoning_tokens": -1,
            "cost": 0.01,
            "secret": "do not publish",
            "cache_read_tokens": True,
        },
    )
    client = _isolated(monkeypatch, result)
    usage: dict[str, int | float] = {}
    with pytest.raises(SummaryUnavailable) as exc:
        await request_summary(client, policy, "policy", "data", usage)
    assert exc.value.submitted
    assert usage == {"input_tokens": 19, "output_tokens": 5, "cost": 0.01}
    client.get_response_result.assert_awaited_once()
    assert scheduler.stats()["available"] == 1


@pytest.mark.asyncio
async def test_cancelling_a_queued_summary_releases_without_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    scheduler: ProviderScheduler,
    policy: ConversationSummaryPolicy,
) -> None:
    client = _isolated(monkeypatch, LLMCallResult(text="undesired response"))
    usage: dict[str, int | float] = {}
    async with scheduler.slot(client):
        task = asyncio.create_task(
            request_summary(client, policy, "policy", "data", usage)
        )
        await asyncio.sleep(0)
        assert scheduler.stats()["queued"] == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert scheduler.stats()["queued"] == 0
    client.get_response_result.assert_not_awaited()
    assert usage == {}
    assert scheduler.stats()["available"] == 1
