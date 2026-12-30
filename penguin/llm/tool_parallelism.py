"""Provider request and local scheduling policy for parallel tools."""

from __future__ import annotations

import os
from typing import Any

from penguin.tools.arbiter import ToolConcurrencyClass, classify_tool_concurrency

__all__ = [
    "model_supports_parallel_tool_calls",
    "parallel_tool_concurrency",
    "responses_parallel_tool_calls",
]


_PARALLEL_TOOL_CALL_ALLOWLIST_MARKERS: tuple[str, ...] = (
    "claude-3-5",
    "claude-3.5",
    "claude-3-7",
    "claude-3.7",
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-haiku-4",
    "claude-4",
    "claude-5",
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "o3",
    "o4",
    "gemini-2.5",
    "gemini-3",
    "gemini-4",
    "deepseek-v3",
    "deepseek-v4",
    "deepseek-chat",
    "deepseek-reasoner",
    "glm-4.5",
    "glm-5",
    "qwen3",
    "qwen-3",
    "grok-3",
    "grok-4",
)


def parallel_tool_concurrency() -> int:
    """Return max concurrent tools for read-only/disjoint waves (0 = serial)."""
    raw = (
        (
            os.getenv("PENGUIN_PARALLEL_TOOLS")
            or os.getenv("PENGUIN_PARALLEL_TOOL_CALLS")
            or ""
        )
        .strip()
        .lower()
    )
    if raw in {"0", "false", "no", "off"}:
        return 0
    if raw in {"", "1", "true", "yes", "on"}:
        return 8
    try:
        return max(0, min(int(raw), 32))
    except ValueError:
        return 8


def model_supports_parallel_tool_calls(model_config: Any) -> bool:
    """Return whether ``model_config`` is allowlisted for ``parallel_tool_calls``."""
    raw = (
        (
            os.getenv("PENGUIN_PARALLEL_TOOLS")
            or os.getenv("PENGUIN_PARALLEL_TOOL_CALLS")
            or ""
        )
        .strip()
        .lower()
    )
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"} or raw.isdigit():
        return int(raw) > 0 if raw.isdigit() else True

    model_name = str(getattr(model_config, "model", "") or "").strip().lower()
    if not model_name:
        return False
    return any(marker in model_name for marker in _PARALLEL_TOOL_CALL_ALLOWLIST_MARKERS)


def responses_parallel_tool_calls(
    model_config: Any,
    tools: list[dict[str, Any]],
    *,
    enabled: bool = True,
) -> bool | None:
    """Only request parallelism for a known-capable, entirely read-only set."""
    supported = getattr(model_config, "supports_parallel_tool_calls", None)
    if not tools or not isinstance(supported, bool):
        return None
    if not supported or not enabled or parallel_tool_concurrency() <= 1:
        return False
    for tool in tools:
        name = tool.get("name")
        if tool.get("type") != "function" or not isinstance(name, str):
            return False
        tier, _ = classify_tool_concurrency(name)
        if tier is not ToolConcurrencyClass.READ_ONLY:
            return False
    return True
