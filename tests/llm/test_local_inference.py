"""Local transport contracts through the real runtime, callback, and abort paths."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest

from penguin.core_runtime import startup, stream_events
from penguin.core_runtime.model_runtime import build_model_config_for_model
from penguin.core_runtime.process_lifecycle import SessionRun
from penguin.llm.adapters.ollama import LocalChatAdapter, OllamaAdapter
from penguin.llm.api_client import APIClient
from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMCallStatus,
    ProviderRequestStatus,
)
from penguin.llm.local_endpoint import (
    LocalEndpointError,
    save_endpoint,
    select_local_model,
)
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_transform import native_tool_format
from penguin.web.services.provider_credentials import set_provider_credential

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.fixture(autouse=True)
def _no_ambient_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OLLAMA_HOST", "PENGUIN_LOCAL_ENDPOINT", "PENGUIN_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-openai")
    monkeypatch.setenv("OPENAI_OAUTH_ACCESS_TOKEN", "unrelated-oauth")
    monkeypatch.setenv("OLLAMA_API_KEY", "unrelated-cloud")
    monkeypatch.setenv("LOCAL_API_KEY", "unrelated-local")
    monkeypatch.setenv("PENGUIN_API_BASE", "https://should-not-contact.invalid")
    monkeypatch.setenv("PENGUIN_CLIENT_PREFERENCE", "openrouter")


def _client(provider: str, handler: Callable[..., Any]) -> APIClient:
    config = ModelConfig(
        model="acme/llama:Q4", provider=provider, enable_token_counting=False
    )
    client = APIClient(
        model_config=config, extra_headers={"Authorization": "Bearer unrelated"}
    )
    assert isinstance(
        client.client_handler,
        LocalChatAdapter if provider == "local" else OllamaAdapter,
    )
    client.client_handler.client.transport = httpx.MockTransport(handler)
    return client


@pytest.mark.parametrize("provider", ["ollama", "local"])
def test_core_startup_does_not_reuse_cloud_defaults_or_strip_nested_tags(
    provider: str,
) -> None:
    cloud = ModelConfig(
        model="remote",
        provider="openrouter",
        api_base="https://gateway.invalid",
        max_output_tokens=1234,
    )

    def build(
        source: ModelConfig, model: str | None, override: str | None = None
    ) -> ModelConfig:
        return startup.build_initial_model_config(
            SimpleNamespace(model_config=source),
            model=model,
            provider=override,
            default_model="remote",
            default_provider="openrouter",
            model_config_factory=ModelConfig,
        )

    local = build(cloud, f"{provider}/{provider}/tag:Q4")
    assert local.provider == provider and local.model == f"{provider}/tag:Q4"
    assert local.client_preference == "native"
    assert local.api_base is None and local.max_output_tokens != 1234
    assert build(local, None).model == local.model
    target = save_endpoint(provider, "http://localhost:1234")
    select_local_model(target, "saved:Q4")
    assert build(cloud, None, provider).model == "saved:Q4"


@pytest.mark.parametrize("provider", ["ollama", "local"])
def test_explicit_local_model_takes_priority_over_ambient_cloud_defaults(
    provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    qualified = f"{provider}/team/name:Q4"
    monkeypatch.setenv("PENGUIN_MODEL", qualified)
    monkeypatch.setenv("PENGUIN_PROVIDER", "openrouter")
    for config in (
        ModelConfig.from_env(),
        ModelConfig.for_model(
            model_name=qualified,
            provider="openrouter",
            model_configs={qualified: {"provider": "openrouter"}},
        ),
    ):
        assert config.model == "team/name:Q4"
        assert config.provider == provider
        assert config.client_preference == "native"
        assert config.api_base is None
        assert config.api_key is None


@pytest.mark.parametrize("provider", ["ollama", "local", "ollama_cloud"])
@pytest.mark.asyncio
async def test_local_selectors_cannot_inherit_cloud_catalogs_credentials_or_flags(
    provider: str,
) -> None:
    selector = f"{provider}/acme/reasoning:Q4"
    specs = AsyncMock(side_effect=AssertionError("cloud catalog"))
    config, _ = await build_model_config_for_model(
        selector,
        current_model_config=ModelConfig(
            provider="openai", model="gpt-5", service_tier="priority"
        ),
        model_configs={
            selector: {
                "provider": "openrouter",
                "api_base": "https://not-saved.invalid",
                "native_tools": True,
                "vision_enabled": True,
                "reasoning_enabled": True,
            }
        },
        fetch_specs=specs,
    )
    specs.assert_not_called()
    assert config.model == "acme/reasoning:Q4"
    assert config.provider == provider
    assert config.client_preference == "native"
    assert config.api_base is None
    assert config.api_key is None
    assert config.service_tier is None
    assert native_tool_format(config) is None
    assert not config.vision_enabled and not config.reasoning_enabled


@pytest.mark.asyncio
async def test_saved_model_and_unqualified_config_keep_local_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = save_endpoint("ollama", "http://127.0.0.1:1234")
    select_local_model(target, "specific:Q4")
    monkeypatch.setenv("PENGUIN_PROVIDER", "ollama")
    assert ModelConfig.from_env().model == "specific:Q4"
    config, _ = await build_model_config_for_model(
        "specific:Q4",
        model_configs={"specific:Q4": {"provider": "ollama", "vision_enabled": True}},
        fetch_specs=AsyncMock(side_effect=AssertionError("cloud catalog")),
    )
    assert not config.vision_enabled
    assert config.client_preference == "native"
    with pytest.raises(LocalEndpointError, match="Cloud"):
        await build_model_config_for_model("ollama/other:cloud", model_configs={})


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("provider", ["local", "ollama"])
async def test_wire_messages_usage_and_completion(provider: str, stream: bool) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        seen.append(body)
        if provider == "ollama":
            assert str(request.url) == "http://localhost:11434/api/chat"
            assert body["options"] == {"num_predict": 16, "temperature": 0}
            done = {
                "done": True,
                "done_reason": "length",
                "message": {"content": "lo" if stream else "hello"},
                "prompt_eval_count": 4,
                "eval_count": 2,
            }
            if not stream:
                return httpx.Response(200, json=done)
            events = [{"done": False, "message": {"content": "hel"}}, done]
            return httpx.Response(200, text="\n".join(map(json.dumps, events)))
        assert str(request.url) == "http://localhost:1234/v1/chat/completions"
        assert body["max_tokens"] == 16 and body["temperature"] == 0
        usage = {"prompt_tokens": 4, "completion_tokens": 2}
        if not stream:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "hello"}, "finish_reason": "length"}
                    ],
                    "usage": usage,
                },
            )
        assert body["stream_options"] == {"include_usage": True}
        frames = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "hel"}}]},
            {"choices": [{"delta": {"content": "lo"}, "finish_reason": "length"}]},
            {"choices": [], "usage": usage},
        ]
        return httpx.Response(
            200,
            text="".join(f"data: {json.dumps(item)}\n\n" for item in frames)
            + "data: [DONE]\n\n",
        )

    client = _client(provider, handler)
    chunks = []

    async def consume(text: str, kind: str) -> None:
        chunks.append((text, kind))

    result = await client.get_response_result(
        [
            {
                "role": "user",
                "content": [{"type": "text", "text": "hello"}],
                "metadata": {"secret": "omit"},
            }
        ],
        stream=stream,
        stream_callback=consume,
        max_output_tokens=16,
        temperature=0,
        tools=[{"name": "must_not_send"}],
    )
    assert result.error is None
    assert result.status is LLMCallStatus.COMPLETED
    assert result.completed_event_seen
    assert result.lifecycle.status is ProviderRequestStatus.COMPLETED
    assert result.text == "hello"
    assert chunks == ([("hel", "assistant"), ("lo", "assistant")] if stream else [])
    assert result.finish_reason is FinishReason.LENGTH
    assert result.usage == {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}
    assert client.client_handler.get_last_usage() == result.usage
    assert client.client_handler.get_last_error() is None
    assert len(seen) == 1
    assert seen[0]["model"] == "acme/llama:Q4"
    assert seen[0]["messages"] == _MESSAGES
    assert "tools" not in seen[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "http",
        "timeout",
        "redirect",
        "malformed",
        "partial",
        "disconnect",
        "error_frame",
    ],
)
async def test_incomplete_or_error_response_never_becomes_a_completed_answer(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    requests = []

    class Disconnect(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"message":{"content":"start"},"done":false}\n'
            raise httpx.RemoteProtocolError("private-error")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url)
        if failure == "http":
            return httpx.Response(401, text="private-error")
        if failure == "timeout":
            raise httpx.ReadTimeout("private-error")
        if failure == "redirect":
            return httpx.Response(
                307, headers={"location": "https://not-allowed.invalid"}
            )
        if failure == "malformed":
            return httpx.Response(200, text="private-error")
        if failure == "error_frame":
            return httpx.Response(200, json={"error": "private-error"})
        if failure == "disconnect":
            return httpx.Response(200, stream=Disconnect())
        return httpx.Response(
            200, json={"message": {"content": "start"}, "done": False}
        )

    client = _client("ollama", handler)
    sink = AsyncMock()
    result = await client.get_response_result(
        _MESSAGES, stream=True, stream_callback=sink
    )
    assert result.status is LLMCallStatus.FATAL_ERROR
    assert result.text == ""
    assert result.error is not None and not result.error.retryable
    assert result.error == client.client_handler.get_last_error()
    assert "private-error" not in str(result.error) + caplog.text
    assert not result.completed_event_seen
    if failure in {"partial", "disconnect"}:
        assert result.streamed_assistant_chunks
        assert result.error.category is ErrorCategory.NETWORK
        assert result.lifecycle.status is ProviderRequestStatus.DISCONNECTED
    if failure == "http":
        assert result.error.category is ErrorCategory.AUTH
        assert result.error.status_code == 401
    assert len(requests) == 1
    assert requests[0].host == "localhost"


@pytest.mark.asyncio
async def test_endpoint_switch_does_not_reuse_secrets_or_prompts() -> None:
    url = "https://models.example.org/base"
    save_endpoint("ollama", url, trust_remote=True)
    observed = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{url}/api/chat"
        observed.append(request.headers["Authorization"])
        return httpx.Response(
            200,
            json={"message": {"content": "ok"}, "done": True, "done_reason": "stop"},
        )

    client = _client("ollama", handler)
    for token in ("token-one", "token-two"):
        set_provider_credential(
            "ollama", {"type": "api", "key": token, "endpoint": url}
        )
        assert (await client.get_response_result(_MESSAGES, stream=False)).text == "ok"
    save_endpoint("ollama", "http://localhost:11434")
    denied = await client.get_response_result(_MESSAGES, stream=False)
    assert denied.error and "changed" in denied.error.message
    assert observed == ["Bearer token-one", "Bearer token-two"]


@pytest.mark.asyncio
async def test_explicit_cloud_only_path_and_credentialless_remote_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://ollama.com/api/chat"
        assert request.headers["Authorization"] == "Bearer cloud-only"
        return httpx.Response(
            200,
            json={
                "message": {"content": "authorized"},
                "done": True,
                "done_reason": "stop",
            },
        )

    monkeypatch.setenv("OLLAMA_HOST", "http://10.0.0.2:11434")
    local = _client("ollama", handler)
    assert (await local.get_response_result(_MESSAGES, stream=False)).error
    cloud = _client("ollama_cloud", handler)
    assert (await cloud.get_response_result(_MESSAGES, stream=False)).error
    target = save_endpoint("ollama_cloud", "https://ollama.com", trust_remote=True)
    assert (await cloud.get_response_result(_MESSAGES, stream=False)).error
    set_provider_credential(
        "ollama_cloud", {"type": "api", "key": "cloud-only", "endpoint": target.url}
    )
    assert (
        await cloud.get_response_result(_MESSAGES, stream=False)
    ).text == "authorized"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["ollama", "local"])
async def test_session_abort_closes_active_stream_and_returns_idle(
    provider: str,
) -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    class HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if provider == "ollama":
                yield b'{"message":{"content":"start"},"done":false}\n'
            else:
                yield b'data: {"choices":[{"delta":{"content":"start"}}]}\n\n'
            started.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    client = _client(provider, lambda _: httpx.Response(200, stream=HangingStream()))
    state = {}

    async def run() -> None:
        try:
            await client.get_response_result(
                _MESSAGES, stream=True, stream_callback=AsyncMock()
            )
        finally:
            state["lifecycle"] = client.get_last_request_lifecycle()

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 2)
    events = AsyncMock()
    owner = SimpleNamespace(
        event_bus=SimpleNamespace(emit=events),
        _get_tui_adapter=lambda _: None,
        _stream_manager=SimpleNamespace(get_active_agents=list),
        _opencode_session_runs={"conversation": SessionRun(tasks={task})},
        _opencode_stream_states={"conversation": {"active": True}},
    )
    assert await stream_events.abort_session(
        owner, "conversation", logger=logging.getLogger(__name__)
    )
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert closed.is_set()
    assert state["lifecycle"].status is ProviderRequestStatus.CANCELLED
    assert owner._opencode_stream_states["conversation"]["active"] is False
    assert events.await_args.args[1]["properties"]["status"]["type"] == "idle"
