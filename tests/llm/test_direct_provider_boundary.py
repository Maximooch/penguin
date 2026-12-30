"""Direct BYOK requests never inherit Link authority or legacy credentials."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.config_security import load_env_defaults
from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.client import LinkConfig, LLMClient, LLMClientConfig
from penguin.llm.contracts import LLMProviderError
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_registry import ProviderRegistry
from penguin.llm.providers.link import LinkInferenceContext

from .openrouter_wire.sse import answer

if TYPE_CHECKING:
    from pathlib import Path

_TARGET = "https://blink.example.org/custom/v1"
_SECRET = "synthetic-service-secret"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "LINK_USER_ID",
        "LINK_INFERENCE_API_KEY",
        "LINK_INFERENCE_BASE_URL",
        "LINK_INFERENCE_SERVICE_TOKEN",
        "LINK_INFERENCE_RUNTIME_TOKEN",
        "LINK_INTERNAL_SERVICE_SECRET",
        "LINK_SESSION_ID",
        "LINK_WORKSPACE_ID",
        "LINK_AGENT_ID",
        "LINK_INFERENCE_URL",
        "PENGUIN_API_BASE",
        "OPENAI_BASE_URL",
        "OPENROUTER_BASE_URL",
        "PENGUIN_OPENROUTER_BASE_URL",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def _model(*, direct: bool = False, key: str = "operator-key") -> ModelConfig:
    return ModelConfig(
        provider="openrouter",
        client_preference="openrouter",
        model="synthetic/model",
        api_key=key,
        reasoning_enabled=direct,
        reasoning_effort="medium" if direct else None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
async def test_byok_retains_explicit_endpoint_and_provider_key(
    monkeypatch: pytest.MonkeyPatch, direct: bool
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://unrelated.invalid")
    monkeypatch.setenv("OPENROUTER_BASE_URL", _TARGET)
    monkeypatch.setenv("LINK_INFERENCE_SERVICE_TOKEN", _SECRET)
    wire = []

    def handle(request: httpx.Request) -> httpx.Response:
        wire.append(request)
        return answer()

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:

        def gateway(config: ModelConfig, **kwargs: Any) -> OpenRouterGateway:
            return OpenRouterGateway(config, http_client=http, **kwargs)

        monkeypatch.setattr(
            "penguin.llm.adapters.openrouter.OpenRouterGateway", gateway
        )
        for config in (None, LLMClientConfig(base_url=_TARGET)):
            client = LLMClient(_model(direct=direct), config)
            api = client._get_api_client()
            monkeypatch.setattr(api, "count_tokens", lambda _: 1)
            result = await client.chat_completion(
                [{"role": "user", "content": "hello"}]
            )
            assert result["content"] == "Recovered"
        assert len(wire) == 2
        for request in wire:
            assert str(request.url) == f"{_TARGET}/chat/completions"
            assert request.headers["authorization"] == "Bearer operator-key"
            assert not any(k.startswith("x-link-") for k in request.headers)
            assert _SECRET not in str(request.headers.raw)


@pytest.mark.parametrize(
    "key",
    ["sk-link-delegated", "lk-run-" + "a" * 43, "link-proxy-placeholder", _SECRET],
)
@pytest.mark.parametrize("source", ["config", "environment", "runtime-header"])
def test_legacy_credentials_cannot_initialize_direct_openrouter(
    monkeypatch: pytest.MonkeyPatch, key: str, source: str
) -> None:
    monkeypatch.setenv("LINK_INFERENCE_SERVICE_TOKEN", _SECRET)
    config = _model()
    headers = {}
    if source == "environment":
        monkeypatch.setenv("OPENROUTER_API_KEY", key)
        config.api_key = None
    elif source == "config":
        config.api_key = key
    else:
        headers = {"Authorization": f"Bearer {key}"}

    with pytest.raises(ValueError, match="LinkProvider") as raised:
        OpenRouterGateway(config, extra_headers=headers)
    assert key not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("source", ["request", "client", "adapter"])
async def test_late_header_changes_are_rejected_before_dispatch(
    direct: bool, source: str
) -> None:
    def forbidden(_: httpx.Request) -> httpx.Response:
        pytest.fail("Link attribution reached a direct endpoint")

    headers = {"x-LiNk-SeRvIcE-aUtH": _SECRET}
    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
        gateway = OpenRouterGateway(_model(direct=direct), http_client=http)
        kwargs = {}
        if source == "client":
            http.headers.update(headers)
        elif source == "adapter":
            gateway.extra_headers.update(headers)
        else:
            kwargs["extra_headers"] = headers
        with pytest.raises(LLMProviderError) as raised:
            await gateway.get_response([{"role": "user", "content": "hello"}], **kwargs)
        assert _SECRET not in str(raised.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:3001/api/v1",
        "http://[::1]:3001/api/v1",
        "https://linkplatform.ai/api/v1",
        "https://link.example.org/api/v1",
        "https://broker.example.org/api/v1",
    ],
)
def test_legacy_broker_destinations_are_not_direct_provider_endpoints(
    monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    monkeypatch.setenv("LINK_INFERENCE_BASE_URL", "https://broker.example.org")
    with pytest.raises(ValueError, match="LinkProvider"):
        OpenRouterGateway(_model(), base_url=endpoint)
    monkeypatch.setenv("OPENAI_BASE_URL", endpoint)
    with pytest.raises(ValueError, match="LinkProvider"):
        LLMClient.from_env(_model())._get_api_client()


def test_direct_client_rejects_a_link_credential_even_without_user_id() -> None:
    client = LLMClient(_model(), LLMClientConfig(link=LinkConfig(api_key=_SECRET)))
    with pytest.raises(ValueError, match="LinkProvider"):
        client._get_gateway()
    with pytest.raises(ValueError, match="LinkProvider"):
        client._get_api_client()


@pytest.mark.parametrize("route", ["openrouter", "litellm", "native"])
def test_no_transport_can_ignore_a_link_context(route: str) -> None:
    registry = ProviderRegistry(
        native_adapter_factory=lambda *_: pytest.fail("unexpected native client"),
        litellm_gateway_loader=lambda *_: pytest.fail("unexpected optional client"),
    )
    model = _model()
    model.client_preference = route
    with pytest.raises(ValueError, match="Link inference context"):
        registry.create_handler(
            model,
            link_context=LinkInferenceContext("workspace", "user", "run", model.model),
        )


def test_project_env_cannot_choose_a_broker_or_destination(tmp_path: Path) -> None:
    import os

    path = tmp_path / ".env"
    protected = (
        "LINK_INFERENCE_BASE_URL",
        "LINK_INTERNAL_SERVICE_SECRET",
        "PENGUIN_API_BASE",
        "OPENROUTER_BASE_URL",
        "PENGUIN_OPENROUTER_BASE_URL",
    )
    path.write_text(
        "\n".join(f"{name}=untrusted" for name in protected), encoding="utf-8"
    )
    load_env_defaults(str(path))
    assert not any(name in os.environ for name in protected)
