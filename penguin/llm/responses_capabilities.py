"""Canonical, allowlisted model metadata for the Responses API."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["Verbosity", "normalize_verbosity", "responses_capabilities"]

Verbosity = Literal["low", "medium", "high"]


def normalize_verbosity(value: Any) -> Verbosity | None:
    """Return a supported verbosity level without coercing arbitrary values."""
    if isinstance(value, str):
        level = value.strip().lower()
        if level in {"low", "medium", "high"}:
            return level
    return None


def responses_capabilities(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Project current and legacy catalog fields. An explicit veto wins."""
    capabilities: dict[str, Any] = {}
    for canonical, alias in (
        ("supports_reasoning_summaries", "supports_reasoning_summary_parameter"),
        ("supports_verbosity", "support_verbosity"),
        ("supports_parallel_tool_calls", "parallel_tool_calls"),
    ):
        flags = [
            metadata[key]
            for key in (canonical, alias)
            if isinstance(metadata.get(key), bool)
        ]
        if flags:
            capabilities[canonical] = all(flags)
    default = normalize_verbosity(metadata.get("default_verbosity"))
    if capabilities.get("supports_verbosity") and default:
        capabilities["default_verbosity"] = default
    return capabilities
