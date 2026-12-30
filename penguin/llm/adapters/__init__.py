"""Lazy public imports and native provider lookup."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

from ..provider_transform import normalize_provider_name
from .base import BaseAdapter

if TYPE_CHECKING:
    from ..model_config import ModelConfig

__all__ = [
    "AnthropicAdapter",
    "BaseAdapter",
    "LiteLLMGateway",
    "LocalChatAdapter",
    "ModalAdapter",
    "OllamaAdapter",
    "OpenAIAdapter",
    "OpenAIChatCompletionsAdapter",
    "OpenAICompatibleAdapter",
    "OpenRouterGateway",
    "RunInfraAdapter",
    "get_adapter",
]

_EXPORTS = {
    "AnthropicAdapter": "anthropic",
    "LiteLLMGateway": "litellm",
    "LocalChatAdapter": "ollama",
    "ModalAdapter": "modal",
    "OllamaAdapter": "ollama",
    "OpenAIAdapter": "openai",
    "OpenAIChatCompletionsAdapter": "openai_chat_completions",
    "OpenAICompatibleAdapter": "openai_compatible",
    "OpenRouterGateway": "openrouter",
    "RunInfraAdapter": "runinfra",
}
_NATIVE = {
    "anthropic": "AnthropicAdapter",
    "ollama": "OllamaAdapter",
    "ollama_cloud": "OllamaAdapter",
    "local": "LocalChatAdapter",
    "modal": "ModalAdapter",
    "openai": "OpenAIAdapter",
    "openai_compatible": "OpenAICompatibleAdapter",
    "runinfra": "RunInfraAdapter",
}


def __getattr__(name: str) -> Any:
    """Load only the selected class, leaving unrelated SDKs uninitialized."""
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(f".{module}", __name__), name)


def get_adapter(provider: str, model_config: ModelConfig) -> Any:
    """Construct a native adapter. Gateway routes belong to ProviderRegistry."""
    provider = normalize_provider_name(provider)
    name = _NATIVE.get(provider)
    if name is None or getattr(model_config, "client_preference", "native") != "native":
        raise ValueError(
            f"No native adapter found for provider '{provider}'. "
            "Use a supported native adapter or select a configured gateway."
        )
    return __getattr__(name)(model_config)
