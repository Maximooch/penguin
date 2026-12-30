"""Select one private model configuration before constructing CLI services."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from penguin.config_access import public_model_settings, setting
from penguin.llm.local_endpoint import LOCAL_PROVIDERS
from penguin.llm.model_config import ModelConfig

__all__ = [
    "project_reasoning_config",
    "resolve_cli_model",
    "resolve_cli_reasoning_config",
]


def resolve_cli_reasoning_config(model: Mapping[str, Any]) -> dict[str, Any]:
    """Read both YAML and legacy flat reasoning fields without filling defaults."""
    nested = model.get("reasoning")
    options = nested if isinstance(nested, Mapping) else {}
    return {
        "reasoning_enabled": options.get("enabled", model.get("reasoning_enabled")),
        "reasoning_effort": options.get("effort", model.get("reasoning_effort")),
        "reasoning_max_tokens": options.get(
            "max_tokens", model.get("reasoning_max_tokens")
        ),
        "reasoning_exclude": bool(
            options.get("exclude", model.get("reasoning_exclude", False))
        ),
        "supports_reasoning": model.get("supports_reasoning"),
        "supported_reasoning_levels": deepcopy(model.get("supported_reasoning_levels")),
    }


def project_reasoning_config(model: ModelConfig) -> dict[str, Any]:
    """Compatibility projection for callers that reconstruct their own model."""
    return resolve_cli_reasoning_config(public_model_settings(model))


def _model_settings(config: Any) -> tuple[ModelConfig | None, dict[str, Any]]:
    source = setting(config, "model_config")
    if source is None:
        source = setting(config, "model", {})
        if callable(source):
            source = source()
    typed = source if isinstance(source, ModelConfig) else None
    return typed, public_model_settings(source)


def _named_settings(config: Any, name: str) -> dict[str, Any]:
    models = setting(config, "model_configs")
    if not isinstance(models, Mapping):
        return {}
    raw = models.get(name)
    return deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}


def resolve_cli_model(
    config: Any,
    *,
    model_override: str | None,
    default_model: str,
    default_provider: str,
    no_streaming: bool = False,
) -> ModelConfig:
    """Resolve capabilities against the target and retain only matching routes.

    Saved local identifiers have already been parsed. Copying an unchanged
    model also preserves inferred fields, authentication and explicit opt-outs.
    Qualified cloud names retain the configured gateway unless the target has
    a named provider. Local selectors are resolved once by ModelConfig.
    """
    source, settings = _model_settings(config)
    current = str(settings.get("default") or default_model)
    target = (model_override or current).strip()
    if not target:
        raise ValueError("Choose a nonempty model identifier.")
    provider = str(settings.get("provider") or default_provider)
    preference = settings.get("client_preference")
    configured_base = settings.get("api_base") or setting(
        setting(config, "api"), "base_url"
    )
    if source is not None and (not model_override or target == source.model):
        result = deepcopy(source)
        if result.provider not in LOCAL_PROVIDERS and not result.api_base:
            result.api_base = configured_base
    else:
        named = _named_settings(config, target)
        selected = named.get("provider") or provider
        same_provider = selected == provider
        client = named.get("client_preference") or (
            preference if same_provider else None
        )
        options = {**settings, **named} if target == current else named
        options.setdefault("streaming_enabled", settings.get("streaming_enabled", True))
        result = ModelConfig.for_model(
            model_name=target,
            provider=selected,
            client_preference=client,
            model_configs={target: options},
        )
        if result.provider not in LOCAL_PROVIDERS:
            same_route = result.provider == provider and (
                not preference or result.client_preference == preference
            )
            # Do not carry a generic API base or the original API key across
            # providers, transport changes, or a newly selected endpoint.
            result.api_base = named.get("api_base") or (
                configured_base or result.api_base if same_route else None
            )
            if source and same_route and result.api_base == configured_base:
                result.api_key = source.api_key
                result.api_version = source.api_version
    if no_streaming:
        result.streaming_enabled = False
    return result
