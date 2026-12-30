"""Validation helpers for sub-agent admission requests."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["validate_agent_id", "validate_spawn_request"]

_ALLOWED_FIELDS = {
    "_tool_call_id",
    "background",
    "context_policy",
    "default_tools",
    "display_name",
    "execution_timeout",
    "request_id",
    "id",
    "initial_prompt",
    "isolation",
    "model_config_id",
    "model_output_max_tokens",
    "model_overrides",
    "parent",
    "persona",
    "share_context_window",
    "share_session",
    "shared_context_window_max_tokens",
    "shared_cw_max_tokens",
    "system_prompt",
    "tool_call_id",
}


def validate_agent_id(agent_id: str) -> None:
    """Accept a single portable directory component, including on Windows."""
    if (
        not isinstance(agent_id, str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", agent_id)
        or re.fullmatch(r"con|prn|aux|nul|com[0-9]|lpt[0-9]", agent_id, re.I)
    ):
        raise ValueError(
            "Agent IDs must be 1-64 letters, digits, hyphens or underscores "
            "and cannot be reserved device names"
        )


def _validate_model_options(options: dict[str, Any]) -> None:
    strings = {"model", "provider", "client_preference", "service_tier"}
    flags = {"streaming_enabled", "vision_enabled", "use_assistants_api"}
    limits = {"max_output_tokens", "max_tokens"}
    unknown = options.keys() - strings - flags - limits - {"reasoning", "temperature"}
    if unknown:
        raise ValueError(f"Unsupported model overrides: {', '.join(sorted(unknown))}")
    for key in options.keys() & strings:
        if not isinstance(options[key], str) or not options[key].strip():
            raise ValueError(f"{key} must be a non-empty string")
    for key in options.keys() & flags:
        if type(options[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    for key in options.keys() & limits:
        if type(options[key]) is not int or options[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    if "temperature" in options:
        temperature = options["temperature"]
        if type(temperature) not in (int, float) or not math.isfinite(temperature):
            raise ValueError("temperature must be a finite number")
    reasoning = options.get("reasoning", {})
    if not isinstance(reasoning, dict) or reasoning.keys() - {
        "enabled",
        "effort",
        "max_tokens",
        "exclude",
    }:
        raise ValueError("Invalid reasoning overrides")
    for key in reasoning.keys() & {"enabled", "exclude"}:
        if type(reasoning[key]) is not bool:
            raise ValueError(f"reasoning.{key} must be a boolean")
    if "effort" in reasoning and not isinstance(reasoning["effort"], str):
        raise ValueError("reasoning.effort must be a string")
    if "max_tokens" in reasoning and (
        type(reasoning["max_tokens"]) is not int or reasoning["max_tokens"] < 1
    ):
        raise ValueError("reasoning.max_tokens must be a positive integer")


def validate_spawn_request(payload: Mapping[str, Any]) -> None:
    """Validate a spawn request before any lifecycle state is mutated.

    Raises:
        ValueError: If a supplied field is unknown or has an invalid type/value.
    """

    if not hasattr(payload, "keys") or not all(isinstance(k, str) for k in payload):
        raise ValueError("spawn_sub_agent expects an object")
    unknown = sorted(set(payload) - _ALLOWED_FIELDS)
    if unknown:
        raise ValueError(f"Unknown spawn_sub_agent fields: {', '.join(unknown)}")

    for field_name in ("id", "parent"):
        if payload.get(field_name) is not None:
            validate_agent_id(payload[field_name])

    for field_name in (
        "display_name",
        "request_id",
        "tool_call_id",
        "_tool_call_id",
        "persona",
        "model_config_id",
    ):
        if field_name not in payload or payload[field_name] is None:
            continue
        value = payload[field_name]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")

    for field_name in ("system_prompt", "initial_prompt"):
        if field_name in payload and payload[field_name] is not None:
            if not isinstance(payload[field_name], str):
                raise ValueError(f"{field_name} must be a string")

    for field_name in ("share_session", "share_context_window", "background"):
        if field_name in payload and not isinstance(payload[field_name], bool):
            raise ValueError(f"{field_name} must be a boolean")

    if payload.get("context_policy", "inherit") not in ("inherit", "task"):
        raise ValueError("context_policy must be 'inherit' or 'task'")
    if payload.get("isolation", "inherit") not in ("inherit", "worktree"):
        raise ValueError("isolation must be 'inherit' or 'worktree'")
    if payload.get("isolation") == "worktree" and (
        payload.get("share_session") or payload.get("share_context_window")
    ):
        raise ValueError("Worktrees require an isolated session and context window")
    if "execution_timeout" in payload:
        timeout = payload["execution_timeout"]
        if (
            type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("execution_timeout must be a positive finite number")
        if not payload.get("initial_prompt"):
            raise ValueError("execution_timeout requires an initial prompt")
    if payload.get("context_policy") == "task" and (
        payload.get("share_session") or payload.get("share_context_window")
    ):
        raise ValueError("Task-only context requires an isolated session and window")

    for field_name in (
        "shared_context_window_max_tokens",
        "shared_cw_max_tokens",
        "model_output_max_tokens",
    ):
        if field_name not in payload or payload[field_name] is None:
            continue
        value = payload[field_name]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{field_name} must be a positive integer")

    if (
        "shared_context_window_max_tokens" in payload
        and "shared_cw_max_tokens" in payload
        and payload["shared_context_window_max_tokens"]
        != payload["shared_cw_max_tokens"]
    ):
        raise ValueError("Conflicting shared context window token limits")

    if "model_overrides" in payload and payload["model_overrides"] is not None:
        if not isinstance(payload["model_overrides"], dict):
            raise ValueError("model_overrides must be an object")
        _validate_model_options(payload["model_overrides"])

    if "default_tools" in payload and payload["default_tools"] is not None:
        default_tools = payload["default_tools"]
        if not isinstance(default_tools, list) or any(
            not isinstance(name, str) or not name.strip() for name in default_tools
        ):
            raise ValueError("default_tools must be a list of non-empty strings")
