"""Link may authorize one pre-dispatch handoff. Never contact either service."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import Any

import httpx
import pytest

from penguin.llm.contracts import (
    LLMProviderError,
    ProviderRequestStatus,
    stable_payload_hash,
)
from penguin.llm.model_config import ModelConfig
from penguin.llm.providers.link import (
    LinkInferenceContext,
    LinkProvider,
    LinkProviderConfig,
)
from penguin.llm.providers.link.fallback import (
    FallbackGrant,
    FallbackIntent,
    FallbackReceipt,
    OpenRouterFallback,
)

from .openrouter_wire.sse import answer

_KEY = "sk-or-v1-" + "a" * 64
_SERVICE = "synthetic-link-service"
_PRIMARY = "https://broker.invalid/api/v1"
_MODEL = "synthetic/model"
_CONTEXT = LinkInferenceContext(
    workspace_id="workspace-synthetic",
    user_id="owner-synthetic",
    run_id="run-synthetic",
    session_id="session-synthetic",
    agent_id="agent-synthetic",
    requested_model_id=_MODEL,
)
_MESSAGES = [
    {
        "role": "user",
        "content": "private question",
        "metadata": {"secret": "local-only"},
    }
]


class Authority:
    def __init__(self, fault: str = "") -> None:
        self.fault = fault
        self.intents: list[FallbackIntent] = []
        self.receipts: list[FallbackReceipt | None] = []
        self.confirmed = False

    async def reserve(self, intent: FallbackIntent) -> FallbackGrant | None:
        if intent in self.intents:
            return None
        self.intents.append(intent)
        if self.fault == "deny":
            return None
        if self.fault == "reserve_error":
            raise RuntimeError(_SERVICE)
        if self.fault == "wrong_invocation":
            intent = replace(intent, invocation_id="different")
        if self.fault == "wrong_context":
            intent = replace(
                intent, context=replace(intent.context, workspace_id="other")
            )
        if self.fault == "wrong_payload":
            intent = replace(intent, outbound_hash="different")
        return FallbackGrant(
            intent=intent,
            api_key=_SERVICE if self.fault == "wrong_key" else _KEY,
            expires_at=0 if self.fault == "expired" else time.time() + 30,
        )

    async def settle(
        self, intent: FallbackIntent, receipt: FallbackReceipt | None
    ) -> bool:
        assert intent == self.intents[-1]
        self.receipts.append(receipt)
        if self.fault == "settle_error":
            raise RuntimeError(_KEY)
        self.confirmed = self.fault != "unconfirmed" and receipt is not None
        return self.confirmed


def _provider(
    broker: httpx.AsyncClient,
    authority: Authority | None,
    direct: Any,
) -> LinkProvider:
    return LinkProvider(
        model_config=ModelConfig(
            model=_MODEL,
            provider="link",
            client_preference="link",
            max_output_tokens=64,
        ),
        context=_CONTEXT,
        config=LinkProviderConfig(
            base_url=_PRIMARY,
            service_token=_SERVICE,
            protocol="chat_completions",
            openrouter_fallback=OpenRouterFallback(
                authority, httpx.MockTransport(direct)
            )
            if authority
            else None,
        ),
        http_client=broker,
    )


def _offline(_request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection failed")


def _tool_reply() -> httpx.Response:
    payload = answer("ready").json()
    choice = payload["choices"][0]
    choice["finish_reason"] = "tool_calls"
    choice["message"]["tool_calls"] = [
        {
            "id": "original",
            "type": "function",
            "function": {"name": "read_file", "arguments": "{}"},
        }
    ]
    return httpx.Response(200, json=payload)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_explicit_handoff_preserves_identity_and_waits_for_settlement(
    stream: bool, failure: type[httpx.HTTPError], monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = Authority()
    primary = []
    direct = []
    emitted = []
    ready = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "unrelated-operator-key")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://unrelated.invalid")
    monkeypatch.setenv("HTTPS_PROXY", "https://unrelated.invalid")

    def connect(request: httpx.Request) -> httpx.Response:
        primary.append(request)
        raise failure("not connected")

    def handoff(request: httpx.Request) -> httpx.Response:
        assert len(authority.intents) == 1
        direct.append(request)
        return _tool_reply()

    def callback(text: str, kind: str) -> None:
        assert authority.confirmed
        emitted.append((text, kind))

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect)) as broker:
        adapter = _provider(broker, authority, handoff)
        adapter._tool_calls.set_on_call_ready(
            lambda call: ready.append((authority.confirmed, call))
        )
        result = await adapter.get_response(
            _MESSAGES,
            invocation_id="invocation-one",
            stream=stream,
            stream_callback=callback,
            max_output_tokens=27,
        )
        assert result == "ready"
        assert emitted == ([("ready", "assistant")] if stream else [])
        assert len(primary) == len(direct) == len(ready) == 1
        assert ready[0][0] is True
        assert ready[0][1]["call_id"] == "original"
        assert len(adapter.get_and_clear_pending_tool_calls()) == 1
        assert adapter.get_last_usage()["input_tokens"] == 17
        lifecycle = adapter.get_last_request_lifecycle()
        assert lifecycle.provider == "link"
        assert lifecycle.request_id == "invocation-one"
        assert lifecycle.status is ProviderRequestStatus.COMPLETED
        assert lifecycle.provider_data["settlement_mode"] == "debit_link_credits"

    (intent,) = authority.intents
    assert intent.context == _CONTEXT
    assert intent.invocation_id == primary[0].headers["X-Link-Request-Id"]
    assert intent.original_hash == stable_payload_hash(json.loads(primary[0].content))
    assert intent.max_output_tokens == 27
    assert "private question" not in repr(intent)
    assert authority.receipts == [FallbackReceipt("gen-synthetic-001", 17, 5)]
    (request,) = direct
    assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {_KEY}"
    assert not any(name.startswith("x-link-") for name in request.headers)
    assert not any(
        secret in request.content.decode() + str(request.headers.raw)
        for secret in (
            _SERVICE,
            "unrelated-operator-key",
            "workspace-synthetic",
            "owner-synthetic",
            "local-only",
        )
    )
    body = json.loads(request.content)
    assert intent.outbound_hash == stable_payload_hash(body)
    assert body["model"] == _MODEL
    assert body["stream"] is False
    assert body["max_tokens"] == 27
    assert "stream_options" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "fault",
    [
        "disabled",
        "read_timeout",
        "write_timeout",
        "pool_timeout",
        "after_headers",
        "partial_output",
        "rate_limit",
        "redirect",
        "unavailable",
        "auth",
    ],
)
async def test_no_authority_call_without_a_proven_connection_failure(
    stream: bool, fault: str
) -> None:
    authority = Authority()
    accepted = []

    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            if fault == "partial_output":
                yield b'data: {"choices":[{"delta":{"content":"prefix"}}]}\n\n'
            raise httpx.ConnectError("body interrupted")

    def primary(request: httpx.Request) -> httpx.Response:
        accepted.append(request)
        if fault == "disabled":
            return _offline(request)
        if fault == "read_timeout":
            raise httpx.ReadTimeout("accepted but response lost")
        if fault == "write_timeout":
            raise httpx.WriteTimeout("body partially sent")
        if fault == "pool_timeout":
            raise httpx.PoolTimeout("pool capacity")
        if fault in {"after_headers", "partial_output"}:
            return httpx.Response(200, stream=BrokenBody())
        status = {"redirect": 307, "auth": 401, "rate_limit": 429, "unavailable": 503}[
            fault
        ]
        return httpx.Response(
            status,
            json={"error": {"message": "rejected"}},
            headers={
                "Location": "https://elsewhere.invalid",
                "x-link-dispatch-state": "not_started",
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(primary), follow_redirects=True
    ) as broker:
        provider = _provider(
            broker,
            None if fault == "disabled" else authority,
            lambda _: pytest.fail("unexpected handoff"),
        )
        with pytest.raises(LLMProviderError) as raised:
            await provider.get_response(_MESSAGES, stream=stream)
        if fault in {
            "read_timeout",
            "write_timeout",
            "after_headers",
            "partial_output",
        }:
            assert not raised.value.retryable
        assert len(accepted) == 1
        assert authority.intents == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "deny",
        "wrong_invocation",
        "wrong_context",
        "wrong_payload",
        "expired",
        "wrong_key",
        "reserve_error",
        "settle_error",
        "unconfirmed",
        "read_timeout",
        "missing_usage",
        "redirect",
        "credential_echo",
        "invalid_tool",
    ],
)
async def test_uncertain_or_unapproved_handoff_cannot_release_or_retry(
    fault: str,
) -> None:
    authority = Authority(fault)
    sent = []
    output = []

    def handoff(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if fault == "read_timeout":
            raise httpx.ReadTimeout("already accepted")
        if fault == "redirect":
            return httpx.Response(
                307, headers={"location": "https://elsewhere.invalid"}
            )
        payload = _tool_reply().json()
        if fault == "missing_usage":
            del payload["usage"]
        if fault == "credential_echo":
            payload["id"] = _KEY
        if fault == "invalid_tool":
            payload["choices"][0]["message"]["tool_calls"][0]["function"][
                "arguments"
            ] = "{"
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_offline)) as broker:
        provider = _provider(broker, authority, handoff)
        provider._tool_calls.set_on_call_ready(output.append)
        with pytest.raises(LLMProviderError) as raised:
            await provider.get_response(
                _MESSAGES,
                stream=True,
                stream_callback=lambda *args: output.append(args),
            )
        assert raised.value.retryable is False
        assert raised.value.error.provider_data["dispatch_outcome"] == "uncertain"
        assert not provider.has_pending_tool_call()
        assert output == []
        metadata = str(provider.get_last_request_lifecycle().to_dict())
        assert all(
            token not in metadata for token in (_KEY, _SERVICE, "private question")
        )
        reserved = fault in {
            "settle_error",
            "unconfirmed",
            "read_timeout",
            "missing_usage",
            "redirect",
            "credential_echo",
            "invalid_tool",
        }
        assert len(sent) == len(authority.receipts) == int(reserved)
        if fault in {"read_timeout", "missing_usage", "redirect", "credential_echo"}:
            assert authority.receipts == [None]


@pytest.mark.asyncio
async def test_stop_after_handoff_preserves_cancellation_and_reports_uncertainty() -> (
    None
):
    authority = Authority("settle_error")
    submitted = asyncio.Event()

    async def handoff(_request: httpx.Request) -> httpx.Response:
        submitted.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_offline)) as broker:
        provider = _provider(broker, authority, handoff)

        async def invoke() -> None:
            try:
                await provider.get_response(_MESSAGES)
            finally:
                assert (
                    provider.get_last_request_lifecycle().status
                    is ProviderRequestStatus.CANCELLED
                )

        task = asyncio.create_task(invoke())
        await asyncio.wait_for(submitted.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert authority.receipts == [None]


@pytest.mark.asyncio
async def test_same_invocation_never_obtains_a_second_authorization() -> None:
    authority = Authority()
    direct = []

    def handoff(request: httpx.Request) -> httpx.Response:
        direct.append(request)
        return answer()

    async with httpx.AsyncClient(transport=httpx.MockTransport(_offline)) as broker:
        provider = _provider(broker, authority, handoff)
        assert (
            await provider.get_response(_MESSAGES, invocation_id="fixed") == "Recovered"
        )
        with pytest.raises(LLMProviderError) as blocked:
            await provider.get_response(_MESSAGES, invocation_id="fixed")
        assert not blocked.value.retryable
        assert len(direct) == 1
        assert len(authority.receipts) == 1


@pytest.mark.asyncio
async def test_changed_source_cannot_request_fallback_for_a_different_payload() -> None:
    messages = [{"role": "user", "content": "original"}]
    authority = Authority()

    def mutate(_request: httpx.Request) -> httpx.Response:
        messages[0]["content"] = "different"
        raise httpx.ConnectError("pre-dispatch failure")

    async with httpx.AsyncClient(transport=httpx.MockTransport(mutate)) as broker:
        provider = _provider(
            broker, authority, lambda _: pytest.fail("changed request reached provider")
        )
        with pytest.raises(LLMProviderError):
            await provider.get_response(messages)
        assert not authority.intents


@pytest.mark.asyncio
async def test_settled_delivery_failure_does_not_repeat_authorized_call() -> None:
    authority = Authority()

    def disconnect(*_args: Any) -> None:
        raise httpx.ConnectError("consumer disconnected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_offline)) as broker:
        provider = _provider(broker, authority, lambda _: _tool_reply())
        with pytest.raises(LLMProviderError) as raised:
            await provider.get_response(
                _MESSAGES, stream=True, stream_callback=disconnect
            )
        assert len(authority.receipts) == 1
        assert raised.value.error.provider_data["dispatch_state"] == "accepted"
        assert not raised.value.retryable
        assert not provider.has_pending_tool_call()


@pytest.mark.asyncio
async def test_request_or_environment_cannot_supply_fallback_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LINK_INFERENCE_PROTOCOL", "chat_completions")
    monkeypatch.setenv("LINK_INFERENCE_SERVICE_TOKEN", _SERVICE)
    monkeypatch.delenv("LINK_INFERENCE_RUNTIME_TOKEN", raising=False)
    monkeypatch.setenv("LINK_OPENROUTER_FALLBACK", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", _KEY)
    assert LinkProviderConfig.from_env().openrouter_fallback is None
    async with httpx.AsyncClient(transport=httpx.MockTransport(_offline)) as broker:
        provider = _provider(broker, None, lambda _: pytest.fail("unexpected fallback"))
        with pytest.raises(ValueError, match="Unsupported"):
            await provider.get_response(_MESSAGES, openrouter_fallback=True)


@pytest.mark.parametrize("runtime", [False, True])
def test_runtime_tokens_and_responses_do_not_inherit_chat_authority(
    runtime: bool,
) -> None:
    with pytest.raises(ValueError, match="Link service chat"):
        LinkProviderConfig(
            base_url=_PRIMARY,
            protocol="chat_completions" if runtime else "responses",
            runtime_token=("lk-run-" + "a" * 43) if runtime else None,
            service_token="" if runtime else _SERVICE,
            openrouter_fallback=OpenRouterFallback(Authority()),
        )
