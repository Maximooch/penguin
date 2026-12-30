"""Read public settings consistently from mappings and runtime objects."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

__all__ = ["public_model_settings", "setting"]

_MODEL_FIELDS = (
    "provider",
    "client_preference",
    "streaming_enabled",
    "api_base",
    "max_output_tokens",
    "max_context_window_tokens",
    "max_history_tokens",
    "temperature",
    "vision_enabled",
    "use_assistants_api",
    "use_responses_api",
    "native_tools",
    "service_tier",
    "supports_reasoning",
    "supported_reasoning_levels",
    "reasoning_exclude",
    "verbosity",
)
_MISSING = object()


def setting(source: Any, name: str, default: Any = None) -> Any:
    """Read a field without treating false or zero as absent."""
    return (
        source.get(name, default)
        if isinstance(source, Mapping)
        else getattr(source, name, default)
    )


def public_model_settings(model: Any) -> dict[str, Any]:
    """Build a detached YAML-style projection without secrets or private fields."""
    if model is None:
        return {}
    result: dict[str, Any] = {}
    for name in _MODEL_FIELDS:
        value = setting(model, name, _MISSING)
        if value is not _MISSING:
            result[name] = deepcopy(value)
    identifier = setting(model, "default", setting(model, "model"))
    if identifier is not None:
        result["default"] = identifier
    window = setting(model, "context_window", result.get("max_context_window_tokens"))
    if window is not None:
        result["context_window"] = window
    if "max_output_tokens" not in result and isinstance(model, Mapping):
        if "max_tokens" in model:
            result["max_output_tokens"] = model["max_tokens"]
    for field, flag in (
        ("reasoning_enabled", "_reasoning_enabled_explicit"),
        ("reasoning_effort", "_reasoning_effort_explicit"),
        ("reasoning_max_tokens", "_reasoning_max_tokens_explicit"),
    ):
        if setting(model, flag, True):
            value = setting(model, field, _MISSING)
            if value is not _MISSING:
                result[field] = value
    nested = setting(model, "reasoning")
    if isinstance(nested, Mapping):
        result["reasoning"] = {
            key: nested[key]
            for key in ("enabled", "effort", "exclude", "max_tokens")
            if key in nested
        }
    return result
