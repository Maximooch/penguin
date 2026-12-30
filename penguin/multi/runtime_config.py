"""Freeze child generation settings while resolving credentials only at runtime."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from penguin.llm.model_config import ModelConfig

__all__ = ["model_snapshot", "restored_model"]

_IDENTITY = ("model", "provider", "client_preference")
_SETTINGS = (
    "temperature",
    "max_output_tokens",
    "max_context_window_tokens",
    "max_history_tokens",
    "streaming_enabled",
    "vision_enabled",
    "native_tools",
    "use_assistants_api",
    "use_responses_api",
    "service_tier",
    "reasoning_enabled",
    "reasoning_effort",
    "reasoning_max_tokens",
    "reasoning_exclude",
)


def _endpoint(model: ModelConfig) -> str:
    base = str(model.api_base or "").strip().rstrip("/")
    return hashlib.sha256(base.encode()).hexdigest()


def model_snapshot(core: Any, agent_id: str) -> dict[str, Any]:
    """Omit API keys, URLs, headers and arbitrary session metadata."""
    models = getattr(core, "_agent_model_overrides", None)
    if not isinstance(models, dict) or agent_id not in models:
        return {}
    model = models[agent_id]
    return {
        **{key: getattr(model, key) for key in (*_IDENTITY, *_SETTINGS)},
        "endpoint_digest": _endpoint(model),
    }


def restored_model(
    resolved: ModelConfig, snapshot: dict[str, Any], model_configs: Any
) -> ModelConfig:
    """Reopen the selected model using only endpoints from current trusted config."""
    from penguin.agent.persona_runtime import model_config_for_agent_settings
    from penguin.config import AgentModelSettings

    identity = {key: snapshot.get(key) for key in _IDENTITY}
    if not all(isinstance(value, str) and value for value in identity.values()):
        raise ValueError("Missing persisted child model selection")
    if any(getattr(resolved, name) != value for name, value in identity.items()):
        resolved = model_config_for_agent_settings(
            AgentModelSettings.from_dict(identity),
            model_configs=model_configs,
            current_model_config=None,
        )
    if _endpoint(resolved) != snapshot.get("endpoint_digest") or any(
        getattr(resolved, name) != value for name, value in identity.items()
    ):
        raise ValueError("Saved child model or endpoint is no longer configured")
    for key in _SETTINGS:
        if key in snapshot:
            setattr(resolved, key, snapshot[key])
    return resolved
