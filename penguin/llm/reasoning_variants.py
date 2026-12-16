"""Provider-aware reasoning variant helpers.

These helpers intentionally implement conservative variant exposure for native
providers to avoid sending unsupported effort values.
"""

from __future__ import annotations

import re
from typing import Any

_WIDELY_SUPPORTED_EFFORTS = ("low", "medium", "high")
_OPENAI_GPT51_EFFORTS = ("none", "low", "medium", "high")
_OPENAI_FULL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
_OPENAI_GPT56_EFFORTS = ("none", "low", "medium", "high", "xhigh", "max")
_OPENAI_FUTURE_EFFORTS = (*_OPENAI_FULL_EFFORTS, "max")
_ANTHROPIC_STANDARD_EFFORTS = ("low", "medium", "high")
_ANTHROPIC_MAX_EFFORTS = ("low", "medium", "high", "max")


def _normalized_model_key(model_id: str) -> str:
    value = str(model_id or "").strip().lower()
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-")


def reasoning_effort_from_metadata(raw_value: Any) -> str | None:
    """Return a normalized reasoning effort from provider model metadata."""

    value = raw_value.get("effort") if isinstance(raw_value, dict) else raw_value
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized or None


def reasoning_efforts_from_metadata(raw_value: Any) -> tuple[str, ...]:
    """Return ordered, de-duplicated reasoning efforts from provider metadata."""

    if not isinstance(raw_value, (list, tuple)):
        return ()

    efforts: list[str] = []
    seen: set[str] = set()
    for item in raw_value:
        effort = reasoning_effort_from_metadata(item)
        if effort and effort not in seen:
            seen.add(effort)
            efforts.append(effort)
    return tuple(efforts)


def is_openai_astra_63(model_id: str) -> bool:
    """Match Astra and dated snapshots, not other GPT-6 models."""
    return bool(
        re.fullmatch(
            r"(?:openai-)?gpt-6-3-astra(?:-\d{4}-\d{2}-\d{2})?",
            _normalized_model_key(model_id),
        )
    )


def model_reasoning_levels(provider: str, model: str, raw: Any) -> tuple[str, ...]:
    """Keep provider fixed efforts; persistent is a separate Responses mode."""
    levels = reasoning_efforts_from_metadata(raw)
    if (
        levels
        and provider == "openai"
        and is_openai_astra_63(model)
        and "persistent" not in levels
    ):
        return (*levels, "persistent")
    return levels


def openai_reasoning_efforts(model_id: str) -> tuple[str, ...]:
    """Return conservative OpenAI effort variants for a model id."""
    key = _normalized_model_key(model_id)
    if not key:
        return ()

    if is_openai_astra_63(model_id):
        return ("low", "medium", "high", "xhigh", "max", "persistent")

    if re.search(r"gpt-5(?:-[0-9]+)?-pro", key):
        return ("high",)

    if re.search(r"gpt-5-6(?:-|$)", key):
        return _OPENAI_GPT56_EFFORTS

    if re.search(r"gpt-5-(?:[7-9]|[1-9][0-9])", key) or re.search(
        r"gpt-[6-9](?:-|$)", key
    ):
        return _OPENAI_FUTURE_EFFORTS

    if re.search(r"gpt-5-(?:[2-9]|[1-9][0-9])", key):
        return _OPENAI_FULL_EFFORTS

    if "gpt-5-1" in key:
        return _OPENAI_GPT51_EFFORTS

    if "gpt-5" in key or re.match(r"o[1-9](?:-|$)", key):
        return _WIDELY_SUPPORTED_EFFORTS

    return ("high",)


def anthropic_reasoning_efforts(model_id: str) -> tuple[str, ...]:
    """Return conservative Anthropic effort variants for a model id."""
    key = _normalized_model_key(model_id)
    if not key:
        return ()

    if "claude-opus-4-6" in key:
        return _ANTHROPIC_MAX_EFFORTS

    if "claude-sonnet-4-6" in key or "claude-opus-4-5" in key:
        return _ANTHROPIC_STANDARD_EFFORTS

    return ()


def runinfra_reasoning_efforts(model_id: str) -> tuple[str, ...]:
    """Return conservative RunInfra effort variants for a model id."""
    key = _normalized_model_key(model_id)
    if not key:
        return ()
    if "deepseek-v4" in key:
        return _WIDELY_SUPPORTED_EFFORTS
    return ()


def native_reasoning_efforts(provider_id: str, model_id: str) -> tuple[str, ...]:
    """Return supported effort variants for native provider models."""
    provider = str(provider_id or "").strip().lower()
    if provider == "openai":
        return openai_reasoning_efforts(model_id)
    if provider == "anthropic":
        return anthropic_reasoning_efforts(model_id)
    if provider == "runinfra":
        return runinfra_reasoning_efforts(model_id)
    return ()


def native_reasoning_variants(
    provider_id: str,
    model_id: str,
    reasoning_enabled: bool,
) -> dict[str, dict[str, Any]] | None:
    """Return OpenCode-style variant payload for native provider models."""
    if not reasoning_enabled:
        return None
    efforts = native_reasoning_efforts(provider_id, model_id)
    if not efforts:
        return None
    return {effort: {"reasoning": {"effort": effort}} for effort in efforts}


__all__ = [
    "anthropic_reasoning_efforts",
    "is_openai_astra_63",
    "model_reasoning_levels",
    "native_reasoning_efforts",
    "native_reasoning_variants",
    "openai_reasoning_efforts",
    "reasoning_effort_from_metadata",
    "reasoning_efforts_from_metadata",
    "runinfra_reasoning_efforts",
]
