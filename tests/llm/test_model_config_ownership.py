"""Resolution owns its transport and model overrides, including mutable metadata."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from penguin.core_runtime.model_runtime import resolve_request_runtime
from penguin.llm import api_client as api_client_module
from penguin.llm.api_client import APIClient
from penguin.llm.client import LLMClient, LLMClientConfig
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_registry import ProviderRegistry
from penguin.llm.provider_transform import apply_model_config_transforms


def _native(_provider: str, config: ModelConfig) -> SimpleNamespace:
    return SimpleNamespace(model_config=config)


def _config() -> ModelConfig:
    return ModelConfig(
        model="openai/gpt-4o",
        provider="OpenAI",
        client_preference="native",
        api_key="fake",
        supported_reasoning_levels=["low"],
    )


def test_transforms_derive_canonical_fields_without_reinitializing() -> None:
    shared = _config()
    shared.provider = "OpenAI-Compatible"
    shared.client_preference = " Native "
    derived = apply_model_config_transforms(shared)
    assert derived is not shared
    assert derived.model == "gpt-4o"
    assert derived.provider == "openai_compatible"
    assert derived.client_preference == "native"
    assert derived._reasoning_enabled_explicit is False
    assert shared.provider == "OpenAI-Compatible"
    assert shared.client_preference == " Native "
    assert shared.model == "openai/gpt-4o"
    derived.supported_reasoning_levels.append("medium")
    assert shared.supported_reasoning_levels == ["low"]
    shared.client_preference = "openrouter"
    assert apply_model_config_transforms(shared).model == "openai/gpt-4o"


@pytest.mark.parametrize("preference", ["native", "litellm"])
def test_registry_transport_does_not_stick_to_next_handler(preference: str) -> None:
    registry = ProviderRegistry(
        native_adapter_factory=_native,
        litellm_gateway_loader=lambda _: lambda config: _native("litellm", config),
    )
    shared = _config()
    shared.client_preference = preference
    one, two, direct = (
        registry.create_handler(shared, base_url=url).model_config
        for url in ("https://one.invalid/v1", "https://two.invalid/v1", None)
    )
    assert one.api_base == "https://one.invalid/v1"
    assert two.api_base == "https://two.invalid/v1"
    assert direct.api_base is None
    assert shared.api_base is None
    assert shared.model == "openai/gpt-4o"
    assert shared.provider == "OpenAI"


def test_update_config_invalidates_transport_but_not_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_client_module, "get_adapter", _native)
    shared = _config()
    client = LLMClient(shared, LLMClientConfig(base_url="https://one.invalid/v1"))
    first = client._get_api_client()
    client.update_config(base_url="https://two.invalid/v1")
    second = client._get_api_client()
    assert first.client_handler.model_config.api_base == "https://one.invalid/v1"
    assert second.client_handler.model_config.api_base == "https://two.invalid/v1"
    assert second.model_config.model == "gpt-4o"
    assert shared.api_base is None
    assert shared.model == "openai/gpt-4o"
    assert APIClient(shared).client_handler.model_config.api_base is None


@pytest.mark.asyncio
async def test_web_request_overrides_reach_only_the_derived_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(api_client_module, "get_adapter", _native)
    owner = SimpleNamespace(
        model_config=_config(),
        get_current_model=lambda: {"provider": "openai", "model": "gpt-4o"},
        system_prompt="system",
    )
    config, client = await resolve_request_runtime(owner, api_client_factory=APIClient)
    assert config is client.model_config is client.client_handler.model_config
    config.service_tier = "priority"
    assert client.client_handler.model_config.service_tier == "priority"
    assert owner.model_config.service_tier is None
    assert config.model == "gpt-4o"
