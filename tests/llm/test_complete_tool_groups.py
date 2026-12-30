"""Exercise complete tool groups through actual Chat Completions serialization."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from penguin.llm.adapters.modal import ModalAdapter
from penguin.llm.adapters.openai_chat_completions import OpenAIChatCompletionsAdapter
from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.adapters.runinfra import RunInfraAdapter
from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMProviderError,
    ProviderRequestStatus,
)
from penguin.llm.model_config import ModelConfig

from .openrouter_wire.sse import USAGE, chunk, events
from .provider_contract_fixtures import ANTHROPIC_USAGE, build_anthropic_handler

_CHAT = ("openrouter", "direct", "modal", "runinfra")
_MESSAGES = [{"role": "user", "content": "read both"}]


def _adapter(
    route: str, transport: httpx.MockTransport
) -> OpenAIChatCompletionsAdapter:
    if route == "modal":
        return ModalAdapter(
            ModelConfig(
                model="moonshotai/Kimi-K3",
                provider=route,
                client_preference="native",
                api_base="https://demo.modal.direct",
            ),
            proxy_token_id="wk-demo",
            proxy_token_secret="ws-private",
            http_transport=transport,
        )
    if route == "runinfra":
        return RunInfraAdapter(
            ModelConfig(
                model="deepseek-v4-flash",
                provider=route,
                api_key="runinfra-key",
                client_preference="native",
            ),
            http_transport=transport,
        )
    return OpenRouterGateway(
        ModelConfig(
            model="synthetic/model",
            provider="openrouter",
            api_base="https://openrouter.invalid/api/v1",
            api_key="router-key",
            reasoning_enabled=route == "direct",
            reasoning_effort="medium" if route == "direct" else None,
        ),
        http_client=httpx.AsyncClient(transport=transport),
    )


def _completion(route: str, fault: str | None) -> dict[str, Any]:
    calls = [
        {"id": "call-b", "name": "read_file", "input": {"path": "first"}},
        {"id": "call-a", "name": "read_file", "input": {"path": "second"}},
    ]
    if fault == "duplicate":
        calls[1]["id"] = calls[0]["id"]
    elif fault == "missing":
        calls[1].pop("id")
    elif fault == "unnamed":
        calls[1]["name"] = ""
    elif fault == "arguments":
        calls[1]["input"] = []
    truncated = fault == "truncated"
    if route == "anthropic":
        return {
            "id": "msg-a",
            "stop_reason": "max_tokens" if truncated else "tool_use",
            "usage": ANTHROPIC_USAGE,
            "content": [
                {"type": "text", "text": "reading"},
                *({"type": "tool_use", **call} for call in calls),
            ],
        }
    tools = [
        {
            "type": "function",
            "id": call.get("id"),
            "function": {
                "name": call.get("name"),
                "arguments": json.dumps(call["input"]),
            },
        }
        for call in calls
    ]
    return {
        "id": "msg-a",
        "object": "chat.completion",
        "model": "synthetic",
        "usage": USAGE,
        "choices": [
            {
                "index": 0,
                "finish_reason": "length" if truncated else "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "reading",
                    "tool_calls": tools,
                },
            }
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("route", (*_CHAT, "anthropic"))
@pytest.mark.parametrize(
    "fault", [None, "duplicate", "missing", "unnamed", "arguments", "truncated"]
)
async def test_nonstream_group_is_validated_before_eager_dispatch(
    route: str, fault: str | None
) -> None:
    payload = _completion(route, fault)
    observed = []
    if route == "anthropic":
        adapter = build_anthropic_handler(
            stream_chunks=[], final_text="", usage=ANTHROPIC_USAGE
        )
        adapter.async_client.messages.create_response = payload
    else:
        adapter = _adapter(
            route, httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        )
    try:
        adapter._tool_calls.set_on_call_ready(observed.append)
        if fault:
            with pytest.raises(LLMProviderError) as raised:
                await adapter.get_response(_MESSAGES, stream=False)
            assert raised.value.error.provider_data["tool_call_started"]
            assert observed == []
            assert adapter.get_and_clear_pending_tool_calls() == []
            assert (
                adapter.get_last_request_lifecycle().status
                is ProviderRequestStatus.FAILED
            )
            if fault == "truncated":
                assert raised.value.finish_reason is FinishReason.LENGTH
        else:
            assert await adapter.get_response(_MESSAGES, stream=False) == "reading"
            assert adapter.get_last_finish_reason() is FinishReason.TOOL_CALLS
            assert adapter.get_last_usage()["input_tokens"] > 0
            pending = adapter.get_and_clear_pending_tool_calls()
            assert [call["call_id"] for call in pending] == ["call-b", "call-a"]
            assert [json.loads(call["arguments"]) for call in pending] == [
                {"path": "first"},
                {"path": "second"},
            ]
            assert pending == observed
            assert adapter.get_and_clear_pending_tool_calls() == []
    finally:
        if route != "anthropic":
            await adapter.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _CHAT)
@pytest.mark.parametrize(
    "arguments",
    [
        '{"path":"first","path":"second"}',
        r'{"nested":[{"key":1,"\u006bey":2}]}',
        '{"number":NaN}',
        '{"number":Infinity}',
        '{"number":-Infinity}',
        '{"number":1e999}',
        '{"number":-1e999}',
        '{"path":"unfinished"',
        '{"nested":' + "[" * 3000 + "]" * 3000 + "}",
    ],
    ids=[
        "duplicate",
        "escaped-duplicate",
        "nan",
        "infinity",
        "negative-infinity",
        "overflow",
        "negative-overflow",
        "malformed",
        "depth",
    ],
)
async def test_invalid_second_argument_object_never_starts_first_tool(
    route: str, arguments: str
) -> None:
    payload = _completion(route, None)
    group = payload["choices"][0]["message"]["tool_calls"]
    group[1]["function"]["arguments"] = arguments
    adapter = _adapter(
        route, httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    observed = []
    adapter._tool_calls.set_on_call_ready(observed.append)
    try:
        with pytest.raises(LLMProviderError) as raised:
            await adapter.get_response(_MESSAGES, stream=False)
        assert raised.value.error.provider_data["tool_call_started"]
        assert arguments not in str(raised.value)
        assert observed == []
        assert adapter.get_and_clear_pending_tool_calls() == []
    finally:
        await adapter.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _CHAT)
@pytest.mark.parametrize("fault", [None, "eof", "rate_limit"])
async def test_chat_wire_matrix(
    route: str, fault: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_SITE_TITLE", "router-only")
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if fault == "rate_limit":
            return httpx.Response(
                429,
                headers={"Retry-After": "4"},
                json={"error": {"code": "rate_limit", "message": "ws-private"}},
            )
        steps = [chunk(content="ready")]
        if fault != "eof":
            steps.extend([chunk(finish="stop"), {"choices": [], "usage": USAGE}])
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=events(*steps, done=fault != "eof"),
        )

    adapter = _adapter(route, httpx.MockTransport(handle))
    deltas = []
    try:
        assert isinstance(adapter, OpenAIChatCompletionsAdapter)
        assert isinstance(adapter, OpenRouterGateway) is (
            route in {"direct", "openrouter"}
        )
        prepared = await adapter.prepare_request(_MESSAGES, stream=True)
        assert prepared.provider == adapter.provider
        assert prepared.route == f"{adapter.provider}.chat_completions"
        assert prepared.url == f"{adapter.base_url}/chat/completions"
        invoke = adapter.get_response(
            _MESSAGES, stream=True, stream_callback=deltas.append
        )
        if fault:
            with pytest.raises(LLMProviderError) as raised:
                await invoke
            error = raised.value.error
            assert error.provider == adapter.provider
            if fault == "eof":
                assert error.category is ErrorCategory.NETWORK
                assert deltas == ["ready"]
            else:
                assert error.category is ErrorCategory.RATE_LIMIT
                assert error.retry_after_seconds == 4
                assert deltas == []
                if route in {"modal", "runinfra"}:
                    assert "ws-private" not in str(error.to_dict())
        else:
            assert await invoke == "ready"
            assert deltas == ["ready"]
            assert adapter.get_last_finish_reason() is FinishReason.STOP
            assert adapter.get_last_usage()["input_tokens"] == USAGE["prompt_tokens"]
        assert len(requests) == 1
        headers = requests[0].headers
        body = json.loads(requests[0].content)
        assert body["stream_options"] == {"include_usage": True}
        assert ("reasoning" in body) is (route == "direct")
        if route == "modal":
            assert headers["modal-key"] == "wk-demo"
            assert "authorization" not in headers
        elif route == "runinfra":
            assert headers["authorization"] == "Bearer runinfra-key"
            assert "modal-key" not in headers
        else:
            assert headers["authorization"] == "Bearer router-key"
            assert headers["x-title"] == "router-only"
        if route in {"modal", "runinfra"}:
            assert not {"x-title", "http-referer"}.intersection(headers)
            assert (
                "openrouter"
                not in str(adapter.get_last_request_lifecycle().to_dict()).lower()
            )
    finally:
        await adapter.client.close()
