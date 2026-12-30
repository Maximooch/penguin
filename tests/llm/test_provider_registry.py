from __future__ import annotations

from typing import Any

from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_registry import ProviderRegistry
from penguin.llm.providers.link import LinkInferenceContext, LinkProvider


def _unused_litellm_loader(feature: str) -> Any:
    raise AssertionError(f"LiteLLM loader should not be used: {feature}")


def test_provider_registry_routes_openai_compatible_native_adapter(
    monkeypatch,
) -> None:
    from penguin.llm.adapters import openai_compatible as adapter_module

    captured: dict[str, Any] = {}

    class _Adapter:
        def __init__(self, model_config: ModelConfig) -> None:
            captured["provider"] = model_config.provider
            captured["model"] = model_config.model
            captured["api_base"] = model_config.api_base

    monkeypatch.setattr(adapter_module, "OpenAICompatibleAdapter", _Adapter)

    registry = ProviderRegistry(
        native_adapter_factory=lambda *_args: (_ for _ in ()).throw(
            AssertionError("native adapter factory should not be used")
        ),
        litellm_gateway_loader=_unused_litellm_loader,
    )
    config = ModelConfig(
        model="openai/gpt-4.1-mini",
        provider="openai-compatible",
        client_preference="native",
        api_key="test-key",
    )

    handler = registry.create_handler(
        config,
        base_url="http://localhost:8080/v1",
    )

    assert isinstance(handler, _Adapter)
    assert captured == {
        "provider": "openai_compatible",
        "model": "gpt-4.1-mini",
        "api_base": "http://localhost:8080/v1",
    }


def test_provider_registry_routes_openrouter_gateway_with_context(
    monkeypatch,
) -> None:
    from penguin.llm.adapters import openrouter as gateway_module

    captured: dict[str, Any] = {}

    class _Gateway:
        def __init__(
            self,
            model_config: ModelConfig,
            base_url: str | None = None,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            captured["provider"] = model_config.provider
            captured["model"] = model_config.model
            captured["base_url"] = base_url
            captured["extra_headers"] = dict(extra_headers or {})
            self.extra_headers = dict(extra_headers or {})

    monkeypatch.setattr(gateway_module, "OpenRouterGateway", _Gateway)

    registry = ProviderRegistry(
        native_adapter_factory=lambda *_args: None,
        litellm_gateway_loader=_unused_litellm_loader,
    )
    config = ModelConfig(
        model="openai/gpt-5.4-nano",
        provider="openrouter",
        client_preference="openrouter",
    )

    handler = registry.create_handler(
        config,
        base_url="https://proxy.example.org/v1",
        extra_headers={"X-Test-Correlation": "user-123"},
    )

    assert isinstance(handler, _Gateway)
    assert captured == {
        "provider": "openrouter",
        "model": "openai/gpt-5.4-nano",
        "base_url": "https://proxy.example.org/v1",
        "extra_headers": {"X-Test-Correlation": "user-123"},
    }


def test_provider_registry_routes_link_to_first_class_provider(
    monkeypatch,
) -> None:
    monkeypatch.setenv("LINK_INFERENCE_SERVICE_TOKEN", "link-service-secret")
    registry = ProviderRegistry(
        native_adapter_factory=lambda *_args: (_ for _ in ()).throw(
            AssertionError("native adapter must not be used for Link")
        ),
        litellm_gateway_loader=_unused_litellm_loader,
    )
    config = ModelConfig(
        model="openai/gpt-5.4-nano",
        provider="openrouter",
        client_preference="link",
        max_output_tokens=256,
    )
    context = LinkInferenceContext(
        workspace_id="workspace-1",
        user_id="user-1",
        session_id="session-1",
        agent_id="agent-1",
        run_id="run-1",
        requested_model_id=config.model,
    )

    handler = registry.create_handler(
        config,
        base_url="http://link.test/api/v1",
        link_context=context,
    )

    assert isinstance(handler, LinkProvider)
    assert handler.context == context
